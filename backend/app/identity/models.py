from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.models import Base, CreatedAtMixin, UUIDPrimaryKeyMixin


class User(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    __tablename__ = "users"

    email: Mapped[str] = mapped_column(String(320), nullable=False, index=True)


class AuthIdentity(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    __tablename__ = "auth_identities"

    user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    provider_subject: Mapped[str] = mapped_column(String(255), nullable=False)
    verified_email: Mapped[str] = mapped_column(String(320), nullable=False)


Index("uq_auth_identities_provider_subject", AuthIdentity.provider, AuthIdentity.provider_subject, unique=True)


class UserSession(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    __tablename__ = "user_sessions"

    user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    secret_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    provider_session_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class LocalCredential(Base):
    """Password credential of the built-in ``AUTH_PROVIDER=local`` login (ADR-0024)."""

    __tablename__ = "local_credentials"

    user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    # Versioned, self-describing hash: "scrypt$v1$n=<n>,r=<r>,p=<p>$<salt_b64>$<hash_b64>"; NULL until the owner sets a password.
    password_hash: Mapped[str | None] = mapped_column(String(512), nullable=True)
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Account-wide layer, independent of the client address: failures in a 24 h window, then exponential delay.
    global_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    global_window_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    global_locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), default=lambda: datetime.now(UTC)
    )


class LocalAuthToken(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """One live verification/reset code per (user, purpose); re-issuing overwrites it. Only keyed hashes are stored."""

    __tablename__ = "local_auth_tokens"
    __table_args__ = (CheckConstraint("purpose IN ('verify','reset')", name="ck_local_auth_tokens_purpose"),)

    user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    purpose: Mapped[str] = mapped_column(String(16), nullable=False)
    # HMAC-SHA256(pepper, secret): the secret itself (e-mailed reset link / pending-verification cookie) is never stored.
    selector_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    # HMAC-SHA256(pepper, "<id>:verify:<code>"); NULL for a reset, whose link carries a 256-bit secret and no short code.
    code_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Guess budget for (user, purpose): NOT reset by re-issuing, only when the window rolls over.
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    issue_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    window_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class LocalLoginFailure(Base):
    """Password-failure counter per (account, client): backoff hits the attacker's address, not the owner."""

    __tablename__ = "local_login_failures"

    user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    client_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    failed_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), default=lambda: datetime.now(UTC)
    )


class LocalDevice(Base):
    """Known browser of an account (device cookie): exempt from the account-wide failure delay, never from its own."""

    __tablename__ = "local_devices"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    secret_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), default=lambda: datetime.now(UTC)
    )


Index("uq_local_auth_tokens_user_purpose", LocalAuthToken.user_id, LocalAuthToken.purpose, unique=True)


class InstanceSetting(Base):
    """Singleton row (id=1) of instance-wide facts. ``bootstrap_completed_at`` is written once, never cleared:
    after it the self-host sign-up door stays closed whatever happens to the admin rows (ADR-0024)."""

    __tablename__ = "instance_settings"
    __table_args__ = (CheckConstraint("id = 1", name="ck_instance_settings_singleton"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False, default=1)
    bootstrap_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
