# src/order_manager.py
# ============================================================
#  Pending Limit Order Lifecycle Manager
#
#  Responsible for cancelling stale GTC pending limit orders
#  (L1, L2) that were not filled within the configured TTL.
#
#  Why this is needed:
#    - ICMarkets (and most MT5 brokers) reject ORDER_TIME_SPECIFIED
#      (retcode 10022), so the executor falls back to GTC.
#    - GTC limits have no built-in expiry, so this manager must
#      actively cancel them once the TTL has elapsed.
#
#  Two cancellation paths (both run every cycle):
#    1. State-based  — uses pending order records written by
#       CopierExecutor to pending_orders.json.  Precise: knows
#       exact order IDs and the MKT execution timestamp as the
#       TTL start point.
#    2. Discovery fallback — scans all live MT5 pending orders
#       with our magic number directly.  Catches any order that
#       was missed by the state path (e.g. bot restarted between
#       executor write and manager read).
#
#  Key fixes vs previous version:
#    1. State is re-read from disk at the start of every
#       cancel_stale_limits() call.  Previously, the in-memory
#       snapshot loaded at __init__ was used forever, so orders
#       written by CopierExecutor after startup were never seen.
#    2. server_utc_offset_hours applied to MT5 order timestamps
#       in the discovery fallback.  MT5 stores time_setup in
#       broker server local time.  Without the offset correction,
#       age_sec is permanently negative on UTC+2 brokers and
#       orders are never cancelled by the discovery path.
# ============================================================
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional
from datetime import datetime, timezone

import MetaTrader5 as mt5

from src.utils import read_json, write_json, append_jsonl, utc_iso, utc_now


@dataclass(frozen=True)
class CancelResult:
    ok: bool
    action: str           # "CANCEL" | "SKIP"
    order: int
    symbol: str
    retcode: int
    note: str


class OrderManager:
    """
    Pending Limit Lifecycle Manager.

    Must be called while connected to the COPIER terminal context.
    Call cancel_stale_limits() on every exit-engine poll cycle.
    """

    def __init__(
        self,
        *,
        magic_number: int,
        comment_prefix: str = "CP_",
        state_path: str = "data/runtime/pending_orders.json",
        logs_jsonl: str = "logs/copier_trades.jsonl",
        limit_cancel_after_min: int = 15,
        # Server UTC offset — applied when computing order age from MT5 timestamps.
        # MT5 stores time_setup in broker server local time, not UTC.
        # Set to match strategy.server_utc_offset_hours in config.yaml.
        server_utc_offset_hours: int = 2,
    ) -> None:
        # ── Configurable parameters ────────────────────────────────────
        self.magic = int(magic_number)
        self.comment_prefix = str(comment_prefix)
        self.state_path = state_path
        self.logs_jsonl = logs_jsonl
        self.limit_cancel_after_min = int(limit_cancel_after_min)
        # Seconds to subtract from MT5 server timestamps to get UTC
        self.server_utc_offset_sec = int(server_utc_offset_hours) * 3600

    # ------------------------------------------------------------------ #
    #  State helpers — re-read from disk every cycle                      #
    # ------------------------------------------------------------------ #

    def _load_state(self) -> Dict[str, Any]:
        """
        Read the pending orders state file from disk.

        Called at the start of every cancel_stale_limits() cycle so that
        orders written by CopierExecutor after the bot started are visible.
        Previously this was loaded once at __init__ and held in memory,
        which meant the manager was always blind to new orders.
        """
        s = read_json(self.state_path) or {}
        s.setdefault("pending_by_src_ticket", {})
        return s

    def _save_state(self, state: Dict[str, Any]) -> None:
        write_json(self.state_path, state)

    def _oid(self, o: Any) -> int:
        """Extract numeric order/ticket ID from an MT5 object."""
        for key in ("ticket", "order"):
            try:
                v = int(getattr(o, key, 0) or 0)
                if v > 0:
                    return v
            except Exception:
                pass
        return 0

    # ------------------------------------------------------------------ #
    #  MT5 cancel                                                          #
    # ------------------------------------------------------------------ #

    def _cancel_order(self, order_id: int) -> tuple[bool, int, str]:
        req = {
            "action": mt5.TRADE_ACTION_REMOVE,
            "order": int(order_id),
            "magic": self.magic,
            "comment": "CP_CANCEL_STALE",
        }
        r = mt5.order_send(req)
        if r is None:
            return False, -1, str(mt5.last_error())
        rc = int(getattr(r, "retcode", -1))
        ok = rc in (mt5.TRADE_RETCODE_DONE, mt5.TRADE_RETCODE_DONE_PARTIAL)
        return ok, rc, "OK"

    # ------------------------------------------------------------------ #
    #  MT5 timestamp helpers                                               #
    # ------------------------------------------------------------------ #

    def _order_epoch_sec_utc(self, o) -> Optional[int]:
        """
        Extract the order setup time as a UTC Unix timestamp.

        MT5 stores time_setup and time_setup_msc in broker server local
        time, not UTC.  Subtracting server_utc_offset_sec converts to UTC
        so that age_sec = utc_now - t0 is always a positive, correct value.

        Without this correction, on a UTC+2 broker the raw timestamp is
        7200 seconds ahead of UTC, making age_sec permanently −7200 and
        orders are never cancelled by the discovery fallback.
        """
        # Prefer millisecond precision
        for k in ("time_setup_msc",):
            v = getattr(o, k, None)
            if v is not None:
                try:
                    vv = int(v)
                    if vv > 0:
                        # Convert ms to seconds, then correct server→UTC
                        return (vv // 1000) - self.server_utc_offset_sec
                except Exception:
                    pass
        # Fallback to second precision
        for k in ("time_setup", "time"):
            v = getattr(o, k, None)
            if v is not None:
                try:
                    vv = int(v)
                    if vv > 0:
                        return vv - self.server_utc_offset_sec
                except Exception:
                    pass
        return None

    # ------------------------------------------------------------------ #
    #  Public                                                              #
    # ------------------------------------------------------------------ #

    def cancel_stale_limits(self) -> List[CancelResult]:
        """
        Cancel pending L1/L2 limit orders that have exceeded the TTL.

        Re-reads state from disk on every call so that orders placed by
        CopierExecutor after bot startup are correctly picked up.
        """
        now = utc_now()
        now_ts = int(now.timestamp())
        out: List[CancelResult] = []

        ttl_sec = int(self.limit_cancel_after_min * 60)

        # ── Re-read state from disk each cycle ────────────────────────
        # CopierExecutor writes to this file after placing orders.
        # If we only used the in-memory snapshot from __init__, those
        # new orders would never be visible to this manager.
        state = self._load_state()

        # Snapshot all open orders from MT5 once per run
        orders = mt5.orders_get()
        open_orders = list(orders) if orders is not None else []

        append_jsonl(self.logs_jsonl, {
            "ts": utc_iso(now),
            "type": "ORDERMGR_SNAPSHOT",
            "open_orders_n": len(open_orders),
            "sample_ids": [self._oid(x) for x in open_orders[:5]],
            "sample_comments": [str(getattr(x, "comment", "") or "") for x in open_orders[:5]],
        })

        # Build lookup by order id for fast access
        open_by_id: Dict[int, Any] = {}
        for o in open_orders:
            oid = self._oid(o)
            if oid > 0:
                open_by_id[oid] = o

        # ------------------------------------------------------------------
        # Path 1: State-based cancellation
        # Uses CopierExecutor's written records — knows exact order IDs and
        # the MKT execution timestamp as a precise TTL start point.
        # ------------------------------------------------------------------
        pending = dict(state.get("pending_by_src_ticket", {}) or {})

        if pending:
            src_tickets_to_remove: List[str] = []

            for src_ticket, payload in pending.items():
                try:
                    mkt_ts = int(payload.get("mkt_exec_ts", 0) or 0)
                    legs = list(payload.get("orders", []) or [])
                except Exception:
                    continue

                if mkt_ts <= 0:
                    continue

                # mkt_exec_ts is written as utc_now().timestamp() in executor
                age_sec = now_ts - mkt_ts
                if age_sec < ttl_sec:
                    continue  # TTL not yet elapsed

                any_still_open = False

                for it in legs:
                    leg = str(it.get("leg", "") or "")
                    if leg not in ("L1", "L2"):
                        continue

                    oid = int(it.get("order", 0) or 0)
                    sym = str(it.get("symbol", "") or "")

                    if oid <= 0:
                        continue

                    o = open_by_id.get(oid)
                    if o is None:
                        continue  # Already filled or cancelled

                    magic = int(getattr(o, "magic", 0) or 0)
                    cmt = str(getattr(o, "comment", "") or "")
                    if magic != self.magic:
                        continue
                    if self.comment_prefix and not cmt.startswith(self.comment_prefix):
                        continue

                    ok, rc, note = self._cancel_order(oid)

                    append_jsonl(self.logs_jsonl, {
                        "ts": utc_iso(now),
                        "type": "ORDERMGR_CANCEL",
                        "src_ticket": str(src_ticket),
                        "leg": leg,
                        "order": oid,
                        "symbol": sym,
                        "age_sec": age_sec,
                        "ttl_sec": ttl_sec,
                        "ok": ok,
                        "retcode": rc,
                        "note": note,
                    })

                    out.append(CancelResult(
                        ok=ok, action="CANCEL", order=oid,
                        symbol=sym, retcode=rc, note="STATE_TTL",
                    ))

                    if ok:
                        # Removed from open set — update lookup
                        open_by_id.pop(oid, None)
                    else:
                        any_still_open = True

                # Clean up state entry if all legs are gone
                if not any_still_open:
                    src_tickets_to_remove.append(src_ticket)

            # Remove closed entries from state and persist
            for st in src_tickets_to_remove:
                state["pending_by_src_ticket"].pop(st, None)

            self._save_state(state)

        # ------------------------------------------------------------------
        # Path 2: Discovery fallback
        # Scans all live orders with our magic number directly.
        # Catches any order missed by the state path (bot restart, race, etc).
        # Uses server-time-corrected timestamps for accurate age calculation.
        # ------------------------------------------------------------------
        for o in open_orders:
            oid = self._oid(o)
            if oid <= 0:
                continue

            magic = int(getattr(o, "magic", 0) or 0)
            if magic != self.magic:
                continue

            cmt = str(getattr(o, "comment", "") or "")
            if self.comment_prefix and not cmt.startswith(self.comment_prefix):
                continue

            # Only target our pending limits (not live positions)
            if ("_L1_" not in cmt) and ("_L2_" not in cmt):
                continue

            # Order age using UTC-corrected MT5 timestamp
            t0 = self._order_epoch_sec_utc(o)
            if t0 is None:
                continue

            age_sec = now_ts - t0
            if age_sec < ttl_sec:
                continue  # TTL not yet elapsed

            ok, rc, note = self._cancel_order(oid)

            append_jsonl(self.logs_jsonl, {
                "ts": utc_iso(now),
                "type": "ORDERMGR_CANCEL_DISCOVERED",
                "order": oid,
                "symbol": str(getattr(o, "symbol", "") or ""),
                "comment": cmt,
                "age_sec": age_sec,
                "ttl_sec": ttl_sec,
                "server_offset_sec_applied": self.server_utc_offset_sec,
                "ok": ok,
                "retcode": rc,
                "note": note,
            })

            out.append(CancelResult(
                ok=ok, action="CANCEL",
                order=oid,
                symbol=str(getattr(o, "symbol", "") or ""),
                retcode=rc,
                note="DISCOVERY_TTL",
            ))

        return out
