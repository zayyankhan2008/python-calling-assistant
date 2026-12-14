"""Business tools and signed post-call events for a hosted ElevenLabs agent."""

import hashlib
import hmac
import json
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp import web

from settings import phone_number
from storage import RequestConflict

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,128}")


def load_state(config):
    path = Path(config.elevenlabs_state)
    if not path.exists():
        return {}
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict):
        raise ValueError("ElevenLabs state must be a JSON object")
    if state.get("api_origin", config.elevenlabs_origin) != config.elevenlabs_origin:
        raise ValueError("ElevenLabs state belongs to another region. Use a separate state path.")
    return state


def agent_id(config):
    return config.elevenlabs_agent_id or load_state(config).get("agent_id", "")


def text_field(body, name, limit, *, required=True):
    value = body.get(name, "")
    if value is None and not required:
        return ""
    if not isinstance(value, str) or len(value.strip()) > limit or (required and not value.strip()):
        raise ValueError("Invalid " + name)
    return value.strip()


def minute_of_day(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise ValueError("Staff hours must use HH:MM in 24-hour time")
    hours, minutes = map(int, value.split(":"))
    return hours * 60 + minutes


def load_business(path):
    with Path(path).open("r", encoding="utf-8") as source:
        content = source.read(65537)
    if len(content) > 65536:
        raise ValueError("Business profile must be at most 64 KiB of text")
    profile = json.loads(content)
    if not isinstance(profile, dict):
        raise ValueError("Business profile must be a JSON object")
    result = {"name": text_field(profile, "name", 100)}
    for field in ("description", "address", "opening_hours", "callback_policy"):
        result[field] = text_field(profile, field, 2000, required=False)
    for field, keys in (("services", ("name", "details", "price")), ("faqs", ("question", "answer"))):
        rows = profile.get(field, [])
        if not isinstance(rows, list) or len(rows) > 100 or any(not isinstance(row, dict) for row in rows):
            raise ValueError("Invalid " + field)
        result[field] = [{key: text_field(row, key, 2000, required=key != "price") for key in keys} for row in rows]
    hours = profile.get("staff_hours", {})
    if not isinstance(hours, dict) or set(hours) - set(WEEKDAYS):
        raise ValueError("staff_hours must use lowercase weekday names")
    for periods in hours.values():
        if not isinstance(periods, list) or len(periods) > 8:
            raise ValueError("Invalid staff hours")
        for period in periods:
            if not isinstance(period, list) or len(period) != 2:
                raise ValueError("Each staff period must contain a start and end time")
            if minute_of_day(period[0]) == minute_of_day(period[1]):
                raise ValueError("Staff periods must have different start and end times")
    closed = profile.get("closed_dates", [])
    if not isinstance(closed, list) or len(closed) > 366:
        raise ValueError("Invalid closed_dates")
    for day in closed:
        if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day:
            raise ValueError("closed_dates must use YYYY-MM-DD")
    result.update(staff_hours=hours, closed_dates=closed)
    return result


def staff_available(profile, local_time):
    today = local_time.date()
    if today.isoformat() in profile["closed_dates"]:
        return False
    minute = local_time.hour * 60 + local_time.minute
    for offset in (0, 1):
        day = today - timedelta(days=offset)
        if day.isoformat() in profile["closed_dates"]:
            continue
        for start, end in profile["staff_hours"].get(WEEKDAYS[day.weekday()], []):
            start, end = minute_of_day(start), minute_of_day(end)
            if offset == 0 and (start <= minute < end or (end < start and minute >= start)):
                return True
            if offset == 1 and end < start and minute < end:
                return True
    return False


def valid_signature(payload, header, secret, now=None):
    if not secret:
        return False
    parts = [part.strip().partition("=") for part in header.split(",")]
    timestamps = [value for key, _, value in parts if key == "t"]
    signatures = [value for key, _, value in parts if key == "v0"]
    if len(timestamps) != 1 or not re.fullmatch(r"[0-9]{1,12}", timestamps[0]):
        return False
    now = time.time() if now is None else now
    age = now - int(timestamps[0])
    if age > 1800 or age < -300:
        return False
    digest = hmac.new(secret.encode(), timestamps[0].encode() + b"." + payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(digest, signature) for signature in signatures
               if re.fullmatch(r"[a-fA-F0-9]{64}", signature))


def json_result(data, status=200):
    return web.json_response(data, status=status, headers={"Cache-Control": "no-store"})


class Receptionist:
    def __init__(self, config, store):
        self.config, self.store = config, store

    def status(self):
        missing = []
        for name, value in (("ENABLE_ELEVENLABS", self.config.elevenlabs_enabled),
                            ("OWNER_API_TOKEN", self.config.owner_token),
                            ("ELEVENLABS_TOOL_TOKEN", self.config.elevenlabs_tool_token),
                            ("PUBLIC_ORIGIN", self.config.public_origin)):
            if not value:
                missing.append(name)
        try:
            load_business(self.config.business_profile)
        except (OSError, ValueError):
            missing.append("valid BUSINESS_PROFILE_PATH")
        try:
            if not agent_id(self.config):
                missing.append("provisioned ElevenLabs agent")
        except (OSError, ValueError):
            missing.append("valid ELEVENLABS_STATE_PATH")
        return {"toolsReady": not missing, "missing": missing,
                "postCallWebhookConfigured": bool(self.config.elevenlabs_webhook_secret)}

    async def tool(self, request):
        config = self.config
        if not config.elevenlabs_enabled:
            raise web.HTTPNotFound()
        supplied = request.headers.get("X-Assistant-Token", "")
        if not config.elevenlabs_tool_token or not hmac.compare_digest(supplied.encode(), config.elevenlabs_tool_token.encode()):
            return json_result({"error": "Tool authentication required"}, 401)
        try:
            expected_agent = agent_id(config)
        except (OSError, ValueError):
            return json_result({"error": "Agent configuration is unavailable"}, 503)
        if not expected_agent:
            return json_result({"error": "Provision the ElevenLabs agent first"}, 503)
        if request.headers.get("X-Agent-Id") != expected_agent:
            return json_result({"error": "Unexpected agent"}, 403)
        conversation_id = request.headers.get("X-Conversation-Id", "")
        if not IDENTIFIER.fullmatch(conversation_id):
            return json_result({"error": "Conversation ID required"}, 400)
        tool = request.match_info["tool"]
        if tool == "business" and request.method == "GET":
            try:
                profile = load_business(config.business_profile)
            except (OSError, ValueError):
                return json_result({"error": "Business information is temporarily unavailable"}, 503)
            local_time = datetime.now(ZoneInfo(config.time_zone))
            return json_result({"business": profile, "local_time": local_time.isoformat(),
                                "transfer_available": bool(config.transfer_phone) and staff_available(profile, local_time)})
        if tool != "callback" or request.method != "POST":
            raise web.HTTPNotFound()
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("Expected a JSON object")
            name = text_field(body, "name", 100)
            reason = text_field(body, "reason", 1000)
            phone = phone_number(body.get("phone"))
            if not phone:
                raise ValueError("A valid callback phone number is required")
            if body.get("confirmed") is not True:
                raise ValueError("Read back the name, number and request and obtain the caller's confirmation first")
            callback = self.store.save_callback(conversation_id, name, phone, reason)
        except RequestConflict as exc:
            return json_result({"error": str(exc)}, 409)
        except (TypeError, ValueError) as exc:
            return json_result({"error": str(exc)}, 400)
        return json_result({"saved": True, "callback_id": callback["id"], "status": callback["state"],
                            "message": "The request is saved in the staff inbox. A callback time has not been confirmed."})

    async def post_call(self, request):
        config = self.config
        if not config.elevenlabs_enabled:
            raise web.HTTPNotFound()
        if not config.elevenlabs_webhook_secret:
            return json_result({"error": "Post-call webhook is unconfigured"}, 503)
        payload = await request.clone(client_max_size=1048576).read()
        if not valid_signature(payload, request.headers.get("ElevenLabs-Signature", ""), config.elevenlabs_webhook_secret):
            return json_result({"error": "Invalid webhook signature"}, 401)
        try:
            event = json.loads(payload)
            if not isinstance(event, dict) or not isinstance(event.get("data"), dict):
                raise ValueError("Expected a webhook object with data")
            data = event["data"]
            expected_agent = agent_id(config)
            if not expected_agent:
                return json_result({"error": "Provision the ElevenLabs agent first"}, 503)
            if data.get("agent_id") != expected_agent or event.get("type") not in ("post_call_transcription", "call_initiation_failure"):
                return json_result({"received": True, "ignored": True})
            conversation_id = data.get("conversation_id")
            if not isinstance(conversation_id, str) or not IDENTIFIER.fullmatch(conversation_id):
                raise ValueError("Invalid conversation ID")
            analysis = data.get("analysis") or {}
            if not isinstance(analysis, dict):
                raise ValueError("Invalid call analysis")
            summary = text_field(analysis, "transcript_summary", 8000, required=False)
            status = text_field(data, "status", 100, required=False) or text_field(data, "failure_reason", 100, required=False)
            added = self.store.record_conversation(conversation_id, event["type"], expected_agent, summary, status, time.time())
        except (TypeError, ValueError):
            return json_result({"error": "Invalid post-call payload"}, 400)
        return json_result({"received": True, "duplicate": not added})
