"""Orchestrator — ties pool + chat together: pick, refresh, call, failover.

This is the module the whole thing exists for. Behaviour:
  1. Pick the healthiest account (index order, cooldowns skipped).
  2. Refresh its access token proactively if near expiry.
  3. Call chat. On auth/quota failure mark the account and try the next.
  4. Retryable failures get one retry on the same account, then move on.
  5. Raise only when every candidate is exhausted.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import chat as chatmod
import jwtutil
from endpoints import Credential
from pool import Pool, REFRESH_SKEW
from refresh import apply_result, refresh_with_retry


class PoolExhausted(RuntimeError):
    pass


@dataclass
class Attempt:
    uid: str
    status: int
    kind: str
    detail: str = ""


@dataclass
class Outcome:
    ok: bool
    text: str = ""
    uid: str = ""
    model: str = ""
    usage: dict | None = None
    attempts: list[Attempt] = field(default_factory=list)


def call(
    pool: Pool,
    messages: list[dict],
    *,
    model: str = "deepseek-v4-flash",
    max_accounts: int = 0,
    per_account_retries: int = 1,
    max_tokens: int = 256,
    chat_fn=None,
) -> Outcome:
    """Run one request across the pool. chat_fn is injectable for tests."""
    fn = chat_fn or chatmod.chat_once
    out = Outcome(ok=False)

    tried = 0
    while True:
        if max_accounts and tried >= max_accounts:
            break
        cred = pool.pick()
        if cred is None:
            break
        tried += 1

        # proactive refresh
        if (not cred.access_token) or jwtutil.is_expired(cred.access_token, int(REFRESH_SKEW)):
            res = refresh_with_retry(cred)
            apply_result(cred, res)
            pool.store.put(cred)
            if not res.ok:
                pool.mark_failure(cred, res.status, res.reason)
                out.attempts.append(Attempt(cred.uid, res.status, "refresh:" + res.reason))
                if res.reason == "session-dead":
                    continue
                # retryable refresh failure: account likely fine, try next anyway
                continue

        # call with limited retries on retryable errors
        for attempt_no in range(per_account_retries + 1):
            r = fn(cred, messages, model=model, max_tokens=max_tokens)
            out.attempts.append(Attempt(cred.uid, r.status, r.kind))

            if r.ok:
                pool.mark_success(cred)
                out.ok = True
                out.text = r.text
                out.uid = cred.uid
                out.model = r.model
                out.usage = r.usage
                return out

            if r.kind == chatmod.RETRYABLE and attempt_no < per_account_retries:
                continue

            pool.mark_failure(cred, r.status, r.kind)
            break

    if not out.ok:
        kinds = ", ".join(f"{a.uid}:{a.kind}" for a in out.attempts) or "empty pool"
        raise PoolExhausted(f"all candidates failed ({kinds})")
    return out
