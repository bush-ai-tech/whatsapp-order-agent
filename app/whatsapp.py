"""WhatsApp Business Cloud API: sending messages and reading webhook payloads.

WHATSAPP_MODE=mock keeps every outgoing message in an in-memory outbox (shown at /outbox and
in the demo chat page) instead of calling Meta, so the project runs with no credentials."""
from __future__ import annotations

import hashlib
import hmac
import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterator

import httpx

from app.config import get_settings

log = logging.getLogger(__name__)

_outbox: list[dict] = []
_lock = threading.Lock()


def outbox(phone: str | None = None) -> list[dict]:
    with _lock:
        return [m for m in _outbox if phone is None or m["to"] == phone]


def clear_outbox() -> None:
    with _lock:
        _outbox.clear()


def _record(payload: dict) -> None:
    with _lock:
        _outbox.append({**payload, "at": datetime.now(timezone.utc).isoformat()})


def _post(payload: dict) -> None:
    s = get_settings()
    url = f"https://graph.facebook.com/{s.whatsapp_api_version}/{s.whatsapp_phone_number_id}/messages"
    r = httpx.post(url, json=payload, headers={"Authorization": f"Bearer {s.whatsapp_token}"}, timeout=15)
    if r.status_code >= 400:
        log.error("WhatsApp send failed %s: %s", r.status_code, r.text)
    r.raise_for_status()


def send_text(to: str, body: str) -> None:
    if get_settings().whatsapp_mode != "live":
        _record({"to": to, "type": "text", "body": body})
        return
    _post({"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": body[:4096]}})


def send_buttons(to: str, body: str, buttons: list[tuple[str, str]]) -> None:
    """Interactive reply buttons (max 3, title max 20 chars). Tapping one sends a webhook
    with interactive.button_reply.id = the button id."""
    if get_settings().whatsapp_mode != "live":
        _record({"to": to, "type": "buttons", "body": body, "buttons": [{"id": i, "title": t} for i, t in buttons]})
        return
    _post({
        "messaging_product": "whatsapp",
        "to": to,
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": body[:1024]},
            "action": {"buttons": [{"type": "reply", "reply": {"id": i, "title": t[:20]}} for i, t in buttons[:3]]},
        },
    })


def verify_signature(raw_body: bytes, header: str | None) -> bool:
    """Check Meta's X-Hub-Signature-256 header. Skipped only when no app secret is configured."""
    secret = get_settings().whatsapp_app_secret
    if not secret:
        return True
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


@dataclass
class Incoming:
    phone: str
    message_id: str
    text: str = ""
    button_id: str | None = None
    raw: dict = field(default_factory=dict)


def parse_webhook(payload: dict) -> Iterator[Incoming]:
    """Yield the customer/staff messages in a Cloud API webhook (ignores delivery receipts)."""
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            for msg in change.get("value", {}).get("messages", []) or []:
                kind = msg.get("type")
                inc = Incoming(phone=msg.get("from", ""), message_id=msg.get("id", ""), raw=msg)
                if kind == "text":
                    inc.text = msg.get("text", {}).get("body", "")
                elif kind == "interactive":
                    reply = msg.get("interactive", {}).get("button_reply") or {}
                    inc.button_id, inc.text = reply.get("id"), reply.get("title", "")
                elif kind == "button":  # quick-reply button on a template message
                    inc.button_id, inc.text = msg.get("button", {}).get("payload"), msg.get("button", {}).get("text", "")
                else:
                    inc.text = f"[{kind} message]"
                yield inc


def make_text_webhook(phone: str, text: str, message_id: str) -> dict:
    """Build a webhook payload exactly like Meta sends, for the simulator and tests."""
    return _wrap({"from": phone, "id": message_id, "timestamp": "0", "type": "text", "text": {"body": text}})


def make_button_webhook(phone: str, button_id: str, title: str, message_id: str) -> dict:
    return _wrap({"from": phone, "id": message_id, "timestamp": "0", "type": "interactive",
                  "interactive": {"type": "button_reply", "button_reply": {"id": button_id, "title": title}}})


def _wrap(message: dict) -> dict:
    return {"object": "whatsapp_business_account", "entry": [{"id": "0", "changes": [{"field": "messages", "value": {
        "messaging_product": "whatsapp", "metadata": {"phone_number_id": "0"},
        "contacts": [{"wa_id": message["from"], "profile": {"name": "Demo"}}], "messages": [message]}}]}]}
