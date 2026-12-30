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
from twilio.twiml.voice_response import Connect, Dial, Gather, VoiceResponse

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
BLOCKLIST_FILE = Path(os.getenv("BLOCKLIST_FILE", str(BASE_DIR / "blocklist.json")))
MEMORY_FILE = Path(os.getenv("MEMORY_FILE", str(BASE_DIR / "caller_memory.json")))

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

OWNER_STATUS_POLICIES: Dict[str, dict] = {
    "available": {
        "label": "Available (Standard)",
        "instruction": (
            "The owner is currently AVAILABLE. Approve urgent, personal, delivery, medical, "
            "or expected business calls; take messages for non-urgent calls; reject spam."
        ),
    },
    "meeting": {
        "label": "In a Meeting (Urgent Only)",
        "instruction": (
            "The owner is currently IN A MEETING. Only use approve_and_transfer for true emergencies "
            "(family emergency, urgent medical issue, or a delivery waiting at the door right now). "
            "For all other legitimate callers, politely explain the owner is in a meeting and use "
            "take_message_and_hangup. Still reject spam firmly."
        ),
    },
    "expecting": {
        "label": "Expecting Delivery / Visitor",
        "instruction": (
            "The owner is ACTIVELY EXPECTING a delivery, courier, or scheduled visitor. "
            "Fast-track any matching delivery, courier, or visitor to approve_and_transfer right away. "
            "Screen other unknown callers normally and reject spam."
        ),
    },
    "dnd": {
        "label": "Do Not Disturb (Messages Only)",
        "instruction": (
            "The owner is in DO NOT DISTURB mode and cannot take live calls right now. "
            "Do NOT use approve_and_transfer unless it is a critical life-safety emergency. "
            "Politely let legitimate callers know the owner is unavailable and use "
            "take_message_and_hangup. Reject spam firmly."
        ),
    },
}

# Runtime routing & screening state configurable from the homepage
app_state = {
    "forward_to": OWNER_PHONE_NUMBER,
    "simulated_transfer": True,  # True = verbal simulated transfer; False = live Twilio <Dial>
    "whisper_enabled": True,  # When Live Transfer is on, announce caller to owner & require pressing 1
    "owner_status": "available",  # available | meeting | expecting | dnd
    "owner_note": "",  # Optional live context injected into Gemini prompt
}

call_sessions: Dict[str, dict] = {}
call_logs: List[dict] = []
whisper_decisions: Dict[str, str] = {}
dashboard_clients: Set[WebSocket] = set()

BASE_SCREENER_SYSTEM_PROMPT = """
You are a polite, sharp personal AI call screener answering calls for the phone owner.
The caller is NOT in the owner's saved contacts. Your job is to quickly find out:
1. Who is calling (their name or company).
2. Why they are calling (the specific purpose).

Rules:
- Keep every response short (1 to 2 natural spoken sentences). Never use markdown, bullet points, or emojis.
- Be polite and welcoming to legitimate callers (deliveries, doctors, appointments, recruiters, friends, urgent matters).
- Firmly reject obvious spam, robocalls, unsolicited sales pitches, or callers who refuse to state their purpose.
- Once you have enough information, say a brief closing sentence to the caller AND invoke ONE of your tools:
  * approve_and_transfer: For calls allowed through under the owner's current availability policy.
  * take_message_and_hangup: For legitimate callers who should leave a note or callback request.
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


def is_real_phone(num: str) -> bool:
    norm = normalize_phone(num)
    digits = "".join(ch for ch in norm if ch.isdigit())
    return len(digits) >= 7


# --- Persistent Stores (Contacts, Auto-Blocklist, Repeat-Caller Memory) ---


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


def load_blocklist() -> List[dict]:
    if not BLOCKLIST_FILE.exists():
        BLOCKLIST_FILE.write_text("[]")
        return []
    try:
        return json.loads(BLOCKLIST_FILE.read_text())
    except json.JSONDecodeError:
        logger.warning("blocklist.json was invalid JSON; resetting to empty list.")
        return []


def save_blocklist(entries: List[dict]) -> None:
    BLOCKLIST_FILE.write_text(json.dumps(entries, indent=2))


def find_blocked(phone: str) -> Optional[dict]:
    target = normalize_phone(phone)
    if not target:
        return None
    for item in load_blocklist():
        if normalize_phone(item.get("phone", "")) == target:
            return item
    return None


def add_to_blocklist(phone: str, reason: str, source: str = "auto") -> List[dict]:
    norm = normalize_phone(phone)
    entries = load_blocklist()
    if not is_real_phone(norm):
        return entries
    for item in entries:
        if normalize_phone(item.get("phone", "")) == norm:
            item["reason"] = reason or item.get("reason", "Spam")
            item["hits"] = int(item.get("hits", 1)) + 1
            item["last_blocked_at"] = now_iso()
            save_blocklist(entries)
            return entries
    entries.insert(
        0,
        {
            "phone": norm,
            "reason": reason or "Spam detected",
            "source": source,
            "hits": 1,
            "blocked_at": now_iso(),
            "last_blocked_at": now_iso(),
        },
    )
    save_blocklist(entries)
    return entries


def record_blocklist_hit(phone: str) -> Optional[dict]:
    norm = normalize_phone(phone)
    entries = load_blocklist()
    matched = None
    for item in entries:
        if normalize_phone(item.get("phone", "")) == norm:
            item["hits"] = int(item.get("hits", 1)) + 1
            item["last_blocked_at"] = now_iso()
            matched = item
            break
    if matched:
        save_blocklist(entries)
    return matched


def load_caller_memory() -> Dict[str, dict]:
    if not MEMORY_FILE.exists():
        MEMORY_FILE.write_text("{}")
        return {}
    try:
        data = json.loads(MEMORY_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        logger.warning("caller_memory.json was invalid JSON; resetting to empty dict.")
        return {}


def save_caller_memory(memory: Dict[str, dict]) -> None:
    MEMORY_FILE.write_text(json.dumps(memory, indent=2))


def find_caller_memory(phone: str) -> Optional[dict]:
    norm = normalize_phone(phone)
    if not norm:
        return None
    return load_caller_memory().get(norm)


def remember_caller(phone: str, name: str, reason: str, verdict: str) -> Dict[str, dict]:
    norm = normalize_phone(phone)
    memory = load_caller_memory()
    if not is_real_phone(norm):
        return memory
    prev = memory.get(norm, {})
    memory[norm] = {
        "phone": norm,
        "name": (name or prev.get("name") or "Unknown Caller").strip(),
        "last_reason": (reason or prev.get("last_reason") or "").strip(),
        "last_verdict": verdict,
        "call_count": int(prev.get("call_count", 0)) + 1,
        "last_seen": now_iso(),
    }
    save_caller_memory(memory)
    return memory


def build_welcome_greeting(caller_phone: str) -> str:
    mem = find_caller_memory(caller_phone)
    if mem and mem.get("name") and mem["name"].lower() not in {"unknown", "unknown caller"}:
        return (
            f"Hi {mem['name']}, welcome back to the AI call assistant. "
            "Is this a follow-up or something new I can help pass along?"
        )
    return WELCOME_GREETING


def build_system_prompt(caller_phone: str) -> str:
    status_key = app_state.get("owner_status", "available")
    policy = OWNER_STATUS_POLICIES.get(status_key, OWNER_STATUS_POLICIES["available"])
    sections = [
        BASE_SCREENER_SYSTEM_PROMPT,
        f"\nOwner Availability Policy ({policy['label']}):\n- {policy['instruction']}",
    ]
    owner_note = (app_state.get("owner_note") or "").strip()
    if owner_note:
        sections.append(f"- Owner's live note: {owner_note}")

    mem = find_caller_memory(caller_phone)
    if mem:
        sections.append(
            "\nRepeat Caller Memory (this phone number has called before):\n"
            f"- Remembered name: {mem.get('name', 'Unknown')}\n"
            f"- Previous calls: {mem.get('call_count', 1)}\n"
            f"- Last verdict: {mem.get('last_verdict', 'N/A')}\n"
            f"- Last reason: {mem.get('last_reason', 'N/A')}\n"
            "- Acknowledge them naturally by name if appropriate, confirm today's reason briefly, "
            "and avoid interrogating them like a total stranger."
        )
    return "\n".join(sections)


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


class BlocklistIn(BaseModel):
    phone: str
    reason: str = "Manually blocked"


class SettingsIn(BaseModel):
    forward_to: str
    simulated_transfer: bool
    whisper_enabled: Optional[bool] = None
    owner_status: Optional[str] = None
    owner_note: Optional[str] = None
    passcode: Optional[str] = None


class OwnerStatusIn(BaseModel):
    owner_status: str
    owner_note: str = ""
    passcode: Optional[str] = None


class OutboundCallRequest(BaseModel):
    to_number: str


def _verify_passcode(provided_body: Optional[str], provided_header: Optional[str]) -> None:
    if not ADMIN_PASSCODE:
        return
    provided = (provided_body or provided_header or "").strip()
    if provided != ADMIN_PASSCODE:
        raise HTTPException(status_code=403, detail="Invalid admin passcode.")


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
        "blocklist_count": len(load_blocklist()),
        "memory_count": len(load_caller_memory()),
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


@app.get("/api/blocklist")
async def get_blocklist():
    return {"blocklist": load_blocklist()}


@app.post("/api/blocklist")
async def create_blocklist_entry(entry: BlocklistIn):
    norm = normalize_phone(entry.phone)
    if not is_real_phone(norm):
        raise HTTPException(status_code=400, detail="Invalid phone number")
    entries = add_to_blocklist(norm, entry.reason.strip() or "Manually blocked", source="manual")
    await broadcast_event({"type": "blocklist_updated", "blocklist": entries})
    return {"blocklist": entries}


@app.delete("/api/blocklist/{phone:path}")
async def delete_blocklist_entry(phone: str):
    norm = normalize_phone(phone)
    entries = [b for b in load_blocklist() if normalize_phone(b.get("phone", "")) != norm]
    save_blocklist(entries)
    await broadcast_event({"type": "blocklist_updated", "blocklist": entries})
    return {"blocklist": entries}


@app.get("/api/memory")
async def get_caller_memory():
    memory = load_caller_memory()
    return {"memory": list(memory.values())}


@app.delete("/api/memory/{phone:path}")
async def delete_caller_memory(phone: str):
    norm = normalize_phone(phone)
    memory = load_caller_memory()
    if norm in memory:
        del memory[norm]
        save_caller_memory(memory)
    items = list(memory.values())
    await broadcast_event({"type": "memory_updated", "memory": items})
    return {"memory": items}


@app.post("/api/settings")
async def update_settings(
    settings: SettingsIn,
    x_admin_passcode: Optional[str] = Header(default=None),
):
    _verify_passcode(settings.passcode, x_admin_passcode)

    norm_target = normalize_phone(settings.forward_to)
    if not settings.simulated_transfer and not norm_target:
        raise HTTPException(
            status_code=400,
            detail="Enter a Forward Target Number before enabling Live Transfer.",
        )

    app_state["forward_to"] = norm_target
    app_state["simulated_transfer"] = settings.simulated_transfer
    if settings.whisper_enabled is not None:
        app_state["whisper_enabled"] = settings.whisper_enabled
    if settings.owner_status is not None:
        if settings.owner_status not in OWNER_STATUS_POLICIES:
            raise HTTPException(status_code=400, detail="Invalid owner status mode.")
        app_state["owner_status"] = settings.owner_status
    if settings.owner_note is not None:
        app_state["owner_note"] = settings.owner_note.strip()[:240]

    await broadcast_event({"type": "settings_updated", "settings": app_state})
    return app_state


@app.post("/api/owner-status")
async def update_owner_status(
    body: OwnerStatusIn,
    x_admin_passcode: Optional[str] = Header(default=None),
):
    _verify_passcode(body.passcode, x_admin_passcode)
    if body.owner_status not in OWNER_STATUS_POLICIES:
        raise HTTPException(status_code=400, detail="Invalid owner status mode.")
    app_state["owner_status"] = body.owner_status
    app_state["owner_note"] = body.owner_note.strip()[:240]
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
    """
    Routes incoming calls in 3 stages:
    1. Auto-Blocklist -> immediate <Reject/> (zero AI cost).
    2. Trusted Contacts -> bypass AI screener directly to target.
    3. Unknown Callers -> Twilio ConversationRelay (personalized if remembered).
    """
    host = get_public_host(request)
    caller_from = From or request.query_params.get("From", "")
    call_sid = CallSid or request.query_params.get("CallSid", "")
    force_screen = request.query_params.get("force_screen") == "1"

    response = VoiceResponse()

    # 1. Auto-Blocklist Check (instant rejection for repeat spammers)
    if not force_screen:
        blocked = find_blocked(caller_from)
        if blocked:
            updated = record_blocklist_hit(caller_from) or blocked
            record = {
                "call_sid": call_sid or "blocked",
                "caller": caller_from or "unknown",
                "verdict": "AUTO_BLOCKED",
                "summary": (
                    f"Repeat spammer rejected instantly (hit #{updated.get('hits', 1)}): "
                    f"{updated.get('reason', 'Previously blocked')}"
                ),
                "timestamp": now_iso(),
            }
            call_logs.insert(0, record)
            await broadcast_event({"type": "verdict", "record": record})
            await broadcast_event({"type": "blocklist_updated", "blocklist": load_blocklist()})
            response.reject(reason="rejected")
            return Response(content=str(response), media_type="application/xml")

    # 2. Trusted Contacts Whitelist Check
    contact = None if force_screen else find_contact(caller_from)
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

    # 3. Unknown Caller -> ConversationRelay (personalized if remembered from prior calls)
    greeting = build_welcome_greeting(caller_from)
    connect = Connect()
    connect.conversation_relay(
        url=f"wss://{host}/ws",
        welcome_greeting=greeting,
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
    """TwiML target invoked when Gemini approves a caller (supports Live Call Whisper)."""
    host = get_public_host(request)
    caller_name = request.query_params.get("name", "an approved caller")
    reason = request.query_params.get("reason", "a verified call")
    caller_phone = request.query_params.get("caller", "")
    call_sid = request.query_params.get("call_sid", "")
    target = app_state["forward_to"]
    whisper_on = bool(app_state.get("whisper_enabled", True))

    response = VoiceResponse()
    if app_state["simulated_transfer"] or not target:
        dest_phrase = f" to {target}" if target else ""
        whisper_note = (
            " With call whisper enabled, the owner would first hear your name and reason "
            "and press 1 to accept."
            if whisper_on
            else ""
        )
        response.say(
            f"Simulated transfer complete: Screening passed for {caller_name} regarding {reason}. "
            f"In live transfer mode, this call would now ring{dest_phrase}.{whisper_note} Goodbye!",
            voice="Polly.Joanna",
        )
        response.hangup()
    elif whisper_on and host:
        qs = (
            f"name={quote(caller_name)}&reason={quote(reason)}"
            f"&caller={quote(caller_phone)}&call_sid={quote(call_sid)}"
        )
        response.say(
            "Thank you. Please hold for a moment while I announce you to the owner.",
            voice="Polly.Joanna",
        )
        dial = Dial(action=f"https://{host}/dial-status?{qs}", method="POST", timeout=25)
        dial.number(target, url=f"https://{host}/whisper?{qs}", method="POST")
        response.append(dial)
    else:
        response.say("Thank you. Transferring your call now.", voice="Polly.Joanna")
        dial = Dial()
        dial.number(target)
        response.append(dial)
    return Response(content=str(response), media_type="application/xml")


@app.api_route("/whisper", methods=["GET", "POST"])
async def whisper_webhook(request: Request):
    """Played privately to the owner before bridging the approved caller."""
    host = get_public_host(request)
    caller_name = request.query_params.get("name", "an approved caller")
    reason = request.query_params.get("reason", "a verified call")
    caller_phone = request.query_params.get("caller", "")
    call_sid = request.query_params.get("call_sid", "")

    qs = (
        f"name={quote(caller_name)}&reason={quote(reason)}"
        f"&caller={quote(caller_phone)}&call_sid={quote(call_sid)}"
    )
    action_url = f"https://{host}/whisper-decision?{qs}" if host else f"/whisper-decision?{qs}"

    response = VoiceResponse()
    gather = Gather(num_digits=1, action=action_url, method="POST", timeout=8)
    gather.say(
        f"AI Call Screener: {caller_name} is calling regarding {reason}. "
        "Press 1 to accept and connect, or press 2 to decline and take a message.",
        voice="Polly.Joanna",
    )
    response.append(gather)
    response.say("No input received. Sending caller to message fallback.", voice="Polly.Joanna")
    response.hangup()
    return Response(content=str(response), media_type="application/xml")


@app.api_route("/whisper-decision", methods=["GET", "POST"])
async def whisper_decision_webhook(
    request: Request,
    Digits: str = Form(default=""),
):
    """Handles owner's keypad press (1 = bridge caller, 2 = decline and send SMS summary)."""
    digits = (Digits or request.query_params.get("Digits", "")).strip()
    caller_name = request.query_params.get("name", "the caller")
    reason = request.query_params.get("reason", "their call")
    call_sid = request.query_params.get("call_sid", "")

    response = VoiceResponse()
    if digits == "1":
        if call_sid:
            whisper_decisions[call_sid] = "accepted"
        await broadcast_event(
            {"type": "status", "message": f"Owner accepted Call Whisper for {caller_name} (pressed 1)"}
        )
        response.say("Connecting you now.", voice="Polly.Joanna")
    else:
        if call_sid:
            whisper_decisions[call_sid] = "declined"
        await broadcast_event(
            {
                "type": "status",
                "message": f"Owner declined Call Whisper for {caller_name} — sending caller to message fallback",
            }
        )
        response.say(
            f"Got it. Declining {caller_name} regarding {reason} and sending you an SMS summary. Goodbye.",
            voice="Polly.Joanna",
        )
        response.hangup()
    return Response(content=str(response), media_type="application/xml")


@app.api_route("/dial-status", methods=["GET", "POST"])
async def dial_status_webhook(
    request: Request,
    DialCallStatus: str = Form(default=""),
):
    """Graceful fallback for the original caller if owner declines whisper or misses the call."""
    status = (DialCallStatus or request.query_params.get("DialCallStatus", "")).lower()
    caller_name = request.query_params.get("name", "the caller")
    reason = request.query_params.get("reason", "your call")
    caller_phone = request.query_params.get("caller", "unknown")
    call_sid = request.query_params.get("call_sid", "")

    decision = whisper_decisions.pop(call_sid, "") if call_sid else ""
    response = VoiceResponse()

    if decision == "declined" or status in {"no-answer", "busy", "failed", "canceled"}:
        detail = (
            f"Owner declined whisper for {caller_name}"
            if decision == "declined"
            else f"Transfer unanswered ({status}) for {caller_name}"
        )
        record = {
            "call_sid": call_sid or "whisper-fallback",
            "caller": caller_phone,
            "verdict": "MESSAGE",
            "summary": f"{detail} — sent SMS fallback regarding {reason}.",
            "timestamp": now_iso(),
        }
        call_logs.insert(0, record)
        await broadcast_event({"type": "verdict", "record": record})
        await send_sms_alert(
            f"[Call Screener] Missed/Declined transfer from {caller_name} ({caller_phone}): {reason}"
        )
        response.say(
            "Sorry, the owner isn't able to pick up right now, "
            "but I've sent them your name and message so they can call you back soon. Goodbye.",
            voice="Polly.Joanna",
        )
    response.hangup()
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
                "blocklist": load_blocklist(),
                "memory": list(load_caller_memory().values()),
                "status_policies": {
                    k: v["label"] for k, v in OWNER_STATUS_POLICIES.items()
                },
                "settings": app_state,
                "logs": call_logs[:25],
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
    delay_seconds: float = 3.5,
) -> None:
    """Executes the Twilio call routing action after letting TTS finish speaking."""
    if delay_seconds > 0:
        await asyncio.sleep(delay_seconds)
    resolved_host = host or PUBLIC_DOMAIN
    target = app_state["forward_to"]
    is_sim = app_state["simulated_transfer"] or not target
    whisper_on = bool(app_state.get("whisper_enabled", True))

    try:
        if fn_name == "approve_and_transfer":
            name = args.get("caller_name", "Unknown")
            reason = args.get("reason", "Not specified")
            if is_sim:
                route_note = f"Simulated -> {target or 'No target set'}"
            elif whisper_on:
                route_note = f"Live Whisper -> {target}"
            else:
                route_note = f"Live Dial -> {target}"

            memory = remember_caller(caller, name, reason, "APPROVED")
            await broadcast_event({"type": "memory_updated", "memory": list(memory.values())})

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
                    f"&caller={quote(caller)}&call_sid={quote(call_sid)}"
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

            memory = remember_caller(caller, name, summary, "MESSAGE")
            await broadcast_event({"type": "memory_updated", "memory": list(memory.values())})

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
            entries = add_to_blocklist(caller, reason, source="auto")
            await broadcast_event({"type": "blocklist_updated", "blocklist": entries})

            record = {
                "call_sid": call_sid,
                "caller": caller,
                "verdict": "BLOCKED",
                "summary": f"Spam blocked & auto-blocklisted: {reason}",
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


def _create_screener_chat(caller_phone: str = ""):
    if gemini_client is None:
        return None
    return gemini_client.chats.create(
        model=GEMINI_MODEL,
        config=types.GenerateContentConfig(
            system_instruction=build_system_prompt(caller_phone),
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
                    greeting = build_welcome_greeting(caller)
                    mem = find_caller_memory(caller)
                    call_sessions[call_sid] = {
                        "caller": caller,
                        "chat": _create_screener_chat(caller),
                        "action_triggered": False,
                    }
                    await broadcast_event(
                        {
                            "type": "call_started",
                            "call_sid": call_sid,
                            "caller": caller,
                            "recognized_name": mem.get("name") if mem else None,
                            "owner_status": app_state["owner_status"],
                        }
                    )
                    await broadcast_event(
                        {"type": "transcript", "role": "agent", "text": greeting}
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
