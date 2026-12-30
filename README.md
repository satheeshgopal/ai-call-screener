# AI Call Screener & Gatekeeper

**Built for the [Twilio Voice AI Hackathon](https://twilio.devpost.com/) — Track 1: The Voice AI Agent**

A real-time, voice-first AI call screener powered by **Twilio ConversationRelay** and **Google Gemini 2.5 Flash**. Repeat spammers are auto-rejected instantly, trusted contacts bypass screening, and unknown callers converse naturally with an interruptible AI gatekeeper that adapts to your live **Owner Status Mode**, remembers returning callers, and bridges approved calls with **Owner Call Whisper** (`Press 1 to accept, 2 to decline`).

---

## Features

- **Real-Time Voice Screening (`<ConversationRelay>`)**: Low-latency Deepgram `nova-3-general` STT + ElevenLabs TTS with full barge-in (`interruptible="any"`) and DTMF detection.
- **Gemini 2.5 Flash Function-Calling Gatekeeper**: Evaluates caller identity and intent in 1–2 spoken sentences and invokes structured routing tools:
  - `approve_and_transfer` — bridges approved callers to your target number and sends an SMS alert.
  - `take_message_and_hangup` — captures a clean summary + callback number for non-urgent callers and texts it to you.
  - `reject_spam` — politely terminates telemarketers/scammers and automatically adds them to the blocklist.
- **Owner Call Whisper (`<Dial><Number url="/whisper">`)**: In Live Transfer mode, Twilio privately announces the caller's name and reason to the owner first (*"Press 1 to accept and connect, or press 2 to decline and take a message"*). If declined or unanswered, `/dial-status` speaks a polite fallback to the caller and texts the owner an SMS summary.
- **Auto-Blocklist + Repeat-Caller Memory**:
  - **Auto-Blocklist (`blocklist.json`)**: Numbers flagged by `reject_spam` are auto-blocked; repeat calls receive an instant `<Reject/>` at `/twiml` (zero AI tokens spent) with hit counters and 1-click unblock from the dashboard.
  - **Repeat-Caller Memory (`caller_memory.json`)**: Approved and message callers are remembered so subsequent calls receive a personalized greeting (*"Hi Alex, welcome back..."*) and carry prior context into Gemini's prompt.
- **Owner Status Modes (Dynamic AI Policy)**: Switch live between **Available**, **In a Meeting (Urgent Only)**, **Expecting Delivery / Visitor**, and **Do Not Disturb (Messages Only)** — plus an optional live note (e.g., *"Expecting FedEx package or Dr. Patel"*) injected into Gemini's prompt in real time.
- **Trusted Contacts Whitelist**: Saved numbers in `contacts.json` bypass screening immediately.
- **Live Transfer vs. Simulated Transfer Toggle**: Judges and testers can enter any Forward Target Number on the homepage and switch between **Simulated Transfer** (verbal demo readout) and **Live Transfer (`<Dial>`)** with one click.
- **Real-Time Ops Dashboard & Browser Simulator**: Live transcripts, barge-in alerts, tabbed Contacts / Auto-Blocklist / Caller Memory manager, outbound `Screen Me Now` trigger, and a built-in ConversationRelay WebSocket simulator.

---

## Architecture

```mermaid
flowchart LR
    Caller["Incoming Caller"] --> Twilio["Twilio Voice Number"]
    Twilio -->|"POST /twiml"| FastAPI["FastAPI Backend (main.py)"]
    FastAPI --> Block{"In blocklist.json?"}
    Block -->|"Yes (Repeat Spam)"| Reject["Instant <Reject/> (0 AI tokens)"]
    Block -->|"No"| White{"In contacts.json?"}
    White -->|"Yes (Trusted)"| Bypass["Live <Dial> or Simulated Greeting"]
    White -->|"No (Unknown)"| Relay["<Connect><ConversationRelay> (Personalized if Remembered)"]
    Relay <-->|"wss://.../ws (JSON STT/TTS)"| FastAPI
    FastAPI <-->|"Owner Status + Caller Memory + Tools"| Gemini["Google Gemini 2.5 Flash"]
    FastAPI -->|"calls(sid).update()"| Action{"Verdict Action"}
    Action -->|"approve_and_transfer"| Transfer["/transfer -> /whisper (Press 1/2) -> /dial-status + SMS + Memory"]
    Action -->|"take_message_and_hangup"| Message["/hangup + SMS Summary + Memory"]
    Action -->|"reject_spam"| AutoBlock["/hangup + Auto-Add to blocklist.json"]
    FastAPI <-->|"wss://.../ws/dashboard"| Dashboard["Live Web Dashboard (static/index.html)"]
```

---

## Quick Start (Local Development)

### 1. Prerequisites
- Python 3.12+
- A [Twilio account](https://www.twilio.com/try-twilio) with a Voice-capable phone number.
  > **Hackathon Note:** Twilio ConversationRelay requires an upgraded account (not available on trial accounts). Registered Devpost participants can redeem the hackathon's $25 Twilio promo code under **Billing → Add Funds → Promo Code**. Also accept the Predictive & Generative AI/ML Features Addendum in the Twilio Console.
- A [Google Gemini API key](https://aistudio.google.com/apikey).
- [ngrok](https://ngrok.com/) (or a cloud host like Render / Cloud Run) to expose HTTPS/WSS to Twilio.

### 2. Install & Configure

```bash
git clone https://github.com/satheeshgopal/ai-call-screener.git
cd ai-call-screener
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Edit `.env` with your `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_PHONE_NUMBER`, `OWNER_PHONE_NUMBER`, `GEMINI_API_KEY`, and `PUBLIC_DOMAIN`.

### 3. Run Locally

```bash
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

Expose port `8000` with ngrok:
```bash
ngrok http 8000
```

Set `PUBLIC_DOMAIN` in `.env` to the ngrok hostname (without `https://`), restart Uvicorn, then configure your Twilio Phone Number's **Voice Configuration → A call comes in** webhook to:
```
https://<PUBLIC_DOMAIN>/twiml  (HTTP POST)
```

Open `http://localhost:8000` (or `https://<PUBLIC_DOMAIN>`) to use the dashboard.

---

## Deploying 24/7 for Devpost Judges

### Option A: Render (Blueprint)
1. Push this repo to GitHub.
2. In Render, click **New → Blueprint** and select this repository (`render.yaml` is preconfigured).
3. Fill in the environment variables (`TWILIO_*`, `GEMINI_API_KEY`, `OWNER_PHONE_NUMBER`, and `PUBLIC_DOMAIN=<your-service>.onrender.com`).
4. Point your Twilio number webhook to `https://<your-service>.onrender.com/twiml`.

### Option B: Google Cloud Run (Docker)
```bash
gcloud run deploy ai-call-screener \
  --source . \
  --region us-central1 \
  --allow-unauthenticated \
  --session-affinity \
  --timeout 3600 \
  --set-env-vars "TWILIO_ACCOUNT_SID=...,TWILIO_AUTH_TOKEN=...,TWILIO_PHONE_NUMBER=...,OWNER_PHONE_NUMBER=...,GEMINI_API_KEY=...,PUBLIC_DOMAIN=..."
```
> Enable `--session-affinity` and a long `--timeout` so Twilio ConversationRelay WebSockets stay stable for the duration of every call.

---

## Running Tests

```bash
pytest -v
```

---

## License

This project is open source under the [MIT License](LICENSE).
