"""In live mode the sandbox must be closed and weak secrets must stop the app from starting."""
import pytest

from app.config import get_settings
from app.main import check_live_settings


@pytest.fixture()
def live(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "whatsapp_mode", "live")
    monkeypatch.setattr(get_settings(), "approval_link_secret", "a-long-random-value")
    return client


@pytest.mark.parametrize("method,path,body", [
    ("POST", "/simulate/message", {"phone": "15550001001", "text": "hi"}),
    ("POST", "/simulate/staff-tap", {"approval_id": 1, "action": "approve"}),
    ("POST", "/demo/reset", None),
    ("GET", "/", None),
    ("GET", "/outbox", None),
    ("GET", "/demo/customers", None),
    ("GET", "/demo/orders", None),
    ("GET", "/approvals", None),
])
def test_sandbox_endpoints_closed_in_live_mode(live, method, path, body):
    assert live.request(method, path, json=body).status_code == 403


def test_health_hides_staff_number_in_live_mode(live):
    assert "staff_number" not in live.get("/health").json()


def test_live_mode_accepts_real_secrets(live):
    check_live_settings()


@pytest.mark.parametrize("name,value", [("whatsapp_app_secret", ""), ("approval_link_secret", "change-me")])
def test_live_mode_refuses_weak_secrets(live, monkeypatch, name, value):
    monkeypatch.setattr(get_settings(), name, value)
    with pytest.raises(RuntimeError):
        check_live_settings()
