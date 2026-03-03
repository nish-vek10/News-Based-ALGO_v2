# src/source_listener.py

"""
============================================================
 Source Account Listener

 Polls the SOURCE MT5 terminal for new open positions and
 translates each new position into a SourceSignal for the
 copier executor to act on.

 Key feature — per-asset signal cooldown:
   Once a signal fires for a given COPIER-side symbol, no
   further signals for that same symbol are processed until
   cooldown_sec seconds have elapsed.  This prevents the bot
   from piling up multiple concurrent position clusters on
   the same asset when the source account fires several
   rapid signals in quick succession (e.g. OIL firing twice
   within 45 seconds on the same news event).

   Cooldown is tracked in the persistent state file so that
   a bot restart within the cooldown window still respects
   the gate.
============================================================
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from typing import Dict, List, Any, Set

import MetaTrader5 as mt5

from src.utils import read_json, write_json, append_jsonl, utc_iso


@dataclass(frozen=True)
class SourceSignal:
    src_ticket: int
    src_time_utc: str
    src_symbol: str
    dst_symbol: str
    side: str              # "BUY" | "SELL"
    volume: float
    price_open: float


class SourceListener:
    """
    Positions-based source signal detector.

    Emits one SourceSignal per new open position found on the SOURCE
    account, subject to:
      1. Symbol must be present in the symbol map (config/symbol_map.yaml).
      2. The COPIER-side symbol must not be within its cooldown window.
      3. Each source position ticket is seen at most once (deduplication
         via the seen_position_tickets set in persistent state).
    """

    def __init__(
        self,
        *,
        symbol_map: Dict[str, str],
        cursor_path: str = "data/runtime/source_cursor.json",
        jsonl_path: str = "logs/source_deals.jsonl",
        cooldown_sec: int = 300,           # Per-asset cooldown: 300 s = 5 minutes
        max_seen_tickets: int = 50_000,
        debug_print: bool = False,
    ) -> None:
        self.symbol_map = symbol_map
        self.cursor_path = cursor_path
        self.jsonl_path = jsonl_path
        self.cooldown_sec = int(cooldown_sec)
        self.max_seen_tickets = int(max_seen_tickets)
        self.debug_print = bool(debug_print)
        self._state = self._load_state()

    # ------------------------------------------------------------------ #
    #  State management                                                    #
    # ------------------------------------------------------------------ #

    def _load_state(self) -> Dict[str, Any]:
        """Load persistent state from disk, initialising missing keys."""
        s = read_json(self.cursor_path) or {}
        s.setdefault("seen_position_tickets", [])
        # Per-COPIER-symbol timestamp of the last accepted signal.
        # Keys are upper-cased dst_symbol strings; values are UTC unix timestamps.
        s.setdefault("last_signal_ts_by_symbol", {})
        return s

    def _save_state(self) -> None:
        """Trim seen-ticket list and persist state atomically."""
        tickets = self._state.get("seen_position_tickets", []) or []
        if len(tickets) > self.max_seen_tickets:
            # Keep the most recent half to bound memory growth
            self._state["seen_position_tickets"] = tickets[-(self.max_seen_tickets // 2):]
        write_json(self.cursor_path, self._state)

    def _seen_set(self) -> Set[int]:
        return set(int(x) for x in (self._state.get("seen_position_tickets", []) or []))

    def _mark_seen(self, ticket: int) -> None:
        self._state.setdefault("seen_position_tickets", []).append(int(ticket))

    # ------------------------------------------------------------------ #
    #  Cooldown helpers                                                    #
    # ------------------------------------------------------------------ #

    def _last_signal_ts(self, dst_symbol: str) -> int:
        """
        Return the Unix timestamp of the last accepted signal for dst_symbol,
        or 0 if no signal has been recorded yet.
        """
        d = self._state.get("last_signal_ts_by_symbol", {}) or {}
        v = d.get(str(dst_symbol).upper().strip())
        return int(v) if v is not None else 0

    def _record_signal_ts(self, dst_symbol: str, ts: int) -> None:
        """Persist the timestamp of an accepted signal for dst_symbol."""
        d = self._state.setdefault("last_signal_ts_by_symbol", {})
        d[str(dst_symbol).upper().strip()] = int(ts)

    def _is_in_cooldown(self, dst_symbol: str, now_ts: int) -> bool:
        """
        Return True if the cooldown window for dst_symbol is still active.

        The cooldown begins at the moment the first signal for that symbol
        is accepted and forwarded to the copier.  Any subsequent signals for
        the same symbol within cooldown_sec seconds are silently suppressed.
        """
        if self.cooldown_sec <= 0:
            return False  # Cooldown disabled

        last_ts = self._last_signal_ts(dst_symbol)
        if last_ts <= 0:
            return False  # No previous signal recorded

        elapsed = now_ts - last_ts
        return elapsed < self.cooldown_sec

    # ------------------------------------------------------------------ #
    #  Public poll                                                         #
    # ------------------------------------------------------------------ #

    def poll_new_signals(self) -> List[SourceSignal]:
        """
        Snapshot the SOURCE terminal's open positions and return new signals.

        A position is 'new' if:
          1. Its ticket is not in seen_position_tickets.
          2. Its dst_symbol is not within the per-asset cooldown window.

        Returns an empty list if MT5 returns no positions or a terminal error.
        """
        now = datetime.now(timezone.utc)
        now_ts = int(now.timestamp())

        pos = mt5.positions_get()
        if pos is None:
            err = mt5.last_error()
            append_jsonl(self.jsonl_path, {
                "ts": utc_iso(now),
                "type": "SOURCE_POSITIONS_NONE",
                "mt5_last_error": str(err),
            })
            if self.debug_print:
                print(f"[SRC] positions_get -> None | err={err}")
            return []

        rows = list(pos)
        seen = self._seen_set()
        out: List[SourceSignal] = []

        for p in rows:
            ticket = int(getattr(p, "ticket", 0))

            # ── Already processed ─────────────────────────────────────────
            if ticket in seen:
                continue

            symbol = str(getattr(p, "symbol", "")).strip()
            if not symbol:
                self._mark_seen(ticket)
                continue

            # ── Symbol not in map ─────────────────────────────────────────
            if symbol not in self.symbol_map:
                append_jsonl(self.jsonl_path, {
                    "ts": utc_iso(now),
                    "type": "SOURCE_POSITION_UNMAPPED_SYMBOL",
                    "ticket": ticket,
                    "symbol": symbol,
                })
                print(f"[SRC] UNMAPPED SYMBOL: '{symbol}' (update config/symbol_map.yaml)")
                # Do NOT mark as seen — allow retry once symbol map is updated
                continue

            dst_symbol = self.symbol_map[symbol]

            # ── Per-asset cooldown gate ───────────────────────────────────
            # Prevents stacking multiple position clusters for the same
            # asset within the cooldown window.  This fires BEFORE marking
            # the ticket as seen so that the ticket is re-evaluated on the
            # next poll once the cooldown expires (relevant if the source
            # position is still open at that point).
            if self._is_in_cooldown(dst_symbol, now_ts):
                last_ts = self._last_signal_ts(dst_symbol)
                remaining_sec = self.cooldown_sec - (now_ts - last_ts)
                append_jsonl(self.jsonl_path, {
                    "ts": utc_iso(now),
                    "type": "SOURCE_SIGNAL_COOLDOWN_BLOCKED",
                    "ticket": ticket,
                    "src_symbol": symbol,
                    "dst_symbol": dst_symbol,
                    "cooldown_sec": self.cooldown_sec,
                    "remaining_sec": remaining_sec,
                })
                print(
                    f"[SRC] COOLDOWN BLOCK: ticket={ticket} {symbol}->{dst_symbol} "
                    f"remaining={remaining_sec}s"
                )
                # Mark as seen so the engine does not reprocess this ticket
                # after the cooldown expires — the source position is already
                # known and the window simply prevents a second cluster.
                self._mark_seen(ticket)
                continue

            # ── Side detection ────────────────────────────────────────────
            ptype = int(getattr(p, "type", -1))
            if ptype == mt5.POSITION_TYPE_BUY:
                side = "BUY"
            elif ptype == mt5.POSITION_TYPE_SELL:
                side = "SELL"
            else:
                self._mark_seen(ticket)
                continue

            # ── Build signal ──────────────────────────────────────────────
            t = int(getattr(p, "time", 0) or 0)
            tdt = datetime.fromtimestamp(t, tz=timezone.utc) if t > 0 else now

            sig = SourceSignal(
                src_ticket=ticket,
                src_time_utc=utc_iso(tdt),
                src_symbol=symbol,
                dst_symbol=dst_symbol,
                side=side,
                volume=float(getattr(p, "volume", 0.0) or 0.0),
                price_open=float(getattr(p, "price_open", 0.0) or 0.0),
            )

            out.append(sig)

            # Persist accepted signal — log, record cooldown timestamp, mark seen
            append_jsonl(self.jsonl_path, {
                "ts": utc_iso(now),
                "type": "SOURCE_NEW_POSITION_SIGNAL",
                **asdict(sig),
            })
            self._record_signal_ts(dst_symbol, now_ts)
            self._mark_seen(ticket)

            print(f"[SRC] NEW SIGNAL: ticket={sig.src_ticket} {sig.side} {sig.src_symbol}->{sig.dst_symbol}")

        self._save_state()
        return out
