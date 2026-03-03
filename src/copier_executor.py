# src/copier_executor.py

"""
============================================================
 Copier Executor

 Places structured multi-leg orders on the COPIER account
 in response to signals from the source listener.

 Legs per signal:
   MKT  — immediate market order
   L1   — limit order at retracement depth 1
   L2   — limit order at retracement depth 2

 Key design principles:
   - Two-ATR architecture: atr_period_sl (slow, 60-bar M1)
     drives SL placement; atr_period (fast, 10-bar M1) drives
     limit offset geometry.
   - exit_mode = "TRAIL_ONLY" → TP is set to 0 on ALL orders.
     Partial profit booking at 4R (75%) is handled by ExitEngine.
   - order_deviation controls the max slippage on all market
     order sends.  Kept minimal (default 5 points) to ensure
     tight fills on entries and exits.
============================================================
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from datetime import datetime, timezone, timedelta
import time

import MetaTrader5 as mt5

from src.source_listener import SourceSignal
from src.utils import append_jsonl, utc_iso, utc_now, read_json, write_json


# ------------------------------------------------------------------ #
#  Result dataclass                                                    #
# ------------------------------------------------------------------ #

@dataclass(frozen=True)
class OrderResult:
    ok: bool
    leg: str
    order_type: str
    symbol: str
    volume: float
    price: float
    retcode: int
    comment: str
    raw: Dict[str, Any]


# ------------------------------------------------------------------ #
#  Effective parameter container                                       #
# ------------------------------------------------------------------ #

@dataclass(frozen=True)
class _EffectiveParams:
    """
    Resolved execution parameters for a single execute_signal call.

    Built from instance-level global defaults merged with per-asset
    overrides supplied via the asset_params argument of execute_signal.

    Two-ATR architecture (Phase 5):
      atr_period_sl — slow ATR period used exclusively for SL placement.
                      Default 60 M1 bars = 1-hour context.  Survives post-
                      news-spike continuation without premature stop-outs.
      atr_period    — fast ATR period used exclusively for limit offset
                      geometry.  Default 10 M1 bars = 10-minute context.
    """
    atr_period_sl: int              # Slow ATR — SL placement at entry only
    atr_period: int                 # Fast ATR — limit geometry only
    atr_candles: int
    atr_limit_mult: float
    atr_sl_mult: float
    impulse_mult: float
    sl_spread_mult: float
    spread_floor_mult: float
    spread_floor_points: Optional[int]
    limit_fracs: List[float]
    limit_expiry_min: int


# ------------------------------------------------------------------ #
#  CopierExecutor                                                      #
# ------------------------------------------------------------------ #

class CopierExecutor:
    """
    Structured multi-leg order executor for the COPIER account.

    Places 3 legs per signal: MKT, L1, L2.

    When exit_mode == "TRAIL_ONLY" (default and recommended):
      - TP is set to 0.0 on all order sends.
      - Profit booking is handled entirely by ExitEngine:
          75% partial close at 4R, 25% runner on chandelier trail.

    Deviation:
      All market order sends use self.order_deviation (configurable,
      default 5 points).  Keeps fills tight and minimises slippage
      on entries and our own market-close orders.  Note: broker-side
      SL execution slippage (when the broker triggers the SL stop)
      is not controllable through this parameter.
    """

    def __init__(
        self,
        *,
        magic_number: int,
        comment_prefix: str,
        volume_mode: str,
        fixed_lot: float,
        volume_mult: float,

        # ── Exit behaviour ─────────────────────────────────────────────
        # TRAIL_ONLY: TP=0 on all orders; partial + trail managed by ExitEngine.
        exit_mode: str = "TRAIL_ONLY",

        # ── Order deviation ────────────────────────────────────────────
        # Max slippage in points allowed on all market-order sends.
        # Default 5 points — minimal slippage for tight fills.
        # Note: broker SL execution slippage is not controllable here.
        order_deviation: int = 5,

        # ── ATR + spread geometry — GLOBAL defaults ────────────────────
        atr_period_sl: int = 60,    # Slow ATR for SL placement (60 M1 bars = 1 hour)
        atr_period: int = 10,       # Fast ATR for limit geometry (10 M1 bars)
        atr_candles: int = 1440,
        atr_limit_mult: float = 1.0,
        atr_sl_mult: float = 2.5,
        impulse_mult: float = 1.0,
        limit_fracs: Optional[List[float]] = None,
        spread_floor_mult: float = 1.0,
        spread_floor_points: Optional[int] = None,
        sl_spread_mult: float = 2.0,

        # ── Pending order expiry ───────────────────────────────────────
        tp_R: float = 4.0,
        limit_expiry_min: int = 25,

        # ── Risk sizing — used when volume_mode = "RISK" ───────────────
        risk_equity0: float = 1000.0,
        risk_equity_mode: str = "ACCOUNT",
        risk_market: float = 0.005,
        risk_limit: float = 0.0025,

        # ── Optional fixed overrides (null = use dynamic ATR-based calc) ─
        sl_points: Optional[int] = None,
        tp_points: Optional[int] = None,

        trades_jsonl: str = "logs/copier_trades.jsonl",
        pending_state_path: str = "data/runtime/pending_orders.json",
        executor_state_path: str = "data/runtime/copier_executor_state.json",
    ) -> None:
        # ── Configurable parameters ────────────────────────────────────
        self.exit_mode = str(exit_mode).upper().strip()
        self.order_deviation = max(1, int(order_deviation))   # Minimum 1 point

        self.magic = int(magic_number)
        self.prefix = str(comment_prefix)
        self.volume_mode = str(volume_mode).upper()
        self.fixed_lot = float(fixed_lot)
        self.volume_mult = float(volume_mult)

        # ATR + geometry global defaults
        self.atr_period_sl = int(atr_period_sl)    # Slow ATR — SL placement only
        self.atr_period = int(atr_period)          # Fast ATR — limit geometry only
        self.atr_candles = int(atr_candles)
        self.atr_limit_mult = float(atr_limit_mult)
        self.atr_sl_mult = float(atr_sl_mult)
        self.impulse_mult = float(impulse_mult)

        _limit_fracs = limit_fracs if limit_fracs is not None else [0.35, 0.55]
        self.limit_fracs = [float(x) for x in _limit_fracs]
        if len(self.limit_fracs) != 2:
            raise ValueError("limit_fracs must have exactly 2 values [L1, L2]")

        self.spread_floor_mult = float(spread_floor_mult)
        self.spread_floor_points = None if spread_floor_points is None else int(spread_floor_points)
        self.sl_spread_mult = float(sl_spread_mult)

        self.tp_R = float(tp_R)
        self.limit_expiry_min = int(limit_expiry_min)

        # Risk sizing
        self.risk_equity0 = float(risk_equity0)
        self.risk_equity_mode = str(risk_equity_mode).upper().strip()
        self.risk_market = float(risk_market)
        self.risk_limit = float(risk_limit)

        # Fixed overrides (optional)
        self.sl_points = None if sl_points is None else int(sl_points)
        self.tp_points = None if tp_points is None else int(tp_points)

        self.trades_jsonl = trades_jsonl
        self.pending_state_path = pending_state_path

        # Expiry support cache — persisted per symbol across restarts
        self.executor_state_path = executor_state_path
        self._state = read_json(self.executor_state_path) or {}
        self._state.setdefault("expiry_supported_by_symbol", {})

    # ------------------------------------------------------------------ #
    #  Effective params builder                                            #
    # ------------------------------------------------------------------ #

    def _build_effective_params(
        self, asset_params: Optional[Dict[str, Any]]
    ) -> _EffectiveParams:
        """
        Merge instance-level global defaults with per-asset overrides.

        asset_params is the flat dict from asset_params.resolve_asset_params().
        Per-asset keys replace instance defaults for this call only —
        instance state is never mutated, keeping calls fully isolated.
        """
        ap = asset_params or {}
        return _EffectiveParams(
            atr_period_sl=int(ap.get("atr_period_sl", self.atr_period_sl)),
            atr_period=int(ap.get("atr_period", self.atr_period)),
            atr_candles=int(ap.get("atr_candles", self.atr_candles)),
            atr_limit_mult=float(ap.get("atr_limit_mult", self.atr_limit_mult)),
            atr_sl_mult=float(ap.get("atr_sl_mult", self.atr_sl_mult)),
            impulse_mult=float(ap.get("impulse_mult", self.impulse_mult)),
            sl_spread_mult=float(ap.get("sl_spread_mult", self.sl_spread_mult)),
            spread_floor_mult=float(ap.get("spread_floor_mult", self.spread_floor_mult)),
            spread_floor_points=(
                None
                if ap.get("spread_floor_points", self.spread_floor_points) is None
                else int(ap.get("spread_floor_points", self.spread_floor_points))
            ),
            limit_fracs=[float(x) for x in ap.get("limit_fracs", self.limit_fracs)],
            limit_expiry_min=int(ap.get("limit_expiry_min", self.limit_expiry_min)),
        )

    # ------------------------------------------------------------------ #
    #  Expiry support cache                                                #
    # ------------------------------------------------------------------ #

    def _expiry_supported(self, symbol: str) -> Optional[bool]:
        d = self._state.get("expiry_supported_by_symbol", {}) or {}
        v = d.get(str(symbol).upper())
        return None if v is None else bool(v)

    def _set_expiry_supported(self, symbol: str, supported: bool) -> None:
        d = self._state.setdefault("expiry_supported_by_symbol", {})
        d[str(symbol).upper()] = bool(supported)
        write_json(self.executor_state_path, self._state)

    # ------------------------------------------------------------------ #
    #  Risk / equity helpers                                               #
    # ------------------------------------------------------------------ #

    def _equity(self) -> float:
        """Return the equity value to use for position sizing per equity_mode."""
        mode = (self.risk_equity_mode or "ACCOUNT").upper()
        eq0 = float(self.risk_equity0 or 0.0)

        acc = mt5.account_info()
        acc_eq: Optional[float] = None
        if acc is not None:
            v = float(getattr(acc, "equity", 0.0) or 0.0)
            if v > 0:
                acc_eq = v

        if acc_eq is None:
            return eq0 if eq0 > 0 else 0.0

        if mode == "ACCOUNT":
            return acc_eq
        if mode == "EQUITY0":
            return eq0 if eq0 > 0 else acc_eq
        if mode == "MIN":
            return min(acc_eq, eq0) if eq0 > 0 else acc_eq
        if mode == "MAX":
            return max(acc_eq, eq0) if eq0 > 0 else acc_eq
        return acc_eq

    def _tick_value_per_point_1lot(self, symbol: str) -> float:
        """Return the monetary value of 1 point move on 1 standard lot."""
        info = mt5.symbol_info(symbol)
        if info is None:
            return 0.0
        tick_value = float(getattr(info, "trade_tick_value", 0.0) or 0.0)
        tick_size = float(getattr(info, "trade_tick_size", 0.0) or 0.0)
        point = float(getattr(info, "point", 0.0) or 0.0)
        if tick_value <= 0 or tick_size <= 0 or point <= 0:
            return 0.0
        return tick_value * (point / tick_size)

    def _risk_lots(self, symbol: str, sl_dist: float, risk_frac: float) -> float:
        """Calculate lot size for a given SL distance and risk fraction of equity."""
        info = mt5.symbol_info(symbol)
        if info is None:
            return self.fixed_lot
        point = float(info.point)
        if point <= 0:
            return self.fixed_lot
        sl_points_n = sl_dist / point
        if sl_points_n <= 0:
            return self.fixed_lot
        eq = self._equity()
        risk_amount = eq * float(risk_frac)
        tvpp = self._tick_value_per_point_1lot(symbol)
        if tvpp <= 0:
            return self.fixed_lot
        loss_per_1lot = sl_points_n * tvpp
        if loss_per_1lot <= 0:
            return self.fixed_lot
        return float(risk_amount / loss_per_1lot)

    # ------------------------------------------------------------------ #
    #  MT5 basics                                                          #
    # ------------------------------------------------------------------ #

    def _ensure_symbol(self, symbol: str) -> None:
        """Select symbol in MarketWatch and verify it is visible."""
        if not mt5.symbol_select(symbol, True):
            raise RuntimeError(f"symbol_select({symbol}) failed | err={mt5.last_error()}")
        info = mt5.symbol_info(symbol)
        if info is None:
            raise RuntimeError(f"symbol_info({symbol}) returned None")
        if not info.visible:
            mt5.symbol_select(symbol, True)

    def _tick(self, symbol: str):
        """Fetch the latest tick for the given symbol."""
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            raise RuntimeError(
                f"symbol_info_tick({symbol}) returned None | err={mt5.last_error()}"
            )
        return tick

    def _round_volume(self, symbol: str, vol: float) -> float:
        """Clamp and round volume to broker min/max/step constraints."""
        info = mt5.symbol_info(symbol)
        if info is None:
            return float(vol)
        vmin = float(info.volume_min)
        vmax = float(info.volume_max)
        step = float(info.volume_step) if float(info.volume_step) > 0 else 0.01
        vol = max(vmin, min(vmax, float(vol)))
        n = round(vol / step)
        vol = max(vmin, min(vmax, n * step))
        return float(vol)

    # ------------------------------------------------------------------ #
    #  Comment builder                                                     #
    # ------------------------------------------------------------------ #

    def _leg_comment(self, sig: SourceSignal, leg: str) -> str:
        """
        Build a broker-safe order comment (ASCII, underscores, <=31 chars).
        Format: CP_<SYMBOL>_<SIDE>_<LEG>_<TICKET_SUFFIX>
        """
        def safe(s: str) -> str:
            return "".join(ch if ch.isalnum() else "_" for ch in s)

        dst = safe((sig.dst_symbol or "SYMB").upper())
        side = safe((sig.side or "NA").upper())
        leg_s = safe((leg or "LEG").upper())
        ticket = str(int(sig.src_ticket))

        comment = f"CP_{dst}_{side}_{leg_s}_{ticket}"
        if len(comment) > 31:
            comment = f"CP_{dst[:6]}_{side[:3]}_{leg_s[:3]}_{ticket[-8:]}"
        return comment[:31]

    # ------------------------------------------------------------------ #
    #  Logging helpers                                                     #
    # ------------------------------------------------------------------ #

    def _asdict_result(self, r) -> Dict[str, Any]:
        if r is None:
            return {}
        if hasattr(r, "_asdict"):
            return r._asdict()
        return {"retcode": getattr(r, "retcode", None)}

    def _order_send_timed(
        self, req: Dict[str, Any], *, leg: str, kind: str
    ) -> Tuple[Any, int]:
        """Send an order and log the round-trip time in milliseconds."""
        t0 = time.perf_counter()
        r = mt5.order_send(req)
        send_ms = int((time.perf_counter() - t0) * 1000)

        rdict = self._asdict_result(r)
        append_jsonl(self.trades_jsonl, {
            "ts": utc_iso(utc_now()),
            "type": "COPIER_ORDER_SEND_DEBUG",
            "kind": kind,
            "leg": leg,
            "symbol": req.get("symbol"),
            "action": req.get("action"),
            "order_type": req.get("type"),
            "price": req.get("price"),
            "volume": req.get("volume"),
            "comment": req.get("comment"),
            "comment_len": len(str(req.get("comment", ""))),
            "type_time": req.get("type_time"),
            "expiration": req.get("expiration", None),
            "type_filling": req.get("type_filling"),
            "send_ms": send_ms,
            "retcode": rdict.get("retcode", None),
            "mt5_last_error": str(mt5.last_error()),
        })
        return r, send_ms

    def _record_pending_orders_state(
        self,
        *,
        src_ticket: int,
        mkt_exec_ts: int,
        symbol: str,
        orders: List[Dict[str, Any]],
    ) -> None:
        """Persist pending order IDs so order_manager.py can cancel stale limits."""
        state = read_json(self.pending_state_path) or {}
        state.setdefault("pending_by_src_ticket", {})
        state["pending_by_src_ticket"][str(int(src_ticket))] = {
            "src_ticket": int(src_ticket),
            "symbol": str(symbol),
            "mkt_exec_ts": int(mkt_exec_ts),
            "mkt_exec_utc": utc_iso(datetime.fromtimestamp(int(mkt_exec_ts), tz=timezone.utc)),
            "orders": orders,
        }
        write_json(self.pending_state_path, state)

    # ------------------------------------------------------------------ #
    #  Fill-mode fallback for market orders                                #
    # ------------------------------------------------------------------ #

    def _send_with_fill_fallback(
        self, req: Dict[str, Any], fillings: List[int], leg: str
    ):
        """Try multiple fill modes in order, return first successful result."""
        last_r = None
        for f in fillings:
            req2 = dict(req)
            req2["type_filling"] = f
            r, _ms = self._order_send_timed(req2, leg=leg, kind="MKT")
            last_r = r
            if r is not None:
                rc = int(self._asdict_result(r).get("retcode", -1))
                if rc in (
                    mt5.TRADE_RETCODE_DONE,
                    mt5.TRADE_RETCODE_DONE_PARTIAL,
                    mt5.TRADE_RETCODE_PLACED,
                ):
                    return r
        return last_r

    # ------------------------------------------------------------------ #
    #  ATR helpers — fast (limit geometry) and slow (SL placement)        #
    # ------------------------------------------------------------------ #

    def _atr_wilder(self, symbol: str, ep: _EffectiveParams) -> float:
        """
        Fast Wilder ATR over ep.atr_period bars (default 10 M1 = 10 minutes).
        Used exclusively for limit offset geometry.
        """
        n = max(ep.atr_candles, ep.atr_period + 2)
        rates = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M1, 0, n)
        if rates is None or len(rates) < ep.atr_period + 2:
            raise RuntimeError(
                f"copy_rates_from_pos insufficient for fast ATR ({symbol}) "
                f"len={0 if rates is None else len(rates)} "
                f"atr_period={ep.atr_period} err={mt5.last_error()}"
            )
        highs  = [float(x["high"])  for x in rates]
        lows   = [float(x["low"])   for x in rates]
        closes = [float(x["close"]) for x in rates]

        trs: List[float] = []
        for i in range(1, len(rates)):
            h, l, pc = highs[i], lows[i], closes[i - 1]
            trs.append(max(h - l, abs(h - pc), abs(l - pc)))

        p = ep.atr_period
        atr = sum(trs[:p]) / p
        for tr in trs[p:]:
            atr = (atr * (p - 1) + tr) / p
        return float(atr)

    def _atr_wilder_slow(self, symbol: str, ep: _EffectiveParams) -> float:
        """
        Slow Wilder ATR over ep.atr_period_sl bars (default 60 M1 = 1 hour).
        Used exclusively for SL placement on all legs (MKT, L1, L2).

        1-hour context captures genuine session-level volatility and is
        immune to the 15-second post-spike microstructure noise that caused
        premature stop-outs in the backtest analysis.
        """
        n = max(ep.atr_candles, ep.atr_period_sl + 2)
        rates = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M1, 0, n)
        if rates is None or len(rates) < ep.atr_period_sl + 2:
            raise RuntimeError(
                f"copy_rates_from_pos insufficient for slow ATR ({symbol}) "
                f"len={0 if rates is None else len(rates)} "
                f"atr_period_sl={ep.atr_period_sl} err={mt5.last_error()}"
            )
        highs  = [float(x["high"])  for x in rates]
        lows   = [float(x["low"])   for x in rates]
        closes = [float(x["close"]) for x in rates]

        trs: List[float] = []
        for i in range(1, len(rates)):
            h, l, pc = highs[i], lows[i], closes[i - 1]
            trs.append(max(h - l, abs(h - pc), abs(l - pc)))

        p = ep.atr_period_sl
        atr = sum(trs[:p]) / p
        for tr in trs[p:]:
            atr = (atr * (p - 1) + tr) / p
        return float(atr)

    # ------------------------------------------------------------------ #
    #  Spread / SL / TP geometry helpers                                   #
    # ------------------------------------------------------------------ #

    def _spread_floor(self, symbol: str, tick, ep: _EffectiveParams) -> float:
        """
        Minimum limit placement distance derived from current spread.
        GOLD's spread_floor_mult=2.5 ensures limits clear its wide spread.
        """
        info = mt5.symbol_info(symbol)
        if info is None:
            return float(tick.ask - tick.bid)
        point = float(info.point)
        spread = float(tick.ask - tick.bid)
        floor_by_mult = spread * ep.spread_floor_mult
        floor_by_points = 0.0
        if ep.spread_floor_points is not None and ep.spread_floor_points > 0:
            floor_by_points = float(ep.spread_floor_points) * point
        return float(max(floor_by_mult, floor_by_points, spread))

    def _sl_dist(self, atr: float, tick, ep: _EffectiveParams) -> float:
        """
        Stop-loss distance from entry.
        Formula: max(atr × atr_sl_mult, spread × sl_spread_mult)
        atr must always be the slow ATR — callers are responsible.
        """
        spread = float(tick.ask - tick.bid)
        return float(max(atr * ep.atr_sl_mult, spread * ep.sl_spread_mult))

    def _make_sl_tp(
        self,
        symbol: str,
        side: str,
        entry_price: float,
        atr: float,
        tick,
        ep: _EffectiveParams,
    ) -> Tuple[Optional[float], Optional[float], float]:
        """
        Calculate SL price, TP price, and the SL distance used.

        Note: when exit_mode == "TRAIL_ONLY", the caller overrides
        the returned tp value to 0.0 before placing the order.
        TP is still calculated here for reference and logging purposes.
        """
        info = mt5.symbol_info(symbol)
        if info is None:
            return None, None, 0.0
        point = float(info.point)

        if self.sl_points is not None:
            sl_dist = float(self.sl_points) * point
        else:
            sl_dist = self._sl_dist(atr, tick, ep)

        sl = entry_price - sl_dist if side == "BUY" else entry_price + sl_dist

        if self.tp_points is not None:
            tp_dist = float(self.tp_points) * point
        else:
            tp_dist = float(self.tp_R) * sl_dist

        tp = entry_price + tp_dist if side == "BUY" else entry_price - tp_dist

        return float(sl), float(tp), float(sl_dist)

    def _pending_expiration_ts(self, ep: _EffectiveParams) -> int:
        """Return Unix timestamp for limit order expiry using ep.limit_expiry_min."""
        dt = datetime.now(timezone.utc) + timedelta(minutes=ep.limit_expiry_min)
        return int(dt.timestamp())

    # ------------------------------------------------------------------ #
    #  Smart pending sender (expiry cache)                                 #
    # ------------------------------------------------------------------ #

    def _send_pending_smart(self, req_lim: Dict[str, Any], leg: str):
        """
        Send a pending limit order using cached expiry support knowledge.

        Attempts ORDER_TIME_SPECIFIED first.  If broker returns 10022
        (expiry not supported), caches as unsupported and immediately
        resends as GTC — avoids slow retry on every subsequent signal.
        """
        symbol = str(req_lim.get("symbol", "")).upper().strip()
        supported = self._expiry_supported(symbol)

        # Already know expiry is unsupported — send GTC directly
        if supported is False:
            req2 = dict(req_lim)
            req2.pop("expiration", None)
            req2["type_time"] = mt5.ORDER_TIME_GTC
            r, _ = self._order_send_timed(req2, leg=leg, kind="LIM")
            return r

        # Try with expiry first
        r, _ = self._order_send_timed(req_lim, leg=leg, kind="LIM")

        if r is not None and int(getattr(r, "retcode", -1)) == 10022:
            # Cache as unsupported and retry without expiry
            self._set_expiry_supported(symbol, False)
            req2 = dict(req_lim)
            req2.pop("expiration", None)
            req2["type_time"] = mt5.ORDER_TIME_GTC
            r2, _ = self._order_send_timed(req2, leg=leg, kind="LIM")
            append_jsonl(self.trades_jsonl, {
                "ts": utc_iso(utc_now()),
                "type": "COPIER_EXPIRY_FALLBACK",
                "leg": leg,
                "symbol": symbol,
                "note": "Broker rejected expiry (10022); cached expiry_supported=False; resent as GTC",
                "first_retcode": 10022,
                "second_retcode": int(getattr(r2, "retcode", -1)) if r2 is not None else None,
            })
            return r2

        # Expiry worked — cache as supported if not already known
        if r is not None:
            rc = int(getattr(r, "retcode", -1))
            if rc in (
                mt5.TRADE_RETCODE_PLACED,
                mt5.TRADE_RETCODE_DONE,
                mt5.TRADE_RETCODE_DONE_PARTIAL,
            ):
                if supported is None:
                    self._set_expiry_supported(symbol, True)

        return r

    # ------------------------------------------------------------------ #
    #  Main execution entry point                                          #
    # ------------------------------------------------------------------ #

    def execute_signal(
        self,
        sig: SourceSignal,
        asset_params: Optional[Dict[str, Any]] = None,
    ) -> List[OrderResult]:
        """
        Execute a 3-leg structured trade for the given signal.

        Args:
            sig:          SourceSignal from source_listener.py
            asset_params: Flat dict of resolved parameters for this signal's
                          symbol (from asset_params.resolve_asset_params()).
                          None → all global instance defaults are used.

        Returns:
            List[OrderResult] — one entry per leg attempted (MKT, L1, L2).

        TP handling:
            When exit_mode == "TRAIL_ONLY" (default), tp is overridden to
            0.0 on all order sends so no TP is placed at the broker level.
            Profit booking is managed by ExitEngine (75% at 4R, 25% runner).
        """
        append_jsonl(self.trades_jsonl, {
            "ts": utc_iso(utc_now()),
            "type": "COPIER_EXECUTOR_START",
            "src_ticket": sig.src_ticket,
            "symbol": sig.dst_symbol,
            "side": sig.side,
            "has_asset_overrides": bool(asset_params),
            "exit_mode": self.exit_mode,
        })

        # ── Build effective parameter set for this signal ─────────────────
        ep = self._build_effective_params(asset_params)

        symbol = sig.dst_symbol
        self._ensure_symbol(symbol)
        tick = self._tick(symbol)

        # ── Volume determination ──────────────────────────────────────────
        vol: Optional[float] = None
        if self.volume_mode == "FIXED":
            vol = self.fixed_lot
        elif self.volume_mode == "COPY":
            vol = float(sig.volume) * self.volume_mult
        elif self.volume_mode == "RISK":
            vol = None  # Computed from sl_dist below
        else:
            raise RuntimeError(f"Unknown volume_mode: {self.volume_mode}")

        # ── ATR — two separate values for two separate jobs ───────────────
        # atr_fast: limit offset geometry (responsive, 10-bar M1)
        # atr_slow: SL placement on all legs (1-hour context, 60-bar M1)
        atr_fast = self._atr_wilder(symbol, ep)
        atr_slow = self._atr_wilder_slow(symbol, ep)

        spread = float(tick.ask - tick.bid)
        spread_floor = self._spread_floor(symbol, tick, ep)

        # Impulse proxy — max of recent bar range vs price move from prev close
        impulse = 0.0
        try:
            rates3 = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M1, 0, 3)
            if rates3 is not None and len(rates3) >= 2:
                last = rates3[-1]
                prev = rates3[-2]
                bar_range = float(last["high"] - last["low"])
                prev_close = float(prev["close"])
                cur_px = float(tick.ask if sig.side == "BUY" else tick.bid)
                impulse = float(max(bar_range, abs(cur_px - prev_close)))
        except Exception:
            impulse = 0.0

        impulse_component = impulse * ep.impulse_mult
        # Limit geometry uses fast ATR only
        base_dist = float(max(atr_fast * ep.atr_limit_mult, spread_floor, impulse_component))

        off1 = base_dist * float(ep.limit_fracs[0])
        off2 = base_dist * float(ep.limit_fracs[1])

        # ── Price levels ──────────────────────────────────────────────────
        is_buy = (sig.side == "BUY")
        if is_buy:
            mkt_type   = mt5.ORDER_TYPE_BUY
            limit_type = mt5.ORDER_TYPE_BUY_LIMIT
            mkt_price  = float(tick.ask)
            ref        = float(tick.bid)   # Limits placed below bid for BUY
            l1_price   = ref - off1
            l2_price   = ref - off2
        else:
            mkt_type   = mt5.ORDER_TYPE_SELL
            limit_type = mt5.ORDER_TYPE_SELL_LIMIT
            mkt_price  = float(tick.bid)
            ref        = float(tick.ask)   # Limits placed above ask for SELL
            l1_price   = ref + off1
            l2_price   = ref + off2

        # ── ATR snapshot log ─────────────────────────────────────────────
        append_jsonl(self.trades_jsonl, {
            "ts": utc_iso(utc_now()),
            "type": "COPIER_ATR_SNAPSHOT",
            "symbol": symbol,
            "side": sig.side,
            "ep_atr_period_sl": ep.atr_period_sl,
            "ep_atr_period": ep.atr_period,
            "ep_atr_candles": ep.atr_candles,
            "ep_atr_sl_mult": ep.atr_sl_mult,
            "ep_sl_spread_mult": ep.sl_spread_mult,
            "ep_spread_floor_mult": ep.spread_floor_mult,
            "ep_limit_fracs": ep.limit_fracs,
            "ep_limit_expiry_min": ep.limit_expiry_min,
            "atr_fast": atr_fast,
            "atr_slow": atr_slow,
            "spread": spread,
            "spread_floor": spread_floor,
            "impulse": impulse,
            "base_dist": base_dist,
            "offsets": [off1, off2],
            "ref_price_for_limits": ref,
            "mkt_price": mkt_price,
            "expiry_supported_cached": self._expiry_supported(symbol),
        })

        results: List[OrderResult] = []

        # ── MKT leg ───────────────────────────────────────────────────────
        mkt_comment = self._leg_comment(sig, "MKT")

        # SL uses slow ATR — 1-hour context survives post-spike noise
        sl, tp_ref, sl_dist_used = self._make_sl_tp(
            symbol, sig.side, mkt_price, atr_slow, tick, ep
        )

        # ── TP override: TRAIL_ONLY → no TP placed at broker level ────────
        # ExitEngine handles all profit booking (75% partial at 4R, 25% runner).
        # Setting tp=0.0 removes the TP from the MT5 order entirely.
        tp_mkt = 0.0 if self.exit_mode == "TRAIL_ONLY" else float(tp_ref)

        if self.volume_mode == "RISK":
            vol_mkt = self._round_volume(
                symbol, self._risk_lots(symbol, sl_dist_used, self.risk_market)
            )
            vol_lim = self._round_volume(
                symbol, self._risk_lots(symbol, sl_dist_used, self.risk_limit)
            )
        else:
            vol_mkt = self._round_volume(symbol, float(vol))
            vol_lim = vol_mkt

        append_jsonl(self.trades_jsonl, {
            "ts": utc_iso(utc_now()),
            "type": "COPIER_RISK_SIZING",
            "equity_mode": self.risk_equity_mode,
            "equity_used": self._equity(),
            "symbol": symbol,
            "atr_slow_used": atr_slow,
            "sl_dist_used": sl_dist_used,
            "risk_market": self.risk_market,
            "risk_limit": self.risk_limit,
            "vol_mkt": vol_mkt,
            "vol_lim": vol_lim,
            "exit_mode": self.exit_mode,
            "tp_placed": tp_mkt,
        })

        req_mkt = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": float(vol_mkt),
            "type": mkt_type,
            "price": mkt_price,
            "deviation": self.order_deviation,   # Tight deviation — minimal entry slippage
            "magic": self.magic,
            "comment": mkt_comment,
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": mt5.ORDER_FILLING_IOC,
            "sl": float(sl),
            "tp": tp_mkt,                        # 0.0 in TRAIL_ONLY mode
        }

        r_mkt = self._send_with_fill_fallback(
            req_mkt,
            fillings=[
                mt5.ORDER_FILLING_IOC,
                mt5.ORDER_FILLING_RETURN,
                mt5.ORDER_FILLING_FOK,
            ],
            leg="MKT",
        )
        results.append(
            self._wrap_result("MKT", "MARKET", symbol, float(vol_mkt), mkt_price, mkt_comment, r_mkt)
        )

        # Record MKT execution timestamp — TTL start for limit cancellation
        mkt_exec_ts: Optional[int] = None
        if r_mkt is not None:
            rc = int(getattr(r_mkt, "retcode", -1))
            if rc in (mt5.TRADE_RETCODE_DONE, mt5.TRADE_RETCODE_DONE_PARTIAL):
                mkt_exec_ts = int(utc_now().timestamp())

        # ── Limit legs (L1, L2) ───────────────────────────────────────────
        pending_for_state: List[Dict[str, Any]] = []
        exp_ts = self._pending_expiration_ts(ep)   # Per-asset expiry (e.g. GOLD = 10 min)

        for leg, limit_price in [("L1", l1_price), ("L2", l2_price)]:
            limit_comment = self._leg_comment(sig, leg)

            # SL for limit legs also uses slow ATR
            lsl, ltp_ref, _ = self._make_sl_tp(
                symbol, sig.side, float(limit_price), atr_slow, tick, ep
            )

            # TP override for limit legs — same TRAIL_ONLY logic as MKT
            ltp = 0.0 if self.exit_mode == "TRAIL_ONLY" else float(ltp_ref)

            req_lim = {
                "action": mt5.TRADE_ACTION_PENDING,
                "symbol": symbol,
                "volume": float(vol_lim),
                "type": limit_type,
                "price": float(limit_price),
                "deviation": self.order_deviation,   # Tight deviation on limit orders
                "magic": self.magic,
                "comment": limit_comment,
                "type_time": mt5.ORDER_TIME_SPECIFIED,
                "expiration": int(exp_ts),
                "type_filling": mt5.ORDER_FILLING_RETURN,
                "sl": float(lsl),
                "tp": ltp,                           # 0.0 in TRAIL_ONLY mode
            }

            r_lim = self._send_pending_smart(req_lim, leg)
            results.append(
                self._wrap_result(
                    leg, "LIMIT", symbol, float(vol_lim), float(limit_price), limit_comment, r_lim
                )
            )

            # Track pending order ID for lifecycle management by order_manager.py
            if r_lim is not None:
                oid = int(getattr(r_lim, "order", 0) or 0)
                if oid > 0:
                    pending_for_state.append({
                        "leg": leg,
                        "order": oid,
                        "symbol": symbol,
                        "placed_ts": int(utc_now().timestamp()),
                    })

        # Only persist pending state if MKT succeeded (TTL start point)
        if pending_for_state and mkt_exec_ts is not None:
            self._record_pending_orders_state(
                src_ticket=sig.src_ticket,
                mkt_exec_ts=mkt_exec_ts,
                symbol=symbol,
                orders=pending_for_state,
            )

        # ── Summary log ───────────────────────────────────────────────────
        for res in results:
            append_jsonl(self.trades_jsonl, {
                "ts": utc_iso(utc_now()),
                "type": "COPIER_ORDER_ATTEMPT",
                "ok": res.ok,
                "leg": res.leg,
                "symbol": res.symbol,
                "volume": res.volume,
                "price": res.price,
                "retcode": res.retcode,
                "comment": res.comment,
                "raw": res.raw,
            })

        return results

    # ------------------------------------------------------------------ #
    #  Result wrapper                                                      #
    # ------------------------------------------------------------------ #

    def _wrap_result(
        self,
        leg: str,
        order_type: str,
        symbol: str,
        volume: float,
        price: float,
        comment: str,
        r,
    ) -> OrderResult:
        if r is None:
            return OrderResult(
                ok=False, leg=leg, order_type=order_type, symbol=symbol,
                volume=float(volume), price=float(price), retcode=-1,
                comment=comment, raw={"mt5_last_error": str(mt5.last_error())},
            )
        raw = r._asdict() if hasattr(r, "_asdict") else {"retcode": getattr(r, "retcode", None)}
        retcode = int(getattr(r, "retcode", -1))
        ok = retcode in (
            mt5.TRADE_RETCODE_DONE,
            mt5.TRADE_RETCODE_DONE_PARTIAL,
            mt5.TRADE_RETCODE_PLACED,
        )
        return OrderResult(
            ok=ok, leg=leg, order_type=order_type, symbol=symbol,
            volume=float(volume), price=float(price), retcode=retcode,
            comment=comment, raw=raw,
        )
