import argparse
import json
import os
import re
import secrets
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from dotenv import load_dotenv


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["secrets", "doctor", "test-call", "blocker", "status", "wait", "messages"])
    parser.add_argument("id", nargs="?")
    args = parser.parse_args()
    if args.command == "secrets":
        for name in ("OWNER_API_TOKEN", "PROJECT_API_TOKEN", "INBOUND_SECRET"):
            print(name+"="+secrets.token_hex(32))
        return
    load_dotenv()
    origin = os.getenv("CALL_ASSISTANT_URL", "http://127.0.0.1:8787").rstrip("/")
    url = urlsplit(origin)
    if url.username or url.password or url.path or url.query or url.fragment:
        parser.error("CALL_ASSISTANT_URL must be an origin")
    if url.scheme != "https" and (url.scheme != "http" or url.hostname not in ("127.0.0.1", "::1", "localhost")):
        parser.error("Use HTTPS for a remote service")
    owner = os.getenv("OWNER_API_TOKEN")
    token = (os.getenv("PROJECT_API_TOKEN") or owner) if args.command in ("blocker", "status", "wait") else owner
    if not token:
        parser.error("Set the relevant API token in your environment")

    def fetch(path, payload=None, key=None):
        headers = {"Authorization": "Bearer "+token}
        if payload is not None:
            headers.update({"Content-Type": "application/json", "Idempotency-Key": key or secrets.token_hex(16)})
        request = Request(origin+path, data=json.dumps(payload).encode() if payload is not None else None, headers=headers)
        with build_opener(NoRedirect()).open(request, timeout=20) as result:
            return json.load(result)

    if args.command in ("status", "wait"):
        if not re.fullmatch(r"[a-f0-9-]{36}", args.id or ""):
            parser.error("Supply the call ID")
        until = time.monotonic() + (25 if args.command == "wait" else 0)
        while True:
            data = fetch("/api/calls/"+args.id)
            if data["state"] not in ("dialing", "ringing", "connected", "verified") or time.monotonic() >= until:
                break
            time.sleep(2)
    elif args.command == "blocker":
        if not args.id:
            parser.error("Supply a stable request key")
        data = fetch("/api/blockers", json.loads(sys.stdin.buffer.read(8193)), args.id)
    elif args.command == "test-call":
        data = fetch("/api/test-call", {}, args.id)
    else:
        data = fetch("/api/settings" if args.command == "doctor" else "/api/messages")
    print(json.dumps(data, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (HTTPError, URLError, TimeoutError, ValueError) as exc:
        print(f"Request failed: {exc}", file=sys.stderr)
        sys.exit(1)
