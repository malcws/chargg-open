import json
import os
from pathlib import Path
from typing import Any, List, Dict
from filelock import FileLock

from config import DATA_DIR

Path(DATA_DIR).mkdir(parents=True, exist_ok=True)

# Example JSON file. Add more as needed.
ITEMS_FILE = os.path.join(DATA_DIR, "items.json")
LOCK_FILE = ITEMS_FILE + ".lock"

# Make sure the file exists
if not os.path.exists(ITEMS_FILE):
    with open(ITEMS_FILE, "w", encoding="utf-8") as f:
        json.dump([], f)

def read_items() -> List[Dict[str, Any]]:
    with FileLock(LOCK_FILE):
        with open(ITEMS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)

def write_items(items: List[Dict[str, Any]]) -> None:
    with FileLock(LOCK_FILE):
        with open(ITEMS_FILE, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False, indent=2)
