import os

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://shop:shop@localhost:5432/shop_test")
os.environ["WHATSAPP_MODE"] = "mock"
os.environ["NLU_MODE"] = "rules"
os.environ["WHATSAPP_APP_SECRET"] = "test-secret"
os.environ["STAFF_WHATSAPP_NUMBER"] = "15550009999"

import pytest  # noqa: E402


@pytest.fixture()
def client():
    from fastapi.testclient import TestClient

    from app import whatsapp
    from app.main import app
    from app.seed import seed

    seed()
    whatsapp.clear_outbox()
    with TestClient(app) as c:
        yield c
