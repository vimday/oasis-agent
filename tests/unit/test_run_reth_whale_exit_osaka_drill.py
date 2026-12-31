"""Unit, ABI-parity, tamper-matrix & mocked-Web3 tests for run_reth_whale_exit_osaka_drill."""

import copy
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode
from eth_account.typed_transactions.typed_transaction import TypedTransaction
from eth_hash.auto import keccak
from hexbytes import HexBytes
from web3 import Web3
from web3.types import RPCEndpoint, RPCResponse

from oasis_agent.fastpath.pbs_bundle import (
    ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
    ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
    DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG,
    DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
    DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
    ETHEREUM_MAINNET_CHAIN_ID,
)
from oasis_agent.fastpath.reth_arbiter_pbs import (
    INVENTORY_RAW_FALLBACK_0D_CALLDATA_BYTES,
    encode_inventory_burn_raw_fallback_calldata,
)
from oasis_agent.fastpath.reth_wsteth_hop import ERC20_TRANSFER_TOPIC0
from oasis_agent.models.common import canonical_json, normalize_address, sha256_hex
from scripts import run_reth_whale_exit_osaka_drill as drill_mod
from scripts.run_pbs_bundle_fork_drill import (
    EKUBO_CORE_ADDRESS,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_WSTETH_POOL_ID,
    ROCKET_TOKEN_RETH_ADDRESS,
    TOKENS_BURNED_TOPIC0,
    UNIV3_100_POOL_ADDRESS,
    UNIV3_SWAP_TOPIC0,
    UNIV4_ETH_RETH_POOL_ID,
    UNIV4_POOL_MANAGER_ADDRESS,
    UNIV4_SWAP_TOPIC0,
    UNIV4_WSTETH_RETH_POOL_ID,
    WETH_ADDRESS,
    WSTETH_ADDRESS,
)
from scripts.run_reth_dynamic_pbs_drill import (
    NON_DEX_RETH_DONOR_CANDIDATES,
    encode_atomic_ekubo_packed_calldata,
    encode_atomic_wsteth_two_hop_packed_calldata,
)
from scripts.run_reth_whale_exit_osaka_drill import (
    DEFAULT_BASE_FEES_WEI,
    DEFAULT_EKUBO_POOL_CONFIG_HEX,
    DEFAULT_FULL_INVENTORY_CAP_RETH_WEI,
    DEFAULT_LIGHT_INVENTORY_CAP_RETH_WEI,
    DEFAULT_SQRT_RATIO_LIMIT_HEX,
    DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96,
    DEFAULT_WHALE_DEPOSIT_ETH_WEI,
    DRILL_SCHEMA,
    STRATEGY_ATOMIC_EKUBO_SINGLE,
    STRATEGY_ATOMIC_TRI_SPLIT,
    STRATEGY_ATOMIC_WSTETH_TWO_HOP,
    STRATEGY_INVENTORY_FULL_WHALE,
    STRATEGY_INVENTORY_LIGHT,
    STRATEGY_NAMES,
    WAD,
    WINNER_NONE_PROFITABLE,
    AtomicVenueQuote,
    build_arg_parser,
    compute_inventory_replacement_metrics,
    compute_multi_base_fee_comparison,
    format_base_fee_gwei,
    format_fixed_decimal,
    main,
    optimize_single_venue_exact_out,
    parse_tri_split_shares_bps,
    render_whale_exit_osaka_drill_markdown,
    run_reth_whale_exit_osaka_drill,
    run_whale_exit_osaka_drill_on_w3,
    validate_whale_drill_params,
    verify_whale_exit_osaka_drill_report,
    waterfill_convex_curves,
    write_exclusive_canonical_json,
    write_exclusive_markdown,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ARTIFACTS_DIR = _REPO_ROOT / "contracts" / "out"
_EXCHANGE_RATE_WAD = 1_178_845_000_000_000_000
_FORK_TIMESTAMP = 1_767_000_000

# Canonical selectors for mocked Web3 EVM routing.
_SEL_BALANCE_OF = keccak(b"balanceOf(address)")[:4]
_SEL_TRANSFER = keccak(b"transfer(address,uint256)")[:4]
_SEL_GET_EXCHANGE_RATE = keccak(b"getExchangeRate()")[:4]
_SEL_GET_ETH_VALUE = keccak(b"getEthValue(uint256)")[:4]
_SEL_GET_TOTAL_COLLATERAL = keccak(b"getTotalCollateral()")[:4]
_SEL_MAX_BRIBE_WEI = keccak(b"maxBribeWei()")[:4]
_SEL_MIN_DUST_SENTINEL = keccak(b"minDustSentinelWei()")[:4]
_SEL_ENFORCE_ALLOWLIST = keccak(b"enforceMinipoolAllowlist()")[:4]
_SEL_EXEC_EKUBO = keccak(
    b"executeAtomicBurnEkubo((uint64,bytes32,uint96,int128,uint32,uint256,uint256,uint256,address[]))"
)[:4]
_SEL_EXEC_EKUBO_PACKED = keccak(b"executeAtomicBurnEkuboPacked(bytes32,uint256,uint256)")[:4]
_SEL_EXEC_UNIV4 = keccak(
    b"executeAtomicBurnUniV4((uint64,(address,address,uint24,int24,address),int256,uint160,uint256,uint256,uint256,address[]))"
)[:4]
_SEL_EXEC_EKUBO_V4_SPLIT = keccak(
    b"executeAtomicBurnEkuboUniV4Split((uint64,bytes32,uint96,int128,uint32,(address,address,uint24,int24,address),int256,uint160,uint256,uint256,uint256,address[]))"
)[:4]
_SEL_EXEC_V4_V3_SPLIT = keccak(
    b"executeAtomicBurnUniV4UniV3Split((uint64,(address,address,uint24,int24,address),int256,uint160,address,uint128,uint160,uint256,uint256,uint256,uint256,address[]))"
)[:4]
_SEL_EXEC_TRI_SPLIT = keccak(
    b"executeAtomicBurnTriSplit((uint64,bytes32,uint96,int128,uint32,(address,address,uint24,int24,address),int256,uint160,address,uint128,uint160,uint256,uint256,uint256,uint256,address[]))"
)[:4]
_SEL_EXEC_TWOHOP = keccak(
    b"executeAtomicBurnWstethTwoHop((uint64,bytes32,uint96,uint32,(address,address,uint24,int24,address),uint128,uint160,uint256,uint256,uint256,uint256,address[]))"
)[:4]
_SEL_EXEC_TWOHOP_PACKED = keccak(
    b"executeAtomicBurnWstethTwoHopPacked(bytes32,uint256,uint256,uint256,uint256)"
)[:4]
_SEL_INSUFFICIENT_BURN_PROCEEDS = keccak(b"InsufficientBurnProceeds(uint256,uint256)")[:4]


def _reseal_report(report: dict[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    out = dict(body)
    out["report_sha256"] = sha256_hex(canonical_json(body))
    return out


def _abi_function_selector(item: Mapping[str, Any]) -> bytes:
    def _type_str(inp: Mapping[str, Any]) -> str:
        t = str(inp["type"])
        if t.startswith("tuple"):
            suffix = t[len("tuple") :]
            inner = ",".join(_type_str(c) for c in inp["components"])
            return f"({inner}){suffix}"
        return t

    sig = f"{item['name']}({','.join(_type_str(i) for i in item.get('inputs', ()))})"
    return keccak(sig.encode("ascii"))[:4]


# ---------------------------------------------------------------------------
# 1. CLI Argument Parsing & Validation Tests
# ---------------------------------------------------------------------------


def test_cli_arg_parser_defaults_and_overrides() -> None:
    parser = build_arg_parser()
    defaults = parser.parse_args(["--out", "reports/whale_osaka.json"])
    assert defaults.anvil_backend == "local"
    assert defaults.hardfork == "osaka"
    assert defaults.fork_url == "https://eth.drpc.org"
    assert defaults.fork_block == 26_715_160
    assert defaults.whale_deposit_eth_wei == DEFAULT_WHALE_DEPOSIT_ETH_WEI
    assert defaults.light_inventory_cap_reth_wei == DEFAULT_LIGHT_INVENTORY_CAP_RETH_WEI
    assert defaults.full_inventory_cap_reth_wei == DEFAULT_FULL_INVENTORY_CAP_RETH_WEI
    assert defaults.inventory_sentinel_wei == 1
    assert defaults.inventory_refill_cost_bps == 5
    assert defaults.bribe_wei == 100_000_000_000_000
    assert defaults.bribe_share_bps == 9_000
    assert defaults.execution_base_fee_wei == 200_000_000
    assert defaults.base_fees_gwei == "0.05,0.2,0.5,1.0,2.0"
    assert defaults.tri_split_shares_bps is None
    assert defaults.sizing_grid_steps == 20
    assert defaults.no_access_list is False
    assert defaults.out == Path("reports/whale_osaka.json")
    assert defaults.markdown_out is None

    custom = parser.parse_args(
        [
            "--anvil-backend",
            "docker",
            "--hardfork",
            "prague",
            "--fork-url",
            "https://ethereum-rpc.publicnode.com",
            "--fork-block",
            "26701700",
            "--whale-deposit-eth-wei",
            "24000000000000000000",
            "--light-inventory-cap-reth-wei",
            "1500000000000000000",
            "--full-inventory-cap-reth-wei",
            "22000000000000000000",
            "--inventory-refill-cost-bps",
            "10",
            "--tri-split-shares-bps",
            "1500,2500,6000",
            "--sizing-grid-steps",
            "16",
            "--no-access-list",
            "--out",
            "out.json",
            "--markdown-out",
            "out.md",
        ]
    )
    assert custom.anvil_backend == "docker"
    assert custom.hardfork == "prague"
    assert custom.fork_block == 26_701_700
    assert custom.tri_split_shares_bps == "1500,2500,6000"
    assert custom.no_access_list is True
    assert custom.markdown_out == Path("out.md")


def test_parse_tri_split_shares_bps_valid_and_rejections() -> None:
    assert parse_tri_split_shares_bps(None) is None
    assert parse_tri_split_shares_bps("1500,2500,6000") == (1500, 2500, 6000)
    assert parse_tri_split_shares_bps("4000,6000,0") == (4000, 6000, 0)
    assert parse_tri_split_shares_bps("0,4000,6000") == (0, 4000, 6000)
    assert parse_tri_split_shares_bps("10000,0,0") == (10000, 0, 0)

    for bad in (
        "",
        "5000,5000",
        "1000,2000,3000",
        "5000,5000,1",
        "5000,0,5000",  # univ3 > 0 with univ4 == 0 unsupported on contract
        "-100,5100,5000",
        "abc,5000,5000",
    ):
        with pytest.raises(ValueError):
            parse_tri_split_shares_bps(bad)


def test_validate_whale_drill_params_rejections() -> None:
    base_kwargs: dict[str, Any] = {
        "anvil_backend": "local",
        "hardfork": "osaka",
        "fork_url": "https://eth.drpc.org",
        "fork_block": 26_715_160,
        "whale_deposit_eth_wei": DEFAULT_WHALE_DEPOSIT_ETH_WEI,
        "light_inventory_cap_reth_wei": DEFAULT_LIGHT_INVENTORY_CAP_RETH_WEI,
        "full_inventory_cap_reth_wei": DEFAULT_FULL_INVENTORY_CAP_RETH_WEI,
        "inventory_sentinel_wei": 1,
        "inventory_refill_cost_bps": 5,
        "bribe_wei": 100_000_000_000_000,
        "bribe_share_bps": 9_000,
        "execution_base_fee_wei": 200_000_000,
        "base_fees_gwei": "0.05,0.2,0.5,1.0,2.0",
    }
    ok = validate_whale_drill_params(**base_kwargs)
    assert ok["base_fees_wei"] == DEFAULT_BASE_FEES_WEI

    with pytest.raises(ValueError, match="anvil_backend"):
        validate_whale_drill_params(**{**base_kwargs, "anvil_backend": "remote"})
    with pytest.raises(ValueError, match="hardfork"):
        validate_whale_drill_params(**{**base_kwargs, "hardfork": "shanghai"})
    with pytest.raises(ValueError, match="https"):
        validate_whale_drill_params(**{**base_kwargs, "fork_url": "http://example.com"})
    with pytest.raises(ValueError, match="userinfo"):
        validate_whale_drill_params(**{**base_kwargs, "fork_url": "https://operator@eth.drpc.org"})
    with pytest.raises(ValueError, match="whale_deposit_eth_wei"):
        validate_whale_drill_params(**{**base_kwargs, "whale_deposit_eth_wei": 0})
    with pytest.raises(ValueError, match="full_inventory_cap_reth_wei"):
        validate_whale_drill_params(
            **{
                **base_kwargs,
                "light_inventory_cap_reth_wei": 5 * WAD,
                "full_inventory_cap_reth_wei": 2 * WAD,
            }
        )
    with pytest.raises(ValueError, match="sizing_grid_steps"):
        validate_whale_drill_params(**{**base_kwargs, "sizing_grid_steps": 2})
    with pytest.raises(ValueError, match="univ3_pool"):
        validate_whale_drill_params(
            **{**base_kwargs, "univ3_pool": "0x0000000000000000000000000000000000000000"}
        )
    with pytest.raises(TypeError, match="strict int"):
        validate_whale_drill_params(**{**base_kwargs, "bribe_wei": True})


# ---------------------------------------------------------------------------
# 2. Compiled Contract ABI & Selector Parity Tests
# ---------------------------------------------------------------------------


def test_compiled_executor_abi_and_selector_parity() -> None:
    atomic_path = (
        _ARTIFACTS_DIR / "OasisAtomicRethBurnExecutor.sol" / "OasisAtomicRethBurnExecutor.json"
    )
    inv_path = _ARTIFACTS_DIR / "OasisInventoryBurnExecutor.sol" / "OasisInventoryBurnExecutor.json"
    assert atomic_path.is_file(), f"missing compiled artifact: {atomic_path}"
    assert inv_path.is_file(), f"missing compiled artifact: {inv_path}"

    atomic_json = json.loads(atomic_path.read_text(encoding="utf-8"))
    inv_json = json.loads(inv_path.read_text(encoding="utf-8"))
    atomic_abi: list[dict[str, Any]] = atomic_json["abi"]
    inv_abi: list[dict[str, Any]] = inv_json["abi"]

    atomic_selectors = {
        item["name"]: _abi_function_selector(item)
        for item in atomic_abi
        if item.get("type") == "function"
    }
    required_atomic_fns = (
        "executeAtomicBurnEkubo",
        "executeAtomicBurnEkuboPacked",
        "executeAtomicBurnUniV4",
        "executeAtomicBurnEkuboUniV4Split",
        "executeAtomicBurnUniV4UniV3Split",
        "executeAtomicBurnTriSplit",
        "executeAtomicBurnWstethTwoHop",
        "executeAtomicBurnWstethTwoHopPacked",
        "setApprovedUniV3Pool",
        "setApprovedEkuboTwoHopPool",
        "setApprovedUniV4Pool",
        "setOperator",
        "setMaxBribeWei",
        "locked_6416899205",
        "unlockCallback",
        "uniswapV3SwapCallback",
    )
    for fn_name in required_atomic_fns:
        assert fn_name in atomic_selectors, f"missing function {fn_name} in atomic ABI"

    assert atomic_selectors["executeAtomicBurnEkubo"] == _SEL_EXEC_EKUBO
    assert atomic_selectors["executeAtomicBurnEkuboPacked"] == _SEL_EXEC_EKUBO_PACKED
    assert atomic_selectors["executeAtomicBurnUniV4"] == _SEL_EXEC_UNIV4
    assert atomic_selectors["executeAtomicBurnEkuboUniV4Split"] == _SEL_EXEC_EKUBO_V4_SPLIT
    assert atomic_selectors["executeAtomicBurnUniV4UniV3Split"] == _SEL_EXEC_V4_V3_SPLIT
    assert atomic_selectors["executeAtomicBurnTriSplit"] == _SEL_EXEC_TRI_SPLIT
    assert atomic_selectors["executeAtomicBurnWstethTwoHop"] == _SEL_EXEC_TWOHOP
    assert atomic_selectors["executeAtomicBurnWstethTwoHopPacked"] == _SEL_EXEC_TWOHOP_PACKED

    ekubo_packed_hex = encode_atomic_ekubo_packed_calldata(
        pool_config=DEFAULT_EKUBO_POOL_CONFIG_HEX,
        abs_swap_amount_wei=5 * WAD,
        sqrt_ratio_limit=int(DEFAULT_SQRT_RATIO_LIMIT_HEX, 16),
        bribe_wei=100_000_000_000_000,
        min_reth_out_wei=5 * WAD,
        deadline=_FORK_TIMESTAMP + 600,
        min_net_eth_after_bribe_wei=1,
        skip_ahead=0,
        minipools=(),
    )
    ekubo_packed_bytes = bytes.fromhex(ekubo_packed_hex.removeprefix("0x"))
    assert len(ekubo_packed_bytes) == ATOMIC_EKUBO_PACKED_CALLDATA_BYTES == 100
    assert ekubo_packed_bytes[:4] == atomic_selectors["executeAtomicBurnEkuboPacked"]

    twohop_packed_hex = encode_atomic_wsteth_two_hop_packed_calldata(
        ekubo_pool_config=DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG,
        intermediate_token=WSTETH_ADDRESS,
        univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
        univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
        ekubo_skip_ahead=0,
        reth_out_wei=5 * WAD,
        ekubo_sqrt_ratio_limit=int(DEFAULT_SQRT_RATIO_LIMIT_HEX, 16),
        bribe_wei=100_000_000_000_000,
        max_eth_owed_wei=7 * WAD,
        min_reth_out_wei=5 * WAD,
        deadline=_FORK_TIMESTAMP + 600,
        univ4_sqrt_price_limit_x96=int(DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96),
        min_net_eth_after_bribe_wei=1,
        minipools=(),
        reth_address=ROCKET_TOKEN_RETH_ADDRESS,
    )
    twohop_packed_bytes = bytes.fromhex(twohop_packed_hex.removeprefix("0x"))
    assert len(twohop_packed_bytes) == ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES == 164
    assert twohop_packed_bytes[:4] == atomic_selectors["executeAtomicBurnWstethTwoHopPacked"]

    # Inventory executor ABI parity (fallback + governance fns + 33B raw_fallback payload).
    assert any(item.get("type") == "fallback" for item in inv_abi)
    inv_fns = {item["name"] for item in inv_abi if item.get("type") == "function"}
    for req_inv_fn in (
        "executeInventoryBurn",
        "executeInventoryBurnExact",
        "setOperator",
        "minDustSentinelWei",
        "setMinDustSentinelWei",
        "maxBribeWei",
        "setMaxBribeWei",
    ):
        assert req_inv_fn in inv_fns

    inv_raw_hex = encode_inventory_burn_raw_fallback_calldata(
        reth_burn_wei=DEFAULT_LIGHT_INVENTORY_CAP_RETH_WEI,
        min_eth_out_wei=1_400_000_000_000_000_000,
        bribe_wei=100_000_000_000_000,
        deadline=_FORK_TIMESTAMP + 600,
        minipools=(),
    )
    inv_raw_bytes = bytes.fromhex(inv_raw_hex.removeprefix("0x"))
    assert len(inv_raw_bytes) == INVENTORY_RAW_FALLBACK_0D_CALLDATA_BYTES == 33
    assert inv_raw_bytes[0] == 0x00


# ---------------------------------------------------------------------------
# 3. Pure-Integer Sizing, Water-Filling, Replacement-Cost & Comparison Math
# ---------------------------------------------------------------------------


def test_single_venue_optimizer_finds_concave_peak_and_respects_liquidity_cliff() -> None:
    max_q = 20 * WAD

    # Concave spread peaking exactly at q = 10 rETH: spread(q) = 0.02*q - 0.001*q^2.
    def _concave_quote(q: int) -> AtomicVenueQuote:
        if q > 15 * WAD:
            return AtomicVenueQuote(
                feasible=False,
                positive_spread=False,
                reth_out_wei=q,
                eth_in_wei=0,
                eth_redeemed_wei=0,
                gross_spread_wei=0,
                revert_reason="LiquidityExhausted",
            )
        redeemed = (q * _EXCHANGE_RATE_WAD) // WAD
        spread = (q * 200) // 10_000 - (q * q * 10) // (10_000 * WAD)
        return AtomicVenueQuote(
            feasible=True,
            positive_spread=spread > 0,
            reth_out_wei=q,
            eth_in_wei=redeemed - spread,
            eth_redeemed_wei=redeemed,
            gross_spread_wei=spread,
        )

    best, _ = optimize_single_venue_exact_out(_concave_quote, max_reth_wei=max_q, grid_steps=20)
    assert best.feasible is True
    assert best.positive_spread is True
    assert abs(best.reth_out_wei - 10 * WAD) <= WAD // 200


def test_waterfill_convex_curves_and_zero_liquidity_fallback() -> None:
    step = WAD
    marginal_val = 1_180_000_000_000_000_000
    # Ekubo cheap for 2 steps, UniV4 cheap for 3 steps, UniV3 cheap for 5 steps.
    ek = {
        k: sum(1_165_000_000_000_000_000 + i * 8_000_000_000_000_000 for i in range(k))
        for k in range(1, 11)
    }
    v4 = {
        k: sum(1_167_000_000_000_000_000 + i * 5_000_000_000_000_000 for i in range(k))
        for k in range(1, 11)
    }
    v3 = {
        k: sum(1_168_000_000_000_000_000 + i * 2_500_000_000_000_000 for i in range(k))
        for k in range(1, 11)
    }

    k_ek, k_v4, k_v3 = waterfill_convex_curves(
        ekubo_costs=ek,
        univ4_costs=v4,
        univ3_costs=v3,
        step_wei=step,
        max_steps=12,
        marginal_eth_value_per_step_wei=marginal_val,
    )
    assert k_ek == 2
    assert k_v4 == 3
    assert k_v3 == 5

    # When UniV3 has zero liquidity, water-filling cleanly drops UniV3 to 0.
    k_ek2, k_v42, k_v32 = waterfill_convex_curves(
        ekubo_costs=ek,
        univ4_costs=v4,
        univ3_costs={},
        step_wei=step,
        max_steps=12,
        marginal_eth_value_per_step_wei=marginal_val,
    )
    assert k_ek2 == 2
    assert k_v42 == 3
    assert k_v32 == 0


def test_pure_integer_replacement_cost_and_multi_base_fee_comparison() -> None:
    inv_m = compute_inventory_replacement_metrics(
        eth_redeemed_wei=24_000_000_000_000_000_000,
        best_atomic_replacement_eth_cost_wei=23_800_000_000_000_000_000,
        refill_cost_bps=5,
        gas_cost_wei=30_000_000_000_000,
    )
    # 5 bps of 23.8 ETH = 0.0119 ETH exactly.
    assert inv_m["refill_surcharge_wei"] == 11_900_000_000_000_000
    assert inv_m["raw_net_profit_wei"] == 24_000_000_000_000_000_000 - 30_000_000_000_000
    assert inv_m["replacement_gross_spread_wei"] == 200_000_000_000_000_000
    assert (
        inv_m["replacement_adjusted_net_profit_0bps_wei"]
        == 200_000_000_000_000_000 - 30_000_000_000_000
    )
    assert (
        inv_m["replacement_adjusted_net_profit_wei"]
        == 200_000_000_000_000_000 - 11_900_000_000_000_000 - 30_000_000_000_000
    )

    # Multi-baseFee comparison including none_profitable check at extreme base fee.
    mock_strats: dict[str, dict[str, Any]] = {
        STRATEGY_ATOMIC_EKUBO_SINGLE: {
            "executed_on_fork": True,
            "status": 1,
            "gas_used": 192_718,
            "gross_profit_wei": str(80_000_000_000_000_000),
            "capital_deployed_reth_wei": "0",
        },
        STRATEGY_ATOMIC_WSTETH_TWO_HOP: {
            "executed_on_fork": True,
            "status": 1,
            "gas_used": 264_322,
            "gross_profit_wei": str(95_000_000_000_000_000),
            "capital_deployed_reth_wei": "0",
        },
        STRATEGY_ATOMIC_TRI_SPLIT: {
            "executed_on_fork": True,
            "status": 1,
            "gas_used": 380_000,
            "gross_profit_wei": str(175_000_000_000_000_000),
            "capital_deployed_reth_wei": "0",
        },
        STRATEGY_INVENTORY_LIGHT: {
            "executed_on_fork": True,
            "status": 1,
            "gas_used": 147_104,
            "eth_redeemed_wei": str(1_450_000_000_000_000_000),
            "best_atomic_replacement_eth_cost_wei": str(1_430_000_000_000_000_000),
            "capital_deployed_reth_wei": str(DEFAULT_LIGHT_INVENTORY_CAP_RETH_WEI),
        },
        STRATEGY_INVENTORY_FULL_WHALE: {
            "executed_on_fork": True,
            "status": 1,
            "gas_used": 147_104,
            "eth_redeemed_wei": str(24_000_000_000_000_000_000),
            "best_atomic_replacement_eth_cost_wei": str(23_825_000_000_000_000_000),
            "capital_deployed_reth_wei": str(20 * WAD),
        },
    }
    rows = compute_multi_base_fee_comparison(
        strategies=mock_strats,
        base_fees_wei=(
            *DEFAULT_BASE_FEES_WEI,
            1_000_000_000_000_000,
        ),  # 1e6 Gwei -> none_profitable
        bribe_share_bps=9_000,
        inventory_refill_cost_bps=5,
    )
    assert len(rows) == 6
    for row in rows[:5]:
        assert row["winner_strategy"] == STRATEGY_ATOMIC_TRI_SPLIT
        assert row["winner_atomic_strategy"] == STRATEGY_ATOMIC_TRI_SPLIT
        assert int(row["tri_split_vs_ekubo_single_net_delta_wei"]) > 0
        assert int(row["wsteth_two_hop_vs_ekubo_single_net_delta_wei"]) > 0
        assert int(row["tri_split_vs_inventory_light_net_delta_wei"]) > 0
        # 5 bps refill surcharge on 23.825 ETH (~0.0119 ETH) exceeds inventory gas savings!
        assert int(row["tri_split_vs_inventory_full_net_delta_wei"]) > 0
        tri_net = int(row["strategies"][STRATEGY_ATOMIC_TRI_SPLIT]["net_profit_wei"])
        assert (
            int(row["strategies"][STRATEGY_ATOMIC_TRI_SPLIT]["policy_max_bribe_wei"])
            == (tri_net * 9_000) // 10_000
        )

    assert rows[5]["winner_strategy"] == WINNER_NONE_PROFITABLE
    assert rows[5]["winner_atomic_strategy"] == WINNER_NONE_PROFITABLE
    assert rows[5]["winner_net_profit_wei"] == "0"

    assert format_fixed_decimal(-123_456_000_000_000_000, decimals=18, frac_digits=6) == "-0.123456"
    assert format_base_fee_gwei(50_000_000) == "0.05"
    assert format_base_fee_gwei(1_000_000_000) == "1.0"


# ---------------------------------------------------------------------------
# 4. Symlink-Safe Exclusive Output Tests
# ---------------------------------------------------------------------------


def test_exclusive_writes_refuse_overwrites_and_symlinks(tmp_path: Path) -> None:
    out_json = tmp_path / "drill.json"
    write_exclusive_canonical_json(out_json, {"ok": True})
    assert out_json.is_file()
    with pytest.raises(FileExistsError):
        write_exclusive_canonical_json(out_json, {"ok": False})

    sym_dir = tmp_path / "symdir"
    real_dir = tmp_path / "realdir"
    real_dir.mkdir()
    sym_dir.symlink_to(real_dir)
    with pytest.raises(ValueError, match="symlink"):
        write_exclusive_canonical_json(sym_dir / "nested.json", {"ok": True})

    out_md = tmp_path / "drill.md"
    write_exclusive_markdown(out_md, "# ok\n")
    with pytest.raises(FileExistsError):
        write_exclusive_markdown(out_md, "# dup\n")

    # run_reth_whale_exit_osaka_drill fails fast BEFORE Anvil when --out == --markdown-out.
    same = tmp_path / "same.json"
    with pytest.raises(ValueError, match="--markdown-out must differ"):
        run_reth_whale_exit_osaka_drill(out_path=same, markdown_out_path=same)


# ---------------------------------------------------------------------------
# 5. Deterministic Mocked Loopback Osaka Anvil Web3 Harness
# ---------------------------------------------------------------------------


class _FakeWhaleOsakaProvider:
    """In-memory loopback Ethereum Mainnet Osaka fork simulator for 5-strategy E2E tests."""

    def __init__(
        self,
        *,
        univ3_enabled: bool = True,
        ekubo_enabled: bool = True,
        initial_reth_eth_wei: int = 200_000_000_000_000_000,
    ) -> None:
        self.endpoint_uri = "http://127.0.0.1:18545"
        self.univ3_enabled = univ3_enabled
        self.ekubo_enabled = ekubo_enabled
        self.revert_count = 0
        self.executed_txs: list[dict[str, Any]] = []

        self._block_number = 26_715_160
        self._timestamp = _FORK_TIMESTAMP
        self._base_fee_wei = 150_000_000
        self._next_base_fee_wei: int | None = None
        self._coinbase = "0x0000000000000000000000000000000000000001"
        self._impersonated: set[str] = set()
        self._next_deploy_idx = 1

        self._eth_balances: dict[str, int] = {
            normalize_address(ROCKET_TOKEN_RETH_ADDRESS): initial_reth_eth_wei,
        }
        self._reth_balances: dict[str, int] = {
            normalize_address(NON_DEX_RETH_DONOR_CANDIDATES[0]): 500 * WAD,
            normalize_address(EKUBO_CORE_ADDRESS): 100 * WAD,
            normalize_address(UNIV4_POOL_MANAGER_ADDRESS): 100 * WAD,
            normalize_address(UNIV3_100_POOL_ADDRESS): 100 * WAD,
        }
        self._weth_balances: dict[str, int] = {}
        self._wsteth_balances: dict[str, int] = {}
        self._nonces: dict[str, int] = {}
        self._code: dict[str, bytes] = {
            normalize_address(ROCKET_TOKEN_RETH_ADDRESS): b"\x60\x80reth",
            normalize_address(EKUBO_CORE_ADDRESS): b"\x60\x80ekubo",
            normalize_address(UNIV4_POOL_MANAGER_ADDRESS): b"\x60\x80univ4",
            normalize_address(UNIV3_100_POOL_ADDRESS): b"\x60\x80univ3",
            normalize_address(WETH_ADDRESS): b"\x60\x80weth",
            normalize_address(WSTETH_ADDRESS): b"\x60\x80wsteth",
        }
        self._atomic_executor: str | None = None
        self._inventory_executor: str | None = None
        self._inv_max_bribe = 50_000_000_000_000_000
        self._atomic_max_bribe = 50_000_000_000_000_000
        self._inv_sentinel = 1
        self._inv_enforce_allowlist = True
        self._receipts: dict[str, dict[str, Any]] = {}
        self._blocks: dict[int, dict[str, Any]] = {
            self._block_number: self._make_block_obj(self._block_number, self._base_fee_wei),
        }
        self._snapshots: dict[str, dict[str, Any]] = {}
        self._snap_seq = 0

    def _make_block_obj(self, number: int, base_fee: int) -> dict[str, Any]:
        block_hash = "0x" + keccak(f"block:{number}:{base_fee}".encode()).hex()
        return {
            "number": hex(number),
            "hash": block_hash,
            "parentHash": "0x" + keccak(f"parent:{number}".encode()).hex(),
            "timestamp": hex(self._timestamp),
            "baseFeePerGas": hex(base_fee),
            "gasLimit": hex(30_000_000),
            "gasUsed": hex(15_000_000),
            "transactions": [],
        }

    # Smooth convex venue pricing curves (pure integer, matching Wave 48 empirical structure):
    # - Ekubo: tightest initial spread (110 bps discount), steep quadratic slippage -> peaks ~5 rETH
    # - UniV4: moderate spread (95 bps discount), medium slippage -> carries ~5 rETH
    # - UniV3 0.01%: broad depth (85 bps discount), gentle slippage -> carries ~10 rETH
    # - wstETH two-hop: deep (105 bps discount), moderate slippage -> beats Ekubo at whale size
    def _venue_eth_cost(self, venue: str, q_reth: int) -> int | None:
        if q_reth <= 0:
            return 0
        redeemed = (q_reth * _EXCHANGE_RATE_WAD) // WAD
        if venue == "ekubo":
            if not self.ekubo_enabled or q_reth > 18 * WAD:
                return None
            discount = (q_reth * 110) // 10_000
            impact = (q_reth * q_reth * 11) // (10_000 * WAD)
            return redeemed - discount + impact
        if venue == "univ4":
            if q_reth > 16 * WAD:
                return None
            discount = (q_reth * 95) // 10_000
            impact = (q_reth * q_reth * 8) // (10_000 * WAD)
            return redeemed - discount + impact
        if venue == "univ3":
            if not self.univ3_enabled or q_reth > 25 * WAD:
                return None
            discount = (q_reth * 85) // 10_000
            impact = (q_reth * q_reth * 3) // (10_000 * WAD)
            return redeemed - discount + impact
        if venue == "twohop":
            if q_reth > 22 * WAD:
                return None
            discount = (q_reth * 105) // 10_000
            impact = (q_reth * q_reth * 5) // (10_000 * WAD)
            return redeemed - discount + impact
        return None

    def _encode_tokens_burned_log(self, burner: str, reth_amt: int, eth_amt: int) -> dict[str, Any]:
        burner_topic = "0x" + ("0" * 24) + normalize_address(burner)[2:]
        data = (
            "0x"
            + abi_encode(
                ["uint256", "uint256", "uint256"], [reth_amt, eth_amt, self._timestamp]
            ).hex()
        )
        return {
            "address": Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS),
            "topics": [TOKENS_BURNED_TOPIC0, burner_topic],
            "data": data,
            "logIndex": "0x0",
            "transactionIndex": "0x0",
            "blockNumber": hex(self._block_number),
        }

    def _encode_ekubo_swap_log(
        self, sender: str, pool_id_hex: str, delta0: int, delta1: int
    ) -> dict[str, Any]:
        # 84B packed log0: 20B sender + 32B pool_id + 16B int128 delta0 + 16B int128 delta1.
        sender_b = bytes.fromhex(normalize_address(sender)[2:])
        pool_b = bytes.fromhex(pool_id_hex[2:])
        d0_b = delta0.to_bytes(16, "big", signed=True)
        d1_b = delta1.to_bytes(16, "big", signed=True)
        return {
            "address": Web3.to_checksum_address(EKUBO_CORE_ADDRESS),
            "topics": [],
            "data": "0x" + (sender_b + pool_b + d0_b + d1_b).hex(),
            "logIndex": "0x1",
            "transactionIndex": "0x0",
            "blockNumber": hex(self._block_number),
        }

    def _encode_univ4_swap_log(
        self, pool_id_hex: str, sender: str, amount0: int, amount1: int
    ) -> dict[str, Any]:
        sender_topic = "0x" + ("0" * 24) + normalize_address(sender)[2:]
        data = (
            "0x"
            + abi_encode(
                ["int128", "int128", "uint160", "uint128", "int24", "uint24"],
                [amount0, amount1, 79_228_162_514_264_337_593_543_950_336, 10**20, 0, 100],
            ).hex()
        )
        return {
            "address": Web3.to_checksum_address(UNIV4_POOL_MANAGER_ADDRESS),
            "topics": [UNIV4_SWAP_TOPIC0, pool_id_hex, sender_topic],
            "data": data,
            "logIndex": "0x2",
            "transactionIndex": "0x0",
            "blockNumber": hex(self._block_number),
        }

    def _encode_univ3_swap_log(self, sender: str, amount0: int, amount1: int) -> dict[str, Any]:
        addr_topic = "0x" + ("0" * 24) + normalize_address(sender)[2:]
        data = (
            "0x"
            + abi_encode(
                ["int256", "int256", "uint160", "uint128", "int24"],
                [amount0, amount1, 79_228_162_514_264_337_593_543_950_336, 10**20, 0],
            ).hex()
        )
        return {
            "address": Web3.to_checksum_address(UNIV3_100_POOL_ADDRESS),
            "topics": [UNIV3_SWAP_TOPIC0, addr_topic, addr_topic],
            "data": data,
            "logIndex": "0x3",
            "transactionIndex": "0x0",
            "blockNumber": hex(self._block_number),
        }

    def _encode_erc20_transfer_log(
        self, token: str, src: str, dst: str, amount: int
    ) -> dict[str, Any]:
        src_t = "0x" + ("0" * 24) + normalize_address(src)[2:]
        dst_t = "0x" + ("0" * 24) + normalize_address(dst)[2:]
        data = "0x" + abi_encode(["uint256"], [amount]).hex()
        return {
            "address": Web3.to_checksum_address(token),
            "topics": [ERC20_TRANSFER_TOPIC0, src_t, dst_t],
            "data": data,
            "logIndex": "0x4",
            "transactionIndex": "0x0",
            "blockNumber": hex(self._block_number),
        }

    def _simulate_atomic_call(self, data_bytes: bytes) -> tuple[bool, dict[str, Any] | str]:
        sel = data_bytes[:4]
        payload = data_bytes[4:]
        reth_eth_avail = self._eth_balances.get(normalize_address(ROCKET_TOKEN_RETH_ADDRESS), 0)

        ek_q = 0
        v4_q = 0
        v3_q = 0
        th_q = 0
        bribe = 0
        min_net = 0
        gas_used = 200_000

        if sel == _SEL_EXEC_EKUBO:
            (tup,) = abi_decode(
                ["(uint64,bytes32,uint96,int128,uint32,uint256,uint256,uint256,address[])"],
                payload,
            )
            ek_q = -int(tup[3])
            bribe = int(tup[6])
            min_net = int(tup[7])
            gas_used = 205_000
        elif sel == _SEL_EXEC_EKUBO_PACKED:
            _cfg, word0, word1 = abi_decode(["bytes32", "uint256", "uint256"], payload)
            ek_q = int(word0) & ((1 << 96) - 1)
            bribe = int(word0) >> 192
            min_net = (int(word1) >> 160) & ((1 << 64) - 1)
            gas_used = 192_718
        elif sel == _SEL_EXEC_UNIV4:
            v4_sig = (
                "(uint64,(address,address,uint24,int24,address),"
                "int256,uint160,uint256,uint256,uint256,address[])"
            )
            (tup,) = abi_decode([v4_sig], payload)
            v4_q = int(tup[2])
            bribe = int(tup[5])
            min_net = int(tup[6])
            gas_used = 215_320
        elif sel == _SEL_EXEC_EKUBO_V4_SPLIT:
            ek_v4_sig = (
                "(uint64,bytes32,uint96,int128,uint32,"
                "(address,address,uint24,int24,address),"
                "int256,uint160,uint256,uint256,uint256,address[])"
            )
            (tup,) = abi_decode([ek_v4_sig], payload)
            ek_q = -int(tup[3])
            v4_q = int(tup[6])
            bribe = int(tup[9])
            min_net = int(tup[10])
            gas_used = 308_450
        elif sel == _SEL_EXEC_V4_V3_SPLIT:
            v4_v3_sig = (
                "(uint64,(address,address,uint24,int24,address),"
                "int256,uint160,address,uint128,uint160,uint256,uint256,uint256,uint256,address[])"
            )
            (tup,) = abi_decode([v4_v3_sig], payload)
            v4_q = int(tup[2])
            v3_q = int(tup[5])
            bribe = int(tup[9])
            min_net = int(tup[10])
            gas_used = 325_120
        elif sel == _SEL_EXEC_TRI_SPLIT:
            tri_sig = (
                "(uint64,bytes32,uint96,int128,uint32,"
                "(address,address,uint24,int24,address),"
                "int256,uint160,address,uint128,uint160,uint256,uint256,uint256,uint256,address[])"
            )
            (tup,) = abi_decode([tri_sig], payload)
            ek_q = -int(tup[3])
            v4_q = int(tup[6])
            v3_q = int(tup[9])
            bribe = int(tup[13])
            min_net = int(tup[14])
            gas_used = 382_400
        elif sel == _SEL_EXEC_TWOHOP:
            th_sig = (
                "(uint64,bytes32,uint96,uint32,"
                "(address,address,uint24,int24,address),"
                "uint128,uint160,uint256,uint256,uint256,uint256,address[])"
            )
            (tup,) = abi_decode([th_sig], payload)
            th_q = int(tup[5])
            bribe = int(tup[9])
            min_net = int(tup[10])
            gas_used = 271_555
        elif sel == _SEL_EXEC_TWOHOP_PACKED:
            _cfg, _w0, w1, _w2, w3 = abi_decode(
                ["bytes32", "uint256", "uint256", "uint256", "uint256"], payload
            )
            th_q = int(w1) & ((1 << 96) - 1)
            bribe = int(w1) >> 192
            min_net = int(w3) >> 160
            gas_used = 264_322
        else:
            return False, "0xdeadbeef"

        total_reth = ek_q + v4_q + v3_q + th_q
        if total_reth <= 0:
            return False, "0x1f2a2005"  # ZeroAmount
        eth_redeemed = (total_reth * _EXCHANGE_RATE_WAD) // WAD
        if eth_redeemed > reth_eth_avail:
            return False, "0x08c379a0"

        ek_cost = self._venue_eth_cost("ekubo", ek_q) if ek_q > 0 else 0
        v4_cost = self._venue_eth_cost("univ4", v4_q) if v4_q > 0 else 0
        v3_cost = self._venue_eth_cost("univ3", v3_q) if v3_q > 0 else 0
        th_cost = self._venue_eth_cost("twohop", th_q) if th_q > 0 else 0
        if any(c is None for c in (ek_cost, v4_cost, v3_cost, th_cost)):
            return False, "0x11111111"
        assert ek_cost is not None and v4_cost is not None
        assert v3_cost is not None and th_cost is not None

        eth_owed = ek_cost + v4_cost + v3_cost + th_cost
        if eth_redeemed < eth_owed:
            revert_hex = (
                "0x"
                + (
                    _SEL_INSUFFICIENT_BURN_PROCEEDS
                    + abi_encode(["uint256", "uint256"], [eth_redeemed, eth_owed])
                ).hex()
            )
            return False, revert_hex

        gross = eth_redeemed - eth_owed
        if gross < bribe + min_net:
            return False, "0x22222222"

        return True, {
            "ek_q": ek_q,
            "v4_q": v4_q,
            "v3_q": v3_q,
            "th_q": th_q,
            "ek_cost": ek_cost,
            "v4_cost": v4_cost,
            "v3_cost": v3_cost,
            "th_cost": th_cost,
            "total_reth": total_reth,
            "eth_owed": eth_owed,
            "eth_redeemed": eth_redeemed,
            "gross": gross,
            "bribe": bribe,
            "net_after_bribe": gross - bribe,
            "gas_used": gas_used,
            "is_packed": sel in (_SEL_EXEC_EKUBO_PACKED, _SEL_EXEC_TWOHOP_PACKED),
            "is_twohop": sel in (_SEL_EXEC_TWOHOP, _SEL_EXEC_TWOHOP_PACKED),
        }

    def make_request(self, method: RPCEndpoint, params: Any) -> RPCResponse:
        m = str(method)
        if m == "web3_clientVersion":
            return {"jsonrpc": "2.0", "id": 1, "result": "anvil/mock-osaka"}
        if m == "eth_chainId":
            return {"jsonrpc": "2.0", "id": 1, "result": hex(ETHEREUM_MAINNET_CHAIN_ID)}
        if m == "eth_maxPriorityFeePerGas":
            return {"jsonrpc": "2.0", "id": 1, "result": "0x0"}
        if m == "eth_gasPrice":
            return {"jsonrpc": "2.0", "id": 1, "result": hex(self._base_fee_wei)}
        if m == "eth_estimateGas":
            return {"jsonrpc": "2.0", "id": 1, "result": hex(500_000)}
        if m == "eth_blockNumber":
            return {"jsonrpc": "2.0", "id": 1, "result": hex(self._block_number)}
        if m == "eth_getBlockByNumber":
            tag = params[0]
            blk_num = self._block_number if tag in ("latest", "pending") else int(tag, 16)
            return {"jsonrpc": "2.0", "id": 1, "result": self._blocks[blk_num]}
        if m == "eth_getCode":
            addr = normalize_address(params[0])
            return {"jsonrpc": "2.0", "id": 1, "result": "0x" + self._code.get(addr, b"").hex()}
        if m == "eth_getBalance":
            addr = normalize_address(params[0])
            return {"jsonrpc": "2.0", "id": 1, "result": hex(self._eth_balances.get(addr, 0))}
        if m == "eth_getTransactionCount":
            addr = normalize_address(params[0])
            return {"jsonrpc": "2.0", "id": 1, "result": hex(self._nonces.get(addr, 0))}
        if m == "anvil_setBalance":
            addr = normalize_address(params[0])
            self._eth_balances[addr] = int(params[1], 16)
            return {"jsonrpc": "2.0", "id": 1, "result": None}
        if m == "anvil_setCoinbase":
            self._coinbase = normalize_address(params[0])
            return {"jsonrpc": "2.0", "id": 1, "result": None}
        if m == "anvil_setNextBlockBaseFeePerGas":
            self._next_base_fee_wei = int(params[0], 16)
            return {"jsonrpc": "2.0", "id": 1, "result": None}
        if m == "anvil_impersonateAccount":
            self._impersonated.add(normalize_address(params[0]))
            return {"jsonrpc": "2.0", "id": 1, "result": None}
        if m == "anvil_stopImpersonatingAccount":
            self._impersonated.discard(normalize_address(params[0]))
            return {"jsonrpc": "2.0", "id": 1, "result": None}
        if m == "evm_snapshot":
            self._snap_seq += 1
            snap_id = hex(self._snap_seq)
            self._snapshots[snap_id] = copy.deepcopy(
                {
                    "block_number": self._block_number,
                    "base_fee": self._base_fee_wei,
                    "eth_balances": self._eth_balances,
                    "reth_balances": self._reth_balances,
                    "weth_balances": self._weth_balances,
                    "wsteth_balances": self._wsteth_balances,
                    "nonces": self._nonces,
                    "blocks": self._blocks,
                }
            )
            return {"jsonrpc": "2.0", "id": 1, "result": snap_id}
        if m == "evm_revert":
            snap_id = str(params[0])
            snap = self._snapshots.pop(snap_id, None)
            if snap is None:
                return {"jsonrpc": "2.0", "id": 1, "result": False}
            self.revert_count += 1
            self._block_number = snap["block_number"]
            self._base_fee_wei = snap["base_fee"]
            self._next_base_fee_wei = None
            self._eth_balances = copy.deepcopy(snap["eth_balances"])
            self._reth_balances = copy.deepcopy(snap["reth_balances"])
            self._weth_balances = copy.deepcopy(snap["weth_balances"])
            self._wsteth_balances = copy.deepcopy(snap["wsteth_balances"])
            self._nonces = copy.deepcopy(snap["nonces"])
            self._blocks = copy.deepcopy(snap["blocks"])
            return {"jsonrpc": "2.0", "id": 1, "result": True}
        if m == "eth_createAccessList":
            return {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "accessList": [
                        {
                            "address": Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS),
                            "storageKeys": ["0x" + "00" * 31 + "01"],
                        }
                    ],
                    "gasUsed": hex(190_000),
                },
            }
        if m == "eth_call":
            tx = params[0]
            to_addr = normalize_address(tx["to"])
            data = bytes.fromhex(str(tx.get("data", "0x")).removeprefix("0x"))
            sel = data[:4]
            if sel == _SEL_BALANCE_OF:
                (acct,) = abi_decode(["address"], data[4:])
                acct_n = normalize_address(str(acct))
                if to_addr == normalize_address(ROCKET_TOKEN_RETH_ADDRESS):
                    bal = self._reth_balances.get(acct_n, 0)
                elif to_addr == normalize_address(WETH_ADDRESS):
                    bal = self._weth_balances.get(acct_n, 0)
                elif to_addr == normalize_address(WSTETH_ADDRESS):
                    bal = self._wsteth_balances.get(acct_n, 0)
                else:
                    bal = 0
                return {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": "0x" + abi_encode(["uint256"], [bal]).hex(),
                }
            if sel == _SEL_GET_EXCHANGE_RATE:
                return {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": "0x" + abi_encode(["uint256"], [_EXCHANGE_RATE_WAD]).hex(),
                }
            if sel == _SEL_GET_ETH_VALUE:
                (amt,) = abi_decode(["uint256"], data[4:])
                eth_val = (int(amt) * _EXCHANGE_RATE_WAD) // WAD
                return {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": "0x" + abi_encode(["uint256"], [eth_val]).hex(),
                }
            if sel == _SEL_GET_TOTAL_COLLATERAL:
                bal = self._eth_balances.get(normalize_address(ROCKET_TOKEN_RETH_ADDRESS), 0)
                return {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": "0x" + abi_encode(["uint256"], [bal]).hex(),
                }
            if sel == _SEL_MAX_BRIBE_WEI:
                val = (
                    self._inv_max_bribe
                    if to_addr == self._inventory_executor
                    else self._atomic_max_bribe
                )
                return {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": "0x" + abi_encode(["uint256"], [val]).hex(),
                }
            if sel == _SEL_MIN_DUST_SENTINEL:
                return {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": "0x" + abi_encode(["uint256"], [self._inv_sentinel]).hex(),
                }
            if sel == _SEL_ENFORCE_ALLOWLIST:
                return {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": "0x" + abi_encode(["bool"], [self._inv_enforce_allowlist]).hex(),
                }
            if to_addr == self._atomic_executor:
                ok, res = self._simulate_atomic_call(data)
                if not ok:
                    assert isinstance(res, str)
                    return {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "error": {"code": 3, "message": "execution reverted", "data": res},
                    }
                assert isinstance(res, dict)
                if res["is_packed"]:
                    enc = abi_encode(
                        ["uint256", "uint256"], [res["total_reth"], res["net_after_bribe"]]
                    )
                else:
                    enc = abi_encode(
                        ["uint256", "uint256", "uint256", "uint256"],
                        [
                            res["total_reth"],
                            res["eth_owed"],
                            res["eth_redeemed"],
                            res["net_after_bribe"],
                        ],
                    )
                return {"jsonrpc": "2.0", "id": 1, "result": "0x" + enc.hex()}
            return {"jsonrpc": "2.0", "id": 1, "result": "0x"}
        if m == "eth_sendTransaction":
            tx = params[0]
            sender = normalize_address(tx["from"])
            to_addr = normalize_address(tx["to"])
            data = bytes.fromhex(str(tx.get("data", "0x")).removeprefix("0x"))
            if (
                to_addr == normalize_address(ROCKET_TOKEN_RETH_ADDRESS)
                and data[:4] == _SEL_TRANSFER
            ):
                dst, amt = abi_decode(["address", "uint256"], data[4:])
                dst_n = normalize_address(str(dst))
                amt_i = int(amt)
                assert self._reth_balances.get(sender, 0) >= amt_i
                self._reth_balances[sender] -= amt_i
                self._reth_balances[dst_n] = self._reth_balances.get(dst_n, 0) + amt_i
                return self._finalize_tx(sender=sender, to_addr=to_addr, gas_used=55_000, logs=[])
            return self._finalize_tx(sender=sender, to_addr=to_addr, gas_used=50_000, logs=[])
        if m == "eth_sendRawTransaction":
            raw_bytes = HexBytes(params[0])
            typed_tx = TypedTransaction.from_bytes(raw_bytes)
            tx_dict = typed_tx.as_dict()
            sender = normalize_address(Web3().eth.account.recover_transaction(raw_bytes))
            to_raw = tx_dict.get("to")
            to_addr_opt: str | None = (
                None
                if not to_raw
                else normalize_address(
                    to_raw if isinstance(to_raw, str) else ("0x" + bytes(to_raw).hex())
                )
            )
            data_raw = tx_dict.get("data", b"")
            data = (
                bytes.fromhex(data_raw.removeprefix("0x"))
                if isinstance(data_raw, str)
                else bytes(data_raw)
            )
            if to_addr_opt is None:
                # Contract deployment.
                deployed = f"0x{self._next_deploy_idx:040x}"
                self._next_deploy_idx += 1
                self._code[deployed] = b"\x60\x80deployed"
                if self._atomic_executor is None:
                    self._atomic_executor = deployed
                else:
                    self._inventory_executor = deployed
                return self._finalize_tx(
                    sender=sender,
                    to_addr=None,
                    gas_used=1_200_000,
                    logs=[],
                    contract_address=deployed,
                )

            if to_addr_opt == self._atomic_executor and data[:4] in (
                _SEL_EXEC_EKUBO_PACKED,
                _SEL_EXEC_TWOHOP_PACKED,
                _SEL_EXEC_TRI_SPLIT,
                _SEL_EXEC_EKUBO_V4_SPLIT,
                _SEL_EXEC_V4_V3_SPLIT,
                _SEL_EXEC_EKUBO,
                _SEL_EXEC_UNIV4,
                _SEL_EXEC_TWOHOP,
            ):
                ok, res = self._simulate_atomic_call(data)
                assert ok and isinstance(res, dict), f"atomic exec reverted: {res}"
                self._eth_balances[normalize_address(ROCKET_TOKEN_RETH_ADDRESS)] -= res[
                    "eth_redeemed"
                ]
                self._eth_balances[to_addr_opt] = (
                    self._eth_balances.get(to_addr_opt, 0) + res["net_after_bribe"]
                )
                self._eth_balances[self._coinbase] = (
                    self._eth_balances.get(self._coinbase, 0) + res["bribe"]
                )

                logs: list[dict[str, Any]] = []
                if res["is_twohop"]:
                    wsteth_amt = (res["th_q"] * 98) // 100
                    logs.append(
                        self._encode_ekubo_swap_log(
                            to_addr_opt, EKUBO_ETH_WSTETH_POOL_ID, res["th_cost"], -wsteth_amt
                        )
                    )
                    logs.append(
                        self._encode_erc20_transfer_log(
                            WSTETH_ADDRESS,
                            EKUBO_CORE_ADDRESS,
                            UNIV4_POOL_MANAGER_ADDRESS,
                            wsteth_amt,
                        )
                    )
                    logs.append(
                        self._encode_univ4_swap_log(
                            UNIV4_WSTETH_RETH_POOL_ID, to_addr_opt, -wsteth_amt, res["th_q"]
                        )
                    )
                else:
                    if res["ek_q"] > 0:
                        logs.append(
                            self._encode_ekubo_swap_log(
                                to_addr_opt, EKUBO_ETH_RETH_POOL_ID, res["ek_cost"], -res["ek_q"]
                            )
                        )
                    if res["v4_q"] > 0:
                        logs.append(
                            self._encode_univ4_swap_log(
                                UNIV4_ETH_RETH_POOL_ID, to_addr_opt, -res["v4_cost"], res["v4_q"]
                            )
                        )
                    if res["v3_q"] > 0:
                        logs.append(
                            self._encode_univ3_swap_log(to_addr_opt, -res["v3_q"], res["v3_cost"])
                        )
                logs.append(
                    self._encode_tokens_burned_log(
                        to_addr_opt, res["total_reth"], res["eth_redeemed"]
                    )
                )
                return self._finalize_tx(
                    sender=sender,
                    to_addr=to_addr_opt,
                    gas_used=res["gas_used"],
                    logs=logs,
                )

            if (
                to_addr_opt == self._inventory_executor
                and len(data) == INVENTORY_RAW_FALLBACK_0D_CALLDATA_BYTES
            ):
                assert data[0] == 0x00
                reth_burn = int.from_bytes(data[1:11], "big")
                min_eth_out = int.from_bytes(data[11:21], "big")
                bribe = int.from_bytes(data[21:29], "big")
                eth_redeemed = (reth_burn * _EXCHANGE_RATE_WAD) // WAD
                assert eth_redeemed >= min_eth_out
                assert self._reth_balances[to_addr_opt] - reth_burn >= self._inv_sentinel
                self._reth_balances[to_addr_opt] -= reth_burn
                self._eth_balances[normalize_address(ROCKET_TOKEN_RETH_ADDRESS)] -= eth_redeemed
                self._eth_balances[to_addr_opt] = self._eth_balances.get(to_addr_opt, 0) + (
                    eth_redeemed - bribe
                )
                self._eth_balances[self._coinbase] = (
                    self._eth_balances.get(self._coinbase, 0) + bribe
                )
                logs = [self._encode_tokens_burned_log(to_addr_opt, reth_burn, eth_redeemed)]
                return self._finalize_tx(
                    sender=sender,
                    to_addr=to_addr_opt,
                    gas_used=147_104,
                    logs=logs,
                )

            # Setup calls (setOperator, setApproved*, setMaxBribeWei, etc.)
            return self._finalize_tx(sender=sender, to_addr=to_addr_opt, gas_used=45_000, logs=[])
        if m == "eth_getTransactionReceipt":
            tx_h = str(params[0]).lower()
            return {"jsonrpc": "2.0", "id": 1, "result": self._receipts.get(tx_h)}
        raise AssertionError(f"unexpected RPC method in mock provider: {m}")

    def _finalize_tx(
        self,
        *,
        sender: str,
        to_addr: str | None,
        gas_used: int,
        logs: list[dict[str, Any]],
        contract_address: str | None = None,
    ) -> RPCResponse:
        block_bf = (
            self._next_base_fee_wei if self._next_base_fee_wei is not None else self._base_fee_wei
        )
        self._next_base_fee_wei = None
        self._block_number += 1
        self._base_fee_wei = block_bf
        self._blocks[self._block_number] = self._make_block_obj(self._block_number, block_bf)
        nonce = self._nonces.get(sender, 0)
        self._nonces[sender] = nonce + 1
        self._eth_balances[sender] = self._eth_balances.get(sender, 0) - gas_used * block_bf
        tx_hash = "0x" + keccak(f"tx:{self._block_number}:{sender}:{nonce}".encode()).hex()
        self._receipts[tx_hash] = {
            "transactionHash": tx_hash,
            "blockNumber": hex(self._block_number),
            "blockHash": self._blocks[self._block_number]["hash"],
            "transactionIndex": "0x0",
            "from": Web3.to_checksum_address(sender),
            "to": None if to_addr is None else Web3.to_checksum_address(to_addr),
            "contractAddress": (
                None if contract_address is None else Web3.to_checksum_address(contract_address)
            ),
            "status": "0x1",
            "gasUsed": hex(gas_used),
            "cumulativeGasUsed": hex(gas_used),
            "effectiveGasPrice": hex(block_bf),
            "logs": logs,
            "logsBloom": "0x" + "00" * 256,
            "type": "0x2",
        }
        self.executed_txs.append({"tx_hash": tx_hash, "to": to_addr, "gas_used": gas_used})
        return {"jsonrpc": "2.0", "id": 1, "result": tx_hash}


def _make_mock_w3(provider: _FakeWhaleOsakaProvider) -> Web3:
    w3 = Web3(Web3.HTTPProvider(provider.endpoint_uri))
    w3.provider.make_request = provider.make_request  # type: ignore[method-assign]
    return w3


# ---------------------------------------------------------------------------
# 6. Mocked Web3 End-to-End Orchestration Tests
# ---------------------------------------------------------------------------


def test_mocked_w3_e2e_all_five_strategies_tri_split_wins_and_verifies() -> None:
    provider = _FakeWhaleOsakaProvider(univ3_enabled=True, ekubo_enabled=True)
    w3 = _make_mock_w3(provider)

    report = run_whale_exit_osaka_drill_on_w3(
        w3,
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        artifacts_dir=_ARTIFACTS_DIR,
        sizing_grid_steps=10,
    )

    assert verify_whale_exit_osaka_drill_report(report) is True
    assert report["schema"] == DRILL_SCHEMA
    assert report["shadow_only"] is True
    assert report["real_state_only"] is False
    assert report["raw_signed_tx_redacted"] is True
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False
    assert report["synthetic_whale_exit_deposit_wei"] == str(DEFAULT_WHALE_DEPOSIT_ETH_WEI)
    assert report["all_strategies_passed"] is True
    assert report["all_invariants_passed"] is True
    assert provider.revert_count == 5

    # Verify all 5 strategies executed from identical snapshot with exact calldata & residuals.
    strats = report["strategies"]
    assert set(strats.keys()) == set(STRATEGY_NAMES)
    assert strats[STRATEGY_ATOMIC_EKUBO_SINGLE]["path"] == "executeAtomicBurnEkuboPacked"
    assert strats[STRATEGY_ATOMIC_EKUBO_SINGLE]["calldata_bytes"] == 100
    assert strats[STRATEGY_ATOMIC_WSTETH_TWO_HOP]["path"] == "executeAtomicBurnWstethTwoHopPacked"
    assert strats[STRATEGY_ATOMIC_WSTETH_TWO_HOP]["calldata_bytes"] == 164
    assert (
        strats[STRATEGY_ATOMIC_WSTETH_TWO_HOP]["two_hop_conservation"][
            "wsteth_conservation_verified"
        ]
        is True
    )
    assert strats[STRATEGY_ATOMIC_TRI_SPLIT]["path"] == "executeAtomicBurnTriSplit"
    assert strats[STRATEGY_ATOMIC_TRI_SPLIT]["active_venues"] == ["ekubo", "univ4", "univ3"]
    assert strats[STRATEGY_INVENTORY_LIGHT]["path"] == "fallback_raw_0d"
    assert strats[STRATEGY_INVENTORY_LIGHT]["calldata_bytes"] == 33
    assert strats[STRATEGY_INVENTORY_LIGHT]["dust_sentinel_preserved"] is True
    assert strats[STRATEGY_INVENTORY_LIGHT]["reth_burned_wei"] == str(
        DEFAULT_LIGHT_INVENTORY_CAP_RETH_WEI
    )
    assert strats[STRATEGY_INVENTORY_FULL_WHALE]["path"] == "fallback_raw_0d"
    assert strats[STRATEGY_INVENTORY_FULL_WHALE]["calldata_bytes"] == 33
    assert strats[STRATEGY_INVENTORY_FULL_WHALE]["dust_sentinel_preserved"] is True
    assert (
        strats[STRATEGY_INVENTORY_FULL_WHALE]["reth_burned_wei"]
        == report["fork_provenance"]["max_burnable_reth_wei"]
    )
    for name in STRATEGY_NAMES:
        assert strats[name]["status"] == 1
        assert strats[name]["zero_wei_residuals"] is True
        assert strats[name]["single_burn_verified"] is True
        assert strats[name]["access_list_entries"] == 1

    # Verify tri-split dominates single-venue Ekubo & light inventory across all 5 base fees!
    assert len(report["multi_base_fee_comparison"]) == 5
    assert report["summary"]["tri_split_beats_ekubo_single_all_base_fees"] is True
    assert report["summary"]["tri_split_beats_inventory_light_all_base_fees"] is True
    for row in report["multi_base_fee_comparison"]:
        assert int(row["tri_split_vs_ekubo_single_net_delta_wei"]) > 0
        assert int(row["tri_split_vs_inventory_light_net_delta_wei"]) > 0

    # Verify pure-integer Markdown rendering.
    md = render_whale_exit_osaka_drill_markdown(report)
    assert DRILL_SCHEMA in md
    assert report["report_sha256"] in md
    for name in STRATEGY_NAMES:
        assert name in md
    for bf_label in ("0.05", "0.2", "0.5", "1.0", "2.0"):
        assert f"| `{bf_label}` |" in md


def test_mocked_w3_e2e_univ3_zero_liquidity_falls_back_to_ekubo_univ4_split() -> None:
    provider = _FakeWhaleOsakaProvider(univ3_enabled=False, ekubo_enabled=True)
    w3 = _make_mock_w3(provider)

    report = run_whale_exit_osaka_drill_on_w3(
        w3,
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        artifacts_dir=_ARTIFACTS_DIR,
        sizing_grid_steps=10,
    )

    assert verify_whale_exit_osaka_drill_report(report) is True
    assert report["all_invariants_passed"] is True
    tri = report["strategies"][STRATEGY_ATOMIC_TRI_SPLIT]
    assert tri["path"] == "executeAtomicBurnEkuboUniV4Split"
    assert tri["active_venues"] == ["ekubo", "univ4"]
    assert report["summary"]["tri_split_active_entrypoint"] == "executeAtomicBurnEkuboUniV4Split"


def test_probe_atomic_eth_call_decodes_success_insufficient_proceeds_and_partial_fill() -> None:
    expected_q = 5 * WAD
    expected_eth = (expected_q * _EXCHANGE_RATE_WAD) // WAD
    operator_cs = Web3.to_checksum_address("0x00000000000000000000000000000000000000aa")
    exec_cs = Web3.to_checksum_address("0x00000000000000000000000000000000000000bb")

    class _StaticCallProvider:
        def __init__(self, response: RPCResponse) -> None:
            self.endpoint_uri = "http://127.0.0.1:18545"
            self._response = response

        def make_request(self, method: RPCEndpoint, params: Any) -> RPCResponse:
            _ = (method, params)
            return self._response

    # 1. Positive-spread exact fill
    eth_owed_ok = expected_eth - 50_000_000_000_000_000
    w3_ok = Web3(Web3.HTTPProvider("http://127.0.0.1:18545"))
    w3_ok.provider.make_request = _StaticCallProvider(  # type: ignore[method-assign]
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": "0x"
            + abi_encode(
                ["uint256", "uint256", "uint256", "uint256"],
                [expected_q, eth_owed_ok, expected_eth, 50_000_000_000_000_000],
            ).hex(),
        }
    ).make_request
    q_ok = drill_mod.probe_atomic_eth_call(
        w3_ok,
        from_cs=operator_cs,
        to_cs=exec_cs,
        calldata="0x12345678",
        expected_reth_wei=expected_q,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
    )
    assert q_ok.feasible is True
    assert q_ok.positive_spread is True
    assert q_ok.gross_spread_wei == 50_000_000_000_000_000

    # 2. InsufficientBurnProceeds exact full-fill negative spread
    eth_owed_neg = expected_eth + 20_000_000_000_000_000
    revert_full = (
        "0x"
        + (
            _SEL_INSUFFICIENT_BURN_PROCEEDS
            + abi_encode(["uint256", "uint256"], [expected_eth, eth_owed_neg])
        ).hex()
    )
    w3_neg = Web3(Web3.HTTPProvider("http://127.0.0.1:18545"))
    w3_neg.provider.make_request = _StaticCallProvider(  # type: ignore[method-assign]
        {"jsonrpc": "2.0", "id": 1, "error": {"code": 3, "message": "revert", "data": revert_full}}
    ).make_request
    q_neg = drill_mod.probe_atomic_eth_call(
        w3_neg,
        from_cs=operator_cs,
        to_cs=exec_cs,
        calldata="0x12345678",
        expected_reth_wei=expected_q,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
    )
    assert q_neg.feasible is True
    assert q_neg.positive_spread is False
    assert q_neg.gross_spread_wei == -20_000_000_000_000_000

    # 3. Partial fill hidden inside InsufficientBurnProceeds is rejected fail-closed.
    revert_partial = (
        "0x"
        + (
            _SEL_INSUFFICIENT_BURN_PROCEEDS
            + abi_encode(["uint256", "uint256"], [expected_eth // 2, expected_eth])
        ).hex()
    )
    w3_part = Web3(Web3.HTTPProvider("http://127.0.0.1:18545"))
    w3_part.provider.make_request = _StaticCallProvider(  # type: ignore[method-assign]
        {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": 3, "message": "revert", "data": revert_partial},
        }
    ).make_request
    q_part = drill_mod.probe_atomic_eth_call(
        w3_part,
        from_cs=operator_cs,
        to_cs=exec_cs,
        calldata="0x12345678",
        expected_reth_wei=expected_q,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
    )
    assert q_part.feasible is False
    assert q_part.revert_reason is not None
    assert "PartialFillNegativeSpread" in q_part.revert_reason


def test_mocked_w3_e2e_ekubo_zero_liquidity_falls_back_to_univ4_univ3_split() -> None:
    provider = _FakeWhaleOsakaProvider(univ3_enabled=True, ekubo_enabled=False)
    w3 = _make_mock_w3(provider)

    report = run_whale_exit_osaka_drill_on_w3(
        w3,
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        artifacts_dir=_ARTIFACTS_DIR,
        sizing_grid_steps=10,
    )

    assert verify_whale_exit_osaka_drill_report(report) is True
    # Ekubo single cleanly skipped (zero Ekubo liquidity), while tri-split falls back to V4+V3!
    assert report["strategies"][STRATEGY_ATOMIC_EKUBO_SINGLE]["executed_on_fork"] is False
    assert report["strategies"][STRATEGY_ATOMIC_EKUBO_SINGLE]["passed"] is False
    assert report["all_strategies_passed"] is False
    assert report["summary"]["strategies_executed_count"] == 4
    assert report["summary"]["strategies_passed_count"] == 4
    tri = report["strategies"][STRATEGY_ATOMIC_TRI_SPLIT]
    assert tri["executed_on_fork"] is True
    assert tri["passed"] is True
    assert tri["path"] == "executeAtomicBurnUniV4UniV3Split"
    assert tri["active_venues"] == ["univ4", "univ3"]


def test_mocked_w3_e2e_explicit_tri_split_shares_bps_override() -> None:
    provider = _FakeWhaleOsakaProvider(univ3_enabled=True, ekubo_enabled=True)
    w3 = _make_mock_w3(provider)

    report = run_whale_exit_osaka_drill_on_w3(
        w3,
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        artifacts_dir=_ARTIFACTS_DIR,
        tri_split_shares_bps="2000,3000,5000",
        sizing_grid_steps=8,
    )

    assert verify_whale_exit_osaka_drill_report(report) is True
    assert report["all_invariants_passed"] is True
    assert report["fork_provenance"]["tri_split_shares_bps_override"] == {
        "ekubo": 2000,
        "univ4": 3000,
        "univ3": 5000,
    }
    assert (
        report["sizing_quotes"][STRATEGY_ATOMIC_TRI_SPLIT]["optimization_source"]
        == "explicit_tri_split_shares_bps"
    )
    assert report["strategies"][STRATEGY_ATOMIC_TRI_SPLIT]["path"] == "executeAtomicBurnTriSplit"


def test_cli_main_writes_verified_json_and_markdown_and_refuses_overwrite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    provider = _FakeWhaleOsakaProvider(univ3_enabled=True, ekubo_enabled=True)
    w3 = _make_mock_w3(provider)
    baseline = run_whale_exit_osaka_drill_on_w3(
        w3,
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        artifacts_dir=_ARTIFACTS_DIR,
        sizing_grid_steps=8,
    )

    def _fake_runner(**kwargs: Any) -> dict[str, Any]:
        out_p: Path = kwargs["out_path"]
        md_p: Path | None = kwargs["markdown_out_path"]
        write_exclusive_canonical_json(out_p, baseline)
        if md_p is not None:
            write_exclusive_markdown(md_p, render_whale_exit_osaka_drill_markdown(baseline))
        return baseline

    monkeypatch.setattr(drill_mod, "run_reth_whale_exit_osaka_drill", _fake_runner)

    out_json = tmp_path / "whale_report.json"
    out_md = tmp_path / "whale_report.md"
    rc = main(["--out", str(out_json), "--markdown-out", str(out_md)])
    assert rc == 0
    stdout_doc = json.loads(capsys.readouterr().out)
    assert stdout_doc["schema"] == DRILL_SCHEMA
    assert stdout_doc["report_sha256"] == baseline["report_sha256"]
    assert stdout_doc["execution_eligible"] is False
    assert verify_whale_exit_osaka_drill_report(json.loads(out_json.read_text(encoding="utf-8")))
    assert out_md.is_file()

    # Second run refuses overwrite and exits 2 cleanly.
    rc2 = main(["--out", str(out_json)])
    assert rc2 == 2
    assert "error:" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 7. verify_whale_exit_osaka_drill_report Tamper Matrix (15 cases!)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def verified_baseline_report() -> dict[str, Any]:
    provider = _FakeWhaleOsakaProvider(univ3_enabled=True, ekubo_enabled=True)
    w3 = _make_mock_w3(provider)
    report = run_whale_exit_osaka_drill_on_w3(
        w3,
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        artifacts_dir=_ARTIFACTS_DIR,
        sizing_grid_steps=8,
    )
    assert verify_whale_exit_osaka_drill_report(report) is True
    return report


@pytest.mark.parametrize(
    "tamper_case",
    [
        "non_mapping_root",
        "corrupted_sha256",
        "wrong_schema",
        "float_injected",
        "real_state_only_true",
        "shadow_only_false",
        "raw_signed_tx_redacted_false",
        "execution_eligible_true",
        "release_permitted_true",
        "promotion_evaluated_true",
        "counts_toward_direct_5bps_gate_true",
        "nested_authority_flag_unlocked",
        "balance_injection_mismatch",
        "missing_strategy_entry",
        "nonzero_strategy_residual",
        "atomic_nonzero_capital_deployed",
        "inventory_replacement_math_off_by_1_wei",
        "multi_base_fee_delta_tampered",
        "summary_passed_count_tampered",
    ],
)
def test_verify_whale_exit_osaka_drill_report_tamper_matrix(
    tamper_case: str,
    verified_baseline_report: dict[str, Any],
) -> None:
    if tamper_case == "non_mapping_root":
        assert verify_whale_exit_osaka_drill_report(["not", "a", "dict"]) is False
        return

    report = copy.deepcopy(verified_baseline_report)

    if tamper_case == "corrupted_sha256":
        report["report_sha256"] = "0" * 64
        assert verify_whale_exit_osaka_drill_report(report) is False
        with pytest.raises(ValueError, match="unverified"):
            render_whale_exit_osaka_drill_markdown(report)
        return

    if tamper_case == "wrong_schema":
        report["schema"] = "oasis.other-schema.v1"
    elif tamper_case == "float_injected":
        report["fork_provenance"]["sizing_grid_steps"] = 8.0
    elif tamper_case == "real_state_only_true":
        report["real_state_only"] = True
    elif tamper_case == "shadow_only_false":
        report["shadow_only"] = False
    elif tamper_case == "raw_signed_tx_redacted_false":
        report["raw_signed_tx_redacted"] = False
    elif tamper_case == "execution_eligible_true":
        report["execution_eligible"] = True
    elif tamper_case == "release_permitted_true":
        report["release_permitted"] = True
    elif tamper_case == "promotion_evaluated_true":
        report["promotion_evaluated"] = True
    elif tamper_case == "counts_toward_direct_5bps_gate_true":
        report["counts_toward_direct_5bps_gate"] = True
    elif tamper_case == "nested_authority_flag_unlocked":
        report["summary"]["execution_eligible"] = True
    elif tamper_case == "balance_injection_mismatch":
        report["fork_provenance"]["reth_eth_balance_after_injection_wei"] = str(
            int(report["fork_provenance"]["reth_eth_balance_after_injection_wei"]) + 1
        )
    elif tamper_case == "missing_strategy_entry":
        del report["strategies"][STRATEGY_INVENTORY_LIGHT]
    elif tamper_case == "nonzero_strategy_residual":
        report["strategies"][STRATEGY_ATOMIC_EKUBO_SINGLE]["residuals_wei"]["executor_eth"] = "1"
    elif tamper_case == "atomic_nonzero_capital_deployed":
        report["strategies"][STRATEGY_ATOMIC_EKUBO_SINGLE]["capital_deployed_reth_wei"] = "1"
    elif tamper_case == "inventory_replacement_math_off_by_1_wei":
        inv = report["strategies"][STRATEGY_INVENTORY_FULL_WHALE]
        inv["replacement_adjusted_net_profit_at_execution_wei"] = str(
            int(inv["replacement_adjusted_net_profit_at_execution_wei"]) + 1
        )
    elif tamper_case == "multi_base_fee_delta_tampered":
        report["multi_base_fee_comparison"][0]["tri_split_vs_ekubo_single_net_delta_wei"] = "0"
    elif tamper_case == "summary_passed_count_tampered":
        report["summary"]["strategies_passed_count"] = 4

    resealed = _reseal_report(report)
    assert verify_whale_exit_osaka_drill_report(resealed) is False
