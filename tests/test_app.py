import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import main


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "CONTACTS_FILE", tmp_path / "contacts.json")
    monkeypatch.setattr(main, "BLOCKLIST_FILE", tmp_path / "blocklist.json")
    monkeypatch.setattr(main, "MEMORY_FILE", tmp_path / "caller_memory.json")
    monkeypatch.setattr(main, "ADMIN_PASSCODE", "")
    monkeypatch.setattr(main, "PUBLIC_DOMAIN", "example.test")
    main.app_state["forward_to"] = "+14155550199"
    main.app_state["simulated_transfer"] = True
    main.app_state["whisper_enabled"] = True
    main.app_state["owner_status"] = "available"
    main.app_state["owner_note"] = ""
    main.call_sessions.clear()
    main.call_logs.clear()
    main.whisper_decisions.clear()
    main.dashboard_clients.clear()
    yield


@pytest.fixture
def client():
    return TestClient(main.app)


def test_health_and_dashboard_html(client):
    res = client.get("/health")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["routing"]["simulated_transfer"] is True
    assert body["routing"]["whisper_enabled"] is True
    assert body["routing"]["owner_status"] == "available"

    html_res = client.get("/")
    assert html_res.status_code == 200
    assert "AI Call Screener" in html_res.text
    assert "Owner Call Whisper" in html_res.text
    assert "Owner Status Mode" in html_res.text
    assert "Auto-Blocklist" in html_res.text


def test_contacts_crud(client):
    res = client.post("/api/contacts", json={"name": "Mom", "phone": "+91 98765-43210"})
    assert res.status_code == 200
    contacts = res.json()["contacts"]
    assert any(c["name"] == "Mom" and c["phone"] == "+919876543210" for c in contacts)

    del_res = client.delete("/api/contacts/%2B919876543210")
    assert del_res.status_code == 200
    assert not any(c["phone"] == "+919876543210" for c in del_res.json()["contacts"])


def test_settings_validation_and_passcode(client, monkeypatch):
    bad = client.post("/api/settings", json={"forward_to": "", "simulated_transfer": False})
    assert bad.status_code == 400

    ok = client.post(
        "/api/settings",
        json={"forward_to": "+1 (415) 555-0199", "simulated_transfer": False, "whisper_enabled": False},
    )
    assert ok.status_code == 200
    assert ok.json()["forward_to"] == "+14155550199"
    assert ok.json()["simulated_transfer"] is False
    assert ok.json()["whisper_enabled"] is False

    monkeypatch.setattr(main, "ADMIN_PASSCODE", "secret123")
    denied = client.post("/api/settings", json={"forward_to": "+14155550199", "simulated_transfer": True})
    assert denied.status_code == 403

    allowed = client.post(
        "/api/settings",
        json={"forward_to": "+14155550199", "simulated_transfer": True, "passcode": "secret123"},
    )
    assert allowed.status_code == 200
    assert allowed.json()["simulated_transfer"] is True


def test_owner_status_modes_and_dynamic_prompt(client):
    bad = client.post("/api/owner-status", json={"owner_status": "invalid_mode"})
    assert bad.status_code == 400

    res = client.post(
        "/api/owner-status",
        json={"owner_status": "meeting", "owner_note": "In board review until 4 PM"},
    )
    assert res.status_code == 200
    assert res.json()["owner_status"] == "meeting"
    assert res.json()["owner_note"] == "In board review until 4 PM"

    prompt = main.build_system_prompt("+15550199999")
    assert "IN A MEETING" in prompt
    assert "In board review until 4 PM" in prompt

    client.post("/api/owner-status", json={"owner_status": "dnd", "owner_note": ""})
    dnd_prompt = main.build_system_prompt("+15550199999")
    assert "DO NOT DISTURB" in dnd_prompt


def test_twiml_unknown_vs_whitelisted_and_force_screen(client):
    res = client.post("/twiml", data={"From": "+19998887777", "CallSid": "CA123"})
    assert res.status_code == 200
    assert "<ConversationRelay" in res.text
    assert 'url="wss://example.test/ws"' in res.text
    assert 'interruptible="any"' in res.text

    client.post("/api/contacts", json={"name": "Alice", "phone": "+19998887777"})

    sim_res = client.post("/twiml", data={"From": "+19998887777", "CallSid": "CA124"})
    assert sim_res.status_code == 200
    assert "Simulated transfer: Welcome back Alice" in sim_res.text
    assert "<Hangup" in sim_res.text
    assert main.call_logs[0]["verdict"] == "WHITELISTED"

    client.post("/api/settings", json={"forward_to": "+14155550199", "simulated_transfer": False})
    live_res = client.post("/twiml", data={"From": "+19998887777", "CallSid": "CA125"})
    assert live_res.status_code == 200
    assert "<Dial>" in live_res.text
    assert "+14155550199" in live_res.text

    forced = client.post("/twiml?force_screen=1", data={"From": "+19998887777", "CallSid": "CA126"})
    assert forced.status_code == 200
    assert "<ConversationRelay" in forced.text


def test_call_whisper_accept_and_decline_flows(client):
    # Simulated mode mentions whisper when enabled
    sim = client.post("/transfer?name=Alex&reason=FedEx%20delivery")
    assert sim.status_code == 200
    assert "Simulated transfer complete" in sim.text
    assert "call whisper enabled" in sim.text

    # Live transfer with whisper enabled uses <Number url="/whisper..."> and <Dial action="/dial-status...">
    client.post(
        "/api/settings",
        json={"forward_to": "+14155550199", "simulated_transfer": False, "whisper_enabled": True},
    )
    live_whisper = client.post(
        "/transfer?name=Alex&reason=FedEx%20delivery&caller=%2B15550191234&call_sid=CA900"
    )
    assert live_whisper.status_code == 200
    assert "https://example.test/whisper?" in live_whisper.text
    assert "https://example.test/dial-status?" in live_whisper.text

    # /whisper asks owner to press 1 or 2
    whisper = client.post(
        "/whisper?name=Alex&reason=FedEx%20delivery&caller=%2B15550191234&call_sid=CA900"
    )
    assert whisper.status_code == 200
    assert "<Gather" in whisper.text
    assert "Press 1 to accept" in whisper.text
    assert "https://example.test/whisper-decision?" in whisper.text

    # Owner presses 1 -> accepted, no <Hangup/> so Twilio bridges calls
    accepted = client.post(
        "/whisper-decision?name=Alex&reason=FedEx%20delivery&call_sid=CA900",
        data={"Digits": "1"},
    )
    assert accepted.status_code == 200
    assert "Connecting you now." in accepted.text
    assert "<Hangup" not in accepted.text
    assert main.whisper_decisions.get("CA900") == "accepted"

    # Owner presses 2 -> declined, hangs up owner leg, then /dial-status handles caller fallback
    declined = client.post(
        "/whisper-decision?name=Alex&reason=FedEx%20delivery&call_sid=CA901",
        data={"Digits": "2"},
    )
    assert declined.status_code == 200
    assert "<Hangup" in declined.text
    assert main.whisper_decisions.get("CA901") == "declined"

    fallback = client.post(
        "/dial-status?name=Alex&reason=FedEx%20delivery&caller=%2B15550191234&call_sid=CA901",
        data={"DialCallStatus": "completed"},
    )
    assert fallback.status_code == 200
    assert "sent them your name and message" in fallback.text
    assert main.call_logs[0]["verdict"] == "MESSAGE"

    # Live transfer with whisper disabled dials directly
    client.post(
        "/api/settings",
        json={"forward_to": "+14155550199", "simulated_transfer": False, "whisper_enabled": False},
    )
    direct = client.post("/transfer?name=Alex&reason=FedEx%20delivery")
    assert direct.status_code == 200
    assert "<Dial>" in direct.text
    assert "/whisper" not in direct.text

    hang = client.post("/hangup")
    assert hang.status_code == 200
    assert "<Hangup" in hang.text


def test_auto_blocklist_and_instant_repeat_rejection(client):
    # AI rejects spammer -> automatically added to blocklist
    asyncio.run(
        main.execute_call_action(
            call_sid="SIM_SPAM_1",
            caller="+15556667777",
            fn_name="reject_spam",
            args={"reason": "Car extended warranty robocall"},
            delay_seconds=0,
        )
    )
    bl = client.get("/api/blocklist").json()["blocklist"]
    assert len(bl) == 1
    assert bl[0]["phone"] == "+15556667777"
    assert bl[0]["hits"] == 1

    # Second call from same spammer is rejected immediately at /twiml (0 AI tokens)
    rej = client.post("/twiml", data={"From": "+15556667777", "CallSid": "CA_SPAM_2"})
    assert rej.status_code == 200
    assert "<Reject" in rej.text
    assert "<ConversationRelay" not in rej.text
    assert main.call_logs[0]["verdict"] == "AUTO_BLOCKED"
    assert client.get("/api/blocklist").json()["blocklist"][0]["hits"] == 2

    # Unblocking allows them through to screening again
    unblock = client.delete("/api/blocklist/%2B15556667777")
    assert unblock.status_code == 200
    assert unblock.json()["blocklist"] == []
    after = client.post("/twiml", data={"From": "+15556667777", "CallSid": "CA_SPAM_3"})
    assert "<ConversationRelay" in after.text


def test_repeat_caller_memory_personalizes_greeting_and_prompt(client):
    asyncio.run(
        main.execute_call_action(
            call_sid="SIM_OK_1",
            caller="+15550191234",
            fn_name="approve_and_transfer",
            args={"caller_name": "Alex", "reason": "FedEx signature delivery"},
            delay_seconds=0,
        )
    )
    mem_items = client.get("/api/memory").json()["memory"]
    assert len(mem_items) == 1
    assert mem_items[0]["name"] == "Alex"
    assert mem_items[0]["call_count"] == 1

    # Next call from Alex gets personalized welcomeGreeting & memory in Gemini prompt
    twiml = client.post("/twiml", data={"From": "+15550191234", "CallSid": "CA_REPEAT_1"})
    assert twiml.status_code == 200
    assert "Hi Alex, welcome back" in twiml.text

    prompt = main.build_system_prompt("+15550191234")
    assert "Repeat Caller Memory" in prompt
    assert "Remembered name: Alex" in prompt
    assert "FedEx signature delivery" in prompt

    # Forget caller clears memory
    del_res = client.delete("/api/memory/%2B15550191234")
    assert del_res.status_code == 200
    assert del_res.json()["memory"] == []


def test_websockets_dashboard_and_conversation_relay(client):
    fake_fn_call = SimpleNamespace(
        name="approve_and_transfer",
        args={"caller_name": "Alex", "reason": "FedEx package at gate"},
    )
    fake_response = SimpleNamespace(
        text="Thanks Alex, connecting you right now.",
        function_calls=[fake_fn_call],
    )

    class FakeChat:
        def send_message(self, prompt_text):
            return fake_response

    with patch.object(main, "_create_screener_chat", return_value=FakeChat()):
        with client.websocket_connect("/ws/dashboard") as dash_ws:
            init_msg = json.loads(dash_ws.receive_text())
            assert init_msg["type"] == "init"
            assert init_msg["settings"]["simulated_transfer"] is True
            assert "blocklist" in init_msg
            assert "memory" in init_msg

            with client.websocket_connect("/ws") as cr_ws:
                cr_ws.send_text(
                    json.dumps(
                        {
                            "type": "setup",
                            "callSid": "SIM_TEST_1",
                            "from": "+15550191234",
                        }
                    )
                )
                started = json.loads(dash_ws.receive_text())
                assert started["type"] == "call_started"
                assert started["owner_status"] == "available"
                assert json.loads(dash_ws.receive_text())["type"] == "transcript"

                cr_ws.send_text(
                    json.dumps(
                        {
                            "type": "prompt",
                            "voicePrompt": "Hi, this is Alex from FedEx at your gate.",
                        }
                    )
                )
                reply = json.loads(cr_ws.receive_text())
                assert reply["type"] == "text"
                assert "Alex" in reply["token"]
                assert reply["last"] is True

                cr_ws.send_text(
                    json.dumps({"type": "interrupt", "utteranceUntilInterrupt": "Thanks"})
                )
                cr_ws.send_text(json.dumps({"type": "dtmf", "digit": "0"}))
