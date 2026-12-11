"""Credential store — one file per account + an index, atomic writes, 0600.

Layout:
  <state>/index.json            ordered list of uids (+ failover order)
  <state>/accounts/<uid>.json   one Credential each, mode 0600

Why split files: a corrupted write on one account must never take the pool
down with it, and rotation reorders the index without rewriting every cred.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

from endpoints import Credential

DEFAULT_STATE = Path(os.path.expanduser("~/.codebuddy-pool"))


def _atomic_write(path: Path, data: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=path.suffix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)          # atomic on POSIX
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class Store:
    def __init__(self, root: str | Path | None = None):
        self.root = Path(root or DEFAULT_STATE)
        self.accounts_dir = self.root / "accounts"
        self.index_path = self.root / "index.json"
        self.root.mkdir(parents=True, exist_ok=True)
        self.accounts_dir.mkdir(parents=True, exist_ok=True)

    # ── index ───────────────────────────────────────────────────────────
    def read_index(self) -> dict:
        if not self.index_path.exists():
            return {"order": [], "updated": 0}
        try:
            return json.loads(self.index_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {"order": [], "updated": 0}

    def write_index(self, index: dict) -> None:
        index["updated"] = int(time.time())
        _atomic_write(self.index_path, json.dumps(index, indent=2, ensure_ascii=False))

    def order(self) -> list[str]:
        return list(self.read_index().get("order", []))

    # ── accounts ────────────────────────────────────────────────────────
    def _path(self, uid: str) -> Path:
        # Reject anything that could escape the accounts dir. A uid is an
        # opaque server-issued id; slashes and dot-dot have no business here.
        if not uid or uid in (".", ".."):
            raise ValueError(f"unsafe uid: {uid!r}")
        if "/" in uid or "\\" in uid or ".." in uid or "\x00" in uid:
            raise ValueError(f"unsafe uid: {uid!r}")
        safe = "".join(c for c in uid if c.isalnum() or c in "-_.")
        if not safe:
            raise ValueError(f"unsafe uid: {uid!r}")
        return self.accounts_dir / f"{safe}.json"

    def get(self, uid: str) -> Credential | None:
        p = self._path(uid)
        if not p.exists():
            return None
        try:
            return Credential.from_dict(json.loads(p.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError, TypeError):
            return None

    def put(self, cred: Credential) -> None:
        """Upsert. Existing uid keeps its index position (failover order stable)."""
        _atomic_write(self._path(cred.uid),
                      json.dumps(cred.to_dict(), indent=2, ensure_ascii=False))
        idx = self.read_index()
        order = idx.get("order", [])
        if cred.uid not in order:
            order.append(cred.uid)
            idx["order"] = order
            self.write_index(idx)

    def delete(self, uid: str) -> bool:
        p = self._path(uid)
        existed = p.exists()
        if existed:
            p.unlink()
        idx = self.read_index()
        if uid in idx.get("order", []):
            idx["order"] = [u for u in idx["order"] if u != uid]
            self.write_index(idx)
        return existed

    def all(self) -> list[Credential]:
        out: list[Credential] = []
        for uid in self.order():
            c = self.get(uid)
            if c is not None:
                out.append(c)
        return out

    def reorder(self, uids: list[str]) -> None:
        idx = self.read_index()
        known = [u for u in uids if self._path(u).exists()]
        for u in idx.get("order", []):
            if u not in known:
                known.append(u)
        idx["order"] = known
        self.write_index(idx)

    def find_by_identity(self, uid: str | None = None,
                         refresh_token: str | None = None) -> Credential | None:
        """Dedupe helper: an existing account is never overwritten by a re-import."""
        for c in self.all():
            if uid and c.uid == uid:
                return c
            if refresh_token and c.refresh_token == refresh_token:
                return c
        return None
