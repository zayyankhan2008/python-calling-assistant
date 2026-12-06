# Personal AI Calling Assistant in Python

This Python service places short AI calls for calendar reminders and project questions. It can answer repeated unanswered calls forwarded by your mobile carrier and keep a text inbox. It uses Exotel AgentStream, OpenAI Realtime, Google Calendar, and SQLite.

| Feature | Behavior |
| --- | --- |
| Calendar reminders | Calls the owner ten minutes before a timed event, by default. Private events use a generic title. |
| Project questions | Calls the owner, asks one blocker question, and exposes the confirmed reply to the requesting project. |
| Missed calls | Answers the third distinct forwarded call from one caller within 15 minutes by default. Change `INBOUND_ATTEMPTS` to 2 if preferred. The assistant identifies itself and takes a confirmed message. |

Outbound calls only dial the configured owner. The app asks for a keypad PIN before sharing any calendar or project information. Each outbound stream is single-use. The service retains text notes and replies, and call recording is disabled in the outbound request.

## Start locally

Use Python 3.12 or later. In a virtual environment, install the dependencies and generate the app secrets:

```sh
python -m pip install -r requirements.txt
python phone.py secrets
python server.py
```

Copy `.env.example` to `.env`. Enter the generated tokens, your owner number in +91 format, a separate six-digit keypad PIN, the Exotel credentials and caller ID, and the OpenAI API key. Use Exotel's region shown under API Settings. Keep `.env` private. Live calling requires `PUBLIC_ORIGIN`, an HTTPS endpoint that supports WebSocket connections. Use `python phone.py doctor` to inspect configuration and `python phone.py test-call` for a real outbound call after setup.

## Deploy to a public HTTPS endpoint

Use the included Dockerfile or connect the GitHub repository to a Render Blueprint. The Render definition selects a paid always-on service with a persistent disk for the scheduler and inbox. Review pricing before creating resources. A free instance can be used for a short demo if you create it manually without the disk. It spins down when idle, so calendar reminders are unreliable there.

- Keep one replica with its own persistent database volume. Set `DATABASE_PATH` to a writable path on that volume.
- Enter API keys, PINs and tokens using the host's private environment variables or secret-file settings.
- Set `PUBLIC_ORIGIN` to the host's actual HTTPS origin and restart. Check `/health` from outside the host, then use your private owner token with the CLI. Set `CALL_ASSISTANT_URL` to that same origin on CLI clients.
- Use HTTPS and WSS at the proxy. Keep WebSocket upgrades and the Authorization header intact. Disable request-URL logging or redact the inbound route secret and outbound WebSocket query string.

## Provider setup

1. **Exotel.** Confirm AgentStream, Connect Voice AI, the Voicebot applet and an active ExoPhone with Exotel. A free trial dial-tone test does not establish AgentStream eligibility. Exotel's standard individual verification flow asks for a business certificate. If this is a personal project, ask Exotel support whether it can enable the features through personal verification before spending money.
2. **Google Calendar.** Enable the Calendar API, share the selected calendar(s) with a dedicated service account as a reader, then set `GOOGLE_CALENDAR_IDS` and `GOOGLE_APPLICATION_CREDENTIALS`. Mount the credential JSON as a private file. The service uses the read-only events scope and expands recurring events. It skips all-day, declined, free and cancelled events.
3. **Airtel / inbound.** In an Exotel flow, use a synchronous Passthru GET to `https://YOUR_HOST/exotel/route/YOUR_INBOUND_SECRET`. Route success (200) to Voicebot and other results to Hangup. Set Voicebot to `wss://exotel:YOUR_INBOUND_SECRET@YOUR_HOST/voice/in?sample-rate=8000`, turn recording off, and send the ending branch to Hangup. Enable `ENABLE_INBOUND=true` after the outbound test passes. Test the ExoPhone directly from another verified number, then enable unanswered-only forwarding using your carrier's supported settings. Retest on Airtel to verify it passes the original caller ID.

Only calls that reach the unanswered-call forwarder count. Calls you answer, calls abandoned earlier, and calls without usable caller ID cannot be counted. A completed group resets the counter. Test with a second caller to check that your carrier preserves distinct original caller IDs. Review saved notes with `python phone.py messages`.

## Connect a Codex project

Set `CALL_ASSISTANT_URL` and `PROJECT_API_TOKEN` privately for that project. Trigger a call when a human decision is needed:

```sh
echo '{"project":"Demo","question":"Should I publish the approved draft?"}' | python phone.py blocker demo-publish-01
python phone.py wait CALL_ID
```

Use a stable request key so retrying does not ring twice. Each project needs its own instruction to call this command on a genuine blocker. Review the confirmed answer within the existing project scope. Keep the owner API token for admin use.

## Tests

```sh
python -m unittest -v
```

The tests exercise call authorization, deduplication, calendar filtering, PCM conversion, PIN handling and missed-call routing with test data. They make no external calls. Confirm live routing and audio with a real call after provision.

## Provider documentation

- [Exotel Connect Voice AI](https://docs.exotel.com/exotel-agentstream/connect-voice-ai-api)
- [Exotel Voicebot](https://docs.exotel.com/exotel-agentstream/voicebot-applet)
- [Exotel Passthru](https://support.exotel.com/support/solutions/articles/48283-working-with-passthru-applet)
- [OpenAI Realtime conversations](https://developers.openai.com/api/docs/guides/realtime-conversations)
- [Render Blueprints](https://render.com/docs/blueprint-spec)
