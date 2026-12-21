"""The agent as a LangGraph state machine.

    understand ──► route ──► answer_status / answer_delivery / answer_price / answer_info /
                             greet / handoff / fallback ──► END
                        └──► prepare_refund / prepare_address_change
                                   │ (not allowed, or missing details) ──► END with explanation
                                   ▼
                             create_approval ──► wait_for_staff  (interrupt: run is paused and
                                                        │          checkpointed in PostgreSQL)
                                                        ▼  staff taps Approve / Reject
                                                  apply_decision ──► END

Nothing that changes money or an address happens without passing through wait_for_staff.
"""
from __future__ import annotations

import re
from datetime import date
from typing import Any, Optional, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from app import tools
from app.config import get_settings
from app.nlu import Understanding, extract_new_address, understand
from app.observability import observe
from app.shop_info import (
    ADDRESS_CHANGE_RULE,
    OPENING_HOURS,
    PAYMENT_METHODS,
    RETURN_POLICY,
)


class AgentState(TypedDict, total=False):
    phone: str
    text: str
    thread_id: str
    understanding: dict
    customer: Optional[dict]
    order_ref: Optional[str]
    new_address: Optional[str]
    reply: str
    outcome: str  # answered | clarify | handoff | awaiting_approval | approved | rejected | not_allowed
    approval_id: int
    decision: dict


# ---------------------------------------------------------------------------------------
# formatting helpers
# ---------------------------------------------------------------------------------------

STATUS_TEXT = {
    "pending": "has been received and is waiting to be packed",
    "processing": "is being packed at our warehouse",
    "shipped": "has been shipped and is on its way",
    "out_for_delivery": "is out for delivery today",
    "delivered": "has been delivered",
    "cancelled": "was cancelled",
    "refunded": "has been refunded",
}


def _nice_date(iso: Optional[str]) -> str:
    if not iso:
        return ""
    d = date.fromisoformat(iso)
    today = tools.today()
    if d == today:
        return "today"
    if (d - today).days == 1:
        return "tomorrow"
    return d.strftime("%A %d %B").replace(" 0", " ")


def describe_order(o: dict) -> str:
    items = ", ".join(f"{i['qty']}x {i['name']}" for i in o["items"])
    line = f"Order {o['ref']} ({items}) {STATUS_TEXT[o['status']]}."
    if o["status"] in {"shipped", "processing", "pending"} and o["estimated_delivery"]:
        line += f" Estimated delivery: {_nice_date(o['estimated_delivery'])}."
    if o["status"] == "delivered" and o["estimated_delivery"]:
        line = line[:-1] + f" on {_nice_date(o['estimated_delivery'])}."
    if o["tracking_number"] and o["status"] in {"shipped", "out_for_delivery"}:
        line += f" Tracking number: {o['tracking_number']}."
    return line


def _order_list(orders: list[dict]) -> str:
    return "\n".join(f"• {o['ref']}: {o['status'].replace('_', ' ')}" for o in orders)


# ---------------------------------------------------------------------------------------
# nodes
# ---------------------------------------------------------------------------------------

ORDER_INTENTS = {"order_status", "refund_request", "address_change"}


def node_understand(state: AgentState) -> AgentState:
    phone, text = state["phone"], state["text"]
    u: Understanding = understand(text)
    ctx = tools.get_context(phone)

    # Follow-up to a question we asked last turn ("which order?" / "what's the new address?")
    pending = ctx["pending_intent"]
    if pending and u.intent in {"order_status", "unknown", "greeting", "address_change", "refund_request"}:
        if pending == "address_change" and ctx["pending_order_ref"]:
            addr = u.new_address or extract_new_address(text) or _looks_like_address(text)
            if addr and u.intent in {"unknown", "address_change", "order_status"}:
                u = Understanding(intent="address_change", order_ref=ctx["pending_order_ref"], new_address=addr)
        elif u.intent in {"order_status", "unknown"} and u.order_ref:
            u = Understanding(intent=pending, order_ref=u.order_ref, new_address=u.new_address)
    tools.update_context(phone, pending_intent=None, pending_order_ref=None)

    ref = u.order_ref
    if not ref and u.intent in ORDER_INTENTS and re.search(r"\b(it|that|this|the order|same order)\b", text, re.I):
        ref = ctx["last_order_ref"]  # "when will it arrive?" after asking about ORD-1001
    return {
        "understanding": u.model_dump(),
        "customer": tools.get_customer(phone),
        "order_ref": ref,
        "new_address": u.new_address,
    }


def _looks_like_address(text: str) -> Optional[str]:
    t = text.strip().strip(".")
    if re.match(r"^\d+[a-z]?\s+\w+", t, re.I) and len(t) <= 120:
        return t
    return None


def route(state: AgentState) -> str:
    intent = state["understanding"]["intent"]
    return {
        "order_status": "answer_status",
        "delivery_info": "answer_delivery",
        "product_price": "answer_price",
        "shop_info": "answer_info",
        "greeting": "greet",
        "human_handoff": "handoff",
        "refund_request": "prepare_refund",
        "address_change": "prepare_address_change",
    }.get(intent, "fallback")


def _no_customer_reply() -> AgentState:
    return {
        "reply": "I can't find any orders linked to this WhatsApp number. If you ordered with a "
        "different number, please message us from that number or reply with 'staff' to talk to a person.",
        "outcome": "answered",
    }


def node_answer_status(state: AgentState) -> AgentState:
    phone, ref = state["phone"], state.get("order_ref")
    if not state.get("customer"):
        return _no_customer_reply()
    if ref:
        o = tools.get_order_for_customer(phone, ref)
        if not o:
            orders = tools.list_orders_for_customer(phone)
            return {
                "reply": f"I couldn't find order {ref} on this number. Your orders are:\n{_order_list(orders)}",
                "outcome": "clarify",
            }
        tools.update_context(phone, last_order_ref=o["ref"])
        return {"reply": describe_order(o), "outcome": "answered"}
    orders = tools.list_orders_for_customer(phone)
    open_orders = [o for o in orders if o["status"] in {"pending", "processing", "shipped", "out_for_delivery"}]
    if len(open_orders) == 1:
        tools.update_context(phone, last_order_ref=open_orders[0]["ref"])
        return {"reply": describe_order(open_orders[0]), "outcome": "answered"}
    if open_orders:
        return {"reply": "Here are your open orders:\n" + "\n".join(describe_order(o) for o in open_orders),
                "outcome": "answered"}
    if orders:
        return {"reply": "You have no open orders right now. Your latest order: " + describe_order(orders[0]),
                "outcome": "answered"}
    return _no_customer_reply()


def node_answer_delivery(state: AgentState) -> AgentState:
    zone = state["understanding"].get("delivery_zone")
    zones = tools.delivery_info(zone)
    lines = []
    for z in zones.values():
        free = f", free over {z['free_over']:.0f}" if z["free_over"] else ""
        lines.append(f"• {z['label']}: {z['days']}, fee {z['fee']:.2f}{free}")
    return {"reply": "Delivery times and fees:\n" + "\n".join(lines) +
            "\nOrders placed before 14:00 on a working day leave the same day.", "outcome": "answered"}


def node_answer_price(state: AgentState) -> AgentState:
    query = state["understanding"].get("product_query") or state["text"]
    found = tools.find_products(query)
    if not found:
        return {"reply": "Sorry, I couldn't find that product. We sell kitchen appliances, cookware, "
                "mugs, towels, lamps and vacuum cleaners. Which item are you looking for?",
                "outcome": "clarify"}
    lines = []
    for p in found:
        stock = "in stock" if p["in_stock"] else "currently out of stock"
        lines.append(f"• {p['name']}: {p['price']} ({stock})")
    return {"reply": "\n".join(lines), "outcome": "answered"}


def node_answer_info(state: AgentState) -> AgentState:
    topic = state["understanding"].get("info_topic") or "hours"
    text = {
        "hours": f"We're open {OPENING_HOURS} This WhatsApp line answers order questions at any time.",
        "payment": f"We accept {PAYMENT_METHODS}.",
        "returns": RETURN_POLICY + " To start a return, send your order number and the word 'refund'.",
        "address_change_policy": ADDRESS_CHANGE_RULE + " Send your order number and the new address "
        "and a team member will approve it.",
    }[topic]
    return {"reply": text, "outcome": "answered"}


def node_greet(state: AgentState) -> AgentState:
    name = (state.get("customer") or {}).get("name", "").split(" ")[0]
    hi = f"Hi {name}!" if name else "Hi!"
    return {"reply": f"{hi} I'm the {get_settings().shop_name} assistant. I can check your order status, "
            "prices and delivery times, and pass refund or address change requests to our team.",
            "outcome": "answered"}


def node_handoff(state: AgentState) -> AgentState:
    return {"reply": "I've asked a member of our team to take over this chat. They'll reply here "
            "during opening hours (Mon-Sat 9:00-18:00).", "outcome": "handoff"}


def node_fallback(state: AgentState) -> AgentState:
    return {"reply": "Sorry, I didn't quite get that. I can help with order status, prices, delivery "
            "times, refunds and address changes. You can also reply 'staff' to talk to a person.",
            "outcome": "clarify"}


def _resolve_order_for_action(state: AgentState, intent: str, allowed: set[str]) -> tuple[Optional[dict], AgentState]:
    """Find which order a refund/address request is about, or produce a clarifying reply."""
    phone, ref = state["phone"], state.get("order_ref")
    if not state.get("customer"):
        return None, _no_customer_reply()
    orders = tools.list_orders_for_customer(phone)
    if ref:
        o = next((o for o in orders if o["ref"] == ref), None)
        if not o:
            tools.update_context(phone, pending_intent=intent)
            return None, {"reply": f"I couldn't find order {ref} on this number. Which order is it?\n"
                          f"{_order_list(orders)}", "outcome": "clarify"}
        return o, {}
    candidates = [o for o in orders if o["status"] in allowed]
    if len(candidates) == 1:
        return candidates[0], {}
    tools.update_context(phone, pending_intent=intent)
    shown = candidates or orders
    return None, {"reply": "Which order is this about? Please reply with the order number:\n" + _order_list(shown),
                  "outcome": "clarify"}


def node_prepare_refund(state: AgentState) -> AgentState:
    allowed = {s.value for s in tools.REFUNDABLE}
    o, early = _resolve_order_for_action(state, "refund_request", allowed)
    if not o:
        return early
    ok, why = tools.check_refund_allowed(state["phone"], o["ref"])
    if not ok:
        msg = {
            "already_requested": f"A refund request for {o['ref']} is already with our team. "
            "You'll get an answer here as soon as they decide.",
            "refunded": f"Order {o['ref']} has already been refunded.",
            "cancelled": f"Order {o['ref']} was cancelled, so there is nothing to refund.",
        }.get(why, f"Order {o['ref']} can't be refunded ({why}).")
        return {"reply": msg, "outcome": "not_allowed", "order_ref": o["ref"]}
    return {"order_ref": o["ref"], "outcome": "needs_approval"}


def node_prepare_address_change(state: AgentState) -> AgentState:
    allowed = {s.value for s in tools.ADDRESS_CHANGEABLE}
    o, early = _resolve_order_for_action(state, "address_change", allowed)
    if not o:
        return early
    ok, why = tools.check_address_change_allowed(state["phone"], o["ref"])
    if not ok:
        msg = {
            "already_requested": f"An address change for {o['ref']} is already with our team.",
            "out_for_delivery": f"Order {o['ref']} is already out for delivery, so the address can't be "
            "changed any more. Reply 'staff' if you need help with the delivery.",
            "delivered": f"Order {o['ref']} has already been delivered.",
        }.get(why, f"The address for order {o['ref']} can't be changed (order is {why.replace('_', ' ')}).")
        return {"reply": msg, "outcome": "not_allowed", "order_ref": o["ref"]}
    if not state.get("new_address"):
        tools.update_context(state["phone"], pending_intent="address_change", pending_order_ref=o["ref"])
        return {"reply": f"Sure. What is the new delivery address for order {o['ref']}?",
                "outcome": "clarify", "order_ref": o["ref"]}
    return {"order_ref": o["ref"], "outcome": "needs_approval"}


def after_prepare(state: AgentState) -> str:
    return "create_approval" if state.get("outcome") == "needs_approval" else END


def node_create_approval(state: AgentState) -> AgentState:
    intent = state["understanding"]["intent"]
    kind = "refund" if intent == "refund_request" else "address_change"
    o = tools.get_order_for_customer(state["phone"], state["order_ref"])
    assert o is not None
    details: dict[str, Any] = {"order_total": o["total"], "order_status": o["status"],
                               "customer_message": state["text"]}
    if kind == "address_change":
        details |= {"old_address": o["delivery_address"], "new_address": state["new_address"]}
    approval_id = tools.create_approval_request(kind, state["phone"], o["ref"], details, state["thread_id"])
    tools.update_context(state["phone"], last_order_ref=o["ref"])
    what = "refund" if kind == "refund" else f"change of address to \"{state['new_address']}\""
    return {
        "approval_id": approval_id,
        "outcome": "awaiting_approval",
        "reply": f"Thanks. I've sent your {what} request for order {o['ref']} to our team for approval. "
        "I'll message you here as soon as it's decided.",
    }


def node_wait_for_staff(state: AgentState) -> AgentState:
    # The run stops here and is checkpointed. It resumes when a staff member taps a button.
    decision = interrupt({"approval_id": state["approval_id"], "order_ref": state["order_ref"],
                          "kind": state["understanding"]["intent"]})
    return {"decision": decision}


def node_apply_decision(state: AgentState) -> AgentState:
    d = state["decision"]
    ref = state["order_ref"]
    intent = state["understanding"]["intent"]
    if d.get("approved"):
        if intent == "refund_request":
            tools.apply_refund(ref)
            reply = (f"Good news: your refund for order {ref} has been approved. The money will be back on "
                     "your original payment method within 5 working days.")
        else:
            tools.apply_address_change(ref, state["new_address"])
            reply = f"Done: order {ref} will now be delivered to {state['new_address']}."
        return {"reply": reply, "outcome": "approved"}
    note = f" Note from our team: {d['note'].rstrip('.')}." if d.get("note") else ""
    reply = (f"Sorry, our team couldn't approve your request for order {ref}.{note} "
             "A team member will contact you here to help.")
    return {"reply": reply, "outcome": "rejected"}


# ---------------------------------------------------------------------------------------
# graph
# ---------------------------------------------------------------------------------------


def build_graph(checkpointer):
    g = StateGraph(AgentState)
    g.add_node("understand", observe(name="node_understand")(node_understand))
    for name, fn in [
        ("answer_status", node_answer_status),
        ("answer_delivery", node_answer_delivery),
        ("answer_price", node_answer_price),
        ("answer_info", node_answer_info),
        ("greet", node_greet),
        ("handoff", node_handoff),
        ("fallback", node_fallback),
        ("prepare_refund", node_prepare_refund),
        ("prepare_address_change", node_prepare_address_change),
        ("create_approval", node_create_approval),
        ("wait_for_staff", node_wait_for_staff),
        ("apply_decision", node_apply_decision),
    ]:
        g.add_node(name, fn)
    g.add_edge(START, "understand")
    g.add_conditional_edges("understand", route)
    for n in ["answer_status", "answer_delivery", "answer_price", "answer_info", "greet", "handoff", "fallback"]:
        g.add_edge(n, END)
    g.add_conditional_edges("prepare_refund", after_prepare, ["create_approval", END])
    g.add_conditional_edges("prepare_address_change", after_prepare, ["create_approval", END])
    g.add_edge("create_approval", "wait_for_staff")
    g.add_edge("wait_for_staff", "apply_decision")
    g.add_edge("apply_decision", END)
    return g.compile(checkpointer=checkpointer)
