# src/exit_engine.py
# ============================================================
#  Exit Engine — Chandelier Trailing Stop + Partial Profit Booking
#
#  Manages all open COPIER positions owned by this bot.
#
#  Changes vs previous version:
#    1. order_deviation (default 5) — all market close sends use
#       this value instead of the previous hardcoded 50.  Keeps
#       our own market-order exits (partial close, time exit) as
#       tight as possible.
#    2. TP always set to 0.0 in TRADE_ACTION_SLTP modifications —
#       TRAIL_ONLY mode means no TP ever lives on a managed position.
#       Any residual TP from previous orders is cleared on the first
#       trailing modification cycle.
#    3. Per-asset parameter routing unchanged (GOLD overrides respected).
#
#  NOTE on broker-side SL execution slippage:
#    When MT5 triggers a position's SL (i.e. price crosses the SL
#    level), the broker executes an internal market order.  The fill
#    price of that internal order is not controllable through the
#    deviation field in TRADE_ACTION_SLTP.  Slippage at SL execution
#    during fast news markets is an inherent broker-side behaviour.
#    To mitigate: ensure SL distance is appropriate for the asset's
#    volatility profile, as configured via atr_sl_mult in config.yaml.
# ============================================================
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from datetime import datetime, timezone

import MetaTrader5 as mt5

from src.utils import read_json, write_json, append_jsonl, utc_iso, utc_now


@dataclass(frozen=True)
class TrailResult:
    ok: bool
    action: str     # "TRAIL_SL" | "PARTIAL_CLOSE" | "TIME_EXIT" | "SKIP"
    symbol: str
    ticket: int
    old_sl: float
    new_sl: float
    retcode: int
    note: str


class ExitEngine:
    """
    Exit Engine — Chandelier Trailing Stop + Partial Profit Booking.

    Per-asset parameter routing:
      Each position's symbol is looked up in self._asset_overrides.
      If an override block exists (e.g. XAUUSD), its values replace the
      global instance defaults for that position only (chand_lb, chand_mult,
      atr_period, atr_candles, breather_min).

    Execution flow per position (each poll cycle):
      1.  Record initial SL on first sight.
      2.  Compute r_now = profit / initial_risk.
      3.  Partial close at partial_profit_R (4:1R) — 75% volume closed.
      4.  Trail warmup gate (trail_start_min).
      5.  Optional time exit (max_hold_min).
      6.  Breather gate — spaces modification attempts per position.
      7.  R-activation gate (trail_activate_R = 1:1R).
      8.  Chandelier stop calculation.
      9.  Break-even floor at 1:1R.
      10. Tighten-only rule.
      11. Minimum step filter.
      12. Broker stops_level clamp.
      13. Send TRADE_ACTION_SLTP (with tp=0.0 — TRAIL_ONLY mode).
    """

    def __init__(
        self,
        *,
        magic_number: int,
        comment_startswith: str = "CP_",
        atr_period: int = 10,
        atr_candles: int = 1440,
        chand_lb: int = 50,
        chand_mult: float = 1.5,
        breather_min: float = 0.5,
        trail_start_min: float = 3.0,
        trail_activate_R: float = 1.0,
        trail_be_R: float = 1.0,
        breakeven_buffer_points: int = 0,
        min_sl_step_points: int = 20,
        max_hold_min: Optional[int] = None,
        timeframe: str = "M1",
        server_utc_offset_hours: int = 0,
        partial_profit_R: float = 4.0,
        partial_profit_pct: float = 75.0,

        # ── Order deviation ────────────────────────────────────────────
        # Max slippage in points on partial-close and time-exit sends.
        # Default 5 — minimal slippage on our own market-close orders.
        order_deviation: int = 5,

        # Per-asset overrides — keys are COPIER-side symbol strings (upper-case)
        asset_overrides: Optional[Dict[str, Any]] = None,
        state_path: str = "data/runtime/trailing_state.json",
        logs_jsonl: str = "logs/copier_trades.jsonl",
    ) -> None:
        # ── Configurable parameters ────────────────────────────────────
        self.order_deviation = max(1, int(order_deviation))

        self.magic = int(magic_number)
        self.comment_prefix = str(comment_startswith)
        self.atr_period = int(atr_period)
        self.atr_candles = int(atr_candles)
        self.chand_lb = int(chand_lb)
        self.chand_mult = float(chand_mult)
        self.breather_min = float(breather_min)
        self.trail_start_min = float(trail_start_min)
        self.trail_activate_R = float(trail_activate_R)
        self.trail_be_R = float(trail_be_R)
        self.breakeven_buffer_points = int(breakeven_buffer_points)
        self.min_sl_step_points = int(min_sl_step_points)
        self.max_hold_min = None if max_hold_min is None else int(max_hold_min)
        self.partial_profit_R = float(partial_profit_R)
        self.partial_profit_pct = float(partial_profit_pct)

        # Normalise asset_overrides keys to upper-case for consistent lookup
        self._asset_overrides: Dict[str, Dict[str, Any]] = {
            str(k).upper().strip(): dict(v or {})
            for k, v in (asset_overrides or {}).items()
        }
        self.state_path = state_path
        self.logs_jsonl = logs_jsonl

        tf = str(timeframe).upper().strip()
        if tf != "M1":
            raise ValueError("ExitEngine currently supports timeframe='M1' only")
        self.timeframe = mt5.TIMEFRAME_M1
        self.server_utc_offset_sec = int(server_utc_offset_hours) * 3600

        self._state = read_json(self.state_path) or {}
        self._state.setdefault("last_sl_update_ts_by_ticket", {})
        self._state.setdefault("last_trail_attempt_ts_by_ticket", {})
        self._state.setdefault("initial_sl_by_ticket", {})
        self._state.setdefault("partial_taken_by_ticket", {})

    # ------------------------------------------------------------------ #
    #  Per-asset parameter resolver                                        #
    # ------------------------------------------------------------------ #

    def _resolve_position_params(self, symbol: str) -> Dict[str, Any]:
        """
        Return effective exit-engine parameters for a position's symbol.
        Merges global instance defaults with asset-specific overrides.
        """
        sym = str(symbol).upper().strip()
        ov: Dict[str, Any] = self._asset_overrides.get(sym, {}) or {}
        return {
            "atr_period":   int(ov.get("atr_period",   self.atr_period)),
            "atr_candles":  int(ov.get("atr_candles",  self.atr_candles)),
            "chand_lb":     int(ov.get("chand_lb",     self.chand_lb)),
            "chand_mult": float(ov.get("chand_mult",   self.chand_mult)),
            "breather_min": float(ov.get("breather_min", self.breather_min)),
        }

    # ------------------------------------------------------------------ #
    #  State helpers                                                       #
    # ------------------------------------------------------------------ #

    def _last_update_ts(self, ticket: int) -> Optional[int]:
        d = self._state.get("last_sl_update_ts_by_ticket", {}) or {}
        v = d.get(str(int(ticket)))
        return int(v) if v is not None else None

    def _set_last_update_ts(self, ticket: int, ts: int) -> None:
        self._state.setdefault("last_sl_update_ts_by_ticket", {})[str(int(ticket))] = int(ts)

    def _last_attempt_ts(self, ticket: int) -> Optional[int]:
        d = self._state.get("last_trail_attempt_ts_by_ticket", {}) or {}
        v = d.get(str(int(ticket)))
        return int(v) if v is not None else None

    def _set_last_attempt_ts(self, ticket: int, ts: int) -> None:
        self._state.setdefault("last_trail_attempt_ts_by_ticket", {})[str(int(ticket))] = int(ts)

    def _get_initial_sl(self, ticket: int) -> Optional[float]:
        d = self._state.get("initial_sl_by_ticket", {}) or {}
        v = d.get(str(int(ticket)))
        return float(v) if v is not None else None

    def _set_initial_sl(self, ticket: int, sl: float) -> None:
        self._state.setdefault("initial_sl_by_ticket", {})[str(int(ticket))] = float(sl)

    def _is_partial_taken(self, ticket: int) -> bool:
        d = self._state.get("partial_taken_by_ticket", {}) or {}
        return bool(d.get(str(int(ticket)), False))

    def _mark_partial_taken(self, ticket: int) -> None:
        self._state.setdefault("partial_taken_by_ticket", {})[str(int(ticket))] = True

    def _gc_state(self, live_tickets: List[int]) -> None:
        """Garbage-collect state for closed positions."""
        live = set(str(int(t)) for t in live_tickets)
        for key in (
            "last_sl_update_ts_by_ticket",
            "last_trail_attempt_ts_by_ticket",
            "initial_sl_by_ticket",
            "partial_taken_by_ticket",
        ):
            d = self._state.get(key, {}) or {}
            for k in list(d.keys()):
                if k not in live:
                    d.pop(k, None)

    def _save_state(self) -> None:
        write_json(self.state_path, self._state)

    # ------------------------------------------------------------------ #
    #  Candle / ATR / Chandelier                                           #
    # ------------------------------------------------------------------ #

    def _get_rates(self, symbol: str, atr_candles: int, chand_lb: int, atr_period: int):
        """
        Fetch M1 candles sufficient for ATR initialisation and chandelier lookback.
        Parameters are explicit so per-asset values are correctly applied.
        """
        n = max(atr_candles, chand_lb + atr_period + 50)
        rates = mt5.copy_rates_from_pos(symbol, self.timeframe, 0, n)
        if rates is None or len(rates) < (chand_lb + atr_period + 5):
            raise RuntimeError(
                f"copy_rates_from_pos insufficient ({symbol}) "
                f"len={0 if rates is None else len(rates)} "
                f"err={mt5.last_error()}"
            )
        return rates

    def _atr_wilder(self, rates, atr_period: int) -> float:
        """
        Wilder smoothed ATR.  atr_period passed explicitly for per-asset
        override support (GOLD uses period=20, global uses period=10).
        """
        highs = [float(x["high"]) for x in rates]
        lows = [float(x["low"]) for x in rates]
        closes = [float(x["close"]) for x in rates]

        trs: List[float] = []
        for i in range(1, len(rates)):
            h, l, pc = highs[i], lows[i], closes[i - 1]
            trs.append(max(h - l, abs(h - pc), abs(l - pc)))

        p = atr_period
        atr = sum(trs[:p]) / p
        for tr in trs[p:]:
            atr = (atr * (p - 1) + tr) / p
        return float(atr)

    def _chandelier_stop(self, symbol: str, side: str, pp: Dict[str, Any]) -> float:
        """
        Chandelier trailing stop level computed with per-position params.
        Long:  HighestHigh(chand_lb completed bars) - chand_mult × ATR
        Short: LowestLow(chand_lb completed bars)  + chand_mult × ATR
        Uses completed bars only (excludes currently forming bar).
        """
        rates = self._get_rates(symbol, pp["atr_candles"], pp["chand_lb"], pp["atr_period"])
        atr = self._atr_wilder(rates, pp["atr_period"])

        # Exclude the currently forming bar from the lookback window
        window = rates[-(pp["chand_lb"] + 1):-1]
        highs = [float(x["high"]) for x in window]
        lows = [float(x["low"]) for x in window]

        if side == "BUY":
            return float(max(highs) - pp["chand_mult"] * atr)
        else:
            return float(min(lows) + pp["chand_mult"] * atr)

    # ------------------------------------------------------------------ #
    #  Broker constraint helpers                                           #
    # ------------------------------------------------------------------ #

    def _clamp_sl_to_stops_level(
        self, symbol: str, side: str, proposed_sl: float
    ) -> float:
        info = mt5.symbol_info(symbol)
        tick = mt5.symbol_info_tick(symbol)
        if info is None or tick is None:
            return float(proposed_sl)
        point = float(info.point)
        min_dist = float(max(
            int(getattr(info, "trade_stops_level", 0) or 0),
            int(getattr(info, "trade_freeze_level", 0) or 0),
        )) * point
        if side == "BUY":
            return float(min(proposed_sl, float(tick.bid) - min_dist))
        else:
            return float(max(proposed_sl, float(tick.ask) + min_dist))

    # ------------------------------------------------------------------ #
    #  Order-send helpers                                                  #
    # ------------------------------------------------------------------ #

    def _modify_sl_tp(
        self, symbol: str, ticket: int, sl: float, tp: float
    ) -> Tuple[bool, int, str]:
        """
        Modify SL and TP on an open position via TRADE_ACTION_SLTP.

        tp is always passed as 0.0 from poll_and_trail (TRAIL_ONLY mode)
        which clears any residual TP from the initial order send.
        TRADE_ACTION_SLTP does not use a deviation parameter — the
        modification is applied at the requested SL price directly.
        """
        req = {
            "action": mt5.TRADE_ACTION_SLTP,
            "symbol": symbol,
            "position": int(ticket),
            "sl": float(sl),
            "tp": float(tp),
            "magic": self.magic,
            "comment": "CP_TRAIL",
        }
        r = mt5.order_send(req)
        if r is None:
            return False, -1, str(mt5.last_error())
        rc = int(getattr(r, "retcode", -1))
        return (rc == mt5.TRADE_RETCODE_DONE), rc, "OK"

    def _close_position(self, pos) -> Tuple[bool, int, str]:
        """
        Close a full position at market (used for time-based exit).
        Uses self.order_deviation — minimal slippage on our own closes.
        """
        symbol = str(getattr(pos, "symbol", "")).strip()
        ticket = int(getattr(pos, "ticket", 0))
        vol = float(getattr(pos, "volume", 0.0) or 0.0)
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            return False, -1, f"tick_none err={mt5.last_error()}"
        ptype = int(getattr(pos, "type", -1))
        if ptype == mt5.POSITION_TYPE_BUY:
            order_type, price = mt5.ORDER_TYPE_SELL, float(tick.bid)
        else:
            order_type, price = mt5.ORDER_TYPE_BUY, float(tick.ask)
        req = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": float(vol),
            "type": order_type,
            "price": float(price),
            "deviation": self.order_deviation,   # Minimal slippage on our own close
            "magic": self.magic,
            "comment": "CP_TIMEEXIT",
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": mt5.ORDER_FILLING_IOC,
            "position": int(ticket),
        }
        r = mt5.order_send(req)
        if r is None:
            return False, -1, str(mt5.last_error())
        rc = int(getattr(r, "retcode", -1))
        return rc in (mt5.TRADE_RETCODE_DONE, mt5.TRADE_RETCODE_DONE_PARTIAL), rc, "OK"

    def _partial_close(self, pos) -> Tuple[bool, int, str, float]:
        """
        Close partial_profit_pct% of an open position at market (4R booking).

        Volume safety rules (applied in order):
          1. Target close volume rounded DOWN to vol_step (conservative).
          2. If remaining volume after close would fall below vol_min, reduce
             the close volume so exactly vol_min remains open.
          3. If the resulting close volume is itself below vol_min, skip.

        Uses self.order_deviation — minimal slippage on our own closes.
        Fallback guarantee: partial_taken flag is set even on broker failure.

        Returns: (ok, retcode, note, volume_closed)
        """
        symbol = str(getattr(pos, "symbol", "")).strip()
        ticket = int(getattr(pos, "ticket", 0))
        total_vol = float(getattr(pos, "volume", 0.0) or 0.0)

        info = mt5.symbol_info(symbol)
        if info is None:
            return False, -1, "symbol_info_none", 0.0

        vol_min  = float(getattr(info, "volume_min",  0.01) or 0.01)
        vol_step = float(getattr(info, "volume_step", 0.01) or 0.01)
        vol_max  = float(getattr(info, "volume_max",  1000.0) or 1000.0)

        # Already at minimum lot — cannot partial close
        if total_vol <= vol_min + 1e-9:
            return False, -1, f"skip_at_min_vol total={total_vol:.4f}", 0.0

        # Round close volume DOWN to nearest vol_step
        raw_close = total_vol * (self.partial_profit_pct / 100.0)
        vol_to_close = int(raw_close / vol_step) * vol_step

        # Ensure at least vol_min remains open
        remaining = total_vol - vol_to_close
        if remaining < vol_min - 1e-9:
            vol_to_close = total_vol - vol_min
            vol_to_close = int(vol_to_close / vol_step) * vol_step

        # Close volume must itself meet vol_min
        if vol_to_close < vol_min - 1e-9:
            return False, -1, f"skip_close_below_min close={vol_to_close:.4f}", 0.0

        vol_to_close = round(min(vol_to_close, vol_max), 8)

        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            return False, -1, f"tick_none err={mt5.last_error()}", 0.0

        ptype = int(getattr(pos, "type", -1))
        if ptype == mt5.POSITION_TYPE_BUY:
            order_type, price = mt5.ORDER_TYPE_SELL, float(tick.bid)
        else:
            order_type, price = mt5.ORDER_TYPE_BUY, float(tick.ask)

        req = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": float(vol_to_close),
            "type": order_type,
            "price": float(price),
            "deviation": self.order_deviation,   # Minimal slippage on partial close
            "magic": self.magic,
            "comment": "CP_PARTIAL",
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": mt5.ORDER_FILLING_IOC,
            "position": int(ticket),
        }
        r = mt5.order_send(req)
        if r is None:
            return False, -1, str(mt5.last_error()), 0.0
        rc = int(getattr(r, "retcode", -1))
        ok = rc in (mt5.TRADE_RETCODE_DONE, mt5.TRADE_RETCODE_DONE_PARTIAL)
        return ok, rc, ("ok" if ok else f"retcode={rc}"), float(vol_to_close)

    # ------------------------------------------------------------------ #
    #  MT5 time helper                                                     #
    # ------------------------------------------------------------------ #

    def _pos_epoch_sec(self, pos) -> Optional[int]:
        for k in ("time_msc", "time_update_msc"):
            v = getattr(pos, k, None)
            if v is not None:
                try:
                    v = int(v)
                    if v > 0:
                        return int(v // 1000)
                except Exception:
                    pass
        for k in ("time", "time_update"):
            v = getattr(pos, k, None)
            if v is not None:
                try:
                    v = int(v)
                    if v > 0:
                        return v
                except Exception:
                    pass
        return None

    # ------------------------------------------------------------------ #
    #  Public: poll and trail                                              #
    # ------------------------------------------------------------------ #

    def poll_and_trail(self) -> List[TrailResult]:
        """
        Main exit engine cycle — called from main.py on every exit_poll_sec tick.
        Applies the full exit pipeline to all open COPIER positions owned by this bot.
        """
        now = datetime.now(timezone.utc)
        out: List[TrailResult] = []

        pos = mt5.positions_get()
        if pos is None:
            append_jsonl(self.logs_jsonl, {
                "ts": utc_iso(now), "type": "EXIT_POSITIONS_NONE",
                "mt5_last_error": str(mt5.last_error()),
            })
            return out

        bot_positions = [
            p for p in pos
            if (
                int(getattr(p, "magic", 0) or 0) == self.magic
                and str(getattr(p, "comment", "") or "").startswith(self.comment_prefix)
            )
        ]

        live_tickets = [int(getattr(p, "ticket", 0) or 0) for p in bot_positions]
        self._gc_state(live_tickets)

        for p in bot_positions:
            ticket = int(getattr(p, "ticket", 0) or 0)
            symbol = str(getattr(p, "symbol", "")).strip()
            if not symbol or ticket <= 0:
                continue

            ptype = int(getattr(p, "type", -1))
            side = "BUY" if ptype == mt5.POSITION_TYPE_BUY else "SELL"
            entry = float(getattr(p, "price_open", 0.0) or 0.0)
            current_sl = float(getattr(p, "sl", 0.0) or 0.0)

            # ── TRAIL_ONLY: always clear TP on all modifications ──────────
            # tp = 0.0 removes any residual TP from the order, including
            # any TP that may have been placed before this fix was deployed.
            # TRADE_ACTION_SLTP with tp=0.0 is safe — MT5 interprets it as
            # "no take-profit on this position."
            tp = 0.0

            # ── Resolve per-asset parameters for this position ────────────
            pp = self._resolve_position_params(symbol)

            # ── Step 1: Record initial SL on first sight ──────────────────
            init_sl = self._get_initial_sl(ticket)
            if init_sl is None:
                if current_sl > 0:
                    self._set_initial_sl(ticket, current_sl)
                    init_sl = current_sl
                else:
                    append_jsonl(self.logs_jsonl, {
                        "ts": utc_iso(now), "type": "EXIT_NO_INITIAL_SL",
                        "symbol": symbol, "ticket": ticket,
                        "note": "No SL at first sight — skipping R logic",
                    })
                    out.append(TrailResult(
                        ok=True, action="SKIP", symbol=symbol, ticket=ticket,
                        old_sl=current_sl, new_sl=current_sl, retcode=0,
                        note="NO_INITIAL_SL",
                    ))
                    continue

            # ── Step 2: Compute R using preserved initial risk distance ────
            if entry <= 0 or init_sl <= 0:
                out.append(TrailResult(
                    ok=True, action="SKIP", symbol=symbol, ticket=ticket,
                    old_sl=current_sl, new_sl=current_sl, retcode=0,
                    note="BAD_ENTRY_OR_INIT_SL",
                ))
                continue

            tick = mt5.symbol_info_tick(symbol)
            if tick is None:
                out.append(TrailResult(
                    ok=False, action="SKIP", symbol=symbol, ticket=ticket,
                    old_sl=current_sl, new_sl=current_sl, retcode=-1,
                    note="TICK_NONE",
                ))
                continue

            if side == "BUY":
                initial_risk = entry - init_sl
                profit = float(tick.bid) - entry
            else:
                initial_risk = init_sl - entry
                profit = entry - float(tick.ask)

            if initial_risk <= 0:
                out.append(TrailResult(
                    ok=True, action="SKIP", symbol=symbol, ticket=ticket,
                    old_sl=current_sl, new_sl=current_sl, retcode=0,
                    note="ZERO_INITIAL_RISK",
                ))
                continue

            r_now = profit / initial_risk

            # ── Step 3: Partial profit — fire once at partial_profit_R ────
            if r_now >= self.partial_profit_R and not self._is_partial_taken(ticket):
                ok_p, rc_p, note_p, vol_closed = self._partial_close(p)
                # Always mark taken — prevents retry loop even on broker failure
                self._mark_partial_taken(ticket)
                append_jsonl(self.logs_jsonl, {
                    "ts": utc_iso(now), "type": "EXIT_PARTIAL_CLOSE",
                    "symbol": symbol, "ticket": ticket, "side": side,
                    "r_now": round(r_now, 3),
                    "partial_profit_R": self.partial_profit_R,
                    "partial_pct": self.partial_profit_pct,
                    "vol_closed": round(vol_closed, 4),
                    "ok": ok_p, "retcode": rc_p, "note": note_p,
                })
                out.append(TrailResult(
                    ok=ok_p, action="PARTIAL_CLOSE", symbol=symbol, ticket=ticket,
                    old_sl=current_sl, new_sl=current_sl, retcode=rc_p,
                    note=f"PARTIAL r={r_now:.2f} vol={vol_closed:.4f} {note_p}",
                ))
                # Trail still runs this cycle on remaining volume

            # ── Step 4: Trail warmup gate ─────────────────────────────────
            if self.trail_start_min > 0:
                t_sec = self._pos_epoch_sec(p)
                if t_sec is not None:
                    age_sec = int(now.timestamp()) - (int(t_sec) - self.server_utc_offset_sec)
                    if age_sec < int(self.trail_start_min * 60):
                        out.append(TrailResult(
                            ok=True, action="SKIP", symbol=symbol, ticket=ticket,
                            old_sl=current_sl, new_sl=current_sl, retcode=0,
                            note=f"WARMUP age={age_sec}s",
                        ))
                        continue

            # ── Step 5: Optional time exit ────────────────────────────────
            if self.max_hold_min is not None and self.max_hold_min > 0:
                t_sec = self._pos_epoch_sec(p)
                if t_sec is not None:
                    age_sec = int(now.timestamp()) - (int(t_sec) - self.server_utc_offset_sec)
                    if age_sec >= int(self.max_hold_min * 60):
                        ok_t, rc_t, _ = self._close_position(p)
                        out.append(TrailResult(
                            ok=ok_t, action="TIME_EXIT", symbol=symbol, ticket=ticket,
                            old_sl=current_sl, new_sl=current_sl,
                            retcode=rc_t, note="TIME_EXIT",
                        ))
                        continue

            # ── Step 6: Breather gate — uses per-asset pp["breather_min"] ─
            last_attempt = self._last_attempt_ts(ticket)
            if last_attempt is not None:
                if (int(now.timestamp()) - int(last_attempt)) < int(pp["breather_min"] * 60):
                    out.append(TrailResult(
                        ok=True, action="SKIP", symbol=symbol, ticket=ticket,
                        old_sl=current_sl, new_sl=current_sl, retcode=0,
                        note="BREATHER",
                    ))
                    continue

            # ── Step 7: R-activation gate ─────────────────────────────────
            if r_now < self.trail_activate_R:
                out.append(TrailResult(
                    ok=True, action="SKIP", symbol=symbol, ticket=ticket,
                    old_sl=current_sl, new_sl=current_sl, retcode=0,
                    note=f"ACTIVATE_GATE r={r_now:.3f}<{self.trail_activate_R:.2f}",
                ))
                continue

            # ── Step 8: Chandelier stop — per-asset pp values ────────────
            try:
                chandelier = self._chandelier_stop(symbol, side, pp)
            except Exception as e:
                append_jsonl(self.logs_jsonl, {
                    "ts": utc_iso(now), "type": "EXIT_TRAIL_ERROR",
                    "symbol": symbol, "ticket": ticket, "msg": str(e),
                })
                out.append(TrailResult(
                    ok=False, action="SKIP", symbol=symbol, ticket=ticket,
                    old_sl=current_sl, new_sl=current_sl, retcode=-1,
                    note="CHAND_ERR",
                ))
                continue

            # ── Step 9: Break-even floor ──────────────────────────────────
            info = mt5.symbol_info(symbol)
            point = float(getattr(info, "point", 0.0) or 0.0) if info else 0.0
            be_buf = float(self.breakeven_buffer_points) * point if point > 0 else 0.0

            if side == "BUY":
                proposed = max(chandelier, entry + be_buf)
            else:
                proposed = min(chandelier, entry - be_buf)

            # ── Step 10: Tighten-only rule ────────────────────────────────
            if side == "BUY":
                new_sl = max(current_sl, proposed)
                if new_sl <= current_sl + 1e-9:
                    out.append(TrailResult(
                        ok=True, action="SKIP", symbol=symbol, ticket=ticket,
                        old_sl=current_sl, new_sl=current_sl, retcode=0,
                        note="NO_TIGHTEN",
                    ))
                    continue
            else:
                new_sl = min(current_sl, proposed)
                if new_sl >= current_sl - 1e-9:
                    out.append(TrailResult(
                        ok=True, action="SKIP", symbol=symbol, ticket=ticket,
                        old_sl=current_sl, new_sl=current_sl, retcode=0,
                        note="NO_TIGHTEN",
                    ))
                    continue

            # ── Step 11: Minimum step filter ──────────────────────────────
            if point > 0 and self.min_sl_step_points > 0:
                if abs(new_sl - current_sl) < float(self.min_sl_step_points) * point:
                    out.append(TrailResult(
                        ok=True, action="SKIP", symbol=symbol, ticket=ticket,
                        old_sl=current_sl, new_sl=current_sl, retcode=0,
                        note="MIN_STEP_SKIP",
                    ))
                    continue

            # ── Step 12: Hard broker stops_level clamp ────────────────────
            tick2 = mt5.symbol_info_tick(symbol)
            info2 = mt5.symbol_info(symbol)
            if tick2 is not None and info2 is not None:
                point2 = float(info2.point)
                min_dist = float(max(
                    int(getattr(info2, "trade_stops_level", 0) or 0),
                    int(getattr(info2, "trade_freeze_level", 0) or 0),
                )) * point2
                if side == "BUY":
                    max_sl = float(tick2.bid) - min_dist
                    if new_sl >= max_sl:
                        new_sl = max_sl
                else:
                    min_sl = float(tick2.ask) + min_dist
                    if new_sl <= min_sl:
                        new_sl = min_sl

            # ── Step 13: Send SL modification (tp always 0.0 — TRAIL_ONLY) ─
            # Record attempt timestamp before send to guard the breather gate.
            self._set_last_attempt_ts(ticket, int(now.timestamp()))
            ok_m, rc_m, note_m = self._modify_sl_tp(symbol, ticket, new_sl, tp)

            append_jsonl(self.logs_jsonl, {
                "ts": utc_iso(now), "type": "EXIT_TRAIL_SL",
                "symbol": symbol, "ticket": ticket, "side": side,
                "r_now": round(r_now, 3),
                "init_sl": round(init_sl, 5),
                "initial_risk": round(initial_risk, 5),
                "old_sl": round(current_sl, 5),
                "chandelier": round(chandelier, 5),
                "proposed_sl": round(proposed, 5),
                "new_sl": round(new_sl, 5),
                "tp_sent": tp,           # Always 0.0 — no TP in TRAIL_ONLY
                "ok": ok_m, "retcode": rc_m,
                "pp_chand_lb": pp["chand_lb"],
                "pp_chand_mult": pp["chand_mult"],
                "pp_atr_period": pp["atr_period"],
            })

            if ok_m:
                self._set_last_update_ts(ticket, int(now.timestamp()))

            out.append(TrailResult(
                ok=ok_m, action="TRAIL_SL", symbol=symbol, ticket=ticket,
                old_sl=current_sl, new_sl=new_sl, retcode=rc_m, note=note_m,
            ))

        self._save_state()
        return out
