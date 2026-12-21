import pytest

from app.nlu import extract_new_address, extract_order_ref, rule_understand


@pytest.mark.parametrize("text,ref", [
    ("where is ORD-1001", "ORD-1001"), ("order 1003 status", "ORD-1003"), ("#1005?", "ORD-1005"),
    ("ord-1002", "ORD-1002"), ("is the 28cm pan in stock", None), ("air fryer 4L price", None),
])
def test_order_ref(text, ref):
    assert extract_order_ref(text) == ref


@pytest.mark.parametrize("text,intent", [
    ("where is my order", "order_status"),
    ("how much is the kettle", "product_price"),
    ("how long does delivery take", "delivery_info"),
    ("I want a refund for ORD-1002", "refund_request"),
    ("what is your return policy", "shop_info"),
    ("change the address for ORD-1001 to 5 Main St", "address_change"),
    ("I want to talk to a person", "human_handoff"),
    ("hello", "greeting"),
])
def test_intents(text, intent):
    assert rule_understand(text).intent == intent


def test_address_extraction():
    assert extract_new_address("please change my address to 77 Ocean Drive, Apt 5") == "77 Ocean Drive, Apt 5"
    assert extract_new_address("change my address please") is None
