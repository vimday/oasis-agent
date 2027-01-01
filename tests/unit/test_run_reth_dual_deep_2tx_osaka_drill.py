"""Unit, ABI-parity, mocked-Osaka-Anvil E2E & tamper-matrix tests for dual-deep 2-tx drill."""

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
from oasis_agent.fastpath.reth_dual_deep_multiblock import (
    verify_input_dual_deep_2tx_drill_report,
)
from oasis_agent.fastpath.reth_wsteth_hop import ERC20_TRANSFER_TOPIC0
from oasis_agent.models.common import canonical_json, normalize_address, sha256_hex
from scripts import run_reth_dual_deep_2tx_osaka_drill as drill_mod
from scripts.run_pbs_bundle_fork_drill import (
    EKUBO_CORE_ADDRESS,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_WSTETH_POOL_ID,
    ROCKET_TOKEN_RETH_ADDRESS,
    TOKENS_BURNED_TOPIC0,
    UNIV4_POOL_MANAGER_ADDRESS,
    UNIV4_SWAP_TOPIC0,
    UNIV4_WSTETH_RETH_POOL_ID,
    WETH_ADDRESS,
    WSTETH_ADDRESS,
)
from scripts.run_reth_dual_deep_2tx_osaka_drill import (
    DEFAULT_COUNTERFACTUAL_1TX_GAS_ESTIMATE,
    DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    DEFAULT_SURGE_DEPOSITS_ETH_STR,
    DEFAULT_SURGE_DEPOSITS_ETH_WEI,
    DRILL_SCHEMA,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
    STRATEGY_EKUBO_DIRECT_1TX,
    STRATEGY_NAMES,
    STRATEGY_WSTETH_TWO_HOP_1TX,
    WAD,
    WINNER_NONE_PROFITABLE,
    build_arg_parser,
    compute_drill_summary,
    compute_surge_multi_base_fee_comparison,
    main,
    optimize_dual_deep_split_exact_out,
    render_dual_deep_2tx_osaka_drill_markdown,
    run_dual_deep_2tx_osaka_drill,
    run_dual_deep_2tx_osaka_drill_on_w3,
    validate_dual_deep_2tx_params,
    verify_dual_deep_2tx_osaka_drill_report,
    write_exclusive_canonical_json,
    write_exclusive_markdown,
)
from scripts.run_reth_dynamic_pbs_drill import (
    encode_atomic_ekubo_packed_calldata,
    encode_atomic_wsteth_two_hop_packed_calldata,
)
from scripts.run_reth_whale_exit_osaka_drill import (
    DEFAULT_BASE_FEES_WEI,
    DEFAULT_EKUBO_POOL_CONFIG_HEX,
    DEFAULT_SQRT_RATIO_LIMIT_HEX,
    DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96,
    AtomicVenueQuote,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ARTIFACTS_DIR = _REPO_ROOT / "contracts" / "out"
_EXCHANGE_RATE_WAD = 1_178_845_000_000_000_000
_FORK_TIMESTAMP = 1_767_000_000

_SEL_BALANCE_OF = keccak(b"balanceOf(address)")[:4]
_SEL_GET_EXCHANGE_RATE = keccak(b"getExchangeRate()")[:4]
_SEL_GET_ETH_VALUE = keccak(b"getEthValue(uint256)")[:4]
_SEL_GET_TOTAL_COLLATERAL = keccak(b"getTotalCollateral()")[:4]
_SEL_MAX_BRIBE_WEI = keccak(b"maxBribeWei()")[:4]
_SEL_EXEC_EKUBO = keccak(
    b"executeAtomicBurnEkubo((uint64,bytes32,uint96,int128,uint32,uint256,uint256,uint256,address[]))"
)[:4]
_SEL_EXEC_EKUBO_PACKED = keccak(b"executeAtomicBurnEkuboPacked(bytes32,uint256,uint256)")[:4]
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
    defaults = parser.parse_args(["--out", "reports/dual_2tx_osaka.json"])
    assert defaults.anvil_backend == "local"
    assert defaults.hardfork == "osaka"
    assert defaults.fork_url == "https://eth.drpc.org"
    assert defaults.surge_deposits_eth == DEFAULT_SURGE_DEPOSITS_ETH_STR
    assert defaults.base_fees_gwei == "0.05,0.2,0.5,1.0,2.0"
    assert defaults.bribe_wei == 100_000_000_000_000
    assert defaults.bribe_share_bps == 9_000
    assert defaults.execution_base_fee_wei == 200_000_000
    assert defaults.sizing_grid_steps == 20
    assert defaults.min_dual_leg_reth_wei == DEFAULT_MIN_DUAL_LEG_RETH_WEI
    assert defaults.counterfactual_1tx_gas == DEFAULT_COUNTERFACTUAL_1TX_GAS_ESTIMATE
    assert defaults.no_access_list is False
    assert defaults.out == Path("reports/dual_2tx_osaka.json")
    assert defaults.markdown_out is None

    custom = parser.parse_args(
        [
            "--anvil-backend",
            "docker",
            "--hardfork",
            "osaka",
            "--fork-url",
            "https://ethereum-rpc.publicnode.com",
            "--fork-block",
            "26747144",
            "--surge-deposits-eth",
            "24,48,72,96",
            "--base-fees-gwei",
            "0.05,0.5,2.0",
            "--sizing-grid-steps",
            "16",
            "--min-dual-leg-reth-wei",
            "200000000000000000",
            "--counterfactual-1tx-gas",
            "390000",
            "--no-access-list",
            "--out",
            "out.json",
            "--markdown-out",
            "out.md",
        ]
    )
    assert custom.anvil_backend == "docker"
    assert custom.fork_block == 26_747_144
    assert custom.surge_deposits_eth == "24,48,72,96"
    assert custom.min_dual_leg_reth_wei == 200_000_000_000_000_000
    assert custom.counterfactual_1tx_gas == 390_000
    assert custom.no_access_list is True
    assert custom.markdown_out == Path("out.md")


def test_validate_dual_deep_2tx_params_valid_and_rejections() -> None:
    base_kwargs: dict[str, Any] = {
        "anvil_backend": "local",
        "hardfork": "osaka",
        "fork_url": "https://eth.drpc.org",
        "fork_block": 26_747_144,
        "surge_deposits_eth": "24,48,72",
        "base_fees_gwei": "0.05,0.2,0.5,1.0,2.0",
        "bribe_wei": 100_000_000_000_000,
        "bribe_share_bps": 9_000,
        "execution_base_fee_wei": 200_000_000,
    }
    ok = validate_dual_deep_2tx_params(**base_kwargs)
    assert ok["surge_deposits_eth_wei"] == DEFAULT_SURGE_DEPOSITS_ETH_WEI
    assert ok["base_fees_wei"] == DEFAULT_BASE_FEES_WEI

    with pytest.raises(ValueError, match="anvil_backend"):
        validate_dual_deep_2tx_params(**{**base_kwargs, "anvil_backend": "remote"})
    with pytest.raises(ValueError, match="hardfork"):
        validate_dual_deep_2tx_params(**{**base_kwargs, "hardfork": "shanghai"})
    with pytest.raises(ValueError, match="https"):
        validate_dual_deep_2tx_params(**{**base_kwargs, "fork_url": "http://example.com"})
    with pytest.raises(ValueError, match="userinfo"):
        validate_dual_deep_2tx_params(**{**base_kwargs, "fork_url": "https://user@eth.drpc.org"})
    with pytest.raises(ValueError):
        validate_dual_deep_2tx_params(**{**base_kwargs, "surge_deposits_eth": "0,24"})
    with pytest.raises(ValueError):
        validate_dual_deep_2tx_params(**{**base_kwargs, "surge_deposits_eth": "24,24"})
    with pytest.raises(ValueError, match="at most 16"):
        validate_dual_deep_2tx_params(
            **{**base_kwargs, "surge_deposits_eth": ",".join(str(i) for i in range(1, 18))}
        )
    with pytest.raises(ValueError, match="strictly positive"):
        validate_dual_deep_2tx_params(**{**base_kwargs, "base_fees_gwei": "0,0.2"})
    with pytest.raises(ValueError, match="counterfactual_1tx_gas_estimate"):
        validate_dual_deep_2tx_params(**{**base_kwargs, "counterfactual_1tx_gas_estimate": 20_000})
    with pytest.raises(TypeError, match="strict int"):
        validate_dual_deep_2tx_params(**{**base_kwargs, "bribe_wei": True})


# ---------------------------------------------------------------------------
# 2. Compiled Contract ABI Parity & Disjoint Pool IDs
# ---------------------------------------------------------------------------


def test_compiled_atomic_executor_packed_abi_and_pool_disjointness() -> None:
    atomic_path = (
        _ARTIFACTS_DIR / "OasisAtomicRethBurnExecutor.sol" / "OasisAtomicRethBurnExecutor.json"
    )
    assert atomic_path.is_file(), f"missing compiled artifact: {atomic_path}"
    atomic_abi: list[dict[str, Any]] = json.loads(atomic_path.read_text(encoding="utf-8"))["abi"]
    selectors = {
        item["name"]: _abi_function_selector(item)
        for item in atomic_abi
        if item.get("type") == "function"
    }
    assert selectors["executeAtomicBurnEkubo"] == _SEL_EXEC_EKUBO
    assert selectors["executeAtomicBurnEkuboPacked"] == _SEL_EXEC_EKUBO_PACKED
    assert selectors["executeAtomicBurnWstethTwoHop"] == _SEL_EXEC_TWOHOP
    assert selectors["executeAtomicBurnWstethTwoHopPacked"] == _SEL_EXEC_TWOHOP_PACKED

    ek_cd = encode_atomic_ekubo_packed_calldata(
        pool_config=DEFAULT_EKUBO_POOL_CONFIG_HEX,
        abs_swap_amount_wei=10 * WAD,
        sqrt_ratio_limit=int(DEFAULT_SQRT_RATIO_LIMIT_HEX, 16),
        bribe_wei=100_000_000_000_000,
        min_reth_out_wei=10 * WAD,
        deadline=_FORK_TIMESTAMP + 600,
        min_net_eth_after_bribe_wei=1,
        skip_ahead=0,
        minipools=(),
    )
    ws_cd = encode_atomic_wsteth_two_hop_packed_calldata(
        ekubo_pool_config=DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG,
        intermediate_token=WSTETH_ADDRESS,
        univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
        univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
        ekubo_skip_ahead=0,
        reth_out_wei=10 * WAD,
        ekubo_sqrt_ratio_limit=int(DEFAULT_SQRT_RATIO_LIMIT_HEX, 16),
        bribe_wei=100_000_000_000_000,
        max_eth_owed_wei=13 * WAD,
        min_reth_out_wei=10 * WAD,
        deadline=_FORK_TIMESTAMP + 600,
        univ4_sqrt_price_limit_x96=int(DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96),
        min_net_eth_after_bribe_wei=1,
        minipools=(),
        reth_address=ROCKET_TOKEN_RETH_ADDRESS,
    )
    assert len(bytes.fromhex(ek_cd.removeprefix("0x"))) == ATOMIC_EKUBO_PACKED_CALLDATA_BYTES == 100
    assert (
        len(bytes.fromhex(ws_cd.removeprefix("0x")))
        == ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES
        == 164
    )
    assert len({EKUBO_ETH_RETH_POOL_ID, EKUBO_ETH_WSTETH_POOL_ID, UNIV4_WSTETH_RETH_POOL_ID}) == 3


# ---------------------------------------------------------------------------
# 3. Pure-Integer Optimizer, Multi-BaseFee Matrix & Summary Math
# ---------------------------------------------------------------------------


def test_optimize_dual_deep_split_interior_constrained_and_skip_cases() -> None:
    # Concave spreads:
    # Ekubo peaks at 25 rETH (spread = 0.025*q - 0.0005*q^2 -> max 0.3125 ETH at q=25)
    # wstETH peaks at 25 rETH (spread = 0.020*q - 0.0004*q^2 -> max 0.25 ETH at q=25)
    def _ek_q(q: int) -> AtomicVenueQuote:
        redeemed = (q * _EXCHANGE_RATE_WAD) // WAD
        spread = (q * 250) // 10_000 - (q * q * 5) // (10_000 * WAD)
        return AtomicVenueQuote(
            feasible=True,
            positive_spread=spread > 0,
            reth_out_wei=q,
            eth_in_wei=redeemed - spread,
            eth_redeemed_wei=redeemed,
            gross_spread_wei=spread,
        )

    def _ws_q(q: int) -> AtomicVenueQuote:
        redeemed = (q * _EXCHANGE_RATE_WAD) // WAD
        spread = (q * 200) // 10_000 - (q * q * 4) // (10_000 * WAD)
        return AtomicVenueQuote(
            feasible=True,
            positive_spread=spread > 0,
            reth_out_wei=q,
            eth_in_wei=redeemed - spread,
            eth_redeemed_wei=redeemed,
            gross_spread_wei=spread,
        )

    # 1. Unconstrained interior optimum (budget 60 rETH >= 25 + 25 = 50 rETH)
    plan_int = optimize_dual_deep_split_exact_out(
        quote_ekubo=_ek_q,
        quote_twohop=_ws_q,
        max_reth_wei=60 * WAD,
        min_leg_reth_wei=DEFAULT_MIN_DUAL_LEG_RETH_WEI,
        grid_steps=20,
        ekubo_single_best=_ek_q(25 * WAD),
        twohop_single_best=_ws_q(25 * WAD),
    )
    assert plan_int.feasible is True
    assert plan_int.unconstrained_split_preferred_both_venues is True
    assert abs(plan_int.q_ek_split_wei - 25 * WAD) <= WAD // 10
    assert abs(plan_int.q_ws_split_wei - 25 * WAD) <= WAD // 10
    assert plan_int.combined_gross_spread_wei > _ek_q(25 * WAD).gross_spread_wei

    # 2. Budget-constrained optimum (budget 35 rETH < 50 rETH)
    # Marginal match: 250 - 10*q_ek = 200 - 8*(35 - q_ek) => 18*q_ek = 330 => q_ek = 18.33
    plan_con = optimize_dual_deep_split_exact_out(
        quote_ekubo=_ek_q,
        quote_twohop=_ws_q,
        max_reth_wei=35 * WAD,
        min_leg_reth_wei=DEFAULT_MIN_DUAL_LEG_RETH_WEI,
        grid_steps=20,
        ekubo_single_best=_ek_q(25 * WAD),
        twohop_single_best=_ws_q(25 * WAD),
    )
    assert plan_con.feasible is True
    assert plan_con.unconstrained_split_preferred_both_venues is True
    assert plan_con.total_reth_split_wei <= 35 * WAD
    assert abs(plan_con.q_ek_split_wei - (330 * WAD) // 18) <= WAD // 2
    assert abs(plan_con.q_ws_split_wei - (300 * WAD) // 18) <= WAD // 2

    # 3. Clean skip when wstETH venue is completely unprofitable while Ekubo saturates full surge.
    def _ws_dead(q: int) -> AtomicVenueQuote:
        redeemed = (q * _EXCHANGE_RATE_WAD) // WAD
        return AtomicVenueQuote(
            feasible=True,
            positive_spread=False,
            reth_out_wei=q,
            eth_in_wei=redeemed + 10**15,
            eth_redeemed_wei=redeemed,
            gross_spread_wei=-(10**15),
            revert_reason="InsufficientBurnProceeds",
        )

    plan_skip = optimize_dual_deep_split_exact_out(
        quote_ekubo=_ek_q,
        quote_twohop=_ws_dead,
        max_reth_wei=20 * WAD,
        min_leg_reth_wei=DEFAULT_MIN_DUAL_LEG_RETH_WEI,
        grid_steps=10,
        ekubo_single_best=_ek_q(20 * WAD),
        twohop_single_best=_ws_dead(1 * WAD),
    )
    assert plan_skip.feasible is False
    assert plan_skip.skip_reason == "single_venue_saturated_full_surge"


def test_multi_base_fee_comparison_and_counterfactual_gas_bound() -> None:
    strats: dict[str, dict[str, Any]] = {
        STRATEGY_EKUBO_DIRECT_1TX: {
            "executed_on_fork": True,
            "passed": True,
            "gas_used": 225_950,
            "total_gross_profit_wei": str(470 * 10**15),
        },
        STRATEGY_WSTETH_TWO_HOP_1TX: {
            "executed_on_fork": True,
            "passed": True,
            "gas_used": 334_495,
            "total_gross_profit_wei": str(410 * 10**15),
        },
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX: {
            "executed_on_fork": True,
            "dual_split_executed": True,
            "passed": True,
            "tx1_gas_used": 225_950,
            "tx2_gas_used": 334_495,
            "combined_gas_used": 560_445,
            "total_gross_profit_wei": str(680 * 10**15),
        },
    }
    rows = compute_surge_multi_base_fee_comparison(
        strategies=strats,
        base_fees_wei=(*DEFAULT_BASE_FEES_WEI, 10**16),  # extreme 1e7 Gwei -> none_profitable
        bribe_share_bps=9_000,
        counterfactual_1tx_gas_estimate=395_000,
    )
    assert len(rows) == 6
    for row in rows[:5]:
        assert row["winner_strategy"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
        assert row["best_single_strategy"] == STRATEGY_EKUBO_DIRECT_1TX
        assert int(row["dual_2tx_gain_vs_best_single_wei"]) > 0
        cf = row["counterfactual_1tx_gas_savings"]
        assert cf["counterfactual_only"] is True
        assert cf["gas_saved_bound"] == 560_445 - 395_000 == 165_445
        assert int(cf["gas_savings_wei"]) == 165_445 * int(row["base_fee_wei"])

    assert rows[5]["winner_strategy"] == WINNER_NONE_PROFITABLE
    assert rows[5]["best_single_strategy"] == WINNER_NONE_PROFITABLE
    assert rows[5]["winner_net_profit_wei"] == "0"


# ---------------------------------------------------------------------------
# 4. Symlink-Safe Exclusive Output Tests
# ---------------------------------------------------------------------------


def test_exclusive_writes_refuse_overwrites_and_symlinks(tmp_path: Path) -> None:
    out_json = tmp_path / "dual_2tx.json"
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

    out_md = tmp_path / "dual_2tx.md"
    write_exclusive_markdown(out_md, "# ok\n")
    with pytest.raises(FileExistsError):
        write_exclusive_markdown(out_md, "# dup\n")

    same = tmp_path / "same.json"
    with pytest.raises(ValueError, match="--markdown-out must differ"):
        run_dual_deep_2tx_osaka_drill(out_path=same, markdown_out_path=same)


# ---------------------------------------------------------------------------
# 5. Mocked Loopback Osaka Anvil Provider (Supports evm_setAutomine + evm_mine)
# ---------------------------------------------------------------------------


class _FakeDualDeep2txOsakaProvider:
    """In-memory loopback Mainnet Osaka fork supporting same-block 2-tx sequential bundles."""

    def __init__(
        self,
        *,
        ekubo_enabled: bool = True,
        twohop_enabled: bool = True,
        initial_reth_eth_wei: int = 200_000_000_000_000_000,
    ) -> None:
        self.endpoint_uri = "http://127.0.0.1:18546"
        self.ekubo_enabled = ekubo_enabled
        self.twohop_enabled = twohop_enabled
        self.revert_count = 0
        self.mined_same_block_2tx_count = 0

        self._block_number = 26_747_144
        self._timestamp = _FORK_TIMESTAMP
        self._base_fee_wei = 150_000_000
        self._next_base_fee_wei: int | None = None
        self._automine = True
        self._pending_raw_txs: list[tuple[str, bytes]] = []
        self._coinbase = "0x0000000000000000000000000000000000000001"
        self._next_deploy_idx = 1

        self._eth_balances: dict[str, int] = {
            normalize_address(ROCKET_TOKEN_RETH_ADDRESS): initial_reth_eth_wei,
        }
        self._reth_balances: dict[str, int] = {}
        self._weth_balances: dict[str, int] = {}
        self._wsteth_balances: dict[str, int] = {}
        self._nonces: dict[str, int] = {}
        self._code: dict[str, bytes] = {
            normalize_address(ROCKET_TOKEN_RETH_ADDRESS): b"\x60\x80reth",
            normalize_address(EKUBO_CORE_ADDRESS): b"\x60\x80ekubo",
            normalize_address(UNIV4_POOL_MANAGER_ADDRESS): b"\x60\x80univ4",
            normalize_address(WETH_ADDRESS): b"\x60\x80weth",
            normalize_address(WSTETH_ADDRESS): b"\x60\x80wsteth",
        }
        self._atomic_executor: str | None = None
        self._atomic_max_bribe = 50_000_000_000_000_000
        self._receipts: dict[str, dict[str, Any]] = {}
        self._blocks: dict[int, dict[str, Any]] = {
            self._block_number: self._make_block_obj(self._block_number, self._base_fee_wei),
        }
        self._snapshots: dict[str, dict[str, Any]] = {}
        self._snap_seq = 0
        # Track per-pool cumulative swap volume within current state to guarantee independence!
        self._ekubo_direct_used_reth = 0
        self._twohop_used_reth = 0

    def _make_block_obj(self, number: int, base_fee: int) -> dict[str, Any]:
        block_hash = "0x" + keccak(f"dual2tx-block:{number}:{base_fee}".encode()).hex()
        return {
            "number": hex(number),
            "hash": block_hash,
            "parentHash": "0x" + keccak(f"dual2tx-parent:{number}".encode()).hex(),
            "timestamp": hex(self._timestamp),
            "baseFeePerGas": hex(base_fee),
            "gasLimit": hex(30_000_000),
            "gasUsed": hex(15_000_000),
            "transactions": [],
        }

    # Realistic Wave 49/50 curves where:
    # - At 24 ETH (~20.36 rETH): Ekubo fills ~20.36 rETH at higher spread than wstETH,
    #   so Ekubo 1-tx wins at 24 ETH (2-tx split adds extra gas with minimal spread gain).
    # - At 48 ETH (~40.72 rETH) and 72 ETH (~61.08 rETH): Ekubo peaks around ~26 rETH
    #   and wstETH peaks around ~30 rETH, so dual 2-tx fills ~40-56 rETH and dominates!
    def _venue_eth_cost(self, venue: str, q_reth: int) -> int | None:
        if q_reth <= 0:
            return 0
        redeemed = (q_reth * _EXCHANGE_RATE_WAD) // WAD
        if venue == "ekubo":
            if not self.ekubo_enabled or q_reth > 38 * WAD:
                return None
            # Marginal spread positive up to ~26 rETH: discount=260 bps, impact=5 bps/rETH
            discount = (q_reth * 260) // 10_000
            impact = (q_reth * q_reth * 5) // (10_000 * WAD)
            return redeemed - discount + impact
        if venue == "twohop":
            if not self.twohop_enabled or q_reth > 45 * WAD:
                return None
            # Marginal spread positive up to ~30 rETH: discount=180 bps, impact=3 bps/rETH
            discount = (q_reth * 180) // 10_000
            impact = (q_reth * q_reth * 3) // (10_000 * WAD)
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
            "logIndex": "0x3",
            "transactionIndex": "0x0",
            "blockNumber": hex(self._block_number),
        }

    def _simulate_atomic_call(self, data_bytes: bytes) -> tuple[bool, dict[str, Any] | str]:
        sel = data_bytes[:4]
        payload = data_bytes[4:]
        reth_eth_avail = self._eth_balances.get(normalize_address(ROCKET_TOKEN_RETH_ADDRESS), 0)

        ek_q = 0
        th_q = 0
        bribe = 0
        min_net = 0
        gas_used = 225_950

        if sel == _SEL_EXEC_EKUBO:
            (tup,) = abi_decode(
                ["(uint64,bytes32,uint96,int128,uint32,uint256,uint256,uint256,address[])"],
                payload,
            )
            ek_q = -int(tup[3])
            bribe = int(tup[6])
            min_net = int(tup[7])
            gas_used = 232_000
        elif sel == _SEL_EXEC_EKUBO_PACKED:
            _cfg, word0, word1 = abi_decode(["bytes32", "uint256", "uint256"], payload)
            ek_q = int(word0) & ((1 << 96) - 1)
            bribe = int(word0) >> 192
            min_net = (int(word1) >> 160) & ((1 << 64) - 1)
            gas_used = 225_950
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
            gas_used = 341_000
        elif sel == _SEL_EXEC_TWOHOP_PACKED:
            _cfg, _w0, w1, _w2, w3 = abi_decode(
                ["bytes32", "uint256", "uint256", "uint256", "uint256"], payload
            )
            th_q = int(w1) & ((1 << 96) - 1)
            bribe = int(w1) >> 192
            min_net = int(w3) >> 160
            gas_used = 334_495
        else:
            return False, "0xdeadbeef"

        total_reth = ek_q + th_q
        if total_reth <= 0:
            return False, "0x1f2a2005"
        eth_redeemed = (total_reth * _EXCHANGE_RATE_WAD) // WAD
        if eth_redeemed > reth_eth_avail:
            return False, "0x08c379a0"

        ek_cost = self._venue_eth_cost("ekubo", ek_q) if ek_q > 0 else 0
        th_cost = self._venue_eth_cost("twohop", th_q) if th_q > 0 else 0
        if ek_cost is None or th_cost is None:
            return False, "0x11111111"

        eth_owed = ek_cost + th_cost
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
            "th_q": th_q,
            "ek_cost": ek_cost,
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

    def _execute_raw_tx_in_block(
        self, raw_bytes: bytes, *, block_bf: int, tx_index: int, expected_tx_hash: str
    ) -> None:
        typed_tx = TypedTransaction.from_bytes(HexBytes(raw_bytes))
        tx_dict = typed_tx.as_dict()
        sender = normalize_address(Web3().eth.account.recover_transaction(raw_bytes))
        tx_nonce = int(tx_dict["nonce"])
        expected_nonce = self._nonces.get(sender, 0)
        assert tx_nonce == expected_nonce, f"nonce mismatch: {tx_nonce} != {expected_nonce}"
        self._nonces[sender] = expected_nonce + 1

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

        contract_address: str | None = None
        logs: list[dict[str, Any]] = []
        gas_used = 45_000

        if to_addr_opt is None:
            deployed = f"0x{self._next_deploy_idx:040x}"
            self._next_deploy_idx += 1
            self._code[deployed] = b"\x60\x80deployed"
            self._atomic_executor = deployed
            contract_address = deployed
            gas_used = 1_200_000
        elif to_addr_opt == self._atomic_executor and data[:4] in (
            _SEL_EXEC_EKUBO_PACKED,
            _SEL_EXEC_TWOHOP_PACKED,
            _SEL_EXEC_EKUBO,
            _SEL_EXEC_TWOHOP,
        ):
            ok, res = self._simulate_atomic_call(data)
            assert ok and isinstance(res, dict), f"atomic exec reverted: {res}"
            self._eth_balances[normalize_address(ROCKET_TOKEN_RETH_ADDRESS)] -= res["eth_redeemed"]
            self._eth_balances[to_addr_opt] = (
                self._eth_balances.get(to_addr_opt, 0) + res["net_after_bribe"]
            )
            self._eth_balances[self._coinbase] = (
                self._eth_balances.get(self._coinbase, 0) + res["bribe"]
            )
            gas_used = res["gas_used"]

            if res["is_twohop"]:
                self._twohop_used_reth += res["th_q"]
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
                self._ekubo_direct_used_reth += res["ek_q"]
                logs.append(
                    self._encode_ekubo_swap_log(
                        to_addr_opt, EKUBO_ETH_RETH_POOL_ID, res["ek_cost"], -res["ek_q"]
                    )
                )
            logs.append(
                self._encode_tokens_burned_log(to_addr_opt, res["total_reth"], res["eth_redeemed"])
            )

        self._eth_balances[sender] = self._eth_balances.get(sender, 0) - gas_used * block_bf
        self._receipts[expected_tx_hash] = {
            "transactionHash": expected_tx_hash,
            "blockNumber": hex(self._block_number),
            "blockHash": self._blocks[self._block_number]["hash"],
            "transactionIndex": hex(tx_index),
            "from": Web3.to_checksum_address(sender),
            "to": None if to_addr_opt is None else Web3.to_checksum_address(to_addr_opt),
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

    def _mine_pending_block(self) -> None:
        block_bf = (
            self._next_base_fee_wei if self._next_base_fee_wei is not None else self._base_fee_wei
        )
        self._next_base_fee_wei = None
        self._block_number += 1
        self._base_fee_wei = block_bf
        self._blocks[self._block_number] = self._make_block_obj(self._block_number, block_bf)
        queued = list(self._pending_raw_txs)
        self._pending_raw_txs.clear()
        if len(queued) == 2:
            self.mined_same_block_2tx_count += 1
        for idx, (tx_h, raw_b) in enumerate(queued):
            self._execute_raw_tx_in_block(
                raw_b, block_bf=block_bf, tx_index=idx, expected_tx_hash=tx_h
            )

    def make_request(self, method: RPCEndpoint, params: Any) -> RPCResponse:
        m = str(method)
        if m == "web3_clientVersion":
            return {"jsonrpc": "2.0", "id": 1, "result": "anvil/mock-osaka-dual-2tx"}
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
        if m == "evm_setAutomine":
            self._automine = bool(params[0])
            return {"jsonrpc": "2.0", "id": 1, "result": None}
        if m == "evm_mine":
            self._mine_pending_block()
            return {"jsonrpc": "2.0", "id": 1, "result": "0x0"}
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
                    "ekubo_direct_used_reth": self._ekubo_direct_used_reth,
                    "twohop_used_reth": self._twohop_used_reth,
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
            self._pending_raw_txs.clear()
            self._eth_balances = copy.deepcopy(snap["eth_balances"])
            self._reth_balances = copy.deepcopy(snap["reth_balances"])
            self._weth_balances = copy.deepcopy(snap["weth_balances"])
            self._wsteth_balances = copy.deepcopy(snap["wsteth_balances"])
            self._nonces = copy.deepcopy(snap["nonces"])
            self._blocks = copy.deepcopy(snap["blocks"])
            self._ekubo_direct_used_reth = snap["ekubo_direct_used_reth"]
            self._twohop_used_reth = snap["twohop_used_reth"]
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
                    "gasUsed": hex(225_000),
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
                return {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": "0x" + abi_encode(["uint256"], [self._atomic_max_bribe]).hex(),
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
        if m == "eth_sendRawTransaction":
            raw_bytes = bytes(HexBytes(params[0]))
            tx_hash = "0x" + keccak(raw_bytes).hex()
            self._pending_raw_txs.append((tx_hash, raw_bytes))
            if self._automine:
                self._mine_pending_block()
            return {"jsonrpc": "2.0", "id": 1, "result": tx_hash}
        if m == "eth_getTransactionReceipt":
            tx_h = str(params[0]).lower()
            return {"jsonrpc": "2.0", "id": 1, "result": self._receipts.get(tx_h)}
        raise AssertionError(f"unexpected RPC method in mock provider: {m}")


def _make_mock_w3(provider: _FakeDualDeep2txOsakaProvider) -> Web3:
    w3 = Web3(Web3.HTTPProvider(provider.endpoint_uri))
    w3.provider.make_request = provider.make_request  # type: ignore[method-assign]
    return w3


# ---------------------------------------------------------------------------
# 6. End-to-End Mocked Osaka Anvil Tests
# ---------------------------------------------------------------------------


def test_mocked_w3_e2e_24_48_72_eth_crossover_same_block_2tx_and_markdown() -> None:
    provider = _FakeDualDeep2txOsakaProvider(ekubo_enabled=True, twohop_enabled=True)
    w3 = _make_mock_w3(provider)

    report = run_dual_deep_2tx_osaka_drill_on_w3(
        w3,
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        artifacts_dir=_ARTIFACTS_DIR,
        surge_deposits_eth="24,48,72",
        sizing_grid_steps=10,
    )

    assert verify_dual_deep_2tx_osaka_drill_report(report) is True
    assert report["schema"] == DRILL_SCHEMA
    assert report["shadow_only"] is True
    assert report["real_state_only"] is False
    assert report["raw_signed_tx_redacted"] is True
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False
    assert report["all_surges_passed"] is True
    assert report["all_invariants_passed"] is True
    assert provider.mined_same_block_2tx_count == 3
    # 3 surges * (1 base revert + 3 per-strategy reverts) = 12 evm_revert calls!
    assert provider.revert_count == 12

    prov = report["fork_provenance"]
    assert prov["pool_disjointness_verified"] is True
    assert prov["ekubo_direct_pool_id"] != prov["wsteth_leg1_pool_id"]
    assert prov["ekubo_direct_pool_id"] != prov["wsteth_leg2_pool_id"]
    assert prov["counterfactual_only"] is True
    assert prov["counterfactual_1tx_gas_estimate"] == 395_000

    # Verify all 3 surges executed & passed with exact same-block 2-tx + 2 TokensBurned + 0-wei res.
    assert len(report["per_surge_results"]) == 3
    for surge in report["per_surge_results"]:
        assert surge["surge_passed"] is True
        st = surge["strategies"]
        ek = st[STRATEGY_EKUBO_DIRECT_1TX]
        ws = st[STRATEGY_WSTETH_TWO_HOP_1TX]
        du = st[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]

        assert ek["calldata_bytes"] == 100
        assert ek["gas_used"] == 225_950
        assert ek["tokens_burned_event_count"] == 1
        assert ek["zero_wei_residuals"] is True

        assert ws["calldata_bytes"] == 164
        assert ws["gas_used"] == 334_495
        assert ws["tokens_burned_event_count"] == 1
        assert ws["two_hop_conservation"]["wsteth_conservation_verified"] is True
        assert ws["zero_wei_residuals"] is True

        assert du["dual_split_executed"] is True
        assert du["passed"] is True
        assert du["same_block_verified"] is True
        assert du["consecutive_nonces_verified"] is True
        assert du["pool_disjointness_verified"] is True
        assert du["two_tokens_burned_verified"] is True
        assert du["tokens_burned_event_count"] == 2
        assert du["tx1_gas_used"] == 225_950
        assert du["tx2_gas_used"] == 334_495
        assert du["combined_gas_used"] == 560_445
        assert du["tx1_calldata_bytes"] == 100
        assert du["tx2_calldata_bytes"] == 164
        assert du["combined_calldata_bytes"] == 264
        assert du["tx1"]["block_number"] == du["tx2"]["block_number"]
        assert du["tx1"]["transaction_index"] == 0
        assert du["tx2"]["transaction_index"] == 1
        assert du["tx2"]["nonce"] == du["tx1"]["nonce"] + 1
        assert du["zero_wei_residuals"] is True
        assert du["counterfactual_1tx_gas_bound"]["counterfactual_only"] is True
        assert du["counterfactual_1tx_gas_bound"]["gas_savings_vs_2tx"] == 560_445 - 395_000

    # At 48 ETH & 72 ETH, dual_deep_sequential_2tx dominates ALL 5 base fees!
    s_48 = report["per_surge_results"][1]
    s_72 = report["per_surge_results"][2]
    for row in s_48["multi_base_fee_comparison"]:
        assert row["winner_strategy"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
        assert int(row["dual_2tx_gain_vs_best_single_wei"]) > 0
    for row in s_72["multi_base_fee_comparison"]:
        assert row["winner_strategy"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
        assert int(row["dual_2tx_gain_vs_best_single_wei"]) > 0

    summary = report["summary"]
    assert summary["dual_splits_executed_count"] == 3
    assert summary["dual_splits_passed_count"] == 3
    assert summary["dual_2tx_wins_count"] >= 10
    assert int(summary["max_dual_2tx_gain_vs_best_single_wei"]) > 0
    assert int(summary["max_counterfactual_1tx_gas_savings_wei"]) == (
        (560_445 - 395_000) * 2_000_000_000
    )
    for bf_s, crossover in summary["first_2tx_crossover_surge_eth_wei_by_base_fee"].items():
        assert bf_s in {str(b) for b in DEFAULT_BASE_FEES_WEI}
        assert crossover in {str(24 * WAD), str(48 * WAD)}

    # Pure-integer Markdown rendering
    md = render_dual_deep_2tx_osaka_drill_markdown(report)
    assert DRILL_SCHEMA in md
    assert report["report_sha256"] in md
    assert "counterfactual_only" in md
    for bf_label in ("0.05", "0.2", "0.5", "1.0", "2.0"):
        assert f"| `{bf_label}` |" in md


def test_mocked_w3_e2e_single_venue_degraded_cleanly_skips_dual_split() -> None:
    provider = _FakeDualDeep2txOsakaProvider(ekubo_enabled=True, twohop_enabled=False)
    w3 = _make_mock_w3(provider)

    report = run_dual_deep_2tx_osaka_drill_on_w3(
        w3,
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        artifacts_dir=_ARTIFACTS_DIR,
        surge_deposits_eth="24,48",
        sizing_grid_steps=8,
    )

    assert verify_dual_deep_2tx_osaka_drill_report(report) is True
    assert report["all_surges_passed"] is True
    assert report["all_invariants_passed"] is False  # 0 dual splits executed -> no same-block proof
    assert report["summary"]["dual_splits_executed_count"] == 0
    assert report["summary"]["dual_2tx_wins_count"] == 0
    for surge in report["per_surge_results"]:
        assert surge["strategies"][STRATEGY_EKUBO_DIRECT_1TX]["passed"] is True
        assert surge["strategies"][STRATEGY_WSTETH_TWO_HOP_1TX]["executed_on_fork"] is False
        du = surge["strategies"][STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
        assert du["dual_split_executed"] is False
        assert du["skip_reason"] is not None
        assert du["tx1"] is None
        assert du["tx2"] is None


# ---------------------------------------------------------------------------
# 7. Fail-Closed Tamper Matrix
# ---------------------------------------------------------------------------


def test_verify_dual_deep_2tx_report_tamper_matrix() -> None:
    provider = _FakeDualDeep2txOsakaProvider(ekubo_enabled=True, twohop_enabled=True)
    w3 = _make_mock_w3(provider)
    baseline = run_dual_deep_2tx_osaka_drill_on_w3(
        w3,
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        artifacts_dir=_ARTIFACTS_DIR,
        surge_deposits_eth="24,48",
        sizing_grid_steps=8,
    )
    assert verify_dual_deep_2tx_osaka_drill_report(baseline) is True

    # Raw digest mismatch without reseal
    bad_hash = copy.deepcopy(baseline)
    bad_hash["report_sha256"] = "0" * 64
    assert verify_dual_deep_2tx_osaka_drill_report(bad_hash) is False

    # Resealed semantic tamper cases (EVERY ONE must fail closed!)
    def _mutate(fn: Any) -> dict[str, Any]:
        doc = copy.deepcopy(baseline)
        fn(doc)
        return _reseal_report(doc)

    tamper_cases = [
        _mutate(lambda d: d.update({"schema": "oasis.reth-dual-deep-2tx-osaka-drill.v99"})),
        _mutate(lambda d: d.update({"execution_eligible": True})),
        _mutate(lambda d: d.update({"release_permitted": True})),
        _mutate(lambda d: d.update({"promotion_evaluated": True})),
        _mutate(lambda d: d.update({"counts_toward_direct_5bps_gate": True})),
        _mutate(lambda d: d.update({"real_state_only": True})),
        _mutate(lambda d: d.update({"shadow_only": False})),
        _mutate(lambda d: d.update({"raw_signed_tx_redacted": False})),
        _mutate(lambda d: d["fork_provenance"].update({"chain_id": 8453})),
        _mutate(lambda d: d["fork_provenance"].update({"pool_disjointness_verified": False})),
        _mutate(
            lambda d: d["fork_provenance"].update(
                {"wsteth_leg1_pool_id": d["fork_provenance"]["ekubo_direct_pool_id"]}
            )
        ),
        _mutate(lambda d: d["fork_provenance"].update({"counterfactual_only": False})),
        _mutate(lambda d: d["fork_provenance"].update({"bribe_share_bps": 9000.5})),
        _mutate(
            lambda d: d["per_surge_results"][0]["strategies"][
                STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
            ].update({"combined_gas_used": 999_999})
        ),
        _mutate(
            lambda d: d["per_surge_results"][0]["strategies"][STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX][
                "tx2"
            ].update({"block_number": 99_999_999})
        ),
        _mutate(
            lambda d: d["per_surge_results"][0]["strategies"][STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX][
                "tx2"
            ].update({"nonce": 99})
        ),
        _mutate(
            lambda d: d["per_surge_results"][0]["strategies"][
                STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
            ].update({"tokens_burned_event_count": 1})
        ),
        _mutate(
            lambda d: d["per_surge_results"][0]["strategies"][STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX][
                "residuals_wei"
            ].update({"executor_eth": "1"})
        ),
        _mutate(
            lambda d: d["per_surge_results"][0]["strategies"][STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX][
                "counterfactual_1tx_gas_bound"
            ].update({"counterfactual_only": False})
        ),
        _mutate(
            lambda d: d["per_surge_results"][0]["multi_base_fee_comparison"][0].update(
                {"winner_strategy": WINNER_NONE_PROFITABLE}
            )
        ),
        _mutate(lambda d: d["summary"].update({"dual_2tx_wins_count": 0})),
        _mutate(lambda d: d["summary"].update({"counterfactual_only": False})),
        _mutate(lambda d: d.update({"all_invariants_passed": False})),
    ]
    for case in tamper_cases:
        assert verify_dual_deep_2tx_osaka_drill_report(case) is False
        with pytest.raises(ValueError, match="unverified"):
            render_dual_deep_2tx_osaka_drill_markdown(case)


# ---------------------------------------------------------------------------
# 8. CLI main() Integration Test
# ---------------------------------------------------------------------------


def test_cli_main_writes_verified_json_and_markdown_and_refuses_overwrite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    provider = _FakeDualDeep2txOsakaProvider(ekubo_enabled=True, twohop_enabled=True)
    w3 = _make_mock_w3(provider)
    baseline = run_dual_deep_2tx_osaka_drill_on_w3(
        w3,
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        artifacts_dir=_ARTIFACTS_DIR,
        surge_deposits_eth="24,48",
        sizing_grid_steps=8,
    )

    def _fake_runner(**kwargs: Any) -> dict[str, Any]:
        out_p: Path = kwargs["out_path"]
        md_p: Path | None = kwargs["markdown_out_path"]
        write_exclusive_canonical_json(out_p, baseline)
        if md_p is not None:
            write_exclusive_markdown(md_p, render_dual_deep_2tx_osaka_drill_markdown(baseline))
        return baseline

    monkeypatch.setattr(drill_mod, "run_dual_deep_2tx_osaka_drill", _fake_runner)

    out_json = tmp_path / "dual_2tx.json"
    out_md = tmp_path / "dual_2tx.md"
    rc = main(["--out", str(out_json), "--markdown-out", str(out_md)])
    assert rc == 0
    stdout_doc = json.loads(capsys.readouterr().out)
    assert stdout_doc["schema"] == DRILL_SCHEMA
    assert stdout_doc["report_sha256"] == baseline["report_sha256"]
    assert stdout_doc["all_invariants_passed"] is True
    assert stdout_doc["real_state_only"] is False
    assert stdout_doc["raw_signed_tx_redacted"] is True
    assert stdout_doc["execution_eligible"] is False

    loaded = json.loads(out_json.read_text(encoding="utf-8"))
    assert verify_dual_deep_2tx_osaka_drill_report(loaded) is True
    assert DRILL_SCHEMA in out_md.read_text(encoding="utf-8")

    # Refuses overwrite cleanly (exit code 2)
    rc2 = main(["--out", str(out_json)])
    assert rc2 == 2
    assert "error:" in capsys.readouterr().err

    # Also verify compute_drill_summary matches baseline summary identically.
    recomp = compute_drill_summary(
        per_surge_results=baseline["per_surge_results"],
        base_fees_wei=DEFAULT_BASE_FEES_WEI,
        counterfactual_1tx_gas_estimate=DEFAULT_COUNTERFACTUAL_1TX_GAS_ESTIMATE,
    )
    assert recomp == baseline["summary"]
    assert set(STRATEGY_NAMES) == {
        STRATEGY_EKUBO_DIRECT_1TX,
        STRATEGY_WSTETH_TWO_HOP_1TX,
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
    }


# ---------------------------------------------------------------------------
# 9. Wave 61: Zero Min-Leg Floor & Forwarded Shadow-Parity Parameter Alignment
# ---------------------------------------------------------------------------


def test_min_dual_leg_zero_and_shadow_parity_params_validation_and_e2e() -> None:
    """Drill accepts min_dual_leg_reth_wei=0 (effective 1 wei), grid<=100, slippage & tick-gas."""
    # 1. Standalone CLI default remains 0.1 rETH, while explicit 0 & parity flags parse cleanly.
    parser = build_arg_parser()
    defaults = parser.parse_args(["--out", "reports/default.json"])
    assert defaults.min_dual_leg_reth_wei == DEFAULT_MIN_DUAL_LEG_RETH_WEI == 10**17
    assert defaults.slippage_bps == 0
    assert defaults.ekubo_per_crossed_tick_gas == 0
    assert defaults.wsteth_per_crossed_tick_gas == 0

    custom_zero = parser.parse_args(
        [
            "--min-dual-leg-reth-wei",
            "0",
            "--sizing-grid-steps",
            "80",
            "--slippage-bps",
            "25",
            "--ekubo-per-crossed-tick-gas",
            "3305",
            "--wsteth-per-crossed-tick-gas",
            "3305",
            "--out",
            "reports/zero_floor.json",
        ]
    )
    assert custom_zero.min_dual_leg_reth_wei == 0
    assert custom_zero.sizing_grid_steps == 80
    assert custom_zero.slippage_bps == 25
    assert custom_zero.ekubo_per_crossed_tick_gas == 3_305
    assert custom_zero.wsteth_per_crossed_tick_gas == 3_305

    # 2. Parameter validation accepts 0 floor, grid 4..100, slippage 0..500, tick gas >= 0.
    base_kwargs: dict[str, Any] = {
        "anvil_backend": "local",
        "hardfork": "osaka",
        "fork_url": "https://eth.drpc.org",
        "fork_block": 26_759_050,
        "surge_deposits_eth": "16,24,28",
        "base_fees_gwei": "0.05,0.2",
        "bribe_wei": 100_000_000_000_000,
        "bribe_share_bps": 9_000,
        "execution_base_fee_wei": 200_000_000,
        "sizing_grid_steps": 80,
        "min_dual_leg_reth_wei": 0,
        "slippage_bps": 25,
        "ekubo_per_crossed_tick_gas": 3_305,
        "wsteth_per_crossed_tick_gas": 3_305,
    }
    validated = validate_dual_deep_2tx_params(**base_kwargs)
    assert validated["min_dual_leg_reth_wei"] == 0
    assert validated["sizing_grid_steps"] == 80
    assert validated["slippage_bps"] == 25
    assert validated["ekubo_per_crossed_tick_gas"] == 3_305
    assert validated["wsteth_per_crossed_tick_gas"] == 3_305

    with pytest.raises(ValueError, match="min_dual_leg_reth_wei"):
        validate_dual_deep_2tx_params(**{**base_kwargs, "min_dual_leg_reth_wei": -1})
    with pytest.raises(ValueError, match="slippage_bps"):
        validate_dual_deep_2tx_params(**{**base_kwargs, "slippage_bps": 501})
    with pytest.raises(ValueError, match="sizing_grid_steps"):
        validate_dual_deep_2tx_params(**{**base_kwargs, "sizing_grid_steps": 101})
    with pytest.raises(TypeError, match="strict int"):
        validate_dual_deep_2tx_params(**{**base_kwargs, "ekubo_per_crossed_tick_gas": True})

    # 3. Optimizer with min_leg_reth_wei=0 allows sub-0.1 rETH leg without failing on 1-wei dust.
    def _dust_sensitive_ek(q: int) -> AtomicVenueQuote:
        redeemed = (q * _EXCHANGE_RATE_WAD) // WAD
        spread = 0 if q < 10**12 else (q * 250) // 10_000 - (q * q * 5) // (10_000 * WAD)
        return AtomicVenueQuote(
            feasible=True,
            positive_spread=spread > 0,
            reth_out_wei=q,
            eth_in_wei=redeemed - spread,
            eth_redeemed_wei=redeemed,
            gross_spread_wei=spread,
        )

    def _dust_sensitive_ws(q: int) -> AtomicVenueQuote:
        redeemed = (q * _EXCHANGE_RATE_WAD) // WAD
        spread = 0 if q < 10**12 else (q * 200) // 10_000 - (q * q * 4) // (10_000 * WAD)
        return AtomicVenueQuote(
            feasible=True,
            positive_spread=spread > 0,
            reth_out_wei=q,
            eth_in_wei=redeemed - spread,
            eth_redeemed_wei=redeemed,
            gross_spread_wei=spread,
        )

    plan_zero_floor = optimize_dual_deep_split_exact_out(
        quote_ekubo=_dust_sensitive_ek,
        quote_twohop=_dust_sensitive_ws,
        max_reth_wei=2 * 10**17,  # 0.2 rETH total -> 0.1 rETH floor leaves only 1 split point
        min_leg_reth_wei=0,
        grid_steps=10,
        ekubo_single_best=_dust_sensitive_ek(2 * 10**17),
        twohop_single_best=_dust_sensitive_ws(2 * 10**17),
    )
    assert plan_zero_floor.feasible is True
    assert plan_zero_floor.q_ek_split_wei >= 1
    assert plan_zero_floor.q_ws_split_wei >= 1
    assert plan_zero_floor.q_ek_split_wei + plan_zero_floor.q_ws_split_wei <= 2 * 10**17

    # 4. E2E mocked Osaka fork with min_dual_leg_reth_wei=0 + 16,24,28 ETH crossover passes BOTH
    #    drill verifier AND multiblock/monitor input verifier ("1" effective floor, NOT 0.1 rETH).
    provider = _FakeDualDeep2txOsakaProvider(ekubo_enabled=True, twohop_enabled=True)
    w3 = _make_mock_w3(provider)
    report_zero = run_dual_deep_2tx_osaka_drill_on_w3(
        w3,
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        artifacts_dir=_ARTIFACTS_DIR,
        surge_deposits_eth="16,24,28",
        sizing_grid_steps=12,
        min_dual_leg_reth_wei=0,
        slippage_bps=25,
        ekubo_per_crossed_tick_gas=3_305,
        wsteth_per_crossed_tick_gas=3_305,
    )
    assert report_zero["fork_provenance"]["min_dual_leg_reth_wei"] == "1"
    assert report_zero["fork_provenance"]["sizing_grid_steps"] == 12
    assert verify_dual_deep_2tx_osaka_drill_report(report_zero) is True
    assert verify_input_dual_deep_2tx_drill_report(report_zero) is True
