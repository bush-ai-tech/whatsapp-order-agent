"""Understanding a customer message: which intent, which order, which product, which new address.

Two interchangeable back ends:
* RuleNLU   - regex and keyword rules. Free, instant, deterministic, needs no API key.
* ClaudeNLU - asks Claude for a validated structured classification (NLU_MODE=claude).
              Falls back to RuleNLU if the API call fails.

Replies are always built from database facts (see graph.py), never free-written by the model,
so the language model can misunderstand a message but cannot invent an order status or a price.
"""
from __future__ import annotations

import logging
import re
from typing import Literal, Optional

from pydantic import BaseModel, Field

from app.config import get_settings
from app.observability import observe

log = logging.getLogger(__name__)

Intent = Literal[
    "greeting",
    "order_status",
    "delivery_info",
    "product_price",
    "refund_request",
    "address_change",
    "shop_info",
    "human_handoff",
    "unknown",
]
InfoTopic = Literal["hours", "payment", "returns", "address_change_policy"]
Zone = Literal["city", "suburbs", "regional"]


class Understanding(BaseModel):
    intent: Intent
    order_ref: Optional[str] = Field(None, description="Order reference like ORD-1001, if the customer gave one")
    product_query: Optional[str] = Field(None, description="Product the customer asks about, in their words")
    new_address: Optional[str] = Field(None, description="New delivery address, for address_change only")
    info_topic: Optional[InfoTopic] = None
    delivery_zone: Optional[Zone] = None
    refund_reason: Optional[str] = None


# ---------------------------------------------------------------------------------------
# Rule-based understanding
# ---------------------------------------------------------------------------------------

ORDER_REF = re.compile(
    r"(?:\bord(?:er)?\s*(?:no\.?|number|num|#)?\s*[-#:]?\s*|#)(\d{4})\b|\b(1\d{3})\b(?!\s*(?:cm|l|ml|mm|w|kg|g)\b)",
    re.I,
)

HUMAN = re.compile(
    r"\b(human|real person|a person|someone|staff|manager|agent|operator|call me|speak to|talk to)\b"
    r"|\b(complain|complaint|unacceptable|ridiculous|furious|disgusting|useless|scam)\b"
    r"|\b(worst|terrible|awful|horrible|bad) (service|shop|experience)\b",
    re.I,
)
ADDRESS_CHANGE = re.compile(
    r"\b(change|update|correct|wrong|new|different)\b.{0,30}\baddress\b"
    r"|\baddress\b.{0,20}\b(change|update|wrong|incorrect|moved)\b"
    r"|\b(deliver|send|ship)\b.{0,25}\b(instead|to my (work|office|new))\b"
    r"|\bi moved\b|\bmoved house\b",
    re.I,
)
ADDRESS_VALUE = re.compile(
    r"(?:new address(?: is)?|address (?:to|is now|should be)|change (?:it|the address|my address) to|"
    r"deliver(?:y)? (?:it |them )?to|send (?:it |them )?to|ship (?:it |them )?to|instead to|to:)\s*[:\-]?\s*"
    r"(.+?)\s*(?:instead)?[.!]*$",
    re.I,
)
REFUND = re.compile(
    r"\b(refund|money back|reimburse|charge ?back|return (it|this|them|the|my|an?)\b|send (it|this) back"
    r"|want to return|cancel (my|the|this|order)|broken|damaged|faulty|defective|doesn'?t work|not working"
    r"|arrived (broken|damaged))",
    re.I,
)
POLICY_QUESTION = re.compile(
    r"\b(policy|how (do|does|long do) (refunds?|returns?)|can i return|what is your return|return window"
    r"|how many days .{0,20}return)\b",
    re.I,
)
STATUS = re.compile(
    r"\b(where is|where'?s|status|track|tracking|shipped|dispatched|arrive|arriving|when will|coming|"
    r"parcel|package|my stuff|"
    r"has (it|my order) (been )?(sent|shipped|left)|update on|still waiting|not (arrived|received)|"
    r"hasn'?t (arrived|come)|eta|delivered yet|my orders?)\b",
    re.I,
)
DELIVERY = re.compile(
    r"\b(deliver(y|ies)?|shipping|postage|how long .{0,20}(take|deliver)|delivery (time|fee|cost|charge)"
    r"|do you deliver|free delivery|ship to)\b",
    re.I,
)
PRICE = re.compile(
    r"\b(how much|price|prices|cost|costs|pricing|in stock|available|availability|do you (have|sell|stock)"
    r"|is there|any .{0,15} left|cheap)\b",
    re.I,
)
HOURS = re.compile(r"\b(open|opening|hours|close|closing|sunday|saturday|weekend)\b", re.I)
PAYMENT = re.compile(r"\b(pay|payment|card|visa|mastercard|cash|bank transfer|installments?)\b", re.I)
GREETING = re.compile(r"^\s*(hi|hello|hey|good (morning|afternoon|evening)|hola|yo|thanks?|thank you)\b", re.I)
# checked in this order, so "outside the city" is regional, not city
ZONES = {
    "regional": re.compile(r"\b(regional|countryside|rural|another town|other towns?|outside (the )?(city|town))\b", re.I),
    "suburbs": re.compile(r"\b(suburb|suburbs|outskirts)\b", re.I),
    "city": re.compile(r"\b(city|city cent(er|re)|downtown|town cent(er|re))\b", re.I),
}


def extract_order_ref(text: str) -> Optional[str]:
    m = ORDER_REF.search(text)
    if not m:
        return None
    digits = m.group(1) or m.group(2)
    return f"ORD-{digits}"


ADDRESS_AFTER_TO = re.compile(r"\b(?:to|is|be)\s*:?\s*(\d+[a-z]?\s+[a-z].+?)\s*(?:instead)?[.!]*$", re.I)


def extract_new_address(text: str) -> Optional[str]:
    m = ADDRESS_VALUE.search(text) or ADDRESS_AFTER_TO.search(text)
    if not m:
        return None
    addr = m.group(1).strip().strip(",.")
    # drop a trailing order mention like "for order 1003"
    addr = re.sub(r"\s*(for|on)\s+(my\s+)?(order|ord)\b.*$", "", addr, flags=re.I).strip(" ,.")
    # an address must contain a number and some letters
    if re.search(r"\d", addr) and re.search(r"[a-z]{3,}", addr, re.I) and len(addr) >= 6:
        return addr
    return None


def rule_understand(text: str) -> Understanding:
    t = text.strip()
    ref = extract_order_ref(t)
    zone = next((z for z, rx in ZONES.items() if rx.search(t)), None)

    if HUMAN.search(t):
        return Understanding(intent="human_handoff", order_ref=ref)
    if ADDRESS_CHANGE.search(t) or (extract_new_address(t) and re.search(r"\baddress\b|\binstead\b", t, re.I)):
        if re.search(r"\b(can i|how do i|is it possible to|until when)\b", t, re.I) and not ref:
            return Understanding(intent="shop_info", info_topic="address_change_policy")
        return Understanding(intent="address_change", order_ref=ref, new_address=extract_new_address(t))
    if POLICY_QUESTION.search(t) and not ref:
        return Understanding(intent="shop_info", info_topic="returns")
    if REFUND.search(t):
        return Understanding(intent="refund_request", order_ref=ref, refund_reason=t[:200])
    if STATUS.search(t) and (ref or not PRICE.search(t)):
        return Understanding(intent="order_status", order_ref=ref)
    if DELIVERY.search(t):
        if ref:
            return Understanding(intent="order_status", order_ref=ref)
        return Understanding(intent="delivery_info", delivery_zone=zone)
    if PRICE.search(t):
        return Understanding(intent="product_price", product_query=t)
    if HOURS.search(t):
        return Understanding(intent="shop_info", info_topic="hours")
    if PAYMENT.search(t):
        return Understanding(intent="shop_info", info_topic="payment")
    if ref:  # a bare order number, e.g. "ORD-1001?"
        return Understanding(intent="order_status", order_ref=ref)
    if GREETING.search(t):
        return Understanding(intent="greeting")
    # a message that only names a product ("blender?") is a price question
    from app.tools import find_products  # local import keeps NLU importable without a DB

    try:
        if find_products(t):
            return Understanding(intent="product_price", product_query=t)
    except Exception:  # pragma: no cover - DB not reachable
        pass
    return Understanding(intent="unknown")


# ---------------------------------------------------------------------------------------
# Claude-based understanding
# ---------------------------------------------------------------------------------------

SYSTEM_PROMPT = """You classify WhatsApp messages sent by customers of a home goods shop.
Pick exactly one intent:
- greeting: hello / thanks with no question
- order_status: where an order is, when it arrives, tracking, "my orders"
- delivery_info: general delivery times, areas or fees, not about one existing order
- product_price: price, stock or availability of a product
- refund_request: the customer wants money back, to return an item, or reports a broken/damaged item
- address_change: the customer wants an order delivered to a different address
- shop_info: opening hours, payment methods, return policy, or whether address changes are possible in general
- human_handoff: asks for a person, or is angry / complaining
- unknown: anything else
Extract order references in the form ORD-1234 (a bare 4-digit number starting with 1 is an order number).
For address_change, copy the new address exactly as written, or leave it empty if none is given.
Only fill fields the message supports."""


class ClaudeNLU:
    def __init__(self) -> None:
        import anthropic

        self.client = anthropic.Anthropic()
        self.model = get_settings().anthropic_model

    def understand(self, text: str) -> Understanding:
        response = self.client.messages.parse(
            model=self.model,
            max_tokens=1024,
            system=SYSTEM_PROMPT,
            output_config={"effort": "low"},
            messages=[{"role": "user", "content": text}],
            output_format=Understanding,
        )
        if response.stop_reason == "refusal" or response.parsed_output is None:
            raise RuntimeError(f"no classification (stop_reason={response.stop_reason})")
        u = response.parsed_output
        if u.order_ref:  # normalise "1001" / "ord 1001" to ORD-1001
            u.order_ref = extract_order_ref(u.order_ref) or u.order_ref.upper()
        return u


_claude: ClaudeNLU | None = None


@observe(name="understand_message")
def understand(text: str) -> Understanding:
    global _claude
    if get_settings().nlu_mode == "claude":
        try:
            if _claude is None:
                _claude = ClaudeNLU()
            return _claude.understand(text)
        except Exception as exc:  # network, auth, refusal: never leave the customer without a reply
            log.warning("Claude NLU failed, using rules: %s", exc)
    return rule_understand(text)
