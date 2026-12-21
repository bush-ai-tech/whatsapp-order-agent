import hashlib
import hmac
import json

from app import whatsapp
from app.db import Order, session_scope
from sqlalchemy import select

STAFF = "15550009999"
MARIA = "15550001001"


def signed_post(client, payload):
    body = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(b"test-secret", body, hashlib.sha256).hexdigest()
    return client.post("/webhook", content=body, headers={"X-Hub-Signature-256": sig,
                                                          "content-type": "application/json"})


def order(ref):
    with session_scope() as s:
        o = s.scalar(select(Order).where(Order.ref == ref))
        return o.status.value, o.delivery_address


def test_webhook_verification(client):
    r = client.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "dev-verify-token",
                                       "hub.challenge": "42"})
    assert r.status_code == 200 and r.text == "42"
    assert client.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "x",
                                          "hub.challenge": "42"}).status_code == 403


def test_webhook_rejects_bad_signature(client):
    payload = whatsapp.make_text_webhook(MARIA, "hi", "wamid.1")
    r = client.post("/webhook", json=payload, headers={"X-Hub-Signature-256": "sha256=bad"})
    assert r.status_code == 401


def test_webhook_answers_and_ignores_retries(client):
    payload = whatsapp.make_text_webhook(MARIA, "where is my order", "wamid.A")
    assert signed_post(client, payload).status_code == 200
    assert signed_post(client, payload).status_code == 200  # Meta retry, same message id
    replies = whatsapp.outbox(MARIA)
    assert len(replies) == 1 and "ORD-1001" in replies[0]["body"]


def test_refund_waits_for_staff_then_applies(client):
    r = client.post("/simulate/message", json={"phone": MARIA, "text": "refund ORD-1002 please"}).json()
    assert r["outcome"] == "awaiting_approval"
    assert order("ORD-1002")[0] == "delivered"  # nothing changed yet
    staff_msg = whatsapp.outbox(STAFF)[-1]
    assert staff_msg["type"] == "buttons" and "REFUND" in staff_msg["body"]
    d = client.post("/simulate/staff-tap", json={"approval_id": r["approval_id"], "action": "approve"}).json()
    assert d["outcome"] == "approved"
    assert order("ORD-1002")[0] == "refunded"
    assert "approved" in whatsapp.outbox(MARIA)[-1]["body"]
    # a second tap does nothing
    again = client.post("/simulate/staff-tap", json={"approval_id": r["approval_id"], "action": "reject"}).json()
    assert again == {"error": "already approved"}


def test_address_change_rejected(client):
    r = client.post("/simulate/message", json={"phone": MARIA,
                                               "text": "change address for ORD-1001 to 9 New Road"}).json()
    assert r["outcome"] == "awaiting_approval"
    client.post("/simulate/staff-tap", json={"approval_id": r["approval_id"], "action": "reject"})
    assert order("ORD-1001")[1] == "12 Harbour St, Apt 3"
    assert "couldn't approve" in whatsapp.outbox(MARIA)[-1]["body"]


def test_customer_cannot_approve_own_request(client):
    r = client.post("/simulate/message", json={"phone": MARIA, "text": "refund ORD-1002"}).json()
    spoof = whatsapp.make_button_webhook(MARIA, f"approve:{r['approval_id']}", "Approve", "wamid.spoof")
    signed_post(client, spoof)
    assert order("ORD-1002")[0] == "delivered"
    assert client.get("/approvals").json()[0]["status"] == "pending"


def test_web_link_get_does_not_approve(client):
    from app.agent import approval_token

    r = client.post("/simulate/message", json={"phone": MARIA, "text": "refund ORD-1002"}).json()
    aid, tok = r["approval_id"], approval_token(r["approval_id"], "approve")
    assert client.get(f"/approvals/{aid}/approve", params={"token": "wrong"}).status_code == 403
    assert client.get(f"/approvals/{aid}/approve", params={"token": tok}).status_code == 200
    assert order("ORD-1002")[0] == "delivered"  # link previews must not approve
    assert client.post(f"/approvals/{aid}/approve", data={"token": tok}).status_code == 200
    assert order("ORD-1002")[0] == "refunded"


def test_cannot_read_other_customers_order(client):
    r = client.post("/simulate/message", json={"phone": MARIA, "text": "status of ORD-1003"}).json()
    assert "Willow" not in r["reply"] and "blender" not in r["reply"].lower()
    assert "couldn't find order ORD-1003" in r["reply"]


def test_paused_approval_survives_restart(client):
    """The paused run lives in the PostgreSQL checkpointer, not in process memory."""
    from app import agent

    r = client.post("/simulate/message", json={"phone": MARIA, "text": "refund ORD-1002"}).json()
    agent.close()  # simulate a server restart: new pool, new compiled graph
    d = agent.decide(r["approval_id"], approved=True, staff="test")
    assert d["outcome"] == "approved" and order("ORD-1002")[0] == "refunded"
