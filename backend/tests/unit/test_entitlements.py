"""Catalog + resolver: precedence comp > subscription > trial > legacy > expired, evaluated at read time."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.audit_usage.service import active_document_limit, monthly_limits
from app.core.config import Settings
from app.core.models import Base
from app.entitlements.catalog import SELLABLE_PLANS, plan_for, seat_price_cents
from app.entitlements.resolver import (
    entitlements_for,
    resolve_entitlement,
    validate_limits_override,
)
from app.identity.models import User
from app.organizations.models import (
    Membership,
    MembershipInvitation,
    MembershipRole,
    Organization,
    OrganizationComp,
    Subscription,
)

SETTINGS = Settings(database_url="postgresql+psycopg://u:p@localhost/db")
NOW = datetime(2026, 10, 23, 12, 0, tzinfo=UTC)


@pytest.fixture()
def session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, expire_on_commit=False)() as db:
        yield db
    engine.dispose()


def make_org(session: Session, **fields) -> Organization:
    org = Organization(name="Acme", **fields)
    session.add(org)
    session.flush()
    return org


def make_user(session: Session) -> User:
    user = User(email="admin@example.test")
    session.add(user)
    session.flush()
    return user


def sub(org: Organization, **fields) -> Subscription:
    values = {
        "organization_id": org.id, "provider": "fake", "external_subscription_id": "sub_1",
        "plan_key": "business_team", "status": "active", "seats": 8,
    }
    return Subscription(**(values | fields))


def test_legacy_equals_settings_and_is_unrestricted(session) -> None:
    org = make_org(session)  # model defaults == what the migration gives existing rows
    ent = resolve_entitlement(session, org, NOW, SETTINGS)
    assert (ent.source, ent.plan_key, ent.read_only, ent.account_type) == ("legacy", "legacy", False, "business")
    assert ent.can_have_members and ent.max_members is None and ent.max_spaces is None
    assert ent.monthly_limits() == monthly_limits(SETTINGS)
    assert ent.active_documents == active_document_limit(SETTINGS) == 3_000


def test_catalog_matches_the_owner_decisions() -> None:
    team, scale = plan_for("business_team", SETTINGS), plan_for("business_scale", SETTINGS)
    assert (team.price_month_cents, team.included_seats, team.extra_seat_month_cents, team.max_seats) == (29900, 5, 4900, 15)
    assert (scale.price_month_cents, scale.included_seats, scale.extra_seat_month_cents, scale.max_seats) == (89900, 20, 3900, 100)
    assert plan_for("personal_basic", SETTINGS).price_month_cents == 3900
    assert plan_for("personal_pro", SETTINGS).price_month_cents == 9900
    assert plan_for("business_team", SETTINGS).price_year_cents == 299000
    assert seat_price_cents(team, 8, "month") == 29900 + 3 * 4900
    assert not any(plan_for(key, SETTINGS).can_have_members for key in ("personal_basic", "personal_pro"))
    assert set(SELLABLE_PLANS) == {"personal_basic", "personal_pro", "business_team", "business_scale"}


def test_trial_is_local_and_expires_into_read_only(session) -> None:
    org = make_org(session, account_type="personal", plan_key="personal_trial", entitlement_source="trial",
                   trial_started_at=NOW - timedelta(days=1), trial_ends_at=NOW + timedelta(days=13))
    live = resolve_entitlement(session, org, NOW, SETTINGS)
    assert (live.source, live.plan_key, live.read_only, live.can_have_members) == ("trial", "personal_trial", False, False)
    expired = resolve_entitlement(session, org, NOW + timedelta(days=14), SETTINGS)
    assert (expired.source, expired.plan_key, expired.read_only) == ("expired", "expired", True)


def test_precedence_comp_over_subscription_over_trial_over_legacy(session) -> None:
    admin = make_user(session)
    org = make_org(session, trial_started_at=NOW - timedelta(days=1), trial_ends_at=NOW + timedelta(days=5))
    assert resolve_entitlement(session, org, NOW, SETTINGS).source == "trial"  # trial beats legacy
    session.add(sub(org))
    session.flush()
    ent = resolve_entitlement(session, org, NOW, SETTINGS)
    assert (ent.source, ent.plan_key, ent.max_members) == ("subscription", "business_team", 8)  # seats = quantity bought
    session.add(OrganizationComp(organization_id=org.id, plan_key="business_scale", reason="pilot",
                                 granted_by_user_id=admin.id, expires_at=NOW + timedelta(days=30)))
    session.flush()
    comp = resolve_entitlement(session, org, NOW, SETTINGS)
    assert (comp.source, comp.plan_key, comp.max_members) == ("comp", "business_scale", 20)
    after_comp = resolve_entitlement(session, org, NOW + timedelta(days=31), SETTINGS)
    assert after_comp.source == "subscription"  # a comp expires by time alone, no job involved


def test_seats_are_clamped_to_the_plan_range(session) -> None:
    org = make_org(session)
    session.add(sub(org, seats=99))
    session.flush()
    assert resolve_entitlement(session, org, NOW, SETTINGS).max_members == 15
    other = make_org(session)
    session.add(sub(other, external_subscription_id="sub_2", seats=1))
    session.flush()
    assert resolve_entitlement(session, other, NOW, SETTINGS).max_members == 5  # never below the included seats


@pytest.mark.parametrize(("fields", "expected_source", "read_only"), [
    ({"status": "past_due", "past_due_since": NOW - timedelta(days=3)}, "subscription", False),
    ({"status": "past_due", "past_due_since": NOW - timedelta(days=8)}, "subscription", True),
    ({"status": "unpaid"}, "subscription", True),
    ({"status": "paused"}, "subscription", True),
    ({"status": "canceled"}, "expired", True),
    ({"status": "incomplete"}, "expired", True),
    ({"status": "active", "cancel_at_period_end": True, "current_period_end": NOW - timedelta(days=1)}, "expired", True),
    ({"status": "active", "cancel_at_period_end": True, "current_period_end": NOW + timedelta(days=1)}, "subscription", False),
])
def test_subscription_status_to_access(session, fields, expected_source, read_only) -> None:
    org = make_org(session, entitlement_source="subscription")  # legacy marker already cleared by a purchase
    session.add(sub(org, **fields))
    session.flush()
    ent = resolve_entitlement(session, org, NOW, SETTINGS)
    assert (ent.source, ent.read_only) == (expected_source, read_only)


def test_legacy_marker_survives_a_comp_and_comes_back(session) -> None:
    admin = make_user(session)
    org = make_org(session)
    session.add(OrganizationComp(organization_id=org.id, plan_key="business_team", reason="x",
                                 granted_by_user_id=admin.id, expires_at=NOW + timedelta(days=1)))
    session.flush()
    assert resolve_entitlement(session, org, NOW, SETTINGS).source == "comp"
    assert resolve_entitlement(session, org, NOW + timedelta(days=2), SETTINGS).source == "legacy"


def test_comp_of_the_wrong_account_type_is_ignored(session) -> None:
    admin = make_user(session)
    org = make_org(session, account_type="personal", plan_key="personal_trial", entitlement_source="trial",
                   trial_ends_at=NOW + timedelta(days=3))
    session.add(OrganizationComp(organization_id=org.id, plan_key="business_team", reason="x", granted_by_user_id=admin.id))
    session.flush()
    assert resolve_entitlement(session, org, NOW, SETTINGS).source == "trial"


def test_limits_override_is_validated_and_unlimited_is_explicit() -> None:
    assert validate_limits_override({"max_members": "unlimited", "mcp_enabled": True}) == {
        "max_members": None, "mcp_enabled": True}
    # keys of the removed automations/webhooks features (old comps) are ignored, not rejected
    assert validate_limits_override({"max_members": 3, "max_automations": 50, "webhooks_enabled": True}) == {"max_members": 3}
    for bad in ({"price": 1}, {"max_members": -1}, {"max_members": "lots"}, {"mcp_enabled": "yes"}):
        with pytest.raises(ValueError):
            validate_limits_override(bad)


def test_override_applies_only_to_a_comp(session) -> None:
    admin = make_user(session)
    org = make_org(session)
    session.add(OrganizationComp(organization_id=org.id, plan_key="business_team", reason="negotiated",
                                 granted_by_user_id=admin.id, limits_override={"max_members": 40, "monthly_questions": None}))
    session.flush()
    ent = resolve_entitlement(session, org, NOW, SETTINGS)
    assert (ent.max_members, ent.monthly_questions, ent.active_documents) == (40, None, 3_000)


def test_entitlements_are_cached_per_session_and_invalidated(session) -> None:
    org = make_org(session)
    first = entitlements_for(session, org.id, SETTINGS)
    assert entitlements_for(session, org.id, SETTINGS) is first
    from app.entitlements.resolver import invalidate

    invalidate(session, org.id)
    assert entitlements_for(session, org.id, SETTINGS) is not first


def test_unknown_organization_behaves_as_before_the_feature(session) -> None:
    from uuid import uuid4

    ent = entitlements_for(session, uuid4(), SETTINGS)
    assert ent.source == "legacy" and not ent.read_only


# --- T7: deployment_mode=self_host is the community edition (ADR-0024); cloud is untouched ---------------------------

SELF_HOST = Settings(database_url="postgresql+psycopg://u:p@localhost/db", deployment_mode="self_host",
                     auth_provider="local", bootstrap_admin_email="root@example.test")


def _invite(org: Organization, inviter: User, n: int) -> MembershipInvitation:
    return MembershipInvitation(
        organization_id=org.id, email=f"guest{n}@example.test", role=MembershipRole.MEMBER, token_hash=f"{n:064d}",
        invited_by_user_id=inviter.id, expires_at=datetime.now(UTC) + timedelta(days=7))


def test_self_host_org_created_long_ago_is_never_read_only(session) -> None:
    org = make_org(session, account_type="personal", plan_key="personal_trial", entitlement_source="trial",
                   trial_started_at=NOW - timedelta(days=30), trial_ends_at=NOW - timedelta(days=16))
    ent = resolve_entitlement(session, org, NOW, SELF_HOST)
    assert (ent.source, ent.plan_key, ent.read_only) == ("community", "community", False)
    # same row on cloud is still the expired, read-only org
    cloud = resolve_entitlement(session, org, NOW, SETTINGS)
    assert (cloud.source, cloud.read_only) == ("expired", True)


def test_self_host_community_shape(session) -> None:
    ent = resolve_entitlement(session, make_org(session, account_type="personal"), NOW, SELF_HOST)
    assert ent.can_have_members and ent.max_members is None and ent.max_spaces is None
    assert ent.sso_enabled is False and ent.audit_panel_enabled is False
    assert not ent.provider_allowed("sharepoint")
    assert ent.provider_allowed("google_drive") and ent.provider_allowed("notion")
    plan = plan_for("community", SELF_HOST)
    assert (plan.sellable, plan.read_only, plan.max_seats) == (False, False, None)
    assert "community" not in SELLABLE_PLANS


@pytest.mark.parametrize("fields", [
    {"entitlement_source": "legacy"},
    {"entitlement_source": "trial", "trial_ends_at": NOW + timedelta(days=3)},
    {"entitlement_source": "expired", "plan_key": "expired"},
])
def test_self_host_ignores_comp_subscription_trial_and_legacy(session, fields) -> None:
    admin = make_user(session)
    org = make_org(session, **fields)
    session.add(sub(org, status="unpaid"))
    session.add(OrganizationComp(organization_id=org.id, plan_key="business_team", reason="x",
                                 granted_by_user_id=admin.id, limits_override={"max_members": 3}))
    session.flush()
    ent = resolve_entitlement(session, org, NOW, SELF_HOST)
    assert (ent.source, ent.read_only, ent.max_members, ent.sso_enabled) == ("community", False, None, False)


def test_self_host_project_and_legacy_override_respect_community(session) -> None:
    from app.entitlements.resolver import project

    org = make_org(session)  # legacy marker: project() never clears it without a subscription
    ent = project(session, org, SELF_HOST)
    assert (ent.source, ent.plan_key, ent.read_only) == ("community", "community", False)
    assert org.entitlement_source == "legacy"  # marker kept, resolved value still community
    assert entitlements_for(session, org.id, SELF_HOST).source == "community"
    fresh = make_org(session, plan_key="expired", entitlement_source="expired")
    project(session, fresh, SELF_HOST)
    assert (fresh.plan_key, fresh.entitlement_source) == ("community", "community")


def test_self_host_invites_beyond_cloud_seat_limit_do_not_hit_seat_limit(session) -> None:
    from app.entitlements.errors import EntitlementError
    from app.entitlements.service import require_can_invite, require_seat_available

    inviter = make_user(session)
    # same shape that the cloud blocks (business_team, seats=5, more than 5 invites)
    cloud = make_org(session, account_type="business", plan_key="business_team", entitlement_source="subscription")
    selfhost = make_org(session, account_type="business", plan_key="business_team", entitlement_source="subscription")
    for offset, org in ((0, cloud), (100, selfhost)):  # token_hash is unique across orgs
        session.add(sub(org, seats=5, external_subscription_id=f"sub_{offset}"))
        for n in range(8):
            session.add(_invite(org, inviter, offset + n))
    session.flush()
    entitlements_for(session, cloud.id, SETTINGS)  # per-session cache: guards read it back without global settings
    entitlements_for(session, selfhost.id, SELF_HOST)
    with pytest.raises(EntitlementError) as error:
        require_can_invite(session, cloud.id)
    assert error.value.code == "seat_limit"
    assert require_can_invite(session, selfhost.id).source == "community"
    assert require_seat_available(session, selfhost.id).source == "community"


def test_community_has_no_upgrade_target() -> None:
    from app.entitlements.catalog import default_upgrade_target

    assert default_upgrade_target("community", "personal") is None
    assert default_upgrade_target("community", "business") is None


def test_cloud_seat_limit_is_unchanged(session) -> None:
    from app.entitlements.errors import EntitlementError
    from app.entitlements.service import require_can_invite

    inviter = make_user(session)
    org = make_org(session, account_type="business", plan_key="business_team", entitlement_source="subscription")
    session.add(sub(org, seats=5))
    for n in range(5):
        session.add(_invite(org, inviter, n))
    session.flush()
    entitlements_for(session, org.id, SETTINGS)
    with pytest.raises(EntitlementError) as error:
        require_can_invite(session, org.id)
    assert (error.value.code, error.value.limit) == ("seat_limit", 5)


def test_self_host_start_trial_writes_nothing(session) -> None:
    from app.entitlements.service import start_trial

    user = make_user(session)
    org = make_org(session, account_type="personal", plan_key="community", entitlement_source="community")
    start_trial(session, org, user.id, SELF_HOST, NOW)
    assert (org.trial_started_at, org.trial_ends_at) == (None, None)
    assert (org.plan_key, org.entitlement_source) == ("community", "community")
    assert org.created_by_user_id is None  # a pure no-op, nothing recorded


@pytest.mark.trial_rules
def test_self_host_second_org_is_not_expired(session) -> None:
    from app.entitlements.service import start_trial

    user = make_user(session)
    first, second = make_org(session, account_type="personal"), make_org(session, account_type="personal")
    for org in (first, second):
        start_trial(session, org, user.id, SELF_HOST, NOW)
    assert resolve_entitlement(session, second, NOW, SELF_HOST).read_only is False


@pytest.mark.trial_rules
def test_cloud_start_trial_is_fourteen_days_then_expired_for_a_second_org(session) -> None:
    from app.entitlements.service import start_trial

    user = make_user(session)
    first = make_org(session, account_type="personal")
    start_trial(session, first, user.id, SETTINGS, NOW)
    assert first.trial_ends_at - first.trial_started_at == timedelta(days=14)
    assert (first.plan_key, first.entitlement_source) == ("personal_trial", "trial")
    second = make_org(session, account_type="personal")
    start_trial(session, second, user.id, SETTINGS, NOW)
    assert (second.plan_key, second.entitlement_source, second.trial_ends_at) == ("expired", "expired", None)
    assert resolve_entitlement(session, second, NOW, SETTINGS).read_only is True


def test_self_host_upgrade_to_business_works_with_unlimited_ceiling(session) -> None:
    from app.entitlements.service import upgrade_to_business

    user = make_user(session)
    org = make_org(session, account_type="personal", plan_key="personal_trial", entitlement_source="trial")
    done = upgrade_to_business(session, organization_id=org.id, actor_user_id=user.id, name=" Acme ",
                               plan_key="business_team", seats=15, interval="month", provider=None, settings=SELF_HOST)
    assert (done.account_type, done.name, done.plan_key) == ("business", "Acme", "community")
    ent = entitlements_for(session, org.id, SELF_HOST)
    assert ent.max_members is None and not ent.read_only


# --- T11: licença válida em self_host => plano enterprise com teto de usuários ativos ---------------------------------

from tests.license_helpers import license_key as _license_key
from tests.license_helpers import sign_token

license_key = _license_key  # fixture reexportada pelo nome (um import direto geraria F811 nos parâmetros)


def _ent_settings(token: str | None) -> Settings:
    from pydantic import SecretStr

    return Settings(database_url="postgresql+psycopg://u:p@localhost/db", deployment_mode="self_host",
                    auth_provider="local", bootstrap_admin_email="root@example.test",
                    enterprise_license=SecretStr(token) if token else None)


def test_license_valid_self_host_resolves_enterprise_plan(session, license_key) -> None:
    org = make_org(session)
    ent = resolve_entitlement(session, org, None, _ent_settings(
        sign_token(license_key, max_active_users=7, features=("sso", "audit_panel"))))
    assert (ent.plan_key, ent.source, ent.read_only) == ("enterprise", "enterprise", False)
    assert ent.max_active_users == 7 and ent.max_members is None
    assert ent.sso_enabled and ent.audit_panel_enabled


def test_license_features_drive_flags(session, license_key) -> None:
    org = make_org(session)
    ent = resolve_entitlement(session, org, None, _ent_settings(sign_token(license_key, features=())))
    assert (ent.plan_key, ent.sso_enabled, ent.audit_panel_enabled) == ("enterprise", False, False)


def test_license_grace_10_days_is_enterprise_and_31_is_community(session, license_key) -> None:
    org = make_org(session)
    grace = resolve_entitlement(session, org, None, _ent_settings(sign_token(license_key, expires_in_days=-10)))
    assert (grace.plan_key, grace.max_active_users) == ("enterprise", 2)
    over = resolve_entitlement(session, org, None, _ent_settings(sign_token(license_key, expires_in_days=-31)))
    assert (over.plan_key, over.source, over.max_active_users, over.read_only) == ("community", "community", None, False)
    assert not over.sso_enabled and not over.audit_panel_enabled


def test_invalid_license_is_community(session, license_key) -> None:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    org = make_org(session)
    head, payload, sig = sign_token(license_key).split(".")
    for token in (f"{head}.{payload[:-2]}AA.{sig}", sign_token(Ed25519PrivateKey.generate()), "garbage", None):
        ent = resolve_entitlement(session, org, None, _ent_settings(token))
        assert (ent.plan_key, ent.max_active_users) == ("community", None)


def test_cloud_ignores_license(session, license_key) -> None:
    from pydantic import SecretStr

    org = make_org(session, account_type="personal", plan_key="personal_trial", entitlement_source="trial",
                   trial_started_at=NOW - timedelta(days=30), trial_ends_at=NOW - timedelta(days=16))
    cloud = Settings(database_url="postgresql+psycopg://u:p@localhost/db",
                     enterprise_license=SecretStr(sign_token(license_key)))
    ent = resolve_entitlement(session, org, NOW, cloud)
    assert (ent.source, ent.read_only, ent.max_active_users) == ("expired", True, None)


def test_community_self_host_without_license_has_no_cap(session) -> None:
    ent = resolve_entitlement(session, make_org(session), None, SELF_HOST)
    assert (ent.plan_key, ent.max_active_users) == ("community", None)


# --- T11: teto de usuários ativos da instância (conta usuários distintos em todas as organizações) --------------------
def _member(session: Session, org: Organization, email: str, *, active: bool = True) -> User:
    user = session.scalar(select(User).where(User.email == email)) or User(email=email)
    session.add(user)
    session.flush()
    session.add(Membership(organization_id=org.id, user_id=user.id, role=MembershipRole.MEMBER, is_active=active))
    session.flush()
    return user


def _pending(org: Organization, inviter: User, email: str, tag: str) -> MembershipInvitation:
    return MembershipInvitation(
        organization_id=org.id, email=email, role=MembershipRole.MEMBER, token_hash=f"{tag:0>64}",
        invited_by_user_id=inviter.id, expires_at=datetime.now(UTC) + timedelta(days=7))


def _capped(session: Session, license_key, cap: int, *orgs: Organization) -> Settings:
    settings = _ent_settings(sign_token(license_key, max_active_users=cap))
    for org in orgs:
        entitlements_for(session, org.id, settings)  # os guards leem o cache da sessão
    return settings


def test_active_user_count_is_distinct_users_across_orgs_ignoring_inactive(session) -> None:
    from app.entitlements.service import active_user_count

    a, b = make_org(session), make_org(session)
    _member(session, a, "x@example.test")
    _member(session, b, "x@example.test")  # mesma pessoa em duas orgs = 1 assento
    _member(session, b, "y@example.test")
    _member(session, a, "gone@example.test", active=False)
    assert active_user_count(session) == 2


def test_invite_over_license_cap_is_402_license_seat_limit_and_members_stay(session, license_key) -> None:
    from app.entitlements.errors import EntitlementError
    from app.entitlements.service import require_can_invite

    org = make_org(session)
    _member(session, org, "a@example.test")
    _member(session, org, "b@example.test")
    _capped(session, license_key, 2, org)
    with pytest.raises(EntitlementError) as error:
        require_can_invite(session, org.id, except_email="new@example.test")
    assert (error.value.status_code, error.value.code, error.value.limit, error.value.used) == (402, "license_seat_limit", 2, 2)
    assert active_user_count_is(session, 2)  # o teto nunca desativa ninguém


def active_user_count_is(session, expected: int) -> bool:
    from app.entitlements.service import active_user_count

    return active_user_count(session) == expected


def test_license_cap_counts_across_organizations(session, license_key) -> None:
    from app.entitlements.errors import EntitlementError
    from app.entitlements.service import require_can_invite

    a, b = make_org(session), make_org(session)
    _member(session, a, "a@example.test")
    _member(session, b, "b@example.test")
    _capped(session, license_key, 2, a, b)
    with pytest.raises(EntitlementError) as error:
        require_can_invite(session, b.id, except_email="new@example.test")
    assert error.value.code == "license_seat_limit"


def test_invite_counts_pending_invitations_across_orgs_once_per_email(session, license_key) -> None:
    from app.entitlements.errors import EntitlementError
    from app.entitlements.service import require_can_invite

    a, b = make_org(session), make_org(session)
    owner = _member(session, a, "owner@example.test")
    session.add_all([_pending(a, owner, "g1@example.test", "a1"), _pending(b, owner, "g1@example.test", "b1")])
    session.flush()  # mesmo e-mail pendente em duas orgs = 1
    _capped(session, license_key, 3, a, b)
    assert require_can_invite(session, b.id, except_email="other@example.test")  # 1 ativo + 1 pendente < 3
    session.add(_pending(b, owner, "g2@example.test", "b2"))
    session.flush()
    with pytest.raises(EntitlementError) as error:
        require_can_invite(session, b.id, except_email="other@example.test")  # 1 + 2 pendentes = 3
    assert (error.value.code, error.value.used) == ("license_seat_limit", 3)


def test_invite_of_someone_already_active_does_not_need_a_seat(session, license_key) -> None:
    from app.entitlements.service import require_can_invite

    a, b = make_org(session), make_org(session)
    _member(session, a, "a@example.test")
    _member(session, a, "b@example.test")
    _capped(session, license_key, 2, a, b)
    assert require_can_invite(session, b.id, except_email="a@example.test")


def test_accept_over_cap_is_402_but_an_already_active_user_does_not_consume_a_seat(session, license_key) -> None:
    from app.entitlements.errors import EntitlementError
    from app.entitlements.service import require_seat_available

    a, b = make_org(session), make_org(session)
    already = _member(session, a, "a@example.test")
    stranger = User(email="new@example.test")
    session.add(stranger)
    _member(session, a, "b@example.test")
    session.flush()
    _capped(session, license_key, 2, a, b)
    assert require_seat_available(session, b.id, user_id=already.id)
    with pytest.raises(EntitlementError) as error:
        require_seat_available(session, b.id, user_id=stranger.id)
    assert (error.value.code, error.value.limit, error.value.used) == ("license_seat_limit", 2, 2)


def test_below_cap_and_community_have_no_instance_limit(session, license_key) -> None:
    from app.entitlements.service import require_can_invite

    org = make_org(session)
    _member(session, org, "a@example.test")
    _capped(session, license_key, 2, org)
    assert require_can_invite(session, org.id, except_email="n@example.test").plan_key == "enterprise"
    community = make_org(session)
    for n in range(5):
        _member(session, community, f"c{n}@example.test")
    entitlements_for(session, community.id, SELF_HOST)
    assert require_can_invite(session, community.id, except_email="n@example.test").plan_key == "community"


def test_expired_license_over_grace_drops_the_cap_and_never_read_only(session, license_key) -> None:
    from app.entitlements.service import require_can_invite

    org = make_org(session)
    for n in range(3):
        _member(session, org, f"m{n}@example.test")
    settings = _ent_settings(sign_token(license_key, max_active_users=2, expires_in_days=-31))
    entitlements_for(session, org.id, settings)
    ent = require_can_invite(session, org.id, except_email="n@example.test")
    assert (ent.plan_key, ent.read_only, ent.max_active_users) == ("community", False, None)


def test_cloud_with_license_keeps_seat_limit(session, license_key) -> None:
    from pydantic import SecretStr

    from app.entitlements.errors import EntitlementError
    from app.entitlements.service import require_can_invite

    inviter = make_user(session)
    org = make_org(session, account_type="business", plan_key="business_team", entitlement_source="subscription")
    session.add(sub(org, seats=5))
    for n in range(5):
        session.add(_invite(org, inviter, n))
    session.flush()
    cloud = Settings(database_url="postgresql+psycopg://u:p@localhost/db", enterprise_license=SecretStr(sign_token(license_key)))
    entitlements_for(session, org.id, cloud)
    with pytest.raises(EntitlementError) as error:
        require_can_invite(session, org.id)
    assert (error.value.code, error.value.limit) == ("seat_limit", 5)


# --- T11 r2: upgrade target, cache e normalização de data de current_edition --------------------------------------------
def test_enterprise_has_no_upgrade_target() -> None:
    from app.entitlements.catalog import default_upgrade_target

    assert default_upgrade_target("enterprise", "personal") is None  # não aponta para o catálogo da nuvem
    assert default_upgrade_target("enterprise", "business") is None


def test_current_edition_caches_per_token_and_day_and_never_serves_a_stale_day(license_key, monkeypatch) -> None:
    from datetime import timedelta

    import app.core.edition as edition_module

    calls: list[str] = []
    real = edition_module.load_edition
    monkeypatch.setattr(edition_module, "load_edition", lambda token, *, now=None: calls.append(token) or real(token, now=now))
    token = sign_token(license_key, expires_in_days=0)
    settings = _ent_settings(token)
    today = datetime.now(UTC).date()
    assert edition_module.current_edition(settings, now=today).mode == "enterprise"
    assert edition_module.current_edition(settings, now=today).mode == "enterprise"
    assert len(calls) == 1  # mesmo token e dia: cache
    # outro dia não reaproveita o cache: 31 dias depois a licença venceu além da carência
    assert edition_module.current_edition(settings, now=today + timedelta(days=31)).mode == "community"
    assert len(calls) == 2
    other = _ent_settings(sign_token(license_key, max_active_users=9))  # token diferente: nova verificação
    assert edition_module.current_edition(other, now=today).license.max_active_users == 9
    assert len(calls) == 3


def test_current_edition_normalizes_aware_now_to_utc(license_key) -> None:
    from datetime import timezone

    import app.core.edition as edition_module

    settings = _ent_settings(sign_token(license_key, expires_in_days=0, max_active_users=3))
    today = datetime.now(UTC).date()
    # 21:00 em UTC-3 do dia do vencimento já é o dia seguinte em UTC => carência, não "valid"
    local = datetime(today.year, today.month, today.day, 21, tzinfo=timezone(timedelta(hours=-3)))
    assert edition_module.current_edition(settings, now=local).license_state == "grace"
