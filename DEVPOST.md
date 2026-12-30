# Devpost Submission Draft — AI Call Screener & Gatekeeper

> Copy and adapt the sections below into your Devpost submission form at [twilio.devpost.com](https://twilio.devpost.com/).

## Track
**Track 1: The Voice AI Agent**

## Elevator Pitch
A context-aware AI phone gatekeeper powered by Twilio ConversationRelay and Gemini 2.5 Flash that auto-blocks repeat spammers, lets trusted contacts ring through, screens unknown callers based on your live availability status, remembers repeat callers by name, and bridges approved calls with a private Owner Call Whisper (`Press 1 to accept`).

---

## Inspiration
Unknown phone calls force a lose-lose choice: answer and risk wasting time on robocalls and spam, or ignore and miss urgent deliveries, doctors, or expected interviews. We built **AI Call Screener & Gatekeeper** to put a fast, conversational, context-aware voice assistant in front of your phone line—one that adapts to whether you're available, in a meeting, or expecting a delivery, and executes real telephony actions automatically.

## What It Does
1. **3-Stage Call Routing Pipeline (`/twiml`)**:
   - **Auto-Blocklist**: Repeat spammers previously rejected by Gemini receive an instant `<Reject/>` (zero AI tokens spent).
   - **Trusted Contacts Whitelist**: Saved numbers in `contacts.json` bypass screening and connect immediately.
   - **Personalized AI Screening**: Unknown callers connect to **Twilio ConversationRelay** (`Deepgram nova-3-general` STT + `ElevenLabs` TTS + `interruptible="any"`), with a personalized welcome greeting if the number is recognized from **Repeat-Caller Memory**.
2. **Owner Status Modes (Dynamic Context Screening)**: Switch between *Available*, *In a Meeting (Urgent Only)*, *Expecting Delivery / Visitor*, or *Do Not Disturb*—plus an optional live note (e.g., *"Expecting FedEx package or Dr. Patel"*). Every new call injects this live policy into Gemini's system prompt.
3. **Gemini 2.5 Flash Function-Calling Gatekeeper**:
   - `approve_and_transfer` — Saves caller memory, texts an SMS alert, and redirects to `/transfer`.
   - `take_message_and_hangup` — Saves caller memory, captures a callback summary, texts the owner, and hangs up cleanly.
   - `reject_spam` — Auto-adds the caller to `blocklist.json` and ends the call.
4. **Owner Call Whisper (`/whisper` → `/whisper-decision` → `/dial-status`)**: In Live Transfer mode, Twilio privately announces *"Alex is calling regarding FedEx delivery. Press 1 to accept or 2 to decline"* before bridging the caller. Declined or unanswered transfers automatically play a polite fallback to the caller and text an SMS summary.
5. **Live Ops Dashboard (`/ws/dashboard`)**: Real-time transcripts, barge-in alerts, one-click **Simulated vs. Live Transfer** + **Call Whisper** toggles, Owner Status controls, tabbed Contacts / Auto-Blocklist / Caller Memory manager, outbound `Screen Me Now` test trigger, and a built-in Browser WebSocket Simulator.

## How We Built It
- **Twilio Voice, ConversationRelay & SMS**: Handles live STT/TTS streaming, barge-in interruptions, `<Reject>`, `<Dial><Number url="/whisper">`, `<Gather>`, `<Dial action="/dial-status">`, REST call redirects (`calls.update()`), and SMS alerts.
- **Google Gemini 2.5 Flash (`google-genai`)**: Powers low-latency conversational screening and structured function calling off the event loop (`asyncio.to_thread`).
- **FastAPI + WebSockets**: Serves TwiML webhooks, the ConversationRelay socket (`/ws`), REST management APIs, and the live dashboard broadcast socket (`/ws/dashboard`).

## Challenges We Ran Into
- **Keeping Voice Latency Low During Tool Execution**: Offloading synchronous Gemini inference and Twilio REST calls to worker threads (`asyncio.to_thread`) prevented WebSocket stalls during live calls.
- **Graceful Call Whisper Decline Fallback**: Ensuring that when an owner presses `2` (or doesn't answer) during `<Number url="/whisper">`, the owner leg hangs up cleanly while `/dial-status` speaks a polite message fallback to the waiting caller and texts the owner.
- **Effortless Testing for Judges**: Combining a homepage **Simulated vs. Live Transfer** switch, an outbound test trigger (`Screen Me Now`), and a browser ConversationRelay simulator lets judges verify every path in under 60 seconds.

## What's Next
- Persist contacts, blocklist, and caller memory in PostgreSQL / Firestore with multi-tenant accounts.
- Integrate Twilio Conversation Intelligence for post-call sentiment and spam risk scoring.
- Add calendar integration (Google Calendar) to switch Owner Status into *In a Meeting* automatically.

---

## 3-Minute YouTube Demo Script (Devpost Checklist)

- **0:00 – 0:15 (Hook — Live Call Immediately!)**: Show the dashboard on screen and dial the Twilio number on speakerphone. Let the AI screener answer live in the first 10 seconds.
- **0:15 – 0:55 (Scenario 1: Delivery Approval + Barge-In + Call Whisper)**: Interrupt the AI mid-sentence (*"Alex from FedEx at the gate with a signature package"*). Show the barge-in alert, `APPROVED` verdict, **Owner Call Whisper** (`Press 1 to accept`), and **Caller Memory** saving Alex for next time.
- **0:55 – 1:30 (Scenario 2: Spam Auto-Blocklist)**: Trigger a spam pitch (*"car extended warranty"*). Show `BLOCKED` + the number appearing automatically under **Auto-Blocklist**, then dial again to show instant `AUTO_BLOCKED` rejection with zero AI latency.
- **1:30 – 2:00 (Scenario 3: Owner Status Mode — In a Meeting)**: Click **In a Meeting**, call as a non-urgent recruiter, and show Gemini politely taking a message (`MESSAGE`) and sending an SMS summary instead of interrupting.
- **2:00 – 2:35 (Architecture & Twilio Stack)**: Briefly flash the Mermaid architecture diagram covering `/twiml` → Auto-Blocklist / Whitelist / `<ConversationRelay>` → Gemini 2.5 Flash → `/transfer` + `/whisper` + SMS.
- **2:35 – 2:55 (Try It Yourself)**: Show the live phone number / hosted dashboard URL and close cleanly under 3 minutes.
