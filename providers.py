import base64
import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from aiohttp import FormData, encode_basic_auth
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding


class DialError(Exception):
    def __init__(self, status):
        self.status = status


class Exotel:
    def __init__(self, session, config):
        self.session, self.config = session, config
        host = "api.in.exotel.com" if config.exotel_region == "in" else "api.exotel.com"
        self.url = f"https://{host}/v1/Accounts/{quote(config.exotel_sid, safe='')}/Calls"
        self.headers = {"Authorization": encode_basic_auth(config.exotel_key, config.exotel_token),
                        "Accept": "application/json"}

    async def dial(self, stream_key):
        query = urlencode({"key": stream_key, "sample-rate": 8000})
        origin = self.config.public_origin.removeprefix("https://")
        form = FormData(default_to_multipart=True)
        for key, value in {
            "From": self.config.owner_phone, "CallerId": self.config.caller_id,
            "StreamUrl": f"wss://{origin}/voice/out?{query}", "StreamType": "bidirectional",
            "Record": "false", "TimeLimit": "150",
        }.items():
            form.add_field(key, value)
        async with self.session.post(self.url + "/connect", data=form,
                                     headers=self.headers, allow_redirects=False) as res:
            if not 200 <= res.status < 300:
                raise DialError(res.status)
            return (await res.json(content_type=None))["Call"]["Sid"]

    async def state(self, sid):
        async with self.session.get(self.url + "/" + quote(sid, safe="") + ".json",
                                    headers=self.headers, allow_redirects=False) as res:
            if not 200 <= res.status < 300:
                return None
            return (await res.json(content_type=None)).get("Call", {}).get("Status", "").lower()


def b64url(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def calendar_time(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


class Calendar:
    def __init__(self, session, config):
        self.session, self.config = session, config
        self.token, self.expiry = "", 0

    async def _access(self):
        now = int(time.time())
        if self.expiry > now:
            return self.token
        key = json.loads(Path(self.config.google_key).read_text(encoding="utf-8"))
        endpoint = "https://oauth2.googleapis.com/token"
        claims = {"iss": key["client_email"], "aud": endpoint, "iat": now, "exp": now + 3600,
                  "scope": "https://www.googleapis.com/auth/calendar.events.readonly"}
        header = b64url(b'{"typ":"JWT","alg":"RS256"}')
        jwt = (header + "." + b64url(json.dumps(claims).encode())).encode()
        private = serialization.load_pem_private_key(key["private_key"].encode(), password=None)
        signature = private.sign(jwt, padding.PKCS1v15(), hashes.SHA256())
        form = {"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": jwt.decode() + "." + b64url(signature)}
        async with self.session.post(endpoint, data=form, allow_redirects=False) as res:
            res.raise_for_status()
            data = await res.json()
        self.token, self.expiry = data["access_token"], now + int(data["expires_in"]) - 60
        return self.token

    async def due(self, calendar, now):
        token = await self._access()
        url = "https://www.googleapis.com/calendar/v3/calendars/" + quote(calendar, safe="") + "/events"
        latest = now + self.config.lead
        earliest = latest - 120
        params = {"timeMin": calendar_time(earliest), "timeMax": calendar_time(latest+1),
                  "singleEvents": "true", "showDeleted": "false", "orderBy": "startTime",
                  "fields": "nextPageToken,items(id,summary,start,status,visibility,transparency,eventType,attendees(self,responseStatus))"}
        while True:
            async with self.session.get(url, params=params, headers={"Authorization": "Bearer " + token},
                                        allow_redirects=False) as res:
                if res.status == 401:
                    self.expiry = 0
                res.raise_for_status()
                page = await res.json()
            for event in page.get("items", []):
                reminder = format_reminder(event, calendar, earliest, latest, self.config.time_zone)
                if reminder:
                    yield reminder
            if not page.get("nextPageToken"):
                break
            params["pageToken"] = page["nextPageToken"]


def format_reminder(event, calendar, earliest, latest, zone):
    raw = event.get("start", {}).get("dateTime")
    if not event.get("id") or not raw or event.get("status") == "cancelled":
        return None
    if event.get("transparency") == "transparent" or event.get("eventType") in {"birthday", "workingLocation", "outOfOffice"}:
        return None
    if any(a.get("self") and a.get("responseStatus") == "declined" for a in event.get("attendees", [])):
        return None
    starts = datetime.fromisoformat(raw)
    if starts.tzinfo is None or not earliest <= starts.timestamp() <= latest:
        return None
    key = hashlib.sha256(json.dumps([calendar, event["id"], starts.timestamp()]).encode()).hexdigest()
    title = "Private calendar event" if event.get("visibility") == "private" else (event.get("summary") or "Calendar event")[:140]
    return key, {"title": title, "startsAt": starts.astimezone(ZoneInfo(zone)).strftime("%I:%M %p")}
