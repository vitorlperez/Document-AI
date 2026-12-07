import contextlib
import importlib
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from urllib.parse import parse_qs, urlparse
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.access.ratelimit import InMemoryRateLimiter
from app.audit_usage.models import AuditLog
from app.core.config import Settings
from app.core.models import Base
from app.identity.auth import (
    AuthenticationRateLimited,
    AuthenticationRejected,
    AuthenticationUnavailable,
    HostedAuthenticationRequired,
    PendingEmailVerification,
    VerifiedIdentity,
)
from app.identity.models import AuthIdentity, User, UserSession
from app.organizations.models import Membership, MembershipInvitation, MembershipRole, Organization


class FakeAuthGateway:
    def __init__(self) -> None:
        self.identities: dict[str, VerifiedIdentity] = {}
        self.codes: list[str] = []
        self.states: list[str | None] = []

    def authorization_url(self, *, state: str, screen_hint: str | None = None, max_age: int | None = None) -> str:
        return f"https://auth.example.test/login?state={state}"

    def exchange_code(self, *, code: str, state: str | None = None) -> VerifiedIdentity:
        self.codes.append(code)
        self.states.append(state)
        try:
            return self.identities[code]
        except KeyError as error:
            raise AuthenticationUnavailable("invalid code") from error


class FakeInvitationDelivery:
    def __init__(self) -> None:
        self.messages: list[dict[str, str]] = []

    def send(self, *, recipient: str, invitation_url: str) -> None:
        self.messages.append({"recipient": recipient, "invitation_url": invitation_url})


@pytest.fixture()
def auth_api(monkeypatch) -> Generator[tuple[TestClient, sessionmaker[Session], FakeAuthGateway, FakeInvitationDelivery]]:
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://test_user:not-a-secret@localhost:5432/test_db")
    main = importlib.import_module("app.main")
    settings = Settings(
        database_url="postgresql+psycopg://test_user:not-a-secret@localhost:5432/test_db",
        public_app_url="http://app.example.test",
        environment="development",
    )
    app = main.create_app(settings)
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    gateway = FakeAuthGateway()
    delivery = FakeInvitationDelivery()
    app.state.session_factory = factory
    app.state.auth_gateway = gateway
    app.state.rate_limiter = InMemoryRateLimiter()
    app.state.invitation_delivery = delivery
    with TestClient(app) as client:
        yield client, factory, gateway, delivery
    Base.metadata.drop_all(engine)
    engine.dispose()


def callback(client: TestClient, gateway: FakeAuthGateway, *, code: str, email: str, subject: str) -> str:
    gateway.identities[code] = VerifiedIdentity(provider="workos", subject=subject, email=email)
    login_response = client.get("/auth/login", follow_redirects=False)
    assert login_response.status_code == 302
    state = parse_qs(urlparse(login_response.headers["location"]).query)["state"][0]
    assert state
    assert client.cookies.get("document_intelligence_login_state") == state
    response = client.get(f"/auth/callback?code={code}&state={state}", follow_redirects=False)
    assert response.status_code == 302
    cookie = client.cookies.get("document_intelligence_session")
    assert cookie
    return cookie


def test_callback_with_wrong_state_redirects_to_login_with_reason_never_json(auth_api) -> None:
    client, factory, gateway, _ = auth_api
    gateway.identities["good"] = VerifiedIdentity(provider="workos", subject="subject", email="person@example.test")

    client.get("/auth/login", follow_redirects=False)
    mismatched = client.get("/auth/callback?code=good&state=wrong-state", follow_redirects=False)
    other_browser = TestClient(client.app).get("/auth/callback?code=good&state=anything", follow_redirects=False)

    for response in (mismatched, other_browser):
        assert response.status_code == 302
        assert response.headers["location"] == "http://app.example.test/login?auth_error=state"
        assert "authentication failed" not in response.text
    assert gateway.codes == []
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(User)) == 0
        assert session.scalar(select(func.count()).select_from(UserSession)) == 0


def test_callback_without_state_is_authkit_initiated_and_restarts_login_instead_of_failing(auth_api) -> None:
    """Hosted AuthKit (e.g. after the e-mailed password reset) lands on the redirect URI with a code but
    no state: the login was not started by us, so start it now rather than answer 401 JSON."""
    client, factory, gateway, _ = auth_api
    client.app.state.settings.workos_redirect_uri = "https://www.example.test/api/auth/callback"
    gateway.identities["hosted"] = VerifiedIdentity(provider="workos", subject="subject", email="person@example.test")

    from_email = client.get("/auth/callback?code=hosted", follow_redirects=False)
    client.get("/auth/login", follow_redirects=False)
    stale_cookie = client.get("/auth/callback?code=hosted", follow_redirects=False)

    for response in (from_email, stale_cookie):
        assert response.status_code == 302
        assert response.headers["location"] == "https://www.example.test/api/auth/login"
        assert response.headers["cache-control"] == "no-store"
    assert gateway.codes == []  # the unbound code is never exchanged
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(UserSession)) == 0


def test_authkit_initiated_callback_keeps_the_invitation_and_then_signs_in(auth_api) -> None:
    client, _, gateway, _ = auth_api
    invitation = "/invitations/" + "c" * 43
    client.cookies.set("document_intelligence_return_to", invitation)
    restart = client.get("/auth/callback?code=ignored", follow_redirects=False)
    assert restart.headers["location"] == "http://app.example.test/api/auth/login?" + "return_to=" + invitation.replace("/", "%2F")
    gateway.identities["fresh"] = VerifiedIdentity(provider="workos", subject="user_hosted", email="hosted@example.test")
    login = client.get("/auth/login", params={"return_to": invitation}, follow_redirects=False)
    state = parse_qs(urlparse(login.headers["location"]).query)["state"][0]
    done = client.get("/auth/callback", params={"code": "fresh", "state": state}, follow_redirects=False)
    assert done.status_code == 302 and done.headers["location"] == "http://app.example.test" + invitation
    assert client.get("/me").json()["email"] == "hosted@example.test"


def test_callback_without_code_or_with_provider_error_redirects_with_reason(auth_api) -> None:
    client, _, _, _ = auth_api
    login = client.get("/auth/login", follow_redirects=False)
    state = parse_qs(urlparse(login.headers["location"]).query)["state"][0]
    denied = client.get("/auth/callback", params={"error": "access_denied", "error_description": "secret detail", "state": state}, follow_redirects=False)
    login = client.get("/auth/login", follow_redirects=False)  # a failed attempt consumes its state cookie
    state = parse_qs(urlparse(login.headers["location"]).query)["state"][0]
    empty = client.get("/auth/callback", params={"state": state}, follow_redirects=False)
    assert denied.status_code == 302 and denied.headers["location"] == "http://app.example.test/login?auth_error=denied"
    assert empty.status_code == 302 and empty.headers["location"] == "http://app.example.test/login?auth_error=missing_code"
    assert "secret detail" not in denied.headers["location"]


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (AuthenticationUnavailable("provider is down"), "unavailable"),
        (AuthenticationRejected("code already used"), "rejected"),
        (AuthenticationRateLimited(retry_after=3), "rate_limited"),
        (PendingEmailVerification(token="pending-token", verification_id=None), "verification_required"),
        (HostedAuthenticationRequired(), "additional_step"),
    ],
)
def test_callback_exchange_failures_redirect_to_login_with_mapped_reason(auth_api, monkeypatch, failure, reason) -> None:
    client, factory, gateway, _ = auth_api
    login = client.get("/auth/login", follow_redirects=False)
    state = parse_qs(urlparse(login.headers["location"]).query)["state"][0]

    def exchange(**kwargs):
        if isinstance(failure, Exception):
            raise failure
        return failure

    monkeypatch.setattr(gateway, "exchange_code", exchange)
    response = client.get("/auth/callback", params={"code": "burned", "state": state}, follow_redirects=False)

    assert response.status_code == 302
    assert response.headers["location"] == f"http://app.example.test/login?auth_error={reason}"
    assert "document_intelligence_session" not in response.headers.get("set-cookie", "")
    assert "pending-token" not in response.text and "pending-token" not in response.headers["location"]
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(UserSession)) == 0


def test_login_returns_only_to_a_valid_invitation_path(auth_api) -> None:
    client, _, gateway, _ = auth_api
    token = "a" * 43
    gateway.identities["invited"] = VerifiedIdentity(provider="workos", subject="invitee", email="invitee@example.test")

    started = client.get(f"/auth/login?return_to=/invitations/{token}", follow_redirects=False)
    state = parse_qs(urlparse(started.headers["location"]).query)["state"][0]
    completed = client.get(f"/auth/callback?code=invited&state={state}", follow_redirects=False)

    assert completed.status_code == 302
    assert completed.headers["location"] == f"http://app.example.test/invitations/{token}"
    assert client.cookies.get("document_intelligence_return_to") is None


@pytest.mark.parametrize("return_to", ["https://attacker.example.test", "//attacker.example.test", "/companies/not-an-invitation"])
def test_login_rejects_forged_return_paths(auth_api, return_to: str) -> None:
    client, _, gateway, _ = auth_api
    gateway.identities["login"] = VerifiedIdentity(provider="workos", subject="person", email="person@example.test")

    started = client.get("/auth/login", params={"return_to": return_to}, follow_redirects=False)
    state = parse_qs(urlparse(started.headers["location"]).query)["state"][0]
    completed = client.get(f"/auth/callback?code=login&state={state}", follow_redirects=False)

    assert completed.status_code == 302
    assert completed.headers["location"] == "http://app.example.test/login"


def invitation_token(delivery: FakeInvitationDelivery) -> str:
    assert len(delivery.messages) == 1
    return urlparse(delivery.messages[0]["invitation_url"]).path.rsplit("/", 1)[1]


def make_membership(
    factory: sessionmaker[Session], *, organization_id, user_id, role: MembershipRole
) -> Membership:
    with factory.begin() as session:
        membership = Membership(
            organization_id=organization_id, user_id=user_id, role=role, is_active=True
        )
        session.add(membership)
    return membership


def test_callback_is_idempotent_and_issues_hash_only_opaque_sessions(auth_api) -> None:
    client, factory, gateway, _ = auth_api
    first_raw_session = callback(
        client, gateway, code="first", email=" Person@Example.Test ", subject="workos-user-1"
    )
    second_raw_session = callback(
        client, gateway, code="second", email="person@example.test", subject="workos-user-1"
    )

    assert first_raw_session != second_raw_session
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(User)) == 1
        assert session.scalar(select(func.count()).select_from(AuthIdentity)) == 1
        sessions = list(session.scalars(select(UserSession)))
        assert len(sessions) == 2
        assert {stored.secret_hash for stored in sessions} == {
            sha256(first_raw_session.encode()).hexdigest(),
            sha256(second_raw_session.encode()).hexdigest(),
        }
        assert all(first_raw_session != stored.secret_hash for stored in sessions)
        assert all(second_raw_session != stored.secret_hash for stored in sessions)


def test_same_verified_email_with_different_subjects_creates_distinct_users(auth_api) -> None:
    client, factory, gateway, _ = auth_api
    callback(client, gateway, code="first", email="person@example.test", subject="workos-user-1")
    first_user_id = client.get("/me").json()["id"]
    callback(client, gateway, code="second", email="person@example.test", subject="workos-user-2")
    second_user_id = client.get("/me").json()["id"]

    assert first_user_id != second_user_id
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(User)) == 2
        assert session.scalar(select(func.count()).select_from(AuthIdentity)) == 2
        assert session.scalar(select(func.count()).select_from(UserSession)) == 2


@pytest.mark.parametrize("cookie", [None, "altered-session"])
def test_me_rejects_missing_or_altered_session_without_details(auth_api, cookie: str | None) -> None:
    client, _, _, _ = auth_api
    if cookie is not None:
        client.cookies.set("document_intelligence_session", cookie)

    response = client.get("/me")

    assert response.status_code == 401
    assert response.json() == {"detail": "authentication required"}
    assert "session" not in response.text.lower()


@pytest.mark.parametrize("state", ["expired", "revoked"])
def test_me_rejects_expired_or_revoked_session(auth_api, state: str) -> None:
    client, factory, gateway, _ = auth_api
    raw_session = callback(client, gateway, code="login", email="person@example.test", subject="subject-1")
    with factory.begin() as session:
        stored = session.scalar(select(UserSession).where(UserSession.secret_hash == sha256(raw_session.encode()).hexdigest()))
        assert stored is not None
        if state == "expired":
            stored.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        else:
            stored.revoked_at = datetime.now(UTC)

    response = client.get("/me")

    assert response.status_code == 401
    assert response.json() == {"detail": "authentication required"}


def test_authenticated_user_creates_organization_owner_and_audit(auth_api) -> None:
    client, factory, gateway, _ = auth_api
    callback(client, gateway, code="login", email="owner@example.test", subject="owner")

    response = client.post("/organizations", json={"account_type": "business", "name": "Acme"})

    assert response.status_code == 201
    assert response.json()["role"] == "owner"
    with factory() as session:
        membership = session.scalar(select(Membership))
        audit = session.scalar(select(AuditLog).where(AuditLog.action == "membership.created"))
        assert membership is not None
        assert membership.role is MembershipRole.OWNER
        assert audit is not None
        assert audit.organization_id == membership.organization_id
        assert audit.target_id == membership.id


def test_owner_invitation_delivers_raw_token_once_and_persists_hash_only(auth_api) -> None:
    client, factory, gateway, delivery = auth_api
    callback(client, gateway, code="owner-login", email="owner@example.test", subject="owner")
    organization_id = client.post("/organizations", json={"account_type": "business", "name": "Acme"}).json()["id"]

    response = client.post(
        f"/organizations/{organization_id}/members/invitations",
        json={"email": "Invitee@acme.co", "role": "admin"},
    )

    assert response.status_code == 202
    assert response.json() == {"status": "sent"}
    token = invitation_token(delivery)
    assert delivery.messages[0]["recipient"] == "invitee@acme.co"
    with factory() as session:
        invitation = session.scalar(select(MembershipInvitation))
        assert invitation is not None
        assert invitation.email == "invitee@acme.co"
        assert invitation.role is MembershipRole.ADMIN
        assert invitation.token_hash == sha256(token.encode()).hexdigest()
        assert token != invitation.token_hash
        audit = session.scalar(select(AuditLog).where(AuditLog.action == "invitation.created"))
        assert audit is not None
        assert audit.target_id == invitation.id


@pytest.mark.parametrize("role", [MembershipRole.ADMIN, MembershipRole.MEMBER])
def test_non_owner_cannot_invite_or_change_organization_state(auth_api, role: MembershipRole) -> None:
    client, factory, gateway, delivery = auth_api
    callback(client, gateway, code="owner", email="owner@example.test", subject="owner")
    organization_id = client.post("/organizations", json={"account_type": "business", "name": "Acme"}).json()["id"]
    callback(client, gateway, code="non-owner", email=f"{role.value}@example.test", subject=role.value)
    with factory() as session:
        user = session.scalar(select(User).where(User.email == f"{role.value}@example.test"))
        assert user is not None
        make_membership(factory, organization_id=UUID(organization_id), user_id=user.id, role=role)

    response = client.post(
        f"/organizations/{organization_id}/members/invitations",
        json={"email": "invitee@acme.co", "role": "member"},
    )

    assert response.status_code == 403
    assert response.json() == {"detail": "not allowed"}
    assert delivery.messages == []
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(MembershipInvitation)) == 0
        assert session.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "invitation.created")) == 0


def test_invitation_acceptance_requires_matching_verified_email_and_is_single_use(auth_api) -> None:
    client, factory, gateway, delivery = auth_api
    callback(client, gateway, code="owner", email="owner@example.test", subject="owner")
    organization_id = client.post("/organizations", json={"account_type": "business", "name": "Acme"}).json()["id"]
    client.post(
        f"/organizations/{organization_id}/members/invitations",
        json={"email": "invitee@acme.co", "role": "member"},
    )
    token = invitation_token(delivery)

    callback(client, gateway, code="wrong", email="wrong@example.test", subject="wrong")
    mismatch = client.post(f"/invitations/{token}/accept")
    assert mismatch.status_code == 404
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(Membership).where(Membership.role == MembershipRole.MEMBER)) == 0

    callback(client, gateway, code="invitee", email="invitee@acme.co", subject="invitee")
    accepted = client.post(f"/invitations/{token}/accept")
    repeated = client.post(f"/invitations/{token}/accept")

    assert accepted.status_code == 201
    assert accepted.json() == {"organization_id": organization_id, "role": "member"}
    assert repeated.status_code == 404
    with factory() as session:
        invitation = session.scalar(select(MembershipInvitation))
        assert invitation is not None and invitation.accepted_at is not None
        assert session.scalar(select(func.count()).select_from(Membership).where(Membership.role == MembershipRole.MEMBER)) == 1


def test_expired_revoked_or_altered_token_cannot_be_accepted(auth_api) -> None:
    client, factory, gateway, delivery = auth_api
    callback(client, gateway, code="owner", email="owner@example.test", subject="owner")
    organization_id = client.post("/organizations", json={"account_type": "business", "name": "Acme"}).json()["id"]
    request = lambda email: client.post(
        f"/organizations/{organization_id}/members/invitations", json={"email": email, "role": "member"}
    )
    request("invitee@acme.co")
    token = invitation_token(delivery)
    callback(client, gateway, code="invitee", email="invitee@acme.co", subject="invitee")

    assert client.post("/invitations/altered-token/accept").status_code == 404
    with factory.begin() as session:
        invitation = session.scalar(
            select(MembershipInvitation).where(MembershipInvitation.token_hash == sha256(token.encode()).hexdigest())
        )
        assert invitation is not None
        invitation.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    assert client.post(f"/invitations/{token}/accept").status_code == 404
    with factory() as session:
        invitation = session.scalar(select(MembershipInvitation).order_by(MembershipInvitation.created_at.desc()))
        assert invitation is not None
        invitation.revoked_at = datetime.now(UTC)
        session.commit()
    assert client.post(f"/invitations/{token}/accept").status_code == 404


def test_owner_cannot_create_invitation_in_another_organization(auth_api) -> None:
    client, factory, gateway, delivery = auth_api
    callback(client, gateway, code="owner-a", email="owner-a@example.test", subject="owner-a")
    organization_a = client.post("/organizations", json={"account_type": "business", "name": "A"}).json()["id"]
    callback(client, gateway, code="owner-b", email="owner-b@example.test", subject="owner-b")
    organization_b = client.post("/organizations", json={"account_type": "business", "name": "B"}).json()["id"]
    callback(client, gateway, code="owner-a-again", email="owner-a@example.test", subject="owner-a")

    response = client.post(
        f"/organizations/{organization_b}/members/invitations",
        json={"email": "invitee@acme.co", "role": "member"},
    )

    assert response.status_code == 403
    assert delivery.messages == []
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(MembershipInvitation)) == 0
        assert session.scalar(select(Organization).where(Organization.id == UUID(organization_a))) is not None


def test_company_listing_and_member_management_are_owner_scoped(auth_api) -> None:
    client, factory, gateway, _ = auth_api
    callback(client, gateway, code="owner", email="owner@example.test", subject="owner")
    organization_a = client.post("/organizations", json={"account_type": "business", "name": "Acme"}).json()["id"]
    organization_b = client.post("/organizations", json={"account_type": "business", "name": "Beta"}).json()["id"]
    callback(client, gateway, code="member", email="member@example.test", subject="member")
    with factory() as session:
        member = session.scalar(select(User).where(User.email == "member@example.test"))
        assert member is not None
    membership = make_membership(factory, organization_id=UUID(organization_a), user_id=member.id, role=MembershipRole.MEMBER)

    listed_orgs = client.get("/organizations").json()
    assert [{key: row[key] for key in ("id", "name", "membership_id", "role")} for row in listed_orgs] == [
        {"id": organization_a, "name": "Acme", "membership_id": str(membership.id), "role": "member"}]
    assert client.get(f"/organizations/{organization_a}/members").status_code == 403
    callback(client, gateway, code="owner-again", email="owner@example.test", subject="owner")
    listed = client.get(f"/organizations/{organization_a}/members")
    changed = client.patch(f"/organizations/{organization_a}/members/{membership.id}", json={"role": "admin"})
    wrong_company = client.patch(f"/organizations/{organization_b}/members/{membership.id}", json={"role": "member"})

    assert listed.status_code == 200 and {row["email"] for row in listed.json()} == {"owner@example.test", "member@example.test"}
    assert changed.json() == {"id": str(membership.id), "role": "admin"}
    assert wrong_company.status_code == 404
    with factory() as session:
        assert session.scalar(select(AuditLog).where(AuditLog.action == "membership.role_changed")) is not None


def password_gateway(monkeypatch, gateway, result):
    calls = []

    def authenticate(**kwargs):
        calls.append(kwargs)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(gateway, "authenticate_password", authenticate, raising=False)
    monkeypatch.setattr(gateway, "register_password", authenticate, raising=False)
    monkeypatch.setattr(gateway, "verify_email", authenticate, raising=False)
    return calls


@pytest.mark.parametrize("path", ["/auth/password"])
def test_custom_login_creates_opaque_session_and_preserves_invitation(auth_api, monkeypatch, path):
    client, factory, gateway, _ = auth_api
    calls = password_gateway(monkeypatch, gateway, VerifiedIdentity(provider="workos", subject="user_custom", email="custom@example.com", provider_session_id="session_custom"))
    invitation = "/invitations/" + "a" * 43
    response = client.post(path, json={"email": "custom@example.com", "password": "long-password", "return_to": invitation})
    assert response.status_code == 200
    assert response.json() == {"status": "authenticated", "redirect_url": "http://app.example.test" + invitation}
    assert response.headers["cache-control"] == "no-store"
    assert "HttpOnly" in response.headers["set-cookie"]
    assert calls[0]["password"] == "long-password"
    raw = client.cookies.get("document_intelligence_session")
    assert client.get("/me").json()["email"] == "custom@example.com"
    with factory() as session:
        stored = session.scalar(select(UserSession))
        assert stored.secret_hash == sha256(raw.encode()).hexdigest()
        assert stored.provider_session_id == "session_custom"
        assert stored.secret_hash != raw


def test_custom_login_never_returns_provider_token_or_creates_unverified_user(auth_api, monkeypatch):
    from app.identity.auth import PendingEmailVerification
    client, factory, gateway, _ = auth_api
    password_gateway(monkeypatch, gateway, PendingEmailVerification(token="provider-pending-secret"))
    response = client.post("/auth/password", json={"email": "pending@example.com", "password": "long-password"})
    assert response.json() == {"status": "email_verification_required"}
    assert "provider-pending-secret" not in response.text
    assert "HttpOnly" in response.headers["set-cookie"]
    assert client.cookies.get("document_intelligence_session") is None
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(User)) == 0
    password_gateway(monkeypatch, gateway, VerifiedIdentity(provider="workos", subject="user_verified", email="pending@example.com"))
    completed = client.post("/auth/verify-email", json={"code": "123456"})
    assert completed.json()["status"] == "authenticated"
    assert client.cookies.get("document_intelligence_pending_verification") is None


def test_verification_rejects_missing_pending_cookie(auth_api, monkeypatch):
    client, _, gateway, _ = auth_api
    calls = password_gateway(monkeypatch, gateway, None)
    assert client.post("/auth/verify-email", json={"code": "123456"}).status_code == 400
    assert calls == []


def test_custom_login_keeps_advanced_challenges_on_hosted_authkit(auth_api, monkeypatch):
    from app.identity.auth import HostedAuthenticationRequired
    client, factory, gateway, _ = auth_api
    password_gateway(monkeypatch, gateway, HostedAuthenticationRequired())
    response = client.post("/auth/password", json={"email": "mfa@example.com", "password": "long-password"})
    assert response.json() == {"status": "hosted_authentication_required"}
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(UserSession)) == 0


@pytest.mark.parametrize("error,expected", [(AuthenticationUnavailable("private provider data"), 503)])
def test_custom_login_masks_provider_outage(auth_api, monkeypatch, error, expected):
    client, _, gateway, _ = auth_api
    password_gateway(monkeypatch, gateway, error)
    response = client.post("/auth/password", json={"email": "person@example.com", "password": "long-password"})
    assert response.status_code == expected
    assert "private provider data" not in response.text


def test_custom_login_checks_origin_before_creating_anonymous_session(auth_api, monkeypatch):
    client, _, gateway, _ = auth_api
    calls = password_gateway(monkeypatch, gateway, None)
    response = client.post("/auth/password", headers={"Origin": "https://attacker.test"}, json={"email": "person@example.com", "password": "long-password"})
    assert response.status_code == 403
    assert calls == []
    client.app.state.settings.environment = "production"
    assert client.post("/auth/password", json={"email": "person@example.com", "password": "long-password"}).status_code == 403


def test_custom_login_rate_limits_by_email_before_calling_workos(auth_api, monkeypatch):
    from app.identity.auth import AuthenticationRejected
    client, _, gateway, _ = auth_api
    calls = password_gateway(monkeypatch, gateway, AuthenticationRejected("invalid credentials"))
    for _ in range(10):
        assert client.post("/auth/password", json={"email": "person@example.com", "password": "long-password"}).status_code == 400
    limited = client.post("/auth/password", json={"email": "person@example.com", "password": "long-password"})
    assert limited.status_code == 429
    assert int(limited.headers["retry-after"]) > 0
    assert len(calls) == 10


def test_custom_login_rejects_external_return_url(auth_api, monkeypatch):
    client, _, gateway, _ = auth_api
    password_gateway(monkeypatch, gateway, VerifiedIdentity(provider="workos", subject="user_safe", email="safe@example.com"))
    response = client.post("/auth/password", json={"email": "safe@example.com", "password": "long-password", "return_to": "https://attacker.test"})
    assert response.json()["redirect_url"] == "http://app.example.test/login"


def test_password_reset_revokes_all_local_sessions_without_provider_retry_or_login_block(auth_api, monkeypatch):
    client, factory, gateway, _ = auth_api
    subject = "user_reset"
    old_secrets = [callback(client, gateway, code=f"reset-{i}", email="person@example.com", subject=subject) for i in range(4)]
    unrelated_secret = callback(client, gateway, code="unrelated", email="other@example.com", subject="user_other")
    with factory.begin() as session:
        rows = list(session.scalars(select(UserSession).join(AuthIdentity, AuthIdentity.user_id == UserSession.user_id).where(AuthIdentity.provider_subject == subject)))
        rows[0].expires_at = datetime.now(UTC) - timedelta(hours=1)
        rows[1].revoked_at = datetime.now(UTC) - timedelta(hours=2)
        previously_revoked = rows[1].revoked_at.replace(tzinfo=None)
    monkeypatch.setattr(gateway, "confirm_password_reset", lambda **kwargs: subject, raising=False)
    def redundant_provider_call(**kwargs):
        pytest.fail("WorkOS reset already revokes provider sessions; no separate revocation call")
    monkeypatch.setattr(gateway, "revoke_user_sessions", redundant_provider_call, raising=False)
    client.cookies.clear()
    client.cookies.set("document_intelligence_session", old_secrets[2], domain="testserver.local")
    response = client.post("/auth/password-reset/confirm", json={"token": "reset-token", "password": "new-long-password"})
    assert response.status_code == 200
    assert response.json() == {"status": "password_reset"}
    assert client.cookies.get("document_intelligence_session") is None
    with factory() as session:
        rows = list(session.scalars(select(UserSession).join(AuthIdentity, AuthIdentity.user_id == UserSession.user_id).where(AuthIdentity.provider_subject == subject)))
        assert len(rows) == 4
        assert all(row.revoked_at is not None for row in rows)
        assert any(row.revoked_at.replace(tzinfo=None) == previously_revoked for row in rows)
    for secret in old_secrets:
        client.cookies.clear()
        client.cookies.set("document_intelligence_session", secret)
        assert client.get("/me").status_code == 401
    client.cookies.clear()
    client.cookies.set("document_intelligence_session", unrelated_secret)
    assert client.get("/me").status_code == 200
    client.cookies.clear()
    password_gateway(monkeypatch, gateway, VerifiedIdentity(provider="workos", subject=subject, email="person@example.com"))
    assert client.post("/auth/password", json={"email": "person@example.com", "password": "new-long-password"}).status_code == 200
    assert client.get("/me").status_code == 200
    fresh_hosted = callback(client, gateway, code="after-reset", email="person@example.com", subject=subject)
    assert fresh_hosted not in old_secrets
    assert client.get("/me").status_code == 200


def test_password_reset_request_returns_only_generic_status(auth_api, monkeypatch):
    client, _, gateway, _ = auth_api
    monkeypatch.setattr(gateway, "request_password_reset", lambda **kwargs: None, raising=False)
    assert client.post("/auth/password-reset", json={"email": "unknown@example.com"}).json() == {"status": "sent"}


def test_auth_validation_errors_do_not_echo_submitted_secrets(auth_api):
    client, _, _, _ = auth_api
    response = client.post("/auth/password-reset/confirm", json={"token": {"secret": "sensitive-reset-token"}, "password": "sensitive-password"})
    assert response.status_code == 422
    assert response.json() == {"detail": "Confira os dados informados e tente novamente."}
    assert "sensitive" not in response.text
    assert response.headers["cache-control"] == "no-store"


def _signed_proxy_headers(ip, *, path="/auth/password", timestamp=None):
    import hmac
    import time
    secret = "test-only-proxy-secret-at-least-32-chars"
    timestamp = str(int(time.time()) if timestamp is None else timestamp)
    signature = hmac.new(secret.encode(), f"{timestamp}\nPOST\n{path}\n{ip}".encode(), "sha256").hexdigest()
    return {"x-auth-client-ip": ip, "x-auth-ip-timestamp": timestamp, "x-auth-ip-signature": signature}


def _configure_signed_proxy(client):
    from pydantic import SecretStr
    client.app.state.settings.auth_proxy_secret = SecretStr("test-only-proxy-secret-at-least-32-chars")
    client.app.state.settings.auth_trusted_proxy_cidrs = "127.0.0.1/32"


def test_two_clients_behind_proxy_have_separate_ip_buckets_and_workos_context(auth_api, monkeypatch):
    from app.identity.auth import AuthenticationRejected
    client, _, gateway, _ = auth_api
    _configure_signed_proxy(client)
    calls = password_gateway(monkeypatch, gateway, AuthenticationRejected("invalid"))
    with TestClient(client.app, client=("127.0.0.1", 12345)) as proxy:
        for i in range(60):
            response = proxy.post("/auth/password", headers=_signed_proxy_headers("198.51.100.10"), json={"email": f"person{i}@example.com", "password": "test"})
            assert response.status_code == 400
        assert proxy.post("/auth/password", headers=_signed_proxy_headers("198.51.100.10"), json={"email": "blocked@example.com", "password": "test"}).status_code == 429
        assert proxy.post("/auth/password", headers=_signed_proxy_headers("198.51.100.20"), json={"email": "other@example.com", "password": "test"}).status_code == 400
    assert calls[0]["ip_address"] == "198.51.100.10"
    assert calls[-1]["ip_address"] == "198.51.100.20"


@pytest.mark.parametrize("attack", ["untrusted_peer", "forged_signature", "expired", "wrong_path", "invalid_ip"])
def test_proxy_context_forgery_is_rejected_before_workos(auth_api, monkeypatch, attack):
    client, _, gateway, _ = auth_api
    _configure_signed_proxy(client)
    calls = password_gateway(monkeypatch, gateway, None)
    headers = _signed_proxy_headers("198.51.100.10")
    peer = "127.0.0.1"
    if attack == "untrusted_peer": peer = "203.0.113.10"
    if attack == "forged_signature": headers["x-auth-ip-signature"] = "0" * 64
    if attack == "expired": headers = _signed_proxy_headers("198.51.100.10", timestamp=1)
    if attack == "wrong_path": headers = _signed_proxy_headers("198.51.100.10", path="/auth/register")
    if attack == "invalid_ip": headers = _signed_proxy_headers("198.51.100.10, 203.0.113.10")
    with TestClient(client.app, client=(peer, 12345)) as proxy:
        response = proxy.post("/auth/password", headers=headers, json={"email": "person@example.com", "password": "test"})
    # A peer outside AUTH_TRUSTED_PROXY_CIDRS is an operations fault (503), not "no permission".
    assert response.status_code == (503 if attack == "untrusted_peer" else 403)
    assert calls == []


def test_register_with_untrusted_proxy_peer_is_503_not_403_and_never_reaches_workos(auth_api):
    """Prod incident: stale AUTH_TRUSTED_PROXY_CIDRS made every /auth/register answer 403 (UI: 'sem permissao')."""
    import logging
    client, _, _, _ = auth_api
    _configure_signed_proxy(client)
    path = "/auth/register"
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    logging.getLogger("document_intelligence.auth").addHandler(handler)
    with TestClient(client.app, client=("10.167.148.64", 12345)) as proxy:
        response = proxy.post(path, headers=_signed_proxy_headers("198.51.100.10", path=path), json={"email": "existing@example.com"})
    assert response.status_code == 503
    assert response.json() == {"detail": "authentication unavailable"}
    logging.getLogger("document_intelligence.auth").removeHandler(handler)
    logged = " ".join(record.getMessage() for record in records)
    assert "10.167.148.64" in logged and "AUTH_TRUSTED_PROXY_CIDRS" in logged


def test_direct_client_cannot_change_ip_bucket_with_forwarded_headers(auth_api, monkeypatch):
    from app.identity.auth import AuthenticationRejected
    client, _, gateway, _ = auth_api
    calls = password_gateway(monkeypatch, gateway, AuthenticationRejected("invalid"))
    with TestClient(client.app, client=("198.51.100.10", 12345)) as direct:
        response = direct.post("/auth/password", headers={"x-forwarded-for": "203.0.113.66", "x-real-ip": "203.0.113.66", **_signed_proxy_headers("203.0.113.66")}, json={"email": "person@example.com", "password": "test"})
    assert response.status_code == 400
    assert calls[0]["ip_address"] == "198.51.100.10"


def test_verification_is_limited_by_pending_token_across_client_ips(auth_api, monkeypatch):
    from app.identity.auth import AuthenticationRejected
    client, _, gateway, _ = auth_api
    _configure_signed_proxy(client)
    calls = password_gateway(monkeypatch, gateway, AuthenticationRejected("invalid code"))
    path = "/auth/verify-email"
    with TestClient(client.app, client=("127.0.0.1", 12345)) as proxy:
        proxy.cookies.set("document_intelligence_pending_verification", "opaque-pending-token")
        for i in range(5):
            assert proxy.post(path, headers=_signed_proxy_headers(f"198.51.100.{i+1}", path=path), json={"code": "123456"}).status_code == 400
        assert proxy.post(path, headers=_signed_proxy_headers("198.51.100.20", path=path), json={"code": "123456"}).status_code == 429
    assert len(calls) == 5
    assert all("opaque-pending-token" not in key[0] for key in client.app.state.rate_limiter._counts)


def test_registration_never_sets_an_attacker_password_or_creates_session(auth_api, monkeypatch):
    client, factory, gateway, _ = auth_api
    calls = []
    monkeypatch.setattr(gateway, "register_account", lambda **kw: calls.append(kw), raising=False)
    response = client.post("/auth/register", json={"email": "victim@example.com", "password": "attacker-known-password"})
    assert response.json() == {"status": "registration_pending"}
    assert "password" not in calls[0]
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(UserSession)) == 0


def test_password_reset_without_local_identity_needs_no_provider_revocation(auth_api, monkeypatch):
    client, factory, gateway, _ = auth_api
    monkeypatch.setattr(gateway, "confirm_password_reset", lambda **kw: "user_not_local", raising=False)
    monkeypatch.setattr(gateway, "revoke_user_sessions", lambda **kw: pytest.fail("redundant provider revocation"), raising=False)
    response = client.post("/auth/password-reset/confirm", json={"token": "reset-token", "password": "new-long-password"})
    assert response.status_code == 200
    assert response.json() == {"status": "password_reset"}
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(UserSession)) == 0


def test_resend_is_bound_to_authenticated_pending_context_and_throttled(auth_api, monkeypatch):
    from app.identity.auth import PendingEmailVerification
    client, _, gateway, _ = auth_api
    password_gateway(monkeypatch, gateway, PendingEmailVerification(token="pending-secret", verification_id="email_verification_123"))
    calls = []
    monkeypatch.setattr(gateway, "resend_verification", lambda **kw: calls.append(kw), raising=False)
    client.post("/auth/password", json={"email": "person@example.com", "password": "test"})
    context = client.cookies.get("document_intelligence_verification_context")
    assert context
    response = client.post("/auth/verify-email/resend")
    assert response.json() == {"status": "sent"}
    assert calls == [{"verification_id": "email_verification_123"}]
    assert client.post("/auth/verify-email/resend").status_code == 429
    client.cookies.clear()
    client.cookies.set("document_intelligence_pending_verification", "different-token")
    client.cookies.set("document_intelligence_verification_context", context)
    assert client.post("/auth/verify-email/resend").status_code == 400
    assert len(calls) == 1


def test_provider_rate_limit_returns_retry_after(auth_api, monkeypatch):
    from app.identity.auth import AuthenticationRateLimited
    client, _, gateway, _ = auth_api
    calls = password_gateway(monkeypatch, gateway, AuthenticationRateLimited("private"))
    response = client.post("/auth/password", json={"email": "person@example.com", "password": "test"})
    assert response.status_code == 429
    assert response.headers["retry-after"] == "60"
    assert "private" not in response.text
    assert len(calls) == 1



def test_registration_invitation_survives_reset_and_hosted_fallback(auth_api, monkeypatch):
    client, _, gateway, _ = auth_api
    invitation = "/invitations/" + "b" * 43
    monkeypatch.setattr(gateway, "register_account", lambda **kw: None, raising=False)
    monkeypatch.setattr(gateway, "confirm_password_reset", lambda **kw: "user_invited", raising=False)
    registered = client.post("/auth/register", json={"email": "invited@example.com", "return_to": invitation})
    assert registered.json() == {"status": "registration_pending"}
    reset = client.post("/auth/password-reset/confirm", json={"token": "test-reset", "password": "long-password"})
    assert reset.json()["return_to"] == invitation
    hosted = client.get("/auth/login", params={"return_to": reset.json()["return_to"]}, follow_redirects=False)
    assert hosted.status_code == 302
    gateway.identities["invited-after-reset"] = VerifiedIdentity(provider="workos", subject="user_invited", email="invited@example.com")
    state = parse_qs(urlparse(hosted.headers["location"]).query)["state"][0]
    completed = client.get("/auth/callback", params={"code": "invited-after-reset", "state": state}, follow_redirects=False)
    assert completed.headers["location"] == "http://app.example.test" + invitation


def test_production_custom_login_requires_trust_configuration(auth_api, monkeypatch):
    client, _, gateway, _ = auth_api
    client.app.state.settings.environment = "production"
    calls = password_gateway(monkeypatch, gateway, None)
    response = client.post("/auth/password", headers={"origin": "http://app.example.test"}, json={"email": "person@example.com", "password": "test"})
    assert response.status_code == 503
    assert calls == []


class ResendRejectingDelivery:
    """Real ResendInvitationDelivery with the Resend HTTP call rejected like the sandbox sender does."""

    def __init__(self, monkeypatch) -> None:
        from resend.request import Request

        from app.organizations.delivery import ResendInvitationDelivery

        self.real = ResendInvitationDelivery(api_key="re_test_not_a_secret", from_email="Acme <onboarding@resend.dev>")
        monkeypatch.setattr(Request, "make_request", self._reject)

    @staticmethod
    def _reject(request, url):
        self = request
        self._response_status_code = 403
        self._response_headers = {}
        return {
            "statusCode": 403,
            "name": "validation_error",
            "message": "You can only send testing emails to your own email address.",
        }

    def send(self, *, recipient: str, invitation_url: str) -> None:
        self.real.send(recipient=recipient, invitation_url=invitation_url)


def test_delivery_provider_rejection_returns_503_and_leaves_no_invitation(auth_api, monkeypatch) -> None:
    client, factory, gateway, _ = auth_api
    client.app.state.invitation_delivery = ResendRejectingDelivery(monkeypatch)
    callback(client, gateway, code="owner-login", email="owner@example.test", subject="owner")
    organization_id = client.post("/organizations", json={"account_type": "business", "name": "Acme"}).json()["id"]

    response = client.post(
        f"/organizations/{organization_id}/members/invitations",
        json={"email": "invitee@acme.co", "role": "member"},
    )

    assert response.status_code == 503
    assert response.json() == {"detail": "invitation unavailable"}
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(MembershipInvitation)) == 0


def test_owner_role_invitation_is_rejected_as_validation_error(auth_api) -> None:
    client, _, gateway, delivery = auth_api
    callback(client, gateway, code="owner-login", email="owner@example.test", subject="owner")
    organization_id = client.post("/organizations", json={"account_type": "business", "name": "Acme"}).json()["id"]

    response = client.post(
        f"/organizations/{organization_id}/members/invitations",
        json={"email": "invitee@acme.co", "role": "owner"},
    )

    assert response.status_code == 422
    assert delivery.messages == []


def test_delivery_transport_failure_returns_503(auth_api, monkeypatch) -> None:
    import requests
    from resend.request import Request

    from app.organizations.delivery import ResendInvitationDelivery

    def refuse(request, url):
        raise requests.ConnectionError("dns failure")

    client, _, gateway, _ = auth_api
    monkeypatch.setattr(Request, "make_request", refuse)
    client.app.state.invitation_delivery = ResendInvitationDelivery(api_key="re_test_not_a_secret", from_email="a@b.co")
    callback(client, gateway, code="owner-login", email="owner@example.test", subject="owner")
    organization_id = client.post("/organizations", json={"account_type": "business", "name": "Acme"}).json()["id"]

    response = client.post(
        f"/organizations/{organization_id}/members/invitations",
        json={"email": "invitee@acme.co", "role": "member"},
    )

    assert response.status_code == 503


# -- SSO OIDC (ee/auth): o callback real com o gateway OIDC e um IdP fake -------------------------------------------
def _oidc_login(client: TestClient, oidc_gateway, idp, *, code: str = "code-1", **claims) -> tuple[str, "object"]:
    """Faz /auth/login (state + cookie), o IdP devolve um id_token para esse state, e chama /auth/callback."""
    from tests.unit.test_ee_oidc import sign

    login_response = client.get("/auth/login", follow_redirects=False)
    assert login_response.status_code == 302
    query = parse_qs(urlparse(login_response.headers["location"]).query)
    url_state = query["state"][0]
    state = client.cookies.get("document_intelligence_login_state")  # o segredo R, só no cookie
    assert state and state != url_state and url_state == oidc_gateway.login_state(state)
    assert query["code_challenge_method"] == ["S256"] and query["nonce"] == [oidc_gateway.nonce(state)]
    now = int(datetime.now(UTC).timestamp())
    base = {"iss": "https://idp.example.com", "aud": "client-1", "sub": "sub-1", "email": "ana@example.com",
            "email_verified": True, "nonce": oidc_gateway.nonce(state), "iat": now, "exp": now + 300}
    idp.id_token = sign({**base, **claims})
    return state, client.get(f"/auth/callback?code={code}&state={url_state}", follow_redirects=False)


@pytest.fixture()
def oidc_api(auth_api):
    from tests.unit.test_ee_oidc import Idp, make_gateway

    client, factory, _, delivery = auth_api
    idp = Idp()
    gateway = make_gateway(idp, factory)
    client.app.state.auth_gateway = gateway
    return client, factory, gateway, idp, delivery


def _invite(factory, email: str) -> None:
    from tests.unit.test_ee_oidc import add_invitation

    add_invitation(factory, email)


def test_oidc_callback_signs_in_an_invited_user_and_spends_the_state_cookie(oidc_api) -> None:
    client, factory, gateway, idp, _ = oidc_api
    _invite(factory, "ana@example.com")
    state, response = _oidc_login(client, gateway, idp)
    assert response.status_code == 302 and response.headers["location"].endswith("/login")
    assert client.cookies.get("document_intelligence_session")
    assert client.cookies.get("document_intelligence_login_state") is None  # cookie de uso único apagado no callback
    assert idp.token_requests[0]["code_verifier"] == gateway.code_verifier(state)
    with factory() as session:
        user = session.scalar(select(User).where(User.email == "ana@example.com"))
        identity = session.scalar(select(AuthIdentity))
        assert identity.provider == "oidc" and identity.provider_subject == "sub-1" and identity.user_id == user.id
    # o state já gasto não vale de novo (replay do callback)
    replay = client.get(f"/auth/callback?code=code-2&state={gateway.login_state(state)}", follow_redirects=False)
    assert replay.headers["location"].endswith("/login?auth_error=state")
    assert len(idp.token_requests) == 1


def test_oidc_callback_links_the_invited_existing_user_instead_of_duplicating(oidc_api) -> None:
    client, factory, gateway, idp, _ = oidc_api
    with factory.begin() as session:
        existing = User(email="ana@example.com")
        session.add(existing)
        session.flush()
        existing_id = existing.id
    _invite(factory, "ana@example.com")
    _, response = _oidc_login(client, gateway, idp)
    assert response.status_code == 302 and client.cookies.get("document_intelligence_session")
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(User).where(User.email == "ana@example.com")) == 1
        assert session.scalar(select(AuthIdentity.user_id)) == existing_id
        me = session.scalar(select(UserSession.user_id))
        assert me == existing_id


def test_oidc_callback_rejects_a_user_without_invitation_and_leaves_no_user(oidc_api) -> None:
    client, factory, gateway, idp, _ = oidc_api
    _, response = _oidc_login(client, gateway, idp)
    assert response.headers["location"].endswith("/login?auth_error=rejected")
    assert client.cookies.get("document_intelligence_session") is None
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(User)) == 0
        assert session.scalar(select(func.count()).select_from(AuthIdentity)) == 0
        assert session.scalar(select(func.count()).select_from(UserSession)) == 0


def test_oidc_callback_with_a_forged_token_is_rejected_without_session(oidc_api) -> None:
    client, factory, gateway, idp, _ = oidc_api
    _invite(factory, "ana@example.com")
    _, response = _oidc_login(client, gateway, idp, nonce="not-the-derived-nonce")
    assert response.headers["location"].endswith("/login?auth_error=rejected")
    assert client.cookies.get("document_intelligence_session") is None


def test_oidc_password_routes_are_not_supported(oidc_api) -> None:
    client, _, _, _, _ = oidc_api
    response = client.post("/auth/password", json={"email": "ana@example.com", "password": "correct horse battery"})
    assert response.status_code == 503


def test_callback_passes_state_only_to_gateways_that_use_it(auth_api) -> None:
    client, _, gateway, _ = auth_api
    callback(client, gateway, code="plain", email="p@example.test", subject="p")
    assert gateway.states == [None]


def test_oidc_code_injection_with_the_state_from_the_url_as_cookie_is_refused(oidc_api) -> None:
    """RFC 9700 §2.1.1: quem só viu code+state na URL não resgata o code com um cookie forjado."""
    client, factory, _, idp, _ = oidc_api
    _invite(factory, "ana@example.com")
    login = client.get("/auth/login", follow_redirects=False)
    url_state = parse_qs(urlparse(login.headers["location"]).query)["state"][0]  # o que vaza (log, histórico, referer)
    attacker = TestClient(client.app, cookies={"document_intelligence_login_state": url_state})
    response = attacker.get(f"/auth/callback?code=code-da-vitima&state={url_state}", follow_redirects=False)
    assert response.headers["location"].endswith("/login?auth_error=state")
    assert attacker.cookies.get("document_intelligence_session") is None
    assert idp.token_requests == []  # o code da vítima nem chegou ao IdP
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(UserSession)) == 0


def test_oidc_gateway_receives_the_cookie_secret_not_the_url_state(oidc_api) -> None:
    client, factory, gateway, idp, _ = oidc_api
    _invite(factory, "ana@example.com")
    secret, _ = _oidc_login(client, gateway, idp)
    assert idp.token_requests[0]["code_verifier"] == gateway.code_verifier(secret) != gateway.code_verifier(gateway.login_state(secret))


@contextlib.contextmanager
def _auth_log_messages():
    """O logger `document_intelligence` não propaga (caplog não vê): pendura um handler no logger de auth."""
    import logging

    messages: list[str] = []
    handler = logging.Handler()
    handler.emit = lambda record: messages.append(record.getMessage())  # type: ignore[method-assign]
    logger = logging.getLogger("document_intelligence.auth")
    logger.addHandler(handler)
    try:
        yield messages
    finally:
        logger.removeHandler(handler)


class _UnavailableGateway(FakeAuthGateway):
    def authorization_url(self, *, state: str, screen_hint: str | None = None, max_age: int | None = None) -> str:
        raise AuthenticationUnavailable("license expired or IdP down")


def test_login_unavailable_redirects_the_browser_to_login_with_a_reason_never_json(auth_api) -> None:
    client, _, _, _ = auth_api
    client.app.state.auth_gateway = _UnavailableGateway()
    response = client.get("/auth/login", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "http://app.example.test/login?auth_error=unavailable"
    assert "authentication unavailable" not in response.text
    assert client.cookies.get("document_intelligence_login_state") is None  # nada de state pendurado


def test_oidc_login_with_an_expired_license_redirects_with_unavailable(oidc_api) -> None:
    client, factory, _, idp, _ = oidc_api
    from tests.unit.test_ee_oidc import make_gateway

    client.app.state.auth_gateway = make_gateway(idp, factory, edition_check=lambda: False)
    with _auth_log_messages() as messages:
        response = client.get("/auth/login", follow_redirects=False)
    assert response.status_code == 302 and response.headers["location"].endswith("/login?auth_error=unavailable")
    # causa fixa (sem segredo) na mensagem, que é o que o JsonFormatter serializa
    assert "auth login unavailable: SSO requires a valid enterprise license with the `sso` feature" in messages


def test_oidc_callback_logs_the_cause_of_unavailable(oidc_api) -> None:
    client, factory, gateway, idp, _ = oidc_api
    _invite(factory, "ana@example.com")
    idp.token_status = 503
    with _auth_log_messages() as messages:
        _, response = _oidc_login(client, gateway, idp)
    assert response.headers["location"].endswith("/login?auth_error=unavailable")
    assert "auth callback exchange unavailable: identity provider is unavailable" in messages
