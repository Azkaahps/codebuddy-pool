"""End-to-end suite for the OpenAI-compatible server. Run: python3 tests/test_server.py

Spins the real HTTP server on an ephemeral port against a temp pool, with the
chat layer monkeypatched so no network is touched.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import chat as chatmod
import orchestrator as orchmod
import server as servermod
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


# ── fake upstream ──────────────────────────────────────────────────────────
MODE = {"v": "ok"}


def fake_chat(cred, messages, **kw):
    if MODE["v"] == "ok":
        return ChatResult(ok=True, status=200, kind=chatmod.OK,
                          text="pong from the pool", model=kw.get("model", "m"),
                          usage={"prompt_tokens": 5, "completion_tokens": 3,
                                 "total_tokens": 8})
    if MODE["v"] == "auth":
        return ChatResult(ok=False, status=401, kind=chatmod.AUTH_FAIL)
    return ChatResult(ok=False, status=500, kind=chatmod.RETRYABLE)


# ── temp pool + server ────────────────────────────────────────────────────
tmp = tempfile.mkdtemp(prefix="cbpool-srv-")
store = Store(tmp)
store.put(Credential(uid="u-1", access_token=make_token(sub="u-1", exp_delta=86400),
                     refresh_token=make_token(sub="u-1", typ="Offline"), realm="intl"))
pool = Pool(store=store)

key = servermod.load_or_create_key(tmp)
servermod.Handler.pool = pool
servermod.Handler.api_key = key

httpd = servermod.ThreadingHTTPServer(("127.0.0.1", 0), servermod.Handler)
port = httpd.server_address[1]
threading.Thread(target=httpd.serve_forever, daemon=True).start()
time.sleep(0.2)
BASE = f"http://127.0.0.1:{port}"

# patch the orchestrator's chat function
orchmod.chatmod.chat_once = fake_chat


def req(path, *, method="GET", body=None, auth=True, raw=False):
    url = BASE + path
    data = None if body is None else json.dumps(body).encode()
    r = urllib.request.Request(url, data=data, method=method)
    if body is not None:
        r.add_header("Content-Type", "application/json")
    if auth:
        r.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            payload = resp.read()
            return resp.status, (payload if raw else json.loads(payload or b"{}"))
    except urllib.error.HTTPError as e:
        payload = e.read()
        try:
            return e.code, json.loads(payload or b"{}")
        except json.JSONDecodeError:
            return e.code, {"raw": payload.decode(errors="replace")}


print("\n[module 8] server")

# health
code, body = req("/health", auth=False)
check("health: 200", code == 200, str(code))
check("health: reports pool", body.get("total") == 1, str(body))

# models
code, body = req("/v1/models")
check("models: 200", code == 200, str(code))
check("models: list shape", body.get("object") == "list")
check("models: non-empty", len(body.get("data", [])) >= 1)

# auth enforcement
code, body = req("/v1/models", auth=False)
check("auth: missing key 401", code == 401, str(code))
code, body = req("/v1/models")
check("auth: good key 200", code == 200, str(code))

r = urllib.request.Request(BASE + "/v1/models")
r.add_header("Authorization", "Bearer wrong-key")
try:
    urllib.request.urlopen(r, timeout=5)
    check("auth: wrong key rejected", False, "no 401")
except urllib.error.HTTPError as e:
    check("auth: wrong key rejected", e.code == 401, str(e.code))

# non-stream completion
MODE["v"] = "ok"
code, body = req("/v1/chat/completions", method="POST",
                 body={"model": "deepseek-v4-flash",
                       "messages": [{"role": "user", "content": "ping"}]})
check("chat: 200", code == 200, str(code))
check("chat: object type", body.get("object") == "chat.completion", str(body.get("object")))
check("chat: content", body["choices"][0]["message"]["content"] == "pong from the pool")
check("chat: finish_reason", body["choices"][0]["finish_reason"] == "stop")
check("chat: usage relayed", body["usage"]["total_tokens"] == 8, str(body.get("usage")))
check("chat: id prefix", body["id"].startswith("chatcmpl-"))

# stream completion
code, raw = req("/v1/chat/completions", method="POST",
                body={"model": "deepseek-v4-flash", "stream": True,
                      "messages": [{"role": "user", "content": "ping"}]}, raw=True)
text = raw.decode() if isinstance(raw, bytes) else json.dumps(raw)
check("stream: 200", code == 200, str(code))
check("stream: has data lines", "data: " in text, text[:120])
check("stream: ends with DONE", "[DONE]" in text, text[-80:])
check("stream: carries content", "pong from the pool" in text, text[:200])
check("stream: role chunk", '"role": "assistant"' in text.replace('"role":"assistant"', '"role": "assistant"'), text[:200])

# validation
code, body = req("/v1/chat/completions", method="POST", body={"model": "x"})
check("validate: no messages 400", code == 400, str(code))

code, body = req("/v1/chat/completions", method="POST", body={}, auth=False)
check("validate: unauth first 401", code == 401, str(code))

# pool exhausted -> 503
MODE["v"] = "auth"
code, body = req("/v1/chat/completions", method="POST",
                 body={"messages": [{"role": "user", "content": "x"}]})
check("exhausted: 503", code == 503, str(code))
check("exhausted: error envelope", "error" in body, str(body))

# pool endpoint
MODE["v"] = "ok"
code, body = req("/v1/pool")
check("pool endpoint: 200", code == 200, str(code))
check("pool endpoint: has accounts", "accounts" in body, str(body)[:120])

# 404
code, body = req("/nope")
check("404: unknown path", code == 404, str(code))

httpd.shutdown()
httpd.server_close()

print(f"\n{'='*50}\nPASS {PASS}  FAIL {FAIL}")
if FAILURES:
    print("\nfailures:")
    for f in FAILURES:
        print("  -", f)
sys.exit(1 if FAIL else 0)
