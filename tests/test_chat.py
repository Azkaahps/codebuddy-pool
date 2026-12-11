"""Offline suite for the chat client. Run: python3 tests/test_chat.py"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

import httpx

from chat import (
    AUTH_FAIL,
    FATAL,
    OK,
    QUOTA,
    RETRYABLE,
    chat_hosts,
    chat_once,
    classify,
)
from endpoints import Credential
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


def cred(**kw) -> Credential:
    base = dict(
        uid="u-1",
        access_token=make_token(sub="u-1", exp_delta=3600),
        refresh_token=make_token(sub="u-1", typ="Offline"),
        realm="intl",
    )
    base.update(kw)
    return Credential(**base)


def mock(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def sse_body(*pieces: str, model: str = "deepseek-v4-flash") -> str:
    lines = []
    for p in pieces:
        obj = {"model": model, "choices": [{"delta": {"content": p}}]}
        lines.append("data: " + json.dumps(obj))
        lines.append("")
    obj = {"model": model, "choices": [{"delta": {}}],
           "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}
    lines.append("data: " + json.dumps(obj))
    lines.append("")
    lines.append("data: [DONE]")
    return "\n".join(lines)


# ── classification ─────────────────────────────────────────────────────────
print("\n[module 5] chat classify")
check("200 -> ok", classify(200, "") == OK)
check("401 -> auth", classify(401, "") == AUTH_FAIL)
check("403 -> auth", classify(403, "") == AUTH_FAIL)
check("429 -> quota", classify(429, "") == QUOTA)
check("500 -> retryable", classify(500, "") == RETRYABLE)
check("502 -> retryable", classify(502, "") == RETRYABLE)
check("400 -> fatal", classify(400, "") == FATAL)
check("404 -> fatal", classify(404, "") == FATAL)

# ── hosts ──────────────────────────────────────────────────────────────────
print("\n[module 5] chat hosts")
check("intl single host", chat_hosts(cred()) == ["https://www.codebuddy.ai"])
cn_hosts = chat_hosts(cred(realm="cn"))
check("cn has wb.tencentbuddy primary", cn_hosts[0] == "https://wb.tencentbuddy.com", str(cn_hosts))
check("cn failover copilot", cn_hosts[1] == "https://copilot.tencent.com", str(cn_hosts))

# ── happy path ─────────────────────────────────────────────────────────────
print("\n[module 5] chat happy path")
seen = {}


def happy(request: httpx.Request) -> httpx.Response:
    seen["url"] = str(request.url)
    seen["auth"] = request.headers.get("authorization", "")
    seen["product"] = request.headers.get("x-product")
    seen["req_flag"] = request.headers.get("x-codebuddy-request")
    seen["domain"] = request.headers.get("x-domain")
    seen["uid"] = request.headers.get("x-user-id")
    seen["payload"] = json.loads(request.content)
    return httpx.Response(200, text=sse_body("Hello", ", ", "tater!"))


r = chat_once(cred(), [{"role": "user", "content": "hi"}], client=mock(happy))
check("happy: ok", r.ok, r.body)
check("happy: content folded", r.text == "Hello, tater!", repr(r.text))
check("happy: usage parsed", r.usage and r.usage["total_tokens"] == 15, str(r.usage))
check("happy: url /v2/chat/completions",
      seen["url"] == "https://www.codebuddy.ai/v2/chat/completions", seen.get("url", ""))
check("happy: bearer sent", seen["auth"].startswith("Bearer ey"))
check("happy: X-Product SaaS", seen["product"] == "SaaS")
check("happy: x-codebuddy-request", seen["req_flag"] == "1")
check("happy: X-Domain", seen["domain"] == "www.codebuddy.ai")
check("happy: X-User-Id", seen["uid"] == "u-1")
check("happy: stream forced true", seen["payload"]["stream"] is True)
check("happy: model forwarded", seen["payload"]["model"] == "deepseek-v4-flash")

# ── auth failure ───────────────────────────────────────────────────────────
print("\n[module 5] chat failures")
calls = {"n": 0}


def unauthorized(request: httpx.Request) -> httpx.Response:
    calls["n"] += 1
    return httpx.Response(401, text='{"error":"invalid token"}')


r = chat_once(cred(), [{"role": "user", "content": "hi"}], client=mock(unauthorized))
check("401: not ok", not r.ok)
check("401: kind auth", r.kind == AUTH_FAIL, r.kind)
check("401: no host failover", calls["n"] == 1, f"calls={calls['n']}")

# quota
def quota(request: httpx.Request) -> httpx.Response:
    return httpx.Response(429, text='{"error":"quota exhausted"}')


r = chat_once(cred(), [{"role": "user", "content": "hi"}], client=mock(quota))
check("429: kind quota", r.kind == QUOTA, r.kind)

# fatal 400
def bad(request: httpx.Request) -> httpx.Response:
    return httpx.Response(400, text='{"error":"bad model"}')


r = chat_once(cred(), [{"role": "user", "content": "hi"}], client=mock(bad))
check("400: kind fatal", r.kind == FATAL, r.kind)

# retryable then failover (CN two hosts)
print("\n[module 5] chat failover")
hosts_hit = []


def cn_failover(request: httpx.Request) -> httpx.Response:
    host = request.url.host
    hosts_hit.append(host)
    if host == "wb.tencentbuddy.com":
        return httpx.Response(503, text="upstream busy")
    return httpx.Response(200, text=sse_body("failover works"))


r = chat_once(cred(realm="cn"), [{"role": "user", "content": "hi"}], client=mock(cn_failover))
check("cn failover: ok on second host", r.ok, r.body)
check("cn failover: tried both hosts",
      hosts_hit == ["wb.tencentbuddy.com", "copilot.tencent.com"], str(hosts_hit))
check("cn failover: content ok", r.text == "failover works", repr(r.text))

# retryable exhausts hosts -> retryable
def all_down(request: httpx.Request) -> httpx.Response:
    return httpx.Response(502, text="down")


r = chat_once(cred(realm="cn"), [{"role": "user", "content": "hi"}], client=mock(all_down))
check("all hosts down: retryable", r.kind == RETRYABLE, r.kind)

# network error
def boom(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("dns", request=request)


r = chat_once(cred(), [{"role": "user", "content": "hi"}], client=mock(boom))
check("network error: retryable", r.kind == RETRYABLE, r.kind)

# malformed SSE tolerated
def garbage(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, text="data: not-json\ndata: [DONE]\n")


r = chat_once(cred(), [{"role": "user", "content": "hi"}], client=mock(garbage))
check("garbage SSE: still ok", r.ok, r.kind)
check("garbage SSE: empty text", r.text == "", repr(r.text))

print(f"\n{'='*50}\nPASS {PASS}  FAIL {FAIL}")
if FAILURES:
    print("\nfailures:")
    for f in FAILURES:
        print("  -", f)
sys.exit(1 if FAIL else 0)
