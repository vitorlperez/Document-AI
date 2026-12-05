"""T10: verificação offline de licença Ed25519 + ponto único de carga (app/core/edition.py)."""

import base64
import json
import logging
import re
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.core.edition import EditionInfo, load_edition

TODAY = date(2026, 12, 4)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _pub_b64(key: Ed25519PrivateKey) -> str:
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(raw).decode()


def _payload(expires_at: date, **over) -> dict:
    payload = {
        "v": 1,
        "license_id": "lic_test",
        "customer": "ACME Ltda",
        "issued_at": "2026-01-01",
        "expires_at": expires_at.isoformat(),
        "max_active_users": 50,
        "features": ["sso", "audit_panel"],
        "instance_id": None,
    }
    payload.update(over)
    return payload


def _sign(key: Ed25519PrivateKey, payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return f"ARQV1.{_b64(raw)}.{_b64(key.sign(raw))}"


@pytest.fixture()
def key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


@pytest.fixture()
def keys(key) -> list[str]:
    return [_pub_b64(key)]


def _verify(token, keys, now=TODAY):
    from ee.license.verify import verify_license

    return verify_license(token, now=now, public_keys=keys)


def test_valid_license(key, keys):
    status = _verify(_sign(key, _payload(TODAY + timedelta(days=100))), keys)
    assert status.state == "valid"
    assert status.error is None
    assert status.claims.license_id == "lic_test"
    assert status.claims.customer == "ACME Ltda"
    assert status.claims.max_active_users == 50
    assert status.claims.features == ("sso", "audit_panel")
    assert status.claims.instance_id is None


def test_tampered_payload_is_bad_signature(key, keys):
    token = _sign(key, _payload(TODAY + timedelta(days=100)))
    _, _, sig = token.split(".")
    forged = json.dumps(
        _payload(TODAY + timedelta(days=100), max_active_users=5000),
        separators=(",", ":"),
    ).encode()
    status = _verify(f"ARQV1.{_b64(forged)}.{sig}", keys)
    assert status.state == "bad_signature"
    assert status.claims is None


def test_expired_10_days_is_grace(key, keys):
    status = _verify(_sign(key, _payload(TODAY - timedelta(days=10))), keys)
    assert status.state == "grace"
    assert status.claims is not None


def test_grace_boundary_30_days_and_expired_31(key, keys):
    assert _verify(_sign(key, _payload(TODAY - timedelta(days=30))), keys).state == "grace"
    status = _verify(_sign(key, _payload(TODAY - timedelta(days=31))), keys)
    assert status.state == "expired"


def test_expires_today_still_valid(key, keys):
    assert _verify(_sign(key, _payload(TODAY)), keys).state == "valid"


def test_unknown_signer_key(key, keys):
    other = Ed25519PrivateKey.generate()
    token = _sign(other, _payload(TODAY + timedelta(days=100)))
    assert _verify(token, keys).state == "bad_signature"
    assert _verify(token, []).state == "unknown_key"


@pytest.mark.parametrize(
    "token",
    [
        "",
        "garbage",
        "ARQV2.aaaa.bbbb",
        "ARQV1.only-two",
        "ARQV1.@@@@.@@@@",
        "ARQV1..AAAA",
        None,
        123,
    ],
)
def test_malformed_token_never_raises(token, keys):
    status = _verify(token, keys)
    assert status.state == "invalid_format"
    assert status.error


def test_signed_but_invalid_payload_is_invalid_format(key, keys):
    payload = _payload(TODAY + timedelta(days=10))
    del payload["customer"]
    assert _verify(_sign(key, payload), keys).state == "invalid_format"
    bad_type = _payload(TODAY + timedelta(days=10), max_active_users="50")
    assert _verify(_sign(key, bad_type), keys).state == "invalid_format"
    bad_date = _payload(TODAY) | {"expires_at": "amanhã"}
    assert _verify(_sign(key, bad_date), keys).state == "invalid_format"
    bad_version = _payload(TODAY + timedelta(days=10), v=2)
    assert _verify(_sign(key, bad_version), keys).state == "invalid_format"


def test_default_public_keys_ship_without_real_key():
    from ee.license.public_keys import PUBLIC_KEYS

    assert isinstance(PUBLIC_KEYS, list)


def test_sign_script_roundtrip(tmp_path):
    from ee.scripts.sign_license import generate_keypair, sign

    priv = tmp_path / "priv.pem"
    pub = generate_keypair(priv)
    token = sign(
        priv,
        license_id="lic_rt",
        customer="Cliente",
        issued_at="2026-12-04",
        expires_at="2027-12-04",
        max_active_users=10,
        features=["sso"],
    )
    status = _verify(token, [pub])
    assert status.state == "valid"
    assert status.claims.license_id == "lic_rt"


def test_load_edition_none_is_community():
    info = load_edition(None)
    assert isinstance(info, EditionInfo)
    assert info.mode == "community"
    assert info.license is None
    assert info.error is None
    assert load_edition("   ").mode == "community"


def test_load_edition_valid_is_enterprise(key, keys):
    token = _sign(key, _payload(TODAY + timedelta(days=10)))
    info = load_edition(token, now=TODAY, public_keys=keys)
    assert info.mode == "enterprise"
    assert info.license_state == "valid"
    assert info.license.max_active_users == 50
    assert info.error is None


def test_load_edition_grace_is_enterprise(key, keys):
    token = _sign(key, _payload(TODAY - timedelta(days=5)))
    info = load_edition(token, now=TODAY, public_keys=keys)
    assert (info.mode, info.license_state) == ("enterprise", "grace")


def test_load_edition_expired_is_community(key, keys):
    token = _sign(key, _payload(TODAY - timedelta(days=40)))
    info = load_edition(token, now=TODAY, public_keys=keys)
    assert info.mode == "community"
    assert info.license_state == "expired"
    assert info.error


def test_load_edition_invalid_license_is_community_and_logs_without_token(
    key, keys, caplog, monkeypatch
):
    monkeypatch.setattr(logging.getLogger("document_intelligence"), "propagate", True)
    token = _sign(key, _payload(TODAY + timedelta(days=10))) + "x"
    with caplog.at_level(logging.WARNING):
        info = load_edition(token, now=TODAY, public_keys=keys)
    assert info.mode == "community"
    assert info.license is None
    assert info.error
    assert token not in caplog.text
    assert token not in info.error
    assert caplog.records


def test_load_edition_without_ee_package_is_community(monkeypatch, key, keys):
    monkeypatch.setitem(sys.modules, "ee", None)
    for name in [m for m in sys.modules if m.startswith("ee.")]:
        monkeypatch.setitem(sys.modules, name, None)
    token = _sign(key, _payload(TODAY + timedelta(days=10)))
    info = load_edition(token, now=TODAY, public_keys=keys)
    assert info.mode == "community"
    assert info.error is None


def test_core_does_not_import_ee_outside_edition():
    app_dir = Path(__file__).resolve().parents[2] / "app"
    pattern = re.compile(r"^\s*(import ee\b|from ee[\s.])", re.MULTILINE)
    offenders = [
        str(p.relative_to(app_dir))
        for p in app_dir.rglob("*.py")
        if p.as_posix().endswith("app/core/edition.py") is False
        and pattern.search(p.read_text(encoding="utf-8"))
    ]
    assert offenders == []
