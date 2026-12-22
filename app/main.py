"""FastAPI app: WhatsApp webhook, staff approval endpoints, and a sandbox for trying the agent."""
from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import BackgroundTasks, Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel
from sqlalchemy import func, select

from app import agent, whatsapp
from app.config import get_settings
from app.db import ApprovalRequest, ApprovalStatus, Customer, Order, create_schema, session_scope
from app.observability import flush

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")


def check_live_settings() -> None:
    """Refuse to start in live mode with secrets that would let a stranger approve requests."""
    s = get_settings()
    if s.whatsapp_mode != "live":
        return
    if not s.whatsapp_app_secret:
        raise RuntimeError("WHATSAPP_APP_SECRET must be set in live mode, or webhooks can be forged")
    if s.approval_link_secret in {"", "change-me"}:
        raise RuntimeError("APPROVAL_LINK_SECRET must be changed in live mode, or approval links can be forged")


def sandbox_only() -> None:
    """Block the sandbox endpoints in live mode: they have no login and expose customer data."""
    if get_settings().whatsapp_mode == "live":
        raise HTTPException(403, "not available in live mode")


@asynccontextmanager
async def lifespan(_: FastAPI):
    check_live_settings()
    create_schema()
    with session_scope() as s:
        empty = s.scalar(select(func.count()).select_from(Customer)) == 0
    if empty and get_settings().whatsapp_mode != "live":
        from app.seed import seed

        seed(reset=False)
        log.info("Seeded demo data")
    agent.get_graph()
    yield
    flush()
    agent.close()


app = FastAPI(title="WhatsApp order and support agent", lifespan=lifespan)


@app.get("/health")
def health() -> dict:
    s = get_settings()
    info = {"ok": True, "whatsapp_mode": s.whatsapp_mode, "nlu_mode": s.nlu_mode}
    if s.whatsapp_mode != "live":
        info["staff_number"] = s.staff_whatsapp_number  # used by the sandbox page
    return info


# ---- WhatsApp webhook ------------------------------------------------------------------


@app.get("/webhook", response_class=PlainTextResponse)
def verify_webhook(
    mode: str = Query("", alias="hub.mode"),
    token: str = Query("", alias="hub.verify_token"),
    challenge: str = Query("", alias="hub.challenge"),
) -> str:
    if mode == "subscribe" and token == get_settings().whatsapp_verify_token:
        return challenge
    raise HTTPException(403, "verification failed")


def process_incoming(inc: whatsapp.Incoming) -> dict | None:
    if not inc.message_id or agent.already_processed(inc.message_id):
        return None
    staff = get_settings().staff_whatsapp_number
    if inc.phone == staff and inc.button_id and ":" in inc.button_id:
        action, _, raw_id = inc.button_id.partition(":")
        if action in {"approve", "reject"} and raw_id.isdigit():
            try:
                return agent.decide(int(raw_id), approved=action == "approve", staff=f"whatsapp:{inc.phone}")
            except agent.ApprovalError as e:
                whatsapp.send_text(staff, f"Request #{raw_id}: {e}.")
                return {"error": str(e)}
    if inc.phone == staff:
        return None  # staff chat is not answered by the bot
    return agent.handle_customer_message(inc.phone, inc.text, inc.message_id)


@app.post("/webhook")
async def receive_webhook(request: Request, background: BackgroundTasks) -> dict:
    raw = await request.body()
    if not whatsapp.verify_signature(raw, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(401, "bad signature")
    payload = await request.json()
    # Acknowledge at once (Meta retries slow webhooks) and do the work in the background.
    for inc in whatsapp.parse_webhook(payload):
        background.add_task(process_incoming, inc)
    return {"received": True}


# ---- sandbox (no WhatsApp account needed) ------------------------------------------------


class SimMessage(BaseModel):
    phone: str
    text: str


@app.post("/simulate/message", dependencies=[Depends(sandbox_only)])
def simulate_message(m: SimMessage) -> dict:
    """Send a customer message through the same path as a real webhook, synchronously."""
    payload = whatsapp.make_text_webhook(m.phone, m.text, f"sim-{uuid.uuid4().hex}")
    results = [process_incoming(inc) for inc in whatsapp.parse_webhook(payload)]
    return results[0] or {}


class SimTap(BaseModel):
    approval_id: int
    action: str  # approve | reject


@app.post("/simulate/staff-tap", dependencies=[Depends(sandbox_only)])
def simulate_staff_tap(t: SimTap) -> dict:
    """Simulate the staff member tapping Approve/Reject on the WhatsApp message."""
    staff = get_settings().staff_whatsapp_number
    payload = whatsapp.make_button_webhook(staff, f"{t.action}:{t.approval_id}", t.action.title(),
                                           f"sim-{uuid.uuid4().hex}")
    results = [process_incoming(inc) for inc in whatsapp.parse_webhook(payload)]
    return results[0] or {}


@app.get("/outbox", dependencies=[Depends(sandbox_only)])
def get_outbox(phone: str | None = None) -> list[dict]:
    return whatsapp.outbox(phone)


@app.post("/demo/reset", dependencies=[Depends(sandbox_only)])
def demo_reset() -> dict:
    """Restore the demo data and clear the mock outbox (sandbox mode only)."""
    from app.seed import seed

    seed()
    whatsapp.clear_outbox()
    return {"reset": True}


@app.get("/demo/customers", dependencies=[Depends(sandbox_only)])
def demo_customers() -> list[dict]:
    with session_scope() as s:
        rows = s.execute(select(Customer.name, Customer.phone).order_by(Customer.id)).all()
        return [{"name": n, "phone": p} for n, p in rows]


@app.get("/demo/orders", dependencies=[Depends(sandbox_only)])
def demo_orders() -> list[dict]:
    with session_scope() as s:
        rows = s.execute(select(Order.ref, Order.status, Order.delivery_address, Customer.phone)
                         .join(Customer).order_by(Order.ref)).all()
        return [{"ref": r, "status": st.value, "address": a, "phone": p} for r, st, a, p in rows]


@app.get("/", response_class=HTMLResponse, dependencies=[Depends(sandbox_only)])
def demo_page() -> str:
    return (Path(__file__).parent / "static" / "demo.html").read_text()


# ---- staff approvals -------------------------------------------------------------------


@app.get("/approvals", dependencies=[Depends(sandbox_only)])
def list_approvals(status: str = "pending") -> list[dict]:
    with session_scope() as s:
        q = select(ApprovalRequest).order_by(ApprovalRequest.id.desc())
        if status != "all":
            q = q.where(ApprovalRequest.status == ApprovalStatus(status))
        return [
            {"id": r.id, "kind": r.kind, "order_ref": r.order.ref, "customer_phone": r.customer_phone,
             "details": r.details, "status": r.status.value, "decided_by": r.decided_by,
             "summary": agent.approval_summary(r)}
            for r in s.scalars(q).all()
        ]


PAGE = """<!doctype html><html><head><meta name=viewport content="width=device-width,initial-scale=1">
<title>Approval #{id}</title><style>body{{font-family:system-ui;max-width:28rem;margin:2rem auto;padding:0 1rem}}
pre{{white-space:pre-wrap;background:#f4f4f4;padding:1rem;border-radius:8px}}
button{{font-size:1.2rem;padding:.8rem 1.6rem;border:0;border-radius:8px;color:#fff;background:{color}}}</style></head>
<body><pre>{summary}</pre>{body}</body></html>"""


@app.get("/approvals/{approval_id}/{action}", response_class=HTMLResponse)
def approval_link(approval_id: int, action: str, token: str) -> str:
    """Opened from the link in the staff WhatsApp message. A GET never changes anything
    (WhatsApp link previews fetch URLs), so the page shows one button that POSTs."""
    if action not in {"approve", "reject"} or not agent.verify_token(approval_id, action, token):
        raise HTTPException(403, "invalid link")
    with session_scope() as s:
        r = s.get(ApprovalRequest, approval_id)
        if r is None:
            raise HTTPException(404)
        summary, status = agent.approval_summary(r), r.status
    if status != ApprovalStatus.pending:
        body = f"<p>This request is already <b>{status.value}</b>.</p>"
    else:
        body = (f"<form method=post><input type=hidden name=token value='{token}'>"
                f"<button>{action.title()}</button></form>")
    return PAGE.format(id=approval_id, summary=summary, body=body,
                       color="#1a7f37" if action == "approve" else "#c62828")


@app.post("/approvals/{approval_id}/{action}", response_class=HTMLResponse)
def approval_link_submit(approval_id: int, action: str, token: str = Form(...)) -> str:
    if action not in {"approve", "reject"} or not agent.verify_token(approval_id, action, token):
        raise HTTPException(403, "invalid link")
    try:
        res = agent.decide(approval_id, approved=action == "approve", staff="web-link")
    except agent.ApprovalError as e:
        raise HTTPException(409, str(e))
    return PAGE.format(id=approval_id, summary=f"Done: {res['outcome']}.\nCustomer was told:\n{res['customer_reply']}",
                       body="", color="#555")
