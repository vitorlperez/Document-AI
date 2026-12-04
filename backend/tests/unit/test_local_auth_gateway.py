import hashlib
import hmac
import logging
import re
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.models import Base
from app.identity import local_gateway
from app.identity.auth import (
    AuthenticationRejected,
    AuthenticationUnavailable,
    IdentityService,
    PendingEmailVerification,
    VerifiedIdentity,
)
from app.identity.local_gateway import (
    LocalAuthGateway,
    _aware,
    _client_hash,
    _InlineExecutor,
    hash_password,
    verify_password,
)
from app.identity.models import (
    AuthIdentity,
    LocalAuthToken,
    LocalCredential,
    LocalDevice,
    LocalLoginFailure,
    User,
    UserSession,
)

PASSWORD = "correct horse battery"
TEST_SECRET_KEY = "unit-test-secret-key-0123456789abcdef0123456789"


class CapturingEmail:
    def __init__(self) -> None:
        self.messages: list[dict[str, str]] = []

    def send_email(self, *, recipient: str, subject: str, html: str, text: str | None = None) -> bool:
        self.messages.append({"recipient": recipient, "subject": subject, "text": text or html})
        return True


@pytest.fixture()
def env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    email = CapturingEmail()
    yield LocalAuthGateway(session_factory=factory, email_delivery=email, executor=_InlineExecutor(), secret_key=TEST_SECRET_KEY), factory, email
    engine.dispose()


def login(gateway, email="owner@example.test", password=PASSWORD):
    return gateway.authenticate_password(email=email, password=password, ip_address=None, user_agent=None)


def mint(gateway, email="owner@example.test", verified=True):
    return gateway.create_account(email=email, password=PASSWORD, verified=verified)


def test_hash_is_not_the_password_and_carries_versioned_parameters():
    stored = hash_password(PASSWORD)
    assert PASSWORD not in stored
    assert stored.startswith("scrypt$v1$n=32768,r=8,p=1$")
    assert len(stored.split("$")[3]) == 24  # 16-byte salt, base64
    assert stored != hash_password(PASSWORD)  # random salt
    assert verify_password(PASSWORD, stored) and not verify_password(PASSWORD + "x", stored)
    assert not verify_password(PASSWORD, "scrypt$v1$n=3,r=8,p=1$AAAA$AAAA") and not verify_password(PASSWORD, "garbage")


def test_correct_login_emits_local_identity_and_wrong_password_is_rejected(env):
    gateway, factory, _ = env
    user_id = mint(gateway)
    identity = login(gateway)
    assert identity == VerifiedIdentity(provider="local", subject=str(user_id), email="owner@example.test")
    with factory() as session:
        assert IdentityService(session).establish_identity(identity).id == user_id
    with pytest.raises(AuthenticationRejected):
        login(gateway, password="wrong password!!")


def test_unknown_email_gets_the_same_error_and_still_pays_for_scrypt(env, monkeypatch):
    gateway, _, _ = env
    mint(gateway)
    calls = []
    real = local_gateway.scrypt
    monkeypatch.setattr(local_gateway, "scrypt", lambda *a, **k: calls.append(1) or real(*a, **k))
    with pytest.raises(AuthenticationRejected) as wrong:
        login(gateway, password="wrong password!!")
    known_calls = len(calls)
    with pytest.raises(AuthenticationRejected) as unknown:
        login(gateway, email="nobody@example.test")
    assert str(wrong.value) == str(unknown.value)
    assert known_calls >= 1 and len(calls) - known_calls >= 1


def test_oversized_password_is_rejected_before_scrypt(env, monkeypatch):
    gateway, _, _ = env
    monkeypatch.setattr(local_gateway, "scrypt", lambda *a, **k: pytest.fail("scrypt must not run"))
    with pytest.raises(AuthenticationRejected):
        login(gateway, password="x" * 1025)
    with pytest.raises(AuthenticationRejected):
        gateway.confirm_password_reset(token="a.b", password="é" * 600)


def test_backoff_is_per_account_and_client_so_the_owner_is_never_locked_out(env):
    gateway, factory, _ = env
    mint(gateway)
    attacker = {"ip_address": "203.0.113.9", "user_agent": None}
    messages = set()
    for _ in range(5):
        with pytest.raises(AuthenticationRejected) as error:
            gateway.authenticate_password(email="owner@example.test", password="wrong password!!", **attacker)
        messages.add(str(error.value))
    with pytest.raises(AuthenticationRejected) as backed_off:  # right password, but this client is in backoff
        gateway.authenticate_password(email="owner@example.test", password=PASSWORD, **attacker)
    assert messages == {str(backed_off.value)}
    owner = gateway.authenticate_password(email="owner@example.test", password=PASSWORD, ip_address="198.51.100.7", user_agent=None)
    assert owner.provider == "local"  # the owner, from another address, is unaffected
    with factory() as session:
        row = session.scalars(select(LocalLoginFailure)).one()
        assert row.failed_attempts == 5 and row.locked_until is not None
        row.locked_until = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()
    assert gateway.authenticate_password(email="owner@example.test", password=PASSWORD, **attacker).provider == "local"


def test_account_wide_layer_stops_guessing_spread_over_many_addresses(env):
    """Auditor PoC: 100 addresses x 4 guesses never hit the per-address backoff; the account layer must."""
    gateway, factory, _ = env
    mint(gateway)
    rejected = set()
    for n in range(100):
        for _ in range(4):
            with pytest.raises(AuthenticationRejected) as error:
                gateway.authenticate_password(email="owner@example.test", password="wrong password!!", ip_address=f"198.51.100.{n}", user_agent=None)
            rejected.add(str(error.value))
    with factory() as session:
        credential = session.scalars(select(LocalCredential)).one()
        assert not session.scalars(select(LocalLoginFailure).where(LocalLoginFailure.locked_until.is_not(None))).all()
        assert credential.global_failures >= 20 and credential.global_locked_until is not None
        assert _aware(credential.global_locked_until) - datetime.now(UTC) <= timedelta(minutes=15)
    with pytest.raises(AuthenticationRejected) as locked:  # even the right password, from an address never seen
        gateway.authenticate_password(email="owner@example.test", password=PASSWORD, ip_address="192.0.2.99", user_agent=None)
    assert rejected == {str(locked.value)}  # same answer as a wrong password: no oracle
    with factory() as session:  # the delay expires: the owner gets in and both layers reset
        credential = session.scalars(select(LocalCredential)).one()
        credential.global_locked_until = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()
    assert gateway.authenticate_password(email="owner@example.test", password=PASSWORD, ip_address="192.0.2.99", user_agent=None).provider == "local"
    with factory() as session:
        credential = session.scalars(select(LocalCredential)).one()
        assert (credential.global_failures, credential.global_locked_until) == (0, None)


def test_account_wide_delay_doubles_and_is_capped_and_window_rolls_over(env):
    gateway, factory, _ = env
    user_id = mint(gateway)
    now = datetime.now(UTC)
    with factory() as session:
        for _ in range(24):
            LocalAuthGateway._record_failure(session, user_id, "c", now)
        session.commit()
        credential = session.scalars(select(LocalCredential)).one()
        assert credential.global_failures == 24
        assert timedelta(minutes=15) >= _aware(credential.global_locked_until) - now >= timedelta(minutes=15) - timedelta(seconds=1)
        credential.global_window_started_at = now - timedelta(hours=25)
        session.commit()
        LocalAuthGateway._record_failure(session, user_id, "c", now)
        session.commit()
        assert session.scalars(select(LocalCredential)).one().global_failures == 1  # 24 h window rolled over


def test_ipv6_clients_collapse_to_their_slash_64():
    assert _client_hash("2001:db8::1") == _client_hash("2001:db8::ffff:2")
    assert _client_hash("2001:db8::1") != _client_hash("2001:db9::1")
    assert _client_hash("198.51.100.1") != _client_hash("198.51.100.2")


def test_exhausted_code_budget_has_its_own_message(env):
    gateway, _, email = env
    mint(gateway, verified=False)
    pending = login(gateway)
    code = re.search(r"é (\d{6})", email.messages[-1]["text"]).group(1)
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(5):
        with pytest.raises(AuthenticationRejected):
            gateway.verify_email(token=pending.token, code=wrong, ip_address=None, user_agent=None)
    with pytest.raises(AuthenticationRejected, match="Muitas tentativas com este código"):
        gateway.verify_email(token=pending.token, code=code, ip_address=None, user_agent=None)


def test_failure_counter_increments_atomically_and_delay_grows(env):
    gateway, factory, _ = env
    user_id = mint(gateway)
    with factory() as session:
        for _ in range(7):
            LocalAuthGateway._record_failure(session, user_id, "client", datetime.now(UTC))
        session.commit()
        row = session.scalars(select(LocalLoginFailure)).one()
        assert row.failed_attempts == 7
        assert _aware(row.locked_until) - datetime.now(UTC) > timedelta(minutes=1)  # 30s * 2**2 = 2 min


def reset_token(gateway, email_port, email="owner@example.test"):
    gateway.request_password_reset(email=email)
    return _mailed_reset_token(email_port)


def test_reset_sets_password_revokes_sessions_and_token_is_single_use(env):
    gateway, factory, email = env
    user_id = mint(gateway)
    with factory() as session:
        service = IdentityService(session)
        service.create_session(user_id=user_id, ttl_hours=1)
        session.commit()
    token = reset_token(gateway, email)
    new_password = "a brand new passphrase"
    assert gateway.confirm_password_reset(token=token, password=new_password) == str(user_id)
    with factory() as session:
        assert all(row.revoked_at is not None for row in session.scalars(select(UserSession)))
    assert login(gateway, password=new_password).provider == "local"
    with pytest.raises(AuthenticationRejected):
        login(gateway)  # old password is gone
    with pytest.raises(AuthenticationRejected):
        gateway.confirm_password_reset(token=token, password="yet another passphrase")  # reused


def test_reset_rejects_short_password_with_a_clear_message_and_unknown_email_is_silent(env):
    gateway, _, email = env
    mint(gateway)
    token = reset_token(gateway, email)
    with pytest.raises(AuthenticationRejected, match="entre 8 e 1024"):
        gateway.confirm_password_reset(token=token, password="short")
    assert gateway.confirm_password_reset(token=token, password="8chars!!")  # the route/UI contract: 8 is enough
    gateway.request_password_reset(email="nobody@example.test")
    assert len(email.messages) == 1  # nothing sent, nothing raised


def test_tokens_are_stored_only_as_keyed_hashes_and_expire(env):
    gateway, factory, email = env
    mint(gateway)
    token = reset_token(gateway, email)
    assert len(token) == 43  # secrets.token_urlsafe(32): 256 bits, no 6-digit code in a reset link
    with factory() as session:
        row = session.scalars(select(LocalAuthToken)).one()
        assert row.purpose == "reset" and token not in row.selector_hash and len(row.selector_hash) == 64
        assert row.selector_hash != hashlib.sha256(token.encode()).hexdigest()  # keyed: plain sha256 does not match
        assert row.code_hash is None
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()
    with pytest.raises(AuthenticationRejected):
        gateway.confirm_password_reset(token=token, password="a brand new passphrase")


def test_verification_code_hash_is_keyed_so_plain_sha256_does_not_match(env):
    gateway, factory, email = env
    mint(gateway, verified=False)
    login(gateway)
    code = re.search(r"é (\d{6})", email.messages[-1]["text"]).group(1)
    with factory() as session:
        row = session.scalars(select(LocalAuthToken)).one()
        assert len(row.code_hash) == 64
        for candidate in (code, f"{row.selector_hash}:verify:{code}", f"{row.id}:verify:{code}", f"verify:{code}"):
            assert row.code_hash != hashlib.sha256(candidate.encode()).hexdigest()


def test_a_different_secret_key_changes_every_stored_hash_and_rejects_old_tokens(env):
    gateway, factory, email = env
    mint(gateway)
    token = reset_token(gateway, email)
    other = LocalAuthGateway(session_factory=factory, email_delivery=email, executor=_InlineExecutor(), secret_key="x" * 40)
    with pytest.raises(AuthenticationRejected):
        other.confirm_password_reset(token=token, password="a brand new passphrase")
    assert gateway.confirm_password_reset(token=token, password="a brand new passphrase")


def test_missing_or_short_secret_key_fails_closed(env):
    _, factory, email = env
    for key in (None, "short"):
        bare = LocalAuthGateway(session_factory=factory, email_delivery=email, executor=_InlineExecutor(), secret_key=key)
        with pytest.raises(AuthenticationUnavailable):
            bare.register_account(email="a@example.test", ip_address=None, user_agent=None)
        with pytest.raises(AuthenticationUnavailable):
            bare.confirm_password_reset(token="x" * 43, password="a brand new passphrase")
    assert not email.messages


def backdate(factory, **fields):
    with factory() as session:
        row = session.scalars(select(LocalAuthToken).where(LocalAuthToken.purpose == "reset")).one()
        for name, delta in fields.items():
            setattr(row, name, getattr(row, name) - delta)
        session.commit()


def test_reissued_reset_link_kills_the_old_one(env):
    gateway, factory, email = env
    mint(gateway)
    token = reset_token(gateway, email)
    backdate(factory, issued_at=timedelta(minutes=2))
    new_token = reset_token(gateway, email)
    assert new_token != token
    with pytest.raises(AuthenticationRejected):
        gateway.confirm_password_reset(token=token, password="a brand new passphrase")  # old link is dead
    assert gateway.confirm_password_reset(token=new_token, password="a brand new passphrase")


def test_reissue_does_not_refill_the_guess_budget(env):
    """Auditor PoC: re-issuing used to reset attempts, so one old code meant unlimited guesses (now: verification)."""
    gateway, factory, email = env
    mint(gateway, verified=False)
    pending = login(gateway)
    code = re.search(r"é (\d{6})", email.messages[-1]["text"]).group(1)
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(5):
        with pytest.raises(AuthenticationRejected):
            gateway.verify_email(token=pending.token, code=wrong, ip_address=None, user_agent=None)
    with pytest.raises(AuthenticationRejected):
        gateway.verify_email(token=pending.token, code=code, ip_address=None, user_agent=None)  # budget spent: even the right code
    with factory() as session:
        row = session.scalars(select(LocalAuthToken)).one()
        row.issued_at = row.issued_at - timedelta(minutes=2)
        session.commit()
    gateway.resend_verification(verification_id=pending.verification_id)  # new code, same cookie
    new_code = re.search(r"é (\d{6})", email.messages[-1]["text"]).group(1)
    with pytest.raises(AuthenticationRejected):  # attempts were NOT reset by the re-issue
        gateway.verify_email(token=pending.token, code=new_code, ip_address=None, user_agent=None)
    with factory() as session:
        assert session.scalars(select(LocalAuthToken)).one().attempts >= 5
        row = session.scalars(select(LocalAuthToken)).one()
        row.window_started_at = row.window_started_at - timedelta(minutes=16)
        session.commit()
    assert gateway.verify_email(token=pending.token, code=new_code, ip_address=None, user_agent=None).provider == "local"


def test_a_new_login_rotates_the_pending_cookie_and_kills_the_old_one(env):
    gateway, _, email = env
    mint(gateway, verified=False)
    first = login(gateway)
    code = re.search(r"é (\d{6})", email.messages[-1]["text"]).group(1)
    second = login(gateway)  # inside the cooldown: no new mail, but the browser gets a fresh cookie secret
    assert second.token != first.token and len(email.messages) == 1
    with pytest.raises(AuthenticationRejected):
        gateway.verify_email(token=first.token, code=code, ip_address=None, user_agent=None)
    assert gateway.verify_email(token=second.token, code=code, ip_address=None, user_agent=None).provider == "local"


def test_reissue_is_rate_limited_by_cooldown_and_hourly_budget(env):
    gateway, factory, email = env
    mint(gateway)
    gateway.request_password_reset(email="owner@example.test")
    gateway.request_password_reset(email="owner@example.test")  # within the cooldown: silently skipped
    assert len(email.messages) == 1
    for _ in range(10):
        backdate(factory, issued_at=timedelta(minutes=2))
        gateway.request_password_reset(email="owner@example.test")
    assert len(email.messages) == 5  # MAX_CODE_ISSUES per window


def test_reset_answers_alike_even_when_the_mail_provider_fails(env):
    gateway, factory, _ = env
    mint(gateway)

    class Broken:
        def send_email(self, **kwargs):
            raise RuntimeError("provider down: owner@example.test 123456")

    broken = LocalAuthGateway(session_factory=factory, email_delivery=Broken(), executor=_InlineExecutor(), secret_key=TEST_SECRET_KEY)
    broken.request_password_reset(email="owner@example.test")  # exists: no error
    broken.request_password_reset(email="nobody@example.test")  # unknown: same
    broken.register_account(email="owner@example.test", ip_address=None, user_agent=None)


def test_email_link_targets_the_login_page_the_frontend_reads(env):
    _, factory, email = env
    gateway = LocalAuthGateway(session_factory=factory, email_delivery=email, app_url="https://app.example.com/", executor=_InlineExecutor(), secret_key=TEST_SECRET_KEY)
    gateway.register_account(email="new@example.com", ip_address=None, user_agent=None)
    token = _mailed_reset_token(email)
    assert f"https://app.example.com/login?token={token}" in email.messages[-1]["text"]
    assert "/reset-password" not in email.messages[-1]["text"]


def test_unverified_account_must_verify_with_a_one_time_code(env):
    gateway, factory, email = env
    user_id = mint(gateway, verified=False)
    pending = login(gateway)
    assert isinstance(pending, PendingEmailVerification)
    code = re.search(r"é (\d{6})", email.messages[-1]["text"]).group(1)
    with pytest.raises(AuthenticationRejected):
        gateway.verify_email(token=pending.token, code="12345" if code != "12345" else "54321", ip_address=None, user_agent=None)
    assert pending.verification_id.startswith("email_verification_")  # shape the route's signed context requires
    gateway.resend_verification(verification_id=pending.verification_id)
    code = re.search(r"é (\d{6})", email.messages[-1]["text"]).group(1)
    assert code  # (resend inside the cooldown keeps the mailed code; it must still verify)
    identity = gateway.verify_email(token=pending.token, code=code, ip_address=None, user_agent=None)
    assert identity.provider == "local" and identity.subject == str(user_id)
    with pytest.raises(AuthenticationRejected):
        gateway.verify_email(token=pending.token, code=code, ip_address=None, user_agent=None)  # single use
    assert login(gateway).subject == str(user_id)
    with factory() as session:
        assert session.scalar(select(AuthIdentity).where(AuthIdentity.provider == "local")) is not None


def test_register_creates_no_password_and_answers_alike_for_existing_addresses(env):
    gateway, factory, email = env
    gateway.register_account(email="New@Example.Test", ip_address=None, user_agent=None)
    mint(gateway, email="taken@example.test")
    gateway.register_account(email="taken@example.test", ip_address=None, user_agent=None)
    assert [m["recipient"] for m in email.messages] == ["new@example.test", "taken@example.test"]
    with factory() as session:
        assert session.scalar(select(LocalCredential).join(User).where(User.email == "new@example.test")).password_hash is None
    with pytest.raises(AuthenticationRejected):
        login(gateway, email="new@example.test")


def test_secrets_are_never_logged_and_unconfigured_email_never_changes_the_answer(env, caplog):
    gateway, factory, email = env
    mint(gateway)
    caplog.set_level(logging.DEBUG)
    token = reset_token(gateway, email)
    with pytest.raises(AuthenticationRejected):
        login(gateway, password="wrong password!!")
    assert PASSWORD not in caplog.text and token not in caplog.text and "wrong password" not in caplog.text
    silent = LocalAuthGateway(session_factory=factory, email_delivery=None, executor=_InlineExecutor(), secret_key=TEST_SECRET_KEY)
    silent.register_account(email="x@example.test", ip_address=None, user_agent=None)  # same 200, error is logged
    assert "no e-mail delivery configured" in caplog.text


def lock_account_globally(gateway, email="owner@example.test", requests=119):
    for n in range(requests):
        with pytest.raises(AuthenticationRejected):
            gateway.authenticate_password(email=email, password="wrong password!!", ip_address=f"10.{n // 250}.{n % 250}.1", user_agent=None)


def known_device(gateway, ip="198.51.100.7"):
    """Log in once and return the device cookie value the route would set."""
    identity = gateway.authenticate_password(email="owner@example.test", password=PASSWORD, ip_address=ip, user_agent=None)
    assert identity.device_token and identity.device_token not in repr(identity)
    return identity.device_token


def test_failure_path_never_overflows_and_counters_persist_after_200_failures(env):
    gateway, factory, _ = env
    user_id = mint(gateway)
    with factory() as session:
        for _ in range(200):
            LocalAuthGateway._record_failure(session, user_id, "same-ip", datetime.now(UTC))
        session.commit()
    with factory() as session:
        failure = session.scalars(select(LocalLoginFailure)).one()
        credential = session.scalars(select(LocalCredential)).one()
        assert failure.failed_attempts == 200 and credential.global_failures == 200
        assert _aware(failure.locked_until) - datetime.now(UTC) <= timedelta(minutes=15)
        assert _aware(credential.global_locked_until) - datetime.now(UTC) <= timedelta(minutes=15)
    with pytest.raises(AuthenticationRejected):  # still the generic answer, not a 500
        gateway.authenticate_password(email="owner@example.test", password="wrong password!!", ip_address="203.0.113.1", user_agent=None)


def test_owner_with_device_cookie_is_not_blocked_by_an_attacker_rotating_addresses(env):
    gateway, factory, _ = env
    mint(gateway)
    device = known_device(gateway)
    lock_account_globally(gateway)  # 119 requests from rotating IPs: the account-wide layer engages
    with factory() as session:
        assert session.scalars(select(LocalCredential)).one().global_locked_until is not None
    with pytest.raises(AuthenticationRejected):  # a stranger (no cookie), even with the right password
        gateway.authenticate_password(email="owner@example.test", password=PASSWORD, ip_address="192.0.2.50", user_agent=None)
    owner = gateway.authenticate_password(
        email="owner@example.test", password=PASSWORD, ip_address="192.0.2.51", user_agent=None, device_token=device
    )
    assert owner.provider == "local" and owner.device_token is None  # known device: no new cookie


def test_device_cookie_of_another_account_or_tampered_does_not_exempt(env):
    gateway, _, _ = env
    mint(gateway)
    mint(gateway, email="other@example.test")
    other = gateway.authenticate_password(email="other@example.test", password=PASSWORD, ip_address="198.51.100.9", user_agent=None).device_token
    own = known_device(gateway)
    lock_account_globally(gateway)
    device_id, secret = own.split(".")
    for bad in (other, f"{device_id}.{secret[:-1]}x", f"{device_id}.", "garbage", f"{uuid4()}.{secret}", "x" * 500):
        with pytest.raises(AuthenticationRejected):
            gateway.authenticate_password(email="owner@example.test", password=PASSWORD, ip_address="192.0.2.60", user_agent=None, device_token=bad)


def test_known_device_has_its_own_backoff_and_does_not_feed_the_account_layer(env):
    gateway, factory, _ = env
    mint(gateway)
    device = known_device(gateway)
    for _ in range(5):
        with pytest.raises(AuthenticationRejected):
            gateway.authenticate_password(email="owner@example.test", password="wrong password!!", ip_address="192.0.2.70", user_agent=None, device_token=device)
    with factory() as session:
        assert session.scalars(select(LocalCredential)).one().global_failures == 0
        failure = session.scalars(select(LocalLoginFailure)).one()
        assert failure.client_hash.startswith("dev:") and failure.locked_until is not None
    with pytest.raises(AuthenticationRejected):  # this device is backed off, even with the right password
        gateway.authenticate_password(email="owner@example.test", password=PASSWORD, ip_address="192.0.2.70", user_agent=None, device_token=device)


def test_device_expires_and_a_password_reset_forgets_every_device(env):
    gateway, factory, email = env
    mint(gateway)
    device = known_device(gateway)
    lock_account_globally(gateway)
    with factory() as session:
        row = session.scalars(select(LocalDevice)).one()
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()
    with pytest.raises(AuthenticationRejected):
        gateway.authenticate_password(email="owner@example.test", password=PASSWORD, ip_address="192.0.2.80", user_agent=None, device_token=device)
    fresh = known_device_after_unlock(gateway, factory)
    token = reset_token(gateway, email)
    gateway.confirm_password_reset(token=token, password="a brand new passphrase")
    with factory() as session:
        assert session.scalars(select(LocalDevice)).all() == []
    assert fresh  # (cookie issued before the reset is now dead; the row is gone)


def known_device_after_unlock(gateway, factory):
    with factory() as session:
        credential = session.scalars(select(LocalCredential)).one()
        credential.global_locked_until = None
        session.commit()
    return known_device(gateway, ip="198.51.100.77")


def test_verification_issues_a_device_cookie(env):
    gateway, _, email = env
    mint(gateway, verified=False)
    pending = login(gateway)
    code = re.search(r"é (\d{6})", email.messages[-1]["text"]).group(1)
    identity = gateway.verify_email(token=pending.token, code=code, ip_address=None, user_agent=None)
    assert identity.device_token


def test_success_from_a_known_device_does_not_reset_the_account_layer_but_a_stranger_success_does(env):
    gateway, factory, _ = env
    mint(gateway)
    device = known_device(gateway)
    lock_account_globally(gateway, requests=25)
    with factory() as session:
        before = session.scalars(select(LocalCredential)).one().global_failures
    assert before >= 20
    gateway.authenticate_password(email="owner@example.test", password=PASSWORD, ip_address="192.0.2.90", user_agent=None, device_token=device)
    with factory() as session:
        assert session.scalars(select(LocalCredential)).one().global_failures == before  # owner login did not refill the attacker's budget
        credential = session.scalars(select(LocalCredential)).one()
        credential.global_locked_until = None
        session.commit()
    gateway.authenticate_password(email="owner@example.test", password=PASSWORD, ip_address="192.0.2.91", user_agent=None)  # no device
    with factory() as session:
        assert session.scalars(select(LocalCredential)).one().global_failures == 0


# -- M2: a read-only copy of the database must not be enough to take over an account ---------------------
def _dump_values(factory) -> list[str]:
    with factory() as session:
        row_values = session.execute(select(*LocalAuthToken.__table__.columns)).all()
    return [str(value) for row in row_values for value in row if value is not None]


def _crack_code_offline(factory, purpose: str) -> tuple[str, str] | None:
    """What an attacker with only the database dump can do: try every 6-digit code against every stored hash,
    salted with any value found in the same row (the old scheme used the row's selector as salt)."""
    values = _dump_values(factory)
    hashes = {v for v in values if len(v) == 64 and all(c in "0123456789abcdef" for c in v)}
    # Row values that could serve as a salt (timestamps and counters are skipped: the old scheme salted with the selector).
    salts = {v for v in values if 16 <= len(v) <= 64 and ":" not in v and " " not in v}
    for n in range(10**6):
        code = f"{n:06d}"
        if hashlib.sha256(code.encode()).hexdigest() in hashes:
            return "", code
        for salt in salts:
            if hashlib.sha256(f"{salt}:{purpose}:{code}".encode()).hexdigest() in hashes:
                return salt, code
    return None


def _mailed_reset_token(email_port) -> str:
    return re.search(r"senha: (\S+)\. Ele", email_port.messages[-1]["text"]).group(1)


def test_database_dump_holds_neither_reset_secret_nor_selector(env):
    gateway, factory, email = env
    mint(gateway)
    gateway.request_password_reset(email="owner@example.test")
    token = _mailed_reset_token(email)
    values = _dump_values(factory)
    for piece in {token, *token.split(".")}:
        assert not any(piece in value for value in values), "the mailed secret (or half of it) sits in the database"


def test_verification_code_cannot_be_rebuilt_from_the_dump_and_the_dump_cannot_forge_a_login(env):
    gateway, factory, email = env
    mint(gateway, verified=False)
    pending = login(gateway)
    assert isinstance(pending, PendingEmailVerification)
    cracked = _crack_code_offline(factory, "verify")
    assert cracked is None, "6-digit code recovered from the dump without any secret"
    values = _dump_values(factory)
    assert not any(pending.token in value for value in values), "the pending-cookie secret sits in the database"
    code = re.search(r"é (\d{6})", email.messages[-1]["text"]).group(1)
    assert gateway.verify_email(token=pending.token, code=code, ip_address=None, user_agent=None).provider == "local"


def test_the_gateway_ignores_the_process_environment_for_its_key(env, monkeypatch):
    """Single source of truth is Settings: a stray SECRET_KEY in the environment must not pepper the tokens."""
    _, factory, email = env
    monkeypatch.setenv("SECRET_KEY", TEST_SECRET_KEY)
    unconfigured = LocalAuthGateway(session_factory=factory, email_delivery=email, executor=_InlineExecutor())
    with pytest.raises(AuthenticationUnavailable):
        unconfigured.register_account(email="a@example.test", ip_address=None, user_agent=None)


def test_device_cookie_secret_is_stored_as_a_keyed_hash_with_its_own_label(env):
    gateway, factory, _ = env
    mint(gateway)
    cookie = login(gateway).device_token
    _, _, secret = cookie.partition(".")
    with factory() as session:
        stored = session.scalars(select(LocalDevice)).one().secret_hash
    assert stored != hashlib.sha256(secret.encode()).hexdigest()  # a plain digest would verify offline
    assert stored == hmac.new(gateway._key("device"), secret.encode(), hashlib.sha256).hexdigest()
    assert gateway._key("device") not in (gateway._key("selector"), gateway._key("code"))  # one label per use
