"""OpenAI-compatible front door — /v1/chat/completions, /v1/models.

Zero dependencies beyond httpx: uses http.server so it can drop straight into
a 9router upstream or any OpenAI client.

Auth: clients send `Authorization: Bearer <key>`; the key is read from
`<state>/server.key` (auto-generated on first run, mode 0600). An empty key
file disables the check (loopback-only usage).

Streaming: CodeBuddy upstream only streams, so we relay it as OpenAI SSE
chunks. Non-stream client requests are folded into one JSON response.
"""
from __future__ import annotations

import json
import os
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import chat as chatmod
import jwtutil
from orchestrator import PoolExhausted, call as orch_call
from pool import Pool
from store import Store

DEFAULT_MODELS = [
    "deepseek-v4-flash",
    "deepseek-v4-pro",
    "glm-5.3",
    "kimi-k2.7",
]


def load_or_create_key(state_dir: str) -> str:
    path = os.path.join(state_dir, "server.key")
    if os.path.exists(path):
        return open(path, encoding="utf-8").read().strip()
    key = secrets.token_hex(32)
    os.makedirs(state_dir, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(key)
    os.chmod(path, 0o600)
    return key


class Handler(BaseHTTPRequestHandler):
    pool: Pool = None          # type: ignore[assignment]
    api_key: str = ""
    protocol_version = "HTTP/1.1"

    # ── helpers ────────────────────────────────────────────────────────
    def _json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _err(self, code: int, msg: str, kind: str = "invalid_request_error") -> None:
        self._json(code, {"error": {"message": msg, "type": kind, "code": code}})

    def _authed(self) -> bool:
        if not self.api_key:
            return True
        hdr = self.headers.get("Authorization", "")
        if not hdr.startswith("Bearer "):
            return False
        return secrets.compare_digest(hdr[7:].strip(), self.api_key)

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - stdlib signature
        sys.stderr.write("%s - %s\n" % (self.address_string(), format % args))

    # ── routes ─────────────────────────────────────────────────────────
    def do_GET(self) -> None:
        if self.path in ("/health", "/healthz"):
            snap = self.pool.snapshot()
            self._json(200, {"status": "ok", "healthy": snap["healthy"],
                             "total": snap["total"]})
            return
        if self.path == "/v1/models":
            if not self._authed():
                self._err(401, "invalid api key", "authentication_error")
                return
            now = int(time.time())
            self._json(200, {
                "object": "list",
                "data": [{"id": m, "object": "model", "created": now,
                          "owned_by": "codebuddy-pool"} for m in DEFAULT_MODELS],
            })
            return
        if self.path == "/v1/pool":
            if not self._authed():
                self._err(401, "invalid api key", "authentication_error")
                return
            self._json(200, self.pool.snapshot())
            return
        self._err(404, "not found")

    def do_POST(self) -> None:
        if self.path != "/v1/chat/completions":
            self._err(404, "not found")
            return
        if not self._authed():
            self._err(401, "invalid api key", "authentication_error")
            return

        length = int(self.headers.get("Content-Length") or 0)
        try:
            req = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._err(400, "invalid JSON body")
            return

        messages = req.get("messages") or []
        if not messages:
            self._err(400, "messages required")
            return
        model = req.get("model") or DEFAULT_MODELS[0]
        stream = bool(req.get("stream"))
        max_tokens = int(req.get("max_tokens") or 1024)

        try:
            out = orch_call(self.pool, messages, model=model, max_tokens=max_tokens)
        except PoolExhausted as e:
            self._err(503, f"no healthy account: {e}", "server_error")
            return

        cid = f"chatcmpl-{secrets.token_hex(8)}"
        created = int(time.time())

        if not stream:
            self._json(200, {
                "id": cid,
                "object": "chat.completion",
                "created": created,
                "model": out.model or model,
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": out.text},
                    "finish_reason": "stop",
                }],
                "usage": out.usage or {"prompt_tokens": 0, "completion_tokens": 0,
                                       "total_tokens": 0},
            })
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        def emit(obj: dict) -> None:
            self.wfile.write(b"data: " + json.dumps(obj).encode() + b"\n\n")
            self.wfile.flush()

        emit({"id": cid, "object": "chat.completion.chunk", "created": created,
              "model": out.model or model,
              "choices": [{"index": 0, "delta": {"role": "assistant", "content": out.text},
                           "finish_reason": None}]})
        emit({"id": cid, "object": "chat.completion.chunk", "created": created,
              "model": out.model or model,
              "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def serve(host: str = "127.0.0.1", port: int = 8791, state: str | None = None) -> int:
    state = state or os.path.expanduser("~/.codebuddy-pool")
    pool = Pool(store=Store(state))
    key = load_or_create_key(state)

    Handler.pool = pool
    Handler.api_key = key

    httpd = ThreadingHTTPServer((host, port), Handler)
    snap = pool.snapshot()
    print(f"codebuddy-pool listening on http://{host}:{port}")
    print(f"  state    {state}")
    print(f"  api key  {key}")
    print(f"  pool     {snap['healthy']}/{snap['total']} healthy")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(serve())
