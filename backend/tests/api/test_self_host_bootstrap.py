"""ADR-0024 self-host: first verified account is the platform admin; later sign-ups need an invitation."""

import importlib
import re
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.access.ratelimit import InMemoryRateLimiter
from app.core.config import Settings
from app.core.models import Base
from app.identity.local_gateway import LocalAuthGateway, _InlineExecutor
from app.organizations.models import MembershipInvitation, MembershipRole, PlatformStaff
from app.organizations.service import OrganizationService

URL = "postgresql+psycopg://test_user:not-a-secret@localhost:5432/test_db"
PASSWORD = "a long enough passphrase"


class CapturingEmail:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def send_email(self, *, recipient: str, subject: str, html: str, text: str | None = None) -> bool:
        self.messages.append(text or html)
        return True


def _client(monkeypatch, **overrides):
    monkeypatch.setenv("DATABASE_URL", URL)
    main = importlib.import_module("app.main")
    settings = Settings(database_url=URL, public_app_url="http://app.example.com", environment="development", auth_provider="local", **overrides)
    app = main.create_app(settings)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    email = CapturingEmail()
    app.state.session_factory = factory
    app.state.auth_gateway = LocalAuthGateway(session_factory=factory, email_delivery=email, executor=_InlineExecutor())
    app.state.rate_limiter = InMemoryRateLimiter()
    return app, factory, email, engine


@pytest.fixture()
def self_host(monkeypatch):
    app, factory, email, engine = _client(monkeypatch, deployment_mode="self_host", billing_provider="none")
    with TestClient(app) as client:
        yield client, factory, email
    engine.dispose()


@pytest.fixture()
def cloud(monkeypatch):
    app, factory, email, engine = _client(monkeypatch)
    with TestClient(app) as client:
        yield client, factory, email
    engine.dispose()


def _signup(client, email, address):
    assert client.post("/auth/register", json={"email": address}).json() == {"status": "registration_pending"}
    token = re.search(r"([\w-]{22}\.\d{6})", email.messages[-1]).group(1)
    assert client.post("/auth/password-reset/confirm", json={"token": token, "password": PASSWORD}).status_code == 200
    login = client.post("/auth/password", json={"email": address, "password": PASSWORD})
    if login.json() == {"status": "email_verification_required"}:
        code = re.search(r"é (\d{6})", email.messages[-1]).group(1)
        login = client.post("/auth/verify-email", json={"code": code})
    assert login.json()["status"] == "authenticated"


def _admins(factory):
    with factory() as session:
        return session.scalar(select(func.count()).select_from(PlatformStaff).where(PlatformStaff.role == "admin"))


def test_first_verified_account_becomes_platform_admin(self_host):
    client, factory, email = self_host
    _signup(client, email, "first@example.com")
    assert client.get("/me").json()["is_platform_staff"] is True
    assert _admins(factory) == 1


def test_second_signup_without_invitation_is_forbidden_generically(self_host):
    client, factory, email = self_host
    _signup(client, email, "first@example.com")
    sent = len(email.messages)
    stranger = client.post("/auth/register", json={"email": "stranger@example.com"})
    existing = client.post("/auth/register", json={"email": "first@example.com"})
    assert stranger.status_code == existing.status_code == 403
    assert stranger.json() == existing.json()  # never reveals whether the address has an account
    assert len(email.messages) == sent and _admins(factory) == 1


def test_invited_email_can_sign_up_and_is_not_admin(self_host):
    client, factory, email = self_host
    _signup(client, email, "first@example.com")
    with factory.begin() as session:
        owner = session.scalar(select(PlatformStaff.user_id))
        organization, _, _ = OrganizationService(session).create_organization(name="Acme", owner_email="first@example.com", owner_user_id=owner)
        session.add(MembershipInvitation(
            organization_id=organization.id, email="guest@example.com", role=MembershipRole.MEMBER, token_hash="h" * 64,
            invited_by_user_id=owner, expires_at=datetime.now(UTC) + timedelta(days=1)))
    guest = TestClient(client.app)
    _signup(guest, email, "guest@example.com")
    assert guest.get("/me").json()["is_platform_staff"] is False
    assert _admins(factory) == 1


@pytest.mark.parametrize("state", ["expired", "revoked", "accepted"])
def test_dead_invitation_does_not_open_signup(self_host, state):
    client, factory, email = self_host
    _signup(client, email, "first@example.com")
    now = datetime.now(UTC)
    with factory.begin() as session:
        owner = session.scalar(select(PlatformStaff.user_id))
        organization, _, _ = OrganizationService(session).create_organization(name="Acme", owner_email="first@example.com", owner_user_id=owner)
        session.add(MembershipInvitation(
            organization_id=organization.id, email="guest@example.com", role=MembershipRole.MEMBER, token_hash="h" * 64,
            invited_by_user_id=owner, expires_at=now - timedelta(days=1) if state == "expired" else now + timedelta(days=1),
            revoked_at=now if state == "revoked" else None, accepted_at=now if state == "accepted" else None))
    assert client.post("/auth/register", json={"email": "guest@example.com"}).status_code == 403


def test_cloud_mode_is_unchanged(cloud):
    client, factory, email = cloud
    _signup(client, email, "first@example.com")
    assert client.post("/auth/register", json={"email": "other@example.com"}).json() == {"status": "registration_pending"}
    assert client.get("/me").json()["is_platform_staff"] is False
    assert _admins(factory) == 0
