"""Ponto único em que o núcleo tenta carregar o pacote ``ee`` (licença empresarial).

Nunca levanta: sem ``ee``, sem licença ou com licença inválida a instância é community.
O token cru nunca é logado.
"""

import hashlib
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime

logger = logging.getLogger("document_intelligence.edition")


@dataclass(frozen=True)
class EditionInfo:
    mode: str  # "community" | "enterprise"
    license: object | None = None  # ee.license.token.LicenseClaims quando enterprise
    license_state: str | None = None
    error: str | None = None


COMMUNITY = EditionInfo(mode="community")


def load_edition(token: object, *, now: date | datetime | None = None) -> EditionInfo:
    """``token`` é o texto cru da licença. Chaves públicas NUNCA vêm de config: usa só o
    ``PUBLIC_KEYS`` embutido em ee (testes o substituem por monkeypatch do módulo)."""
    if token is None:
        return COMMUNITY
    if not isinstance(token, str):
        logger.warning("enterprise license ignored: token is not text (%s)", type(token).__name__)
        return EditionInfo(mode="community", error="license token is not text")
    if not token.strip():
        return COMMUNITY
    try:
        from ee.license.verify import LICENSE_OK_STATES, verify_license
    except ImportError as exc:
        if isinstance(exc, ModuleNotFoundError) and exc.name == "ee":
            logger.warning(
                "license configured but ee package is not installed; running as community"
            )
            return COMMUNITY
        logger.error("ee package failed to import (%s); running as community", type(exc).__name__)
        return EditionInfo(mode="community", error="ee package unavailable")
    try:
        status = verify_license(token, now=now)
    except Exception as exc:  # noqa: BLE001 - defesa final: o boot nunca cai por causa da licença
        logger.warning(
            "license verification crashed (%s); running as community", type(exc).__name__
        )
        return EditionInfo(mode="community", error="license verification failed")

    if status.state in LICENSE_OK_STATES:
        if status.state == "grace":
            logger.warning("enterprise license is in grace period")
        return EditionInfo("enterprise", status.claims, status.state)
    logger.warning("enterprise license rejected (%s); running as community", status.state)
    return EditionInfo("community", None, status.state, status.error or status.state)


def load_oidc_gateway_builder():
    """Único ponto em que o núcleo importa ``ee.auth`` (SSO OIDC); sem o pacote, o boot recusa com mensagem clara."""
    try:
        from ee.auth.oidc import build_oidc_gateway
    except ModuleNotFoundError as exc:
        if exc.name is not None and exc.name.split(".")[0] == "ee":
            raise RuntimeError("AUTH_PROVIDER=oidc requires the ee package (ee/auth) in this image") from exc
        raise
    return build_oidc_gateway


_CACHE: dict[tuple[str, date], EditionInfo] = {}


def current_edition(settings: object, *, now: date | datetime | None = None) -> EditionInfo:
    """Edição efetiva de ``settings``: só ``self_host`` com licença válida/em carência é enterprise (cloud ignora a
    licença). Cache por (hash do token, dia): a verificação é offline mas roda a cada resolução de plano."""
    if getattr(settings, "deployment_mode", "cloud") != "self_host":
        return COMMUNITY
    secret = getattr(settings, "enterprise_license", None)
    token = secret.get_secret_value() if hasattr(secret, "get_secret_value") else secret
    if not isinstance(token, str) or not token.strip():
        return COMMUNITY
    if isinstance(now, datetime):
        today = (now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)).date()  # o dia da licença é UTC
    else:
        today = now or datetime.now(UTC).date()
    key = (hashlib.sha256(token.encode()).hexdigest(), today)
    cached = _CACHE.get(key)
    if cached is None:
        if len(_CACHE) > 16:
            _CACHE.clear()
        cached = _CACHE[key] = load_edition(token, now=today)
    return cached
