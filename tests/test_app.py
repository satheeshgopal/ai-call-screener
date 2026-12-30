import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import main


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    contacts_file = tmp_path / "contacts.json"
    monkeypatch.setattr(main, "CONTACTS_FILE", contacts_file)
    monkeypatch.setattr(main, "ADMIN_PASSCODE", "")
    monkeypatch.setattr(main, "PUBLIC_DOMAIN", "example.test")
    main.app_state["forward_to"] = "+14155550199"
    main.app_state["simulated_transfer"] = True
    main.call_sessions.clear()
    main.call_logs.clear()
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

    html_res = client.get("/")
    assert html_res.status_code == 200
    assert "AI Call Screener" in html_res.text
    assert "Simulated Transfer" in html_res.text
    assert "Live Transfer" in html_res.text


def test_contacts_crud(client):
    res = client.post("/api/contacts", json={"name": "Mom", "phone": "+91 98765-43210"})
    assert res.status_code == 200
    contacts = res.json()["contacts"]
    assert any(c["name"] == "Mom" and c["phone"] == "+919876543210" for c in contacts)

    del_res = client.delete("/api/contacts/%2B919876543210")
    assert del_res.status_code == 200
    assert not any(c["phone"] == "+919876543210" for c in del_res.json()["contacts"])


def test_settings_validation_and_passcode(client, monkeypatch):
    # Live transfer without forward number must fail
    bad = client.post("/api/settings", json={"forward_to": "", "simulated_transfer": False})
    assert bad.status_code == 400

    # Valid live transfer succeeds
    ok = client.post("/api/settings", json={"forward_to": "+1 (415) 555-0199", "simulated_transfer": False})
    assert ok.status_code == 200
    assert ok.json() == {"forward_to": "+14155550199", "simulated_transfer": False}

    # Optional admin passcode enforcement
    monkeypatch.setattr(main, "ADMIN_PASSCODE", "secret123")
    denied = client.post("/api/settings", json={"forward_to": "+14155550199", "simulated_transfer": True})
    assert denied.status_code == 403

    allowed = client.post(
        "/api/settings",
        json={"forward_to": "+14155550199", "simulated_transfer": True, "passcode": "secret123"},
    )
    assert allowed.status_code == 200
    assert allowed.json()["simulated_transfer"] is True


def test_twiml_unknown_vs_whitelisted_and_force_screen(client):
    # Unknown caller -> ConversationRelay
    res = client.post("/twiml", data={"From": "+19998887777", "CallSid": "CA123"})
    assert res.status_code == 200
    assert "<ConversationRelay" in res.text
    assert 'url="wss://example.test/ws"' in res.text
    assert 'interruptible="any"' in res.text

    # Add trusted contact
    client.post("/api/contacts", json={"name": "Alice", "phone": "+19998887777"})

    # Whitelisted in simulated mode -> verbal bypass + hangup
    sim_res = client.post("/twiml", data={"From": "+19998887777", "CallSid": "CA124"})
    assert sim_res.status_code == 200
    assert "Simulated transfer: Welcome back Alice" in sim_res.text
    assert "<Hangup" in sim_res.text
    assert main.call_logs[0]["verdict"] == "WHITELISTED"

    # Whitelisted in live mode -> <Dial>
    client.post("/api/settings", json={"forward_to": "+14155550199", "simulated_transfer": False})
    live_res = client.post("/twiml", data={"From": "+19998887777", "CallSid": "CA125"})
    assert live_res.status_code == 200
    assert "<Dial>" in live_res.text
    assert "+14155550199" in live_res.text

    # force_screen=1 bypasses whitelist
    forced = client.post("/twiml?force_screen=1", data={"From": "+19998887777", "CallSid": "CA126"})
    assert forced.status_code == 200
    assert "<ConversationRelay" in forced.text


def test_transfer_and_hangup_webhooks(client):
    sim = client.post("/transfer?name=Alex&reason=FedEx%20delivery")
    assert sim.status_code == 200
    assert "Simulated transfer complete" in sim.text
    assert "Alex" in sim.text

    client.post("/api/settings", json={"forward_to": "+14155550199", "simulated_transfer": False})
    live = client.post("/transfer?name=Alex&reason=FedEx%20delivery")
    assert live.status_code == 200
    assert "<Dial>" in live.text
    assert "+14155550199" in live.text

    hang = client.post("/hangup")
    assert hang.status_code == 200
    assert "<Hangup" in hang.text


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

            with client.websocket_connect("/ws") as cr_ws:
                cr_ws.send_text(json.dumps({
                    "type": "setup",
                    "callSid": "SIM_TEST_1",
                    "from": "+15550191234",
                }))
                assert json.loads(dash_ws.receive_text())["type"] == "call_started"
                assert json.loads(dash_ws.receive_text())["type"] == "transcript"

                cr_ws.send_text(json.dumps({
                    "type": "prompt",
                    "voicePrompt": "Hi, this is Alex from FedEx at your gate.",
                }))
                reply = json.loads(cr_ws.receive_text())
                assert reply["type"] == "text"
                assert "Alex" in reply["token"]
                assert reply["last"] is True

                cr_ws.send_text(json.dumps({"type": "interrupt", "utteranceUntilInterrupt": "Thanks"}))
                cr_ws.send_text(json.dumps({"type": "dtmf", "digit": "0"}))
