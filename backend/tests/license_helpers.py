"""Licença de teste assinada com chave efêmera (T11). Só o token vai para Settings; a chave pública é
injetada em ``ee.license.verify.PUBLIC_KEYS`` por monkeypatch."""

import base64
import json
from datetime import UTC, date, datetime, timedelta

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

TODAY: date = datetime.now(UTC).date()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def sign_token(
    key: Ed25519PrivateKey,
    *,
    expires_in_days: int = 100,
    max_active_users: int = 2,
    features: tuple[str, ...] = ("sso",),
) -> str:
    payload = {
        "v": 1,
        "license_id": "lic_test",
        "customer": "ACME Ltda",
        "issued_at": "2026-01-01",
        "expires_at": (TODAY + timedelta(days=expires_in_days)).isoformat(),
        "max_active_users": max_active_users,
        "features": list(features),
        "instance_id": None,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return f"ARQV1.{_b64(raw)}.{_b64(key.sign(raw))}"


@pytest.fixture()
def license_key(monkeypatch) -> Ed25519PrivateKey:
    import ee.license.verify as verify_module

    key = Ed25519PrivateKey.generate()
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    monkeypatch.setattr(verify_module, "PUBLIC_KEYS", [base64.b64encode(raw).decode()])
    return key
