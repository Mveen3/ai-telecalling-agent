# Deploying the hosted demo on Google Cloud

This guide puts the whole system behind one public HTTPS URL on Google Cloud Run. The flow is:
1. A retailer opens `/retailer` on a phone and joins as one shop from the synthetic dataset.
2. The Marico team signs in at `/console` and sees which phones are online.
3. They press **Call** and the phone rings. The retailer accepts and talks to the voice agent.
4. The console shows the call live: captions, phase, cart and the confirmed order (JSON on request); **Orders** and **Insights** download as Excel or CSV.

No telephone numbers are used. The ring is a browser notification.

## 1. What runs where

```
Phone browser (/retailer)                Laptop browser (/console)
   │  presence socket /ws/device             │  live feed /ws/console, REST /api/...
   │  voice socket /ws/voice/{call_id}       │
   │  text messages /api/device/messages     │  text messages /api/messages/...
   └──────────────┬──────────────────────────┘
                  ▼
   Cloud Run service (asia-south1, Mumbai): one container, one instance
     FastAPI app telecaller.web.main
       ├─ ring/presence registry, event bus, console API, mock OMS
       ├─ text messages: one engine session per thread, outreach timer every 30 min
       ├─ pre-call brief (gemini-3.1-pro-preview, background, advisory)
       └─ per call: Pipecat pipeline over the voice WebSocket
            PCM16 16 kHz in → Sarvam saaras:v4 STT → DialogueEngine (rules first; Gemini for open turns,
            Sarvam LLM as hedged fallback) → Bulbul v4 Flash TTS (Gemini TTS for Assamese) → PCM16 24 kHz out
   Gemini API (gemini-3.6-flash)   Sarvam AI APIs (India)   Secret Manager (keys)
```

Design decisions:
- **WebSocket audio instead of WebRTC.** Cloud Run accepts HTTPS and WebSockets but no inbound UDP, which WebRTC media needs. Audio over a secure WebSocket works without a TURN relay. Phone browsers apply their own echo cancellation to the microphone.
- **One instance.** The list of online phones, ringing calls and live call state live in memory, so every socket must reach the same process (`--max-instances 1`, session affinity). Scaling out would move this state to Memorystore (Redis) and Pub/Sub.
- **At most 3 calls at once** (`web.max_concurrent_calls: 3` in `config/settings.yaml`). Every live call holds a speech-to-text stream and a text-to-speech stream and runs its engine turns and hedged LLM requests on thread pools sized for a demo, and every call spends API credit on a public URL. A fourth call is refused (`409 too_many_calls`, explained in the console) until one ends.
- **`--concurrency 250`.** Cloud Run counts every open WebSocket (each phone's presence socket, each voice call, each console's live feed) as a request in progress on the instance. Its default of 80 would start refusing sockets, the console's included, during a busy demo; the app is asynchronous, so 250 open sockets on one instance are fine. The 3-call cap above still limits live calls.
- **Nothing dials automatically.** Every call starts from a click in the console. Text messages are the one proactive channel: an in-process timer texts up to 3 due retailers every 30 minutes inside calling hours (`docs/design/MESSAGING.md`). The planner view ranks retailers per window, and callbacks and retries are stored as `CallbackTask` records and shown in the console, but no scheduler dials them; that is roadmap work (`docs/business/ROADMAP.md` section 2).
- **Shared passcode for the Marico console.** The URL is public and every call spends API credit. Retailers need no password, but only a signed-in Marico user can start a call. Production would use Google Identity-Aware Proxy or the company SSO.
- **Gemini through the Gemini API, not Vertex AI, chosen by measurement.** The same 25-case tool-calling test was run from India on 2026-12-10 against both routes (`eval/spikes/results/llm_r2-*.json`, `llm_vertex-*.json`):

  | Route and model | Passed | p50 | p95 |
  |---|---|---|---|
  | **Gemini API, `gemini-3.6-flash`** | **22/25** | **0.78 s** | **1.02 s** |
  | Gemini API, `gemini-3.5-flash` | 22/25 | 0.82 s | 0.98 s |
  | Vertex AI `asia-southeast1` (Singapore), `gemini-3.5-flash` | 21/25 | 1.05 s | 1.34 s |
  | Vertex AI `asia-south1` (Mumbai), `gemini-3.5-flash` | 21/25 | 1.14 s | 1.44 s |
  | Vertex AI `global`, `gemini-3.5-flash` | 21/25 | 1.19 s | 9.81 s |

  Vertex AI refused `gemini-3.6-flash` for this project in every location tried ("not found or your project does not have access"), so on Vertex the best available model was `gemini-3.5-flash`, about 0.3 s slower per turn. The Gemini API key is kept in Secret Manager and read only by the service account. `GEMINI_BACKEND=vertex` switches to Vertex AI with the service account's own credentials and no key (`gemini-3.5-flash` in `asia-southeast1` by default). Neither route here guarantees processing in India, so the demo handles synthetic data only. Speech (Sarvam) is hosted in India either way.

## 2. Prerequisites (one time)

1. **A Google Cloud project with billing linked.** Note its project ID.
2. **Python 3.12 or newer with the project's virtual environment** (`.venv`, see `README.md`). The deploy script uses it to read `.env` without printing values; the container image brings its own Python.
3. **The gcloud CLI.** It installs without sudo, in your home folder:
   ```bash
   curl -sSL https://sdk.cloud.google.com | bash     # accept the defaults, then open a new terminal
   gcloud auth login
   ```
4. **`.env` in the repository root** (copy `.env.example`):
   - `SARVAM_API_KEY`: required (speech-to-text, text-to-speech, the hedged LLM fallback).
   - `CONSOLE_PASSCODE`: required. This is the passcode you type at `/console`; choose a long one. It lives only in `.env` (git-ignored) and Secret Manager. Give it to the panel outside the repository (for example in the submission message), never in a committed file.
   - `GEMINI_API_KEY`: required with the default `GEMINI_BACKEND=ai_studio`, from a project with billing linked (the free tier allows only 20 requests per model per day). It serves the main LLM, Assamese text-to-speech (Sarvam's `as-IN` voice is still in beta) and the backup speech-to-text and voice when Sarvam fails during a call (`docs/adr/0021-speech-failover.md`). With `GEMINI_BACKEND=vertex` the LLM needs no key, but without one a Sarvam outage ends the call politely with a retry booked.
   - `SESSION_SECRET`: optional. If empty, a random one is generated into Secret Manager.

## 3. Deploy

```bash
PROJECT_ID=<your-project-id> ./scripts/deploy_gcp.sh
```

The script is safe to run again after every code change. It does the following:
- enables Cloud Run, Cloud Build, Artifact Registry, Vertex AI and Secret Manager;
- creates the `marico-voice-agent` service account with only `roles/aiplatform.user` and access to its own secrets;
- copies the keys from `.env` into Secret Manager without printing them;
- builds the image from the `Dockerfile` and deploys it;
- prints the URL.

The first build takes several minutes.

**Short URL.** The default address contains the project number (`https://SERVICE-PROJECT_NUMBER.REGION.run.app`). The hosted demo also answers at **https://marico-gt-voice-agent.cloud.run**, a Cloud Run custom URL (a Preview feature) mapped once with `gcloud beta run domain-mappings create --service=marico-gt-voice-agent --domain=marico-gt-voice-agent.cloud.run --region=asia-south1`, or by passing `CUSTOM_URL=marico-gt-voice-agent.cloud.run` to the script. It points at the service, not a revision, so later deploys keep it. It was chosen over Firebase Hosting (`*.web.app`) because it reaches the service directly: the voice and console WebSockets need no proxy, and no second product has to be set up. Deleting the mapping frees the name for anyone to claim, so keep it while the URL is shared.

Settings are passed as environment variables. Every one has a safe default.

| Variable | Set by | Meaning |
|---|---|---|
| `GEMINI_BACKEND` | deploy script (default `ai_studio`) | `ai_studio`: the Gemini API with `GEMINI_API_KEY`; `vertex`: Vertex AI with the service account |
| `LLM_PRIMARY_MODEL` | deploy script (default `gemini-3.6-flash`; `gemini-3.5-flash` with `vertex`) | The Gemini model; change it without a rebuild |
| `GOOGLE_CLOUD_PROJECT` | deploy script | Project for Vertex AI |
| `VERTEX_LOCATION` | deploy script (default `asia-southeast1`) | Vertex location, used only with `GEMINI_BACKEND=vertex` |
| `TELECALLER_DB_PATH=/tmp/telecaller.db` | deploy script | SQLite store, re-seeded from the synthetic workbook on start |
| `TELECALLER_OUTPUTS=/tmp/outputs` | deploy script | Runtime logs (turns, latency) |
| `TTS_DEFAULT_VOICE` | optional | `sanchita` (female) or `aditya` (male); the console can also choose per call |
| `STT_STREAM_TYPE` | optional (default `fast`) | Sarvam's partial-transcript cadence: `fast` (about every 0.5 s, used for barge-in and captions) or `balanced` |
| `LLM_BRIEF_MODEL` | optional (default `gemini-3.1-pro-preview`) | Model for the advisory pre-call brief; `off` disables the brief (the call is unaffected) |
| `MESSAGING_OUTREACH` | optional (default on) | `off` stops the text-message outreach timer; replies and messages sent from the console still work |
| `MESSAGING_OUTREACH_INTERVAL_MIN`, `MESSAGING_OUTREACH_MAX_PER_ROUND` | optional (defaults 30 and 3) | Outreach round interval in minutes, and messages per round |
| `SARVAM_API_KEY`, `CONSOLE_PASSCODE`, `SESSION_SECRET`, `GEMINI_API_KEY` | Secret Manager | Keys and secrets, never in the image |

## 4. Check it works

1. Open `https://<url>/health`; it should answer `{"ok": true}`. (Cloud Run's front end answers `/healthz` itself with a 404, so the hosted check uses `/health`; locally both paths work.)
2. On the laptop, open `https://<url>/console` and sign in with `CONSOLE_PASSCODE`.
3. On the phone (Chrome on Android or Safari on iPhone), open `https://<url>/retailer`. Join as **R059** and tap **Test microphone**, allowing the microphone.
4. In the console, R059 appears under online retailers. Choose a voice and press **Call**.
5. The phone rings. Accept, and the agent opens the call in Hindi.

## 5. Demo-day checklist

- Keep one instance warm (`MIN_INSTANCES=1`, the default), so there is no cold start. Place one warm-up call 10 minutes before the demo.
- **Phone:** keep it unlocked with the page open, because a locked screen pauses the browser. Use earphones for clean barge-in. Close other apps that use the microphone.
- **Remote interview:** the panel cannot hear your phone over a video call. Join as the retailer in a second laptop browser window with a headset, or send the panel the `/retailer` link so they can play the retailer themselves.
- **Console access for the panel:** share the URL and the console passcode outside the repository. One retailer can be in one call at a time, and at most 3 calls run at once.
- **Fallback:** the console's **Text messages** view runs the same engine in writing, without audio.
- **Text-message outreach:** press **Run outreach now** in the **Text messages** view rather than waiting for the timer (see the CPU note in section 7).

## 6. Costs and teardown

- **Cloud Run:** one warm instance (2 vCPU, 2 GiB) is billed while it exists. Check the Cloud Run pricing page for your region.
- **Cloud Build:** includes a daily free allowance of build minutes.
- **Secret Manager:** costs cents.
- **Gemini and Sarvam:** billed per use. A three-minute call costs about Rs 5 in speech and at most about Rs 2.3 in LLM tokens at the price in force through 2026-12-31 (`docs/design/MODEL_SELECTION.md` section 5); most turns use no LLM.

After the demo, stop idle charges, or delete the service:

```bash
MIN_INSTANCES=0 PROJECT_ID=<your-project-id> ./scripts/deploy_gcp.sh     # scale to zero when idle
gcloud run services delete marico-gt-voice-agent --region asia-south1   # remove it completely
```

## 7. Limits of this deployment and the production path

| Here (demo) | Production |
|---|---|
| One instance; presence and live calls in memory | Sticky per-call workers; shared state in Memorystore (Redis), events on Pub/Sub |
| At most 3 concurrent calls (thread pools sized for a demo) | A per-worker call cap set by load tests; capacity planned for the 17:00-19:00 peak (`docs/business/ROADMAP.md` section 3) |
| The outreach timer runs inside the web process. Cloud Run's default request-based billing gives the instance CPU only while a request is open (an open WebSocket counts), so with no page open the timer may not run on time | A scheduler service (or Cloud Scheduler calling `POST /api/messages/outreach`), or instance-based billing (`--no-cpu-throttling`) for a long-running timer |
| Every call starts from a console click; the plan and callback tasks are not dialled | A dialer and scheduler with call pacing and a pre-dial DND and consent gate (`docs/business/ROADMAP.md` section 2) |
| SQLite in `/tmp`, re-seeded on each start (records are lost on restart) | Cloud SQL (PostgreSQL) behind the same repository interface |
| Browser ring over WebSocket | Telephony provider (PSTN) through the telephony adapter, with TRAI-compliant A2P calling |
| Text messages to the phone page | A WhatsApp Business Platform or DLT-registered SMS adapter in front of the same messaging service (ADR 0025) |
| Shared console passcode | Identity-Aware Proxy or SSO with per-user roles and audit |
| Gemini API, no guarantee of processing in India (synthetic data only) | If data must be processed in India: Vertex AI in `asia-south1` (`gemini-3.5-flash` answered pay-as-you-go there in the 2026-12-10 test, p50 1.14 s; confirm the data-residency terms with Google first), or Sarvam's India-hosted LLM (`docs/business/ROADMAP.md` section 2) |

## 8. Troubleshooting

| Symptom | Fix |
|---|---|
| Build fails with a permission error | Re-run the script. It grants `roles/run.builder` to the default compute service account, which new projects need for source deploys. |
| Calls run but the agent never uses Gemini (logs show the Sarvam fallback) | With `ai_studio`: check that `GEMINI_API_KEY` is set and its project has billing (a free-tier key runs out after 20 requests a day). With `vertex`: check that the Vertex AI API is enabled, the service account has `roles/aiplatform.user`, and the model exists for your project in `VERTEX_LOCATION` (`gemini-3.6-flash` returned 404 on Vertex for this project; use `LLM_PRIMARY_MODEL=gemini-3.5-flash`). |
| The phone never rings | The phone screen locked, or the page was closed. Reopen `/retailer` and join again. |
| "Microphone blocked" on the phone | Allow the microphone for the site in the browser settings. The page must be opened over `https://`. |
| The agent hears itself | Use earphones on the phone, and lower the speaker volume. |
| Assamese retailer: the Assamese lines are read by the Bengali voice, and the call is flagged `tts_fallback:as-IN->bn-IN` | `GEMINI_API_KEY` is not set, so Gemini text-to-speech is unavailable. Add the key to `.env` and redeploy. |
| The console shows "Backup speech recognition took over" or "Backup voice took over" | Sarvam failed during the call (outage, quota, or a rejected key) and Gemini continued it; the call is flagged `speech_failover:stt` or `speech_failover:tts`. Check the Sarvam balance and the service logs. |
| A local `make image` fails at `apt-get update` ("no longer has a Release file") | The local Docker bridge network cannot reach the Debian mirror. Build with `make image DOCKER_BUILD_FLAGS=--network=host`. Deploys are unaffected because Cloud Build builds the image remotely. |
