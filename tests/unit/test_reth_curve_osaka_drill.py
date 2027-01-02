"""Unit, tamper-matrix, mocked-Osaka-Anvil E2E, and CLI tests for Curve Osaka gas drill."""

import ast
import copy
import json
import os
import threading
from collections.abc import Callable, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import decode as abi_decode
from eth_hash.auto import keccak

from oasis_agent import commands
from oasis_agent.fastpath import reth_curve_osaka_drill as mod
from oasis_agent.fastpath import reth_curve_venues as curve_mod
from oasis_agent.fastpath.reth_saturn_unlock_calendar import strict_json_loads
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts import run_reth_curve_osaka_drill as cli

WAD = 10**18
GWEI = 10**9

FORK_BLOCK = 26_762_000
FORK_BLOCK_HASH = "0x" + "11" * 32
FORK_PARENT_HASH = "0x" + "22" * 32
FORK_TIMESTAMP = 1_798_900_000
FORK_BASE_FEE_WEI = 250_000_000  # 0.25 Gwei
RETH_RATE_WAD = 1_179_000_000_000_000_000  # 1.179 ETH / rETH
STETH_PER_TOKEN_WAD = 1_228_500_000_000_000_000  # 1.2285 ETH / wstETH
CURVE_WSTETH_RESERVE_WEI = 24_820_000_000_000_000_000
CURVE_RETH_RESERVE_WEI = 47_340_000_000_000_000_000
DONOR_WSTETH_BALANCE_WEI = 1_250_000 * WAD

# Concave pure-integer Curve CryptoSwap curve for deterministic get_dy / exchange outputs.
# At 56 ETH (~45.58 wstETH), output (~43.80 rETH) exceeds 90% of 47.34 rETH reserve (42.606 rETH),
# so CurveLadderOracle safely caps at max_safe_size_eth = 28 while EVM still executes 56 ETH.
CURVE_RETH_OUT_BY_SIZE_ETH: dict[int, int] = {
    1: 847_200_000_000_000_000,
    5: 4_224_000_000_000_000_000,
    10: 8_405_000_000_000_000_000,
    24: 19_920_000_000_000_000_000,
    28: 23_120_000_000_000_000_000,
    56: 43_800_000_000_000_000_000,
}


def _assert_no_floats(obj: object) -> None:
    assert type(obj) is not float
    if isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_floats(k)
            _assert_no_floats(v)
    elif isinstance(obj, list | tuple):
        for item in obj:
            _assert_no_floats(item)


def _reseal(report: dict[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def _u256_hex(val: int) -> str:
    return "0x" + val.to_bytes(32, "big").hex()


def _addr_hex(addr: str) -> str:
    return "0x" + (b"\x00" * 12 + bytes.fromhex(addr[2:])).hex()


def _eth_value_for_reth(reth_wei: int, rate_wad: int = RETH_RATE_WAD) -> int:
    return (reth_wei * rate_wad) // WAD


def _make_curve_venues_report(
    *,
    block_number: int = FORK_BLOCK,
    block_hash: str = FORK_BLOCK_HASH,
    parent_hash: str = FORK_PARENT_HASH,
    steth_per_token_wad: int = STETH_PER_TOKEN_WAD,
    reth_rate_wad: int = RETH_RATE_WAD,
    wsteth_crypto_quotes: Mapping[int, int | None] | None = None,
) -> dict[str, Any]:
    """Build a verified ``oasis.reth-curve-venues-probe.v1`` report."""
    quotes_map = dict(CURVE_RETH_OUT_BY_SIZE_ETH)
    if wsteth_crypto_quotes is not None:
        quotes_map = dict(wsteth_crypto_quotes)  # type: ignore[arg-type]

    defaults: dict[str, tuple[int, int, int, Mapping[int, int | None]]] = {
        "curve_weth_reth_ng": (
            940_000_000_000_000_000,
            4_520_000_000_000_000_000,
            1_000_000,
            {1: 847_900_000_000_000_000, 5: 4_200_000_000_000_000_000},
        ),
        "curve_weth_reth_crypto": (
            12_510_000_000_000_000_000,
            13_790_000_000_000_000_000,
            4_870_000,
            {1: 847_500_000_000_000_000, 5: 4_215_000_000_000_000_000},
        ),
        "curve_reth_wsteth_stable": (
            53_550_000_000_000_000_000,
            10_040_000_000_000_000_000,
            4_000_000,
            {1: 847_600_000_000_000_000, 5: 4_232_000_000_000_000_000},
        ),
        "curve_wsteth_reth_crypto": (
            CURVE_WSTETH_RESERVE_WEI,
            CURVE_RETH_RESERVE_WEI,
            6_890_000,
            quotes_map,
        ),
    }

    pools: dict[str, dict[str, Any]] = {}
    for spec in curve_mod.CANONICAL_CURVE_POOLS:
        bal0, bal1, fee_raw, qmap = defaults[spec.pool_key]
        quotes_dict: dict[str, dict[str, Any]] = {}
        for size_eth in curve_mod.DEFAULT_SIZE_LADDER_ETH:
            in_wei = (
                size_eth * WAD
                if spec.leg_role == curve_mod.ROLE_DIRECT_WETH_RETH
                else curve_mod.compute_wsteth_input_wei(size_eth, steth_per_token_wad)
            )
            out_wei = qmap.get(size_eth)
            if out_wei is None:
                quotes_dict[str(size_eth)] = {
                    "input_amount_wei": str(in_wei),
                    "quotable": False,
                    "reth_out_wei": None,
                    "quote_unavailable_reason": curve_mod.QUOTE_UNAVAILABLE_REVERTED,
                }
            else:
                quotes_dict[str(size_eth)] = {
                    "input_amount_wei": str(in_wei),
                    "quotable": True,
                    "reth_out_wei": str(out_wei),
                    "quote_unavailable_reason": None,
                }
        pools[spec.pool_key] = {
            "address": spec.address,
            "coin0_address": spec.expected_coins[0],
            "coin1_address": spec.expected_coins[1],
            "balance0_wei": str(bal0),
            "balance1_wei": str(bal1),
            "fee_raw": str(fee_raw),
            "quotes_by_size_eth": quotes_dict,
        }

    snapshot = {
        "chain_id": mod.CHAIN_ID,
        "block_number": block_number,
        "block_hash": block_hash,
        "parent_hash": parent_hash,
        "block_timestamp": FORK_TIMESTAMP,
        "base_fee_wei": str(FORK_BASE_FEE_WEI),
        "reth_exchange_rate_wad": str(reth_rate_wad),
        "steth_per_token_wad": str(steth_per_token_wad),
        "size_ladder_eth": list(curve_mod.DEFAULT_SIZE_LADDER_ETH),
        "pools": pools,
    }
    report = curve_mod.build_reth_curve_venues_probe_report(snapshot=snapshot)
    assert curve_mod.verify_reth_curve_venues_probe_report(report)
    return report


def _make_observations(
    *,
    sizes_eth: Sequence[int] = mod.DEFAULT_DRILL_SIZES_ETH,
    approve_gas: int = 46_200,
    exchange_gas_base: int = 192_000,
    exchange_gas_step: int = 1_500,
    burn_gas: int = 74_500,
    drift_wei_by_size: Mapping[int, int] | None = None,
    burn_drift_wei_by_size: Mapping[int, int] | None = None,
    failed_sizes: Mapping[int, str] | None = None,
    custom_reth_out: Mapping[int, int] | None = None,
) -> list[mod.CurveSizeDrillObservation]:
    out: list[mod.CurveSizeDrillObservation] = []
    for idx, size_eth in enumerate(sizes_eth):
        dx = mod.compute_curve_size_dx_wsteth_wei(size_eth, STETH_PER_TOKEN_WAD)
        if failed_sizes and size_eth in failed_sizes:
            out.append(
                mod.CurveSizeDrillObservation(
                    size_eth=size_eth,
                    dx_wsteth_wei=dx,
                    executed=False,
                    get_dy_reth_wei=CURVE_RETH_OUT_BY_SIZE_ETH.get(size_eth),
                    wsteth_approve_gas_used=approve_gas,
                    revert_reason=failed_sizes[size_eth],
                )
            )
            continue
        get_dy = (
            custom_reth_out[size_eth]
            if custom_reth_out and size_eth in custom_reth_out
            else CURVE_RETH_OUT_BY_SIZE_ETH[size_eth]
        )
        drift = 0 if not drift_wei_by_size else drift_wei_by_size.get(size_eth, 0)
        evm_out = get_dy + drift
        eth_val = _eth_value_for_reth(evm_out)
        burn_drift = 0 if not burn_drift_wei_by_size else burn_drift_wei_by_size.get(size_eth, 0)
        out.append(
            mod.CurveSizeDrillObservation(
                size_eth=size_eth,
                dx_wsteth_wei=dx,
                executed=True,
                get_dy_reth_wei=get_dy,
                evm_actual_reth_out_wei=evm_out,
                wsteth_approve_gas_used=approve_gas,
                curve_exchange_gas_used=exchange_gas_base + idx * exchange_gas_step,
                reth_burn_gas_used=burn_gas,
                reth_get_eth_value_wei=eth_val,
                evm_eth_redeemed_wei=eth_val + burn_drift,
                caller_reth_residual_wei=0,
            )
        )
    return out


def _make_report(
    *,
    capture_mode: str = mod.CAPTURE_MODE_OFFLINE_FIXTURE,
    anvil_backend: str = mod.ANVIL_BACKEND_OFFLINE,
    fork_url_redacted: str | None = None,
    offline_fixture_file_sha256: str | None = "aa" * 32,
    ekubo_first_hop_overhead_gas: int = mod.DEFAULT_EKUBO_FIRST_HOP_OVERHEAD_GAS,
    observations: Sequence[mod.CurveSizeDrillObservation] | None = None,
    curve_venues_report: Mapping[str, Any] | None = None,
    curve_venues_file_sha256: str | None = None,
) -> dict[str, Any]:
    obs = _make_observations() if observations is None else observations
    return mod.build_reth_curve_osaka_drill_report(
        capture_mode=capture_mode,
        anvil_backend=anvil_backend,
        hardfork=mod.DEFAULT_HARDFORK,
        chain_id=mod.CHAIN_ID,
        fork_block_number=FORK_BLOCK,
        fork_block_hash=FORK_BLOCK_HASH,
        fork_parent_hash=FORK_PARENT_HASH,
        fork_block_timestamp=FORK_TIMESTAMP,
        fork_base_fee_wei=FORK_BASE_FEE_WEI,
        coin0_address=mod.WSTETH_ADDRESS,
        coin1_address=mod.RETH_ADDRESS,
        curve_wsteth_reserve_wei=CURVE_WSTETH_RESERVE_WEI,
        curve_reth_reserve_wei=CURVE_RETH_RESERVE_WEI,
        steth_per_token_wad=STETH_PER_TOKEN_WAD,
        reth_exchange_rate_wad=RETH_RATE_WAD,
        donor_wsteth_balance_wei=DONOR_WSTETH_BALANCE_WEI,
        observations=obs,
        ekubo_first_hop_overhead_gas=ekubo_first_hop_overhead_gas,
        fork_url_redacted=fork_url_redacted,
        offline_fixture_file_sha256=offline_fixture_file_sha256,
        curve_venues_report=curve_venues_report,
        curve_venues_file_sha256=curve_venues_file_sha256,
    )


def _write_json(path: Path, payload: Mapping[str, Any]) -> Path:
    path.write_bytes(canonical_json(payload) + b"\n")
    return path


class _MockLoopbackAnvil:
    """Stateful pure-integer mock of local loopback Osaka Anvil JSON-RPC."""

    def __init__(
        self,
        *,
        chain_id: int = mod.CHAIN_ID,
        block_number: int = FORK_BLOCK,
        block_hash: str = FORK_BLOCK_HASH,
        coin0: str = mod.WSTETH_ADDRESS,
        coin1: str = mod.RETH_ADDRESS,
        caller_code: bytes = b"",
        donor_wsteth_balance: int = DONOR_WSTETH_BALANCE_WEI,
        approve_gas: int = 46_200,
        exchange_gas: int = 195_000,
        burn_gas: int = 75_000,
        effective_gas_price_wei: int = FORK_BASE_FEE_WEI,
        revert_exchange_sizes_dx: frozenset[int] = frozenset(),
        rpc_error_exchange_sizes_dx: frozenset[int] = frozenset(),
        revert_burn_sizes_reth: frozenset[int] = frozenset(),
        evm_out_drift_wei: int = 0,
    ) -> None:
        self.chain_id = chain_id
        self.block_number = block_number
        self.block_hash = block_hash
        self.coin0 = coin0
        self.coin1 = coin1
        self.caller_code = caller_code
        self.approve_gas = approve_gas
        self.exchange_gas = exchange_gas
        self.burn_gas = burn_gas
        self.effective_gas_price_wei = effective_gas_price_wei
        self.revert_exchange_sizes_dx = revert_exchange_sizes_dx
        self.rpc_error_exchange_sizes_dx = rpc_error_exchange_sizes_dx
        self.revert_burn_sizes_reth = revert_burn_sizes_reth
        self.evm_out_drift_wei = evm_out_drift_wei

        self.dx_to_reth: dict[int, int] = {
            mod.compute_curve_size_dx_wsteth_wei(sz, STETH_PER_TOKEN_WAD): out
            for sz, out in CURVE_RETH_OUT_BY_SIZE_ETH.items()
        }
        self.state: dict[str, Any] = {
            "eth": {
                mod.DEFAULT_WSTETH_DONOR_ADDRESS: 1 * WAD,
                mod.DEFAULT_DRILL_CALLER_ADDRESS: 0,
                mod.RETH_ADDRESS: 2 * WAD,
            },
            "wsteth": {
                mod.DEFAULT_WSTETH_DONOR_ADDRESS: donor_wsteth_balance,
                mod.DEFAULT_DRILL_CALLER_ADDRESS: 0,
                mod.CURVE_WSTETH_RETH_CRYPTO_ADDRESS: CURVE_WSTETH_RESERVE_WEI,
            },
            "reth": {
                mod.DEFAULT_DRILL_CALLER_ADDRESS: 0,
                mod.CURVE_WSTETH_RETH_CRYPTO_ADDRESS: CURVE_RETH_RESERVE_WEI,
            },
            "allowances": {},
            "impersonated": set(),
            "receipts": {},
            "tx_seq": 0,
        }
        self.snapshots: dict[str, dict[str, Any]] = {}
        self.snap_seq = 0
        self.impersonate_calls: list[str] = []
        self.stop_impersonate_calls: list[str] = []
        self.revert_count = 0

    def _quote_dx(self, dx: int) -> int:
        if dx in self.dx_to_reth:
            return self.dx_to_reth[dx]
        # Deterministic fallback proportional quote.
        return (dx * STETH_PER_TOKEN_WAD) // RETH_RATE_WAD

    def __call__(self, method: str, params: Sequence[Any]) -> Any:
        if method == "eth_chainId":
            return hex(self.chain_id)
        if method == "eth_getBlockByNumber":
            return {
                "number": hex(self.block_number),
                "hash": self.block_hash,
                "parentHash": FORK_PARENT_HASH,
                "timestamp": hex(FORK_TIMESTAMP),
                "baseFeePerGas": hex(FORK_BASE_FEE_WEI),
            }
        if method == "eth_getCode":
            addr = str(params[0]).lower()
            if addr == mod.DEFAULT_DRILL_CALLER_ADDRESS:
                return "0x" + self.caller_code.hex()
            return "0x6000"
        if method == "eth_getBalance":
            addr = str(params[0]).lower()
            return hex(int(self.state["eth"].get(addr, 0)))
        if method == "anvil_setBalance":
            addr = str(params[0]).lower()
            self.state["eth"][addr] = int(str(params[1]), 16)
            return None
        if method == "anvil_impersonateAccount":
            addr = str(params[0]).lower()
            self.state["impersonated"].add(addr)
            self.impersonate_calls.append(addr)
            return None
        if method == "anvil_stopImpersonatingAccount":
            addr = str(params[0]).lower()
            self.state["impersonated"].discard(addr)
            self.stop_impersonate_calls.append(addr)
            return None
        if method == "evm_snapshot":
            self.snap_seq += 1
            sid = hex(self.snap_seq)
            self.snapshots[sid] = copy.deepcopy(self.state)
            return sid
        if method == "evm_revert":
            sid = str(params[0])
            if sid not in self.snapshots:
                return False
            self.state = copy.deepcopy(self.snapshots.pop(sid))
            self.revert_count += 1
            return True
        if method == "eth_call":
            tx = params[0]
            to = str(tx["to"]).lower()
            raw = bytes.fromhex(str(tx["data"])[2:])
            sel, payload = raw[:4], raw[4:]
            return self._handle_eth_call(to, sel, payload)
        if method == "eth_sendTransaction":
            tx = params[0]
            return self._handle_send_tx(tx)
        if method == "eth_getTransactionReceipt":
            tx_hash = str(params[0]).lower()
            return self.state["receipts"].get(tx_hash)
        raise cli.LoopbackAnvilRpcError(method, f"unsupported mock method {method}")

    def _handle_eth_call(self, to: str, sel: bytes, payload: bytes) -> str:
        if to == mod.CURVE_WSTETH_RETH_CRYPTO_ADDRESS:
            if sel == mod.SEL_COINS:
                (idx,) = abi_decode(["uint256"], payload)
                return _addr_hex(self.coin0 if idx == 0 else self.coin1)
            if sel == mod.SEL_BALANCES:
                (idx,) = abi_decode(["uint256"], payload)
                return _u256_hex(CURVE_WSTETH_RESERVE_WEI if idx == 0 else CURVE_RETH_RESERVE_WEI)
            if sel == mod.SEL_GET_DY_UINT256:
                i, j, dx = abi_decode(["uint256", "uint256", "uint256"], payload)
                if i != 0 or j != 1:
                    raise cli.LoopbackAnvilRpcError("eth_call", "invalid coin indices")
                return _u256_hex(self._quote_dx(dx))
        if to == mod.WSTETH_ADDRESS:
            if sel == mod.SEL_STETH_PER_TOKEN:
                return _u256_hex(STETH_PER_TOKEN_WAD)
            if sel == mod.SEL_BALANCE_OF:
                (acct,) = abi_decode(["address"], payload)
                return _u256_hex(int(self.state["wsteth"].get(acct.lower(), 0)))
        if to == mod.RETH_ADDRESS:
            if sel == mod.SEL_GET_EXCHANGE_RATE:
                return _u256_hex(RETH_RATE_WAD)
            if sel == mod.SEL_BALANCE_OF:
                (acct,) = abi_decode(["address"], payload)
                return _u256_hex(int(self.state["reth"].get(acct.lower(), 0)))
            if sel == mod.SEL_GET_ETH_VALUE:
                (amt,) = abi_decode(["uint256"], payload)
                return _u256_hex(_eth_value_for_reth(amt))
        raise cli.LoopbackAnvilRpcError("eth_call", f"unhandled call to={to} sel={sel.hex()}")

    def _record_receipt(self, *, status: int, gas_used: int) -> str:
        self.state["tx_seq"] += 1
        tx_hash = "0x" + f"{self.state['tx_seq']:064x}"
        self.state["receipts"][tx_hash] = {
            "transactionHash": tx_hash,
            "status": hex(status),
            "gasUsed": hex(gas_used),
            "effectiveGasPrice": hex(self.effective_gas_price_wei),
            "blockNumber": hex(self.block_number + self.state["tx_seq"]),
        }
        return tx_hash

    def _handle_send_tx(self, tx: Mapping[str, Any]) -> str:
        sender = str(tx["from"]).lower()
        to = str(tx["to"]).lower()
        if sender not in self.state["impersonated"]:
            raise cli.LoopbackAnvilRpcError("eth_sendTransaction", "sender not impersonated")
        raw = bytes.fromhex(str(tx["data"])[2:])
        sel, payload = raw[:4], raw[4:]

        if to == mod.WSTETH_ADDRESS and sel == mod.SEL_TRANSFER:
            recipient, amt = abi_decode(["address", "uint256"], payload)
            rec_l = recipient.lower()
            if self.state["wsteth"].get(sender, 0) < amt:
                return self._record_receipt(status=0, gas_used=35_000)
            self.state["wsteth"][sender] -= amt
            self.state["wsteth"][rec_l] = self.state["wsteth"].get(rec_l, 0) + amt
            self.state["eth"][sender] -= 52_000 * self.effective_gas_price_wei
            return self._record_receipt(status=1, gas_used=52_000)

        if to == mod.WSTETH_ADDRESS and sel == mod.SEL_APPROVE:
            spender, amt = abi_decode(["address", "uint256"], payload)
            self.state["allowances"][(sender, spender.lower())] = amt
            self.state["eth"][sender] -= self.approve_gas * self.effective_gas_price_wei
            return self._record_receipt(status=1, gas_used=self.approve_gas)

        if to == mod.CURVE_WSTETH_RETH_CRYPTO_ADDRESS and sel == mod.SEL_EXCHANGE_UINT256:
            i, j, dx, min_dy = abi_decode(["uint256", "uint256", "uint256", "uint256"], payload)
            if dx in self.rpc_error_exchange_sizes_dx:
                raise cli.LoopbackAnvilRpcError(
                    "eth_sendTransaction", "execution reverted: Curve exchange failed"
                )
            if (
                i != 0
                or j != 1
                or dx in self.revert_exchange_sizes_dx
                or self.state["allowances"].get((sender, to), 0) < dx
                or self.state["wsteth"].get(sender, 0) < dx
            ):
                self.state["eth"][sender] -= 85_000 * self.effective_gas_price_wei
                return self._record_receipt(status=0, gas_used=85_000)
            dy = self._quote_dx(dx) + self.evm_out_drift_wei
            if dy < min_dy:
                return self._record_receipt(status=0, gas_used=85_000)
            self.state["wsteth"][sender] -= dx
            self.state["reth"][sender] = self.state["reth"].get(sender, 0) + dy
            self.state["eth"][sender] -= self.exchange_gas * self.effective_gas_price_wei
            return self._record_receipt(status=1, gas_used=self.exchange_gas)

        if to == mod.RETH_ADDRESS and sel == mod.SEL_BURN:
            (amt,) = abi_decode(["uint256"], payload)
            if amt in self.revert_burn_sizes_reth or self.state["reth"].get(sender, 0) < amt:
                self.state["eth"][sender] -= 42_000 * self.effective_gas_price_wei
                return self._record_receipt(status=0, gas_used=42_000)
            eth_out = _eth_value_for_reth(amt)
            if self.state["eth"].get(mod.RETH_ADDRESS, 0) < eth_out:
                self.state["eth"][sender] -= 42_000 * self.effective_gas_price_wei
                return self._record_receipt(status=0, gas_used=42_000)
            self.state["reth"][sender] -= amt
            self.state["eth"][mod.RETH_ADDRESS] -= eth_out
            self.state["eth"][sender] = (
                self.state["eth"][sender] + eth_out - self.burn_gas * self.effective_gas_price_wei
            )
            return self._record_receipt(status=1, gas_used=self.burn_gas)

        raise cli.LoopbackAnvilRpcError("eth_sendTransaction", f"unhandled tx to={to}")


# ---------------------------------------------------------------------------
# 1. Canonical Addresses, Dynamic Selectors, ABI Codecs & Validators
# ---------------------------------------------------------------------------


def test_canonical_addresses_and_dynamic_selectors() -> None:
    assert mod.CURVE_WSTETH_RETH_CRYPTO_ADDRESS == "0x2570f1bd5d2735314fc102eb12fc1afe9e6e7193"
    assert mod.WSTETH_ADDRESS == "0x7f39c581f595b53c5cb19bd0b3f8da6c935e2ca0"
    assert mod.RETH_ADDRESS == "0xae78736cd615f374d3085123a210448e74fc6393"
    assert mod.DEFAULT_WSTETH_DONOR_ADDRESS == "0x0b925ed163218f6662a35e0f0371ac234f9e9371"
    assert mod.CONSERVATIVE_CURVE_WSTETH_TX_BASE_GAS == 470_000
    assert mod.DEFAULT_EKUBO_FIRST_HOP_OVERHEAD_GAS == 135_000
    assert mod.DEFAULT_DRILL_SIZES_ETH == (1, 5, 10, 24, 28, 56)

    expected_sigs = {
        "exchange": b"exchange(uint256,uint256,uint256,uint256)",
        "get_dy": b"get_dy(uint256,uint256,uint256)",
        "approve": b"approve(address,uint256)",
        "balance_of": b"balanceOf(address)",
        "transfer": b"transfer(address,uint256)",
        "burn": b"burn(uint256)",
        "get_eth_value": b"getEthValue(uint256)",
        "steth_per_token": b"stEthPerToken()",
    }
    for key, sig in expected_sigs.items():
        assert mod.CANONICAL_SELECTOR_HEX[key] == "0x" + keccak(sig)[:4].hex()


def test_abi_calldata_codecs_round_trip() -> None:
    ex = mod.encode_curve_exchange_calldata(0, 1, 12345, 0)
    assert ex[:4] == mod.SEL_EXCHANGE_UINT256
    assert abi_decode(["uint256", "uint256", "uint256", "uint256"], ex[4:]) == (0, 1, 12345, 0)

    gd = mod.encode_curve_get_dy_calldata(0, 1, 999)
    assert gd[:4] == mod.SEL_GET_DY_UINT256
    assert abi_decode(["uint256", "uint256", "uint256"], gd[4:]) == (0, 1, 999)

    ap = mod.encode_erc20_approve_calldata(mod.CURVE_WSTETH_RETH_CRYPTO_ADDRESS, 777)
    assert ap[:4] == mod.SEL_APPROVE
    spender, amt = abi_decode(["address", "uint256"], ap[4:])
    assert spender.lower() == mod.CURVE_WSTETH_RETH_CRYPTO_ADDRESS
    assert amt == 777

    tr = mod.encode_erc20_transfer_calldata(mod.DEFAULT_DRILL_CALLER_ADDRESS, 888)
    assert tr[:4] == mod.SEL_TRANSFER
    to_addr, tr_amt = abi_decode(["address", "uint256"], tr[4:])
    assert to_addr.lower() == mod.DEFAULT_DRILL_CALLER_ADDRESS
    assert tr_amt == 888

    bn = mod.encode_reth_burn_calldata(555)
    assert bn[:4] == mod.SEL_BURN
    assert abi_decode(["uint256"], bn[4:]) == (555,)

    gv = mod.encode_reth_get_eth_value_calldata(555)
    assert gv[:4] == mod.SEL_GET_ETH_VALUE
    assert abi_decode(["uint256"], gv[4:]) == (555,)

    assert mod.encode_steth_per_token_calldata() == mod.SEL_STETH_PER_TOKEN
    assert mod.encode_reth_get_exchange_rate_calldata() == mod.SEL_GET_EXCHANGE_RATE

    assert mod.decode_uint256_return((42).to_bytes(32, "big"), "test") == 42
    raw_addr = b"\x00" * 12 + bytes.fromhex(mod.RETH_ADDRESS[2:])
    assert mod.decode_address_return(raw_addr, "test") == mod.RETH_ADDRESS


def test_abi_codecs_reject_invalid_inputs() -> None:
    with pytest.raises(ValueError, match="differ"):
        mod.encode_curve_exchange_calldata(0, 0, 100, 0)
    with pytest.raises(ValueError, match="differ"):
        mod.encode_curve_get_dy_calldata(1, 1, 100)
    with pytest.raises(ValueError, match=">= 1"):
        mod.encode_curve_exchange_calldata(0, 1, 0, 0)
    with pytest.raises(ValueError, match="zero address"):
        mod.encode_erc20_approve_calldata(mod.ZERO_ADDRESS, 100)
    with pytest.raises(ValueError, match="32 bytes"):
        mod.decode_uint256_return(b"\x01" * 16, "short")
    with pytest.raises(ValueError, match="padding"):
        mod.decode_address_return(b"\x01" + b"\x00" * 11 + bytes.fromhex(mod.RETH_ADDRESS[2:]), "p")


def test_dx_wsteth_input_matches_reth_curve_venues_0wei() -> None:
    for size_eth in mod.DEFAULT_DRILL_SIZES_ETH:
        got = mod.compute_curve_size_dx_wsteth_wei(size_eth, STETH_PER_TOKEN_WAD)
        ref = curve_mod.compute_wsteth_input_wei(size_eth, STETH_PER_TOKEN_WAD)
        assert got == ref
        assert got == (size_eth * WAD * WAD) // STETH_PER_TOKEN_WAD


def test_validate_and_parse_drill_sizes_eth() -> None:
    assert mod.parse_drill_sizes_eth_csv("1, 5, 10, 24") == (1, 5, 10, 24)
    with pytest.raises(ValueError, match="strictly increasing"):
        mod.validate_drill_sizes_eth([1, 5, 5])
    with pytest.raises(ValueError, match="strictly increasing"):
        mod.validate_drill_sizes_eth([10, 5])
    with pytest.raises(ValueError, match="length"):
        mod.validate_drill_sizes_eth([])
    with pytest.raises(ValueError, match="strict int"):
        mod.validate_drill_sizes_eth([True])  # type: ignore[list-item]
    with pytest.raises(ValueError, match="invalid"):
        mod.parse_drill_sizes_eth_csv("1,2.5,5")


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "https://127.0.0.1:8545",
        "https://ethereum-rpc.publicnode.com",
        "http://0.0.0.0:8545",
        "http://10.0.0.1:8545",
        "http://127.0.0.1:8545@evil.example",
        "http://127.0.0.1:8545?token=secret",
        "http://127.0.0.1:8545/extra/path",
        "http://127.0.0.1:0",
        "http://127.0.0.1:65536",
    ],
)
def test_validate_loopback_rpc_url_refuses_non_loopback(bad_url: str) -> None:
    with pytest.raises(ValueError):
        mod.validate_loopback_rpc_url(bad_url)


def test_validate_loopback_rpc_url_accepts_loopback() -> None:
    assert mod.validate_loopback_rpc_url("http://127.0.0.1:8545") == "http://127.0.0.1:8545"
    assert mod.validate_loopback_rpc_url("http://localhost:18545/") == "http://localhost:18545"


# ---------------------------------------------------------------------------
# 2. Pure-Integer Gas Calibration Math & All 3 Verdicts
# ---------------------------------------------------------------------------


def test_recommended_gas_step_rounding_and_verdict_boundaries() -> None:
    assert mod.compute_recommended_curve_tx_base_gas(438_210) == 440_000
    assert mod.compute_recommended_curve_tx_base_gas(465_000) == 465_000
    assert mod.compute_recommended_curve_tx_base_gas(465_001) == 470_000
    assert mod.compute_recommended_curve_tx_base_gas(470_000) == 470_000
    assert mod.compute_recommended_curve_tx_base_gas(470_001) == 475_000

    assert (
        mod.classify_gas_calibration_verdict(465_000) == mod.VERDICT_CONSERVATIVE_470K_HAS_HEADROOM
    )
    assert (
        mod.classify_gas_calibration_verdict(470_000)
        == mod.VERDICT_CONSERVATIVE_470K_CALIBRATED_EXACT
    )
    assert (
        mod.classify_gas_calibration_verdict(475_000) == mod.VERDICT_RAISE_GAS_ASSUMPTION_ABOVE_470K
    )


def test_verdict_conservative_470k_has_headroom_end_to_end() -> None:
    # overhead=135_000 + max_exchange=199_500 + burn=74_500 = 409_000 -> rec=410_000 (< 470k).
    report = _make_report()
    _assert_no_floats(report)
    assert mod.verify_reth_curve_osaka_drill_report(report)
    summary = report["summary"]
    assert summary["gas_calibration_verdict"] == mod.VERDICT_CONSERVATIVE_470K_HAS_HEADROOM
    assert summary["max_calibrated_curve_tx_total_gas"] == 409_000
    assert summary["recommended_calibrated_curve_tx_base_gas"] == 410_000
    assert summary["recommended_gas_delta_vs_470k"] == -60_000
    assert summary["recommended_gas_savings_eth_wei_at_250m_gwei"] == str(60_000 * 250_000_000)
    assert summary["recommended_gas_savings_eth_wei_at_1gwei"] == str(60_000 * 1_000_000_000)
    assert summary["all_sizes_executed"] is True
    assert summary["all_exact_0wei_parity"] is True
    assert summary["all_within_1bps_parity"] is True
    assert summary["all_burn_eth_parity_0wei"] is True
    # Lower median of [192000, 193500, 195000, 196500, 198000, 199500] is index 2 = 195000.
    assert summary["median_curve_exchange_gas"] == 195_000
    assert summary["max_curve_exchange_gas"] == 199_500
    assert summary["median_reth_burn_gas"] == 74_500
    assert summary["median_wsteth_approve_gas"] == 46_200


def test_verdict_conservative_470k_calibrated_exact_end_to_end() -> None:
    # overhead=135_000 + max_exchange=258_000 + burn=74_500 = 467_500 -> rec=470_000 (exact!).
    obs = _make_observations(exchange_gas_base=253_000, exchange_gas_step=1_000, burn_gas=74_500)
    report = _make_report(observations=obs)
    assert mod.verify_reth_curve_osaka_drill_report(report)
    summary = report["summary"]
    assert summary["max_calibrated_curve_tx_total_gas"] == 467_500
    assert summary["recommended_calibrated_curve_tx_base_gas"] == 470_000
    assert summary["recommended_gas_delta_vs_470k"] == 0
    assert summary["recommended_gas_savings_eth_wei_at_250m_gwei"] == "0"
    assert summary["recommended_gas_savings_eth_wei_at_1gwei"] == "0"
    assert summary["gas_calibration_verdict"] == mod.VERDICT_CONSERVATIVE_470K_CALIBRATED_EXACT


def test_verdict_raise_gas_assumption_above_470k_end_to_end() -> None:
    # overhead=135_000 + max_exchange=275_000 + burn=74_500 = 484_500 -> rec=485_000 (> 470k!).
    obs = _make_observations(exchange_gas_base=270_000, exchange_gas_step=1_000, burn_gas=74_500)
    report = _make_report(observations=obs)
    assert mod.verify_reth_curve_osaka_drill_report(report)
    summary = report["summary"]
    assert summary["max_calibrated_curve_tx_total_gas"] == 484_500
    assert summary["recommended_calibrated_curve_tx_base_gas"] == 485_000
    assert summary["recommended_gas_delta_vs_470k"] == 15_000
    assert summary["recommended_gas_savings_eth_wei_at_250m_gwei"] == str(-15_000 * 250_000_000)
    assert summary["recommended_gas_savings_eth_wei_at_1gwei"] == str(-15_000 * 1_000_000_000)
    assert summary["gas_calibration_verdict"] == mod.VERDICT_RAISE_GAS_ASSUMPTION_ABOVE_470K


def test_custom_overhead_and_explicit_composed_vs_measured_labels() -> None:
    report = _make_report(ekubo_first_hop_overhead_gas=0)
    assert mod.verify_reth_curve_osaka_drill_report(report)
    assert report["parameters"]["ekubo_first_hop_overhead_gas"] == 0
    assert report["parameters"]["ekubo_first_hop_overhead_basis"] == "composed_estimate"
    gm = report["gas_model"]
    assert gm["ekubo_first_hop_overhead_classification"] == "composed_estimate"
    assert gm["curve_exchange_gas_classification"] == "measured_evm_receipt_gas_used"
    assert gm["reth_burn_gas_classification"] == "measured_evm_receipt_gas_used"
    # Approve gas is tracked separately and excluded from calibrated total.
    row0 = report["size_drills"][0]
    assert row0["wsteth_approve_gas_used"] == 46_200
    assert (
        row0["calibrated_curve_tx_total_gas"]
        == row0["curve_exchange_gas_used"] + row0["reth_burn_gas_used"]
    )


def test_partial_size_failure_and_all_failed_refusal() -> None:
    obs_partial = _make_observations(failed_sizes={56: "curve_exchange_reverted_status_0"})
    report = _make_report(observations=obs_partial)
    assert mod.verify_reth_curve_osaka_drill_report(report)
    assert report["summary"]["all_sizes_executed"] is False
    assert report["summary"]["executed_size_count"] == 5
    assert report["summary"]["failed_size_count"] == 1
    assert report["size_drills"][-1]["executed"] is False
    assert report["size_drills"][-1]["revert_reason"] == "curve_exchange_reverted_status_0"

    all_failed = _make_observations(
        sizes_eth=(1, 5),
        failed_sizes={1: "reverted", 5: "reverted"},
    )
    with pytest.raises(ValueError, match="at least one drill size"):
        _make_report(observations=all_failed)


# ---------------------------------------------------------------------------
# 3. 0-Wei Parity, 1 bps Tolerance, Burn Parity & Curve Lower-Bound Checks
# ---------------------------------------------------------------------------


def test_parity_drift_within_and_above_1bps() -> None:
    # 10 wei drift on ~8.4e18 rETH -> ceil(10 * 10_000 / 8.4e18) == 1 bps -> within 1 bps!
    obs_tiny = _make_observations(drift_wei_by_size={10: -10})
    rep_tiny = _make_report(observations=obs_tiny)
    assert mod.verify_reth_curve_osaka_drill_report(rep_tiny)
    row10 = rep_tiny["size_drills"][2]
    assert row10["evm_vs_get_dy_drift_wei"] == "-10"
    assert row10["evm_vs_get_dy_drift_bps"] == 1
    assert row10["exact_0wei_parity"] is False
    assert row10["within_1bps_parity"] is True
    assert rep_tiny["summary"]["all_exact_0wei_parity"] is False
    assert rep_tiny["summary"]["all_within_1bps_parity"] is True
    assert rep_tiny["summary"]["max_evm_vs_get_dy_drift_bps"] == 1

    # 2 bps drift on 1 ETH (~8.47e17 rETH -> 2e14 wei is ~2.36 bps -> ceil 3 bps) -> fails 1 bps!
    obs_big = _make_observations(drift_wei_by_size={1: -200_000_000_000_000})
    rep_big = _make_report(observations=obs_big)
    assert mod.verify_reth_curve_osaka_drill_report(rep_big)
    assert rep_big["size_drills"][0]["evm_vs_get_dy_drift_bps"] == 3
    assert rep_big["size_drills"][0]["within_1bps_parity"] is False
    assert rep_big["summary"]["all_within_1bps_parity"] is False
    assert rep_big["summary"]["max_evm_vs_get_dy_drift_bps"] == 3


def test_burn_eth_parity_drift_detected() -> None:
    obs = _make_observations(burn_drift_wei_by_size={24: -3})
    report = _make_report(observations=obs)
    assert mod.verify_reth_curve_osaka_drill_report(report)
    row24 = report["size_drills"][3]
    assert row24["burn_eth_vs_get_eth_value_drift_wei"] == "-3"
    assert row24["burn_eth_parity_0wei"] is False
    assert report["summary"]["all_burn_eth_parity_0wei"] is False


def test_same_block_curve_venues_0wei_match_and_lower_bound_conservatism() -> None:
    cv = _make_curve_venues_report()
    report = _make_report(curve_venues_report=cv, curve_venues_file_sha256="bb" * 32)
    _assert_no_floats(report)
    assert mod.verify_reth_curve_osaka_drill_report(report)

    ref = report["curve_venues_reference"]
    assert ref["same_block_as_fork"] is True
    assert ref["block_drift_vs_fork"] == 0
    assert ref["steth_per_token_match_0wei"] is True
    assert ref["curve_ladder_model"]["max_safe_size_eth"] == 28
    assert ref["curve_ladder_model"]["extrapolation_permitted"] is False

    # Sizes 1..28 are safe knots: probe_get_dy_match_0wei=True & offline_lower_bound_conservative.
    for row in report["size_drills"][:5]:
        assert row["probe_get_dy_match_0wei"] is True
        assert row["offline_lower_bound_conservative"] is True
        assert row["offline_lower_bound_margin_wei"] == "0"

    # Size 56 exceeds 90% reserve utilization cap: probe match checked, lower bound refused (None).
    row56 = report["size_drills"][5]
    assert row56["size_eth"] == 56
    assert row56["probe_get_dy_match_0wei"] is True
    assert row56["offline_lower_bound_reth_wei"] is None
    assert row56["offline_lower_bound_conservative"] is None

    assert report["summary"]["probe_get_dy_compared_count"] == 6
    assert report["summary"]["all_probe_get_dy_match_0wei"] is True
    assert report["summary"]["offline_lower_bound_compared_count"] == 5
    assert report["summary"]["all_offline_lower_bound_conservative"] is True


def test_off_knot_concave_evm_output_strictly_beats_piecewise_lower_bound() -> None:
    cv = _make_curve_venues_report()
    # Mid-segment size 3 ETH between knots 1 ETH (0.8472 rETH) and 5 ETH (4.224 rETH):
    # secant chord midpoint ~ 2.5356 rETH; concave Curve output ~ 2.5410 rETH > lower bound!
    obs = _make_observations(
        sizes_eth=(1, 3, 5),
        custom_reth_out={
            1: CURVE_RETH_OUT_BY_SIZE_ETH[1],
            3: 2_541_000_000_000_000_000,
            5: CURVE_RETH_OUT_BY_SIZE_ETH[5],
        },
    )
    report = _make_report(observations=obs, curve_venues_report=cv)
    assert mod.verify_reth_curve_osaka_drill_report(report)
    row3 = report["size_drills"][1]
    assert row3["size_eth"] == 3
    assert row3["probe_get_dy_reth_wei"] is None
    assert row3["probe_get_dy_match_0wei"] is None
    assert row3["offline_lower_bound_reth_wei"] is not None
    assert int(row3["offline_lower_bound_margin_wei"], 10) > 0
    assert row3["offline_lower_bound_conservative"] is True
    assert report["summary"]["all_offline_lower_bound_conservative"] is True


def test_non_conservative_lower_bound_flagged_false() -> None:
    cv = _make_curve_venues_report()
    # Synthetic EVM output 5 wei BELOW the knot lower bound -> conservative=False!
    obs = _make_observations(drift_wei_by_size={10: -5})
    report = _make_report(observations=obs, curve_venues_report=cv)
    assert mod.verify_reth_curve_osaka_drill_report(report)
    row10 = report["size_drills"][2]
    assert row10["probe_get_dy_match_0wei"] is False
    assert row10["offline_lower_bound_margin_wei"] == "-5"
    assert row10["offline_lower_bound_conservative"] is False
    assert report["summary"]["all_probe_get_dy_match_0wei"] is False
    assert report["summary"]["all_offline_lower_bound_conservative"] is False


def test_cross_block_curve_venues_records_drift_explicitly() -> None:
    cv = _make_curve_venues_report(block_number=FORK_BLOCK - 5, block_hash="0x" + "33" * 32)
    report = _make_report(curve_venues_report=cv)
    assert mod.verify_reth_curve_osaka_drill_report(report)
    ref = report["curve_venues_reference"]
    assert ref["same_block_as_fork"] is False
    assert ref["block_drift_vs_fork"] == 5
    # Cross-block probe_get_dy_match_0wei is None (not evaluated), lower bound still checked.
    assert report["summary"]["probe_get_dy_compared_count"] == 0
    assert report["summary"]["all_probe_get_dy_match_0wei"] is None
    assert report["summary"]["offline_lower_bound_compared_count"] == 5
    assert report["summary"]["all_offline_lower_bound_conservative"] is True


def test_tampered_curve_venues_input_rejected() -> None:
    cv = _make_curve_venues_report()
    bad_cv = copy.deepcopy(cv)
    bad_cv["rpc_cost_usd_micros"] = 1
    with pytest.raises(ValueError, match="verify_reth_curve_venues_probe_report"):
        _make_report(curve_venues_report=bad_cv)


# ---------------------------------------------------------------------------
# 4. 36-Case Fail-Closed Verifier Tamper Matrix & Markdown Renderer
# ---------------------------------------------------------------------------


def _tamper_cases() -> list[tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]]:
    def _t_extra_top(r: dict[str, Any]) -> dict[str, Any]:
        r["unexpected"] = 1
        return _reseal(r)

    def _t_missing_top(r: dict[str, Any]) -> dict[str, Any]:
        r.pop("gas_model")
        return _reseal(r)

    def _t_bad_schema(r: dict[str, Any]) -> dict[str, Any]:
        r["schema"] = "oasis.reth-curve-osaka-gas-drill.v2"
        return _reseal(r)

    def _t_bad_disclaimer(r: dict[str, Any]) -> dict[str, Any]:
        r["disclaimer"] = "safe to run on mainnet"
        return _reseal(r)

    def _t_shadow_false(r: dict[str, Any]) -> dict[str, Any]:
        r["shadow_only"] = False
        return _reseal(r)

    def _t_obs_false(r: dict[str, Any]) -> dict[str, Any]:
        r["observation_only"] = False
        return _reseal(r)

    def _t_local_fork_false(r: dict[str, Any]) -> dict[str, Any]:
        r["local_fork_only"] = False
        return _reseal(r)

    def _t_rpc_cost_nonzero(r: dict[str, Any]) -> dict[str, Any]:
        r["rpc_cost_usd_micros"] = 1
        return _reseal(r)

    def _t_rpc_cost_bool(r: dict[str, Any]) -> dict[str, Any]:
        r["rpc_cost_usd_micros"] = False
        return _reseal(r)

    def _t_exec_eligible_true(r: dict[str, Any]) -> dict[str, Any]:
        r["execution_eligible"] = True
        return _reseal(r)

    def _t_release_true(r: dict[str, Any]) -> dict[str, Any]:
        r["release_permitted"] = True
        return _reseal(r)

    def _t_promo_true(r: dict[str, Any]) -> dict[str, Any]:
        r["promotion_evaluated"] = True
        return _reseal(r)

    def _t_5bps_gate_true(r: dict[str, Any]) -> dict[str, Any]:
        r["counts_toward_direct_5bps_gate"] = True
        return _reseal(r)

    def _t_unsealed_sha(r: dict[str, Any]) -> dict[str, Any]:
        r["report_sha256"] = "0" * 64
        return r

    def _t_embedded_float(r: dict[str, Any]) -> dict[str, Any]:
        r["summary"]["max_evm_vs_get_dy_drift_bps"] = 0.0
        return _reseal(r)

    def _t_chain_id(r: dict[str, Any]) -> dict[str, Any]:
        r["provenance"]["chain_id"] = 8453
        return _reseal(r)

    def _t_backend_mismatch(r: dict[str, Any]) -> dict[str, Any]:
        r["provenance"]["anvil_backend"] = "local"
        return _reseal(r)

    def _t_offline_with_fork_url(r: dict[str, Any]) -> dict[str, Any]:
        r["provenance"]["fork_url_redacted"] = "https://ethereum-rpc.publicnode.com"
        return _reseal(r)

    def _t_live_unredacted_url(r: dict[str, Any]) -> dict[str, Any]:
        r["provenance"]["capture_mode"] = mod.CAPTURE_MODE_LIVE_OSAKA_FORK
        r["provenance"]["anvil_backend"] = mod.ANVIL_BACKEND_LOCAL
        r["provenance"]["offline_fixture_file_sha256"] = None
        r["provenance"]["fork_url_redacted"] = "https://eth.example.com/v2/secret_path"
        return _reseal(r)

    def _t_zero_block_hash(r: dict[str, Any]) -> dict[str, Any]:
        r["provenance"]["fork_block_hash"] = mod.ZERO_HASH32
        return _reseal(r)

    def _t_block_utc_mismatch(r: dict[str, Any]) -> dict[str, Any]:
        r["provenance"]["fork_block_utc"] = "2020-01-01T00:00:00Z"
        return _reseal(r)

    def _t_selector_tamper(r: dict[str, Any]) -> dict[str, Any]:
        r["provenance"]["selectors"]["exchange"] = "0xdeadbeef"
        return _reseal(r)

    def _t_real_state_true(r: dict[str, Any]) -> dict[str, Any]:
        r["provenance"]["real_state_only"] = True
        return _reseal(r)

    def _t_binding_sha(r: dict[str, Any]) -> dict[str, Any]:
        r["provenance"]["drill_binding_sha256"] = "ff" * 32
        return _reseal(r)

    def _t_donor_eq_caller(r: dict[str, Any]) -> dict[str, Any]:
        r["provenance"]["drill_caller_address"] = r["provenance"]["wsteth_donor_address"]
        return _reseal(r)

    def _t_conservative_gas_param(r: dict[str, Any]) -> dict[str, Any]:
        r["parameters"]["conservative_curve_wsteth_tx_base_gas"] = 450_000
        return _reseal(r)

    def _t_overhead_basis(r: dict[str, Any]) -> dict[str, Any]:
        r["parameters"]["ekubo_first_hop_overhead_basis"] = "measured"
        return _reseal(r)

    def _t_gas_model_mismatch(r: dict[str, Any]) -> dict[str, Any]:
        r["gas_model"]["ekubo_first_hop_overhead_gas"] = 100_000
        return _reseal(r)

    def _t_coin_identity_swapped(r: dict[str, Any]) -> dict[str, Any]:
        r["protocol_state"]["coin0_address"] = mod.RETH_ADDRESS
        r["protocol_state"]["coin1_address"] = mod.WSTETH_ADDRESS
        return _reseal(r)

    def _t_ref_extrapolation_true(r: dict[str, Any]) -> dict[str, Any]:
        r["curve_venues_reference"]["curve_ladder_model"]["extrapolation_permitted"] = True
        return _reseal(r)

    def _t_ref_knot_util_tamper(r: dict[str, Any]) -> dict[str, Any]:
        r["curve_venues_reference"]["curve_ladder_model"]["knots"][1][
            "reserve_utilization_bps"
        ] += 1
        return _reseal(r)

    def _t_row_dx_off_by_1(r: dict[str, Any]) -> dict[str, Any]:
        r["size_drills"][0]["dx_wsteth_wei"] = str(int(r["size_drills"][0]["dx_wsteth_wei"]) + 1)
        return _reseal(r)

    def _t_row_drift_bps_tamper(r: dict[str, Any]) -> dict[str, Any]:
        r["size_drills"][0]["evm_vs_get_dy_drift_bps"] = 1
        return _reseal(r)

    def _t_row_calibrated_gas_tamper(r: dict[str, Any]) -> dict[str, Any]:
        r["size_drills"][0]["calibrated_curve_tx_total_gas"] -= 5_000
        return _reseal(r)

    def _t_row_savings_sign_tamper(r: dict[str, Any]) -> dict[str, Any]:
        r["size_drills"][0]["gas_savings_eth_wei_at_250m_gwei"] = "0"
        return _reseal(r)

    def _t_row_probe_match_flipped(r: dict[str, Any]) -> dict[str, Any]:
        r["size_drills"][0]["probe_get_dy_match_0wei"] = False
        return _reseal(r)

    def _t_row_lower_bound_tamper(r: dict[str, Any]) -> dict[str, Any]:
        r["size_drills"][0]["offline_lower_bound_conservative"] = False
        return _reseal(r)

    def _t_summary_verdict_tamper(r: dict[str, Any]) -> dict[str, Any]:
        r["summary"]["gas_calibration_verdict"] = mod.VERDICT_RAISE_GAS_ASSUMPTION_ABOVE_470K
        return _reseal(r)

    def _t_summary_recommended_gas_tamper(r: dict[str, Any]) -> dict[str, Any]:
        r["summary"]["recommended_calibrated_curve_tx_base_gas"] = 400_000
        return _reseal(r)

    def _t_summary_median_tamper(r: dict[str, Any]) -> dict[str, Any]:
        r["summary"]["median_curve_exchange_gas"] += 1
        return _reseal(r)

    return [
        ("extra_top_key", _t_extra_top),
        ("missing_top_key", _t_missing_top),
        ("bad_schema", _t_bad_schema),
        ("bad_disclaimer", _t_bad_disclaimer),
        ("shadow_only_false", _t_shadow_false),
        ("observation_only_false", _t_obs_false),
        ("local_fork_only_false", _t_local_fork_false),
        ("rpc_cost_nonzero", _t_rpc_cost_nonzero),
        ("rpc_cost_bool", _t_rpc_cost_bool),
        ("execution_eligible_true", _t_exec_eligible_true),
        ("release_permitted_true", _t_release_true),
        ("promotion_evaluated_true", _t_promo_true),
        ("counts_toward_5bps_gate_true", _t_5bps_gate_true),
        ("unsealed_report_sha256", _t_unsealed_sha),
        ("embedded_float", _t_embedded_float),
        ("wrong_chain_id", _t_chain_id),
        ("backend_capture_mismatch", _t_backend_mismatch),
        ("offline_with_fork_url", _t_offline_with_fork_url),
        ("live_unredacted_fork_url", _t_live_unredacted_url),
        ("zero_fork_block_hash", _t_zero_block_hash),
        ("fork_block_utc_mismatch", _t_block_utc_mismatch),
        ("selector_tampered", _t_selector_tamper),
        ("real_state_only_true", _t_real_state_true),
        ("drill_binding_sha256_tamper", _t_binding_sha),
        ("donor_equals_caller", _t_donor_eq_caller),
        ("conservative_gas_param_tamper", _t_conservative_gas_param),
        ("overhead_basis_tamper", _t_overhead_basis),
        ("gas_model_overhead_mismatch", _t_gas_model_mismatch),
        ("coin_identity_swapped", _t_coin_identity_swapped),
        ("ref_extrapolation_true", _t_ref_extrapolation_true),
        ("ref_knot_util_tamper", _t_ref_knot_util_tamper),
        ("row_dx_off_by_1", _t_row_dx_off_by_1),
        ("row_drift_bps_tamper", _t_row_drift_bps_tamper),
        ("row_calibrated_gas_tamper", _t_row_calibrated_gas_tamper),
        ("row_savings_sign_tamper", _t_row_savings_sign_tamper),
        ("row_probe_match_flipped", _t_row_probe_match_flipped),
        ("row_lower_bound_tamper", _t_row_lower_bound_tamper),
        ("summary_verdict_tamper", _t_summary_verdict_tamper),
        ("summary_recommended_gas_tamper", _t_summary_recommended_gas_tamper),
        ("summary_median_tamper", _t_summary_median_tamper),
    ]


@pytest.mark.parametrize(
    ("name", "mutator"),
    _tamper_cases(),
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_verifier_rejects_tamper_matrix(
    name: str,
    mutator: Callable[[dict[str, Any]], dict[str, Any]],
) -> None:
    cv = _make_curve_venues_report()
    base = _make_report(curve_venues_report=cv, curve_venues_file_sha256="cc" * 32)
    assert mod.verify_reth_curve_osaka_drill_report(base), "baseline must verify"
    tampered = mutator(copy.deepcopy(base))
    assert not mod.verify_reth_curve_osaka_drill_report(tampered), f"tamper {name} was accepted!"


def test_verifier_rejects_non_mapping_and_markdown_refuses_tampered() -> None:
    assert not mod.verify_reth_curve_osaka_drill_report([])  # type: ignore[arg-type]
    cv = _make_curve_venues_report()
    rep = _make_report(curve_venues_report=cv)
    md = mod.render_reth_curve_osaka_drill_markdown(rep)
    assert mod.DRILL_SCHEMA in md
    assert mod.VERDICT_CONSERVATIVE_470K_HAS_HEADROOM in md
    assert "Offline Curve Venues Probe & Lower-Bound Conservatism" in md
    assert "26,762,000" in md

    bad = copy.deepcopy(rep)
    bad["execution_eligible"] = True
    with pytest.raises(ValueError, match="unverified or tampered"):
        mod.render_reth_curve_osaka_drill_markdown(bad)


# ---------------------------------------------------------------------------
# 5. Mocked Loopback Osaka Anvil JSON-RPC Harness E2E & Security Refusals
# ---------------------------------------------------------------------------


def test_mocked_loopback_osaka_anvil_e2e_all_sizes_0wei_parity() -> None:
    mock_anvil = _MockLoopbackAnvil(approve_gas=46_200, exchange_gas=198_400, burn_gas=74_100)
    cv = _make_curve_venues_report()
    report = cli.run_curve_osaka_drill_on_rpc(
        local_rpc_url="http://127.0.0.1:18545",
        anvil_backend="local",
        fork_url_redacted="https://ethereum-rpc.publicnode.com",
        hardfork="osaka",
        sizes_eth=mod.DEFAULT_DRILL_SIZES_ETH,
        expected_fork_block_number=FORK_BLOCK,
        expected_fork_block_hash=FORK_BLOCK_HASH,
        curve_venues_report=cv,
        curve_venues_file_sha256="dd" * 32,
        rpc_call=mock_anvil,
        sleep_fn=lambda _: None,
    )
    _assert_no_floats(report)
    assert mod.verify_reth_curve_osaka_drill_report(report)
    assert report["provenance"]["capture_mode"] == mod.CAPTURE_MODE_LIVE_OSAKA_FORK
    assert report["provenance"]["anvil_backend"] == "local"
    assert report["summary"]["all_sizes_executed"] is True
    assert report["summary"]["all_exact_0wei_parity"] is True
    assert report["summary"]["all_within_1bps_parity"] is True
    assert report["summary"]["all_burn_eth_parity_0wei"] is True
    assert report["summary"]["all_probe_get_dy_match_0wei"] is True
    assert report["summary"]["all_offline_lower_bound_conservative"] is True
    # 135_000 + 198_400 + 74_100 = 407_500 -> recommended 410_000 -> headroom!
    assert report["summary"]["max_calibrated_curve_tx_total_gas"] == 407_500
    assert report["summary"]["recommended_calibrated_curve_tx_base_gas"] == 410_000
    assert (
        report["summary"]["gas_calibration_verdict"] == mod.VERDICT_CONSERVATIVE_470K_HAS_HEADROOM
    )
    # Strict per-size snapshot revert and balanced impersonation stop calls.
    assert mock_anvil.revert_count == len(mod.DEFAULT_DRILL_SIZES_ETH)
    assert len(mock_anvil.impersonate_calls) == 2 * len(mod.DEFAULT_DRILL_SIZES_ETH)
    assert len(mock_anvil.stop_impersonate_calls) == 2 * len(mod.DEFAULT_DRILL_SIZES_ETH)
    assert not mock_anvil.state["impersonated"]


def test_real_loopback_http_transport_e2e_over_local_server() -> None:
    mock_anvil = _MockLoopbackAnvil(approve_gas=46_000, exchange_gas=190_000, burn_gas=73_000)

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            try:
                res = mock_anvil(req["method"], req.get("params", []))
                body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": res}).encode()
            except cli.LoopbackAnvilRpcError as exc:
                body = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": req["id"],
                        "error": {"code": -32000, "message": exc.rpc_message},
                    }
                ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return None

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        report = cli.run_curve_osaka_drill_on_rpc(
            local_rpc_url=f"http://127.0.0.1:{port}",
            anvil_backend="docker",
            fork_url_redacted="https://ethereum-rpc.publicnode.com",
            sizes_eth=(1, 5, 24),
            expected_fork_block_number=FORK_BLOCK,
            rpc_timeout_s=5,
            sleep_fn=lambda _: None,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert mod.verify_reth_curve_osaka_drill_report(report)
    assert report["provenance"]["anvil_backend"] == "docker"
    assert report["summary"]["executed_size_count"] == 3
    assert report["summary"]["all_exact_0wei_parity"] is True


def test_mocked_anvil_handles_curve_exchange_and_burn_reverts_gracefully() -> None:
    dx_56 = mod.compute_curve_size_dx_wsteth_wei(56, STETH_PER_TOKEN_WAD)
    dx_28 = mod.compute_curve_size_dx_wsteth_wei(28, STETH_PER_TOKEN_WAD)
    reth_24 = CURVE_RETH_OUT_BY_SIZE_ETH[24]
    mock_anvil = _MockLoopbackAnvil(
        revert_exchange_sizes_dx=frozenset({dx_56}),
        rpc_error_exchange_sizes_dx=frozenset({dx_28}),
        revert_burn_sizes_reth=frozenset({reth_24}),
    )
    report = cli.run_curve_osaka_drill_on_rpc(
        local_rpc_url="http://127.0.0.1:18546",
        anvil_backend="local",
        fork_url_redacted="https://ethereum-rpc.publicnode.com",
        rpc_call=mock_anvil,
        sleep_fn=lambda _: None,
    )
    assert mod.verify_reth_curve_osaka_drill_report(report)
    assert report["summary"]["all_sizes_executed"] is False
    assert report["summary"]["executed_size_count"] == 3
    assert report["summary"]["failed_size_count"] == 3
    assert report["size_drills"][3]["revert_reason"] == "reth_burn_reverted_status_0"
    assert "curve_exchange_reverted" in str(report["size_drills"][4]["revert_reason"])
    assert report["size_drills"][5]["revert_reason"] == "curve_exchange_reverted_status_0"
    assert len(mock_anvil.impersonate_calls) == len(mock_anvil.stop_impersonate_calls)


def test_harness_refuses_non_loopback_rpc_before_any_call() -> None:
    called = False

    def _never_called(method: str, params: Sequence[Any]) -> Any:
        nonlocal called
        called = True
        return None

    with pytest.raises(ValueError, match="loopback"):
        cli.run_curve_osaka_drill_on_rpc(
            local_rpc_url="https://ethereum-rpc.publicnode.com",
            anvil_backend="local",
            fork_url_redacted="https://ethereum-rpc.publicnode.com",
            rpc_call=_never_called,
        )
    assert not called


def test_harness_refuses_chain_block_hash_coin_eoa_and_donor_mismatches() -> None:
    with pytest.raises(RuntimeError, match="chain_id"):
        cli.run_curve_osaka_drill_on_rpc(
            local_rpc_url="http://127.0.0.1:18545",
            anvil_backend="local",
            fork_url_redacted="https://ethereum-rpc.publicnode.com",
            rpc_call=_MockLoopbackAnvil(chain_id=8453),
        )

    with pytest.raises(RuntimeError, match="block number mismatch"):
        cli.run_curve_osaka_drill_on_rpc(
            local_rpc_url="http://127.0.0.1:18545",
            anvil_backend="local",
            fork_url_redacted="https://ethereum-rpc.publicnode.com",
            expected_fork_block_number=FORK_BLOCK + 1,
            rpc_call=_MockLoopbackAnvil(),
        )

    with pytest.raises(RuntimeError, match="block hash mismatch"):
        cli.run_curve_osaka_drill_on_rpc(
            local_rpc_url="http://127.0.0.1:18545",
            anvil_backend="local",
            fork_url_redacted="https://ethereum-rpc.publicnode.com",
            expected_fork_block_hash="0x" + "99" * 32,
            rpc_call=_MockLoopbackAnvil(),
        )

    cv_bad_hash = _make_curve_venues_report(block_number=FORK_BLOCK, block_hash="0x" + "88" * 32)
    with pytest.raises(RuntimeError, match="same-block hash drift"):
        cli.run_curve_osaka_drill_on_rpc(
            local_rpc_url="http://127.0.0.1:18545",
            anvil_backend="local",
            fork_url_redacted="https://ethereum-rpc.publicnode.com",
            curve_venues_report=cv_bad_hash,
            rpc_call=_MockLoopbackAnvil(),
        )

    with pytest.raises(RuntimeError, match="coin identity mismatch"):
        cli.run_curve_osaka_drill_on_rpc(
            local_rpc_url="http://127.0.0.1:18545",
            anvil_backend="local",
            fork_url_redacted="https://ethereum-rpc.publicnode.com",
            rpc_call=_MockLoopbackAnvil(coin0=mod.RETH_ADDRESS, coin1=mod.WSTETH_ADDRESS),
        )

    with pytest.raises(RuntimeError, match="zero-code EOA"):
        cli.run_curve_osaka_drill_on_rpc(
            local_rpc_url="http://127.0.0.1:18545",
            anvil_backend="local",
            fork_url_redacted="https://ethereum-rpc.publicnode.com",
            rpc_call=_MockLoopbackAnvil(caller_code=b"\x60\x00"),
        )

    with pytest.raises(RuntimeError, match="wstETH donor"):
        cli.run_curve_osaka_drill_on_rpc(
            local_rpc_url="http://127.0.0.1:18545",
            anvil_backend="local",
            fork_url_redacted="https://ethereum-rpc.publicnode.com",
            rpc_call=_MockLoopbackAnvil(donor_wsteth_balance=1 * WAD),
        )


def test_anvil_backend_resolution_command_builder_and_url_redaction() -> None:
    assert cli.resolve_live_osaka_anvil_backend("auto", which_fn=lambda b: f"/bin/{b}") == "local"
    assert (
        cli.resolve_live_osaka_anvil_backend(
            "auto", which_fn=lambda b: "/bin/docker" if b == "docker" else None
        )
        == "docker"
    )
    assert cli.resolve_live_osaka_anvil_backend("host", which_fn=lambda b: "/bin/anvil") == "local"
    assert (
        cli.resolve_live_osaka_anvil_backend("docker", which_fn=lambda b: "/bin/docker") == "docker"
    )
    with pytest.raises(RuntimeError, match="neither"):
        cli.resolve_live_osaka_anvil_backend("auto", which_fn=lambda _: None)
    with pytest.raises(ValueError, match="--anvil-mode"):
        cli.resolve_live_osaka_anvil_backend("remote")

    local_cmd, local_cname = cli.build_osaka_anvil_command(
        backend="local",
        port=18545,
        fork_url="https://ethereum-rpc.publicnode.com",
        fork_block_number=FORK_BLOCK,
        hardfork="osaka",
    )
    assert local_cname is None
    assert local_cmd[:5] == ["anvil", "--host", "127.0.0.1", "--port", "18545"]
    assert "--hardfork" in local_cmd and "osaka" in local_cmd

    docker_cmd, docker_cname = cli.build_osaka_anvil_command(
        backend="docker",
        port=18545,
        fork_url="https://ethereum-rpc.publicnode.com",
        fork_block_number=FORK_BLOCK,
        hardfork="osaka",
    )
    assert docker_cname is not None and docker_cname.startswith("oasis-drill-")
    assert len(docker_cname) == len("oasis-drill-") + 12
    assert f"127.0.0.1:{18545}:{18545}" in docker_cmd
    assert "--cap-drop=ALL" in docker_cmd

    assert (
        cli.redact_fork_url("https://eth.example.com/v2/path-segment")
        == "https://eth.example.com/<redacted>"
    )
    with pytest.raises(ValueError, match="userinfo"):
        cli.validate_fork_url("https://userinfo@ethereum-rpc.publicnode.com")
    with pytest.raises(ValueError, match="https://"):
        cli.validate_fork_url("http://ethereum-rpc.publicnode.com")


def test_run_live_osaka_fork_drill_requires_block_and_tears_down_in_finally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="requires --fork-block-number or --curve-venues-json"):
        cli.run_live_osaka_fork_drill(fork_block_number=None, curve_venues_report=None)

    stopped: list[tuple[object, str | None]] = []

    class _DummyChild:
        def __init__(self, cmd: Sequence[str]) -> None:
            self.cmd = list(cmd)
            self.returncode: int | None = 1

        def poll(self) -> int | None:
            return 1

    monkeypatch.setattr(commands, "Child", _DummyChild)
    monkeypatch.setattr(commands, "stop_anvil", lambda p, c: stopped.append((p, c)))

    with pytest.raises(RuntimeError, match="exited early"):
        cli.run_live_osaka_fork_drill(
            fork_block_number=FORK_BLOCK,
            anvil_mode="host",
            which_fn=lambda b: "/bin/anvil" if b == "anvil" else None,
            sleep_fn=lambda _: None,
        )
    assert len(stopped) == 1


# ---------------------------------------------------------------------------
# 6. CLI Offline Fixture, Live Wiring, Symlink/Overwrite Refusals & AST Gate
# ---------------------------------------------------------------------------


def _make_raw_fixture_doc() -> dict[str, Any]:
    rows = []
    for idx, size_eth in enumerate(mod.DEFAULT_DRILL_SIZES_ETH):
        reth_out = CURVE_RETH_OUT_BY_SIZE_ETH[size_eth]
        eth_val = _eth_value_for_reth(reth_out)
        rows.append(
            {
                "size_eth": size_eth,
                "executed": True,
                "get_dy_reth_wei": str(reth_out),
                "evm_actual_reth_out_wei": str(reth_out),
                "wsteth_approve_gas_used": 46_200,
                "curve_exchange_gas_used": 192_000 + idx * 1_500,
                "reth_burn_gas_used": 74_500,
                "reth_get_eth_value_wei": str(eth_val),
                "evm_eth_redeemed_wei": str(eth_val),
                "caller_reth_residual_wei": "0",
            }
        )
    return {
        "schema": cli.OFFLINE_FIXTURE_SCHEMA,
        "fork": {
            "chain_id": mod.CHAIN_ID,
            "hardfork": "osaka",
            "fork_block_number": FORK_BLOCK,
            "fork_block_hash": FORK_BLOCK_HASH,
            "fork_parent_hash": FORK_PARENT_HASH,
            "fork_block_timestamp": FORK_TIMESTAMP,
            "fork_base_fee_wei": str(FORK_BASE_FEE_WEI),
        },
        "protocol_state": {
            "coin0_address": mod.WSTETH_ADDRESS,
            "coin1_address": mod.RETH_ADDRESS,
            "curve_wsteth_reserve_wei": str(CURVE_WSTETH_RESERVE_WEI),
            "curve_reth_reserve_wei": str(CURVE_RETH_RESERVE_WEI),
            "steth_per_token_wad": str(STETH_PER_TOKEN_WAD),
            "reth_exchange_rate_wad": str(RETH_RATE_WAD),
            "donor_wsteth_balance_wei": str(DONOR_WSTETH_BALANCE_WEI),
        },
        "observations": rows,
    }


def test_cli_offline_raw_fixture_and_sealed_replay(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fixture_path = _write_json(tmp_path.joinpath("fixture.json"), _make_raw_fixture_doc())
    cv_path = _write_json(tmp_path.joinpath("curve_venues.json"), _make_curve_venues_report())
    out_json = tmp_path.joinpath("drill_out.json")
    out_md = tmp_path.joinpath("drill_out.md")

    rc = cli.main(
        [
            "--offline-fixture-json",
            str(fixture_path),
            "--curve-venues-json",
            str(cv_path),
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ]
    )
    assert rc == 0
    stdout_doc = strict_json_loads(capsys.readouterr().out.encode("utf-8"))
    assert isinstance(stdout_doc, dict)
    assert stdout_doc["schema"] == mod.DRILL_SCHEMA
    assert stdout_doc["local_fork_only"] is True
    assert stdout_doc["rpc_cost_usd_micros"] == 0
    assert stdout_doc["execution_eligible"] is False

    written = strict_json_loads(out_json.read_bytes())
    assert isinstance(written, dict)
    assert mod.verify_reth_curve_osaka_drill_report(written)
    assert written["summary"]["all_probe_get_dy_match_0wei"] is True
    assert written["summary"]["all_offline_lower_bound_conservative"] is True
    md_text = out_md.read_text(encoding="utf-8")
    assert mod.VERDICT_CONSERVATIVE_470K_HAS_HEADROOM in md_text

    # Re-replay sealed JSON report with higher overhead -> verdict shifts to raise_above_470k!
    out_json2 = tmp_path.joinpath("drill_replayed.json")
    rc2 = cli.main(
        [
            "--offline-fixture-json",
            str(out_json),
            "--ekubo-first-hop-overhead-gas",
            "210000",
            "--output-json",
            str(out_json2),
        ]
    )
    assert rc2 == 0
    replayed = strict_json_loads(out_json2.read_bytes())
    assert isinstance(replayed, dict)
    assert mod.verify_reth_curve_osaka_drill_report(replayed)
    assert (
        replayed["summary"]["gas_calibration_verdict"]
        == mod.VERDICT_RAISE_GAS_ASSUMPTION_ABOVE_470K
    )


def test_cli_live_osaka_fork_wiring_with_mocked_runner(tmp_path: Path) -> None:
    captured_kwargs: dict[str, Any] = {}
    cv = _make_curve_venues_report()
    cv_path = _write_json(tmp_path.joinpath("cv.json"), cv)
    out_json = tmp_path.joinpath("live.json")
    out_md = tmp_path.joinpath("live.md")

    def _fake_runner(**kwargs: Any) -> dict[str, Any]:
        captured_kwargs.update(kwargs)
        return _make_report(
            capture_mode=mod.CAPTURE_MODE_LIVE_OSAKA_FORK,
            anvil_backend=mod.ANVIL_BACKEND_LOCAL,
            fork_url_redacted="https://ethereum-rpc.publicnode.com",
            offline_fixture_file_sha256=None,
            curve_venues_report=kwargs["curve_venues_report"],
            curve_venues_file_sha256=kwargs["curve_venues_file_sha256"],
        )

    rc = cli.main(
        [
            "--live-osaka-fork",
            "--curve-venues-json",
            str(cv_path),
            "--sizes-eth",
            "1,5,10,24,28,56",
            "--anvil-mode",
            "host",
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ],
        live_runner=_fake_runner,
    )
    assert rc == 0
    assert captured_kwargs["anvil_mode"] == "host"
    assert captured_kwargs["sizes_eth"] == (1, 5, 10, 24, 28, 56)
    assert captured_kwargs["fork_url"] == cli.DEFAULT_FORK_URL
    written = strict_json_loads(out_json.read_bytes())
    assert isinstance(written, dict)
    assert mod.verify_reth_curve_osaka_drill_report(written)
    assert out_md.is_file()


def test_cli_refuses_overwrite_symlink_and_aliasing(tmp_path: Path) -> None:
    fixture_path = _write_json(tmp_path.joinpath("fixture.json"), _make_raw_fixture_doc())

    # 1. Existing output file refused.
    existing = tmp_path.joinpath("existing.json")
    existing.write_text("keep", encoding="utf-8")
    rc1 = cli.main(["--offline-fixture-json", str(fixture_path), "--output-json", str(existing)])
    assert rc1 == 2
    assert existing.read_text(encoding="utf-8") == "keep"

    # 2. Symlink target refused.
    sym_target = tmp_path.joinpath("real.json")
    sym_out = tmp_path.joinpath("sym_out.json")
    os.symlink(sym_target, sym_out)
    rc2 = cli.main(["--offline-fixture-json", str(fixture_path), "--output-json", str(sym_out)])
    assert rc2 == 2
    assert not sym_target.exists()

    # 3. Symlink parent directory refused.
    real_dir = tmp_path.joinpath("real_dir")
    real_dir.mkdir()
    sym_dir = tmp_path.joinpath("sym_dir")
    os.symlink(real_dir, sym_dir)
    rc3 = cli.main(
        [
            "--offline-fixture-json",
            str(fixture_path),
            "--output-json",
            str(sym_dir.joinpath("out.json")),
        ]
    )
    assert rc3 == 2
    assert not real_dir.joinpath("out.json").exists()

    # 4. --output-json == --output-md aliasing refused.
    same_path = tmp_path.joinpath("same.json")
    rc4 = cli.main(
        [
            "--offline-fixture-json",
            str(fixture_path),
            "--output-json",
            str(same_path),
            "--output-md",
            str(same_path),
        ]
    )
    assert rc4 == 2
    assert not same_path.exists()

    # 5. Tampered --curve-venues-json refused without creating output.
    bad_cv = _make_curve_venues_report()
    bad_cv["execution_eligible"] = True
    bad_cv_path = _write_json(tmp_path.joinpath("bad_cv.json"), bad_cv)
    never_out = tmp_path.joinpath("never.json")
    rc5 = cli.main(
        [
            "--offline-fixture-json",
            str(fixture_path),
            "--curve-venues-json",
            str(bad_cv_path),
            "--output-json",
            str(never_out),
        ]
    )
    assert rc5 == 2
    assert not never_out.exists()


def test_ast_code_standards_zero_future_assert_float_div_and_secrets() -> None:
    """Enforce Python 3.15 standards, 0-float, 0-assert, 0-div, and network isolation via AST."""
    root = Path(__file__).resolve().parents[2]
    src_path = root.joinpath("src", "oasis_agent", "fastpath", "reth_curve_osaka_drill.py")
    cli_path = root.joinpath("scripts", "run_reth_curve_osaka_drill.py")
    test_path = Path(__file__).resolve()

    banned_src_net = frozenset({"httpx", "requests", "urllib", "socket", "web3", "aiohttp"})
    banned_everywhere = frozenset({"subprocess", "eth_account"})

    # 1. Zero __future__ imports in all 3 new files (checked via AST node.module).
    for path in (src_path, cli_path, test_path):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module != "__future__", f"banned future import in {path}"

    # 2. Zero assert, zero float literals/calls, zero true-div (/), zero subprocess/keys in src+cli.
    for path in (src_path, cli_path):
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            assert not isinstance(node, ast.Assert), f"banned assert in {path}:{node.lineno}"
            assert not isinstance(node, ast.Div), (
                f"banned true-division '/' in {path}:{node.lineno}"
            )
            if isinstance(node, ast.Constant):
                assert type(node.value) is not float, f"banned float literal in {path}"
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "float", f"banned float() call in {path}"
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top not in banned_everywhere, f"banned import {top} in {path}"
                    if path == src_path:
                        assert top not in banned_src_net, f"banned net import {top} in {path}"
            if isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                assert top not in banned_everywhere, f"banned import {top} in {path}"
                if path == src_path:
                    assert top not in banned_src_net, f"banned net import {top} in {path}"
        assert "dotenv" not in source.lower()
        assert "private_key" not in source.lower()
