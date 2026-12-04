"""Self-host first-admin bootstrap (ADR-0024).

One irreversible marker (``instance_settings.bootstrap_completed_at``) decides everything: until it exists only
``BOOTSTRAP_ADMIN_EMAIL`` may sign up and be promoted; after it the instance is invitation-only forever, whatever
later happens to the admin rows. Writes happen under a Postgres advisory lock, in the same transaction as the
``PlatformStaff`` row, so two simultaneous first sign-ins produce one admin.
"""

from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.identity.auth import canonical_email
from app.identity.models import InstanceSetting, User
from app.organizations.models import PlatformStaff

BOOTSTRAP_LOCK_KEY = 0x41525155_41444D31


def bootstrap_completed(session: Session) -> bool:
    return session.scalar(select(InstanceSetting.bootstrap_completed_at).where(InstanceSetting.id == 1)) is not None


def _lock(session: Session) -> None:
    if session.get_bind().dialect.name == "postgresql":
        session.execute(select(func.pg_advisory_xact_lock(BOOTSTRAP_LOCK_KEY)))


def mark_bootstrap_completed(session: Session) -> None:
    """Idempotent; the caller holds the advisory lock (or is single-writer)."""
    row = session.get(InstanceSetting, 1)
    if row is None:
        session.add(InstanceSetting(id=1, bootstrap_completed_at=datetime.now(UTC)))
    elif row.bootstrap_completed_at is None:
        row.bootstrap_completed_at = datetime.now(UTC)
    session.flush()


def is_bootstrap_email(session: Session, email: str, configured: str | None) -> bool:
    """True while the marker is absent and ``email`` is the configured install-time admin."""
    if not configured or canonical_email(email) != canonical_email(configured):
        return False
    return not bootstrap_completed(session)


def grant_admin(session: Session, user: User) -> PlatformStaff:
    """Upsert/reactivate the user's PlatformStaff row as an active admin and close the bootstrap."""
    _lock(session)
    staff = session.scalar(select(PlatformStaff).where(PlatformStaff.user_id == user.id))
    if staff is None:
        staff = PlatformStaff(user_id=user.id)
        session.add(staff)
    staff.is_active, staff.role = True, "admin"
    mark_bootstrap_completed(session)
    return staff


def bootstrap_first_admin(session: Session, user: User, configured_email: str | None) -> bool:
    """Promote ``user`` iff the marker is absent, they are the configured admin and this is a fresh instance
    (no other account exists: an upgraded database never promotes by login, only ``platform_admin.py grant-staff``)."""
    if bootstrap_completed(session):  # fast path: no lock once the bootstrap has happened
        return False
    _lock(session)
    if bootstrap_completed(session) or not is_bootstrap_email(session, user.email, configured_email):
        return False
    other_accounts = session.scalar(select(User.id).where(User.id != user.id, User.email != canonical_email(user.email)).limit(1))
    if other_accounts is not None:
        return False
    grant_admin(session, user)
    return True
