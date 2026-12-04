"""ADR-0024 self-host: first verified account is the platform admin; later sign-ups need an invitation."""

import importlib
import re
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, func, select, update
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.access.ratelimit import InMemoryRateLimiter
from app.core.config import Settings
from app.core.models import Base
from app.identity.bootstrap import bootstrap_completed, bootstrap_first_admin
from app.identity.local_gateway import LocalAuthGateway, _InlineExecutor
from app.identity.models import User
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


SECRET_KEY = "api-test-secret-key-0123456789abcdef0123456789"


def _client(monkeypatch, **overrides):
    monkeypatch.setenv("DATABASE_URL", URL)
    main = importlib.import_module("app.main")
    settings = Settings(database_url=URL, public_app_url="http://app.example.com", environment="development", auth_provider="local", secret_key=SECRET_KEY, **overrides)
    app = main.create_app(settings)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    email = CapturingEmail()
    app.state.session_factory = factory
    app.state.auth_gateway = LocalAuthGateway(session_factory=factory, email_delivery=email, executor=_InlineExecutor(), secret_key=SECRET_KEY)
    app.state.rate_limiter = InMemoryRateLimiter()
    return app, factory, email, engine


ADMIN = "first@example.com"
SELF_HOST = {"deployment_mode": "self_host", "billing_provider": "none", "bootstrap_admin_email": ADMIN}


@pytest.fixture()
def self_host(monkeypatch):
    app, factory, email, engine = _client(monkeypatch, **SELF_HOST)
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
    token = re.search(r"senha: (\S+)\. Ele", email.messages[-1]).group(1)
    assert client.post("/auth/password-reset/confirm", json={"token": token, "password": PASSWORD}).status_code == 200
    login = client.post("/auth/password", json={"email": address, "password": PASSWORD})
    if login.json() == {"status": "email_verification_required"}:
        code = re.search(r"é (\d{6})", email.messages[-1]).group(1)
        login = client.post("/auth/verify-email", json={"code": code})
    assert login.json()["status"] == "authenticated"


def _admins(factory):
    with factory() as session:
        return session.scalar(select(func.count()).select_from(PlatformStaff).where(PlatformStaff.role == "admin"))


def _marker(factory):
    with factory() as session:
        return bootstrap_completed(session)


def _invite(factory, address, *, state="pending"):
    now = datetime.now(UTC)
    with factory.begin() as session:
        owner = session.scalar(select(PlatformStaff.user_id))
        organization, _, _ = OrganizationService(session).create_organization(name="Acme", owner_email=ADMIN, owner_user_id=owner)
        session.add(MembershipInvitation(
            organization_id=organization.id, email=address, role=MembershipRole.MEMBER, token_hash=f"{address:<64}"[:64],
            invited_by_user_id=owner, expires_at=now - timedelta(days=1) if state == "expired" else now + timedelta(days=1),
            revoked_at=now if state == "revoked" else None, accepted_at=now if state == "accepted" else None))


def test_configured_admin_becomes_platform_admin_and_closes_bootstrap(self_host):
    client, factory, email = self_host
    assert not _marker(factory)
    _signup(client, email, ADMIN.upper())
    assert client.get("/me").json()["is_platform_staff"] is True
    assert _admins(factory) == 1 and _marker(factory)


def test_stranger_cannot_claim_the_install_window(self_host):
    client, factory, email = self_host
    answer = client.post("/auth/register", json={"email": "stranger@evil.example"})
    assert answer.status_code == 200 and answer.json() == {"status": "registration_pending"}
    assert email.messages == []  # nothing was sent: there is no code to confirm
    assert _admins(factory) == 0 and not _marker(factory)


def test_register_answer_is_identical_with_or_without_invitation(self_host):
    client, factory, email = self_host
    _signup(client, email, ADMIN)
    _invite(factory, "guest@example.com")
    sent = len(email.messages)
    nobody = client.post("/auth/register", json={"email": "nobody@example.com"})
    guest = client.post("/auth/register", json={"email": "guest@example.com"})
    assert nobody.status_code == guest.status_code == 200 and nobody.json() == guest.json()
    assert len(email.messages) == sent + 1  # only the invited address received a code


def test_invited_email_can_sign_up_and_is_not_admin(self_host):
    client, factory, email = self_host
    _signup(client, email, ADMIN)
    _invite(factory, "guest@example.com")
    guest = TestClient(client.app)
    _signup(guest, email, "guest@example.com")
    assert guest.get("/me").json()["is_platform_staff"] is False
    assert _admins(factory) == 1


@pytest.mark.parametrize("state", ["expired", "revoked", "accepted"])
def test_dead_invitation_does_not_open_signup(self_host, state):
    client, factory, email = self_host
    _signup(client, email, ADMIN)
    _invite(factory, "guest@example.com", state=state)
    sent = len(email.messages)
    assert client.post("/auth/register", json={"email": "guest@example.com"}).status_code == 200
    assert len(email.messages) == sent


def test_demoting_or_deleting_the_admin_never_reopens_the_door(self_host):  # audit ALTA
    client, factory, email = self_host
    _signup(client, email, ADMIN)
    for change in (update(PlatformStaff).values(role="support"), update(PlatformStaff).values(is_active=False), delete(PlatformStaff)):
        with factory.begin() as session:
            session.execute(change)
        stranger = TestClient(client.app)
        sent = len(email.messages)
        assert stranger.post("/auth/register", json={"email": "stranger@evil.example"}).status_code == 200
        assert len(email.messages) == sent  # no code: the door is still closed
        # and the account created before cannot become admin by logging in
        with factory.begin() as session:
            stray = User(email="stray@evil.example")
            session.add(stray)
            session.flush()
            assert bootstrap_first_admin(session, stray, ADMIN) is False
    assert _admins(factory) == 0 and _marker(factory)


def test_demoted_admin_can_still_log_in_without_error(self_host):  # audit MÉDIA: row already exists -> was a 500
    client, factory, email = self_host
    _signup(client, email, ADMIN)
    with factory.begin() as session:
        session.execute(update(PlatformStaff).values(role="support"))
    again = TestClient(client.app)
    assert again.post("/auth/password", json={"email": ADMIN, "password": PASSWORD}).json()["status"] == "authenticated"


def test_bootstrap_reactivates_an_existing_staff_row(self_host):  # audit MÉDIA (upsert)
    _, factory, _ = self_host
    with factory.begin() as session:
        user = User(email=ADMIN)
        session.add(user)
        session.flush()
        session.add(PlatformStaff(user_id=user.id, role="support", is_active=False))
    with factory.begin() as session:
        assert bootstrap_first_admin(session, session.scalar(select(User)), ADMIN) is True
    with factory() as session:
        row = session.scalar(select(PlatformStaff))
        assert (row.role, row.is_active) == ("admin", True)


def test_upgraded_database_never_promotes_by_login(self_host):  # audit ALTA (banco com usuários e sem marcador)
    client, factory, _ = self_host
    with factory.begin() as session:
        session.add(User(email="old-user@example.com"))
    client.app.state.auth_gateway.create_account(email=ADMIN, password=PASSWORD, verified=True)
    assert client.post("/auth/password", json={"email": ADMIN, "password": PASSWORD}).json()["status"] == "authenticated"
    assert _admins(factory) == 0 and not _marker(factory)


def test_grant_staff_script_closes_the_bootstrap():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("platform_admin", Path(__file__).parents[2] / "scripts/platform_admin.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory.begin() as session:
        session.add(User(email="op@example.com"))
    with factory.begin() as session:
        module.grant_staff(session, email="op@example.com", role="support")
    assert _marker(factory) is False  # support does not finish the bootstrap
    with factory.begin() as session:
        module.grant_staff(session, email="op@example.com", role="admin")
    assert _marker(factory) is True and _admins(factory) == 1


def test_invitation_is_revalidated_at_sign_in(self_host):  # audit BAIXA
    client, factory, email = self_host
    _signup(client, email, ADMIN)
    _invite(factory, "guest@example.com")
    guest = TestClient(client.app)
    assert guest.post("/auth/register", json={"email": "guest@example.com"}).status_code == 200
    token = re.search(r"senha: (\S+)\. Ele", email.messages[-1]).group(1)
    assert guest.post("/auth/password-reset/confirm", json={"token": token, "password": PASSWORD}).status_code == 200
    with factory.begin() as session:
        session.execute(update(MembershipInvitation).values(revoked_at=datetime.now(UTC)))
    refused = guest.post("/auth/password", json={"email": "guest@example.com", "password": PASSWORD})
    assert refused.status_code == 403 and guest.get("/me").status_code == 401


def test_account_without_reason_to_exist_is_refused_at_sign_in(self_host):
    client, _, email = self_host
    _signup(client, email, ADMIN)
    client.app.state.auth_gateway.create_account(email="ghost@example.com", password=PASSWORD, verified=True)
    assert TestClient(client.app).post("/auth/password", json={"email": "ghost@example.com", "password": PASSWORD}).status_code == 403


def test_cloud_mode_is_unchanged(cloud):
    client, factory, email = cloud
    _signup(client, email, ADMIN)
    assert client.post("/auth/register", json={"email": "other@example.com"}).json() == {"status": "registration_pending"}
    assert client.get("/me").json()["is_platform_staff"] is False
    assert _admins(factory) == 0 and not _marker(factory)
