"""ClaudeNLU without network: a stub client stands in for the Anthropic API."""
from types import SimpleNamespace

from app import nlu


class StubMessages:
    def __init__(self, parsed=None, exc=None):
        self.parsed, self.exc, self.kwargs = parsed, exc, None

    def parse(self, **kwargs):
        self.kwargs = kwargs
        if self.exc:
            raise self.exc
        return SimpleNamespace(stop_reason="end_turn", parsed_output=self.parsed)


def make(stub):
    c = nlu.ClaudeNLU.__new__(nlu.ClaudeNLU)
    c.client, c.model = SimpleNamespace(messages=stub), "claude-opus-5-5"
    return c


def test_claude_result_is_normalised():
    stub = StubMessages(parsed=nlu.Understanding(intent="order_status", order_ref="1003"))
    u = make(stub).understand("where's 1003")
    assert u.intent == "order_status" and u.order_ref == "ORD-1003"
    assert stub.kwargs["output_format"] is nlu.Understanding


def test_falls_back_to_rules_when_api_fails(monkeypatch):
    monkeypatch.setattr(nlu.get_settings(), "nlu_mode", "claude")
    monkeypatch.setattr(nlu, "_claude", make(StubMessages(exc=RuntimeError("network down"))))
    assert nlu.understand("how much is the kettle").intent == "product_price"
