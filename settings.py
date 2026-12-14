import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from dotenv import load_dotenv


def phone_number(value):
    if not isinstance(value, str):
        return None
    digits = re.sub(r"[ .()\-]", "", value or "")
    local = re.fullmatch(r"(?:\+91|0091|91|0)?([6-9][0-9]{9})", digits)
    if local:
        return "+91" + local[1]
    return digits if re.fullmatch(r"\+[1-9][0-9]{7,14}", digits) else None


@dataclass(frozen=True)
class Settings:
    owner_phone: str = ""
    owner_pin: str = ""
    owner_name: str = "the person you called"
    owner_token: str = ""
    project_token: str = ""
    inbound_secret: str = ""
    public_origin: str = ""
    exotel_sid: str = ""
    exotel_key: str = ""
    exotel_token: str = ""
    exotel_region: str = "in"
    caller_id: str = ""
    openai_key: str = ""
    model: str = "gpt-realtime"
    voice: str = "marin"
    inbound: bool = False
    attempts: int = 3
    window: int = 900
    lead: int = 600
    time_zone: str = "Asia/Kolkata"
    calendar_ids: tuple = ()
    google_key: str = ""
    database: str = "data/calls.sqlite"
    elevenlabs_enabled: bool = False
    elevenlabs_key: str = ""
    elevenlabs_region: str = "default"
    elevenlabs_agent_id: str = ""
    elevenlabs_voice_id: str = ""
    elevenlabs_model: str = "gpt-4o-mini"
    elevenlabs_language: str = "en"
    elevenlabs_tool_token: str = ""
    elevenlabs_webhook_secret: str = ""
    elevenlabs_state: str = "data/elevenlabs-state.json"
    business_profile: str = "data/business.json"
    transfer_phone: str = ""
    exotel_app_id: str = ""
    conversation_limit: int = 600

    @property
    def elevenlabs_origin(self):
        hosts = {"default": "api.elevenlabs.io", "us": "api.us.elevenlabs.io",
                 "eu": "api.eu.residency.elevenlabs.io", "in": "api.in.residency.elevenlabs.io",
                 "sg": "api.sg.residency.elevenlabs.io"}
        return "https://" + hosts[self.elevenlabs_region]

    @property
    def outbound_ready(self):
        return all((self.owner_phone, self.owner_pin, self.owner_token, self.public_origin,
                    self.exotel_sid, self.exotel_key, self.exotel_token, self.caller_id, self.openai_key))

    @property
    def inbound_ready(self):
        return self.inbound and all((self.owner_phone, self.owner_token, self.public_origin,
                                     self.exotel_sid, self.caller_id, self.inbound_secret, self.openai_key))

    @classmethod
    def from_env(cls):
        load_dotenv()
        def get(name, default=""):
            return os.getenv(name, default).strip()

        def integer(name, default, low, high):
            value = int(get(name, str(default)))
            if not low <= value <= high:
                raise ValueError(f"{name} must be between {low} and {high}")
            return value

        owner = get("OWNER_PHONE")
        pin = get("OWNER_PIN")
        if owner and not re.fullmatch(r"\+91[6-9][0-9]{9}", owner):
            raise ValueError("Use the +91 format for OWNER_PHONE")
        if pin and not re.fullmatch(r"[0-9]{6}", pin):
            raise ValueError("OWNER_PIN must have six digits")
        tokens = [get(key) for key in ("OWNER_API_TOKEN", "PROJECT_API_TOKEN", "INBOUND_SECRET", "ELEVENLABS_TOOL_TOKEN")]
        active = [token for token in tokens if token]
        if len(set(active)) != len(active) or any(not re.fullmatch(r"[0-9a-f]{64}", token) for token in active):
            raise ValueError("API tokens and INBOUND_SECRET must be distinct 64-character lowercase hex secrets")
        origin = (get("PUBLIC_ORIGIN") or get("RENDER_EXTERNAL_URL")).rstrip("/")
        if origin:
            url = urlsplit(origin)
            if url.scheme != "https" or not url.hostname or url.path or url.query or url.fragment or url.username or url.password:
                raise ValueError("PUBLIC_ORIGIN must be an HTTPS origin")
        region = get("EXOTEL_REGION", "in")
        if region not in ("in", "sg"):
            raise ValueError("EXOTEL_REGION must be in or sg")
        zone = get("TIME_ZONE", "Asia/Kolkata")
        ZoneInfo(zone)
        eleven_region = get("ELEVENLABS_REGION", "default")
        if eleven_region not in ("default", "us", "eu", "in", "sg"):
            raise ValueError("ELEVENLABS_REGION must be default, us, eu, in or sg")
        transfer = get("TRANSFER_PHONE")
        if transfer and (not transfer.startswith("+") or phone_number(transfer) != transfer):
            raise ValueError("TRANSFER_PHONE must use international +countrycode format")
        return cls(
            owner_phone=owner, owner_pin=pin, owner_name=get("OWNER_NAME") or cls.owner_name,
            owner_token=tokens[0], project_token=tokens[1], inbound_secret=tokens[2], public_origin=origin,
            exotel_sid=get("EXOTEL_SID"), exotel_key=get("EXOTEL_API_KEY"), exotel_token=get("EXOTEL_API_TOKEN"),
            exotel_region=region, caller_id=get("EXOTEL_CALLER_ID"), openai_key=get("OPENAI_API_KEY"),
            model=get("REALTIME_MODEL", "gpt-realtime"), voice=get("REALTIME_VOICE", "marin"),
            inbound=get("ENABLE_INBOUND").lower() == "true", attempts=integer("INBOUND_ATTEMPTS", 3, 1, 10),
            window=60*integer("INBOUND_WINDOW_MINUTES", 15, 1, 1440),
            lead=60*integer("REMINDER_LEAD_MINUTES", 10, 0, 120), time_zone=zone,
            calendar_ids=tuple(dict.fromkeys(i.strip() for i in get("GOOGLE_CALENDAR_IDS").split(",") if i.strip())),
            google_key=get("GOOGLE_APPLICATION_CREDENTIALS"), database=get("DATABASE_PATH", "data/calls.sqlite"),
            elevenlabs_enabled=get("ENABLE_ELEVENLABS").lower() == "true",
            elevenlabs_key=get("ELEVENLABS_API_KEY"), elevenlabs_region=eleven_region,
            elevenlabs_agent_id=get("ELEVENLABS_AGENT_ID"), elevenlabs_voice_id=get("ELEVENLABS_VOICE_ID"),
            elevenlabs_model=get("ELEVENLABS_LLM", "gpt-4o-mini"), elevenlabs_language=get("ELEVENLABS_LANGUAGE", "en"),
            elevenlabs_tool_token=tokens[3], elevenlabs_webhook_secret=get("ELEVENLABS_WEBHOOK_SECRET"),
            elevenlabs_state=get("ELEVENLABS_STATE_PATH", "data/elevenlabs-state.json"),
            business_profile=get("BUSINESS_PROFILE_PATH", "data/business.json"), transfer_phone=transfer,
            exotel_app_id=get("EXOTEL_APP_ID"), conversation_limit=integer("CONVERSATION_MAX_SECONDS", 600, 60, 3600),
        )
