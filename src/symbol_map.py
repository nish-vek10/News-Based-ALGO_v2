# src/symbol_map.py
from __future__ import annotations

from typing import Dict
import yaml

def load_symbol_map(path: str = "config/symbol_map.yaml") -> Dict[str, str]:
    with open(path, "r", encoding="utf-8") as f:
        d = yaml.safe_load(f) or {}
    m = d.get("SOURCE_TO_COPIER", {}) or {}
    return {str(k): str(v) for k, v in m.items()}
