"""Live probe — real network, no valid credentials.

Proves the wiring (URLs, headers, TLS, response shape) against the actual
upstream. Every call here is expected to fail auth; what we assert is the
*shape* of the failure, which is what a real account would see on day one.

Run: python3 tests/test_live_probe.py
Skip with: SKIP_LIVE=1
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

if os.environ.get("SKIP_LIVE"):
    print("SKIP_LIVE set — skipping live probe")
    sys.exit(0)

import httpx

import chat as chatmod
import refresh as refreshmod
from endpoints import CHAT_PATH, REALMS, TOKEN_REFRESH_PATH, Credential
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


def fake_cred(realm: str = "intl") -> Credential:
    return Credential(
        uid="probe-uid",
        access_token=make_token(sub="probe", exp_delta=3600),
        refresh_token=make_token(sub="probe", typ="Offline"),
        realm=realm,
        domain=REALMS[realm].domain_header,
    )


print("\n[live] endpoint reachability")
cli = httpx.Client(timeout=20.0, follow_redirects=False)

# 1. refresh endpoint exists (400/401 = live, 404 = wrong path)
for realm_name in ("intl", "cn"):
    realm = REALMS[realm_name]
    url = realm.realm_base + TOKEN_REFRESH_PATH
    try:
        r = cli.post(url, headers={"Content-Type": "application/json"}, content=b"{}")
        check(f"refresh endpoint live ({realm_name})", r.status_code != 404,
              f"status={r.status_code}")
        check(f"refresh rejects unauth ({realm_name})", r.status_code in (400, 401, 403),
              f"status={r.status_code}")
    except httpx.HTTPError as e:
        check(f"refresh endpoint live ({realm_name})", False, str(e))

# 2. chat endpoint exists
r = cli.post("https://www.codebuddy.ai" + CHAT_PATH,
             headers={"Content-Type": "application/json"}, json={"model": "x", "messages": []})
check("chat endpoint live (intl)", r.status_code != 404, f"status={r.status_code}")
check("chat rejects unauth (intl)", r.status_code in (401, 403), f"status={r.status_code}")

# 3. our client surfaces the auth failure correctly
print("\n[live] client classification")
res = chatmod.chat_once(fake_cred(), [{"role": "user", "content": "ping"}], timeout=25.0)
check("client: not ok with bogus token", not res.ok)
check("client: classified as auth", res.kind in (chatmod.AUTH_FAIL, chatmod.FATAL),
      f"kind={res.kind} status={res.status}")
check("client: got a real status", res.status in (400, 401, 403), f"status={res.status}")

# 4. refresh client surfaces the failure correctly
print("\n[live] refresh classification")
rres = refreshmod.refresh_once(fake_cred(), timeout=25.0)
check("refresh: not ok with bogus token", not rres.ok)
check("refresh: not falsely session-dead", rres.reason != "session-dead" or rres.status == 401,
      f"reason={rres.reason} status={rres.status}")
check("refresh: reason classified", rres.reason in ("fatal", "retryable", "session-dead"),
      rres.reason)

# 5. CN chat host resolution
print("\n[live] cn hosts")
cn_hosts = chatmod.chat_hosts(fake_cred("cn"))
check("cn: two hosts configured", len(cn_hosts) == 2, str(cn_hosts))
try:
    r = cli.post(cn_hosts[0] + CHAT_PATH,
                 headers={"Content-Type": "application/json"},
                 json={"model": "x", "messages": []})
    check("cn primary host reachable", r.status_code != 404, f"status={r.status_code}")
except httpx.HTTPError as e:
    check("cn primary host reachable", False, str(e)[:120])

cli.close()

print(f"\n{'='*50}\nPASS {PASS}  FAIL {FAIL}")
if FAILURES:
    print("\nfailures:")
    for f in FAILURES:
        print("  -", f)
sys.exit(1 if FAIL else 0)
