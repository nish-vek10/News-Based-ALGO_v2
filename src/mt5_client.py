# src/mt5_client.py
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional
import time
import os

import MetaTrader5 as mt5


@dataclass(frozen=True)
class Mt5Cfg:
    login: int
    password: str
    server: str
    terminal_path: Optional[str] = None


class Mt5Client:
    def __init__(self, cfg: Mt5Cfg):
        self.cfg = cfg

    def connect(self):
        """
        Connect to MT5 terminal and return account_info() on success.
        (Returning account_info lets main.py print which terminal we are truly connected to.)
        """
        # Validate path early (clean error)
        if self.cfg.terminal_path:
            p = self.cfg.terminal_path
            if not os.path.exists(p):
                raise RuntimeError(f"MT5 terminal path not found: {p}")

        last_err = None
        for attempt in range(1, 6):  # 5 tries
            if self.cfg.terminal_path:
                ok = mt5.initialize(
                    path=self.cfg.terminal_path,
                    login=self.cfg.login,
                    password=self.cfg.password,
                    server=self.cfg.server,
                )
            else:
                ok = mt5.initialize(
                    login=self.cfg.login,
                    password=self.cfg.password,
                    server=self.cfg.server,
                )

            if ok:
                acc = mt5.account_info()
                if acc is None:
                    raise RuntimeError("MT5 connected but account_info() returned None")
                return acc  # return on success

            last_err = mt5.last_error()
            time.sleep(1.0)  # allow terminal to launch / IPC to come up

        raise RuntimeError(f"MT5 initialize failed after retries: {last_err}")

    def shutdown(self) -> None:
        try:
            mt5.shutdown()
        except Exception:
            pass
