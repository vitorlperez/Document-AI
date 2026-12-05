"""CLI do titular: gera o par de chaves e assina licenças. A chave privada NUNCA vai ao repo.

    python -m ee.scripts.sign_license --generate-keypair --key-file ~/cofre/arquivio.pem
    python -m ee.scripts.sign_license --key-file ~/cofre/arquivio.pem --license-id lic_1 \
        --customer "ACME" --issued-at 2026-12-04 --expires-at 2027-12-04 \
        --max-active-users 50 --features sso,audit_panel
"""

import argparse
import base64
import json
import os
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ee.license.token import PREFIX, SUPPORTED_VERSION, b64url_encode, parse_claims


def _public_b64(key: Ed25519PrivateKey) -> str:
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(raw).decode("ascii")


def generate_keypair(key_file: Path) -> str:
    """Grava a privada (PEM, 0600; não sobrescreve) e devolve a pública em base64."""
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(pem)
    return _public_b64(key)


def sign(
    key_file: Path,
    *,
    license_id: str,
    customer: str,
    issued_at: str,
    expires_at: str,
    max_active_users: int,
    features: list[str],
    instance_id: str | None = None,
) -> str:
    key = serialization.load_pem_private_key(Path(key_file).read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise TypeError("a chave não é Ed25519")
    payload = {
        "v": SUPPORTED_VERSION,
        "license_id": license_id,
        "customer": customer,
        "issued_at": issued_at,
        "expires_at": expires_at,
        "max_active_users": max_active_users,
        "features": features,
        "instance_id": instance_id,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    parse_claims(raw)  # nunca assina um payload que a verificação rejeitaria (ValueError)
    return f"{PREFIX}.{b64url_encode(raw)}.{b64url_encode(key.sign(raw))}"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--key-file", type=Path, required=True)
    p.add_argument("--generate-keypair", action="store_true")
    p.add_argument("--license-id")
    p.add_argument("--customer")
    p.add_argument("--issued-at")
    p.add_argument("--expires-at")
    p.add_argument("--max-active-users", type=int)
    p.add_argument("--features", default="")
    p.add_argument("--instance-id")
    args = p.parse_args(argv)

    if args.generate_keypair:
        print(generate_keypair(args.key_file))
        return 0
    required = ("license_id", "customer", "issued_at", "expires_at", "max_active_users")
    missing = [n for n in required if getattr(args, n) is None]
    if missing:
        p.error("faltam: " + ", ".join("--" + n.replace("_", "-") for n in missing))
    try:
        token = sign(
            args.key_file,
            license_id=args.license_id,
            customer=args.customer,
            issued_at=args.issued_at,
            expires_at=args.expires_at,
            max_active_users=args.max_active_users,
            features=[f for f in args.features.split(",") if f],
            instance_id=args.instance_id,
        )
    except (ValueError, TypeError, OSError) as exc:
        p.error(str(exc))
    print(token)
    return 0


if __name__ == "__main__":
    sys.exit(main())
