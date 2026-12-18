"""
Minimal one-time-secret link store.

Built so a partner API bearer token (issued via PartnerManager.issue_credential,
see its own docstring) never has to sit permanently in an email or Slack
thread: create_secret() stores the plaintext once and hands back an opaque
token; consume_secret() returns it exactly once and deletes it immediately,
so a link already opened behaves identically to one that never existed.
Anything unclaimed also expires on its own after ttl_seconds, independent of
anyone ever viewing it.

Deliberately NOT encrypted at rest. The protection here is the same model
commercial one-time-secret services use: an unguessable random token in the
URL, single-view-then-delete, and a short TTL — not a durable secrets vault.
This exists for handing off a handful of partner credentials by hand, not as
a general secrets-management system; if that need grows, add encryption
then rather than build it in now for a threat model this doesn't have yet.
"""

import json
import secrets
import time
from pathlib import Path
from threading import Lock
from typing import Any, Dict, Optional

from config import DATA_DIR

DEFAULT_TTL_SECONDS = 24 * 60 * 60  # 24h — plenty of time to reach a partner, short enough to not linger

_lock = Lock()


def _store_path() -> Path:
    path = Path(DATA_DIR) / "shared" / "one_time_secrets.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _load() -> Dict[str, Any]:
    path = _store_path()
    if not path.exists():
        return {}
    return json.loads(path.read_text())


def _save(data: Dict[str, Any]) -> None:
    # No backup-before-write here, unlike every other save_*() in data_store.py —
    # a backup file would keep the plaintext around after the whole point of
    # this store is making sure it doesn't.
    _store_path().write_text(json.dumps(data))


def _purge_expired(data: Dict[str, Any]) -> Dict[str, Any]:
    now = time.time()
    return {token: entry for token, entry in data.items() if entry["expires_at"] > now}


def create_secret(value: str, label: str = "", ttl_seconds: int = DEFAULT_TTL_SECONDS) -> str:
    """Store `value`; return the opaque token that retrieves it exactly once."""
    with _lock:
        data = _purge_expired(_load())
        token = secrets.token_urlsafe(32)
        data[token] = {
            "value": value,
            "label": label,
            "created_at": time.time(),
            "expires_at": time.time() + ttl_seconds,
        }
        _save(data)
        return token


def consume_secret(token: str) -> Optional[str]:
    """Return the secret's value and delete it. Only the first call for a
    given token ever gets a non-None result — every call after that, or
    after expiry, gets None, same as a link that was already opened."""
    with _lock:
        data = _purge_expired(_load())
        entry = data.pop(token, None)
        _save(data)
        return entry["value"] if entry else None


def peek_meta(token: str) -> Optional[Dict[str, Any]]:
    """Label/expiry without consuming — lets the viewer page show a "reveal"
    confirmation before the secret is actually burned, so an email/chat
    link-preview bot prefetching the URL (a GET) can't destroy it before the
    real recipient clicks (the actual reveal is a POST, see api_server.py)."""
    with _lock:
        data = _purge_expired(_load())
        entry = data.get(token)
        if not entry:
            return None
        return {"label": entry["label"], "expires_at": entry["expires_at"]}
