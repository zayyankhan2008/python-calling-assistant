import asyncio
import hmac
import logging
import os
import re
import time
from contextlib import suppress
from datetime import datetime, timezone

from aiohttp import ClientError, ClientSession, ClientTimeout, web

from providers import Calendar, DialError, Exotel
from receptionist import Receptionist
from settings import Settings, phone_number
from storage import RequestConflict, Store
from voice import voice_stream

LOG = logging.getLogger(__name__)
BEFORE_CONNECT = ("dialing", "ringing")
TERMINAL = {"completed": "unverified", "failed": "failed", "canceled": "failed",
            "busy": "busy", "no-answer": "no_answer", "no_answer": "no_answer"}


def secure_compare(a, b):
    return bool(b) and hmac.compare_digest(a.encode(), b.encode())


def json_response(payload, status=200):
    return web.json_response(payload, status=status, headers={"Cache-Control": "no-store"})


def call_status(row):
    return {"id": row["id"], "kind": row["kind"], "state": row["state"], "reply": row["reply"],
            "createdAt": datetime.fromtimestamp(row["created"], timezone.utc).isoformat()}


class Service:
    def __init__(self, config, store, http, exotel=None, calendar=None):
        self.config, self.store, self.http = config, store, http
        self.exotel = exotel or Exotel(http, config)
        self.calendar = calendar or Calendar(http, config)
        self.receptionist = Receptionist(config, store)
        self.calendar_status = "pending" if config.calendar_ids and config.google_key else "unconfigured"

    async def dial(self, kind, key, details):
        row, fresh = self.store.queue(kind, key, details)
        if fresh:
            try:
                sid = await self.exotel.dial(row["stream_key"])
                self.store.attach_sid(row["id"], sid)
            except DialError as exc:
                definite = 400 <= exc.status < 500 and exc.status != 408
                self.store.set_state(row["id"], "failed" if definite else "unknown", BEFORE_CONNECT)
                LOG.warning("Exotel rejected a dial request with HTTP %d", exc.status)
            except (TimeoutError, ClientError, ValueError, TypeError, KeyError):
                self.store.set_state(row["id"], "unknown", BEFORE_CONNECT)
                LOG.warning("Call acceptance is unknown. No automatic retry.")
        return call_status(self.store.get(row["id"]))

    async def sync(self):
        pending = self.store.pending()
        if not self.config.outbound_ready:
            return
        async def reconcile(row):
            try:
                status = TERMINAL.get(await self.exotel.state(row["sid"]))
                if status:
                    self.store.set_state(row["id"], status, ("ringing",))
            except (TimeoutError, ClientError, ValueError):
                return
        await asyncio.gather(*(reconcile(row) for row in pending))
        if self.calendar_status == "unconfigured":
            return
        now = time.time()
        success = True
        for calendar_id in self.config.calendar_ids:
            try:
                async for key, details in self.calendar.due(calendar_id, now):
                    await self.dial("reminder", key, details)
            except (TimeoutError, ClientError, OSError, ValueError, KeyError):
                success = False
                LOG.warning("Calendar sync failed. Verify Calendar API access and credentials.")
        self.calendar_status = "ok" if success else "sync_error"

    async def poll(self):
        while True:
            try:
                await self.sync()
            except Exception:
                LOG.warning("A polling cycle failed.")
            await asyncio.sleep(30)

    async def gate(self, request):
        config = self.config
        if not config.inbound_ready or not secure_compare(request.match_info["secret"], config.inbound_secret):
            raise web.HTTPNotFound()
        sid = request.query.get("CallSid", "")
        number = phone_number(request.query.get("From") or request.query.get("CallFrom"))
        direction = request.query.get("Direction", "").lower()
        allowed = (number and number not in (config.owner_phone, phone_number(config.caller_id))
                   and re.fullmatch(r"[A-Za-z0-9_-]{6,128}", sid)
                   and direction in ("", "incoming", "inbound", "inbound-dial")
                   and self.store.count_attempt(sid, number, config.inbound_secret, config.attempts, config.window))
        return web.Response(status=200 if allowed else 302, headers={"Cache-Control": "no-store"})

    async def api(self, request):
        scheme, _, header = request.headers.get("Authorization", "").partition(" ")
        owner = scheme.lower() == "bearer" and secure_compare(header, self.config.owner_token)
        project = scheme.lower() == "bearer" and secure_compare(header, self.config.project_token)
        if not (owner or project):
            return json_response({"error": "API token required"}, 401)
        route = request.match_info["route"]
        if request.method == "GET":
            if route == "settings" and owner:
                return json_response({"outboundReady": self.config.outbound_ready, "inboundReady": self.config.inbound_ready,
                    "calendarReady": self.calendar_status != "unconfigured", "calendarStatus": self.calendar_status,
                    "elevenlabs": self.receptionist.status()})
            if route == "messages" and owner:
                return json_response({"messages": self.store.messages()})
            if route == "callbacks" and owner:
                offset = request.query.get("offset", "0")
                if not re.fullmatch(r"[0-9]{1,9}", offset):
                    return json_response({"error": "offset must be a nonnegative integer"}, 400)
                offset = int(offset)
                rows = self.store.callbacks(offset)
                return json_response({"callbacks": rows[:100], "nextOffset": offset + 100 if len(rows) > 100 else None})
            if route == "conversations" and owner:
                return json_response({"conversations": self.store.conversations()})
            if re.fullmatch(r"calls/[a-f0-9-]{36}", route):
                row = self.store.get(route.split("/")[1])
                if row and (owner or row["kind"] == "blocker"):
                    return json_response(call_status(row))
        if owner and request.method == "POST" and re.fullmatch(r"callbacks/[a-f0-9-]{36}/resolve", route):
            result = self.store.resolve_callback(route.split("/")[1])
            return json_response(dict(result)) if result else json_response({"error": "Callback unavailable"}, 404)
        if request.method != "POST" or (route != "blockers" and not (route == "test-call" and owner)):
            return json_response({"error": "Route unavailable"}, 404)
        if not self.config.outbound_ready:
            return json_response({"error": "Outbound calling is unconfigured"}, 503)
        key = request.headers.get("Idempotency-Key", "")
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{8,100}", key):
            return json_response({"error": "Idempotency-Key must be 8 to 100 allowed characters"}, 400)
        if route == "test-call":
            return json_response(await self.dial("test", key, {}))
        try:
            body = await request.json()
        except (ValueError, TypeError):
            body = None
        if not isinstance(body, dict):
            return json_response({"error": "Expected a JSON object"}, 400)
        details = {}
        for name, limit in (("project", 100), ("question", 500), ("context", 550)):
            value = body.get(name, "")
            if not isinstance(value, str) or len(value.strip()) > limit or (name != "context" and not value.strip()):
                return json_response({"error": "Invalid " + name}, 400)
            details[name] = value.strip()
        try:
            return json_response(await self.dial("blocker", key, details))
        except RequestConflict as exc:
            return json_response({"error": str(exc)}, 409)


def create_app(config=None, *, exotel=None, calendar=None, schedule=True):
    config = config or Settings.from_env()
    app = web.Application(client_max_size=8192)
    state = web.AppKey("service", Service)

    async def lifecycle(a):
        store = Store(config.database)
        try:
            async with ClientSession(timeout=ClientTimeout(total=12)) as session:
                # WebSocket receive time is controlled by voice_stream.
                service = Service(config, store, session, exotel=exotel, calendar=calendar)
                a[state] = service
                poller = asyncio.create_task(service.poll()) if schedule else None
                try:
                    yield
                finally:
                    if poller:
                        poller.cancel()
                        with suppress(asyncio.CancelledError):
                            await poller
        finally:
            store.db.close()

    async def health(request):
        return json_response({"status": "ok"})

    async def gate(request):
        return await request.app[state].gate(request)

    async def api(request):
        return await request.app[state].api(request)

    async def voice(request):
        return await voice_stream(request, request.app[state])

    async def elevenlabs_tool(request):
        return await request.app[state].receptionist.tool(request)

    async def elevenlabs_post_call(request):
        return await request.app[state].receptionist.post_call(request)

    app.cleanup_ctx.append(lifecycle)
    app.router.add_get("/health", health)
    app.router.add_get("/exotel/route/{secret}", gate)
    app.router.add_get("/voice/{direction:in|out}", voice)
    app.router.add_route("*", "/elevenlabs/tools/{tool}", elevenlabs_tool)
    app.router.add_post("/elevenlabs/post-call", elevenlabs_post_call)
    app.router.add_route("*", "/api/{route:.+}", api)
    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    web.run_app(create_app(), host=os.getenv("HOST", "127.0.0.1"),
                port=int(os.getenv("PORT", "8787")), access_log=None)
