"""float16 <-> base64 for the committed embedding cache (~3 KB per 1536-d vector, cosine is unaffected)."""
import base64
import struct


def encode(vector: list[float]) -> str:
    return base64.b64encode(struct.pack(f"<{len(vector)}e", *vector)).decode("ascii")


def decode(blob: str) -> list[float]:
    raw = base64.b64decode(blob)
    return list(struct.unpack(f"<{len(raw) // 2}e", raw))
