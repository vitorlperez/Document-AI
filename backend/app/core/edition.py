"""Ponto único em que o núcleo tenta carregar o pacote ``ee`` (licença empresarial).

Nunca levanta: sem ``ee``, sem licença ou com licença inválida a instância é community.
O token cru nunca é logado.
"""

import logging
from dataclasses import dataclass
from datetime import date, datetime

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
