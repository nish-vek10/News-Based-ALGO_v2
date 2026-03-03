# src/settings.py
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Dict
import yaml
from dotenv import load_dotenv

@dataclass(frozen=True)
class Mt5Creds:
    login: int
    password: str
    server: str
    terminal_path: str | None

@dataclass(frozen=True)
class AppSettings:
    cfg: Dict[str, Any]
    source: Mt5Creds
    copier: Mt5Creds

def load_yaml(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)

def _get_required(name: str) -> str:
    v = os.getenv(name, "").strip()
    if not v:
        raise RuntimeError(f"Missing env var: {name}")
    return v

def load_settings() -> AppSettings:
    load_dotenv()
    cfg = load_yaml("config/config.yaml")

    source = Mt5Creds(
        login=int(_get_required("SOURCE_MT5_LOGIN")),
        password=_get_required("SOURCE_MT5_PASSWORD"),
        server=_get_required("SOURCE_MT5_SERVER"),
        terminal_path=os.getenv("SOURCE_MT5_TERMINAL_PATH", "").strip() or None,
    )

    copier = Mt5Creds(
        login=int(_get_required("COPIER_MT5_LOGIN")),
        password=_get_required("COPIER_MT5_PASSWORD"),
        server=_get_required("COPIER_MT5_SERVER"),
        terminal_path=os.getenv("COPIER_MT5_TERMINAL_PATH", "").strip() or None,
    )

    if not source.terminal_path:
        raise RuntimeError("Missing SOURCE_MT5_TERMINAL_PATH in .env")
    if not copier.terminal_path:
        raise RuntimeError("Missing COPIER_MT5_TERMINAL_PATH in .env")

    return AppSettings(cfg=cfg, source=source, copier=copier)
