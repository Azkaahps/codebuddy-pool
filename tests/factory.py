"""Minimal local JWT factory for offline tests.

Signatures are NOT valid and are never verified by our code (we only read
claims), so a fake signature segment is enough to exercise every path.
"""
from __future__ import annotations

import base64
import json
import time
import uuid


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def make_token(
    *,
    sub: str = "user-1234",
    typ: str = "Bearer",
    exp_delta: int = 28 * 86400,
    email: str = "tater@example.com",
    extra: dict | None = None,
) -> str:
    now = int(time.time())
    header = {"alg": "RS256" if typ == "Bearer" else "HS512", "typ": "JWT"}
    payload = {
        "sub": sub,
        "typ": typ,
        "email": email,
        "iat": now,
        "exp": now + exp_delta,
        # unique per call so two tokens minted in the same second still differ
        "jti": f"jti-{time.time_ns()}-{sub}-{uuid.uuid4().hex[:8]}",
    }
    if extra:
        payload.update(extra)
    h = b64url(json.dumps(header, separators=(",", ":")).encode())
    p = b64url(json.dumps(payload, separators=(",", ":")).encode())
    return f"{h}.{p}.fakesig"
