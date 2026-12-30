# Devpost Submission Draft — AI Call Screener & Gatekeeper

> Copy and adapt the sections below into your Devpost submission form at [twilio.devpost.com](https://twilio.devpost.com/).

## Track
**Track 1: The Voice AI Agent**

## Elevator Pitch
An intelligent, real-time AI phone gatekeeper powered by Twilio ConversationRelay and Gemini 2.5 Flash that lets trusted contacts ring straight through, interrogates unknown callers naturally with instant barge-in, and routes calls by live transfer, SMS message capture, or spam rejection.

---

## Inspiration
Unknown phone calls force a lose-lose choice: answer and risk wasting time on robocalls and spam, or ignore and miss urgent deliveries, doctors, or expected interviews. We built **AI Call Screener & Gatekeeper** to put a fast, conversational, voice-first assistant on your phone line—one that sounds natural, handles real-time interruptions, and takes concrete telephony actions automatically.

## What It Does
1. **Instant Whitelist Bypass**: When a call arrives at `/twiml`, saved contacts in `contacts.json` bypass AI screening and connect directly to the owner's forward target.
2. **Real-Time AI Voice Screening**: Unlisted callers are routed to Twilio **ConversationRelay** (`Deepgram nova-3-general` STT + `ElevenLabs` TTS + `interruptible="any"`).
3. **Structured Decision Making**: **Gemini 2.5 Flash** asks who is calling and why in short, natural spoken turns, then invokes one of three function tools:
   - `approve_and_transfer` — Transfers urgent/expected calls via `/transfer` (`<Dial>` in Live Mode or verbal readout in Simulated Demo Mode) and texts the owner via Twilio SMS.
   - `take_message_and_hangup` — Takes a message and callback number from non-urgent callers, ends the call cleanly, and sends an SMS summary.
   - `reject_spam` — Politely declines telemarketers/scammers and hangs up automatically.
4. **Live Ops Dashboard & Routing Control**: A real-time WebSocket dashboard (`/ws/dashboard`) displays live transcripts, barge-in events, trusted contacts, call logs, an outbound test trigger (`Screen Me Now`), and a one-click **Simulated vs. Live Transfer** mode toggle.

## How We Built It
- **Twilio Voice & ConversationRelay**: Handles real-time telephony, speech recognition, neural TTS synthesis, barge-in interruptions, DTMF detection, live call redirection (`calls(sid).update()`), and SMS alerts.
- **Google Gemini 2.5 Flash (`google-genai`)**: Powers low-latency conversational reasoning and deterministic function calling, executed off the asyncio event loop (`asyncio.to_thread`) so live WebSockets never block.
- **FastAPI + WebSockets**: Serves TwiML webhooks (`/twiml`, `/transfer`, `/hangup`), the ConversationRelay socket (`/ws`), REST management APIs, and the live dashboard broadcast socket (`/ws/dashboard`).

## Challenges We Ran Into
- **Keeping Voice Latency Low During Tool Execution**: Running Gemini synchronously on a FastAPI WebSocket loop stalls concurrent dashboard updates; offloading inference and Twilio REST calls to worker threads kept responses snappy.
- **Clean TTS Handoff Before Redirect**: Redirecting a call immediately after emitting the final token cuts off the agent's closing sentence; scheduling the call redirect after a short playback buffer lets ConversationRelay finish speaking naturally before `<Dial>` or `<Hangup>`.
- **Making Testing Effortless for Judges**: Adding a homepage toggle between **Simulated Transfer** and **Live Transfer** plus an outbound test trigger lets anyone verify every path without needing two physical phones.

## What's Next
- Persist call logs and contacts in PostgreSQL / Firestore with multi-user accounts.
- Add Twilio Conversation Intelligence post-call analytics and caller reputation scoring.
- Support live "whisper" announcements (`<Dial><Number url="...">`) so the owner hears who is calling before accepting.

---

## 3-Minute YouTube Demo Script (Devpost Checklist)

- **0:00 – 0:15 (Hook — Live Call Immediately!)**: Show the dashboard on screen and dial the Twilio number on speakerphone. Let the AI screener answer live in the first 10 seconds ("Hi, you've reached the AI call assistant...").
- **0:15 – 0:55 (Scenario 1: Legitimate Delivery + Barge-In)**: Interrupt the AI mid-sentence ("Hey, I'm Alex from FedEx at the gate with a signature package"). Show the barge-in event on the dashboard, the `APPROVED` verdict pill, and the Simulated or Live Transfer completing + SMS arriving.
- **0:55 – 1:30 (Scenario 2: Spam Rejection)**: Trigger a second call (using `Screen Me Now`) and pitch an extended car warranty. Show the AI firmly rejecting the call, logging `BLOCKED`, and hanging up automatically.
- **1:30 – 2:00 (Scenario 3: Whitelisted Contact Bypass)**: Add your phone number under **Trusted Contacts**, call again, and show instant `WHITELISTED` bypass without screening.
- **2:00 – 2:35 (Architecture & Twilio Stack)**: Briefly flash the Mermaid architecture diagram and explain how `/twiml` → `<ConversationRelay>` → `/ws` → Gemini 2.5 Flash function-calling → `/transfer` & SMS work together.
- **2:35 – 2:55 (Try It Yourself)**: Show the live phone number / hosted dashboard URL and close cleanly under 3 minutes.
