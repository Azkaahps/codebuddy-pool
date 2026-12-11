"""Chat client — proves a token actually works, and classifies failures.

Endpoint facts (verified by probe + bridge-ai docs):
  INTL chat: POST https://www.codebuddy.ai/v2/chat/completions
  CN  chat: POST https://wb.tencentbuddy.com/v2/chat/completions  (primary)
            POST https://copilot.tencent.com/v2/chat/completions (failover)
  Path is /v2/, not /v1/. Upstream only accepts stream:true.
  Required identity headers: Authorization: Bearer, X-Product: SaaS,
  X-Domain, X-User-Id, x-codebuddy-request: 1
"""
from __future__ import annotations

import json
from dataclasses import dataclass

import httpx

from endpoints import CHAT_PATH, CN_CHAT_FALLBACK, Credential, REALMS

DEFAULT_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"
)

# status classification used by the pool
OK = "ok"
AUTH_FAIL = "auth"        # 401 -> credential invalid, cooldown 60s
QUOTA = "quota"           # 429 -> exhausted, cooldown 5min
RETRYABLE = "retryable"   # 5xx / network
FATAL = "fatal"           # 400 bad request, our fault


@dataclass
class ChatResult:
    ok: bool
    status: int
    kind: str
    text: str = ""
    model: str = ""
    usage: dict | None = None
    body: str = ""


def classify(status: int, body: str) -> str:
    if status == 200:
        return OK
    if status == 401 or status == 403:
        return AUTH_FAIL
    if status == 429:
        return QUOTA
    if status >= 500:
        return RETRYABLE
    return FATAL


def build_headers(cred: Credential, realm_name: str | None = None) -> dict[str, str]:
    realm = REALMS[realm_name or cred.realm]
    h = {
        "Accept": "text/event-stream, application/json",
        "Content-Type": "application/json",
        "User-Agent": DEFAULT_UA,
        "Authorization": f"Bearer {cred.access_token}",
        "X-Product": "SaaS",
        "X-Domain": cred.domain or realm.domain_header,
        "x-codebuddy-request": "1",
    }
    if cred.uid:
        h["X-User-Id"] = cred.uid
    if cred.enterprise_id:
        h["X-Enterprise-Id"] = cred.enterprise_id
        h["X-Tenant-Id"] = cred.enterprise_id
    return h


def chat_hosts(cred: Credential, realm_name: str | None = None) -> list[str]:
    realm = REALMS[realm_name or cred.realm]
    if realm.name == "cn":
        return list(CN_CHAT_FALLBACK)
    return [realm.api_base]


def _parse_sse(text: str) -> tuple[str, dict | None, str]:
    """Fold an SSE stream into (content, usage, model)."""
    chunks: list[str] = []
    usage = None
    model = ""
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if obj.get("model"):
            model = obj["model"]
        if obj.get("usage"):
            usage = obj["usage"]
        for choice in obj.get("choices") or []:
            delta = choice.get("delta") or {}
            piece = delta.get("content")
            if piece:
                chunks.append(piece)
            msg = choice.get("message") or {}
            if msg.get("content"):
                chunks.append(msg["content"])
    return "".join(chunks), usage, model


def chat_once(
    cred: Credential,
    messages: list[dict],
    *,
    model: str = "deepseek-v4-flash",
    timeout: float = 60.0,
    max_tokens: int = 256,
    realm_name: str | None = None,
    client: httpx.Client | None = None,
) -> ChatResult:
    """One attempt against the first reachable host. No retry here."""
    hosts = chat_hosts(cred, realm_name)
    headers = build_headers(cred, realm_name)
    body = {
        "model": model,
        "messages": messages,
        "stream": True,
        "max_tokens": max_tokens,
    }

    owns = client is None
    cli = client or httpx.Client(timeout=timeout, follow_redirects=False)
    last = ChatResult(ok=False, status=0, kind=RETRYABLE, body="no host tried")
    try:
        for host in hosts:
            url = host + CHAT_PATH
            try:
                r = cli.post(url, headers=headers, json=body, timeout=timeout)
            except httpx.HTTPError as e:
                last = ChatResult(ok=False, status=0, kind=RETRYABLE, body=str(e))
                continue
            raw = r.text
            kind = classify(r.status_code, raw)
            if kind == OK:
                content, usage, got_model = _parse_sse(raw)
                return ChatResult(ok=True, status=200, kind=OK, text=content,
                                  model=got_model or model, usage=usage, body=raw[:400])
            last = ChatResult(ok=False, status=r.status_code, kind=kind, body=raw[:500])
            # only failover hosts on retryable; auth/quota/fatal are account-level
            if kind != RETRYABLE:
                return last
    finally:
        if owns:
            cli.close()
    return last
