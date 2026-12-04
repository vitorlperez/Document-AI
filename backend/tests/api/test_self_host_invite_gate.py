"""ADR-0024 M1: in self_host nothing creates an Organization/Membership outside the invitation gate."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.core.scoping import OrganizationScope
from app.identity.models import User
from app.organizations.models import (
    Membership,
    MembershipInvitation,
    MembershipRole,
    Organization,
    PlatformStaff,
)
from app.organizations.service import OrganizationService
from tests.api.test_self_host_bootstrap import ADMIN, SELF_HOST, _client, _signup

GUEST = "guest@example.com"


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


def _org_with_invitation(factory, address):
    """Admin-owned org + a pending invitation for ``address``; returns (organization_id, invitation_id)."""
    with factory.begin() as session:
        owner = session.scalar(select(PlatformStaff.user_id))
        organization, _, _ = OrganizationService(session).create_organization(name="Acme", owner_email=ADMIN, owner_user_id=owner)
        invitation = MembershipInvitation(
            organization_id=organization.id, email=address, role=MembershipRole.MEMBER, token_hash=f"{address:<64}"[:64],
            invited_by_user_id=owner, expires_at=datetime.now(UTC) + timedelta(days=1))
        session.add(invitation)
        session.flush()
        return organization.id, invitation.id


def _guest_session(client, email):
    guest = TestClient(client.app)
    _signup(guest, email, GUEST)
    assert guest.get("/me").status_code == 200
    return guest


def _orgs(factory):
    with factory() as session:
        return session.scalar(select(func.count()).select_from(Organization)), session.scalar(select(func.count()).select_from(Membership))


def test_account_without_membership_cannot_create_an_organization(self_host):
    client, factory, email = self_host
    _signup(client, email, ADMIN)
    _org_with_invitation(factory, GUEST)
    guest = _guest_session(client, email)
    before = _orgs(factory)
    response = guest.post("/organizations", json={"name": "Backdoor", "account_type": "personal"})
    assert response.status_code == 403
    assert _orgs(factory) == before


def test_platform_admin_can_still_create_an_organization(self_host):
    client, _, email = self_host
    _signup(client, email, ADMIN)
    assert client.post("/organizations", json={"name": "Admin org", "account_type": "business"}).status_code == 201


def test_service_refuses_creating_org_and_membership_for_outsiders(self_host):
    client, factory, email = self_host
    _signup(client, email, ADMIN)
    organization_id, _ = _org_with_invitation(factory, GUEST)
    with factory.begin() as session:
        outsider = User(email="outsider@example.com")
        session.add(outsider)
        session.flush()
        service = OrganizationService(session)
        settings = client.app.state.settings
        with pytest.raises(PermissionError):
            service.create_organization(name="X", owner_email=outsider.email, owner_user_id=outsider.id, account_type="personal", settings=settings)
        with pytest.raises(PermissionError):
            service.add_membership(scope=OrganizationScope(organization_id), user_id=outsider.id, role=MembershipRole.MEMBER, settings=settings)


def test_revoking_an_invitation_kills_the_session_of_the_account_without_membership(self_host):
    client, factory, email = self_host
    _signup(client, email, ADMIN)
    organization_id, invitation_id = _org_with_invitation(factory, GUEST)
    guest = _guest_session(client, email)
    revoked = client.post(f"/organizations/{organization_id}/members/invitations/{invitation_id}/revoke")
    assert revoked.status_code == 204
    assert guest.get("/me").status_code == 401


def test_revoking_does_not_touch_sessions_of_accounts_with_membership(self_host):
    client, factory, email = self_host
    _signup(client, email, ADMIN)
    organization_id, invitation_id = _org_with_invitation(factory, ADMIN)  # the admin has membership + staff
    assert client.post(f"/organizations/{organization_id}/members/invitations/{invitation_id}/revoke").status_code == 204
    assert client.get("/me").status_code == 200


def test_cloud_mode_is_unchanged_for_org_creation_and_revocation(cloud):
    client, factory, email = cloud
    _signup(client, email, ADMIN)
    stranger = TestClient(client.app)
    _signup(stranger, email, GUEST)
    assert stranger.post("/organizations", json={"name": "Mine", "account_type": "personal"}).status_code == 201
    # cloud: a revoked invitation never touches sessions
    with factory.begin() as session:
        owner = session.scalar(select(User.id).where(User.email == ADMIN))
        organization, _, _ = OrganizationService(session).create_organization(name="Acme", owner_email=ADMIN, owner_user_id=owner)
        invitation = MembershipInvitation(
            organization_id=organization.id, email="other@example.com", role=MembershipRole.MEMBER, token_hash="o" * 64,
            invited_by_user_id=owner, expires_at=datetime.now(UTC) + timedelta(days=1))
        session.add(invitation)
        session.flush()
        ids = (organization.id, invitation.id)
    other = TestClient(client.app)
    _signup(other, email, "other@example.com")
    assert client.post(f"/organizations/{ids[0]}/members/invitations/{ids[1]}/revoke").status_code == 204
    assert other.get("/me").status_code == 200
