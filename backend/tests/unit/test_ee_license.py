"""T10: verificação offline de licença Ed25519 + ponto único de carga (app/core/edition.py)."""

import base64
import json
import logging
import re
import stat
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
def keys(key, monkeypatch) -> list[str]:
    """Chave pública efêmera; também vira o PUBLIC_KEYS embutido (load_edition não aceita chaves)."""
    import ee.license.verify as verify_module

    public = [_pub_b64(key)]
    monkeypatch.setattr(verify_module, "PUBLIC_KEYS", public)
    return public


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
    assert stat.S_IMODE(priv.stat().st_mode) == 0o600
    with pytest.raises(FileExistsError):
        generate_keypair(priv)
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
    info = load_edition(token, now=TODAY)
    assert info.mode == "enterprise"
    assert info.license_state == "valid"
    assert info.license.max_active_users == 50
    assert info.error is None


def test_load_edition_grace_is_enterprise(key, keys):
    token = _sign(key, _payload(TODAY - timedelta(days=5)))
    info = load_edition(token, now=TODAY)
    assert (info.mode, info.license_state) == ("enterprise", "grace")


def test_load_edition_expired_is_community(key, keys):
    token = _sign(key, _payload(TODAY - timedelta(days=40)))
    info = load_edition(token, now=TODAY)
    assert info.mode == "community"
    assert info.license_state == "expired"
    assert info.error


def test_load_edition_invalid_license_is_community_and_logs_without_token(
    key, keys, caplog, monkeypatch
):
    monkeypatch.setattr(logging.getLogger("document_intelligence"), "propagate", True)
    token = _sign(key, _payload(TODAY + timedelta(days=10))) + "x"
    with caplog.at_level(logging.WARNING):
        info = load_edition(token, now=TODAY)
    assert info.mode == "community"
    assert info.license is None
    assert info.error
    assert token not in caplog.text
    assert token not in info.error
    assert caplog.records


def _simulate_ee_not_installed(monkeypatch):
    """Como um pacote realmente ausente: ModuleNotFoundError com name == "ee"."""
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "ee" or name.startswith("ee."):
            raise ModuleNotFoundError("No module named 'ee'", name="ee")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)


def test_load_edition_without_ee_package_is_community(monkeypatch, key, keys):
    _simulate_ee_not_installed(monkeypatch)
    token = _sign(key, _payload(TODAY + timedelta(days=10)))
    info = load_edition(token, now=TODAY)
    assert info.mode == "community"
    assert info.error is None


def test_core_does_not_import_ee_outside_edition():
    app_dir = Path(__file__).resolve().parents[2] / "app"
    pattern = re.compile(
        r"^\s*(import ee\b|from ee[\s.])|import_module\(\s*[\"']ee\b|__import__\(\s*[\"']ee\b",
        re.MULTILINE,
    )
    offenders = [
        str(p.relative_to(app_dir))
        for p in app_dir.rglob("*.py")
        if p.as_posix().endswith("app/core/edition.py") is False
        and pattern.search(p.read_text(encoding="utf-8"))
    ]
    assert offenders == []


# ---- rodada 2 (achados da revisão) ----


def _enable_log_propagation(monkeypatch):
    monkeypatch.setattr(logging.getLogger("document_intelligence"), "propagate", True)


def test_missing_ee_package_logs_warning(monkeypatch, caplog):
    _enable_log_propagation(monkeypatch)
    _simulate_ee_not_installed(monkeypatch)
    with caplog.at_level(logging.WARNING):
        info = load_edition("ARQV1.a.b")
    assert info.mode == "community"
    assert info.error is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("not installed" in r.getMessage() for r in warnings)
    assert "ARQV1.a.b" not in caplog.text


def test_other_import_error_logs_error_and_sets_error(monkeypatch, caplog):
    _enable_log_propagation(monkeypatch)
    monkeypatch.setitem(sys.modules, "ee.license.verify", None)  # ModuleNotFoundError, name != "ee"
    with caplog.at_level(logging.WARNING):
        info = load_edition("ARQV1.a.b")
    assert info.mode == "community"
    assert info.error == "ee package unavailable"
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert errors
    assert "ModuleNotFoundError" in errors[0].getMessage()
    assert "ARQV1.a.b" not in caplog.text


@pytest.mark.parametrize("token", [123, b"ARQV1.a.b", object()])
def test_load_edition_non_str_token_is_community(token):
    info = load_edition(token)
    assert info.mode == "community"
    assert info.license is None


def test_load_edition_secretstr_token_is_community():
    from pydantic import SecretStr

    assert load_edition(SecretStr("ARQV1.a.b")).mode == "community"


def test_sign_rejects_invalid_claims(tmp_path):
    from ee.scripts.sign_license import generate_keypair, main, sign

    priv = tmp_path / "priv.pem"
    generate_keypair(priv)
    base = {
        "license_id": "lic_x",
        "customer": "C",
        "issued_at": "2026-12-04",
        "expires_at": "2027-12-04",
        "max_active_users": 10,
        "features": ["sso"],
    }
    with pytest.raises(ValueError, match="data ISO"):
        sign(priv, **{**base, "expires_at": "20271204"})
    with pytest.raises(ValueError, match="max_active_users"):
        sign(priv, **{**base, "max_active_users": -1})
    argv = [
        "--key-file", str(priv), "--license-id", "x", "--customer", "C",
        "--issued-at", "2026-12-04", "--expires-at", "amanhã", "--max-active-users", "1",
    ]  # fmt: skip
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code == 2


def test_sign_works_with_valid_claims_and_cli(tmp_path, capsys, keys):
    from ee.scripts.sign_license import generate_keypair, main

    priv = tmp_path / "priv.pem"
    pub = generate_keypair(priv)
    argv = [
        "--key-file", str(priv), "--license-id", "x", "--customer", "C",
        "--issued-at", "2026-12-04", "--expires-at", "2027-12-04", "--max-active-users", "1",
    ]  # fmt: skip
    assert main(argv) == 0
    token = capsys.readouterr().out.strip()
    assert _verify(token, [pub]).state == "valid"


@pytest.mark.parametrize("token", ["ARQV1.ab+/.cd==", "ARQV1.ab+c.ZZ", "ARQV1.abcd.ef=="])
def test_non_urlsafe_alphabet_is_invalid_format(token, keys):
    status = _verify(token, keys)
    assert status.state == "invalid_format"


def test_compact_date_is_invalid_format(key, keys):
    payload = _payload(TODAY) | {"expires_at": "20270101"}
    assert _verify(_sign(key, payload), keys).state == "invalid_format"


def test_malformed_public_key_entries_do_not_raise(key, keys):
    token = _sign(key, _payload(TODAY + timedelta(days=10)))
    assert _verify(token, [123, None, "!!!", "AAAA", *keys]).state == "valid"
    assert _verify(token, [123]).state == "unknown_key"


def test_import_guard_regex_catches_dynamic_imports():
    pattern = re.compile(
        r"^\s*(import ee\b|from ee[\s.])|import_module\(\s*[\"']ee\b|__import__\(\s*[\"']ee\b",
        re.MULTILINE,
    )
    for snippet in (
        'importlib.import_module("ee.license")',
        "__import__('ee.x')",
        "import ee",
        "from ee.x import y",
    ):
        assert pattern.search(snippet), snippet


def test_non_canonical_trailing_bits_rejected(key, keys):
    token = _sign(key, _payload(TODAY + timedelta(days=10)))
    prefix, payload, sig = token.split(".")
    # altera os bits finais não usados do último caractere da assinatura (64 bytes -> 86 chars)
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    last = alphabet.index(sig[-1])
    twisted = sig[:-1] + alphabet[last ^ 1]
    assert _verify(f"{prefix}.{payload}.{twisted}", keys).state == "invalid_format"


def test_malformed_public_key_logs_index_not_content(key, keys, monkeypatch, caplog):
    _enable_log_propagation(monkeypatch)
    token = _sign(key, _payload(TODAY + timedelta(days=10)))
    with caplog.at_level(logging.WARNING):
        status = _verify(token, ["SEGREDO-INVALIDO!!", *keys])
    assert status.state == "valid"
    assert "index 0" in caplog.text
    assert "SEGREDO-INVALIDO" not in caplog.text


def test_load_edition_does_not_accept_public_keys():
    with pytest.raises(TypeError):
        load_edition("ARQV1.a.b", public_keys=["x"])
