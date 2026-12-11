"""Account pool — selection, failover, cooldown.

Rules proven in the wild (buddy-proxy / bridge-ai):
  - Ordered preference: index order is the failover order.
  - 401 credential-invalid -> cooldown 60s, then next candidate.
  - 429 quota-exhausted   -> cooldown 5min, then next candidate.
  - A transient network blip must NOT cool the account (it hits every
    candidate at once; cooling all turns a 1s blip into minutes of outage).
  - Proactive refresh: refresh before use when the access token is near exp.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

import jwtutil
from endpoints import Credential
from refresh import apply_result, refresh_with_retry
from store import Store

COOLDOWN_AUTH = 60.0        # 401 credential invalid
COOLDOWN_QUOTA = 300.0      # 429 quota exhausted
REFRESH_SKEW = 300.0        # refresh if < 5 min left


@dataclass
class Candidate:
    cred: Credential
    available: bool
    reason: str = ""


@dataclass
class Pool:
    store: Store
    cooldowns: dict[str, float] = field(default_factory=dict)  # uid -> until epoch
    last_error: dict[str, str] = field(default_factory=dict)

    # ── selection ───────────────────────────────────────────────────────
    def _cooling(self, uid: str) -> float:
        until = self.cooldowns.get(uid, 0.0)
        return max(0.0, until - time.time())

    def candidates(self) -> list[Candidate]:
        out = []
        for c in self.store.all():
            if c.disabled:
                out.append(Candidate(c, False, "disabled"))
            elif self._cooling(c.uid) > 0:
                out.append(Candidate(c, False, f"cooldown {self._cooling(c.uid):.0f}s"))
            else:
                out.append(Candidate(c, True, ""))
        return out

    def pick(self) -> Credential | None:
        for cand in self.candidates():
            if cand.available:
                return cand.cred
        return None

    def healthy_count(self) -> int:
        return sum(1 for c in self.candidates() if c.available)

    # ── token freshness ─────────────────────────────────────────────────
    def ensure_fresh(self, cred: Credential, *, allow_refresh: bool = True) -> Credential:
        """Refresh if the access token is missing or about to expire."""
        stale = (not cred.access_token) or jwtutil.is_expired(cred.access_token, int(REFRESH_SKEW))
        if not stale or not allow_refresh:
            return cred
        res = refresh_with_retry(cred)
        apply_result(cred, res)
        self.store.put(cred)
        if not res.ok:
            self.mark_failure(cred, res.status, res.reason)
        return cred

    # ── failure handling ────────────────────────────────────────────────
    def mark_failure(self, cred: Credential, status: int, reason: str = "") -> None:
        now = time.time()
        if reason == "session-dead" or status == 401:
            self.cooldowns[cred.uid] = now + COOLDOWN_AUTH
            self.last_error[cred.uid] = f"{status} {reason}".strip()
        elif status == 429:
            self.cooldowns[cred.uid] = now + COOLDOWN_QUOTA
            self.last_error[cred.uid] = "429 quota"
        else:
            # transient: record but do not cool down
            self.last_error[cred.uid] = f"{status} {reason}".strip()

    def mark_success(self, cred: Credential) -> None:
        self.cooldowns.pop(cred.uid, None)
        self.last_error.pop(cred.uid, None)
        cred.fail_count = 0

    # ── rotation ────────────────────────────────────────────────────────
    def rotate_to_end(self, uid: str) -> None:
        """Round-robin: push a used account to the back of the failover order."""
        order = self.store.order()
        if uid in order:
            order.remove(uid)
            order.append(uid)
            self.store.reorder(order)

    def snapshot(self) -> dict:
        cands = self.candidates()
        return {
            "total": len(cands),
            "healthy": sum(1 for c in cands if c.available),
            "accounts": [
                {
                    "uid": c.cred.uid,
                    "nickname": c.cred.nickname,
                    "realm": c.cred.realm,
                    "available": c.available,
                    "reason": c.reason,
                    "note": c.cred.note,
                    "ttl_s": int(jwtutil.ttl(c.cred.access_token)) if c.cred.access_token else 0,
                    "last_error": self.last_error.get(c.cred.uid, ""),
                }
                for c in cands
            ],
        }
