# Deploying the hosted demo on Google Cloud

This guide puts the whole system behind one public HTTPS URL on Google Cloud Run. The flow is:
1. A retailer opens `/retailer` on a phone and joins as one shop from the synthetic dataset.
2. The Marico team signs in at `/console` and sees which phones are online.
3. They press **Call** and the phone rings. The retailer accepts and talks to the voice agent.
4. The console shows the call live: captions, phase, cart and the confirmed order JSON.

No telephone numbers are used. The ring is a browser notification.

## 1. What runs where

```
Phone browser (/retailer)                Laptop browser (/console)
   │  presence socket /ws/device             │  live feed /ws/console, REST /api/...
   │  voice socket /ws/voice/{call_id}       │
   └──────────────┬──────────────────────────┘
                  ▼
   Cloud Run service (asia-south1, Mumbai): one container, one instance
     FastAPI app telecaller.web.main
       ├─ ring/presence registry, event bus, console API, mock OMS
       └─ per call: Pipecat pipeline over the voice WebSocket
            PCM16 16 kHz in → Sarvam saaras:v4 STT → DialogueEngine (rules first; Gemini for open turns,
            Sarvam LLM as hedged fallback) → Bulbul v4 Flash TTS (Gemini TTS for Assamese) → PCM16 24 kHz out
   Vertex AI (Gemini, location "global")   Sarvam AI APIs (India)   Secret Manager (keys)
```

Design decisions:
- **WebSocket audio instead of WebRTC.** Cloud Run accepts HTTPS and WebSockets but no inbound UDP, which WebRTC media needs. Audio over a secure WebSocket works without a TURN relay. Phone browsers apply their own echo cancellation to the microphone.
- **One instance.** The list of online phones, ringing calls and live call state live in memory, so every socket must reach the same process (`--max-instances 1`, session affinity). Scaling out would move this state to Memorystore (Redis) and Pub/Sub.
- **Shared passcode for the Marico console.** The URL is public and every call spends API credit. Retailers need no password, but only a signed-in Marico user can start a call. Production would use Google Identity-Aware Proxy or the company SSO.
- **Gemini through Vertex AI** with the service account's credentials, so there is no API key in production. Google's model pages (read 2026-12-09) list pay-as-you-go Gemini Flash only on the `global` endpoint and the `us`/`eu` multi-regions. Processing pinned to `asia-south1` requires Provisioned Throughput, so `VERTEX_LOCATION` defaults to `global`. Speech (Sarvam) is hosted in India either way.

## 2. Prerequisites (one time)

1. **A Google Cloud project with billing linked.** Note its project ID.
2. **The gcloud CLI.** It installs without sudo, in your home folder:
   ```bash
   curl -sSL https://sdk.cloud.google.com | bash     # accept the defaults, then open a new terminal
   gcloud auth login
   ```
3. **`.env` in the repository root** (copy `.env.example`):
   - `SARVAM_API_KEY`: required (speech-to-text, text-to-speech, LLM fallback).
   - `CONSOLE_PASSCODE`: required. This is the passcode you type at `/console`; choose a long one.
   - `GEMINI_API_KEY`: optional, recommended. Used for Assamese text-to-speech (Sarvam's `as-IN` voice is still in beta) and as the backup speech-to-text and voice when Sarvam fails during a call (`docs/adr/0021-speech-failover.md`). Without it, a Sarvam outage ends the call politely with a retry booked. The LLM on Cloud Run uses Vertex AI and does not need this key.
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

Settings are passed as environment variables. Every one has a safe default.

| Variable | Set by | Meaning |
|---|---|---|
| `GEMINI_BACKEND=vertex` | deploy script | Gemini through Vertex AI with the service account |
| `GOOGLE_CLOUD_PROJECT` | deploy script | Project for Vertex AI |
| `VERTEX_LOCATION` | deploy script (default `global`) | Vertex location for Gemini |
| `TELECALLER_DB_PATH=/tmp/telecaller.db` | deploy script | SQLite store, re-seeded from the synthetic workbook on start |
| `TELECALLER_OUTPUTS=/tmp/outputs` | deploy script | Runtime logs (turns, latency) |
| `LLM_PRIMARY_MODEL` | optional | Switch the Gemini model without a rebuild |
| `TTS_DEFAULT_VOICE` | optional | `sanchita` (female) or `aditya` (male); the console can also choose per call |
| `SARVAM_API_KEY`, `CONSOLE_PASSCODE`, `SESSION_SECRET`, `GEMINI_API_KEY` | Secret Manager | Keys and secrets, never in the image |

## 4. Check it works

1. Open `https://<url>/healthz`; it should answer `{"ok": true}`.
2. On the laptop, open `https://<url>/console` and sign in with `CONSOLE_PASSCODE`.
3. On the phone (Chrome on Android or Safari on iPhone), open `https://<url>/retailer`. Join as **R059** and tap **Test microphone**, allowing the microphone.
4. In the console, R059 appears under online retailers. Choose a voice and press **Call**.
5. The phone rings. Accept, and the agent opens the call in Hindi.

## 5. Demo-day checklist

- Keep one instance warm (`MIN_INSTANCES=1`, the default), so there is no cold start. Place one warm-up call 10 minutes before the demo.
- **Phone:** keep it unlocked with the page open, because a locked screen pauses the browser. Use earphones for clean barge-in. Close other apps that use the microphone.
- **Remote interview:** the panel cannot hear your phone over a video call. Join as the retailer in a second laptop browser window with a headset, or send the panel the `/retailer` link so they can play the retailer themselves.
- **Fallback:** the console's **Text simulator** runs the same engine without audio.

## 6. Costs and teardown

- **Cloud Run:** one warm instance (2 vCPU, 2 GiB) is billed while it exists. Check the Cloud Run pricing page for your region.
- **Cloud Build:** includes a daily free allowance of build minutes.
- **Secret Manager:** costs cents.
- **Gemini and Sarvam:** billed per use. A three-minute call costs a few rupees in speech and well under one rupee in LLM tokens.

After the demo, stop idle charges, or delete the service:

```bash
MIN_INSTANCES=0 PROJECT_ID=<your-project-id> ./scripts/deploy_gcp.sh     # scale to zero when idle
gcloud run services delete marico-gt-voice-agent --region asia-south1   # remove it completely
```

## 7. Limits of this deployment and the production path

| Here (demo) | Production |
|---|---|
| One instance; presence and live calls in memory | Several instances; state in Memorystore (Redis), events on Pub/Sub |
| SQLite in `/tmp`, re-seeded on each start (records are lost on restart) | Cloud SQL (PostgreSQL) behind the same repository interface |
| Browser ring over WebSocket | Telephony provider (PSTN) through the telephony adapter, with TRAI-compliant A2P calling |
| Shared console passcode | Identity-Aware Proxy or SSO with per-user roles and audit |
| Gemini on the `global` Vertex endpoint | Provisioned Throughput in `asia-south1` if data must be processed in India |

## 8. Troubleshooting

| Symptom | Fix |
|---|---|
| Build fails with a permission error | Re-run the script. It grants `roles/run.builder` to the default compute service account, which new projects need for source deploys. |
| Calls run but the agent never uses Gemini (logs show the Sarvam fallback) | Check that the Vertex AI API is enabled, the service account has `roles/aiplatform.user`, and the model id exists in `VERTEX_LOCATION`. Set `LLM_PRIMARY_MODEL` or `VERTEX_LOCATION=global`. |
| The phone never rings | The phone screen locked, or the page was closed. Reopen `/retailer` and join again. |
| "Microphone blocked" on the phone | Allow the microphone for the site in the browser settings. The page must be opened over `https://`. |
| The agent hears itself | Use earphones on the phone, and lower the speaker volume. |
| Assamese retailer: the Assamese lines are read by the Bengali voice, and the call is flagged `tts_fallback:as-IN->bn-IN` | `GEMINI_API_KEY` is not set, so Gemini text-to-speech is unavailable. Add the key to `.env` and redeploy. |
| The console shows "Backup speech recognition took over" or "Backup voice took over" | Sarvam failed during the call (outage, quota, or a rejected key) and Gemini continued it; the call is flagged `speech_failover:stt` or `speech_failover:tts`. Check the Sarvam balance and the service logs. |
| A local `make image` fails at `apt-get update` ("no longer has a Release file") | The local Docker bridge network cannot reach the Debian mirror. Build with `make image DOCKER_BUILD_FLAGS=--network=host`. Deploys are unaffected because Cloud Build builds the image remotely. |
