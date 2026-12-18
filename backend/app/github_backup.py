"""
Back up live admin-edited JSON files from the Render disk to GitHub.

The tariff library, incentives and utilities files are edited live through
the admin UIs and live only on Render's persistent disk (they are gitignored
on main). After every save, this module commits the current copy to a
separate branch (default ``data-backup``) of the repo, so there is an
off-server backup and a per-edit history of every rate change.

Design notes:
  * Separate orphan branch, files under ``backups/`` -- never on main and
    never under data/. Pushing to main would trigger a Render redeploy on
    every admin save, and render.yaml's start command copies data/ over
    DATA_DIR, so a tracked copy under data/ could overwrite live edits.
  * Runs on a single background worker thread, so a slow or failed GitHub
    call never blocks or breaks an admin save. Failures are logged only.
  * Reads the file from disk at push time, so rapid saves coalesce, and
    skips the commit when the content matches what is already on GitHub.
  * No-op unless GITHUB_BACKUP_TOKEN is set (fine-grained token limited to
    this repo, Contents: read and write).

Env vars:
  GITHUB_BACKUP_TOKEN   required to enable backups
  GITHUB_BACKUP_REPO    default "malcws/chargg"
  GITHUB_BACKUP_BRANCH  default "data-backup"
"""

import base64
import hashlib
import json
import logging
import os
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

log = logging.getLogger("github_backup")

# Shared files edited live via admin UIs (see .gitignore on main).
BACKED_UP_FILES = ("tariff_library.json", "incentives_config.json", "utilities.json")
BACKUP_PREFIX = "backups/shared/"

_API = "https://api.github.com"
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="github-backup")
_warned_disabled = False


def _settings():
    token = os.getenv("GITHUB_BACKUP_TOKEN", "").strip()
    repo = os.getenv("GITHUB_BACKUP_REPO", "malcws/chargg").strip()
    branch = os.getenv("GITHUB_BACKUP_BRANCH", "data-backup").strip()
    return token, repo, branch


def _request(method: str, path: str, token: str, body: Optional[dict] = None) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        _API + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "chargg-backup",
            **({"Content-Type": "application/json"} if data else {}),
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
        return json.loads(raw) if raw else None


def _blob_sha(content: bytes) -> str:
    """Git's blob hash, so unchanged files can be detected without uploading."""
    return hashlib.sha1(b"blob %d\0" % len(content) + content).hexdigest()


def _push(shared_dir: Path, message: str) -> None:
    token, repo, branch = _settings()
    files = {}
    for name in BACKED_UP_FILES:
        p = shared_dir / name
        if p.exists():
            files[BACKUP_PREFIX + name] = p.read_bytes()
    if not files:
        return

    for attempt in (1, 2):  # one retry if the branch moved underneath us
        try:
            _commit(token, repo, branch, files, message)
            return
        except urllib.error.HTTPError as e:
            if e.code == 422 and attempt == 1:
                continue
            body = e.read().decode(errors="replace")[:300]
            log.error("GitHub backup failed (%s): %s", e.code, body)
            return
        except Exception as e:  # network, DNS, timeout
            log.error("GitHub backup failed: %s", e)
            return


def _commit(token: str, repo: str, branch: str, files: Dict[str, bytes], message: str) -> None:
    ref_path = f"/repos/{repo}/git/refs/heads/{branch}"
    try:
        head_sha = _request("GET", f"/repos/{repo}/git/ref/heads/{branch}", token)["object"]["sha"]
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        head_sha = None

    if head_sha:
        base_tree = _request("GET", f"/repos/{repo}/git/commits/{head_sha}", token)["tree"]["sha"]
        existing = {
            t["path"]: t["sha"]
            for t in _request("GET", f"/repos/{repo}/git/trees/{base_tree}?recursive=1", token)["tree"]
            if t["type"] == "blob"
        }
        changed = {p: c for p, c in files.items() if existing.get(p) != _blob_sha(c)}
        if not changed:
            log.info("GitHub backup: no changes to commit")
            return
    else:
        base_tree, changed = None, files

    tree_entries = []
    for path, content in changed.items():
        blob = _request("POST", f"/repos/{repo}/git/blobs", token,
                        {"content": base64.b64encode(content).decode(), "encoding": "base64"})
        tree_entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})

    tree_body = {"tree": tree_entries}
    if base_tree:
        tree_body["base_tree"] = base_tree
    tree_sha = _request("POST", f"/repos/{repo}/git/trees", token, tree_body)["sha"]

    commit_sha = _request("POST", f"/repos/{repo}/git/commits", token, {
        "message": message,
        "tree": tree_sha,
        "parents": [head_sha] if head_sha else [],  # first backup = orphan branch
    })["sha"]

    if head_sha:
        _request("PATCH", ref_path, token, {"sha": commit_sha, "force": False})
    else:
        _request("POST", f"/repos/{repo}/git/refs", token,
                 {"ref": f"refs/heads/{branch}", "sha": commit_sha})
    log.info("GitHub backup: committed %s to %s", ", ".join(changed), branch)


def schedule_backup(shared_dir: Path, message: str) -> None:
    """Queue a backup of the shared admin-edited files. Never raises."""
    global _warned_disabled
    token, _, _ = _settings()
    if not token:
        if not _warned_disabled:
            log.warning("GITHUB_BACKUP_TOKEN not set; GitHub backups disabled")
            _warned_disabled = True
        return
    try:
        _executor.submit(_push, Path(shared_dir), message)
    except Exception as e:
        log.error("Could not queue GitHub backup: %s", e)


def describe_tariff_changes(old: Dict[str, Any], new: Dict[str, Any]) -> str:
    """Commit message naming the rate classes that were added, changed or removed."""
    def index(d: Dict[str, Any]) -> Dict[str, str]:
        return {
            f"{rc.get('utility', '')} / {rc.get('rate_class', '')}": json.dumps(rc, sort_keys=True)
            for rc in d.get("rate_classes", [])
        }

    before, after = index(old or {}), index(new or {})
    added = sorted(k for k in after if k not in before)
    removed = sorted(k for k in before if k not in after)
    updated = sorted(k for k in after if k in before and after[k] != before[k])

    parts: List[str] = []
    for label, keys in (("updated", updated), ("added", added), ("removed", removed)):
        if keys:
            parts.append(f"{label} {_join(keys)}")
    return "Tariff library: " + ("; ".join(parts) if parts else "saved (no rate class changes)")


def _join(keys: Iterable[str], limit: int = 4) -> str:
    keys = list(keys)
    shown = ", ".join(keys[:limit])
    return shown + (f" (+{len(keys) - limit} more)" if len(keys) > limit else "")
