#!/usr/bin/env python3
"""Offline rETH burn win-probability model and expected-value regime grid.

Reads a retained ``oasis.reth-burn-panel.v1`` panel, fits the hierarchical class-share model in
``oasis_agent.fastpath.burn_win_model``, and evaluates ``decide_with_win_model`` over a grid of
baseFee values and burn sizes for a resting inventory that mirrors the observed inventory
competitor (1.077 rETH + 1 wei dust, 0.652 ETH). Writes an ``oasis.reth-burn-win-model.v1``
report with a ``report_sha256`` over every other key.

Grid inputs are research assumptions, not observed quotes: the DEX rate is
``protocol_rate * (10_000 - spread_bps) / 10_000``. Gas comes from the panel's receipt
calibration when it has enough samples, otherwise from the forensic calibration.

Zero network, zero keys, zero signing. Output carries ``execution_eligible: false`` and
``release_permitted: false``.
"""

import argparse
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final

from oasis_agent.fastpath.burn_competition import calibrate_gas_profile_from_panel, load_burn_panel
from oasis_agent.fastpath.burn_win_model import (
    decide_with_win_model,
    ev_decision_to_dict,
    fit_win_model,
    win_model_table,
)
from oasis_agent.fastpath.inventory_regime import (
    BPS_SCALE,
    MAX_MINIPOOL_COUNT,
    InventoryRiskPolicy,
    InventoryState,
    RethBurnOpportunity,
    calibrated_reth_gas_profile,
)
from oasis_agent.models.common import canonical_json, sha256_hex

WIN_MODEL_SCHEMA: Final[str] = "oasis.reth-burn-win-model.v1"
DEFAULT_BASE_FEES_GWEI: Final[str] = "0.05,0.1,0.2,0.3,0.45,0.6"
DEFAULT_SIZES_RETH: Final[str] = "0.0066,0.05,0.25,20.37"
DEFAULT_PROTOCOL_RATE_WAD: Final[int] = 1_178_000_000_000_000_000
DEFAULT_MAX_INVENTORY_ETH_WEI: Final[int] = 5 * 10**18
COMPETITOR_RETH_WEI: Final[int] = 1_077_000_000_000_000_001
COMPETITOR_ETH_WEI: Final[int] = 652_000_000_000_000_000
_DECIMAL_RE: Final[re.Pattern[str]] = re.compile(r"(0|[1-9][0-9]*)(?:\.([0-9]+))?")


def parse_decimal_units(text: str, decimals: int, name: str) -> int:
    """Parse a non-negative decimal string exactly into integer base units (no floats)."""
    match = _DECIMAL_RE.fullmatch(text.strip())
    if match is None:
        raise ValueError(f"{name} must be a non-negative decimal, got {text!r}")
    whole, frac = match.group(1), match.group(2) or ""
    if len(frac) > decimals:
        raise ValueError(f"{name} has more than {decimals} decimal places: {text!r}")
    scale: int = pow(10, decimals)
    return int(whole) * scale + int(frac.ljust(decimals, "0") or "0")


def _parse_list(text: str, decimals: int, name: str) -> list[int]:
    items = [item for item in text.split(",") if item.strip()]
    if not items:
        raise ValueError(f"{name} must list at least one value")
    return [parse_decimal_units(item, decimals, name) for item in items]


def build_win_model_output(args: argparse.Namespace) -> dict[str, Any]:
    """Load the panel, fit the model, evaluate the grid, and return the hashed document."""
    base_fees = _parse_list(args.base_fees_gwei, 9, "--base-fees-gwei")
    sizes = _parse_list(args.sizes_reth, 18, "--sizes-reth")
    eth_price_micros = parse_decimal_units(args.eth_price_usd, 6, "--eth-price-usd")
    revert_cost_wei = parse_decimal_units(args.revert_cost_wei, 0, "--revert-cost-wei")
    if not 0 <= args.spread_bps < BPS_SCALE:
        raise ValueError("--spread-bps must be in 0..9999")
    if not 0 <= args.minipool_count <= MAX_MINIPOOL_COUNT:
        raise ValueError(f"--minipool-count must be in 0..{MAX_MINIPOOL_COUNT}")

    panel = load_burn_panel(args.panel)
    model = fit_win_model(panel)
    calibrated = calibrate_gas_profile_from_panel(panel, args.minipool_count)
    gas_profile = calibrated or calibrated_reth_gas_profile(args.minipool_count)
    protocol_rate = args.protocol_rate_wad
    dex_rate = protocol_rate * (BPS_SCALE - args.spread_bps) // BPS_SCALE
    policy = InventoryRiskPolicy(max_inventory_eth_wei=DEFAULT_MAX_INVENTORY_ETH_WEI)
    state = InventoryState(reth_balance_wei=COMPETITOR_RETH_WEI, eth_balance_wei=COMPETITOR_ETH_WEI)

    decisions: list[dict[str, Any]] = []
    for size_wei in sizes:
        for base_fee_wei in base_fees:
            opp = RethBurnOpportunity(
                chain_id=1,
                block_number=panel.to_block,
                base_fee_wei=base_fee_wei,
                minipool_count=args.minipool_count,
                reth_burn_amount_wei=size_wei,
                protocol_exchange_rate_wad=protocol_rate,
                secondary_dex_rate_wad=dex_rate,
                eth_price_usd_micros=eth_price_micros,
            )
            decision = decide_with_win_model(
                opp, state, policy, model, gas_profile=gas_profile, revert_cost_wei=revert_cost_wei
            )
            decisions.append(
                {"size_reth_wei": str(size_wei), "base_fee_wei": str(base_fee_wei)}
                | ev_decision_to_dict(decision)
            )

    body: dict[str, Any] = {
        "schema": WIN_MODEL_SCHEMA,
        "panel_sha256": panel.panel_sha256,
        "model": {
            "prior_wins_ppm": model.prior_wins_ppm,
            "prior_strength": model.prior_strength,
            "min_trials": model.min_trials,
            "burns_used": model.burns_used,
            "burns_missing_base_fee": model.burns_missing_base_fee,
            "bounds_method": "wilson_95_outward_rounded",
        },
        "inputs": {
            "protocol_rate_wad": str(protocol_rate),
            "dex_rate_wad": str(dex_rate),
            "spread_bps": args.spread_bps,
            "minipool_count": args.minipool_count,
            "gas_profile_source": "panel_receipts" if calibrated else "forensic_default",
            "atomic_gas": gas_profile.atomic_gas,
            "inventory_gas": gas_profile.inventory_gas,
            "eth_price_usd_micros": eth_price_micros,
            "revert_cost_wei": str(revert_cost_wei),
            "max_inventory_eth_wei": str(policy.max_inventory_eth_wei),
            "inventory_reth_wei": str(state.reth_balance_wei),
            "inventory_eth_wei": str(state.eth_balance_wei),
            "use_lower_bound": True,
        },
        "table": win_model_table(model),
        "decisions": decisions,
        "execution_eligible": False,
        "release_permitted": False,
    }
    body["report_sha256"] = sha256_hex(canonical_json(body))
    return body


def _write_new(path: Path, payload: bytes) -> None:
    if path.is_symlink():
        raise ValueError(f"refusing symlink output path: {path}")
    if path.exists():
        raise ValueError(f"refusing to overwrite existing output: {path}")
    with path.open("xb") as handle:
        handle.write(payload)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--panel", type=Path, required=True, help="panel.json to model")
    parser.add_argument("--out", type=Path, required=True, help="new report path (no overwrite)")
    parser.add_argument("--base-fees-gwei", default=DEFAULT_BASE_FEES_GWEI)
    parser.add_argument("--sizes-reth", default=DEFAULT_SIZES_RETH)
    parser.add_argument("--eth-price-usd", default="3000")
    parser.add_argument("--protocol-rate-wad", type=int, default=DEFAULT_PROTOCOL_RATE_WAD)
    parser.add_argument("--spread-bps", type=int, default=40)
    parser.add_argument("--minipool-count", type=int, default=1)
    parser.add_argument("--revert-cost-wei", default="0")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    out_path: Path = args.out
    try:
        if out_path.is_symlink() or out_path.exists():
            raise ValueError(f"refusing to overwrite existing or symlink output: {out_path}")
        output = build_win_model_output(args)
        _write_new(out_path, canonical_json(output))
    except (OSError, TypeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"panel_sha256={output['panel_sha256']}")
    print(f"report_sha256={output['report_sha256']}")
    for row in output["decisions"]:
        print(
            f"size={row['size_reth_wei']} base_fee={row['base_fee_wei']} mode={row['mode']} "
            f"inv_ev={row['inventory_ev_wei']} atomic_ev={row['atomic_ev_wei']} "
            f"inv_p_used={row['inventory_win_used_ppm']} atomic_p={row['atomic_win_ppm']}"
        )
    print("execution_eligible=false release_permitted=false")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
