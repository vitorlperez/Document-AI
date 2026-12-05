"""Formato do token: ``ARQV1.<b64url(payload_json)>.<b64url(sig)>``."""

import base64
import binascii
import json
import re
from dataclasses import dataclass
from datetime import date

PREFIX = "ARQV1"
SUPPORTED_VERSION = 1


class LicenseFormatError(ValueError):
    """Token ou payload fora do formato esperado."""


@dataclass(frozen=True)
class LicenseClaims:
    v: int
    license_id: str
    customer: str
    issued_at: date
    expires_at: date
    max_active_users: int
    features: tuple[str, ...]
    instance_id: str | None


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


_B64URL_RE = re.compile(r"[A-Za-z0-9_-]+")
_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def b64url_decode(text: str) -> bytes:
    """Decodifica base64url sem padding, de forma estrita e canônica (um texto por valor)."""
    if not _B64URL_RE.fullmatch(text):
        raise LicenseFormatError("base64 inválido")
    try:
        data = base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError) as exc:
        raise LicenseFormatError("base64 inválido") from exc
    if b64url_encode(data) != text:
        raise LicenseFormatError("base64 não canônico")
    return data


def split_token(token: object) -> tuple[bytes, bytes]:
    """Retorna (payload_bytes, signature) sem interpretar o payload."""
    if not isinstance(token, str):
        raise LicenseFormatError("token não é texto")
    parts = token.strip().split(".")
    if len(parts) != 3 or parts[0] != PREFIX:
        raise LicenseFormatError("prefixo ou número de partes inválido")
    payload, sig = b64url_decode(parts[1]), b64url_decode(parts[2])
    if not payload or not sig:
        raise LicenseFormatError("payload ou assinatura vazios")
    return payload, sig


def _date(value: object, name: str) -> date:
    if not isinstance(value, str) or not _ISO_DATE_RE.fullmatch(value):
        raise LicenseFormatError(f"{name} não é data ISO")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise LicenseFormatError(f"{name} não é data ISO") from exc


def _str(data: dict, name: str) -> str:
    value = data.get(name)
    if not isinstance(value, str) or not value:
        raise LicenseFormatError(f"{name} ausente ou inválido")
    return value


def parse_claims(payload: bytes) -> LicenseClaims:
    try:
        data = json.loads(payload)
    except (ValueError, UnicodeDecodeError) as exc:
        raise LicenseFormatError("payload não é JSON") from exc
    if not isinstance(data, dict):
        raise LicenseFormatError("payload não é objeto")
    version = data.get("v")
    if type(version) is not int or version != SUPPORTED_VERSION:
        raise LicenseFormatError("versão não suportada")
    max_users = data.get("max_active_users")
    if type(max_users) is not int or max_users < 0:
        raise LicenseFormatError("max_active_users inválido")
    features = data.get("features")
    if not isinstance(features, list) or not all(isinstance(f, str) for f in features):
        raise LicenseFormatError("features inválido")
    instance_id = data.get("instance_id")
    if instance_id is not None and not isinstance(instance_id, str):
        raise LicenseFormatError("instance_id inválido")
    return LicenseClaims(
        v=version,
        license_id=_str(data, "license_id"),
        customer=_str(data, "customer"),
        issued_at=_date(data.get("issued_at"), "issued_at"),
        expires_at=_date(data.get("expires_at"), "expires_at"),
        max_active_users=max_users,
        features=tuple(features),
        instance_id=instance_id,
    )
