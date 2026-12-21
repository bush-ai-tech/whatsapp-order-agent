"""Database tools the agent uses. Every lookup is scoped to the sender's phone number,
so a customer can never read someone else's order by guessing a reference."""
from __future__ import annotations

import difflib
import re
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.db import (
    ApprovalRequest,
    ApprovalStatus,
    ConversationContext,
    Customer,
    Order,
    OrderStatus,
    Product,
    session_scope,
)
from app.shop_info import DELIVERY_ZONES


def _money(v: Decimal | float) -> str:
    return f"{Decimal(v):.2f}"


def order_to_dict(o: Order) -> dict:
    return {
        "ref": o.ref,
        "status": o.status.value,
        "total": _money(o.total),
        "delivery_address": o.delivery_address,
        "delivery_zone": o.delivery_zone,
        "estimated_delivery": o.estimated_delivery.isoformat() if o.estimated_delivery else None,
        "tracking_number": o.tracking_number,
        "items": [{"name": i.product.name, "qty": i.quantity, "unit_price": _money(i.unit_price)} for i in o.items],
    }


def get_customer(phone: str) -> dict | None:
    with session_scope() as s:
        c = s.scalar(select(Customer).where(Customer.phone == phone))
        return {"id": c.id, "name": c.name, "phone": c.phone} if c else None


def get_order_for_customer(phone: str, ref: str) -> dict | None:
    """Return the order only if it belongs to this phone number."""
    with session_scope() as s:
        o = s.scalar(
            select(Order)
            .join(Customer)
            .where(Order.ref == ref.upper(), Customer.phone == phone)
            .options(selectinload(Order.items))
        )
        return order_to_dict(o) if o else None


def list_orders_for_customer(phone: str) -> list[dict]:
    with session_scope() as s:
        orders = s.scalars(
            select(Order)
            .join(Customer)
            .where(Customer.phone == phone)
            .order_by(Order.created_at.desc(), Order.ref.desc())
            .options(selectinload(Order.items))
        ).all()
        return [order_to_dict(o) for o in orders]


def find_products(text: str, limit: int = 3) -> list[dict]:
    """Fuzzy match product names and aliases in free text (handles typos like 'ketle')."""
    with session_scope() as s:
        products = s.scalars(select(Product)).all()
    text_l = text.lower()
    words = re.findall(r"[a-z]+", text_l)
    scored: list[tuple[float, Product]] = []
    for p in products:
        names = [p.name.lower()] + [a.strip().lower() for a in p.aliases.split(",") if a.strip()]
        best = 0.0
        for n in names:
            if re.search(rf"\b{re.escape(n)}s?\b", text_l):
                best = max(best, 1.0 + len(n) / 100)  # exact phrase, longer phrase wins
                continue
            n_words = n.split()
            # compare each name word against message words to catch typos
            hits = 0.0
            for nw in n_words:
                if len(nw) < 4:
                    continue
                m = difflib.get_close_matches(nw, words, n=1, cutoff=0.8)
                if m:
                    hits += difflib.SequenceMatcher(None, nw, m[0]).ratio()
            if n_words and hits:
                best = max(best, 0.9 * hits / len([w for w in n_words if len(w) >= 4] or [1]))
        if best >= 0.75:
            scored.append((best, p))
    scored.sort(key=lambda t: -t[0])
    return [
        {"sku": p.sku, "name": p.name, "price": _money(p.price), "in_stock": p.stock > 0, "stock": p.stock}
        for _, p in scored[:limit]
    ]


def delivery_info(zone: str | None = None) -> dict:
    if zone and zone in DELIVERY_ZONES:
        return {zone: DELIVERY_ZONES[zone]}
    return DELIVERY_ZONES


def get_context(phone: str) -> dict:
    with session_scope() as s:
        ctx = s.get(ConversationContext, phone)
        if not ctx:
            return {"last_order_ref": None, "pending_intent": None, "pending_order_ref": None}
        return {"last_order_ref": ctx.last_order_ref, "pending_intent": ctx.pending_intent,
                "pending_order_ref": ctx.pending_order_ref}


_UNSET = object()


def update_context(phone: str, last_order_ref=_UNSET, pending_intent=_UNSET, pending_order_ref=_UNSET) -> None:
    with session_scope() as s:
        ctx = s.get(ConversationContext, phone)
        if ctx is None:
            ctx = ConversationContext(phone=phone)
            s.add(ctx)
        if last_order_ref is not _UNSET:
            ctx.last_order_ref = last_order_ref
        if pending_intent is not _UNSET:
            ctx.pending_intent = pending_intent
        if pending_order_ref is not _UNSET:
            ctx.pending_order_ref = pending_order_ref
        s.commit()


# ---- approval workflow -----------------------------------------------------------

REFUNDABLE = {OrderStatus.delivered, OrderStatus.shipped, OrderStatus.processing, OrderStatus.pending,
              OrderStatus.out_for_delivery}
ADDRESS_CHANGEABLE = {OrderStatus.pending, OrderStatus.processing, OrderStatus.shipped}


def check_refund_allowed(phone: str, ref: str) -> tuple[bool, str]:
    o = get_order_for_customer(phone, ref)
    if not o:
        return False, "not_found"
    if OrderStatus(o["status"]) not in REFUNDABLE:
        return False, o["status"]
    if open_request_exists(ref, "refund"):
        return False, "already_requested"
    return True, "ok"


def check_address_change_allowed(phone: str, ref: str) -> tuple[bool, str]:
    o = get_order_for_customer(phone, ref)
    if not o:
        return False, "not_found"
    if OrderStatus(o["status"]) not in ADDRESS_CHANGEABLE:
        return False, o["status"]
    if open_request_exists(ref, "address_change"):
        return False, "already_requested"
    return True, "ok"


def open_request_exists(ref: str, kind: str) -> bool:
    with session_scope() as s:
        return (
            s.scalar(
                select(ApprovalRequest.id)
                .join(Order)
                .where(Order.ref == ref, ApprovalRequest.kind == kind,
                       ApprovalRequest.status == ApprovalStatus.pending)
            )
            is not None
        )


def create_approval_request(kind: str, phone: str, ref: str, details: dict, thread_id: str) -> int:
    with session_scope() as s:
        o = s.scalar(select(Order).where(Order.ref == ref))
        assert o is not None
        req = ApprovalRequest(kind=kind, order_id=o.id, customer_phone=phone, details=details,
                              graph_thread_id=thread_id)
        s.add(req)
        s.commit()
        return req.id


def apply_refund(ref: str) -> None:
    with session_scope() as s:
        o = s.scalar(select(Order).where(Order.ref == ref))
        assert o is not None
        o.status = OrderStatus.refunded
        s.commit()


def apply_address_change(ref: str, new_address: str) -> None:
    with session_scope() as s:
        o = s.scalar(select(Order).where(Order.ref == ref))
        assert o is not None
        o.delivery_address = new_address
        s.commit()


def today() -> date:
    return date.today()
