"""T11: o caminho do advisory lock do teto de usuários só existe no Postgres (no SQLite é no-op)."""

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.models import Base
from app.entitlements.errors import EntitlementError
from app.entitlements.resolver import entitlements_for
from app.entitlements.service import _SEAT_LOCK_KEY, active_user_count, require_can_invite
from app.identity.models import User
from app.organizations.models import Membership, MembershipRole, Organization
from tests.license_helpers import license_key as _license_key
from tests.license_helpers import sign_token

license_key = (
    _license_key  # fixture reexportada pelo nome (um import direto geraria F811 nos parâmetros)
)

pytestmark = pytest.mark.postgres


@pytest.fixture()
def engine(test_database_url: str):
    engine = create_engine(test_database_url)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield engine
    Base.metadata.drop_all(engine)
    engine.dispose()


def _settings(token: str | None) -> Settings:
    return Settings(
        database_url="postgresql+psycopg://u:p@localhost/db",
        deployment_mode="self_host",
        auth_provider="local",
        bootstrap_admin_email="root@example.test",
        enterprise_license=SecretStr(token) if token else None,
    )


def _seed(session: Session, members: int) -> Organization:
    org = Organization(name="Acme")
    session.add(org)
    session.flush()
    for n in range(members):
        user = User(email=f"m{n}@example.test")
        session.add(user)
        session.flush()
        session.add(
            Membership(
                organization_id=org.id, user_id=user.id, role=MembershipRole.MEMBER, is_active=True
            )
        )
    session.flush()
    return org


def _lock_free(engine) -> bool:
    """Outra conexão consegue pegar o mesmo advisory lock de transação?"""
    with engine.connect() as other:
        return bool(
            other.scalar(text("select pg_try_advisory_xact_lock(:k)"), {"k": _SEAT_LOCK_KEY})
        )


def test_enterprise_invite_takes_the_instance_advisory_lock_and_enforces_the_cap(
    engine, license_key
):
    with Session(engine) as session:
        org = _seed(session, 2)
        entitlements_for(session, org.id, _settings(sign_token(license_key, max_active_users=2)))
        assert _lock_free(engine)
        with pytest.raises(EntitlementError) as error:
            require_can_invite(session, org.id, except_email="new@example.test")
        assert (error.value.code, error.value.limit, error.value.used) == (
            "license_seat_limit",
            2,
            2,
        )
        assert not _lock_free(
            engine
        )  # o lock fica preso até o fim da transação (serializa convites/aceites)
        session.rollback()
    assert _lock_free(engine)


def test_community_does_not_take_the_lock(engine):
    with Session(engine) as session:
        org = _seed(session, 3)
        entitlements_for(session, org.id, _settings(None))
        require_can_invite(session, org.id, except_email="new@example.test")
        assert _lock_free(engine)
        assert active_user_count(session) == 3
        session.rollback()


def _hold_lock(engine):
    """Conexão A: uma transação concorrente de assento que já tomou o lock da instância e ainda não terminou."""
    holder = engine.connect()
    holder.execute(text("select pg_advisory_xact_lock(:k)"), {"k": _SEAT_LOCK_KEY})
    return holder


def _guard_must_wait_for_lock(engine, license_key, call):
    """Conexão B roda o guard com lock_timeout curto: se ele pega o lock ANTES de decidir a isenção, espera e estoura
    (LockNotAvailable); se decide a isenção sem lock, passa direto (a janela de overshoot do achado r1)."""
    from sqlalchemy.exc import OperationalError

    with Session(engine) as seed:
        org_a = _seed(seed, 2)  # 2 ativos = teto
        org_b = Organization(name="B")
        seed.add(org_b)
        seed.commit()
        active_user = seed.scalar(select(User).where(User.email == "m0@example.test"))
        a_id, b_id, user_id = org_a.id, org_b.id, active_user.id
    holder = _hold_lock(engine)
    try:
        with Session(engine) as session:
            entitlements_for(session, b_id, _settings(sign_token(license_key, max_active_users=2)))
            session.execute(text("set local lock_timeout = '300ms'"))
            with pytest.raises(OperationalError):
                call(session, b_id, user_id)
    finally:
        holder.rollback()
        holder.close()
    with Session(
        engine
    ) as session:  # liberado o lock, a isenção vale: quem já é ativo não consome assento
        entitlements_for(session, b_id, _settings(sign_token(license_key, max_active_users=2)))
        assert call(session, b_id, user_id)
        session.rollback()
    assert a_id


def test_accept_of_an_already_active_user_waits_for_the_instance_lock(engine, license_key):
    from app.entitlements.service import require_seat_available

    _guard_must_wait_for_lock(
        engine, license_key, lambda s, org, user: require_seat_available(s, org, user_id=user)
    )


def test_invite_of_an_already_active_email_waits_for_the_instance_lock(engine, license_key):
    from app.entitlements.service import require_can_invite

    _guard_must_wait_for_lock(
        engine,
        license_key,
        lambda s, org, user: require_can_invite(s, org, except_email="m0@example.test"),
    )
