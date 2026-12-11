"""codebuddy-pool — CLI entry.

Commands:
  add         import a credential (paste tokens or a JSON file)
  list        show the pool and each account's health
  refresh     run one keepalive pass now
  chat        send one message through the pool (proves end-to-end)
  probe       live-check endpoints with no credentials
  serve       run an OpenAI-compatible /v1/chat/completions endpoint

Every command reads/writes ~/.codebuddy-pool unless --state is given.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "src"))

import jwtutil
from endpoints import Credential
from keepalive import due_accounts, run_once
from orchestrator import PoolExhausted, call as orch_call
from pool import Pool
from store import Store

DEFAULT_STATE = os.path.expanduser("~/.codebuddy-pool")


def _pool(args) -> Pool:
    return Pool(store=Store(args.state or DEFAULT_STATE))


def _uid_from_token(access: str) -> str:
    try:
        ident = jwtutil.identity(access)
        return str(ident.get("sub") or ident.get("user_id") or "")
    except ValueError:
        return ""


def cmd_add(args) -> int:
    pool = _pool(args)
    if args.file:
        data = json.load(open(args.file, encoding="utf-8"))
    else:
        data = json.loads(args.json)

    access = data.get("access_token") or data.get("accessToken") or ""
    refresh = data.get("refresh_token") or data.get("refreshToken") or ""
    if not access:
        print("error: access_token required", file=sys.stderr)
        return 2

    uid = data.get("uid") or data.get("user_id") or _uid_from_token(access)
    if not uid:
        print("error: cannot derive uid (pass uid explicitly)", file=sys.stderr)
        return 2

    existing = pool.store.find_by_identity(uid=uid)
    if existing is not None:
        print(f"exists: {uid} (updating credentials, order preserved)")
        existing.access_token = access
        if refresh:
            existing.refresh_token = refresh
        existing.realm = data.get("realm", existing.realm)
        pool.store.put(existing)
        return 0

    cred = Credential(
        uid=uid,
        access_token=access,
        refresh_token=refresh,
        realm=data.get("realm", "intl"),
        domain=data.get("domain", ""),
        enterprise_id=data.get("enterprise_id", ""),
        nickname=data.get("nickname", ""),
        email=data.get("email", ""),
    )
    if access:
        try:
            cred.expires_at = jwtutil.expires_at(access)
        except ValueError:
            pass
    pool.store.put(cred)
    print(f"added: {uid} realm={cred.realm} ttl={int(jwtutil.ttl(access))}s")
    return 0


def cmd_list(args) -> int:
    pool = _pool(args)
    snap = pool.snapshot()
    if args.json:
        print(json.dumps(snap, indent=2, ensure_ascii=False))
        return 0
    print(f"pool: {snap['healthy']}/{snap['total']} healthy  state={pool.store.root}")
    if not snap["accounts"]:
        print("  (empty)")
    for a in snap["accounts"]:
        mark = "OK " if a["available"] else "-- "
        ttl = a["ttl_s"]
        ttl_s = f"{ttl // 86400}d{(ttl % 86400) // 3600}h" if ttl > 3600 else f"{ttl}s"
        line = f"  {mark} {a['uid'][:20]:<20} {a['realm']:<5} ttl={ttl_s:<8}"
        if a["reason"]:
            line += f" [{a['reason']}]"
        if a["last_error"]:
            line += f" err={a['last_error']}"
        print(line)
    return 0


def cmd_refresh(args) -> int:
    pool = _pool(args)
    if args.dry_run:
        due = due_accounts(pool)
        print(f"due: {len(due)} -> {due}")
        return 0
    rep = run_once(pool)
    print(json.dumps(rep.to_dict(), indent=2))
    return 0 if rep.failed == 0 and rep.dead == 0 else 1


def cmd_chat(args) -> int:
    pool = _pool(args)
    messages = [{"role": "user", "content": args.prompt}]
    try:
        out = orch_call(pool, messages, model=args.model, max_tokens=args.max_tokens)
    except PoolExhausted as e:
        print(f"exhausted: {e}", file=sys.stderr)
        return 1
    print(out.text)
    if args.verbose:
        print(f"\n--- uid={out.uid} model={out.model} usage={out.usage}", file=sys.stderr)
    return 0


def cmd_probe(args) -> int:
    import subprocess
    here = os.path.dirname(os.path.abspath(__file__))
    return subprocess.call([sys.executable, os.path.join(here, "tests", "test_live_probe.py")])


def cmd_serve(args) -> int:
    from server import serve
    return serve(host=args.host, port=args.port, state=args.state or DEFAULT_STATE)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="codebuddy-pool")
    ap.add_argument("--state", help=f"state dir (default {DEFAULT_STATE})")
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("add", help="import a credential")
    g = a.add_mutually_exclusive_group(required=True)
    g.add_argument("--json", help="inline JSON with access_token/refresh_token")
    g.add_argument("--file", help="path to JSON file")
    a.set_defaults(fn=cmd_add)

    l = sub.add_parser("list", help="show pool health")
    l.add_argument("--json", action="store_true")
    l.set_defaults(fn=cmd_list)

    r = sub.add_parser("refresh", help="run keepalive once")
    r.add_argument("--dry-run", action="store_true")
    r.set_defaults(fn=cmd_refresh)

    c = sub.add_parser("chat", help="send one message through the pool")
    c.add_argument("prompt")
    c.add_argument("--model", default="deepseek-v4-flash")
    c.add_argument("--max-tokens", type=int, default=256)
    c.add_argument("--verbose", action="store_true")
    c.set_defaults(fn=cmd_chat)

    p = sub.add_parser("probe", help="live endpoint check")
    p.set_defaults(fn=cmd_probe)

    s = sub.add_parser("serve", help="OpenAI-compatible server")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8791)
    s.set_defaults(fn=cmd_serve)

    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
