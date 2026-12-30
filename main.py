import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Set
from urllib.parse import quote

from dotenv import load_dotenv
from fastapi import FastAPI, Form, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from google import genai
from google.genai import types
from pydantic import BaseModel
from twilio.rest import Client
from twilio.twiml.voice_response import Connect, Dial, VoiceResponse

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("call-screener")

TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID", "").strip()
TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN", "").strip()
TWILIO_PHONE_NUMBER = os.getenv("TWILIO_PHONE_NUMBER", "").strip()
OWNER_PHONE_NUMBER = os.getenv("OWNER_PHONE_NUMBER", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
PUBLIC_DOMAIN = (
    os.getenv("PUBLIC_DOMAIN", "")
    .replace("https://", "")
    .replace("http://", "")
    .strip("/")
)
ADMIN_PASSCODE = os.getenv("ADMIN_PASSCODE", "").strip()

GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
TTS_PROVIDER = os.getenv("TTS_PROVIDER", "ElevenLabs").strip() or "ElevenLabs"
TRANSCRIPTION_PROVIDER = os.getenv("TRANSCRIPTION_PROVIDER", "Deepgram").strip() or "Deepgram"
SPEECH_MODEL = os.getenv("SPEECH_MODEL", "nova-3-general").strip() or "nova-3-general"

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
CONTACTS_FILE = Path(os.getenv("CONTACTS_FILE", str(BASE_DIR / "contacts.json")))

app = FastAPI(title="AI Call Screener & Gatekeeper")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

gemini_client: Optional[genai.Client] = (
    genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
)
twilio_client: Optional[Client] = (
    Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
    if TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN
    else None
)

# Runtime routing state configurable from the homepage
app_state = {
    "forward_to": OWNER_PHONE_NUMBER,
    "simulated_transfer": True,  # True = verbal simulated transfer; False = live Twilio <Dial>
}

call_sessions: Dict[str, dict] = {}
call_logs: List[dict] = []
dashboard_clients: Set[WebSocket] = set()

SCREENER_SYSTEM_PROMPT = """
You are a polite, sharp personal AI call screener answering calls for the phone owner.
The caller is NOT in the owner's saved contacts. Your job is to quickly find out:
1. Who is calling (their name or company).
2. Why they are calling (the specific purpose).

Rules:
- Keep every response short (1 to 2 natural spoken sentences). Never use markdown, bullet points, or emojis.
- Be polite and welcoming to legitimate callers (deliveries, doctors, appointments, recruiters, friends, urgent matters).
- Firmly reject obvious spam, robocalls, unsolicited sales pitches, or callers who refuse to state their purpose.
- Once you have enough information, say a brief closing sentence to the caller AND invoke ONE of your tools:
  * approve_and_transfer: For urgent, personal, delivery, medical, or expected business calls.
  * take_message_and_hangup: For legitimate non-urgent callers who just want to leave a note or callback request.
  * reject_spam: For telemarketers, scammers, or suspicious callers.
""".strip()

WELCOME_GREETING = (
    "Hi, you've reached the AI call assistant. "
    "May I ask who's calling and what this is regarding?"
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_phone(num: str) -> str:
    cleaned = "".join(ch for ch in (num or "") if ch.isdigit() or ch == "+")
    if cleaned.count("+") > 1:
        cleaned = "+" + cleaned.replace("+", "")
    elif "+" in cleaned and not cleaned.startswith("+"):
        cleaned = cleaned.replace("+", "")
    return cleaned


def load_contacts() -> List[dict]:
    if not CONTACTS_FILE.exists():
        default_contacts = [{"name": "Sample Trusted Contact", "phone": "+15550001111"}]
        CONTACTS_FILE.write_text(json.dumps(default_contacts, indent=2))
        return default_contacts
    try:
        return json.loads(CONTACTS_FILE.read_text())
    except json.JSONDecodeError:
        logger.warning("contacts.json was invalid JSON; resetting to empty list.")
        return []


def save_contacts(contacts: List[dict]) -> None:
    CONTACTS_FILE.write_text(json.dumps(contacts, indent=2))


def find_contact(phone: str) -> Optional[dict]:
    target = normalize_phone(phone)
    if not target:
        return None
    for c in load_contacts():
        if normalize_phone(c.get("phone", "")) == target:
            return c
    return None


def get_public_host(request: Optional[Request] = None) -> str:
    if PUBLIC_DOMAIN:
        return PUBLIC_DOMAIN
    if request is not None:
        return request.headers.get("x-forwarded-host") or request.headers.get("host", "")
    return ""


async def broadcast_event(event: dict) -> None:
    dead: List[WebSocket] = []
    payload = json.dumps(event)
    for ws in list(dashboard_clients):
        try:
            await ws.send_text(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        dashboard_clients.discard(ws)


def _send_sms_alert_sync(body_text: str) -> None:
    target = app_state["forward_to"]
    if not twilio_client or not TWILIO_PHONE_NUMBER or not target:
        return
    try:
        twilio_client.messages.create(
            to=target,
            from_=TWILIO_PHONE_NUMBER,
            body=body_text[:1500],
        )
    except Exception as exc:
        logger.warning("Failed to send SMS alert: %s", exc)


async def send_sms_alert(body_text: str) -> None:
    await asyncio.to_thread(_send_sms_alert_sync, body_text)


# --- Gemini Function-Calling Tool Declarations ---

screener_tools = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="approve_and_transfer",
            description="Approve a legitimate/urgent caller and transfer the live call to the forward target.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "caller_name": types.Schema(
                        type=types.Type.STRING, description="Name of the caller"
                    ),
                    "reason": types.Schema(
                        type=types.Type.STRING, description="Short reason for the call"
                    ),
                },
                required=["caller_name", "reason"],
            ),
        ),
        types.FunctionDeclaration(
            name="take_message_and_hangup",
            description="Record a message for a non-urgent legitimate caller and end the call.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "caller_name": types.Schema(
                        type=types.Type.STRING, description="Name of the caller"
                    ),
                    "callback_number": types.Schema(
                        type=types.Type.STRING, description="Best callback number if given"
                    ),
                    "summary": types.Schema(
                        type=types.Type.STRING, description="Summary of the message"
                    ),
                },
                required=["caller_name", "summary"],
            ),
        ),
        types.FunctionDeclaration(
            name="reject_spam",
            description="Block and hang up on spam, telemarketers, or suspicious callers.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "reason": types.Schema(
                        type=types.Type.STRING, description="Why the call was flagged as spam"
                    ),
                },
                required=["reason"],
            ),
        ),
    ]
)


# --- Pydantic Models ---


class ContactIn(BaseModel):
    name: str
    phone: str


class SettingsIn(BaseModel):
    forward_to: str
    simulated_transfer: bool
    passcode: Optional[str] = None


class OutboundCallRequest(BaseModel):
    to_number: str


# --- HTTP Endpoints ---


@app.get("/")
async def serve_dashboard():
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "active_calls": len(call_sessions),
        "routing": app_state,
        "gemini_configured": gemini_client is not None,
        "twilio_configured": bool(twilio_client and TWILIO_PHONE_NUMBER),
    }


@app.get("/api/contacts")
async def get_contacts():
    return {"contacts": load_contacts()}


@app.post("/api/contacts")
async def add_contact(contact: ContactIn):
    contacts = load_contacts()
    norm = normalize_phone(contact.phone)
    if not norm:
        raise HTTPException(status_code=400, detail="Invalid phone number")
    contacts = [c for c in contacts if normalize_phone(c["phone"]) != norm]
    contacts.append({"name": contact.name.strip() or "Trusted Contact", "phone": norm})
    save_contacts(contacts)
    await broadcast_event({"type": "contacts_updated", "contacts": contacts})
    return {"contacts": contacts}


@app.delete("/api/contacts/{phone:path}")
async def delete_contact(phone: str):
    norm = normalize_phone(phone)
    contacts = [c for c in load_contacts() if normalize_phone(c["phone"]) != norm]
    save_contacts(contacts)
    await broadcast_event({"type": "contacts_updated", "contacts": contacts})
    return {"contacts": contacts}


@app.post("/api/settings")
async def update_settings(
    settings: SettingsIn,
    x_admin_passcode: Optional[str] = Header(default=None),
):
    if ADMIN_PASSCODE:
        provided = (settings.passcode or x_admin_passcode or "").strip()
        if provided != ADMIN_PASSCODE:
            raise HTTPException(status_code=403, detail="Invalid admin passcode.")

    norm_target = normalize_phone(settings.forward_to)
    if not settings.simulated_transfer and not norm_target:
        raise HTTPException(
            status_code=400,
            detail="Enter a Forward Target Number before enabling Live Transfer.",
        )

    app_state["forward_to"] = norm_target
    app_state["simulated_transfer"] = settings.simulated_transfer
    await broadcast_event({"type": "settings_updated", "settings": app_state})
    return app_state


@app.post("/api/outbound-call")
async def trigger_outbound_call(body: OutboundCallRequest, request: Request):
    """Simulates a non-contact call by dialing your phone and running the AI screener."""
    host = get_public_host(request)
    if not twilio_client or not TWILIO_PHONE_NUMBER or not host:
        raise HTTPException(
            status_code=400,
            detail="Missing Twilio credentials or PUBLIC_DOMAIN in .env",
        )
    to_number = normalize_phone(body.to_number)
    if not to_number:
        raise HTTPException(status_code=400, detail="Enter a valid phone number in E.164 format.")
    try:
        call = await asyncio.to_thread(
            twilio_client.calls.create,
            to=to_number,
            from_=TWILIO_PHONE_NUMBER,
            url=f"https://{host}/twiml?force_screen=1",
        )
        return {"status": "calling", "call_sid": call.sid}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# --- Twilio Voice Webhooks ---


@app.api_route("/twiml", methods=["GET", "POST"])
async def twiml_webhook(
    request: Request,
    From: str = Form(default=""),
    CallSid: str = Form(default=""),
):
    """Routes known contacts directly to forward target; routes unknown callers to AI Screener."""
    host = get_public_host(request)
    caller_from = From or request.query_params.get("From", "")
    call_sid = CallSid or request.query_params.get("CallSid", "")
    force_screen = request.query_params.get("force_screen") == "1"
    contact = None if force_screen else find_contact(caller_from)

    response = VoiceResponse()

    if contact:
        target = app_state["forward_to"]
        is_sim = app_state["simulated_transfer"] or not target
        mode_label = "Simulated Transfer" if is_sim else f"Live Dial -> {target}"

        record = {
            "call_sid": call_sid or "direct",
            "caller": caller_from or "unknown",
            "verdict": "WHITELISTED",
            "summary": f"Saved contact ({contact['name']}) bypassed AI screener ({mode_label}).",
            "timestamp": now_iso(),
        }
        call_logs.insert(0, record)
        await broadcast_event({"type": "verdict", "record": record})

        if not is_sim:
            response.say(f"Connecting {contact['name']}.", voice="Polly.Joanna")
            dial = Dial()
            dial.number(target)
            response.append(dial)
        else:
            dest_text = f" to {target}" if target else ""
            response.say(
                f"Simulated transfer: Welcome back {contact['name']}. "
                f"You bypassed the AI screener and would now be connected{dest_text}. Goodbye!",
                voice="Polly.Joanna",
            )
            response.hangup()
        return Response(content=str(response), media_type="application/xml")

    connect = Connect()
    connect.conversation_relay(
        url=f"wss://{host}/ws",
        welcome_greeting=WELCOME_GREETING,
        tts_provider=TTS_PROVIDER,
        transcription_provider=TRANSCRIPTION_PROVIDER,
        speech_model=SPEECH_MODEL,
        interruptible="any",
        dtmf_detection=True,
    )
    response.append(connect)
    return Response(content=str(response), media_type="application/xml")


@app.api_route("/transfer", methods=["GET", "POST"])
async def transfer_webhook(request: Request):
    """TwiML target invoked when Gemini approves a caller."""
    caller_name = request.query_params.get("name", "an approved caller")
    reason = request.query_params.get("reason", "a verified call")
    target = app_state["forward_to"]

    response = VoiceResponse()
    if app_state["simulated_transfer"] or not target:
        dest_phrase = f" to {target}" if target else ""
        response.say(
            f"Simulated transfer complete: Screening passed for {caller_name} regarding {reason}. "
            f"In live transfer mode, this call would now ring{dest_phrase}. Goodbye!",
            voice="Polly.Joanna",
        )
        response.hangup()
    else:
        response.say("Thank you. Transferring your call now.", voice="Polly.Joanna")
        dial = Dial()
        dial.number(target)
        response.append(dial)
    return Response(content=str(response), media_type="application/xml")


@app.api_route("/hangup", methods=["GET", "POST"])
async def hangup_webhook():
    response = VoiceResponse()
    response.hangup()
    return Response(content=str(response), media_type="application/xml")


# --- WebSockets ---


@app.websocket("/ws/dashboard")
async def dashboard_ws(websocket: WebSocket):
    await websocket.accept()
    dashboard_clients.add(websocket)
    await websocket.send_text(
        json.dumps(
            {
                "type": "init",
                "twilio_number": TWILIO_PHONE_NUMBER,
                "public_domain": PUBLIC_DOMAIN,
                "contacts": load_contacts(),
                "settings": app_state,
                "logs": call_logs[:20],
                "passcode_required": bool(ADMIN_PASSCODE),
                "gemini_configured": gemini_client is not None,
                "twilio_configured": bool(twilio_client and TWILIO_PHONE_NUMBER),
            }
        )
    )
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        dashboard_clients.discard(websocket)


def _update_twilio_call_sync(call_sid: str, url: str) -> None:
    if twilio_client:
        twilio_client.calls(call_sid).update(url=url, method="POST")


async def execute_call_action(
    call_sid: str,
    caller: str,
    fn_name: str,
    args: dict,
    host: str = "",
    websocket: Optional[WebSocket] = None,
) -> None:
    """Executes the Twilio call routing action after letting TTS finish speaking."""
    await asyncio.sleep(3.5)
    resolved_host = host or PUBLIC_DOMAIN
    target = app_state["forward_to"]
    is_sim = app_state["simulated_transfer"] or not target

    try:
        if fn_name == "approve_and_transfer":
            name = args.get("caller_name", "Unknown")
            reason = args.get("reason", "Not specified")
            route_note = (
                f"Simulated -> {target or 'No target set'}"
                if is_sim
                else f"Live Dial -> {target}"
            )
            record = {
                "call_sid": call_sid,
                "caller": caller,
                "verdict": "APPROVED",
                "summary": f"{name} — {reason} [{route_note}]",
                "timestamp": now_iso(),
            }
            call_logs.insert(0, record)
            await broadcast_event({"type": "verdict", "record": record})
            await send_sms_alert(
                f"[Call Screener] Approved ({route_note}) from {name} ({caller}): {reason}"
            )
            if twilio_client and resolved_host and call_sid.startswith("CA"):
                transfer_url = (
                    f"https://{resolved_host}/transfer"
                    f"?name={quote(name)}&reason={quote(reason)}"
                )
                await asyncio.to_thread(_update_twilio_call_sync, call_sid, transfer_url)
            elif websocket is not None:
                try:
                    await websocket.send_text(
                        json.dumps({"type": "end", "handoffData": json.dumps(record)})
                    )
                except Exception:
                    pass

        elif fn_name == "take_message_and_hangup":
            name = args.get("caller_name", "Unknown")
            cb = args.get("callback_number") or caller
            summary = args.get("summary", "")
            record = {
                "call_sid": call_sid,
                "caller": caller,
                "verdict": "MESSAGE",
                "summary": f"From {name} (Callback: {cb}): {summary}",
                "timestamp": now_iso(),
            }
            call_logs.insert(0, record)
            await broadcast_event({"type": "verdict", "record": record})
            await send_sms_alert(f"[Call Screener] Message from {name} ({cb}): {summary}")
            if twilio_client and resolved_host and call_sid.startswith("CA"):
                await asyncio.to_thread(
                    _update_twilio_call_sync,
                    call_sid,
                    f"https://{resolved_host}/hangup",
                )
            elif websocket is not None:
                try:
                    await websocket.send_text(json.dumps({"type": "end"}))
                except Exception:
                    pass

        elif fn_name == "reject_spam":
            reason = args.get("reason", "Spam detected")
            record = {
                "call_sid": call_sid,
                "caller": caller,
                "verdict": "BLOCKED",
                "summary": f"Spam blocked: {reason}",
                "timestamp": now_iso(),
            }
            call_logs.insert(0, record)
            await broadcast_event({"type": "verdict", "record": record})
            if twilio_client and resolved_host and call_sid.startswith("CA"):
                await asyncio.to_thread(
                    _update_twilio_call_sync,
                    call_sid,
                    f"https://{resolved_host}/hangup",
                )
            elif websocket is not None:
                try:
                    await websocket.send_text(json.dumps({"type": "end"}))
                except Exception:
                    pass
    except Exception as exc:
        logger.exception("Error executing call action %s for %s: %s", fn_name, call_sid, exc)
        await broadcast_event(
            {"type": "status", "message": f"Routing error ({fn_name}): {exc}"}
        )


def _create_screener_chat():
    if gemini_client is None:
        return None
    return gemini_client.chats.create(
        model=GEMINI_MODEL,
        config=types.GenerateContentConfig(
            system_instruction=SCREENER_SYSTEM_PROMPT,
            tools=[screener_tools],
            temperature=0.4,
        ),
    )


@app.websocket("/ws")
async def twilio_media_ws(websocket: WebSocket):
    await websocket.accept()
    call_sid: Optional[str] = None
    caller = "unknown"
    ws_host = PUBLIC_DOMAIN or websocket.headers.get("host", "")

    try:
        while True:
            raw = await websocket.receive_text()
            data = json.loads(raw)
            msg_type = data.get("type")

            if msg_type == "setup":
                call_sid = data.get("callSid", "unknown")
                caller = data.get("from", "unknown")
                is_reconnect = data.get("connectionType") == "reconnect"

                if not is_reconnect or call_sid not in call_sessions:
                    call_sessions[call_sid] = {
                        "caller": caller,
                        "chat": _create_screener_chat(),
                        "action_triggered": False,
                    }
                    await broadcast_event(
                        {"type": "call_started", "call_sid": call_sid, "caller": caller}
                    )
                    await broadcast_event(
                        {"type": "transcript", "role": "agent", "text": WELCOME_GREETING}
                    )
                else:
                    await broadcast_event(
                        {"type": "status", "message": f"Reconnected call session {call_sid}"}
                    )

            elif msg_type == "prompt":
                user_text = data.get("voicePrompt", "").strip()
                if not user_text or not call_sid or call_sid not in call_sessions:
                    continue

                await broadcast_event(
                    {"type": "transcript", "role": "user", "text": user_text}
                )

                session = call_sessions[call_sid]
                chat = session.get("chat")
                if chat is None:
                    fallback = (
                        "I'm sorry, the AI screener isn't configured with a Gemini API key yet. "
                        "Please try again later."
                    )
                    await websocket.send_text(
                        json.dumps({"type": "text", "token": fallback, "last": True})
                    )
                    await broadcast_event(
                        {"type": "transcript", "role": "agent", "text": fallback}
                    )
                    continue

                try:
                    response = await asyncio.to_thread(chat.send_message, user_text)
                except Exception as exc:
                    logger.exception("Gemini inference failed: %s", exc)
                    fallback = "Sorry, I had trouble catching that. Could you repeat who is calling and why?"
                    await websocket.send_text(
                        json.dumps({"type": "text", "token": fallback, "last": True})
                    )
                    await broadcast_event(
                        {"type": "transcript", "role": "agent", "text": fallback}
                    )
                    continue

                spoken_text = (response.text or "").strip()
                chosen_call = None
                if response.function_calls:
                    chosen_call = response.function_calls[0]
                    if not spoken_text:
                        if chosen_call.name == "approve_and_transfer":
                            spoken_text = (
                                "Got it, thank you. Please hold while I connect you now."
                            )
                        elif chosen_call.name == "take_message_and_hangup":
                            spoken_text = (
                                "Thank you for calling. I've noted your message and will pass "
                                "it along right away. Goodbye."
                            )
                        else:
                            spoken_text = (
                                "Sorry, we aren't accepting unsolicited calls right now. Goodbye."
                            )

                if spoken_text:
                    await websocket.send_text(
                        json.dumps({"type": "text", "token": spoken_text, "last": True})
                    )
                    await broadcast_event(
                        {"type": "transcript", "role": "agent", "text": spoken_text}
                    )

                if chosen_call and not session.get("action_triggered"):
                    session["action_triggered"] = True
                    args = dict(chosen_call.args) if chosen_call.args else {}
                    asyncio.create_task(
                        execute_call_action(
                            call_sid,
                            caller,
                            chosen_call.name,
                            args,
                            host=ws_host,
                            websocket=websocket,
                        )
                    )

            elif msg_type == "interrupt":
                interrupted = data.get("utteranceUntilInterrupt", "")
                note = (
                    f'Caller interrupted AI screener (after: "{interrupted[:60]}")'
                    if interrupted
                    else "Caller interrupted AI screener"
                )
                await broadcast_event({"type": "status", "message": note})

            elif msg_type == "dtmf":
                digit = data.get("digit", "")
                await broadcast_event(
                    {"type": "status", "message": f"Caller pressed keypad digit: {digit}"}
                )

            elif msg_type == "error":
                desc = data.get("description", "Unknown ConversationRelay error")
                logger.error("ConversationRelay error on %s: %s", call_sid, desc)
                await broadcast_event(
                    {"type": "status", "message": f"ConversationRelay error: {desc}"}
                )

    except WebSocketDisconnect:
        pass
    finally:
        if call_sid and call_sid in call_sessions:
            del call_sessions[call_sid]
        if call_sid:
            await broadcast_event({"type": "call_ended", "call_sid": call_sid})
