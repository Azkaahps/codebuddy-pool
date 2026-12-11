"""JWT decode helpers — no signature verification (we only read claims).

Used to prove the point from the chat: two tokens minted from the same
account share the same `sub` / user id even though the strings differ.
"""
from __future__ import annotations

import base64
import json
import time
from typing import Any


def _b64url_decode(seg: str) -> bytes:
    pad = "=" * (-len(seg) % 4)
    return base64.urlsafe_b64decode(seg + pad)


def decode(token: str) -> dict[str, Any]:
    """Return the claims payload. Raises ValueError on malformed input."""
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError(f"not a JWT: {len(parts)} segments")
    try:
        return json.loads(_b64url_decode(parts[1]))
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"bad payload: {e}") from e


def header(token: str) -> dict[str, Any]:
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("not a JWT")
    return json.loads(_b64url_decode(parts[0]))


def identity(token: str) -> dict[str, Any]:
    """The fields that decide *which account* this is."""
    c = decode(token)
    return {
        "sub": c.get("sub"),
        "typ": c.get("typ"),
        "user_id": c.get("user_id") or c.get("userId") or c.get("uid"),
        "email": c.get("email"),
        "exp": c.get("exp"),
        "iat": c.get("iat"),
        "jti": c.get("jti"),
    }


def expires_at(token: str) -> float:
    return float(decode(token).get("exp") or 0)


def is_expired(token: str, skew: int = 60) -> bool:
    exp = expires_at(token)
    if not exp:
        return False  # no exp claim -> assume long-lived, let upstream decide
    return time.time() + skew >= exp


def ttl(token: str) -> float:
    exp = expires_at(token)
    return 0.0 if not exp else max(0.0, exp - time.time())


def same_account(token_a: str, token_b: str) -> bool:
    """True when two tokens belong to the same account (same `sub`)."""
    a, b = identity(token_a), identity(token_b)
    key = a.get("sub") or a.get("user_id")
    other = b.get("sub") or b.get("user_id")
    return bool(key) and key == other
