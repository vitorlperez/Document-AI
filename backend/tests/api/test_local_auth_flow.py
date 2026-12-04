import importlib
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.access.ratelimit import InMemoryRateLimiter
from app.core.config import Settings
from app.core.models import Base
from app.identity.local_gateway import LocalAuthGateway, _InlineExecutor

URL = "postgresql+psycopg://test_user:not-a-secret@localhost:5432/test_db"


class CapturingEmail:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def send_email(self, *, recipient: str, subject: str, html: str, text: str | None = None) -> bool:
        self.messages.append(text or html)
        return True


@pytest.fixture()
def local_api(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", URL)
    main = importlib.import_module("app.main")
    settings = Settings(database_url=URL, public_app_url="http://app.example.com", environment="development", auth_provider="local")
    app = main.create_app(settings)
    assert isinstance(app.state.auth_gateway, LocalAuthGateway)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    email = CapturingEmail()
    app.state.session_factory = factory
    app.state.auth_gateway = LocalAuthGateway(session_factory=factory, email_delivery=email, executor=_InlineExecutor())
    app.state.rate_limiter = InMemoryRateLimiter()
    with TestClient(app) as client:
        yield client, email
    engine.dispose()


def test_register_set_password_login_and_me(local_api):
    client, email = local_api
    assert client.post("/auth/register", json={"email": "owner@example.com"}).json() == {"status": "registration_pending"}
    token = re.search(r"([\w-]{22}\.\d{6})", email.messages[-1]).group(1)
    assert client.get("/me").status_code == 401
    confirmed = client.post("/auth/password-reset/confirm", json={"token": token, "password": "a long enough passphrase"})
    assert confirmed.json()["status"] == "password_reset"
    bad = client.post("/auth/password", json={"email": "owner@example.com", "password": "not the passphrase"})
    assert bad.status_code == 400
    assert client.post("/auth/password", json={"email": "ghost@example.com", "password": "not the passphrase"}).json() == bad.json()
    ok = client.post("/auth/password", json={"email": "owner@example.com", "password": "a long enough passphrase"})
    assert ok.json()["status"] == "authenticated"
    me = client.get("/me")
    assert me.status_code == 200 and me.json()["email"] == "owner@example.com"


def test_unverified_login_then_verify_email_then_me(local_api):
    client, email = local_api
    client.app.state.auth_gateway.create_account(email="late@example.com", password="a long enough passphrase", verified=False)
    pending = client.post("/auth/password", json={"email": "late@example.com", "password": "a long enough passphrase"})
    assert pending.json() == {"status": "email_verification_required"}
    code = re.search(r"é (\d{6})", email.messages[-1]).group(1)
    assert client.post("/auth/verify-email", json={"code": code}).json()["status"] == "authenticated"
    assert client.get("/me").status_code == 200


def test_password_reset_revokes_existing_sessions(local_api):
    client, email = local_api
    client.app.state.auth_gateway.create_account(email="owner@example.com", password="a long enough passphrase", verified=True)
    assert client.post("/auth/password", json={"email": "owner@example.com", "password": "a long enough passphrase"}).status_code == 200
    assert client.get("/me").status_code == 200
    stolen = client.cookies.get(client.app.state.settings.auth_session_cookie_name)
    assert client.post("/auth/password-reset", json={"email": "owner@example.com"}).json() == {"status": "sent"}
    token = re.search(r"([\w-]{22}\.\d{6})", email.messages[-1]).group(1)
    client.post("/auth/password-reset/confirm", json={"token": token, "password": "another long passphrase"})
    client.cookies.set(client.app.state.settings.auth_session_cookie_name, stolen)
    assert client.get("/me").status_code == 401


def test_resend_verification_works_through_the_route(local_api):
    client, email = local_api
    client.app.state.auth_gateway.create_account(email="late@example.com", password="a long enough passphrase", verified=False)
    assert client.post("/auth/password", json={"email": "late@example.com", "password": "a long enough passphrase"}).status_code == 200
    assert client.post("/auth/verify-email/resend").json() == {"status": "sent"}  # was 400: id lacked the route's prefix
    code = re.search(r"é (\d{6})", email.messages[0]).group(1)
    assert client.post("/auth/verify-email", json={"code": code}).json()["status"] == "authenticated"
