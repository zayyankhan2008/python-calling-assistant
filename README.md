# Python Calling Assistant

This project includes an ElevenLabs business receptionist and a personal calling assistant. The hosted ElevenLabs agent answers business questions, saves confirmed callback requests and transfers callers to a configured staff number. Python serves approved business information, stores requests and accepts signed post-call summaries. The personal calling assistant uses Exotel AgentStream, OpenAI Realtime, Google Calendar and SQLite for reminders and project questions.

## Set up the ElevenLabs receptionist

Use one deployment, database, tool token and ElevenLabs agent for each customer. The receptionist works with Exotel, Twilio or a compatible SIP provider connected to ElevenLabs. Provision the phone service with the customer's account and verification details.

1. Install Python 3.12 or newer and run `python -m pip install -r requirements.txt` in a virtual environment. Copy `.env.example` to `.env`. Run `python phone.py secrets` and save the generated owner and ElevenLabs tool tokens privately in `.env`.
2. Create a `data` directory. Copy `examples/business.json` to `data/business.json` and replace the sample details with the customer's approved information. Enter services, prices, answers, opening hours, callback policy, staffed hours and holiday dates. `staff_hours` uses local 24-hour time in `TIME_ZONE`. Overnight periods such as `["22:00", "02:00"]` are supported. An empty schedule makes staff transfers unavailable.
3. Set the environment values below. The API key is used by the setup and verification commands. The running Python tools authenticate using the separate tool token.

| Variable | Value |
| --- | --- |
| `ENABLE_ELEVENLABS` | `true` |
| `OWNER_API_TOKEN` | The generated owner token for staff access to the inbox |
| `ELEVENLABS_TOOL_TOKEN` | The distinct generated token for ElevenLabs tool requests |
| `ELEVENLABS_API_KEY` | A key with access to agents, tools, secrets and phone numbers in the customer's ElevenLabs workspace |
| `ELEVENLABS_REGION` | `default`, or the workspace's enabled residency region `in`, `eu`, `sg` or `us` |
| `PUBLIC_ORIGIN` | The deployment's HTTPS origin, such as `https://your-assistant.example.com` |
| `BUSINESS_PROFILE_PATH` | `data/business.json` locally, or the profile's path on the deployment volume |
| `ELEVENLABS_STATE_PATH` | `data/elevenlabs-state.json` locally, or a path on the deployment volume |
| `TRANSFER_PHONE` | The staff destination in `+countrycode` format. Leave empty to offer callbacks. |
| `TIME_ZONE` | `Asia/Kolkata` by default |
| `ELEVENLABS_VOICE_ID` | Optional voice ID from the customer's ElevenLabs account |
| `ELEVENLABS_LLM` | `gpt-4o-mini` by default. Choose a model supported by ElevenLabs. |
| `ELEVENLABS_LANGUAGE` | `en` by default. Select and test the customer's language. |
| `CONVERSATION_MAX_SECONDS` | `600` by default |

4. Deploy `server.py` with persistent storage and HTTPS. Check `/health`. The Dockerfile packages the code and sample profile. Mount the customer's own profile and writable data directory when deploying it. Set `HOST=0.0.0.0` on public hosts. Start with one server instance. For Render, follow the steps below.
5. From the deployment shell, preview and apply the agent configuration. Running setup on the host keeps the generated IDs beside the server. If setup runs elsewhere, copy the state JSON to the server's private state path, or configure `ELEVENLABS_AGENT_ID` there.

```sh
python eleven.py plan
python eleven.py setup
python eleven.py check
```

`plan` displays configuration using secret references. `setup` stores the tool credential as an ElevenLabs workspace secret, creates two webhook tools, and creates the hosted agent. It saves resource IDs after each completed step. Running it again updates those resources, and interrupted setup can resume. The state file contains resource IDs and a token fingerprint. Keep it in the private data volume. A stale `.lock` file can be removed after confirming its setup process has stopped.

The agent fetches the latest profile through `get_business_info`. The callback tool requires an explicit confirmation field and stores one request per conversation. Corrected, confirmed details update an open request. Staff can read the inbox and mark requests resolved. Booking enquiries are saved for staff to confirm.

```sh
python phone.py doctor
python phone.py callbacks
python phone.py resolve CALLBACK_ID
```

Set `CALL_ASSISTANT_URL` to the deployed HTTPS origin when using the CLI from another computer. Business tools use a separate credential and receive agent and conversation IDs from ElevenLabs system variables. The generated transfer tool has a fixed staff destination and checks availability through the business lookup. Validate transfer behavior and configure the phone provider's busy, no-answer and outage fallback before accepting customer calls.

### Deploy just the receptionist on Render

1. In Render, create a Blueprint from this repository. Set the Blueprint path to `render.elevenlabs.yaml` and review the paid service and persistent disk before creating them. The default `render.yaml` is for personal calling.
2. Enter the two distinct tokens from `python phone.py secrets`. Render supplies the HTTPS address through `RENDER_EXTERNAL_URL`. Set `PUBLIC_ORIGIN` to override it if you have a custom domain.
3. In the service's Environment settings, add a secret file named `business.json` containing the customer's approved profile. The server reads `/etc/secrets/business.json`. Set any optional region, language, staff destination and webhook settings, then redeploy. Keep customer data and credentials out of Git.
4. Open the service shell. Run `python eleven.py plan`. Provide `ELEVENLABS_API_KEY` privately for setup and verification, then run `python eleven.py setup` and `python eleven.py check`. The service can run without the API key between setup commands.
5. Run `python phone.py doctor` and confirm `elevenlabs.toolsReady` is true. A healthy `/health` only indicates that the process is running. Test a callback in the ElevenLabs dashboard and verify it with `python phone.py callbacks` before connecting a telephone number.

## Connect a phone number to ElevenLabs

Test the agent in the ElevenLabs dashboard before routing a real number. Browser conversations support business answers and callback capture. Staff transfers require a telephone call.

For **Exotel**, enable the Voicebot applet and provision enough concurrent channels. Create a flow with Voicebot pointing to `wss://api.elevenlabs.io/v1/convai/conversation/exotel`. For an enabled residency workspace, use the corresponding ElevenLabs regional host. Turn call recording off. For transfers, place a Connect applet immediately after Voicebot and set its dynamic configuration URL to `https://api.elevenlabs.io/v1/convai/exotel/connect-applet`, using the same ElevenLabs region. Configure an appropriate provider fallback for unanswered staff calls.

Set `EXOTEL_SID`, `EXOTEL_API_KEY`, `EXOTEL_API_TOKEN`, `EXOTEL_REGION`, `EXOTEL_APP_ID` and `EXOTEL_CALLER_ID`. Here `EXOTEL_CALLER_ID` must be the provisioned ExoPhone in international format, including the country code. Run the following command to import it into ElevenLabs and assign the receptionist.

```sh
python eleven.py import-exotel
```

Assign the published Exotel flow to the ExoPhone in Exotel. The ElevenLabs receptionist answers calls arriving through this flow immediately. Choose staff-first or missed-call forwarding in the customer's phone system if required. The existing personal missed-call flow has its own route and attempt counter.

For **Twilio or SIP**, import and configure the number through ElevenLabs Phone Numbers, then assign this agent in the dashboard or run `python eleven.py connect-number PHONE_NUMBER_ID`. The command uses the imported ElevenLabs resource ID. Verify Indian number availability with the selected phone provider. SIP transfers require the provider to support SIP REFER. The command stops if the number is already assigned to another agent so that its current routing can be reviewed.

After connection, run `python eleven.py check` to verify the agent exists and see its attached phone-number IDs. Place a real inbound call and test questions, interruptions, callback confirmation, staff pickup, unanswered transfer and after-hours behavior. This command checks provider configuration. Successful audio and forwarding need a live call.

## Receive post-call summaries

In ElevenLabs webhook settings, create an HMAC-authenticated post-call webhook for `https://YOUR_HOST/elevenlabs/post-call`. Enable transcription and call-initiation-failure events, and save the generated signing secret as `ELEVENLABS_WEBHOOK_SECRET` on the host. Restart the service after changing environment settings. Send a test event from ElevenLabs and inspect the results with `python phone.py conversations`.

The endpoint validates the signature and timestamp, restricts accepted events to the configured agent, and deduplicates by conversation and event type. It stores the call summary and outcome. The hosted agent configuration disables voice recording and sets a 30-day retention period for provider conversation data. Local callback records and summaries persist in SQLite until you remove them under the customer's agreed retention policy. Staff should review the callback inbox during staffed hours.

## Personal calling features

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
```

Copy `.env.example` to `.env`. Enter the generated tokens, your owner number in +91 format, a separate six-digit keypad PIN, the Exotel credentials and caller ID, and the OpenAI API key. Use Exotel's region shown under API Settings. Keep `.env` private. Then start the service with `python server.py`. Live calling requires `PUBLIC_ORIGIN`, an HTTPS endpoint that supports WebSocket connections. Use `python phone.py doctor` to inspect configuration and `python phone.py test-call` for a real outbound call after setup.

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

The tests cover call authorization, request-key conflicts, calendar filtering, PCM conversion, PIN handling, missed-call routing, business tools, callback confirmation and persistence, signed webhooks, staff hours, provisioning recovery and provider request handling. They use local HTTP servers and simulated providers. Confirm live routing and audio with a real call after provision.

## Provider documentation

- [ElevenLabs agent creation](https://elevenlabs.io/docs/api-reference/agents/create)
- [ElevenLabs webhook tools](https://elevenlabs.io/docs/eleven-agents/customization/tools/server-tools)
- [ElevenLabs Exotel integration](https://elevenlabs.io/docs/eleven-agents/phone-numbers/telephony/exotel)
- [ElevenLabs SIP setup](https://elevenlabs.io/docs/eleven-agents/phone-numbers/sip-trunking)
- [ElevenLabs staff transfers](https://elevenlabs.io/docs/eleven-agents/customization/tools/system-tools/transfer-to-number)
- [ElevenLabs post-call webhooks](https://elevenlabs.io/docs/eleven-agents/workflows/post-call-webhooks)
- [Exotel Connect Voice AI](https://docs.exotel.com/exotel-agentstream/connect-voice-ai-api)
- [Exotel Voicebot](https://docs.exotel.com/exotel-agentstream/voicebot-applet)
- [Exotel Passthru](https://support.exotel.com/support/solutions/articles/48283-working-with-passthru-applet)
- [OpenAI Realtime conversations](https://developers.openai.com/api/docs/guides/realtime-conversations)
- [Render Blueprints](https://render.com/docs/blueprint-spec)
