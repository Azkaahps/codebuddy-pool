"""Offline suite for keepalive. Run: python3 tests/test_keepalive.py"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

import keepalive as ka
from endpoints import Credential
from factory import make_token
from pool import Pool
from refresh import RefreshResult
from store import Store
import tempfile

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
        # a real INTL access token lives ~28 days; use 24h here so a "fresh"
        # account is genuinely outside the 1h refresh-ahead window.
        access_token=make_token(sub=uid, exp_delta=86400),
        refresh_token=make_token(sub=uid, typ="Offline"),
        realm="intl",
        last_refresh=time.time(),
    )
    base.update(kw)
    return Credential(**base)


def pool_with(items: list[Credential]) -> Pool:
    s = Store(tempfile.mkdtemp(prefix="cbpool-ka-"))
    for c in items:
        s.put(c)
    return Pool(store=s)


def ok_refresh(c, **kw):
    return RefreshResult(ok=True, status=200, reason="refreshed",
                         access_token=make_token(sub=c.uid, exp_delta=86400),
                         refresh_token=make_token(sub=c.uid, typ="Offline",
                                                  extra={"rot": int(time.time())}),
                         expires_in=86400, refresh_expires_in=2592000)


print("\n[module 7] keepalive")
now = time.time()

# fresh account skipped
p = pool_with([cred("fresh", last_refresh=now)])
calls = {"n": 0}


def counting(c, **kw):
    calls["n"] += 1
    return ok_refresh(c)


rep = ka.run_once(p, now=now, refresh_fn=counting)
check("fresh: skipped", rep.skipped == 1 and rep.refreshed == 0, str(rep.to_dict()))
check("fresh: no refresh call", calls["n"] == 0, str(calls["n"]))

# stale daily -> refreshed
_old = cred("old", last_refresh=now - 25 * 3600)
_old_token = _old.access_token
p = pool_with([_old])
calls["n"] = 0
rep = ka.run_once(p, now=now, refresh_fn=counting)
check("daily-stale: refreshed", rep.refreshed == 1, str(rep.to_dict()))
check("daily-stale: called once", calls["n"] == 1, str(calls["n"]))
check("daily-stale: last_refresh updated",
      p.store.get("old").last_refresh > now - 60, str(p.store.get("old").last_refresh))
check("daily-stale: token rotated", p.store.get("old").access_token != _old_token)

# near-expiry -> refreshed even if daily fresh
p = pool_with([cred("soon", access_token=make_token(sub="soon", exp_delta=600),
                    last_refresh=now)])
calls["n"] = 0
rep = ka.run_once(p, now=now, refresh_fn=counting)
check("near-expiry: refreshed", rep.refreshed == 1, str(rep.to_dict()))

# disabled skipped
p = pool_with([cred("dead", disabled=True, note="[SESSION-DEAD]", last_refresh=now - 48 * 3600)])
calls["n"] = 0
rep = ka.run_once(p, now=now, refresh_fn=counting)
check("disabled: skipped", rep.skipped == 1 and rep.refreshed == 0, str(rep.to_dict()))
check("disabled: no call", calls["n"] == 0)

# session dead during refresh
p = pool_with([cred("dies", last_refresh=now - 25 * 3600)])


def dead_fn(c, **kw):
    return RefreshResult(ok=False, status=401, reason="session-dead")


rep = ka.run_once(p, now=now, refresh_fn=dead_fn)
check("dead: counted", rep.dead == 1, str(rep.to_dict()))
check("dead: account disabled", p.store.get("dies").disabled)
check("dead: note tagged", p.store.get("dies").note.startswith("[SESSION-DEAD]"))

# retryable failure
p = pool_with([cred("flaky", last_refresh=now - 25 * 3600)])


def fail_fn(c, **kw):
    return RefreshResult(ok=False, status=503, reason="retryable")


rep = ka.run_once(p, now=now, refresh_fn=fail_fn)
check("failed: counted", rep.failed == 1, str(rep.to_dict()))
check("failed: not disabled", not p.store.get("flaky").disabled)
check("failed: fail_count bumped", p.store.get("flaky").fail_count == 1,
      str(p.store.get("flaky").fail_count))

# no refresh token
p = pool_with([cred("nort", refresh_token="", last_refresh=now - 25 * 3600)])
rep = ka.run_once(p, now=now, refresh_fn=counting)
check("no-rt: skipped", rep.skipped == 1, str(rep.to_dict()))

# missing access token triggers refresh
p = pool_with([cred("empty", access_token="", last_refresh=now)])
rep = ka.run_once(p, now=now, refresh_fn=ok_refresh)
check("empty-access: refreshed", rep.refreshed == 1, str(rep.to_dict()))

# mixed batch accounting
p = pool_with([
    cred("m1", last_refresh=now),
    cred("m2", last_refresh=now - 25 * 3600),
    cred("m3", disabled=True, last_refresh=now - 25 * 3600),
])
rep = ka.run_once(p, now=now, refresh_fn=ok_refresh)
d = rep.to_dict()
check("mixed: checked 3", d["checked"] == 3, str(d))
check("mixed: refreshed 1", d["refreshed"] == 1, str(d))
check("mixed: skipped 2", d["skipped"] == 2, str(d))
check("mixed: counts sum to checked",
      d["refreshed"] + d["skipped"] + d["dead"] + d["failed"] == d["checked"], str(d))

# due_accounts dry run
p = pool_with([
    cred("d1", last_refresh=now),
    cred("d2", last_refresh=now - 25 * 3600),
    cred("d3", disabled=True, last_refresh=now - 25 * 3600),
])
due = ka.due_accounts(p, now=now)
check("due: only stale enabled", due == ["d2"], str(due))

print(f"\n{'='*50}\nPASS {PASS}  FAIL {FAIL}")
if FAILURES:
    print("\nfailures:")
    for f in FAILURES:
        print("  -", f)
sys.exit(1 if FAIL else 0)
