"""Token refresh client — the critical module.

Contract verified against live endpoints + three independent implementations
(intl-cpa keepalive.go, workbuddy2api direct client, bridge-ai README).

Key behaviours that matter:
  1. The endpoint ROTATES the refresh token. If you drop the new one you
     brick the account on the next refresh. Always persist.
  2. A revoked offline session returns 12153 / "Offline user session not
     found". That is terminal: no retry, no backoff, mark disabled.
  3. Everything else (5xx, timeout, 429) is retryable with backoff.
"""
from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass

import httpx

from endpoints import (
    CODE_OK,
    TOKEN_REFRESH_PATH,
    Credential,
    Realm,
    REALMS,
    is_session_dead,
)

DEFAULT_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"
)


@dataclass
class RefreshResult:
    ok: bool
    status: int
    reason: str = ""          # "refreshed" | "session-dead" | "retryable" | "fatal" | "no-refresh-token"
    access_token: str = ""
    refresh_token: str = ""
    expires_in: int = 0
    refresh_expires_in: int = 0
    domain: str = ""
    body: str = ""

    @property
    def retryable(self) -> bool:
        return self.reason in ("retryable",)


def build_headers(cred: Credential, realm: Realm) -> dict[str, str]:
    h = {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "User-Agent": DEFAULT_UA,
        "X-Refresh-Token": cred.refresh_token,
        "X-Auth-Refresh-Source": "plugin",
        "X-Product": "SaaS",
        "X-Domain": cred.domain or realm.domain_header,
    }
    if cred.access_token:
        h["Authorization"] = f"Bearer {cred.access_token}"
    if cred.uid:
        h["X-User-Id"] = cred.uid
    if cred.enterprise_id:
        h["X-Enterprise-Id"] = cred.enterprise_id
        h["X-Tenant-Id"] = cred.enterprise_id
    return h


def refresh_once(
    cred: Credential,
    *,
    realm_name: str | None = None,
    timeout: float = 20.0,
    client: httpx.Client | None = None,
) -> RefreshResult:
    """One attempt. No retry here — callers compose retries."""
    if not cred.refresh_token:
        return RefreshResult(ok=False, status=0, reason="no-refresh-token")

    realm = REALMS[realm_name or cred.realm]
    url = realm.realm_base + TOKEN_REFRESH_PATH
    headers = build_headers(cred, realm)

    owns = client is None
    cli = client or httpx.Client(timeout=timeout, follow_redirects=False)
    try:
        r = cli.post(url, headers=headers, content=b"", timeout=timeout)
        body = r.text
    except httpx.HTTPError as e:
        return RefreshResult(ok=False, status=0, reason="retryable", body=str(e))
    finally:
        if owns:
            cli.close()

    if is_session_dead(r.status_code, body):
        return RefreshResult(ok=False, status=r.status_code, reason="session-dead", body=body)

    if r.status_code >= 500 or r.status_code == 429:
        return RefreshResult(ok=False, status=r.status_code, reason="retryable", body=body)

    if r.status_code != 200:
        return RefreshResult(ok=False, status=r.status_code, reason="fatal", body=body)

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return RefreshResult(ok=False, status=r.status_code, reason="fatal", body=body[:500])

    code = payload.get("code", CODE_OK)
    if code != CODE_OK:
        if str(code) == "12153":
            return RefreshResult(ok=False, status=r.status_code, reason="session-dead", body=body)
        return RefreshResult(ok=False, status=r.status_code, reason="fatal", body=body)

    data = payload.get("data") or payload
    access = data.get("accessToken") or data.get("access_token") or ""
    refresh = data.get("refreshToken") or data.get("refresh_token") or ""
    if not access:
        return RefreshResult(ok=False, status=r.status_code, reason="fatal", body=body[:500])

    return RefreshResult(
        ok=True,
        status=200,
        reason="refreshed",
        access_token=access,
        refresh_token=refresh,
        expires_in=int(data.get("expiresIn") or 0),
        refresh_expires_in=int(data.get("refreshExpiresIn") or 0),
        domain=data.get("domain") or "",
        body=body,
    )


def refresh_with_retry(
    cred: Credential,
    *,
    max_attempts: int = 4,
    base_delay: float = 1.5,
    max_delay: float = 20.0,
    realm_name: str | None = None,
    client: httpx.Client | None = None,
    sleep=time.sleep,
) -> RefreshResult:
    """Retry only retryable failures; terminal ones return immediately."""
    last = RefreshResult(ok=False, status=0, reason="fatal", body="no attempt")
    for attempt in range(1, max_attempts + 1):
        last = refresh_once(cred, realm_name=realm_name, client=client)
        if last.ok or not last.retryable:
            return last
        if attempt == max_attempts:
            break
        delay = min(max_delay, base_delay * (2 ** (attempt - 1)))
        delay *= 0.8 + random.random() * 0.4  # jitter
        sleep(delay)
    return last


def apply_result(cred: Credential, res: RefreshResult) -> Credential:
    """Write a successful refresh back onto the credential, in place."""
    if not res.ok:
        if res.reason == "session-dead":
            cred.disabled = True
            cred.note = "[SESSION-DEAD] " + cred.note
        else:
            cred.fail_count += 1
        return cred

    now = time.time()
    cred.access_token = res.access_token
    if res.refresh_token:                       # rotation: never drop it
        cred.refresh_token = res.refresh_token
    if res.domain:
        cred.domain = res.domain
    if res.expires_in:
        cred.expires_at = now + res.expires_in
    if res.refresh_expires_in:
        cred.refresh_expires_at = now + res.refresh_expires_in
    cred.last_refresh = now
    cred.fail_count = 0
    if cred.note.startswith("[SESSION-DEAD]"):
        cred.note = cred.note.replace("[SESSION-DEAD]", "").strip()
    return cred
