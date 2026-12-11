"""Offline suite — no network. Run: python3 tests/test_refresh.py"""
from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

import httpx

import jwtutil
from endpoints import Credential, is_session_dead
from refresh import apply_result, refresh_once, refresh_with_retry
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


def make_cred(**kw) -> Credential:
    base = dict(
        uid="u-1",
        access_token=make_token(sub="u-1", typ="Bearer", exp_delta=-10),
        refresh_token=make_token(sub="u-1", typ="Offline", exp_delta=30 * 86400),
        realm="intl",
    )
    base.update(kw)
    return Credential(**base)


def mock_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


# ── module 1: jwtutil ──────────────────────────────────────────────────────
print("\n[module 1] jwtutil")
t_bearer = make_token(sub="acct-A", typ="Bearer", exp_delta=3600)
t_offline = make_token(sub="acct-A", typ="Offline", exp_delta=86400)
t_other = make_token(sub="acct-B", typ="Bearer", exp_delta=3600)

check("decode returns claims", jwtutil.decode(t_bearer)["sub"] == "acct-A")
check("header alg read", jwtutil.header(t_bearer)["alg"] == "RS256")
check("offline typ detected", jwtutil.identity(t_offline)["typ"] == "Offline")
check("same_account true for one account", jwtutil.same_account(t_bearer, t_offline))
check("same_account false across accounts", not jwtutil.same_account(t_bearer, t_other))
check("is_expired false for fresh", not jwtutil.is_expired(t_bearer))
check("is_expired true for stale", jwtutil.is_expired(make_token(exp_delta=-3600)))
check("ttl positive", jwtutil.ttl(t_bearer) > 3000)

try:
    jwtutil.decode("not-a-jwt")
    check("rejects malformed", False, "no raise")
except ValueError:
    check("rejects malformed", True)


# ── module 2: refresh client ───────────────────────────────────────────────
print("\n[module 2] refresh client")

# 2a happy path with rotation
new_access = make_token(sub="u-1", typ="Bearer", exp_delta=28 * 86400)
new_refresh = make_token(sub="u-1", typ="Offline", exp_delta=30 * 86400, extra={"rot": 1})
old_refresh = make_token(sub="u-1", typ="Offline", extra={"rot": 0})

captured = {}


def happy(request: httpx.Request) -> httpx.Response:
    captured["url"] = str(request.url)
    captured["refresh_hdr"] = request.headers.get("x-refresh-token")
    captured["product"] = request.headers.get("x-product")
    captured["domain"] = request.headers.get("x-domain")
    captured["source"] = request.headers.get("x-auth-refresh-source")
    body = {
        "code": 0,
        "data": {
            "accessToken": new_access,
            "refreshToken": new_refresh,
            "expiresIn": 2419200000,
            "refreshExpiresIn": 2592000000,
            "domain": "www.codebuddy.ai",
        },
    }
    return httpx.Response(200, text=json.dumps(body))


cred = make_cred(refresh_token=old_refresh)
res = refresh_once(cred, client=mock_client(happy))
check("happy: ok", res.ok, res.reason)
check("happy: url is INTL refresh path",
      captured.get("url") == "https://www.codebuddy.ai/v2/plugin/auth/token/refresh",
      captured.get("url", ""))
check("happy: X-Refresh-Token sent", captured.get("refresh_hdr") == old_refresh)
check("happy: X-Product SaaS", captured.get("product") == "SaaS")
check("happy: X-Domain set", captured.get("domain") == "www.codebuddy.ai")
check("happy: refresh source plugin", captured.get("source") == "plugin")

apply_result(cred, res)
check("rotate: access updated", cred.access_token == new_access)
check("rotate: refresh ROTATED (not dropped)", cred.refresh_token == new_refresh)
check("rotate: refresh differs from old", cred.refresh_token != old_refresh)
check("rotate: expires_at future", cred.expires_at > time.time())
check("rotate: domain stored", cred.domain == "www.codebuddy.ai")
check("rotate: last_refresh set", cred.last_refresh > 0)

# 2b session dead -> terminal, no retry
def dead(request: httpx.Request) -> httpx.Response:
    return httpx.Response(401, text='{"code":12153,"msg":"Offline user session not found"}')


cred2 = make_cred()
res2 = refresh_once(cred2, client=mock_client(dead))
check("dead: not ok", not res2.ok)
check("dead: classified session-dead", res2.reason == "session-dead", res2.reason)
check("dead: not retryable", not res2.retryable)
apply_result(cred2, res2)
check("dead: cred disabled", cred2.disabled)
check("dead: note tagged", cred2.note.startswith("[SESSION-DEAD]"))

calls = {"n": 0}


def dead_counted(request: httpx.Request) -> httpx.Response:
    calls["n"] += 1
    return httpx.Response(401, text='{"code":12153,"msg":"Offline user session not found"}')


refresh_with_retry(make_cred(), client=mock_client(dead_counted), sleep=lambda _s: None)
check("dead: retry loop stops at 1 attempt", calls["n"] == 1, f"attempts={calls['n']}")

# 2c 5xx -> retryable, exhausts attempts
calls2 = {"n": 0}


def flaky(request: httpx.Request) -> httpx.Response:
    calls2["n"] += 1
    return httpx.Response(503, text="upstream busy")


res3 = refresh_with_retry(make_cred(), max_attempts=3,
                          client=mock_client(flaky), sleep=lambda _s: None)
check("5xx: retried to max", calls2["n"] == 3, f"attempts={calls2['n']}")
check("5xx: final not ok", not res3.ok)
check("5xx: reason retryable", res3.reason == "retryable", res3.reason)

# 2d recovers on 2nd attempt
calls3 = {"n": 0}


def flaky_then_ok(request: httpx.Request) -> httpx.Response:
    calls3["n"] += 1
    if calls3["n"] == 1:
        return httpx.Response(502, text="bad gateway")
    return happy(request)


res4 = refresh_with_retry(make_cred(), max_attempts=3,
                          client=mock_client(flaky_then_ok), sleep=lambda _s: None)
check("recover: ok after retry", res4.ok, res4.reason)
check("recover: exactly 2 attempts", calls3["n"] == 2, f"attempts={calls3['n']}")

# 2e 400 non-12153 -> fatal, no retry
calls4 = {"n": 0}


def bad_request(request: httpx.Request) -> httpx.Response:
    calls4["n"] += 1
    return httpx.Response(400, text='{"code":400,"msg":"invalid param"}')


res5 = refresh_with_retry(make_cred(), max_attempts=4,
                          client=mock_client(bad_request), sleep=lambda _s: None)
check("400 other: fatal", res5.reason == "fatal", res5.reason)
check("400 other: single attempt", calls4["n"] == 1, f"attempts={calls4['n']}")

# 2f network error -> retryable
def boom(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("dns down", request=request)


res6 = refresh_once(make_cred(), client=mock_client(boom))
check("neterr: retryable", res6.reason == "retryable", res6.reason)

# 2g no refresh token
res7 = refresh_once(make_cred(refresh_token=""))
check("no-rt: rejected", res7.reason == "no-refresh-token", res7.reason)

# 2h 200 but envelope code != 0
def bad_envelope(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, text='{"code":500,"msg":"internal"}')


res8 = refresh_once(make_cred(), client=mock_client(bad_envelope))
check("bad envelope: fatal", res8.reason == "fatal", res8.reason)

# 2i 200 with snake_case keys
def snake(request: httpx.Request) -> httpx.Response:
    body = {"data": {"access_token": new_access, "refresh_token": new_refresh,
                     "expiresIn": 1000}}
    return httpx.Response(200, text=json.dumps(body))


res9 = refresh_once(make_cred(), client=mock_client(snake))
check("snake_case keys parsed", res9.ok and res9.access_token == new_access, res9.reason)

# 2j CN realm routing
captured_cn = {}


def cn_handler(request: httpx.Request) -> httpx.Response:
    captured_cn["url"] = str(request.url)
    captured_cn["domain"] = request.headers.get("x-domain")
    return httpx.Response(200, text=json.dumps(
        {"code": 0, "data": {"accessToken": new_access, "refreshToken": new_refresh}}))


refresh_once(make_cred(realm="cn"), client=mock_client(cn_handler))
check("cn: routes to copilot.tencent.com",
      captured_cn["url"] == "https://copilot.tencent.com/v2/plugin/auth/token/refresh",
      captured_cn.get("url", ""))
check("cn: X-Domain is cn", captured_cn["domain"] == "www.codebuddy.cn")

# 2k is_session_dead unit
check("session_dead: 401+marker", is_session_dead(401, '{"code":12153}'))
check("session_dead: 400+marker", is_session_dead(400, "Offline user session not found"))
check("session_dead: 200 not dead", not is_session_dead(200, "12153"))
check("session_dead: 500 not dead", not is_session_dead(500, "12153"))

# 2l failure counter
cred3 = make_cred()
apply_result(cred3, RefreshResult_stub := type(res5)(**{**res5.__dict__}))
check("fail_count increments on fatal", cred3.fail_count == 1, str(cred3.fail_count))


print(f"\n{'='*50}\nPASS {PASS}  FAIL {FAIL}")
if FAILURES:
    print("\nfailures:")
    for f in FAILURES:
        print("  -", f)
sys.exit(1 if FAIL else 0)
