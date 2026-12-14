import asyncio
import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer

from eleven import ElevenLabs, ElevenLabsError, agent_config, connect_number, import_exotel, setup, tool_configs
from phone import api_origin, api_token
from receptionist import load_business, load_state, staff_available, valid_signature
from server import create_app
from settings import Settings
from storage import Store


def signature(body, secret, timestamp=None):
    timestamp = int(time.time()) if timestamp is None else timestamp
    digest = hmac.new(secret.encode(), str(timestamp).encode() + b"." + body, hashlib.sha256).hexdigest()
    return f"t={timestamp},v0={digest}"


class Fixtures:
    def configure(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.profile = self.folder / "business.json"
        self.profile.write_text(Path("examples/business.json").read_text())
        self.config = Settings(owner_token="a" * 64, project_token="b" * 64, public_origin="https://example.test",
            elevenlabs_enabled=True, elevenlabs_tool_token="d" * 64, elevenlabs_agent_id="agent_demo",
            elevenlabs_key="test-api-key", elevenlabs_webhook_secret="test-webhook-secret",
            elevenlabs_state=str(self.folder / "state.json"), business_profile=str(self.profile),
            database=str(self.folder / "calls.sqlite"), transfer_phone="+919000000003")
        self.headers = {"X-Assistant-Token": self.config.elevenlabs_tool_token,
                        "X-Agent-Id": "agent_demo", "X-Conversation-Id": "conv_demo"}
        self.owner = {"Authorization": "Bearer " + self.config.owner_token}


class ReceptionistTests(Fixtures, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.configure()
        self.client = TestClient(TestServer(create_app(self.config, schedule=False)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_business_lookup_authentication_and_live_updates(self):
        path = "/elevenlabs/tools/business"
        self.assertEqual((await self.client.get(path)).status, 401)
        self.assertEqual((await self.client.get(path, headers=self.owner)).status, 401)
        self.assertEqual((await self.client.get(path, headers=dict(self.headers, **{"X-Agent-Id": "someone_else"}))).status, 403)
        self.assertEqual((await self.client.get(path, headers=dict(self.headers, **{"X-Conversation-Id": ""}))).status, 400)
        response = await self.client.get(path, headers=self.headers)
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["business"]["name"], "Demo Business")
        business = json.loads(self.profile.read_text())
        business["name"] = "Updated business"
        self.profile.write_text(json.dumps(business))
        self.assertEqual((await (await self.client.get(path, headers=self.headers)).json())["business"]["name"], "Updated business")
        self.profile.write_text("invalid json")
        self.assertEqual((await self.client.get(path, headers=self.headers)).status, 503)

    async def test_callback_validation_deduplication_correction_and_resolution(self):
        path = "/elevenlabs/tools/callback"
        body = {"name": "Caller", "phone": "+919000000001", "reason": "Arrange a visit", "confirmed": True}
        for invalid in ([], dict(body, confirmed=False), dict(body, confirmed="true"), dict(body, phone=123), dict(body, reason="")):
            self.assertEqual((await self.client.post(path, json=invalid, headers=self.headers)).status, 400)
        async def save(payload):
            return await (await self.client.post(path, json=payload, headers=self.headers)).json()
        first, duplicate = await asyncio.gather(save(body), save(body))
        self.assertEqual(first["callback_id"], duplicate["callback_id"])
        corrected = dict(body, phone="+919000000002")
        self.assertEqual((await save(corrected))["callback_id"], first["callback_id"])
        rows = (await (await self.client.get("/api/callbacks", headers=self.owner)).json())["callbacks"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["phone"], corrected["phone"])
        self.assertEqual((await self.client.get("/api/callbacks", headers={"Authorization": "Bearer " + self.config.project_token})).status, 404)
        response = await self.client.post("/api/callbacks/" + first["callback_id"] + "/resolve", headers=self.owner)
        self.assertEqual((await response.json())["state"], "resolved")
        self.assertEqual((await save(corrected))["status"], "resolved")
        self.assertEqual((await self.client.post(path, json=body, headers=self.headers)).status, 409)

    async def test_signed_post_call_is_idempotent_and_accepts_large_transcripts(self):
        event = {"type": "post_call_transcription", "data": {"agent_id": "agent_demo", "conversation_id": "conv_demo",
            "status": "done", "analysis": {"transcript_summary": "Requested a visit"},
            "transcript": [{"message": "long conversation " * 2000}]}}
        body = json.dumps(event).encode()
        headers = {"ElevenLabs-Signature": signature(body, self.config.elevenlabs_webhook_secret)}
        for duplicate in (False, True):
            response = await self.client.post("/elevenlabs/post-call", data=body, headers=headers)
            self.assertEqual(response.status, 200)
            self.assertEqual((await response.json())["duplicate"], duplicate)
        self.assertEqual((await self.client.post("/elevenlabs/post-call", data=body + b" ", headers=headers)).status, 401)
        self.assertEqual((await self.client.post("/elevenlabs/post-call", data=body)).status, 401)
        rows = (await (await self.client.get("/api/conversations", headers=self.owner)).json())["conversations"]
        self.assertEqual(len(rows), 1)
        self.assertNotIn("transcript", rows[0])
        self.assertEqual(rows[0]["summary"], "Requested a visit")

    async def test_failed_call_and_nullable_analysis_are_recorded(self):
        for extra, kind in (({"status": None, "failure_reason": "busy"}, "call_initiation_failure"),
                            ({"status": "done", "analysis": {"transcript_summary": None}}, "post_call_transcription")):
            data = {"agent_id": "agent_demo", "conversation_id": "conv_" + kind, **extra}
            body = json.dumps({"type": kind, "data": data}).encode()
            headers = {"ElevenLabs-Signature": signature(body, self.config.elevenlabs_webhook_secret)}
            response = await self.client.post("/elevenlabs/post-call", data=body, headers=headers)
            self.assertEqual(response.status, 200)
        rows = (await (await self.client.get("/api/conversations", headers=self.owner)).json())["conversations"]
        self.assertEqual({r["status"] for r in rows}, {"busy", "done"})
        self.assertTrue(all(r["summary"] == "" for r in rows))

    async def test_foreign_agent_webhook_is_ignored_and_bad_data_is_rejected(self):
        for event, status in (({"type": "post_call_transcription", "data": {"agent_id": "foreign"}}, 200),
                              ([], 400), ({"type": "post_call_transcription", "data": {"agent_id": "agent_demo"}}, 400)):
            payload = json.dumps(event).encode()
            response = await self.client.post("/elevenlabs/post-call", data=payload,
                headers={"ElevenLabs-Signature": signature(payload, self.config.elevenlabs_webhook_secret)})
            self.assertEqual(response.status, status)

    async def test_elevenlabs_operates_without_openai_or_exotel_credentials(self):
        data = await (await self.client.get("/api/settings", headers=self.owner)).json()
        self.assertTrue(data["elevenlabs"]["toolsReady"])
        self.assertFalse(data["outboundReady"])
        self.assertFalse(data["inboundReady"])
        self.assertEqual((await self.client.post("/api/test-call", headers=self.owner)).status, 503)

    async def test_callback_pagination_keeps_older_requests_accessible(self):
        store = Store(self.config.database)
        try:
            for number in range(105):
                store.save_callback(f"conv_{number}", "Caller", "+919000000001", "Visit")
        finally:
            store.db.close()
        first = await (await self.client.get("/api/callbacks", headers=self.owner)).json()
        second = await (await self.client.get("/api/callbacks?offset=" + str(first["nextOffset"]), headers=self.owner)).json()
        self.assertEqual(len(first["callbacks"]), 100)
        self.assertEqual(len(second["callbacks"]), 5)
        self.assertIsNone(second["nextOffset"])
        self.assertEqual(len({item["id"] for item in first["callbacks"] + second["callbacks"]}), 105)
        self.assertEqual((await self.client.get("/api/callbacks?offset=-1", headers=self.owner)).status, 400)


class ConfigurationTests(Fixtures, unittest.TestCase):
    def setUp(self):
        self.configure()

    def test_staff_hours_boundaries_overnight_and_holidays(self):
        profile = load_business(self.profile)
        for at, expected in (("2026-12-07T08:59:00+05:30", False), ("2026-12-07T09:00:00+05:30", True),
                             ("2026-12-07T18:00:00+05:30", False), ("2026-12-12T10:00:00+05:30", False)):
            self.assertEqual(staff_available(profile, datetime.fromisoformat(at)), expected)
        profile["staff_hours"] = {"monday": [["22:00", "02:00"]]}
        self.assertTrue(staff_available(profile, datetime.fromisoformat("2026-12-08T01:00:00+05:30")))
        profile["closed_dates"] = ["2026-12-08"]
        self.assertFalse(staff_available(profile, datetime.fromisoformat("2026-12-08T01:00:00+05:30")))

    def test_signatures_timestamp_rotation_and_tampering(self):
        payload, secret, now = b'{"data":{}}', "test-secret", 10000
        self.assertTrue(valid_signature(payload, signature(payload, secret, now), secret, now))
        self.assertTrue(valid_signature(payload, "v0=" + "0" * 64 + "," + signature(payload, secret, now), secret, now))
        for timestamp in (now - 1801, now + 301):
            self.assertFalse(valid_signature(payload, signature(payload, secret, timestamp), secret, now))
        for header in ("", "t=abc,v0=x", "t=10000,t=10000,v0=x", "t=10000,v0=☃"):
            self.assertFalse(valid_signature(payload, header, secret, now))
        self.assertFalse(valid_signature(payload, signature(payload, secret, now), "another-secret", now))

    def test_admin_status_uses_owner_token_when_both_tokens_exist(self):
        with patch.dict(os.environ, {"OWNER_API_TOKEN": "owner", "PROJECT_API_TOKEN": "project"}, clear=True):
            self.assertEqual(api_token("status"), "owner")
            self.assertEqual(api_token("blocker"), "project")
            self.assertEqual(api_token("callbacks"), "owner")

    def test_render_and_local_cli_pick_up_the_deployed_origins(self):
        env = {"PORT": "10000", "CALL_ASSISTANT_URL": "", "PUBLIC_ORIGIN": "",
               "RENDER_EXTERNAL_URL": "https://demo.onrender.com/"}
        with patch.dict(os.environ, env, clear=True), patch("settings.load_dotenv"):
            self.assertEqual(api_origin(), "http://127.0.0.1:10000")
            self.assertEqual(Settings.from_env().public_origin, "https://demo.onrender.com")
            os.environ.update(CALL_ASSISTANT_URL="https://client.example/", PUBLIC_ORIGIN="https://client.example")
            self.assertEqual(api_origin(), "https://client.example")
            self.assertEqual(Settings.from_env().public_origin, api_origin())

    def test_tools_bind_identity_and_keep_credentials_out_of_configuration(self):
        configs = tool_configs(self.config, "secret_reference")
        serialized = json.dumps(configs)
        self.assertNotIn(self.config.elevenlabs_tool_token, serialized)
        self.assertNotIn(self.config.elevenlabs_key, serialized)
        self.assertEqual(configs["request_callback"]["api_schema"]["request_headers"]["X-Conversation-Id"],
                         {"variable_name": "system__conversation_id"})
        agent = agent_config(self.config, load_business(self.profile), ["tool_one", "tool_two"])
        rules = agent["conversation_config"]["agent"]["prompt"]["built_in_tools"]["transfer_to_number"]["params"]["transfer_rules"]
        for provider in rules[0]["provider_configs"]:
            self.assertEqual(provider["config"]["transfer_destination"]["destination"], self.config.transfer_phone)

    def test_existing_database_survives_migration_and_callbacks_persist(self):
        store = Store(self.config.database)
        store.save_message("legacy-call", "+919000000001", "Old caller", "Existing message")
        saved = store.save_callback("conv_one", "Caller", "+919000000001", "Visit")
        store.db.close()
        store = Store(self.config.database)
        self.addCleanup(store.db.close)
        self.assertEqual(len(store.messages()), 1)
        self.assertEqual(store.callbacks()[0]["id"], saved["id"])


class ProvisioningTests(Fixtures, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.configure()
        self.config = replace(self.config, elevenlabs_agent_id="")

    async def test_setup_can_resume_after_partial_failure_and_update_without_duplicates(self):
        api = SimpleNamespace(request=AsyncMock(side_effect=[{"secret_id": "secret_one"}, {"id": "tool_one"}, ElevenLabsError("temporary failure")]))
        with self.assertRaises(ElevenLabsError):
            await setup(self.config, api)
        state = load_state(self.config)
        self.assertEqual(state["tool_ids"], {"get_business_info": "tool_one"})
        self.assertFalse(Path(self.config.elevenlabs_state + ".lock").exists())
        api.request = AsyncMock(side_effect=[{}, {"id": "tool_two"}, {"agent_id": "agent_new"}])
        result = await setup(self.config, api)
        self.assertEqual(result["agent_id"], "agent_new")
        self.assertEqual([call.args[:2] for call in api.request.call_args_list],
                         [("PATCH", "tools/tool_one"), ("POST", "tools"), ("POST", "agents/create")])
        api.request = AsyncMock(return_value={})
        await setup(self.config, api)
        self.assertEqual([call.args[0] for call in api.request.call_args_list], ["PATCH", "PATCH", "PATCH"])

    async def test_connect_number_preserves_a_different_agent_assignment(self):
        config = replace(self.config, elevenlabs_agent_id="agent_demo")
        api = SimpleNamespace(request=AsyncMock(return_value={"phone_number_id": "phone_one",
                                                             "assigned_agent": {"agent_id": "another_agent"}}))
        with self.assertRaises(ValueError):
            await connect_number(config, api, "phone_one")
        api.request.assert_awaited_once()

    async def test_number_connection_verifies_assignment_and_skips_reassignment(self):
        config = replace(self.config, elevenlabs_agent_id="agent_demo")
        assigned = {"phone_number_id": "phone_one", "assigned_agent": {"agent_id": "agent_demo"}}
        api = SimpleNamespace(request=AsyncMock(return_value=assigned))
        result = await connect_number(config, api, "phone_one")
        self.assertEqual(result["agent_id"], "agent_demo")
        api.request.assert_awaited_once_with("GET", "phone-numbers/phone_one")
        api.request = AsyncMock(return_value={"phone_number_id": "phone_one", "assigned_agent": None})
        with self.assertRaisesRegex(ElevenLabsError, "assignment"):
            await connect_number(config, api, "phone_one")

    async def test_number_lookup_rejects_a_different_number_before_writing(self):
        config = replace(self.config, elevenlabs_agent_id="agent_demo")
        api = SimpleNamespace(request=AsyncMock(return_value={"phone_number_id": "someone_else"}))
        with self.assertRaisesRegex(ElevenLabsError, "lookup"):
            await connect_number(config, api, "phone_one")
        api.request.assert_awaited_once_with("GET", "phone-numbers/phone_one")

    async def test_partial_update_response_uses_agent_filtered_number_list(self):
        config = replace(self.config, elevenlabs_agent_id="agent_demo")
        number = {"phone_number_id": "phone_one"}
        api = SimpleNamespace(request=AsyncMock(side_effect=[dict(number, assigned_agent=None), number, [number]]))
        result = await connect_number(config, api, "phone_one")
        self.assertEqual(result, {"phone_number_id": "phone_one", "agent_id": "agent_demo"})
        self.assertEqual([c.args[0] for c in api.request.call_args_list], ["GET", "PATCH", "GET"])
        api.request.assert_awaited_with("GET", "phone-numbers?agent_id=agent_demo")

    async def test_missing_or_contradictory_verification_never_retries_assignment(self):
        config = replace(self.config, elevenlabs_agent_id="agent_demo")
        number = {"phone_number_id": "phone_one"}
        for listed in ([], [{"phone_number_id": "another_number"}], [dict(number, assigned_agent=None)],
                       [dict(number, assigned_agent={"agent_id": "other"})]):
            api = SimpleNamespace(request=AsyncMock(side_effect=[dict(number, assigned_agent=None), number, listed]))
            with self.assertRaisesRegex(ElevenLabsError, "assignment"):
                await connect_number(config, api, "phone_one")
            self.assertEqual([c.args[0] for c in api.request.call_args_list], ["GET", "PATCH", "GET"])

    async def test_existing_exotel_import_is_reused(self):
        config = replace(self.config, elevenlabs_agent_id="agent_demo", caller_id="+914012345678",
                         exotel_sid="test", exotel_key="test", exotel_token="test", exotel_app_id="1234")
        existing = {"provider": "exotel", "phone_number": config.caller_id, "phone_number_id": "phone_one"}
        assigned = dict(existing, assigned_agent={"agent_id": "agent_demo"})
        api = SimpleNamespace(request=AsyncMock(side_effect=[[existing], existing, assigned]))
        result = await import_exotel(config, api)
        self.assertEqual(result["phone_number_id"], "phone_one")
        self.assertEqual([call.args[0] for call in api.request.call_args_list], ["GET", "GET", "PATCH"])

    async def test_http_client_authentication_and_redirect_rejection(self):
        seen = []
        async def handler(request):
            seen.append((request.method, request.path, request.headers.get("xi-api-key")))
            if request.path.endswith("redirect"):
                raise web.HTTPFound("/leaked")
            return web.json_response({"agent_id": "agent_test"})
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", handler)
        async with TestServer(app) as server, ClientSession() as session:
            config = SimpleNamespace(elevenlabs_origin=str(server.make_url("")).rstrip("/"), elevenlabs_key="test-key")
            api = ElevenLabs(session, config)
            self.assertEqual((await api.request("POST", "agents/create", {"conversation_config": {}}))["agent_id"], "agent_test")
            with self.assertRaises(ElevenLabsError):
                await api.request("GET", "redirect")
        self.assertEqual(seen, [("POST", "/v1/convai/agents/create", "test-key"), ("GET", "/v1/convai/redirect", "test-key")])


if __name__ == "__main__":
    unittest.main()
