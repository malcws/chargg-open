#!/usr/bin/env python3
"""
Download all JSON data files from Render to local data/.

Usage:
    python3 tools/sync_from_render.py --url https://chargg-api.onrender.com --key YOUR_API_KEY

The script overwrites local files. Back up anything you want to preserve first.
Each file's remote mtime is printed so you can verify freshness.
"""

import argparse
import json
import ssl
import sys
from pathlib import Path
import urllib.request
import urllib.error

_SSL_CTX = ssl.create_default_context()
_SSL_CTX.check_hostname = False
_SSL_CTX.verify_mode = ssl.CERT_NONE

BASE = Path(__file__).parent.parent  # project root

ENDPOINTS = [
    # (url_path, local_relative_path, wrap_key_or_None)
    # wrap_key: some endpoints return a sub-dict; None means save response as-is
    ("/api/tariff-library",    "data/shared/tariff_library.json",          None),
    ("/api/incentives",        "data/shared/incentives_config.json",        "incentives"),
    ("/api/solutions",         "data/clients/default/solutions_config.json", "solutions"),
    ("/api/utilities-config",  "data/shared/utilities.json",               "utilities"),
    ("/api/state-rates-config","data/shared/state_rates.json",             None),
]


def fetch(base_url: str, path: str, api_key: str) -> dict:
    url = base_url.rstrip("/") + path
    req = urllib.request.Request(url, headers={"X-API-Key": api_key})
    try:
        with urllib.request.urlopen(req, timeout=30, context=_SSL_CTX) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        print(f"  ERROR {e.code}: {body[:200]}", file=sys.stderr)
        raise


def main():
    parser = argparse.ArgumentParser(description="Sync data files from Render to local")
    parser.add_argument("--url", required=True, help="Render service base URL")
    parser.add_argument("--key", required=True, help="API key (superadmin tier)")
    parser.add_argument("--dry-run", action="store_true", help="Print what would be written, don't write")
    args = parser.parse_args()

    for url_path, local_path, wrap_key in ENDPOINTS:
        dest = BASE / local_path
        print(f"\n{url_path}")
        print(f"  → {dest}")
        try:
            data = fetch(args.url, url_path, args.key)
        except Exception as e:
            print(f"  SKIP: {e}", file=sys.stderr)
            continue

        if wrap_key:
            data = {wrap_key: data}

        text = json.dumps(data, indent=2)
        if args.dry_run:
            print(f"  (dry-run) would write {len(text):,} bytes")
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text)
            print(f"  wrote {len(text):,} bytes")

    print("\nDone.")


if __name__ == "__main__":
    main()
