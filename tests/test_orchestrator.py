"""Offline suite for the orchestrator. Run: python3 tests/test_orchestrator.py"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

import chat as chatmod
import orchestrator as orch
from chat import ChatResult
from endpoints import Credential
from factory import make_token
from pool import Pool
from store import Store

PASS = 0
FAIL = 0
FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        FAILURES.append(f"{name} :: {detail}")
        print(f"  FAIL {name}  {detail}")


def cred(uid: str, **kw) -> Credential:
    base = dict(
        uid=uid,
        access_token=make_token(sub=uid, exp_delta=3600),
        refresh_token=make_token(sub=uid, typ="Offline"),
        realm="intl",
        nickname=uid,
    )
    base.update(kw)
    return Credential(**base)


def fresh_pool(uids: list[str]) -> Pool:
    tmp = tempfile.mkdtemp(prefix="cbpool-orch-")
    s = Store(tmp)
    for u in uids:
        s.put(cred(u))
    return Pool(store=s)


MSGS = [{"role": "user", "content": "hi"}]

# ── happy path ─────────────────────────────────────────────────────────────
print("\n[module 6] orchestrator happy")
p = fresh_pool(["a", "b"])
calls = []


def ok_fn(cred, messages, **kw):
    calls.append(cred.uid)
    return ChatResult(ok=True, status=200, kind=chatmod.OK, text=f"from {cred.uid}",
                      model="deepseek-v4-flash", usage={"total_tokens": 3})


out = orch.call(p, MSGS, chat_fn=ok_fn)
check("happy: ok", out.ok)
check("happy: used first account", out.uid == "a", out.uid)
check("happy: text returned", out.text == "from a")
check("happy: one call", calls == ["a"], str(calls))

# ── failover on auth failure ───────────────────────────────────────────────
print("\n[module 6] orchestrator failover")
p2 = fresh_pool(["a", "b", "c"])
seen = []


def authfail_first(cred, messages, **kw):
    seen.append(cred.uid)
    if cred.uid == "a":
        return ChatResult(ok=False, status=401, kind=chatmod.AUTH_FAIL)
    return ChatResult(ok=True, status=200, kind=chatmod.OK, text="ok on " + cred.uid)


out = orch.call(p2, MSGS, chat_fn=authfail_first)
check("failover: succeeded", out.ok)
check("failover: moved to b", out.uid == "b", out.uid)
check("failover: tried a then b", seen == ["a", "b"], str(seen))
check("failover: a cooled down", p2._cooling("a") > 0)

# ── skip already-cooled account ────────────────────────────────────────────
print("\n[module 6] orchestrator skips cooled")
seen2 = []


def track(cred, messages, **kw):
    seen2.append(cred.uid)
    return ChatResult(ok=True, status=200, kind=chatmod.OK, text="ok")


out = orch.call(p2, MSGS, chat_fn=track)
check("skip: a not retried while cooling", "a" not in seen2, str(seen2))
check("skip: used b", out.uid == "b", out.uid)

# ── quota failover ─────────────────────────────────────────────────────────
print("\n[module 6] orchestrator quota")
p3 = fresh_pool(["q1", "q2"])


def quota_first(cred, messages, **kw):
    if cred.uid == "q1":
        return ChatResult(ok=False, status=429, kind=chatmod.QUOTA)
    return ChatResult(ok=True, status=200, kind=chatmod.OK, text="q2 ok")


out = orch.call(p3, MSGS, chat_fn=quota_first)
check("quota: failover ok", out.ok and out.uid == "q2", out.uid)
check("quota: q1 cooled ~5min", p3._cooling("q1") > 200, f"{p3._cooling('q1'):.0f}")

# ── retryable retried on same account ──────────────────────────────────────
print("\n[module 6] orchestrator retry")
p4 = fresh_pool(["r1"])
n = {"c": 0}


def flaky(cred, messages, **kw):
    n["c"] += 1
    if n["c"] == 1:
        return ChatResult(ok=False, status=503, kind=chatmod.RETRYABLE)
    return ChatResult(ok=True, status=200, kind=chatmod.OK, text="recovered")


out = orch.call(p4, MSGS, chat_fn=flaky, per_account_retries=1)
check("retry: recovered on same account", out.ok and out.text == "recovered", out.text)
check("retry: two calls", n["c"] == 2, str(n["c"]))
check("retry: account not cooled", p4._cooling("r1") == 0)

# ── exhaustion ─────────────────────────────────────────────────────────────
print("\n[module 6] orchestrator exhaustion")
p5 = fresh_pool(["x1", "x2"])


def all_fail(cred, messages, **kw):
    return ChatResult(ok=False, status=401, kind=chatmod.AUTH_FAIL)


try:
    orch.call(p5, MSGS, chat_fn=all_fail, per_account_retries=0)
    check("exhaust: raised", False, "no raise")
except orch.PoolExhausted as e:
    check("exhaust: raised", True)
    check("exhaust: message names accounts", "x1" in str(e) and "x2" in str(e), str(e))

# empty pool
p6 = fresh_pool([])
try:
    orch.call(p6, MSGS, chat_fn=ok_fn)
    check("empty: raised", False, "no raise")
except orch.PoolExhausted as e:
    check("empty: raised", True)
    check("empty: says empty", "empty pool" in str(e), str(e))

# ── proactive refresh then success ─────────────────────────────────────────
print("\n[module 6] orchestrator proactive refresh")
p7 = fresh_pool([])
tmp7 = p7.store
stale = cred("s1", access_token=make_token(sub="s1", exp_delta=-10))
tmp7.put(stale)
p7 = Pool(store=tmp7)

import pool as pool_mod

refreshed_calls = {"n": 0}
newtok = make_token(sub="s1", exp_delta=3600)


def fake_refresh(cred_obj, **kw):
    from refresh import RefreshResult
    refreshed_calls["n"] += 1
    return RefreshResult(ok=True, status=200, reason="refreshed",
                         access_token=newtok,
                         refresh_token=make_token(sub="s1", typ="Offline"),
                         expires_in=3600, refresh_expires_in=2592000)


orig = pool_mod.refresh_with_retry
import orchestrator as orch_mod
orch_mod.refresh_with_retry = fake_refresh
try:
    used_tokens = []

    def capture(cred, messages, **kw):
        used_tokens.append(cred.access_token)
        return ChatResult(ok=True, status=200, kind=chatmod.OK, text="ok")

    out = orch.call(p7, MSGS, chat_fn=capture)
    check("refresh: refreshed before call", refreshed_calls["n"] == 1, str(refreshed_calls["n"]))
    check("refresh: used new token", used_tokens and used_tokens[0] == newtok)
    check("refresh: persisted", tmp7.get("s1").access_token == newtok)
finally:
    orch_mod.refresh_with_retry = orig

# ── session-dead on refresh skips account ──────────────────────────────────
print("\n[module 6] orchestrator dead-session skip")
p8 = fresh_pool([])
p8.store.put(cred("d1", access_token=make_token(sub="d1", exp_delta=-10)))
p8.store.put(cred("d2"))


def dead_refresh(cred_obj, **kw):
    from refresh import RefreshResult
    if cred_obj.uid == "d1":
        return RefreshResult(ok=False, status=401, reason="session-dead")
    return RefreshResult(ok=True, status=200, reason="refreshed",
                         access_token=make_token(sub="d2", exp_delta=3600),
                         expires_in=3600)


orch_mod.refresh_with_retry = dead_refresh
try:
    used = []

    def track2(cred, messages, **kw):
        used.append(cred.uid)
        return ChatResult(ok=True, status=200, kind=chatmod.OK, text="ok")

    out = orch.call(p8, MSGS, chat_fn=track2)
    check("dead: skipped d1", out.uid == "d2", out.uid)
    check("dead: d1 disabled on disk", p8.store.get("d1").disabled)
    check("dead: only d2 called", used == ["d2"], str(used))
finally:
    orch_mod.refresh_with_retry = orig

# ── max_accounts cap ───────────────────────────────────────────────────────
print("\n[module 6] orchestrator max_accounts")
p9 = fresh_pool(["m1", "m2", "m3"])
tried = []


def count_fail(cred, messages, **kw):
    tried.append(cred.uid)
    return ChatResult(ok=False, status=401, kind=chatmod.AUTH_FAIL)


try:
    orch.call(p9, MSGS, chat_fn=count_fail, per_account_retries=0, max_accounts=2)
except orch.PoolExhausted:
    pass
check("max_accounts: stopped at 2", len(tried) == 2, str(tried))

print(f"\n{'='*50}\nPASS {PASS}  FAIL {FAIL}")
if FAILURES:
    print("\nfailures:")
    for f in FAILURES:
        print("  -", f)
sys.exit(1 if FAIL else 0)
