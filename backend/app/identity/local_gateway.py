"""Built-in password login for ``AUTH_PROVIDER=local`` (ADR-0024).

Implements the ``AuthGateway`` Protocol with no third-party dependency: scrypt password
hashes, e-mail tokens kept only as keyed hashes, and a per-account lockout. It emits
``VerifiedIdentity(provider="local", subject=str(user_id))`` so ``IdentityService`` and the
opaque sessions work exactly as with WorkOS.

Flow (mirrors the WorkOS adapter so the routes do not change):
* ``register_account`` creates the user without a password and e-mails a *reset* link; the
  owner sets the password with ``confirm_password_reset``, which also proves the mailbox.
* ``authenticate_password`` on an account whose mailbox is not verified yet returns
  ``PendingEmailVerification``; ``verify_email`` then consumes the *verify* code.

Token storage (M2 of the independent audit): a database dump must not be enough to take an account.
* The reset link carries ``secrets.token_urlsafe(32)`` (256 bits). The database keeps only
  ``HMAC-SHA256(pepper, secret)`` and looks the row up by that value, so neither the secret nor a lookup
  key is ever stored in clear and there is nothing to brute-force.
* The 6-digit code exists only for e-mail verification, where a person types it. It is stored as
  ``HMAC-SHA256(pepper, "<row id>:verify:<code>")``. Without the pepper the 10^6 candidates cannot be
  tested offline; online, the TTL, single use and the per-window attempt budget bound guessing.
* The device-cookie secret (``local_devices.secret_hash``) is keyed the same way with its own label.
* The pepper is derived with HKDF-SHA256 from ``SECRET_KEY`` (never stored in the database) with a fixed
  label per use, so a key leaked for one purpose says nothing about the other.

Security notes: secrets (passwords, codes, tokens) are never logged; unknown e-mails run a
dummy scrypt and return the same error as a wrong password; password failures back off per
(account, client address) so nobody can lock the owner out; e-mail is sent from a worker thread so
register/reset answer identically for existing and unknown addresses.
"""

from __future__ import annotations

import base64
import hmac
import ipaddress
import logging
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import scrypt, sha256
from urllib.parse import quote
from uuid import UUID, uuid4

from sqlalchemy import case, delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.identity.auth import (
    AuthenticationRateLimited,
    AuthenticationRejected,
    AuthenticationUnavailable,
    IdentityService,
    PendingEmailVerification,
    VerifiedIdentity,
    canonical_email,
)
from app.identity.models import (
    AuthIdentity,
    LocalAuthToken,
    LocalCredential,
    LocalDevice,
    LocalLoginFailure,
    User,
)

logger = logging.getLogger(__name__)

SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**15, 8, 1
SCRYPT_SALT_BYTES, SCRYPT_DKLEN = 16, 32
_SCRYPT_MAXMEM = 128 * 1024 * 1024  # 128*N*R is 32 MiB at the defaults; leave headroom for stored params
_MAX_STORED_N = 2**20  # refuse absurd parameters read back from the database
HASH_PREFIX = "scrypt$v1"

MIN_PASSWORD_LENGTH = 8  # same contract as POST /auth/password-reset/confirm and the UI
MAX_PASSWORD_BYTES = 1024
CODE_TTL = timedelta(minutes=15)
CODE_WINDOW = timedelta(minutes=15)  # guess budget and issue budget are per (user, purpose) per window
MAX_CODE_ATTEMPTS = 5
MAX_CODE_ISSUES = 5
CODE_REISSUE_COOLDOWN = timedelta(seconds=60)
BACKOFF_THRESHOLD = 5  # failures from one (account, client) before delays start
BACKOFF_BASE = timedelta(seconds=30)
BACKOFF_MAX = timedelta(minutes=15)
GLOBAL_WINDOW = timedelta(hours=24)
GLOBAL_THRESHOLD = 20  # failures per account in the window, from ANY client, before the account-wide delay starts
GLOBAL_BASE = timedelta(minutes=1)
GLOBAL_MAX = timedelta(minutes=15)
DEVICE_TTL = timedelta(days=180)
MAX_DEVICES_PER_USER = 10
_SCRYPT_SLOTS = threading.BoundedSemaphore(4)  # each hash takes 32 MiB; bound the concurrent ones
_SCRYPT_WAIT_SECONDS = 5

MIN_SECRET_KEY_BYTES = 32
_TOKEN_MAX_LENGTH = 128  # a url-safe 32-byte secret is 43 characters; anything longer never reaches the database
_HKDF_LABEL = b"arquivio/local-auth/v1/"

GENERIC_REJECTION = "Não foi possível autenticar. Confira os dados e tente novamente."
_BAD_CODE = "Código inválido ou expirado. Solicite um novo código."
_TOO_MANY_GUESSES = "Muitas tentativas com este código. Aguarde alguns minutos e solicite um novo código."
_BAD_RESET = "Este link expirou ou é inválido. Solicite outro link."
_BAD_PASSWORD = "A senha deve ter entre 8 e 1024 caracteres."


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _derive(password: str, *, salt: bytes, n: int, r: int, p: int, dklen: int) -> bytes:
    if not _SCRYPT_SLOTS.acquire(timeout=_SCRYPT_WAIT_SECONDS):
        raise AuthenticationRateLimited(retry_after=_SCRYPT_WAIT_SECONDS)
    try:
        return scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=dklen, maxmem=_SCRYPT_MAXMEM)
    finally:
        _SCRYPT_SLOTS.release()


def hash_password(password: str) -> str:
    """``scrypt$v1$n=..,r=..,p=..$<salt>$<hash>``: parameters travel with the hash so they can be raised later."""
    salt = secrets.token_bytes(SCRYPT_SALT_BYTES)
    digest = _derive(password, salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=SCRYPT_DKLEN)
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
        actual = _derive(password, salt=salt, n=n, r=r, p=p, dklen=len(expected))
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
        raise AuthenticationRejected(_BAD_PASSWORD)


def _hkdf_sha256(secret: bytes, info: bytes, length: int = 32) -> bytes:
    """RFC 5869 extract-and-expand with an empty salt (the secret is already high-entropy)."""
    prk = hmac.new(b"\x00" * 32, secret, sha256).digest()
    okm, block, counter = b"", b"", 1
    while len(okm) < length:
        block = hmac.new(prk, block + info + bytes([counter]), sha256).digest()
        okm += block
        counter += 1
    return okm[:length]


def _client_hash(ip_address: str | None) -> str:
    """Hash of the client address; IPv6 collapses to its /64 so one subscriber is one client."""
    client = ip_address or "unknown"
    try:
        address = ipaddress.ip_address(client)
        if address.version == 6:
            client = str(ipaddress.ip_network(f"{address}/64", strict=False))
    except ValueError:
        pass
    return sha256(client.encode()).hexdigest()


def _capped_delay(base: timedelta, over: int, cap: timedelta) -> timedelta:
    """``base * 2**over`` capped at ``cap``; the exponent is bounded first so it can never overflow a timedelta."""
    return min(base * 2 ** max(0, min(over, 6)), cap)


class _InlineExecutor:
    """Runs e-mail jobs synchronously (tests); production uses a small thread pool off the request path."""

    def submit(self, fn, *args):
        fn(*args)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


class LocalAuthGateway:
    provider = "local"
    supports_device_tokens = True  # the password route passes the device cookie only to gateways that say so

    def __init__(self, *, session_factory, email_delivery=None, app_url: str = "", executor=None, secret_key: str | None = None):
        self._session_factory = session_factory
        self._secret_key = secret_key
        self._email = email_delivery
        self._app_url = app_url.rstrip("/")
        self._executor = executor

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

    def exchange_code(self, *, code: str, state: str | None = None):
        raise AuthenticationUnavailable("hosted login is not available with AUTH_PROVIDER=local")

    def revoke_provider_session(self, *, session_id: str) -> None:
        return None  # local sessions carry no provider session id

    # -- token keys ---------------------------------------------------------------------------
    def _key(self, label: str) -> bytes:
        """Pepper for one use, derived from SECRET_KEY. Fails closed: no key means no token can be issued or checked."""
        secret = self._secret_key or ""  # the only source is Settings.secret_key (build_auth_gateway); never the environment
        if len(secret.encode("utf-8")) < MIN_SECRET_KEY_BYTES:
            raise AuthenticationUnavailable(f"SECRET_KEY (at least {MIN_SECRET_KEY_BYTES} bytes) is required for AUTH_PROVIDER=local")
        return _hkdf_sha256(secret.encode("utf-8"), _HKDF_LABEL + label.encode("ascii"))

    def _selector_hash(self, secret: str) -> str:
        """What the database stores and looks up instead of the e-mailed/cookie secret."""
        return hmac.new(self._key("selector"), secret.encode("utf-8"), sha256).hexdigest()

    def _device_hash(self, secret: str) -> str:
        """Device-cookie secret as stored: keyed like the tokens, with its own HKDF label."""
        return hmac.new(self._key("device"), secret.encode("utf-8"), sha256).hexdigest()

    def _code_mac(self, row_id: UUID, purpose: str, code: str) -> str:
        # Bound to the row id (not the selector) so a verification cookie can be re-issued without losing the mailed code.
        return hmac.new(self._key("code"), f"{row_id}:{purpose}:{code}".encode(), sha256).hexdigest()

    # -- helpers ------------------------------------------------------------------------------
    @staticmethod
    def _credential_for_email(session: Session, email: str, *, lock: bool = False) -> tuple[User, LocalCredential] | None:
        # Prefer an account that already has a password, then the oldest: a concurrent-signup duplicate never wins.
        query = (
            select(User, LocalCredential)
            .join(LocalCredential, LocalCredential.user_id == User.id)
            .where(User.email == email)
            .order_by(LocalCredential.password_hash.is_(None), User.created_at, User.id)
            .limit(1)
        )
        if lock:  # serialises concurrent guesses on one account so a burst cannot beat the backoff check
            query = query.with_for_update(of=LocalCredential)
        row = session.execute(query).first()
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

    def _issue_code(
        self, session: Session, user_id: UUID, purpose: str, *, rotate: bool
    ) -> tuple[LocalAuthToken, str | None, str | None] | None:
        """New token for (user, purpose), killing the previous one; ``None`` when the budget says not to send.

        Returns ``(row, secret, code)``: ``secret`` is the new high-entropy selector secret (only when rotated, the
        database keeps its keyed hash), ``code`` the 6-digit code (verification only; a reset link has none).

        The guess budget (``attempts``) and the issue budget live on the (user, purpose) row and only reset when
        the window rolls over, so re-issuing never buys fresh guesses. ``rotate`` gives the token a new secret each
        time (reset, and a fresh login for verification); resending a verification code keeps the secret because it
        already sits in the browser cookie, and the database cannot give it back.
        """
        now = datetime.now(UTC)
        query = select(LocalAuthToken).where(LocalAuthToken.user_id == user_id, LocalAuthToken.purpose == purpose)
        row = session.scalar(query.with_for_update())
        if row is None:
            try:
                with session.begin_nested():
                    row = LocalAuthToken(
                        user_id=user_id, purpose=purpose, selector_hash=self._selector_hash(secrets.token_urlsafe(32)), code_hash=None,
                        expires_at=now, window_started_at=now, issued_at=now - CODE_REISSUE_COOLDOWN - timedelta(seconds=1),
                        attempts=0, issue_count=0,
                    )
                    session.add(row)
            except IntegrityError:
                row = session.scalar(query.with_for_update())
                if row is None:
                    raise AuthenticationUnavailable("could not issue a code") from None
        if _aware(row.window_started_at) + CODE_WINDOW <= now:
            row.window_started_at, row.attempts, row.issue_count = now, 0, 0
        if row.issue_count >= MAX_CODE_ISSUES or (_aware(row.issued_at) + CODE_REISSUE_COOLDOWN > now and row.used_at is None):
            session.flush()
            return None
        secret = None
        if rotate:
            secret = secrets.token_urlsafe(32)
            row.selector_hash = self._selector_hash(secret)
        code = None
        if purpose == "verify":
            code = f"{secrets.randbelow(10**6):06d}"
            row.code_hash = self._code_mac(row.id, purpose, code)
        row.expires_at = now + CODE_TTL
        row.used_at = None
        row.issued_at = now
        row.issue_count += 1
        session.flush()
        return row, secret, code

    def _dispatch(self, *, recipient: str, subject: str, text: str) -> None:
        """Hand the message to a worker thread: success, failure or absence never changes the HTTP answer."""
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="local-auth-mail")
        self._executor.submit(self._deliver, recipient, subject, text)

    def _deliver(self, recipient: str, subject: str, text: str) -> None:
        if self._email is None:
            logger.error("local auth e-mail not sent: no e-mail delivery configured")
            return
        try:
            sent = self._email.send_email(recipient=recipient, subject=subject, html=f"<p>{text}</p>", text=text)
        except Exception:  # noqa: BLE001 -- never log the provider error: it can echo the recipient or the code
            logger.error("local auth e-mail delivery failed")
            return
        if sent is False:
            logger.error("local auth e-mail not sent: delivery is not configured")

    def _send_verification(self, session: Session, user: User, *, rotate: bool = False) -> PendingEmailVerification | None:
        """``rotate`` (a fresh login) returns the new pending-cookie secret; a resend keeps the cookie and returns ``None``."""
        issued = self._issue_code(session, user.id, "verify", rotate=rotate)
        secret = code = None
        if issued is None:  # budget/cooldown: the code already mailed still works; same pending state
            row = session.scalar(select(LocalAuthToken).where(LocalAuthToken.user_id == user.id, LocalAuthToken.purpose == "verify"))
            if rotate and row is not None:  # the browser needs a cookie it can present: swap the secret, keep the code
                secret = secrets.token_urlsafe(32)
                row.selector_hash = self._selector_hash(secret)
        else:
            row, secret, code = issued
        session.commit()  # the code must exist before the e-mail goes out
        if issued is not None:
            self._dispatch(
                recipient=user.email,
                subject="Seu código de confirmação",
                text=f"Seu código de confirmação é {code}. Ele expira em {int(CODE_TTL.total_seconds() // 60)} minutos.",
            )
        if not rotate:
            return None
        return PendingEmailVerification(token=secret, verification_id=f"email_verification_{row.id}")

    def _send_reset(self, session: Session, user: User) -> None:
        issued = self._issue_code(session, user.id, "reset", rotate=True)
        session.commit()
        if issued is None:
            return
        _, token, _ = issued
        # The frontend reads the reset token from /login?token= (same contract as the WorkOS reset URL).
        link = f"\nOu abra: {self._app_url}/login?token={quote(token)}" if self._app_url else ""
        self._dispatch(
            recipient=user.email,
            subject="Defina sua senha",
            text=f"Use este token para definir sua senha: {token}. Ele expira em {int(CODE_TTL.total_seconds() // 60)} minutos.{link}",
        )

    def _consume_code(self, session: Session, secret: str, purpose: str, code: str | None, error: str) -> LocalAuthToken:
        """Single-use check of a token with expiry, constant-time code comparison and the per-window guess budget.

        ``secret`` is looked up by its keyed hash. A reset link has no code (``code=None``): the 256-bit secret is the
        whole proof. A verification has the 6-digit code, and every wrong one spends the (user, purpose) budget.
        """
        if not secret or len(secret) > _TOKEN_MAX_LENGTH:
            raise AuthenticationRejected(error)
        row = session.scalar(
            select(LocalAuthToken)
            .where(LocalAuthToken.selector_hash == self._selector_hash(secret), LocalAuthToken.purpose == purpose)
            .with_for_update()
        )
        now = datetime.now(UTC)
        if row is None or row.used_at is not None or _aware(row.expires_at) <= now:
            raise AuthenticationRejected(error)
        if code is not None:
            if _aware(row.window_started_at) + CODE_WINDOW <= now:
                row.window_started_at, row.attempts, row.issue_count = now, 0, 0
            if row.attempts >= MAX_CODE_ATTEMPTS:
                session.commit()
                raise AuthenticationRejected(_TOO_MANY_GUESSES)  # the secret is unguessable, so this is no oracle
            expected = row.code_hash or ""
            if not hmac.compare_digest(expected, self._code_mac(row.id, purpose, code.strip())):
                row.attempts += 1
                session.commit()  # persist the failed attempt even though the request ends in an error
                raise AuthenticationRejected(error)
        row.used_at = now
        session.flush()
        return row

    @staticmethod
    def _is_backed_off(session: Session, user_id: UUID, client: str, now: datetime) -> bool:
        until = session.scalar(
            select(LocalLoginFailure.locked_until).where(
                LocalLoginFailure.user_id == user_id, LocalLoginFailure.client_hash == client
            )
        )
        return until is not None and _aware(until) > now

    @staticmethod
    def _record_failure(session: Session, user_id: UUID, client: str, now: datetime, *, count_global: bool = True) -> None:
        """Atomic counters, account layer first; delays use a bounded exponent so nothing here can raise and roll back."""
        where = (LocalLoginFailure.user_id == user_id, LocalLoginFailure.client_hash == client)
        if count_global:
            # Account-wide layer: changing address never resets it. Atomic, windowed counter (24 h).
            stale = (LocalCredential.global_window_started_at.is_(None)) | (
                LocalCredential.global_window_started_at <= now - GLOBAL_WINDOW
            )
            total = session.execute(
                update(LocalCredential).where(LocalCredential.user_id == user_id).values(
                    global_failures=case((stale, 1), else_=LocalCredential.global_failures + 1),
                    global_window_started_at=case((stale, now), else_=LocalCredential.global_window_started_at),
                ).returning(LocalCredential.global_failures)
            ).scalar() or 1
            if total >= GLOBAL_THRESHOLD:
                delay = _capped_delay(GLOBAL_BASE, total - GLOBAL_THRESHOLD, GLOBAL_MAX)
                session.execute(update(LocalCredential).where(LocalCredential.user_id == user_id).values(global_locked_until=now + delay))
        step = update(LocalLoginFailure).where(*where).values(
            failed_attempts=LocalLoginFailure.failed_attempts + 1, updated_at=now
        ).returning(LocalLoginFailure.failed_attempts)
        count = session.execute(step).scalar()
        if count is None:
            try:
                with session.begin_nested():
                    session.add(LocalLoginFailure(user_id=user_id, client_hash=client, failed_attempts=1, updated_at=now))
                count = 1
            except IntegrityError:
                count = session.execute(step).scalar() or 1
        if count >= BACKOFF_THRESHOLD:
            delay = _capped_delay(BACKOFF_BASE, count - BACKOFF_THRESHOLD, BACKOFF_MAX)
            session.execute(update(LocalLoginFailure).where(*where).values(locked_until=now + delay))

    # -- device cookie ------------------------------------------------------------------------
    def _device_id(self, session: Session, user_id: UUID, token: str | None, now: datetime) -> UUID | None:
        """The device id if ``token`` is a live, unexpired device cookie of THIS account; otherwise ``None``."""
        if not token or len(token) > 100:
            return None
        raw_id, _, secret = token.partition(".")
        try:
            device_id = UUID(raw_id)
        except ValueError:
            return None
        row = session.get(LocalDevice, device_id)
        if row is None or row.user_id != user_id or _aware(row.expires_at) <= now or not secret:
            return None
        return device_id if hmac.compare_digest(row.secret_hash, self._device_hash(secret)) else None

    def _issue_device(self, session: Session, user_id: UUID, now: datetime) -> str:
        secret = secrets.token_urlsafe(32)
        device = LocalDevice(
            id=uuid4(), user_id=user_id, secret_hash=self._device_hash(secret), expires_at=now + DEVICE_TTL
        )
        session.add(device)
        session.flush()
        stale = session.scalars(
            select(LocalDevice.id).where(LocalDevice.user_id == user_id).order_by(LocalDevice.created_at.desc(), LocalDevice.id).offset(MAX_DEVICES_PER_USER)
        ).all()
        if stale:
            session.execute(delete(LocalDevice).where(LocalDevice.id.in_(stale)))
        return f"{device.id}.{secret}"

    # -- Protocol -----------------------------------------------------------------------------
    def authenticate_password(
        self, *, email: str, password: str, ip_address: str | None, user_agent: str | None, device_token: str | None = None
    ):
        if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
            raise AuthenticationRejected(GENERIC_REJECTION)
        email = canonical_email(email)
        with self._transaction() as session:
            found = self._credential_for_email(session, email, lock=True)
            now = datetime.now(UTC)
            if found is None or not found[1].password_hash:
                verify_password(password, _dummy_password_hash())
                raise AuthenticationRejected(GENERIC_REJECTION)
            user, credential = found
            # Layers: per (account, client) always; account-wide only for clients without a valid device cookie of
            # this account. A known device is judged on its own counters, so an attacker rotating addresses can
            # neither lock the owner out nor slow the owner's browser. A backed-off request still pays one scrypt
            # and gets the wrong-password answer.
            device_id = self._device_id(session, user.id, device_token, now)
            client = f"dev:{device_id}" if device_id else _client_hash(ip_address)
            backed_off = self._is_backed_off(session, user.id, client, now) or (
                device_id is None and credential.global_locked_until is not None and _aware(credential.global_locked_until) > now
            )
            matches = verify_password(password, credential.password_hash if not backed_off else _dummy_password_hash())
            if backed_off or not matches:
                if not backed_off:
                    self._record_failure(session, user.id, client, now, count_global=device_id is None)
                    session.commit()
                raise AuthenticationRejected(GENERIC_REJECTION)
            session.execute(delete(LocalLoginFailure).where(LocalLoginFailure.user_id == user.id, LocalLoginFailure.client_hash == client))
            if device_id is None:
                # Only a success that was itself subject to the account layer clears it; a known device (exempt from
                # it) must not hand an address-rotating attacker a fresh budget on every owner login.
                credential.global_failures, credential.global_window_started_at, credential.global_locked_until = 0, None, None
            if credential.email_verified_at is None:
                return self._send_verification(session, user, rotate=True)
            identity = self._ensure_identity(session, user)
            if device_id is None:
                identity = replace(identity, device_token=self._issue_device(session, user.id, now))
            return identity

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
        """Server-side account creation for tests/fixtures; no production caller (the install-time admin signs up
        through ``register_account``). The caller owns policy about ``verified``."""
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
            # Same lock order as login (credential, then token) so the two can never deadlock.
            owner = session.scalar(
                select(LocalAuthToken.user_id).where(
                    LocalAuthToken.selector_hash == self._selector_hash(token[:_TOKEN_MAX_LENGTH]), LocalAuthToken.purpose == "verify"
                )
            )
            if owner is not None:
                session.execute(select(LocalCredential.user_id).where(LocalCredential.user_id == owner).with_for_update())
            row = self._consume_code(session, token, "verify", code, _BAD_CODE)
            user = session.get(User, row.user_id)
            credential = session.get(LocalCredential, row.user_id)
            if user is None or credential is None:
                raise AuthenticationRejected(_BAD_CODE)
            credential.email_verified_at = datetime.now(UTC)
            identity = self._ensure_identity(session, user)
            # The pending cookie exists only after a correct password, so this browser has just proven the account.
            return replace(identity, device_token=self._issue_device(session, user.id, datetime.now(UTC)))

    def resend_verification(self, *, verification_id: str) -> None:
        try:
            row_id = UUID(verification_id.removeprefix("email_verification_"))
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
        """Always succeeds after one DB round-trip and never touches the mail provider in the request."""
        with self._transaction() as session:
            found = self._credential_for_email(session, canonical_email(email))
            if found is not None:
                self._send_reset(session, found[0])

    def confirm_password_reset(self, *, token: str, password: str) -> str:
        check_password_policy(password)
        with self._transaction() as session:
            row = self._consume_code(session, token.strip(), "reset", None, _BAD_RESET)
            credential = session.get(LocalCredential, row.user_id)
            user = session.get(User, row.user_id)
            if credential is None or user is None:
                raise AuthenticationRejected(_BAD_RESET)
            credential.password_hash = hash_password(password)
            credential.updated_at = datetime.now(UTC)
            session.execute(delete(LocalLoginFailure).where(LocalLoginFailure.user_id == user.id))
            session.execute(delete(LocalDevice).where(LocalDevice.user_id == user.id))  # a reset forgets every browser
            credential.global_failures, credential.global_window_started_at, credential.global_locked_until = 0, None, None
            if credential.email_verified_at is None:
                credential.email_verified_at = datetime.now(UTC)  # the code reached the mailbox
            self._ensure_identity(session, user)
            IdentityService(session).revoke_user_sessions(user_id=user.id)
            return str(user.id)
