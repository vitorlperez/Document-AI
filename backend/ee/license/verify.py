"""Verificação offline da licença: assinatura Ed25519 sobre os bytes exatos do payload."""

import base64
import binascii
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from ee.license.public_keys import PUBLIC_KEYS
from ee.license.token import LicenseClaims, LicenseFormatError, parse_claims, split_token

logger = logging.getLogger("document_intelligence.edition")

GRACE_DAYS = 30

# valid | grace | expired | invalid_format | bad_signature | unknown_key
LICENSE_OK_STATES = frozenset({"valid", "grace"})


@dataclass(frozen=True)
class LicenseStatus:
    state: str
    claims: LicenseClaims | None = None
    error: str | None = None


def _load_keys(public_keys: Sequence[str | bytes]) -> list[Ed25519PublicKey]:
    loaded = []
    for index, item in enumerate(public_keys):
        try:
            raw = base64.b64decode(item, validate=True) if isinstance(item, str) else item
            loaded.append(Ed25519PublicKey.from_public_bytes(raw))
        except (binascii.Error, ValueError, TypeError):
            # não derruba a verificação; loga só o índice (nunca o conteúdo)
            logger.warning("malformed public key at index %d ignored", index)
    return loaded


def _today(now: date | datetime | None) -> date:
    if now is None:
        return datetime.now(UTC).date()
    if isinstance(now, datetime):
        return (now.astimezone(UTC) if now.tzinfo else now).date()
    return now


def verify_license(
    token: object,
    *,
    now: date | datetime | None = None,
    public_keys: Sequence[str | bytes] | None = None,
) -> LicenseStatus:
    """Nunca levanta. Sem chaves → ``unknown_key``; nenhuma confere → ``bad_signature``."""
    try:
        payload, signature = split_token(token)
    except LicenseFormatError as exc:
        return LicenseStatus("invalid_format", error=str(exc))

    keys = _load_keys(PUBLIC_KEYS if public_keys is None else public_keys)
    if not keys:
        return LicenseStatus("unknown_key", error="nenhuma chave pública configurada")

    for key in keys:
        try:
            key.verify(signature, payload)
            break
        except InvalidSignature:
            continue
    else:
        return LicenseStatus("bad_signature", error="assinatura não confere")

    try:
        claims = parse_claims(payload)
    except LicenseFormatError as exc:
        return LicenseStatus("invalid_format", error=str(exc))

    days_over = (_today(now) - claims.expires_at).days
    if days_over <= 0:
        return LicenseStatus("valid", claims)
    if days_over <= GRACE_DAYS:
        return LicenseStatus("grace", claims)
    return LicenseStatus("expired", claims, error="licença vencida além da carência")
