"""Endpoint + header map for CodeBuddy INTL (global) vs CN.

Verified by probe (2026-12-11):
  POST https://www.codebuddy.ai/v2/plugin/auth/token/refresh   -> 400 (endpoint live, needs headers)
  POST https://copilot.tencent.com/v2/plugin/auth/token/refresh -> 400
  POST https://www.codebuddy.ai/v2/chat/completions             -> 401 (endpoint live, needs auth)

Refresh contract (from intl-cpa keepalive.go + workbuddy2api direct client):
  POST <realm-base>/v2/plugin/auth/token/refresh
  Headers: X-Refresh-Token, X-Auth-Refresh-Source: plugin, X-Product: SaaS,
           Authorization: Bearer <old_access> (CN client sends it; INTL tolerates it)
  Body: empty
  Response envelope: {"code":0,"data":{"accessToken","refreshToken","expiresIn","refreshExpiresIn","domain"}}
  Rotation: the endpoint returns a NEW refresh token -> must persist it.
  Dead session marker: 12153 / "Offline user session not found"
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Realm:
    name: str
    api_base: str      # chat + plugin api host
    realm_base: str    # keycloak realm host (same as api_base in practice)
    domain_header: str  # X-Domain value
    internet_env: str | None


INTL = Realm(
    name="intl",
    api_base="https://www.codebuddy.ai",
    realm_base="https://www.codebuddy.ai",
    domain_header="www.codebuddy.ai",
    internet_env=None,          # INTL = unset CODEBUDDY_INTERNET_ENVIRONMENT
)

CN = Realm(
    name="cn",
    api_base="https://copilot.tencent.com",
    realm_base="https://copilot.tencent.com",
    domain_header="www.codebuddy.cn",
    internet_env="internal",
)

# Chat failover order for CN (bridge-ai verified): primary then copilot.
CN_CHAT_FALLBACK = [
    "https://wb.tencentbuddy.com",
    "https://copilot.tencent.com",
]

REALMS = {"intl": INTL, "cn": CN}

TOKEN_REFRESH_PATH = "/v2/plugin/auth/token/refresh"
CHAT_PATH = "/v2/chat/completions"

# Business codes
CODE_OK = 0
CODE_SESSION_DEAD = 12153

SESSION_DEAD_MARKERS = ("Offline user session not found", "12153")


def is_session_dead(status: int, body: str) -> bool:
    """A revoked Keycloak offline session. Retrying is pointless; re-login needed."""
    if status not in (400, 401):
        return False
    return any(m in body for m in SESSION_DEAD_MARKERS)


@dataclass
class Credential:
    """One CodeBuddy account. This is the asset; GitHub cookies are gone by now."""
    uid: str
    access_token: str
    refresh_token: str
    realm: str = "intl"
    domain: str = ""
    enterprise_id: str = ""
    expires_at: float = 0.0          # epoch seconds for access token
    refresh_expires_at: float = 0.0  # epoch seconds for refresh token
    nickname: str = ""
    email: str = ""
    disabled: bool = False
    note: str = ""
    last_refresh: float = 0.0
    fail_count: int = 0

    def to_dict(self) -> dict:
        return {
            "uid": self.uid,
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "realm": self.realm,
            "domain": self.domain,
            "enterprise_id": self.enterprise_id,
            "expires_at": self.expires_at,
            "refresh_expires_at": self.refresh_expires_at,
            "nickname": self.nickname,
            "email": self.email,
            "disabled": self.disabled,
            "note": self.note,
            "last_refresh": self.last_refresh,
            "fail_count": self.fail_count,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Credential":
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in d.items() if k in known})
