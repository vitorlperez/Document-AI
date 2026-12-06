"""SSO OIDC (``AUTH_PROVIDER=oidc``, só em self_host e só com licença que inclua a feature ``sso``).

Authorization code + PKCE (S256) contra um IdP OIDC único por instância (Google Workspace, Microsoft Entra ID, Keycloak…).
O ``id_token`` é validado por assinatura (JWKS), ``iss``, ``aud``, ``azp``, ``nonce`` e ``exp``.

* **Sem cookie novo, ligado ao navegador:** o cookie de login guarda um segredo ``R`` que nunca sai do navegador. O IdP
  recebe ``state = b64url(HMAC(SECRET_KEY, "oidc-state|"+R))``; ``code_verifier`` e ``nonce`` saem de HMAC da ``SECRET_KEY``
  e de ``R``. Quem só vê a URL (code + state) não consegue resgatar o code (RFC 9700 §2.1.1). Rotacionar a chave só
  invalida os logins em andamento.
* **Vínculo de conta:** ``AuthIdentity("oidc", sub)`` existente vence; senão vincula-se a um único User com o mesmo e-mail,
  desde que verificado (``email_verified`` ou ``xms_edov`` do Entra). Sem User, só entra quem tem convite pendente ou é o
  ``BOOTSTRAP_ADMIN_EMAIL``; qualquer outro é recusado sem deixar User órfão.
* **Domínios:** ``OIDC_ALLOWED_DOMAINS`` (opcional): no Google exige ``hd``; nos demais IdPs, o domínio do e-mail verificado.
* **Licença:** conferida no boot (fábrica) e a cada ``authorization_url``/``exchange_code``.
* **Discovery preguiçoso:** o boot não usa a rede; discovery e JWKS são buscados no primeiro login e ficam em cache.
"""

from __future__ import annotations

import base64
import hmac
import logging
import time
from collections.abc import Callable
from hashlib import sha256
from urllib.parse import urlencode, urlsplit

import httpx
import jwt
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.edition import current_edition
from app.identity.auth import (
    AuthenticationRateLimited,
    AuthenticationRejected,
    AuthenticationUnavailable,
    VerifiedIdentity,
    canonical_email,
)
from app.identity.bootstrap import bootstrap_first_admin
from app.identity.models import AuthIdentity, User

logger = logging.getLogger("document_intelligence.auth.oidc")

PROVIDER = "oidc"
MIN_SECRET_KEY_BYTES = 32
ALLOWED_ALGORITHMS = ["RS256", "RS384", "RS512", "ES256", "ES384", "ES512", "PS256", "PS384", "PS512"]
CLOCK_LEEWAY_SECONDS = 60
DISCOVERY_TTL_SECONDS = 3600
HTTP_TIMEOUT_SECONDS = 5.0
MAX_SUBJECT_LENGTH = 255
GOOGLE_ISSUER = "https://accounts.google.com"
_NOT_SUPPORTED = "password login is not available with AUTH_PROVIDER=oidc"
_REJECTED = "Não foi possível autenticar. Confira os dados e tente novamente."


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _is_local_http(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "http" and parts.hostname in {"localhost", "127.0.0.1", "::1"}


def check_endpoint_url(url: str, *, environment: str, what: str) -> None:
    """https obrigatório; ``http://localhost`` só fora de production (Keycloak de teste)."""
    parts = urlsplit(url or "")
    if parts.scheme == "https" and parts.hostname:
        return
    if _is_local_http(url) and environment.strip().lower() != "production":
        return
    raise RuntimeError(f"AUTH_PROVIDER=oidc requires an https:// {what}")


def _truthy(value: object) -> bool:
    return value is True or (isinstance(value, str) and value.strip().lower() == "true")


class OIDCAuthGateway:
    provider = PROVIDER
    uses_login_state = True  # o cookie guarda o segredo R; o state do IdP é HMAC(R) e o callback passa R ao exchange_code

    def __init__(
        self,
        *,
        issuer: str,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        scopes: str,
        secret_key: str,
        session_factory,
        bootstrap_admin_email: str | None = None,
        environment: str = "production",
        edition_check: Callable[[], bool] | None = None,
        allowed_domains: tuple[str, ...] = (),
        http_client: httpx.Client | None = None,
        jwks_client_factory: Callable[[str], object] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.issuer = issuer.strip()  # comparado literalmente com o `iss` (o IdP define se há "/" final)
        self.client_id, self._client_secret, self.redirect_uri = client_id.strip(), client_secret, redirect_uri.strip()
        self.scopes = " ".join(scopes.split()) or "openid"
        if "openid" not in self.scopes.split():
            self.scopes = f"openid {self.scopes}"
        self._secret_key = secret_key.encode("utf-8")
        self._session_factory = session_factory
        self._bootstrap_admin_email = bootstrap_admin_email
        self._environment = environment
        self._edition_check = edition_check or (lambda: True)
        self._allowed_domains = frozenset(d.strip().lower().lstrip('@') for d in allowed_domains if d.strip())
        self._http = http_client
        self._jwks_client_factory = jwks_client_factory or (lambda uri: jwt.PyJWKClient(uri, cache_keys=True, timeout=HTTP_TIMEOUT_SECONDS))
        self._clock = clock
        self._discovery: dict | None = None
        self._discovery_at = 0.0
        self._jwks_client: object | None = None
        self._jwks_uri: str | None = None

    # -- licença --------------------------------------------------------------------------------------------
    def _require_license(self) -> None:
        if not self._edition_check():
            raise AuthenticationUnavailable("SSO requires a valid enterprise license with the `sso` feature")

    # -- state / PKCE / nonce derivados do segredo R do navegador ----------------------------------------------
    def _derive(self, label: str, secret: str) -> str:
        return _b64url(hmac.new(self._secret_key, f"{label}|{secret}".encode(), sha256).digest())

    def login_state(self, secret: str) -> str:  # o que o IdP recebe e devolve na URL; não revela R
        return self._derive("oidc-state", secret)

    def code_verifier(self, secret: str) -> str:  # base64url(HMAC-SHA256) = 43 caracteres (RFC 7636: 43..128)
        return self._derive("oidc-pkce", secret)

    def nonce(self, secret: str) -> str:
        return self._derive("oidc-nonce", secret)

    @staticmethod
    def code_challenge(verifier: str) -> str:
        return _b64url(sha256(verifier.encode("ascii")).digest())

    # -- HTTP / discovery -----------------------------------------------------------------------------------
    def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        try:
            if self._http is not None:
                return self._http.request(method, url, timeout=HTTP_TIMEOUT_SECONDS, **kwargs)
            with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=False) as client:
                return client.request(method, url, **kwargs)
        except httpx.HTTPError as error:
            raise AuthenticationUnavailable("identity provider is unreachable") from error

    def discovery(self) -> dict:
        now = self._clock()
        if self._discovery is not None and now - self._discovery_at < DISCOVERY_TTL_SECONDS:
            return self._discovery
        response = self._request("GET", f"{self.issuer.rstrip('/')}/.well-known/openid-configuration")
        if response.status_code != 200:
            raise AuthenticationUnavailable("identity provider discovery failed")
        try:
            document = response.json()
        except ValueError as error:
            raise AuthenticationUnavailable("identity provider discovery is not JSON") from error
        if not isinstance(document, dict) or document.get("issuer") != self.issuer:
            raise AuthenticationUnavailable("identity provider discovery issuer mismatch")
        for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            value = document.get(key)
            try:
                check_endpoint_url(value if isinstance(value, str) else "", environment=self._environment, what=key)
            except RuntimeError as error:
                raise AuthenticationUnavailable(f"identity provider discovery has an invalid {key}") from error
        self._discovery, self._discovery_at = document, now
        return document

    def _signing_key(self, token: str, jwks_uri: str):
        if self._jwks_client is None or self._jwks_uri != jwks_uri:
            self._jwks_client, self._jwks_uri = self._jwks_client_factory(jwks_uri), jwks_uri
        try:
            return self._jwks_client.get_signing_key_from_jwt(token).key  # type: ignore[attr-defined]
        except jwt.PyJWKClientConnectionError as error:
            raise AuthenticationUnavailable("identity provider keys are unreachable") from error
        except ValueError as error:  # JSONDecodeError do PyJWKClient: o JWKS não é JSON
            raise AuthenticationUnavailable("identity provider keys are malformed") from error
        except jwt.PyJWTError as error:
            raise AuthenticationRejected(_REJECTED) from error

    # -- fluxo ----------------------------------------------------------------------------------------------
    def authorization_url(self, *, state: str, screen_hint: str | None = None, max_age: int | None = None) -> str:
        """``state`` é o segredo R do cookie de login (não vai ao IdP); a URL leva ``login_state(R)``."""
        self._require_license()
        params = {
            "response_type": "code", "client_id": self.client_id, "redirect_uri": self.redirect_uri, "scope": self.scopes,
            "state": self.login_state(state), "nonce": self.nonce(state), "code_challenge": self.code_challenge(self.code_verifier(state)),
            "code_challenge_method": "S256",
        }
        if max_age is not None:  # reautenticação forçada (ex.: troca de conta): o IdP precisa pedir credenciais de novo
            params["prompt"] = "login"
        endpoint = self.discovery()["authorization_endpoint"]
        return f"{endpoint}{'&' if '?' in endpoint else '?'}{urlencode(params)}"

    def exchange_code(self, *, code: str, state: str | None = None) -> VerifiedIdentity:
        """``state`` é o segredo R do cookie de login (não o state da URL): verifier PKCE e nonce saem dele."""
        self._require_license()
        if not state:
            raise AuthenticationRejected(_REJECTED)
        document = self.discovery()
        response = self._request("POST", document["token_endpoint"], data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri,
            "client_id": self.client_id, "client_secret": self._client_secret, "code_verifier": self.code_verifier(state),
        }, headers={"Accept": "application/json"})
        if response.status_code == 429:
            raise AuthenticationRateLimited()
        if response.status_code >= 500:
            raise AuthenticationUnavailable("identity provider is unavailable")
        if response.status_code != 200:
            logger.warning("oidc token endpoint refused the code", extra={"status": response.status_code})
            raise AuthenticationRejected(_REJECTED)
        try:
            id_token = response.json().get("id_token")
        except (ValueError, AttributeError):
            id_token = None
        if not isinstance(id_token, str) or not id_token:
            raise AuthenticationRejected(_REJECTED)
        claims = self._validate_id_token(id_token, state, document["jwks_uri"])
        return self._identity_for(claims)

    def _validate_id_token(self, token: str, state: str, jwks_uri: str) -> dict:
        try:
            algorithm = jwt.get_unverified_header(token).get("alg")
        except jwt.PyJWTError as error:
            raise AuthenticationRejected(_REJECTED) from error
        if algorithm not in ALLOWED_ALGORITHMS:  # recusa none e HS*: nunca confia no alg do token
            logger.warning("oidc id_token with a refused algorithm")
            raise AuthenticationRejected(_REJECTED)
        key = self._signing_key(token, jwks_uri)
        try:
            claims = jwt.decode(
                token, key, algorithms=ALLOWED_ALGORITHMS, audience=self.client_id, issuer=self.issuer,
                leeway=CLOCK_LEEWAY_SECONDS, options={"require": ["exp", "iat", "aud", "iss", "sub"]},
            )
        except jwt.PyJWTError as error:
            logger.warning("oidc id_token refused (%s)", type(error).__name__)
            raise AuthenticationRejected(_REJECTED) from error
        nonce = claims.get("nonce")
        if not isinstance(nonce, str) or not hmac.compare_digest(nonce, self.nonce(state)):
            logger.warning("oidc id_token nonce mismatch")
            raise AuthenticationRejected(_REJECTED)
        audience = claims["aud"]
        authorized_party = claims.get("azp")
        if (isinstance(audience, list) and len(audience) > 1 and authorized_party is None) or (
                authorized_party is not None and authorized_party != self.client_id):
            logger.warning("oidc id_token azp refused")
            raise AuthenticationRejected(_REJECTED)
        subject = claims["sub"]
        if not isinstance(subject, str) or not subject or len(subject) > MAX_SUBJECT_LENGTH:
            raise AuthenticationRejected(_REJECTED)
        self._check_domain(claims)
        return claims

    def _check_domain(self, claims: dict) -> None:
        """``OIDC_ALLOWED_DOMAINS`` (vazio = sem restrição).

        * Issuer do Google: só vale o ``hd`` (domínio Workspace, assinado pelo Google). O domínio do e-mail não prova
          nada, porque uma conta Google pessoal pode usar um endereço corporativo com ``email_verified=true``.
        * Outros issuers (Entra, Keycloak…): vale o domínio do e-mail verificado (``email_verified``/``xms_edov``); o
          claim ``hd`` é ignorado, pois nada garante que o IdP o controle.
        """
        if not self._allowed_domains:
            return
        if self.issuer.rstrip("/") == GOOGLE_ISSUER:
            hosted_domain = claims.get("hd")
            allowed = isinstance(hosted_domain, str) and hosted_domain.strip().lower() in self._allowed_domains
        else:
            email = claims.get("email")
            email_domain = email.rsplit("@", 1)[1].strip().lower() if isinstance(email, str) and "@" in email else None
            allowed = email_domain in self._allowed_domains and (
                _truthy(claims.get("email_verified")) or _truthy(claims.get("xms_edov")))
        if not allowed:
            logger.warning("oidc login refused: domain not allowed")
            raise AuthenticationRejected(_REJECTED)

    # -- vínculo de conta -----------------------------------------------------------------------------------
    def _identity_for(self, claims: dict) -> VerifiedIdentity:
        try:
            return self._link_identity(claims)
        except IntegrityError:
            # 1º login concorrente do mesmo `sub` (duas abas): o índice único barrou o 2º insert. Já com rollback,
            # relê a identidade criada pelo vencedor; se ainda falhar, é indisponibilidade, não um 500.
            logger.info("oidc first login raced on the identity; re-reading it")
        try:
            return self._link_identity(claims)
        except IntegrityError as error:
            raise AuthenticationUnavailable("identity could not be linked") from error

    def _link_identity(self, claims: dict) -> VerifiedIdentity:
        # Entra não emite email_verified: xms_edov (claim opcional) é o equivalente; sem ele o vínculo por e-mail fecha.
        email_claim = claims.get("email")
        email = canonical_email(email_claim) if isinstance(email_claim, str) and "@" in email_claim else None
        verified = email is not None and (_truthy(claims.get("email_verified")) or _truthy(claims.get("xms_edov")))
        subject = claims["sub"]
        from app.api.auth import (
            _may_enter_instance,  # a mesma regra de entrada do login local (convite/bootstrap/staff)
        )

        session = self._session_factory()
        try:
            identity = session.scalar(select(AuthIdentity).where(
                AuthIdentity.provider == PROVIDER, AuthIdentity.provider_subject == subject))
            if identity is not None:
                user = session.get(User, identity.user_id)
                if user is None:
                    raise AuthenticationUnavailable("identity has no user")
            else:
                if not verified:
                    logger.warning("oidc login refused: e-mail missing or not verified and no linked identity")
                    raise AuthenticationRejected(_REJECTED)
                users = session.scalars(select(User).where(User.email == email).limit(2)).all()
                if len(users) > 1:
                    logger.warning("oidc login refused: more than one user has the e-mail")
                    raise AuthenticationRejected(_REJECTED)
                user = users[0] if users else User(email=email)
                if not users:
                    session.add(user)
                    session.flush()
                session.add(AuthIdentity(user_id=user.id, provider=PROVIDER, provider_subject=subject, verified_email=email))
                session.flush()
            settings_like = _EntryRules(self._bootstrap_admin_email)
            bootstrap_first_admin(session, user, self._bootstrap_admin_email)
            if not _may_enter_instance(session, settings_like, user):
                logger.warning("oidc login refused: no invitation, bootstrap or membership")
                raise AuthenticationRejected(_REJECTED)  # o rollback abaixo desfaz o User/identidade tentativos
            session.commit()
            return VerifiedIdentity(provider=PROVIDER, subject=subject, email=user.email)
        except BaseException:
            session.rollback()
            raise
        finally:
            session.close()

    # -- não aplicável a um provedor só-SSO -------------------------------------------------------------------
    def authenticate_password(self, *, email: str, password: str, ip_address: str | None, user_agent: str | None):
        raise AuthenticationUnavailable(_NOT_SUPPORTED)

    def register_account(self, *, email: str, ip_address: str | None, user_agent: str | None) -> None:
        raise AuthenticationUnavailable(_NOT_SUPPORTED)

    def verify_email(self, *, token: str, code: str, ip_address: str | None, user_agent: str | None):
        raise AuthenticationUnavailable(_NOT_SUPPORTED)

    def resend_verification(self, *, verification_id: str) -> None:
        raise AuthenticationUnavailable(_NOT_SUPPORTED)

    def request_password_reset(self, *, email: str) -> None:
        raise AuthenticationUnavailable(_NOT_SUPPORTED)

    def confirm_password_reset(self, *, token: str, password: str) -> str:
        raise AuthenticationUnavailable(_NOT_SUPPORTED)

    def revoke_provider_session(self, *, session_id: str) -> None:
        return None  # sessões OIDC não guardam id no IdP; logout no IdP (RP-initiated) fica fora do escopo


class _EntryRules:
    """O que ``_may_enter_instance`` lê das Settings."""

    def __init__(self, bootstrap_admin_email: str | None):
        self.bootstrap_admin_email = bootstrap_admin_email


def build_oidc_gateway(settings, session_factory, edition) -> OIDCAuthGateway:
    """Chamado pela fábrica depois de conferir licença com ``sso`` e os campos obrigatórios."""
    environment = settings.environment
    check_endpoint_url(settings.oidc_issuer or "", environment=environment, what="OIDC_ISSUER")
    secret_key = settings.secret_key.get_secret_value().strip() if settings.secret_key else ""
    if len(secret_key.encode("utf-8")) < MIN_SECRET_KEY_BYTES:
        raise RuntimeError(
            f"AUTH_PROVIDER=oidc requires SECRET_KEY with at least {MIN_SECRET_KEY_BYTES} bytes "
            "(it derives the PKCE verifier and nonce), e.g. `openssl rand -base64 48`")

    def licensed() -> bool:  # cache diário em current_edition: barato a cada login
        current = current_edition(settings)
        return current.mode == "enterprise" and current.license is not None and "sso" in current.license.features

    return OIDCAuthGateway(
        issuer=settings.oidc_issuer, client_id=settings.oidc_client_id,
        client_secret=settings.oidc_client_secret.get_secret_value(), redirect_uri=settings.oidc_redirect_uri,
        scopes=settings.oidc_scopes, secret_key=secret_key, session_factory=session_factory,
        bootstrap_admin_email=settings.bootstrap_admin_email, environment=environment, edition_check=licensed,
        allowed_domains=settings.oidc_allowed_domain_list,
    )
