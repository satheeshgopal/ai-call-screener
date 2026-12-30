# AI Call Screener & Gatekeeper

**Built for the [Twilio Voice AI Hackathon](https://twilio.devpost.com/) — Track 1: The Voice AI Agent**

A real-time, voice-first AI call screener powered by **Twilio ConversationRelay** and **Google Gemini 2.5 Flash**. Trusted contacts bypass screening instantly; unknown callers converse naturally with an interruptible AI gatekeeper that decides in real time to **Approve & Transfer**, **Take a Message & SMS the Owner**, or **Block Spam** — complete with a live WebSocket dashboard and one-click **Simulated vs. Live Transfer** routing.

---

## Features

- **Real-Time Voice Screening (`<ConversationRelay>`)**: Low-latency Deepgram `nova-3-general` STT + ElevenLabs TTS with full barge-in (`interruptible="any"`) and DTMF detection.
- **Gemini 2.5 Flash Function-Calling Gatekeeper**: Evaluates caller identity and intent in 1–2 spoken sentences and invokes structured routing tools:
  - `approve_and_transfer` — bridges urgent/expected callers (deliveries, doctors, appointments) to your target number and sends an SMS alert.
  - `take_message_and_hangup` — captures a clean summary + callback number for non-urgent legitimate callers and texts it to you.
  - `reject_spam` — politely terminates telemarketers, robocalls, and suspicious callers.
- **Trusted Contacts Whitelist**: Saved numbers in `contacts.json` bypass the AI screener immediately (manageable live from the dashboard).
- **Live Transfer vs. Simulated Transfer Toggle**: Judges and testers can enter any Forward Target Number on the homepage and switch between:
  - **Simulated Transfer (Verbal Demo)**: Speaks the approval & target destination without dialing out.
  - **Live Transfer (`<Dial>`)**: Bridges approved calls directly to the target number via Twilio `<Dial>`.
- **Real-Time Ops Dashboard (`/ws/dashboard`)**: Streams live transcripts, barge-in notifications, screening verdicts, and routing state updates to connected browsers.
- **Built-In Browser Simulator & Outbound Call Trigger**: Test via an outbound Twilio call (`Screen Me Now`) or run the ConversationRelay WebSocket protocol directly in the browser.
- **Optional Admin Passcode**: Set `ADMIN_PASSCODE` in `.env` so public visitors can test calls while only authorized users can change the Forward Target Number.

---

## Architecture

```mermaid
flowchart LR
    Caller["Incoming Caller"] --> Twilio["Twilio Voice Number"]
    Twilio -->|"POST /twiml"| FastAPI["FastAPI Backend (main.py)"]
    FastAPI --> Check{"In contacts.json?"}
    Check -->|"Yes (Whitelisted)"| Bypass["Live <Dial> or Simulated Greeting"]
    Check -->|"No (Unknown)"| Relay["TwiML <Connect><ConversationRelay>"]
    Relay <-->|"wss://.../ws (JSON STT/TTS)"| FastAPI
    FastAPI <-->|"Tool Calling"| Gemini["Google Gemini 2.5 Flash"]
    FastAPI -->|"calls(sid).update()"| Action{"Verdict Action"}
    Action -->|"approve_and_transfer"| Transfer["/transfer (<Dial> or Simulated) + SMS"]
    Action -->|"take_message_and_hangup"| Message["/hangup + SMS Summary"]
    Action -->|"reject_spam"| Block["/hangup (Spam Blocked)"]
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
git clone <your-repo-url>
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
