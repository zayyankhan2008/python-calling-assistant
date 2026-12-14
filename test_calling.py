import base64
import os
import struct
import time
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer

from providers import DialError, Exotel, format_reminder
from server import create_app
from settings import Settings, phone_number
from storage import RequestConflict, Store
from voice import Bridge, downsample, upsample


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)

    def test_per_caller_missed_call_count_is_idempotent(self):
        now = time.time()
        def gate(sid, caller, offset=0):
            return self.store.count_attempt(sid, caller, "demo", 3, 900, now+offset)
        a, b = "+919000000001", "+919000000002"
        self.assertFalse(gate("first", a, -901))
        self.assertFalse(gate("second", a))
        self.assertFalse(gate("second", a))
        self.assertFalse(gate("other", b))
        self.assertFalse(gate("third", a))
        self.assertTrue(gate("fourth", a))
        self.assertTrue(gate("fourth", a))
        self.assertFalse(self.store.open_inbound("fourth", b, "demo", 900))
        self.assertTrue(self.store.open_inbound("fourth", a, "demo", 900))
        self.assertFalse(self.store.open_inbound("fourth", a, "demo", 900))
        self.assertFalse(gate("new", a))

    def test_outbound_stream_is_single_use(self):
        row, fresh = self.store.queue("blocker", "stable-id", {"question": "Continue?"})
        repeat, fresh_again = self.store.queue("blocker", "stable-id", {"question": "Continue?"})
        self.assertTrue(fresh)
        self.assertFalse(fresh_again)
        self.assertEqual(row["id"], repeat["id"])
        with self.assertRaises(RequestConflict):
            self.store.queue("blocker", "stable-id", {"question": "Changed?"})
        self.store.attach_sid(row["id"], "known-sid")
        self.assertIsNone(self.store.open_call(row["stream_key"], "wrong-sid"))
        self.assertEqual(self.store.open_call(row["stream_key"], "known-sid")["state"], "connected")
        self.assertIsNone(self.store.open_call(row["stream_key"], "known-sid"))

    def test_calendar_filters_and_redacts(self):
        at = datetime.fromisoformat("2026-01-01T04:30:00+00:00")
        event = {"id": "one", "start": {"dateTime": at.isoformat()}, "summary": "Private subject", "visibility": "private"}
        args = ("calendar", at.timestamp()-10, at.timestamp()+10, "Asia/Kolkata")
        key, details = format_reminder(event, *args)
        self.assertEqual(len(key), 64)
        self.assertEqual(details, {"title": "Private calendar event", "startsAt": "10:00 AM"})
        self.assertIsNone(format_reminder(dict(event, status="cancelled"), *args))
        self.assertIsNone(format_reminder(dict(event, start={"date": "2026-01-01"}), *args))
        self.assertEqual(phone_number("09000 000 001"), "+919000000001")

    def test_invalid_phone_types_are_rejected(self):
        for value in (123, {}, [], True):
            self.assertIsNone(phone_number(value))

    def test_blank_owner_name_uses_spoken_fallback(self):
        with patch.dict(os.environ, {"OWNER_NAME": ""}, clear=True), patch("settings.load_dotenv"):
            self.assertEqual(Settings.from_env().owner_name, Settings().owner_name)

    def test_calendar_title_change_does_not_redial_the_same_event(self):
        first, _ = self.store.queue("reminder", "same-event", {"title": "Original", "startsAt": "10:00 AM"})
        repeated, fresh = self.store.queue("reminder", "same-event", {"title": "Changed", "startsAt": "10:00 AM"})
        self.assertFalse(fresh)
        self.assertEqual(first["id"], repeated["id"])

    def test_pcm_rates(self):
        data = struct.pack("<hhhh", 100, 100, 100, 100)
        self.assertEqual(len(upsample(data)), 3*len(data))
        self.assertEqual(downsample(upsample(data)), data)


class IntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_exotel_auth_and_redirect_handling(self):
        requests = []
        async def handler(request):
            requests.append(request.headers.get("Authorization"))
            if request.path.endswith("connect"):
                await request.read()
                raise web.HTTPFound("/unexpected")
            return web.json_response({"Call": {"Status": "Ringing"}})
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", handler)
        async with TestServer(app) as server, ClientSession() as session:
            provider = Exotel(session, Settings(exotel_key="key", exotel_token="token"))
            provider.url = str(server.make_url("/Calls"))
            self.assertEqual(await provider.state("one"), "ringing")
            with self.assertRaises(DialError):
                await provider.dial("stream")
        self.assertEqual(requests, ["Basic " + base64.b64encode(b"key:token").decode()] * 2)

    async def test_pin_gate_and_explicit_result(self):
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        ai, phone = AsyncMock(), AsyncMock()
        config = Settings(owner_pin="123456")
        row, _ = store.queue("blocker", "test-key", {"question": "Confidential question"})
        call = store.open_call(row["stream_key"], "sid")
        bridge = Bridge(phone, ai, store, config, {"call_sid": "sid", "stream_sid": "stream"}, call, None)
        await bridge.configure("Request the keypad PIN")
        self.assertNotIn("Confidential question", repr(ai.send_json.call_args))
        self.assertFalse(bridge.apply_tool({"name": "save_reply", "arguments": '{"answer":"Early"}'}))
        bridge.greeted = bridge.pin_ok = True
        await bridge.unlock()
        self.assertIn("Confidential question", repr(ai.send_json.call_args))
        self.assertTrue(bridge.apply_tool({"name": "save_reply", "arguments": '{"answer":"Go ahead"}'}))
        self.assertEqual(store.get(call["id"])["reply"], "Go ahead")

    async def test_malformed_tool_arguments_do_not_end_the_call(self):
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        bridge = Bridge(AsyncMock(), AsyncMock(), store, Settings(),
                        {"call_sid": "sid", "stream_sid": "stream"}, None, "+919000000001")
        for arguments in ("{", "null", "[]", None, {}):
            self.assertFalse(bridge.apply_tool({"name": "leave_message", "arguments": arguments}))
        self.assertFalse(bridge.saved)

    async def test_http_auth_deduplication_and_inbound_gate(self):
        exotel = AsyncMock()
        exotel.dial.return_value = "outbound-sid"
        config = Settings(
            owner_phone="+919000000003", owner_pin="123456", owner_token="a"*64, project_token="b"*64,
            inbound_secret="c"*64, public_origin="https://example.test", exotel_sid="fake",
            exotel_key="fake", exotel_token="fake", caller_id="04000000000", openai_key="fake",
            inbound=True, database=":memory:")
        async with TestClient(TestServer(create_app(config, exotel=exotel, schedule=False))) as http:
            self.assertEqual((await (await http.get("/health")).json())["status"], "ok")
            payload = {"project": "Demo", "question": "Can I proceed?"}
            self.assertEqual((await http.post("/api/blockers", json=payload)).status, 401)
            headers = {"Authorization": "Bearer "+config.project_token, "Idempotency-Key": "proposal-01"}
            one = await (await http.post("/api/blockers", json=payload, headers=headers)).json()
            two = await (await http.post("/api/blockers", json=payload, headers=headers)).json()
            self.assertEqual(one, two)
            exotel.dial.assert_awaited_once()
            changed = await http.post("/api/blockers", json=dict(payload, question="A different question"), headers=headers)
            self.assertEqual(changed.status, 409)
            self.assertIn("error", await changed.json())
            exotel.dial.assert_awaited_once()
            self.assertEqual((await http.get("/api/messages", headers=headers)).status, 404)
            route = "/exotel/route/"+config.inbound_secret
            for idx, status in enumerate((302, 302, 200)):
                response = await http.get(route, params={"From": "+919000000001", "CallSid": f"call-{idx:03}"},
                                          allow_redirects=False)
                self.assertEqual(response.status, status)
            # Bad stream authentication is rejected before accepting a WebSocket.
            headers = {"Authorization": "Basic "+base64.b64encode(b"exotel:wrong").decode()}
            self.assertEqual((await http.get("/voice/in", headers=headers)).status, 403)


if __name__ == "__main__":
    unittest.main()
