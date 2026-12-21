"""Service layer: takes an incoming WhatsApp message, runs the graph, sends the replies,
and resumes paused runs when a staff member decides on an approval."""
from __future__ import annotations

import hashlib
import hmac
import logging
from datetime import datetime, timezone
from typing import Optional

from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import select

from app import whatsapp
from app.config import get_settings
from app.db import ApprovalRequest, ApprovalStatus, MessageLog, session_scope
from app.graph import build_graph
from app.observability import annotate, observe, trace_attributes

log = logging.getLogger(__name__)

_graph = None
_pool = None


def get_graph():
    """Graph with a PostgreSQL checkpointer, so a paused approval survives a server restart."""
    global _graph, _pool
    if _graph is None:
        from langgraph.checkpoint.postgres import PostgresSaver
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        url = get_settings().database_url.replace("postgresql+psycopg://", "postgresql://")
        _pool = ConnectionPool(url, max_size=10, open=True,
                               kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
        saver = PostgresSaver(_pool)
        saver.setup()
        _graph = build_graph(saver)
    return _graph


def close() -> None:
    global _graph, _pool
    if _pool is not None:
        _pool.close()
    _graph, _pool = None, None


def use_in_memory_checkpointer() -> None:
    """For unit tests that should not touch the checkpoint tables."""
    global _graph
    _graph = build_graph(InMemorySaver())


def _log(direction: str, phone: str, body: str, meta: Optional[dict] = None, wa_id: Optional[str] = None) -> None:
    with session_scope() as s:
        s.add(MessageLog(direction=direction, phone=phone, body=body, meta=meta or {}, wa_message_id=wa_id))
        s.commit()


def already_processed(wa_message_id: str) -> bool:
    """WhatsApp retries webhooks; never answer the same message twice."""
    with session_scope() as s:
        return s.scalar(select(MessageLog.id).where(MessageLog.wa_message_id == wa_message_id)) is not None


@observe(name="customer_turn")
def handle_customer_message(phone: str, text: str, wa_message_id: str) -> dict:
    with trace_attributes(user_id=phone, session_id=phone, tags=["customer"]):
        _log("in", phone, text, wa_id=wa_message_id)
        thread_id = f"{phone}:{wa_message_id}"
        graph = get_graph()
        result = graph.invoke({"phone": phone, "text": text, "thread_id": thread_id},
                              config={"configurable": {"thread_id": thread_id}})
        reply, outcome = result.get("reply", ""), result.get("outcome", "answered")
        annotate(intent=result.get("understanding", {}).get("intent"), outcome=outcome)
        whatsapp.send_text(phone, reply)
        _log("out", phone, reply, {"outcome": outcome, "intent": result["understanding"]["intent"]})
        if outcome == "awaiting_approval":
            notify_staff(result["approval_id"])
        elif outcome == "handoff":
            whatsapp.send_text(get_settings().staff_whatsapp_number,
                               f"Customer {phone} asked for a person. Their message: \"{text}\"")
        return {"reply": reply, "outcome": outcome, "intent": result["understanding"]["intent"],
                "order_ref": result.get("order_ref"), "approval_id": result.get("approval_id")}


# ---- staff approvals -----------------------------------------------------------------


def approval_token(approval_id: int, action: str) -> str:
    key = get_settings().approval_link_secret.encode()
    return hmac.new(key, f"{approval_id}:{action}".encode(), hashlib.sha256).hexdigest()[:32]


def verify_token(approval_id: int, action: str, token: str) -> bool:
    return hmac.compare_digest(approval_token(approval_id, action), token)


def approval_summary(req: ApprovalRequest) -> str:
    d = req.details
    if req.kind == "refund":
        what = f"REFUND {d['order_total']} for order {req.order.ref} (status: {d['order_status']})"
    else:
        what = (f"ADDRESS CHANGE for order {req.order.ref}\nFrom: {d['old_address']}\nTo: {d['new_address']}")
    return f"Approval needed #{req.id}\n{what}\nCustomer {req.customer_phone} wrote: \"{d['customer_message']}\""


def notify_staff(approval_id: int) -> None:
    """Send the staff member a WhatsApp message with Approve / Reject buttons (one tap).
    The message also carries signed web links, for staff who prefer a browser."""
    s = get_settings()
    with session_scope() as db:
        req = db.get(ApprovalRequest, approval_id)
        assert req is not None
        _ = req.order.ref
        summary = approval_summary(req)
    base = s.public_base_url.rstrip("/")
    links = (f"\n\nApprove: {base}/approvals/{approval_id}/approve?token={approval_token(approval_id, 'approve')}"
             f"\nReject: {base}/approvals/{approval_id}/reject?token={approval_token(approval_id, 'reject')}")
    whatsapp.send_buttons(
        s.staff_whatsapp_number,
        summary + links,
        [(f"approve:{approval_id}", "Approve"), (f"reject:{approval_id}", "Reject")],
    )


class ApprovalError(Exception):
    pass


@observe(name="staff_decision")
def decide(approval_id: int, approved: bool, staff: str, note: str = "") -> dict:
    """Record the decision and resume the paused graph run, which applies the change
    (or not) and messages the customer."""
    with session_scope() as db:
        req = db.get(ApprovalRequest, approval_id)
        if req is None:
            raise ApprovalError("approval request not found")
        if req.status != ApprovalStatus.pending:
            raise ApprovalError(f"already {req.status.value}")
        req.status = ApprovalStatus.approved if approved else ApprovalStatus.rejected
        req.decided_by = staff
        req.decided_at = datetime.now(timezone.utc)
        db.commit()
        thread_id, phone = req.graph_thread_id, req.customer_phone

    from langgraph.types import Command

    with trace_attributes(user_id=phone, session_id=phone, tags=["approval"]):
        result = get_graph().invoke(Command(resume={"approved": approved, "by": staff, "note": note}),
                                    config={"configurable": {"thread_id": thread_id}})
        annotate(approval_id=approval_id, approved=approved)
    whatsapp.send_text(phone, result["reply"])
    _log("out", phone, result["reply"], {"outcome": result["outcome"], "approval_id": approval_id})
    return {"approval_id": approval_id, "outcome": result["outcome"], "customer_reply": result["reply"]}
