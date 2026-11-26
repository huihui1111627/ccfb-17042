from __future__ import annotations

import hashlib
import zlib
from typing import Any, Mapping, Optional, Sequence

HASH_FIELDS = (
    "src_ip",
    "dst_ip",
    "src_port",
    "dst_port",
    "protocol",
    # Optional entropy discriminator used by chunk/packet spraying.  It is not
    # part of a normal fixed five-tuple hash.
    "chunk_id",
    "entropy",
)

HASH_ALGORITHMS = (
    "crc32",
    "fnv1a32",
    "fnv1a64",
    "sha256_64",
)


def _encode_value(value: Any) -> str:
    if isinstance(value, int):
        return str(value)
    return str(value)


def canonical_key(
    fields: Mapping[str, Any],
    selected_fields: Sequence[str],
    seed: int,
) -> bytes:
    """Build a stable, unambiguous hash key from selected header fields."""
    parts = [f"seed={int(seed) & 0xFFFFFFFF}"]
    for name in selected_fields:
        if name not in HASH_FIELDS:
            raise ValueError(f"unsupported hash field: {name}")
        if name not in fields:
            raise KeyError(f"missing hash field {name!r} in packet header")
        parts.append(f"{name}={_encode_value(fields[name])}")
    return "|".join(parts).encode("utf-8")


def hash_value(
    fields: Mapping[str, Any],
    selected_fields: Sequence[str],
    seed: int = 0,
    algorithm: str = "crc32",
) -> int:
    """Return a stable non-negative integer hash.

    Python's built-in ``hash()`` is deliberately not used because its string
    salt changes between interpreter invocations.
    """
    algorithm = algorithm.lower()
    data = canonical_key(fields, selected_fields, seed)

    if algorithm == "crc32":
        return zlib.crc32(data) & 0xFFFFFFFF

    if algorithm == "fnv1a32":
        h = 0x811C9DC5
        for b in data:
            h ^= b
            h = (h * 0x01000193) & 0xFFFFFFFF
        return h

    if algorithm == "fnv1a64":
        h = 0xCBF29CE484222325
        for b in data:
            h ^= b
            h = (h * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
        return h

    if algorithm in ("sha256", "sha256_64"):
        digest = hashlib.sha256(data).digest()
        return int.from_bytes(digest[:8], "big")

    raise ValueError(f"unsupported hash algorithm: {algorithm}")


def _avalanche64(x: int) -> int:
    """SplitMix64 finalizer.

    Raw CRC/FNV low bits have algebraic biases for power-of-two ECMP group
    sizes.  The finalizer is applied only when mapping a digest to a member,
    while :func:`hash_value` still exposes the named digest.
    """
    x &= 0xFFFFFFFFFFFFFFFF
    x = (x + 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF
    x = ((x ^ (x >> 30)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
    x = ((x ^ (x >> 27)) * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
    return x ^ (x >> 31)


def select_egress_index(
    fields: Mapping[str, Any],
    group_size: int,
    selected_fields: Sequence[str],
    seed: int = 0,
    algorithm: str = "crc32",
) -> int:
    """Select an ECMP member index in ``[0, group_size)``."""
    if group_size <= 0:
        raise ValueError("group_size must be positive")
    if group_size == 1:
        return 0
    digest = hash_value(fields, selected_fields, seed, algorithm)
    return _avalanche64(digest) % group_size


def stable_seed(*parts: Any) -> int:
    """Deterministically derive a 32-bit seed from arbitrary configuration parts."""
    payload = "|".join(str(p) for p in parts).encode("utf-8")
    return zlib.crc32(payload) & 0xFFFFFFFF
