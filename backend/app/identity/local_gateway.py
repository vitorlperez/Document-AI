"""Built-in password login for ``AUTH_PROVIDER=local`` (ADR-0024).

Implements the ``AuthGateway`` Protocol with no third-party dependency: scrypt password
hashes, 6-digit e-mail codes stored only as hashes, and a per-account lockout. It emits
``VerifiedIdentity(provider="local", subject=str(user_id))`` so ``IdentityService`` and the
opaque sessions work exactly as with WorkOS.

Flow (mirrors the WorkOS adapter so the routes do not change):
* ``register_account`` creates the user without a password and e-mails a *reset* token; the
  owner sets the password with ``confirm_password_reset``, which also proves the mailbox.
* ``authenticate_password`` on an account whose mailbox is not verified yet returns
  ``PendingEmailVerification``; ``verify_email`` then consumes the *verify* code.

Security notes: secrets (passwords, codes, tokens) are never logged; unknown e-mails run a
dummy scrypt and return the same error as a wrong password; a locked account answers like a
wrong password (no lockout oracle).
"""

from __future__ import annotations

import base64
import hmac
import logging
import secrets
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import scrypt, sha256
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.identity.auth import (
    AuthenticationRejected,
    AuthenticationUnavailable,
    IdentityService,
    PendingEmailVerification,
    VerifiedIdentity,
    canonical_email,
)
from app.identity.models import AuthIdentity, LocalAuthToken, LocalCredential, User

logger = logging.getLogger(__name__)

SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**15, 8, 1
SCRYPT_SALT_BYTES, SCRYPT_DKLEN = 16, 32
_SCRYPT_MAXMEM = 128 * 1024 * 1024  # 128*N*R is 32 MiB at the defaults; leave headroom for stored params
_MAX_STORED_N = 2**20  # refuse absurd parameters read back from the database
HASH_PREFIX = "scrypt$v1"

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_BYTES = 1024
CODE_TTL = timedelta(minutes=15)
MAX_CODE_ATTEMPTS = 5
MAX_PASSWORD_FAILURES = 5
LOCKOUT = timedelta(minutes=15)

GENERIC_REJECTION = "Não foi possível autenticar. Confira os dados e tente novamente."
_BAD_CODE = "Código inválido ou expirado. Solicite um novo código."
_BAD_RESET = "Este link expirou ou a senha não atende aos requisitos. Solicite outro link ou revise a senha."


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def hash_password(password: str) -> str:
    """``scrypt$v1$n=..,r=..,p=..$<salt>$<hash>``: parameters travel with the hash so they can be raised later."""
    salt = secrets.token_bytes(SCRYPT_SALT_BYTES)
    digest = scrypt(
        password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=SCRYPT_DKLEN, maxmem=_SCRYPT_MAXMEM
    )
    return f"{HASH_PREFIX}$n={SCRYPT_N},r={SCRYPT_R},p={SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        prefix_a, prefix_b, params, salt_b64, digest_b64 = stored.split("$")
        if f"{prefix_a}${prefix_b}" != HASH_PREFIX:
            return False
        values = dict(item.split("=") for item in params.split(","))
        n, r, p = int(values["n"]), int(values["r"]), int(values["p"])
        if not (2 <= n <= _MAX_STORED_N and n & (n - 1) == 0 and 1 <= r <= 32 and 1 <= p <= 16):
            return False
        salt, expected = base64.b64decode(salt_b64), base64.b64decode(digest_b64)
        actual = scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=len(expected), maxmem=_SCRYPT_MAXMEM)
    except (ValueError, KeyError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


_dummy_hash: str | None = None


def _dummy_password_hash() -> str:
    """A well-formed hash nobody knows the password of: unknown accounts still pay for one scrypt."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = hash_password(secrets.token_urlsafe(24))
    return _dummy_hash


def check_password_policy(password: str) -> None:
    # Bytes are checked first so an oversized value never reaches scrypt.
    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES or len(password) < MIN_PASSWORD_LENGTH:
        raise AuthenticationRejected(_BAD_RESET)


def _code_hash(token_id: UUID, purpose: str, code: str) -> str:
    # The row id and purpose salt the digest, so equal codes never share a hash. The code is only
    # 6 digits: protection is the short TTL, single use and the attempt cap, not hash strength.
    return sha256(f"{token_id}:{purpose}:{code}".encode()).hexdigest()


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


class LocalAuthGateway:
    provider = "local"

    def __init__(self, *, session_factory, email_delivery=None, app_url: str = ""):
        self._session_factory = session_factory
        self._email = email_delivery
        self._app_url = app_url.rstrip("/")

    @contextmanager
    def _transaction(self):
        session: Session = self._session_factory()
        try:
            yield session
            session.commit()
        except BaseException:
            session.rollback()
            raise
        finally:
            session.close()

    # -- not applicable to a password-only provider ----------------------------------------
    def authorization_url(self, *, state: str, screen_hint: str | None = None, max_age: int | None = None) -> str:
        raise AuthenticationUnavailable("hosted login is not available with AUTH_PROVIDER=local")

    def exchange_code(self, *, code: str):
        raise AuthenticationUnavailable("hosted login is not available with AUTH_PROVIDER=local")

    def revoke_provider_session(self, *, session_id: str) -> None:
        return None  # local sessions carry no provider session id

    # -- helpers ------------------------------------------------------------------------------
    @staticmethod
    def _credential_for_email(session: Session, email: str) -> tuple[User, LocalCredential] | None:
        row = session.execute(
            select(User, LocalCredential)
            .join(LocalCredential, LocalCredential.user_id == User.id)
            .where(User.email == email)
            .order_by(User.created_at, User.id)
            .limit(1)
        ).first()
        return (row[0], row[1]) if row else None

    @staticmethod
    def _ensure_identity(session: Session, user: User) -> VerifiedIdentity:
        subject = str(user.id)
        exists = session.scalar(
            select(AuthIdentity.id).where(AuthIdentity.provider == "local", AuthIdentity.provider_subject == subject)
        )
        if exists is None:
            session.add(AuthIdentity(user_id=user.id, provider="local", provider_subject=subject, verified_email=user.email))
            session.flush()
        return VerifiedIdentity(provider="local", subject=subject, email=user.email)

    @staticmethod
    def _issue_code(session: Session, user_id: UUID, purpose: str) -> tuple[LocalAuthToken, str]:
        """Create or overwrite the single live code for (user, purpose): the previous code dies with it."""
        code = f"{secrets.randbelow(10**6):06d}"
        row = session.scalar(
            select(LocalAuthToken)
            .where(LocalAuthToken.user_id == user_id, LocalAuthToken.purpose == purpose)
            .with_for_update()
        )
        if row is None:
            row = LocalAuthToken(user_id=user_id, purpose=purpose, code_hash="", expires_at=datetime.now(UTC))
            session.add(row)
            session.flush()
        row.code_hash = _code_hash(row.id, purpose, code)
        row.expires_at = datetime.now(UTC) + CODE_TTL
        row.used_at = None
        row.attempts = 0
        session.flush()
        return row, code

    def _send(self, *, recipient: str, subject: str, text: str) -> None:
        if self._email is None:
            raise AuthenticationUnavailable("e-mail delivery is not configured")
        try:
            sent = self._email.send_email(recipient=recipient, subject=subject, html=f"<p>{text}</p>", text=text)
        except Exception:  # noqa: BLE001 -- never let a provider error leak the code or recipient
            logger.error("local auth e-mail delivery failed")
            raise AuthenticationUnavailable("e-mail delivery failed") from None
        if sent is False:
            raise AuthenticationUnavailable("e-mail delivery is not configured")

    def _send_verification(self, session: Session, user: User) -> PendingEmailVerification:
        row, code = self._issue_code(session, user.id, "verify")
        session.commit()  # the code must exist before the e-mail goes out
        self._send(
            recipient=user.email,
            subject="Seu código de confirmação",
            text=f"Seu código de confirmação é {code}. Ele expira em {int(CODE_TTL.total_seconds() // 60)} minutos.",
        )
        return PendingEmailVerification(token=str(row.id), verification_id=str(row.id))

    def _send_reset(self, session: Session, user: User) -> None:
        row, code = self._issue_code(session, user.id, "reset")
        session.commit()
        token = f"{row.id}.{code}"
        link = f"\nOu abra: {self._app_url}/reset-password?token={token}" if self._app_url else ""
        self._send(
            recipient=user.email,
            subject="Defina sua senha",
            text=f"Use este código para definir sua senha: {token}. Ele expira em {int(CODE_TTL.total_seconds() // 60)} minutos.{link}",
        )

    @staticmethod
    def _consume_code(session: Session, token_id: str, purpose: str, code: str, error: str) -> LocalAuthToken:
        """Constant-time check of a code with expiry, single use and an attempt cap; every failure looks alike."""
        try:
            row_id = UUID(token_id)
        except ValueError:
            raise AuthenticationRejected(error) from None
        row = session.scalar(
            select(LocalAuthToken).where(LocalAuthToken.id == row_id, LocalAuthToken.purpose == purpose).with_for_update()
        )
        now = datetime.now(UTC)
        if row is None or row.used_at is not None or _aware(row.expires_at) <= now or row.attempts >= MAX_CODE_ATTEMPTS:
            raise AuthenticationRejected(error)
        if not hmac.compare_digest(row.code_hash, _code_hash(row.id, purpose, code.strip())):
            row.attempts += 1
            session.commit()  # persist the failed attempt even though the request ends in an error
            raise AuthenticationRejected(error)
        row.used_at = now
        session.flush()
        return row

    # -- Protocol -----------------------------------------------------------------------------
    def authenticate_password(self, *, email: str, password: str, ip_address: str | None, user_agent: str | None):
        if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
            raise AuthenticationRejected(GENERIC_REJECTION)
        email = canonical_email(email)
        with self._transaction() as session:
            found = self._credential_for_email(session, email)
            now = datetime.now(UTC)
            if found is None or not found[1].password_hash:
                verify_password(password, _dummy_password_hash())
                raise AuthenticationRejected(GENERIC_REJECTION)
            user, credential = found
            locked = credential.locked_until is not None and _aware(credential.locked_until) > now
            # A locked account still pays for scrypt and answers like a wrong password.
            matches = verify_password(password, credential.password_hash if not locked else _dummy_password_hash())
            if locked or not matches:
                if not locked:
                    credential.failed_attempts += 1
                    if credential.failed_attempts >= MAX_PASSWORD_FAILURES:
                        credential.locked_until = now + LOCKOUT
                        credential.failed_attempts = 0
                    session.commit()
                raise AuthenticationRejected(GENERIC_REJECTION)
            credential.failed_attempts = 0
            credential.locked_until = None
            if credential.email_verified_at is None:
                return self._send_verification(session, user)
            return self._ensure_identity(session, user)

    def register_account(self, *, email: str, ip_address: str | None, user_agent: str | None) -> None:
        """Same work and same answer whether or not the address exists: the owner gets a password-setting code."""
        email = canonical_email(email)
        with self._transaction() as session:
            found = self._credential_for_email(session, email)
            if found is None:
                user = User(email=email)
                session.add(user)
                session.flush()
                session.add(LocalCredential(user_id=user.id))
                session.flush()
            else:
                user = found[0]
            self._send_reset(session, user)

    def create_account(self, *, email: str, password: str, verified: bool) -> UUID:
        """Server-side account creation (bootstrap/admin); the caller owns policy about ``verified``."""
        check_password_policy(password)
        email = canonical_email(email)
        with self._transaction() as session:
            if self._credential_for_email(session, email) is not None:
                raise AuthenticationRejected("Não foi possível criar a conta.")
            user = User(email=email)
            session.add(user)
            session.flush()
            session.add(
                LocalCredential(
                    user_id=user.id,
                    password_hash=hash_password(password),
                    email_verified_at=datetime.now(UTC) if verified else None,
                )
            )
            session.flush()
            return user.id

    def verify_email(self, *, token: str, code: str, ip_address: str | None, user_agent: str | None):
        with self._transaction() as session:
            row = self._consume_code(session, token, "verify", code, _BAD_CODE)
            user = session.get(User, row.user_id)
            credential = session.get(LocalCredential, row.user_id)
            if user is None or credential is None:
                raise AuthenticationRejected(_BAD_CODE)
            credential.email_verified_at = datetime.now(UTC)
            return self._ensure_identity(session, user)

    def resend_verification(self, *, verification_id: str) -> None:
        try:
            row_id = UUID(verification_id)
        except ValueError:
            raise AuthenticationRejected(_BAD_CODE) from None
        with self._transaction() as session:
            row = session.scalar(select(LocalAuthToken).where(LocalAuthToken.id == row_id, LocalAuthToken.purpose == "verify"))
            credential = session.get(LocalCredential, row.user_id) if row else None
            user = session.get(User, row.user_id) if row else None
            if row is None or user is None or credential is None or credential.email_verified_at is not None:
                raise AuthenticationRejected("A confirmação expirou. Entre novamente para receber um novo código.")
            self._send_verification(session, user)

    def request_password_reset(self, *, email: str) -> None:
        with self._transaction() as session:
            found = self._credential_for_email(session, canonical_email(email))
            if found is not None:
                self._send_reset(session, found[0])

    def confirm_password_reset(self, *, token: str, password: str) -> str:
        check_password_policy(password)
        token_id, _, code = token.partition(".")
        if not code:
            raise AuthenticationRejected(_BAD_RESET)
        with self._transaction() as session:
            row = self._consume_code(session, token_id, "reset", code, _BAD_RESET)
            credential = session.get(LocalCredential, row.user_id)
            user = session.get(User, row.user_id)
            if credential is None or user is None:
                raise AuthenticationRejected(_BAD_RESET)
            credential.password_hash = hash_password(password)
            credential.updated_at = datetime.now(UTC)
            credential.failed_attempts = 0
            credential.locked_until = None
            if credential.email_verified_at is None:
                credential.email_verified_at = datetime.now(UTC)  # the code reached the mailbox
            self._ensure_identity(session, user)
            IdentityService(session).revoke_user_sessions(user_id=user.id)
            return str(user.id)
