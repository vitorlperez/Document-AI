"""Ponto único em que o núcleo tenta carregar o pacote ``ee`` (licença empresarial).

Nunca levanta: sem ``ee``, sem licença ou com licença inválida a instância é community.
O token cru nunca é logado.
"""

import logging
from collections.abc import Sequence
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


def load_edition(
    token: str | None,
    *,
    now: date | datetime | None = None,
    public_keys: Sequence[str | bytes] | None = None,
) -> EditionInfo:
    if token is None or not token.strip():
        return COMMUNITY
    try:
        from ee.license.verify import LICENSE_OK_STATES, verify_license
    except ImportError:
        return COMMUNITY
    try:
        status = verify_license(token, now=now, public_keys=public_keys)
    except Exception:  # noqa: BLE001 - defesa final: o boot nunca cai por causa da licença
        logger.warning("license verification crashed; running as community", exc_info=False)
        return EditionInfo(mode="community", error="license verification failed")

    if status.state in LICENSE_OK_STATES:
        if status.state == "grace":
            logger.warning("enterprise license is in grace period")
        return EditionInfo("enterprise", status.claims, status.state)
    logger.warning("enterprise license rejected (%s); running as community", status.state)
    return EditionInfo("community", None, status.state, status.error or status.state)
