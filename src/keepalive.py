"""Keepalive — proactive daily refresh.

Why this exists (intl-cpa keepalive.go, verbatim motivation):
  upstream periodically kills Keycloak offline sessions; once that happens the
  stored refresh token is rejected with 12153 and every call returns 401.
  Refreshing daily keeps the offline session alive, the same way a real client
  would. So the pool must touch every credential at least once a day.

Also runs an expiry sweep: refresh anything within `refresh_ahead` seconds of
its access-token expiry, even if the daily tick hasn't fired yet.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

import jwtutil
from endpoints import Credential
from pool import Pool
from refresh import apply_result, refresh_with_retry

DAILY_WINDOW = 24 * 3600      # refresh once per day
REFRESH_AHEAD = 3600          # also refresh if < 1h of access token left


@dataclass
class KeepaliveReport:
    checked: int = 0
    refreshed: int = 0
    skipped: int = 0
    dead: int = 0
    failed: int = 0
    details: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "checked": self.checked,
            "refreshed": self.refreshed,
            "skipped": self.skipped,
            "dead": self.dead,
            "failed": self.failed,
            "details": self.details,
        }


def _needs_refresh(cred: Credential, now: float, daily_window: int,
                   refresh_ahead: int) -> bool:
    if not cred.refresh_token:
        return False
    if now - cred.last_refresh >= daily_window:
        return True
    if not cred.access_token:
        return True
    # absolute check: refresh only when the token actually expires inside the
    # window. jwtutil.is_expired() applies its own skew, which double-counts.
    exp = jwtutil.expires_at(cred.access_token)
    if exp and exp <= now + refresh_ahead:
        return True
    return False


def run_once(
    pool: Pool,
    *,
    now: float | None = None,
    daily_window: int = DAILY_WINDOW,
    refresh_ahead: int = REFRESH_AHEAD,
    refresh_fn=None,
    sleep=time.sleep,
) -> KeepaliveReport:
    """One keepalive pass over every credential in the store."""
    fn = refresh_fn or refresh_with_retry
    now = time.time() if now is None else now
    rep = KeepaliveReport()

    for cred in pool.store.all():
        rep.checked += 1

        if cred.disabled:
            rep.skipped += 1
            rep.details.append({"uid": cred.uid, "result": "skipped", "why": "disabled"})
            continue

        if not _needs_refresh(cred, now, daily_window, refresh_ahead):
            rep.skipped += 1
            rep.details.append({"uid": cred.uid, "result": "skipped", "why": "fresh"})
            continue

        res = fn(cred)
        apply_result(cred, res)
        pool.store.put(cred)

        if res.ok:
            rep.refreshed += 1
            rep.details.append({"uid": cred.uid, "result": "refreshed"})
        elif res.reason == "session-dead":
            rep.dead += 1
            rep.details.append({"uid": cred.uid, "result": "session-dead"})
        elif res.reason == "no-refresh-token":
            rep.skipped += 1
            rep.details.append({"uid": cred.uid, "result": "skipped", "why": "no-rt"})
        else:
            rep.failed += 1
            rep.details.append({"uid": cred.uid, "result": "failed", "why": res.reason})

    return rep


def due_accounts(pool: Pool, *, now: float | None = None,
                 daily_window: int = DAILY_WINDOW,
                 refresh_ahead: int = REFRESH_AHEAD) -> list[str]:
    """Which uids would be refreshed right now (for dry-run / cron decisions)."""
    now = time.time() if now is None else now
    return [
        c.uid for c in pool.store.all()
        if not c.disabled and _needs_refresh(c, now, daily_window, refresh_ahead)
    ]
