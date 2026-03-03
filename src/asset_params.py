# src/asset_params.py

"""
============================================================
 Asset Parameter Resolver

 Merges global strategy parameters from config.yaml with
 any per-asset overrides defined under asset_overrides.

 Used by:
   - main.py        → resolves params per incoming signal
   - exit_engine.py → resolves params per open position

 The resolved dict is a flat copy of strategy_cfg with any
 keys present in the asset's override block replacing the
 global values.  Assets with no override entry inherit all
 global params unchanged.
============================================================
"""

from __future__ import annotations

from typing import Any, Dict


def resolve_asset_params(
    symbol: str,
    strategy_cfg: Dict[str, Any],
    asset_overrides: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Return a flat dict of effective strategy parameters for the given symbol.

    Resolution order (later wins):
      1. Global strategy_cfg values (base layer)
      2. Asset-specific overrides from asset_overrides[symbol] (overlay)

    Args:
        symbol:          COPIER-side symbol string (e.g. "XAUUSD", "XTIUSD", "US500")
        strategy_cfg:    The full strategy section from config.yaml
        asset_overrides: The full asset_overrides section from config.yaml

    Returns:
        Flat dict ready for use by executor and exit engine helpers.
    """
    # Start with a shallow copy of global params
    effective: Dict[str, Any] = dict(strategy_cfg)

    # Normalise symbol to upper-case for consistent lookup
    sym_upper = str(symbol).upper().strip()

    # Apply asset-specific overrides if present
    overrides: Dict[str, Any] = (asset_overrides or {}).get(sym_upper, {}) or {}
    effective.update(overrides)

    return effective
