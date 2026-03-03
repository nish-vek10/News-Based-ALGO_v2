# src/main.py
# ============================================================
#  News-Based-Algo — Live Execution Entry Point
#
#  Orchestrates the source listener, copier executor,
#  exit engine, and order manager in a single poll loop.
#
#  Changes in this version:
#    - signal_cooldown_sec passed to SourceListener
#    - exit_mode + order_deviation passed to CopierExecutor
#    - order_deviation passed to ExitEngine
# ============================================================
from __future__ import annotations

import os
import time

from src.settings import load_settings
from src.symbol_map import load_symbol_map
from src.utils import utc_iso, utc_now, append_jsonl
from src.source_listener import SourceListener
from src.mt5_client import Mt5Client, Mt5Cfg
from src.copier_executor import CopierExecutor
from src.asset_params import resolve_asset_params
from src.exit_engine import ExitEngine
from src.order_manager import OrderManager


def main() -> None:
    settings = load_settings()
    cfg = settings.cfg
    symbol_map = load_symbol_map()

    poll = float(cfg["engine"].get("poll_interval_sec", 0.5))

    # SOURCE client
    src_cfg = Mt5Cfg(
        login=settings.source.login,
        password=settings.source.password,
        server=settings.source.server,
        terminal_path=settings.source.terminal_path,
    )

    # COPIER client
    cpy_cfg = Mt5Cfg(
        login=settings.copier.login,
        password=settings.copier.password,
        server=settings.copier.server,
        terminal_path=settings.copier.terminal_path,
    )

    # Connect SOURCE initially
    src = Mt5Client(src_cfg)
    src_acc = src.connect()
    print(
        f"[OK] SOURCE connected: login={getattr(src_acc, 'login', None)} "
        f"server={getattr(src_acc, 'server', None)} Poll={poll}s (positions-based listener)"
    )
    print(f"[OK] Symbol map (SOURCE->COPIER): {symbol_map}")

    # Config sections
    copier_cfg   = cfg.get("copier", {})
    strategy_cfg = cfg.get("strategy", {})
    risk_cfg     = cfg.get("risk", {})
    asset_overrides = cfg.get("asset_overrides", {}) or {}

    # ── SourceListener — with per-asset signal cooldown ───────────────────
    # signal_cooldown_sec: minimum gap (in seconds) between accepted signals
    # for the same COPIER-side symbol.  Default 300 s = 5 minutes.
    # Prevents piling up concurrent position clusters on a single asset
    # when the source fires multiple rapid signals on the same news event.
    signal_cooldown_sec = int(strategy_cfg.get("signal_cooldown_sec", 300))

    listener = SourceListener(
        symbol_map=symbol_map,
        cursor_path="data/runtime/source_cursor.json",
        jsonl_path="logs/source_deals.jsonl",
        cooldown_sec=signal_cooldown_sec,
    )

    print(f"[OK] Signal cooldown: {signal_cooldown_sec}s per asset")

    # ── CopierExecutor ────────────────────────────────────────────────────
    # exit_mode:       "TRAIL_ONLY" → TP=0 on all orders; ExitEngine handles exits.
    # order_deviation: max slippage in points on market-order sends (default 5).
    exit_mode       = str(strategy_cfg.get("exit_mode", "TRAIL_ONLY"))
    order_deviation = int(copier_cfg.get("order_deviation", 5))

    executor = CopierExecutor(
        magic_number=int(copier_cfg.get("magic_number", 88001)),
        comment_prefix=str(copier_cfg.get("comment_prefix", "CP_")),
        volume_mode=str(copier_cfg.get("volume_mode", "RISK")),
        fixed_lot=float(copier_cfg.get("fixed_lot", 0.10)),
        volume_mult=float(copier_cfg.get("volume_mult", 1.0)),

        exit_mode=exit_mode,
        order_deviation=order_deviation,

        # Risk sizing
        risk_equity0=float(risk_cfg.get("equity0", 1000.0)),
        risk_equity_mode=str(risk_cfg.get("equity_mode", "ACCOUNT")),
        risk_market=float(risk_cfg.get("risk_market", 0.005)),
        risk_limit=float(risk_cfg.get("risk_limit", 0.0025)),

        # ATR + spread geometry — global defaults (GOLD overrides applied per-signal)
        atr_period_sl=int(strategy_cfg.get("atr_period_sl", 60)),
        atr_period=int(strategy_cfg.get("atr_period", 10)),
        atr_candles=int(strategy_cfg.get("atr_candles", 1440)),
        atr_limit_mult=float(strategy_cfg.get("atr_limit_mult", 1.0)),
        atr_sl_mult=float(strategy_cfg.get("atr_sl_mult", 2.5)),
        impulse_mult=float(strategy_cfg.get("impulse_mult", 1.0)),
        limit_fracs=list(strategy_cfg.get("limit_fracs", [0.35, 0.55])),
        spread_floor_mult=float(strategy_cfg.get("spread_floor_mult", 1.0)),
        spread_floor_points=strategy_cfg.get("spread_floor_points", None),
        sl_spread_mult=float(strategy_cfg.get("sl_spread_mult", 2.0)),

        tp_R=float(strategy_cfg.get("tp_R", 4.0)),
        limit_expiry_min=int(strategy_cfg.get("limit_expiry_min", 25)),

        sl_points=copier_cfg.get("sl_points", None),
        tp_points=copier_cfg.get("tp_points", None),

        trades_jsonl="logs/copier_trades.jsonl",
    )

    print(f"[OK] Executor: exit_mode={exit_mode} order_deviation={order_deviation}pts")

    # ── ExitEngine ────────────────────────────────────────────────────────
    exit_poll_sec = float(strategy_cfg.get("exit_poll_sec", 2.0))

    exit_engine = ExitEngine(
        magic_number=int(copier_cfg.get("magic_number", 88001)),
        comment_startswith="CP_",
        atr_period=int(strategy_cfg.get("atr_period", 10)),
        atr_candles=int(strategy_cfg.get("atr_candles", 1440)),
        chand_lb=int(strategy_cfg.get("chand_lb", 50)),
        chand_mult=float(strategy_cfg.get("chand_mult", 1.5)),
        breather_min=float(strategy_cfg.get("breather_min", 0.5)),
        trail_start_min=float(strategy_cfg.get("trail_start_min", 5.0)),
        trail_activate_R=float(strategy_cfg.get("trail_activate_R", 1.0)),
        trail_be_R=float(strategy_cfg.get("trail_be_R", 1.0)),
        breakeven_buffer_points=int(strategy_cfg.get("breakeven_buffer_points", 0)),
        min_sl_step_points=int(strategy_cfg.get("min_sl_step_points", 20)),
        max_hold_min=strategy_cfg.get("max_hold_min", None),
        timeframe=str(strategy_cfg.get("trail_timeframe", "M1")),
        server_utc_offset_hours=int(strategy_cfg.get("server_utc_offset_hours", 0)),
        partial_profit_R=float(strategy_cfg.get("partial_profit_R", 4.0)),
        partial_profit_pct=float(strategy_cfg.get("partial_profit_pct", 75.0)),
        order_deviation=order_deviation,          # Same tight deviation as executor
        asset_overrides=asset_overrides,
        state_path="data/runtime/trailing_state.json",
        logs_jsonl="logs/copier_trades.jsonl",
    )

    # ── OrderManager ─────────────────────────────────────────────────────
    # server_utc_offset_hours must match the broker's server timezone so
    # that MT5 order timestamps (server local time) are correctly converted
    # to UTC when computing order age in the discovery fallback.
    order_manager = OrderManager(
        magic_number=int(copier_cfg.get("magic_number", 88001)),
        comment_prefix="CP_",
        state_path="data/runtime/pending_orders.json",
        logs_jsonl="logs/copier_trades.jsonl",
        limit_cancel_after_min=int(strategy_cfg.get("limit_cancel_after_min", 15)),
        server_utc_offset_hours=int(strategy_cfg.get("server_utc_offset_hours", 2)),
    )

    last_exit_run = 0.0

    while True:
        try:
            # ── Periodic trailing (requires COPIER context) ───────────────
            if (time.time() - last_exit_run) >= exit_poll_sec:
                src.shutdown()
                time.sleep(0.15)

                cpy = Mt5Client(cpy_cfg)
                cpy.connect()

                # 1) Trail open positions
                exit_engine.poll_and_trail()

                # 2) Cancel stale GTC pending limits
                order_manager.cancel_stale_limits()

                cpy.shutdown()

                time.sleep(0.15)
                src = Mt5Client(src_cfg)
                src.connect()

                last_exit_run = time.time()

            # ── New signal detection ──────────────────────────────────────
            sigs = listener.poll_new_signals()
            for s in sigs:
                print(
                    f"[SIGNAL] src_ticket={s.src_ticket} {s.side} "
                    f"SRC={s.src_symbol} -> COPIER={s.dst_symbol} t={s.src_time_utc}"
                )

                # Switch to COPIER to execute
                src.shutdown()
                time.sleep(0.2)

                cpy = Mt5Client(cpy_cfg)
                cpy_acc = cpy.connect()
                print(
                    f"[OK] COPIER connected: login={getattr(cpy_acc, 'login', None)} "
                    f"server={getattr(cpy_acc, 'server', None)} -> executing 3-leg orders..."
                )

                # Resolve effective params for this signal's symbol
                ap = resolve_asset_params(s.dst_symbol, strategy_cfg, asset_overrides)
                results = executor.execute_signal(s, asset_params=ap)

                # Print results summary
                for r in results:
                    status = "OK" if r.ok else "FAIL"
                    print(f"[COPIER] {status} {r.leg} {r.symbol} vol={r.volume} price={r.price} retcode={r.retcode}")

                # Switch back to SOURCE
                cpy.shutdown()
                time.sleep(0.2)

                src = Mt5Client(src_cfg)
                src_acc = src.connect()
                print(
                    f"[OK] SOURCE reconnected: login={getattr(src_acc, 'login', None)} "
                    f"server={getattr(src_acc, 'server', None)}"
                )

        except Exception as e:
            append_jsonl(
                "logs/engine.log.jsonl",
                {"ts": utc_iso(utc_now()), "type": "ERROR", "msg": str(e)},
            )

            # Recover by re-connecting SOURCE
            try:
                src.shutdown()
            except Exception:
                pass
            time.sleep(0.5)
            try:
                src = Mt5Client(src_cfg)
                src.connect()
            except Exception:
                pass

        time.sleep(poll)


if __name__ == "__main__":
    print("[CWD]", os.getcwd())
    print("[STATE pending_orders.json]", os.path.abspath("data/runtime/pending_orders.json"))
    print("[STATE trailing_state.json]", os.path.abspath("data/runtime/trailing_state.json"))
    main()
