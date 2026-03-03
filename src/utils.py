# src/utils.py
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from datetime import datetime, timezone
from typing import Any, Dict
from json import JSONDecodeError

def utc_now() -> datetime:
    return datetime.now(timezone.utc)

def utc_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()

def read_json(path: str) -> Dict[str, Any]:
    p = Path(path)
    if not p.exists():
        return {}
    try:
        txt = p.read_text(encoding="utf-8").strip()
        if not txt:
            return {}
        return json.loads(txt)
    except (JSONDecodeError, OSError):
        # Empty/partial file -> treat as empty state
        return {}

def write_json(path: str, obj: Dict[str, Any]) -> None:
    """
    Atomic JSON writer (prevents partial/empty file issues on crashes).
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)

    # write to temp then replace (atomic on Windows via os.replace)
    fd, tmp_path = tempfile.mkstemp(prefix="tmp_", suffix=".json", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, str(p))
    finally:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass

def append_jsonl(path: str, obj: Dict[str, Any]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")
