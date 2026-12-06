"""T12: SSO OIDC (ee/auth/oidc.py) com IdP fake: discovery e token via httpx.MockTransport, JWKS com chave RSA do teste."""

import base64
import io
import json
import time
import urllib.error
from hashlib import sha256
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.models import Base
from app.identity.auth import (
    AuthenticationRateLimited,
    AuthenticationRejected,
    AuthenticationUnavailable,
    IdentityService,
    VerifiedIdentity,
)
from app.identity.models import AuthIdentity, InstanceSetting, User
from app.organizations.models import Membership, MembershipInvitation, MembershipRole, Organization
from ee.auth.oidc import OIDCAuthGateway

ISSUER = "https://idp.example.com"
CLIENT_ID = "client-1"
REDIRECT = "https://app.example.com/api/auth/callback"
SECRET_KEY = "test-secret-key-0123456789abcdef0123456789"
BOOTSTRAP = "admin@example.com"
STATE = "state-" + "x" * 40


def _rsa() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


SIGNING_KEY, OTHER_KEY = _rsa(), _rsa()


class FakeJWKS:
    """Substitui PyJWKClient: devolve sempre a chave pública do IdP fake."""

    def __init__(self, uri: str):
        self.uri = uri

    def get_signing_key_from_jwt(self, token: str):
        class Key:
            key = SIGNING_KEY.public_key()

        return Key()


class Idp:
    """Estado do IdP fake: o que o endpoint de token devolve e o que recebeu."""

    def __init__(self):
        self.id_token: str | None = None
        self.token_status = 200
        self.token_requests: list[dict[str, str]] = []
        self.discovery_hits = 0
        self.discovery_issuer = ISSUER
        self.authorization_endpoint = f"{ISSUER}/authorize"

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/.well-known/openid-configuration"):
            self.discovery_hits += 1
            return httpx.Response(200, json={
                "issuer": self.discovery_issuer, "authorization_endpoint": self.authorization_endpoint,
                "token_endpoint": f"{ISSUER}/token", "jwks_uri": f"{ISSUER}/jwks"})
        if request.url.path == "/token":
            self.token_requests.append({k: v[0] for k, v in parse_qs(request.content.decode()).items()})
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"id_token": self.id_token, "access_token": "unused"})
        return httpx.Response(404)


@pytest.fixture()
def idp() -> Idp:
    return Idp()


@pytest.fixture()
def factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    Base.metadata.drop_all(engine)
    engine.dispose()


def make_gateway(idp: Idp, factory, **overrides) -> OIDCAuthGateway:
    options = {
        "issuer": ISSUER, "client_id": CLIENT_ID, "client_secret": "client-secret", "redirect_uri": REDIRECT,
        "scopes": "openid email profile", "secret_key": SECRET_KEY, "session_factory": factory,
        "bootstrap_admin_email": BOOTSTRAP, "environment": "production",
        "http_client": httpx.Client(transport=httpx.MockTransport(idp.handler)), "jwks_client_factory": FakeJWKS,
    }
    return OIDCAuthGateway(**{**options, **overrides})


def nonce_of(gateway: OIDCAuthGateway, state: str = STATE) -> str:
    return parse_qs(urlparse(gateway.authorization_url(state=state)).query)["nonce"][0]


def sign(claims: dict, *, key=SIGNING_KEY, algorithm: str = "RS256") -> str:
    return jwt.encode(claims, key, algorithm=algorithm, headers={"kid": "k1"})


def claims_for(gateway: OIDCAuthGateway, **over) -> dict:
    now = int(time.time())
    base = {"iss": ISSUER, "aud": CLIENT_ID, "sub": "sub-1", "email": "ana@example.com", "email_verified": True,
            "nonce": nonce_of(gateway), "iat": now, "exp": now + 300}
    return {**base, **over}


def login(gateway: OIDCAuthGateway, idp: Idp, **over) -> VerifiedIdentity:
    idp.id_token = sign(claims_for(gateway, **over))
    return gateway.exchange_code(code="code-1", state=STATE)


def add_user(factory, email: str) -> User:
    with factory.begin() as session:
        user = User(email=email)
        session.add(user)
        session.flush()
        return user


def add_invitation(factory, email: str, **over) -> None:
    from datetime import UTC, datetime, timedelta

    with factory.begin() as session:
        owner, organization = User(email="owner@example.com"), Organization(name="Acme")
        session.add_all([owner, organization])
        session.flush()
        session.add(MembershipInvitation(
            organization_id=organization.id, email=email, role=MembershipRole.MEMBER, token_hash=sha256(email.encode()).hexdigest(),
            invited_by_user_id=owner.id, expires_at=datetime.now(UTC) + timedelta(days=1), **over))


def count(factory, model) -> int:
    with factory() as session:
        return session.scalar(select(func.count()).select_from(model))


# -- URL de autorização, PKCE e discovery -------------------------------------------------------------------------
def test_authorization_url_has_pkce_s256_nonce_and_state(idp, factory):
    gateway = make_gateway(idp, factory)
    query = parse_qs(urlparse(gateway.authorization_url(state=STATE)).query)
    verifier = gateway.code_verifier(STATE)
    assert len(verifier) == 43 and verifier.isascii()  # base64url do HMAC-SHA256 sem padding
    assert query["code_challenge_method"] == ["S256"]
    expected = base64.urlsafe_b64encode(sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert query["code_challenge"] == [expected]
    # o IdP recebe só HMAC(R); o segredo R (STATE aqui) fica no cookie do navegador
    assert query["state"] == [gateway.login_state(STATE)] and STATE not in gateway.authorization_url(state=STATE)
    assert query["nonce"] == [gateway.nonce(STATE)]
    assert query["response_type"] == ["code"] and query["client_id"] == [CLIENT_ID] and query["redirect_uri"] == [REDIRECT]
    assert query["scope"] == ["openid email profile"]
    assert "code_verifier" not in query and verifier not in gateway.authorization_url(state=STATE)


def test_verifier_nonce_and_url_state_are_distinct_functions_of_the_secret(idp, factory):
    gateway = make_gateway(idp, factory)
    assert len({gateway.login_state(STATE), gateway.code_verifier(STATE), gateway.nonce(STATE), STATE}) == 4
    # quem só tem o state da URL não deriva o verifier nem o nonce do login
    url_state = gateway.login_state(STATE)
    assert gateway.code_verifier(url_state) != gateway.code_verifier(STATE) and gateway.nonce(url_state) != gateway.nonce(STATE)


def test_verifier_and_nonce_depend_on_state_and_secret_key(idp, factory):
    a, b = make_gateway(idp, factory), make_gateway(idp, factory, secret_key="another-secret-key-0123456789abcdef012345")
    assert a.code_verifier("s1") != a.code_verifier("s2") and a.nonce("s1") != a.code_verifier("s1")
    assert a.code_verifier("s1") != b.code_verifier("s1")


def test_force_reauthentication_asks_the_idp_for_credentials_again(idp, factory):
    url = make_gateway(idp, factory).authorization_url(state=STATE, max_age=0)
    assert parse_qs(urlparse(url).query)["prompt"] == ["login"]


def test_discovery_is_lazy_cached_and_issuer_checked(idp, factory):
    gateway = make_gateway(idp, factory)
    assert idp.discovery_hits == 0
    gateway.authorization_url(state="a")
    gateway.authorization_url(state="b")
    assert idp.discovery_hits == 1
    idp.discovery_issuer = "https://evil.example.com"
    with pytest.raises(AuthenticationUnavailable, match="issuer mismatch"):
        make_gateway(idp, factory).authorization_url(state="a")


# -- troca de code e validação do id_token ------------------------------------------------------------------------
def test_token_request_carries_the_pkce_verifier_and_client_credentials(idp, factory):
    gateway = make_gateway(idp, factory)
    add_invitation(factory, "ana@example.com")
    login(gateway, idp)
    (sent,) = idp.token_requests
    assert sent["grant_type"] == "authorization_code" and sent["code"] == "code-1" and sent["redirect_uri"] == REDIRECT
    assert sent["code_verifier"] == gateway.code_verifier(STATE) and len(sent["code_verifier"]) == 43
    assert sent["client_id"] == CLIENT_ID and sent["client_secret"] == "client-secret"


def test_exchange_without_state_is_rejected_without_calling_the_idp(idp, factory):
    with pytest.raises(AuthenticationRejected):
        make_gateway(idp, factory).exchange_code(code="c")
    assert idp.token_requests == []


@pytest.mark.parametrize("over", [
    {"iss": "https://evil.example.com"},
    {"aud": "another-client"},
    {"aud": [CLIENT_ID, "other"], "azp": "other"},
    {"aud": [CLIENT_ID, "other"]},  # várias audiências sem azp
    {"azp": "another-client"},
    {"nonce": "wrong-nonce"},
    {"nonce": None},
    {"exp": int(time.time()) - 3600},
], ids=["iss", "aud", "azp-errado-multi-aud", "multi-aud-sem-azp", "azp", "nonce", "sem-nonce", "vencido"])
def test_invalid_claims_are_rejected(idp, factory, over):
    gateway = make_gateway(idp, factory)
    add_invitation(factory, "ana@example.com")
    claims = claims_for(gateway)
    claims.update(over)
    claims = {k: v for k, v in claims.items() if v is not None}
    idp.id_token = sign(claims)
    with pytest.raises(AuthenticationRejected):
        gateway.exchange_code(code="c", state=STATE)
    assert count(factory, AuthIdentity) == 0


def test_signature_by_another_key_is_rejected(idp, factory):
    gateway = make_gateway(idp, factory)
    add_invitation(factory, "ana@example.com")
    idp.id_token = sign(claims_for(gateway), key=OTHER_KEY)
    with pytest.raises(AuthenticationRejected):
        gateway.exchange_code(code="c", state=STATE)


def test_alg_none_is_rejected(idp, factory):
    gateway = make_gateway(idp, factory)
    add_invitation(factory, "ana@example.com")
    idp.id_token = jwt.encode(claims_for(gateway), None, algorithm="none")
    with pytest.raises(AuthenticationRejected):
        gateway.exchange_code(code="c", state=STATE)


def test_hs256_signed_with_the_public_key_is_rejected(idp, factory):
    from cryptography.hazmat.primitives import serialization

    gateway = make_gateway(idp, factory)
    add_invitation(factory, "ana@example.com")
    public_pem = SIGNING_KEY.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    forged = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT","kid":"k1"}').rstrip(b"=")
    import hashlib
    import hmac
    import json

    body = base64.urlsafe_b64encode(json.dumps(claims_for(gateway)).encode()).rstrip(b"=")
    mac = base64.urlsafe_b64encode(hmac.new(public_pem, forged + b"." + body, hashlib.sha256).digest()).rstrip(b"=")
    idp.id_token = (forged + b"." + body + b"." + mac).decode()
    with pytest.raises(AuthenticationRejected):
        gateway.exchange_code(code="c", state=STATE)


@pytest.mark.parametrize(("status", "error"), [(400, AuthenticationRejected), (401, AuthenticationRejected),
                                               (429, AuthenticationRateLimited), (503, AuthenticationUnavailable)])
def test_token_endpoint_failures_map_to_typed_errors(idp, factory, status, error):
    idp.token_status = status
    with pytest.raises(error):
        make_gateway(idp, factory).exchange_code(code="c", state=STATE)


def test_unreachable_idp_is_unavailable(factory):
    def boom(request):
        raise httpx.ConnectError("down")

    gateway = make_gateway(Idp(), factory, http_client=httpx.Client(transport=httpx.MockTransport(boom)))
    with pytest.raises(AuthenticationUnavailable):
        gateway.authorization_url(state=STATE)


# -- vínculo de conta ---------------------------------------------------------------------------------------------
def test_invited_new_user_is_created_with_an_oidc_identity(idp, factory):
    gateway = make_gateway(idp, factory)
    add_invitation(factory, "ana@example.com")
    identity = login(gateway, idp)
    assert (identity.provider, identity.subject, identity.email) == ("oidc", "sub-1", "ana@example.com")
    with factory() as session:
        user = IdentityService(session).establish_identity(identity)
        assert user.email == "ana@example.com"
    assert count(factory, AuthIdentity) == 1


def test_existing_invited_user_is_linked_by_verified_email_not_duplicated(idp, factory):
    gateway = make_gateway(idp, factory)
    user = add_user(factory, "ana@example.com")
    add_invitation(factory, "ana@example.com")
    login(gateway, idp, email="Ana@Example.com")
    with factory() as session:
        linked = session.scalar(select(AuthIdentity))
        assert linked.user_id == user.id and linked.provider == "oidc" and linked.provider_subject == "sub-1"
    assert count(factory, User) == 2  # ana + dono do convite


def test_existing_identity_wins_and_new_login_keeps_the_same_user(idp, factory):
    gateway = make_gateway(idp, factory)
    add_invitation(factory, "ana@example.com")
    first = login(gateway, idp)
    with factory() as session:
        user_id = IdentityService(session).establish_identity(first).id
        session.commit()
    # e-mail mudou no IdP e nem está verificado: o vínculo por sub continua valendo (e a entrada segue as regras da instância)
    with factory.begin() as session:
        session.add(Membership(organization_id=session.scalar(select(Organization.id)), user_id=user_id,
                               role=MembershipRole.MEMBER, is_active=True))
    again = login(gateway, idp, email="outro@example.com", email_verified=False)
    assert again.subject == "sub-1"
    assert count(factory, AuthIdentity) == 1


@pytest.mark.parametrize("over", [{"email_verified": False}, {"email_verified": None}, {"email_verified": "false"}],
                         ids=["false", "ausente", "string-false"])
def test_unverified_email_without_link_is_rejected_and_leaves_nothing(idp, factory, over):
    gateway = make_gateway(idp, factory)
    add_user(factory, "ana@example.com")
    add_invitation(factory, "ana@example.com")
    before = count(factory, User)
    claims = claims_for(gateway)
    claims.update(over)
    idp.id_token = sign({k: v for k, v in claims.items() if v is not None})
    with pytest.raises(AuthenticationRejected):
        gateway.exchange_code(code="c", state=STATE)
    assert count(factory, AuthIdentity) == 0 and count(factory, User) == before


def test_entra_xms_edov_counts_as_verified_email(idp, factory):
    gateway = make_gateway(idp, factory)
    add_invitation(factory, "ana@example.com")
    assert login(gateway, idp, email_verified=None, xms_edov=True).subject == "sub-1"


def test_duplicate_email_is_rejected(idp, factory):
    gateway = make_gateway(idp, factory)
    add_user(factory, "ana@example.com")
    add_user(factory, "ana@example.com")
    add_invitation(factory, "ana@example.com")
    with pytest.raises(AuthenticationRejected):
        login(gateway, idp)
    assert count(factory, AuthIdentity) == 0


def test_not_invited_user_is_rejected_without_orphan_user(idp, factory):
    gateway = make_gateway(idp, factory)
    with pytest.raises(AuthenticationRejected):
        login(gateway, idp)
    assert count(factory, User) == 0 and count(factory, AuthIdentity) == 0


def test_existing_user_without_invitation_or_membership_is_rejected_and_not_linked(idp, factory):
    gateway = make_gateway(idp, factory)
    add_user(factory, "ana@example.com")
    with pytest.raises(AuthenticationRejected):
        login(gateway, idp)
    assert count(factory, AuthIdentity) == 0


def test_revoked_invitation_does_not_let_a_new_user_in(idp, factory):
    from datetime import UTC, datetime

    gateway = make_gateway(idp, factory)
    add_invitation(factory, "ana@example.com", revoked_at=datetime.now(UTC))
    with pytest.raises(AuthenticationRejected):
        login(gateway, idp)


def test_bootstrap_admin_enters_and_becomes_the_first_admin(idp, factory):
    gateway = make_gateway(idp, factory)
    identity = login(gateway, idp, email=BOOTSTRAP, sub="admin-sub")
    assert identity.email == BOOTSTRAP
    with factory() as session:
        assert session.scalar(select(InstanceSetting.bootstrap_completed_at)) is not None


def test_bootstrap_email_is_refused_after_the_bootstrap_completed(idp, factory):
    gateway = make_gateway(idp, factory)
    login(gateway, idp, email=BOOTSTRAP, sub="admin-sub")
    with pytest.raises(AuthenticationRejected):
        login(gateway, idp, email="bob@example.com", sub="bob-sub")


# -- licença e superfície de senha --------------------------------------------------------------------------------
def test_license_is_rechecked_on_every_login_step(idp, factory):
    licensed = {"ok": True}
    gateway = make_gateway(idp, factory, edition_check=lambda: licensed["ok"])
    add_invitation(factory, "ana@example.com")
    login(gateway, idp)
    licensed["ok"] = False
    with pytest.raises(AuthenticationUnavailable, match="enterprise license"):
        gateway.authorization_url(state=STATE)
    with pytest.raises(AuthenticationUnavailable, match="enterprise license"):
        gateway.exchange_code(code="c", state=STATE)


def test_password_methods_are_not_supported_and_logout_is_a_noop(idp, factory):
    gateway = make_gateway(idp, factory)
    with pytest.raises(AuthenticationUnavailable, match="not available"):
        gateway.authenticate_password(email="a@b.co", password="x", ip_address=None, user_agent=None)
    with pytest.raises(AuthenticationUnavailable):
        gateway.register_account(email="a@b.co", ip_address=None, user_agent=None)
    with pytest.raises(AuthenticationUnavailable):
        gateway.request_password_reset(email="a@b.co")
    assert gateway.revoke_provider_session(session_id="x") is None
    assert not getattr(gateway, "supports_device_tokens", False)


# -- fábrica (boot) -----------------------------------------------------------------------------------------------
def _settings(monkeypatch, *, issuer=ISSUER, environment="development", features=("sso",), days=100):
    import base64 as b64
    import json
    from datetime import UTC, datetime, timedelta

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    import ee.license.verify as verify_module
    from app.core.config import Settings

    def enc(data: bytes) -> str:
        return b64.urlsafe_b64encode(data).rstrip(b"=").decode()

    key = Ed25519PrivateKey.generate()
    raw_key = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    monkeypatch.setattr(verify_module, "PUBLIC_KEYS", [b64.b64encode(raw_key).decode()])
    raw = json.dumps({"v": 1, "license_id": "l", "customer": "c", "issued_at": "2026-01-01",
                      "expires_at": (datetime.now(UTC).date() + timedelta(days=days)).isoformat(), "max_active_users": 5,
                      "features": list(features), "instance_id": None}, separators=(",", ":")).encode()
    return Settings(
        _env_file=None, database_url="postgresql+psycopg://t:t@localhost/t", environment=environment,
        deployment_mode="self_host", billing_provider="none", auth_provider="oidc", bootstrap_admin_email=BOOTSTRAP,
        secret_key=SECRET_KEY, oidc_issuer=issuer, oidc_client_id=CLIENT_ID, oidc_client_secret="s", oidc_redirect_uri=REDIRECT,
        enterprise_license=f"ARQV1.{enc(raw)}.{enc(key.sign(raw))}",
        auth_proxy_secret="test-only-proxy-secret-at-least-32-chars", auth_trusted_proxy_cidrs="10.0.0.0/8",
    )


def test_factory_builds_the_oidc_gateway_with_a_valid_sso_license(monkeypatch, factory):
    from app.identity.gateway import build_auth_gateway

    gateway = build_auth_gateway(_settings(monkeypatch), session_factory=factory)
    assert gateway.provider == "oidc" and isinstance(gateway, OIDCAuthGateway)


def test_factory_builds_during_the_grace_period(monkeypatch, factory):
    from app.identity.gateway import build_auth_gateway

    assert build_auth_gateway(_settings(monkeypatch, days=-10), session_factory=factory).provider == "oidc"


@pytest.mark.parametrize(("issuer", "environment"), [("http://idp.example.com", "development"), ("http://localhost:18080/realms/t", "production"),
                                                     ("idp.example.com", "development")])
def test_factory_refuses_a_non_https_issuer(monkeypatch, factory, issuer, environment):
    from app.identity.gateway import build_auth_gateway

    with pytest.raises(RuntimeError, match="https://"):
        build_auth_gateway(_settings(monkeypatch, issuer=issuer, environment=environment), session_factory=factory)


def test_factory_accepts_http_localhost_outside_production(monkeypatch, factory):
    from app.identity.gateway import build_auth_gateway

    assert build_auth_gateway(_settings(monkeypatch, issuer="http://localhost:18080/realms/t"), session_factory=factory).provider == "oidc"


def test_factory_refuses_a_short_secret_key(monkeypatch, factory):
    from app.identity.gateway import build_auth_gateway

    settings = _settings(monkeypatch).model_copy(update={"secret_key": SecretStr("short")})
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        build_auth_gateway(settings, session_factory=factory)


def test_boot_without_license_refuses_but_settings_still_load(monkeypatch, factory):
    from app.identity.gateway import build_auth_gateway

    settings = _settings(monkeypatch).model_copy(update={"enterprise_license": None})
    with pytest.raises(RuntimeError, match="license state: absent"):
        build_auth_gateway(settings, session_factory=factory)


def test_boot_without_the_ee_package_refuses_with_a_clear_message(monkeypatch, factory):
    import sys

    from app.identity.gateway import build_auth_gateway

    settings = _settings(monkeypatch)
    for name in [n for n in sys.modules if n == "ee.auth" or n.startswith("ee.auth.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "ee.auth", None)  # import falha como se o pacote não estivesse na imagem
    with pytest.raises(RuntimeError, match="requires ee/auth|requires the ee package"):
        build_auth_gateway(settings, session_factory=factory)


# -- rodada 2: JWKS (kid/refresh/indisponível), discovery http, domínios, corrida no 1º login ----------------------------
class JwksServer:
    """Serve o JWKS ao PyJWKClient REAL (troca o opener do urllib): rotação, corpo inválido e rede fora."""

    def __init__(self, monkeypatch, *keys: tuple[str, rsa.RSAPrivateKey]):
        self.keys = list(keys)
        self.body: bytes | None = None
        self.error: Exception | None = None
        self.fetches = 0
        outer = self

        class Opener:
            def open(self, request, timeout=None):
                outer.fetches += 1
                if outer.error is not None:
                    raise outer.error
                return io.BytesIO(outer.body if outer.body is not None else outer.jwks())

        monkeypatch.setattr("jwt.jwks_client.urllib.request.build_opener", lambda *handlers: Opener())

    def jwks(self) -> bytes:
        keys = []
        for kid, private in self.keys:
            jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
            keys.append({**jwk, "kid": kid, "use": "sig", "alg": "RS256"})
        return json.dumps({"keys": keys}).encode()


def real_jwks_gateway(idp, factory, **overrides) -> OIDCAuthGateway:
    return make_gateway(idp, factory, jwks_client_factory=lambda uri: jwt.PyJWKClient(uri, cache_keys=True, cooldown_duration=0), **overrides)


def signed_with(gateway, key, kid, **over) -> str:
    return jwt.encode(claims_for(gateway, **over), key, algorithm="RS256", headers={"kid": kid})


def test_unknown_kid_refreshes_the_jwks_once_and_accepts_a_rotated_key(idp, factory, monkeypatch):
    jwks = JwksServer(monkeypatch, ("k1", SIGNING_KEY))
    gateway = real_jwks_gateway(idp, factory)
    add_invitation(factory, "ana@example.com")
    idp.id_token = signed_with(gateway, SIGNING_KEY, "k1")
    assert gateway.exchange_code(code="c1", state=STATE).email == "ana@example.com"
    fetches_before = jwks.fetches
    jwks.keys.append(("k2", OTHER_KEY))  # o IdP rotacionou: a chave nova ainda não está no cache
    idp.id_token = signed_with(gateway, OTHER_KEY, "k2")
    assert gateway.exchange_code(code="c2", state=STATE).email == "ana@example.com"
    assert jwks.fetches == fetches_before + 1  # exatamente um refresh forçado


def test_kid_absent_from_the_jwks_even_after_refresh_is_rejected(idp, factory, monkeypatch):
    jwks = JwksServer(monkeypatch, ("k1", SIGNING_KEY))
    gateway = real_jwks_gateway(idp, factory)
    add_invitation(factory, "ana@example.com")
    idp.id_token = signed_with(gateway, SIGNING_KEY, "kid-inexistente")
    with pytest.raises(AuthenticationRejected):
        gateway.exchange_code(code="c", state=STATE)
    assert jwks.fetches == 2  # carga inicial + um refresh, sem laço
    assert count(factory, AuthIdentity) == 0


def test_unreachable_jwks_is_unavailable_not_rejected(idp, factory, monkeypatch):
    jwks = JwksServer(monkeypatch, ("k1", SIGNING_KEY))
    jwks.error = urllib.error.URLError("connection refused")
    gateway = real_jwks_gateway(idp, factory)
    idp.id_token = signed_with(gateway, SIGNING_KEY, "k1")
    with pytest.raises(AuthenticationUnavailable, match="unreachable"):
        gateway.exchange_code(code="c", state=STATE)


def test_jwks_that_is_not_json_is_unavailable_not_a_500(idp, factory, monkeypatch):
    jwks = JwksServer(monkeypatch, ("k1", SIGNING_KEY))
    jwks.body = b"<html>bad gateway</html>"
    gateway = real_jwks_gateway(idp, factory)
    idp.id_token = signed_with(gateway, SIGNING_KEY, "k1")
    with pytest.raises(AuthenticationUnavailable, match="malformed"):
        gateway.exchange_code(code="c", state=STATE)


@pytest.mark.parametrize("field", ["authorization_endpoint"])
def test_discovery_with_an_http_endpoint_is_refused_in_production(idp, factory, field):
    idp.authorization_endpoint = "http://idp.example.com/authorize"
    with pytest.raises(AuthenticationUnavailable, match="invalid authorization_endpoint"):
        make_gateway(idp, factory, environment="production").authorization_url(state=STATE)


def test_discovery_with_a_non_local_http_endpoint_is_refused_even_outside_production(idp, factory):
    idp.authorization_endpoint = "http://idp.example.com/authorize"
    with pytest.raises(AuthenticationUnavailable, match="invalid authorization_endpoint"):
        make_gateway(idp, factory, environment="development").authorization_url(state=STATE)


def test_discovery_with_an_http_localhost_endpoint_is_accepted_outside_production(idp, factory):
    idp.authorization_endpoint = "http://localhost:18080/authorize"
    url = make_gateway(idp, factory, environment="development").authorization_url(state=STATE)
    assert url.startswith("http://localhost:18080/authorize?")


@pytest.mark.parametrize(("allowed", "over", "accepted"), [
    ((), {}, True),
    (("example.com",), {}, True),  # fora do Google: domínio do e-mail verificado
    (("EXAMPLE.com",), {}, True),  # caixa não importa
    (("acme.com",), {}, False),
    (("acme.com",), {"hd": "acme.com", "email": "ana@example.com"}, False),  # fora do Google o hd é ignorado
    (("example.com",), {"email_verified": False}, False),  # e-mail não verificado não prova o domínio
    (("example.com",), {"email": "ana@sub.example.com"}, False),  # subdomínio não é o domínio
])
def test_allowed_domains_outside_google_check_the_verified_email_domain(idp, factory, allowed, over, accepted):
    gateway = make_gateway(idp, factory, allowed_domains=allowed)
    add_invitation(factory, over.get("email", "ana@example.com"))
    if accepted:
        assert login(gateway, idp, **over).provider == "oidc"
    else:
        with pytest.raises(AuthenticationRejected):
            login(gateway, idp, **over)
        assert count(factory, AuthIdentity) == 0


GOOGLE = "https://accounts.google.com"


@pytest.mark.parametrize(("allowed", "over", "accepted"), [
    (("acme.com",), {"hd": "acme.com"}, True),
    (("acme.com",), {"hd": "ACME.com"}, True),
    (("acme.com",), {}, False),  # e-mail @acme.com verificado, sem hd: conta Google pessoal com endereço corporativo
    (("acme.com",), {"hd": "outro.com"}, False),
    (("acme.com",), {"hd": ["acme.com"]}, False),  # hd precisa ser string
    ((), {}, True),  # sem OIDC_ALLOWED_DOMAINS não há restrição
])
def test_allowed_domains_with_the_google_issuer_require_hd(idp, factory, allowed, over, accepted):
    idp.discovery_issuer = GOOGLE
    gateway = make_gateway(idp, factory, issuer=GOOGLE, allowed_domains=allowed)
    add_invitation(factory, "ana@acme.com")
    claims = {"iss": GOOGLE, "email": "ana@acme.com", "email_verified": True, **over}
    if accepted:
        assert login(gateway, idp, **claims).provider == "oidc"
    else:
        with pytest.raises(AuthenticationRejected):
            login(gateway, idp, **claims)
        assert count(factory, AuthIdentity) == 0


def test_first_login_race_rereads_the_identity_created_by_the_winner(idp, factory, monkeypatch):
    gateway = make_gateway(idp, factory)
    add_invitation(factory, "ana@example.com")
    real = gateway._link_identity
    calls = {"n": 0}

    def racing(claims):
        calls["n"] += 1
        if calls["n"] == 1:
            real(claims)  # a "outra aba" venceu e já commitou a identidade
            raise IntegrityError("insert", {}, Exception("uq_auth_identities_provider_subject"))
        return real(claims)

    monkeypatch.setattr(gateway, "_link_identity", racing)
    assert login(gateway, idp).email == "ana@example.com"
    with factory() as session:
        ana = session.scalars(select(User).where(User.email == "ana@example.com")).all()
    assert calls["n"] == 2 and count(factory, AuthIdentity) == 1 and len(ana) == 1


def test_persistent_integrity_error_is_unavailable_not_a_500(idp, factory, monkeypatch):
    gateway = make_gateway(idp, factory)

    def broken(claims):
        raise IntegrityError("insert", {}, Exception("boom"))

    monkeypatch.setattr(gateway, "_link_identity", broken)
    with pytest.raises(AuthenticationUnavailable):
        login(gateway, idp)


def test_factory_passes_the_allowed_domains_from_settings(monkeypatch, factory):
    from app.identity.gateway import build_auth_gateway

    settings = _settings(monkeypatch)
    assert settings.oidc_allowed_domain_list == ()
    gateway = build_auth_gateway(settings.model_copy(update={"oidc_allowed_domains": " Acme.com, @acme.co ,,"}), session_factory=factory)
    assert gateway._allowed_domains == frozenset({"acme.com", "acme.co"})
