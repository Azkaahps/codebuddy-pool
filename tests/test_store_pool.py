"""Offline suite for store + pool. Run: python3 tests/test_store_pool.py"""
from __future__ import annotations

import os
import shutil
import stat
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

import jwtutil
from endpoints import Credential
from pool import COOLDOWN_AUTH, COOLDOWN_QUOTA, Pool
from store import Store
from factory import make_token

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
        access_token=make_token(sub=uid, typ="Bearer", exp_delta=3600),
        refresh_token=make_token(sub=uid, typ="Offline", exp_delta=30 * 86400),
        realm="intl",
        nickname=f"acct-{uid}",
    )
    base.update(kw)
    return Credential(**base)


TMP = tempfile.mkdtemp(prefix="cbpool-test-")

# ── module 3: store ────────────────────────────────────────────────────────
print("\n[module 3] store")
s = Store(TMP)
check("store: root created", os.path.isdir(TMP))

s.put(cred("u1"))
s.put(cred("u2"))
s.put(cred("u3"))
check("store: order tracked", s.order() == ["u1", "u2", "u3"], str(s.order()))
check("store: get returns cred", s.get("u1").uid == "u1")

p = s.accounts_dir / "u1.json"
mode = stat.S_IMODE(os.stat(p).st_mode)
check("store: file mode 0600", mode == 0o600, oct(mode))

idx_mode = stat.S_IMODE(os.stat(s.index_path).st_mode)
check("store: index mode 0600", idx_mode == 0o600, oct(idx_mode))

# upsert keeps position
s.put(cred("u1", nickname="renamed"))
check("store: upsert keeps order", s.order() == ["u1", "u2", "u3"], str(s.order()))
check("store: upsert updates data", s.get("u1").nickname == "renamed")

# dedupe by refresh token
rt = make_token(sub="u9", typ="Offline")
s.put(cred("u9", refresh_token=rt))
found = s.find_by_identity(refresh_token=rt)
check("store: find by refresh token", found is not None and found.uid == "u9")
check("store: find by uid", s.find_by_identity(uid="u2").uid == "u2")
check("store: find miss returns None", s.find_by_identity(uid="nope") is None)

# delete
check("store: delete returns True", s.delete("u9"))
check("store: delete removes from order", "u9" not in s.order())
check("store: delete twice returns False", not s.delete("u9"))

# reorder
s.reorder(["u3", "u1", "u2"])
check("store: reorder applied", s.order() == ["u3", "u1", "u2"], str(s.order()))
s.reorder(["u2", "u3", "u1", "ghost"])
check("store: reorder drops unknown", "ghost" not in s.order())

# corrupt file tolerated
bad = s.accounts_dir / "u2.json"
bad.write_text("{not json")
check("store: corrupt file -> None", s.get("u2") is None)
check("store: all() skips corrupt", len(s.all()) == 2, str(len(s.all())))
s.put(cred("u2"))
check("store: rewrite repairs corrupt", s.get("u2") is not None)

# unsafe uid rejected
try:
    s.put(cred("../../etc/passwd"))
    check("store: rejects path traversal", False, "no raise")
except ValueError:
    check("store: rejects path traversal", True)

# atomic write leaves no temp files
leftovers = [f for f in os.listdir(s.accounts_dir) if f.startswith(".tmp-")]
check("store: no temp leftovers", not leftovers, str(leftovers))

# persistence across instances (u1,u2,u3 after the repair above)
s2 = Store(TMP)
check("store: reload sees accounts", len(s2.all()) == 3, str(len(s2.all())))

# ── module 4: pool ─────────────────────────────────────────────────────────
print("\n[module 4] pool")
pool = Pool(store=s2)
check("pool: pick returns first", pool.pick().uid == s2.order()[0])
check("pool: healthy count", pool.healthy_count() == 3, str(pool.healthy_count()))

# cooldown auth 401
c1 = pool.pick()
pool.mark_failure(c1, 401, "fatal")
check("pool: 401 cools account", pool._cooling(c1.uid) > 0)
check("pool: picks next after cooldown", pool.pick().uid != c1.uid)
check("pool: healthy drops", pool.healthy_count() == 2, str(pool.healthy_count()))

# cooldown 429 longer
c2 = pool.pick()
pool.mark_failure(c2, 429, "quota")
cool = pool._cooling(c2.uid)
check("pool: 429 cooldown ~5min", COOLDOWN_QUOTA - 5 <= cool <= COOLDOWN_QUOTA, f"{cool:.0f}")

# transient does not cool
pool2 = Pool(store=s2)
c3 = pool2.pick()
pool2.mark_failure(c3, 502, "retryable")
check("pool: 5xx does NOT cool", pool2._cooling(c3.uid) == 0)
check("pool: 5xx still pickable", pool2.pick().uid == c3.uid)
check("pool: 5xx recorded as last_error", "502" in pool2.last_error.get(c3.uid, ""))

# mark_success clears
pool2.mark_success(c3)
check("pool: success clears error", c3.uid not in pool2.last_error)

# disabled account skipped
d = cred("u-dead", disabled=True, note="[SESSION-DEAD]")
s2.put(d)
pool3 = Pool(store=s2)
cands = {c.cred.uid: c for c in pool3.candidates()}
check("pool: disabled not available", not cands["u-dead"].available)
check("pool: disabled reason", cands["u-dead"].reason == "disabled")

# all cooling -> pick None
pool4 = Pool(store=Store(tempfile.mkdtemp(prefix="cbpool-empty-")))
check("pool: empty pool pick None", pool4.pick() is None)
pool5 = Pool(store=s2)
for cand in pool5.candidates():
    if cand.available:
        pool5.mark_failure(cand.cred, 401, "fatal")
check("pool: all cooled -> None", pool5.pick() is None)

# rotation moves to end
pool6 = Pool(store=s2)
first = pool6.pick().uid
pool6.rotate_to_end(first)
check("pool: rotate pushes to end", s2.order()[-1] == first, str(s2.order()))
check("pool: pick now different", pool6.pick().uid != first)

# ensure_fresh refreshes stale token (monkeypatched, no network)
import pool as pool_mod

stale = cred("u-fresh", access_token=make_token(sub="u-fresh", exp_delta=-10))
s2.put(stale)
calls = {"n": 0}
new_tok = make_token(sub="u-fresh", exp_delta=3600)


def fake_refresh(cred, **kw):
    calls["n"] += 1
    from refresh import RefreshResult
    return RefreshResult(ok=True, status=200, reason="refreshed",
                         access_token=new_tok, refresh_token=make_token(sub="u-fresh", typ="Offline"),
                         expires_in=3600, refresh_expires_in=2592000)


orig = pool_mod.refresh_with_retry
pool_mod.refresh_with_retry = fake_refresh
try:
    p7 = Pool(store=s2)
    got = p7.ensure_fresh(p7.store.get("u-fresh"))
    check("pool: ensure_fresh refreshed stale", calls["n"] == 1, f"calls={calls['n']}")
    check("pool: new token applied", got.access_token == new_tok)
    check("pool: persisted to disk", s2.get("u-fresh").access_token == new_tok)

    calls["n"] = 0
    fresh = s2.get("u-fresh")
    p7.ensure_fresh(fresh)
    check("pool: no refresh when fresh", calls["n"] == 0, f"calls={calls['n']}")
finally:
    pool_mod.refresh_with_retry = orig

# snapshot shape
snap = Pool(store=s2).snapshot()
check("pool: snapshot has total", "total" in snap)
check("pool: snapshot has accounts list", isinstance(snap.get("accounts"), list))

shutil.rmtree(TMP, ignore_errors=True)
print(f"\n{'='*50}\nPASS {PASS}  FAIL {FAIL}")
if FAILURES:
    print("\nfailures:")
    for f in FAILURES:
        print("  -", f)
sys.exit(1 if FAIL else 0)
