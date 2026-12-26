"""Offline unit tests for scripts/reconstruct_reth_burn_executable_quotes.py.

Synthetic receipts and synthetic JSON-RPC transports only — zero live network calls.
"""

import json
from collections.abc import Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode
from eth_hash.auto import keccak

from oasis_agent.fastpath.burn_competition import (
    BURN_PANEL_SCHEMA,
    RETH_TOKEN,
    TOKENS_BURNED_TOPIC0,
    WETH,
    compute_panel_sha256,
    load_burn_panel,
)
from oasis_agent.fastpath.ekubo_math import EKUBO_CORE, EKUBO_ETH_RETH_POOL_ID
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts.collect_reth_burn_panel import TRACE_CONFIG
from scripts.reconstruct_reth_burn_executable_quotes import (
    ERC20_TRANSFER_TOPIC0,
    LEDGER_NAME,
    MULTICALL3,
    REPORT_NAME,
    SCHEMA,
    SEL_AGGREGATE3,
    SEL_GET_LIQUIDITY,
    SEL_GET_SLOT0,
    SEL_QUOTE_EXACT_OUTPUT_SINGLE,
    UNIV3_POOLS,
    UNIV3_QUOTER_V2,
    UNIV3_SWAP_TOPIC0,
    UNIV4_ETH_RETH_POOL_ID,
    UNIV4_POOL_MANAGER,
    UNIV4_STATE_VIEW,
    UNIV4_SWAP_TOPIC0,
    VENUE_CLASSES,
    MalformedResponse,
    ReconstructionFault,
    block_quote_amounts,
    block_subcalls,
    buy_cost_wei,
    decode_aggregate3_raw,
    decode_ekubo_swap_log,
    decode_univ3_swap_log,
    decode_univ4_swap_log,
    effective_cost_wad,
    encode_aggregate3,
    encode_quote_exact_output_single,
    inverse_effective_cost_wad,
    inverse_spot_rate_wad,
    load_verified_panel_receipts,
    main,
    parse_block_state,
    reconstruct,
    select_best_pool,
    spot_rate_wad,
    v4_effective_swap_fee_pips,
)
from scripts.run_reth_burn_live_shadow import UNIV4_POOLS

TRACKED = "0x000000003f645570b6f04a9db0f0623c96a2b081"
BOT_EKUBO = "0x" + "11" * 20
BOT_V4 = "0x" + "22" * 20
BOT_V3 = "0x" + "33" * 20
BOT_MULTI = "0x" + "44" * 20
BOT_OTHER = "0x" + "55" * 20
BOT_UNLISTED = "0x" + "66" * 20
ROUTER = "0x" + "c0" * 20
USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
UNKNOWN_V3_POOL = "0x" + "99" * 20
ALT_V4_POOL_ID = "0x" + "77" * 32
FOREIGN_V4_POOL_ID = "0x" + "88" * 32
ALT_EKUBO_POOL_ID = "0x" + "44" * 32
DIRECT_V4_IDS = tuple(pool_id for _, pool_id in UNIV4_POOLS)
# The Wave 8 StateView default was a wstETH/rETH market.
WSTETH_V4_POOL_ID = "0xf24af07c4397096fc200645ae2f8b2676428fdea5e52bdef7772827b095b4f4d"

HOST = "example" + ".invalid"
URL = "https://" + HOST + "/rpc"
FROM_BLOCK, TO_BLOCK = 24_000_000, 24_001_000
Q96 = 1 << 96
WAD = 10**18
POOL_V3_100, POOL_V3_500 = UNIV3_POOLS[0][0], UNIV3_POOLS[1][0]

# Real Ethereum Mainnet Ekubo tx figures (0xf65959...648f):
REAL_EKUBO_DELTA0 = 7_653_658_129_494_550
REAL_EKUBO_DELTA1 = -6_579_138_922_226_816
REAL_EKUBO_RETH = 6_579_138_922_226_816
REAL_EKUBO_ETH = 7_752_120_829_403_028
REAL_EKUBO_GAS_COST = 98_440_778_913_000


def _tx(n: int) -> str:
    return "0x" + f"{n:064x}"


def _word(value: int) -> bytes:
    return value.to_bytes(32, "big")


def _int_word(value: int) -> bytes:
    return value.to_bytes(32, "big", signed=True)


def _address_word(address: str) -> bytes:
    return bytes(12) + bytes.fromhex(address[2:])


def _address_topic(address: str) -> str:
    return "0x" + "00" * 12 + address[2:].lower()


# --------------------------------------------------------------------------- synthetic log builders


def _burn_log(burner: str, reth_wei: int, eth_wei: int, log_index: int = 10) -> dict[str, Any]:
    return {
        "address": RETH_TOKEN,
        "topics": [TOKENS_BURNED_TOPIC0, _address_topic(burner)],
        "data": "0x" + (_word(reth_wei) + _word(eth_wei) + _word(1_700_000_000)).hex(),
        "logIndex": hex(log_index),
        "removed": False,
    }


def _ekubo_log(
    sender: str,
    pool_id: str,
    delta0: int,
    delta1: int,
    *,
    extra_bytes: int = 32,
    log_index: int = 1,
) -> dict[str, Any]:
    payload = (
        bytes.fromhex(sender[2:])
        + bytes.fromhex(pool_id[2:])
        + delta0.to_bytes(16, "big", signed=True)
        + delta1.to_bytes(16, "big", signed=True)
        + bytes(extra_bytes)
    )
    return {
        "address": EKUBO_CORE,
        "topics": [],
        "data": "0x" + payload.hex(),
        "logIndex": hex(log_index),
        "removed": False,
    }


def _univ4_log(
    pool_id: str,
    sender: str,
    amount0: int,
    amount1: int,
    *,
    sqrt_price: int = Q96 * 93 // 100,
    liquidity: int = 10**21,
    tick: int = -1450,
    fee_pips: int = 100,
    log_index: int = 2,
) -> dict[str, Any]:
    data = (
        _int_word(amount0)
        + _int_word(amount1)
        + _word(sqrt_price)
        + _word(liquidity)
        + _int_word(tick)
        + _word(fee_pips)
    )
    return {
        "address": UNIV4_POOL_MANAGER,
        "topics": [UNIV4_SWAP_TOPIC0, pool_id, _address_topic(sender)],
        "data": "0x" + data.hex(),
        "logIndex": hex(log_index),
        "removed": False,
    }


def _univ3_log(
    pool_address: str,
    sender: str,
    recipient: str,
    amount0: int,
    amount1: int,
    *,
    sqrt_price: int = Q96 * 107 // 100,
    liquidity: int = 10**21,
    tick: int = 1350,
    log_index: int = 3,
) -> dict[str, Any]:
    data = (
        _int_word(amount0)
        + _int_word(amount1)
        + _word(sqrt_price)
        + _word(liquidity)
        + _int_word(tick)
    )
    return {
        "address": pool_address,
        "topics": [UNIV3_SWAP_TOPIC0, _address_topic(sender), _address_topic(recipient)],
        "data": "0x" + data.hex(),
        "logIndex": hex(log_index),
        "removed": False,
    }


def _transfer_log(
    token: str, src: str, dst: str, amount: int, log_index: int = 0
) -> dict[str, Any]:
    return {
        "address": token,
        "topics": [ERC20_TRANSFER_TOPIC0, _address_topic(src), _address_topic(dst)],
        "data": "0x" + _word(amount).hex(),
        "logIndex": hex(log_index),
        "removed": False,
    }


# --------------------------------------------------------------------------- synthetic panel writer


def _burn_entry(
    block: int,
    tx_n: int,
    burner: str,
    reth_wei: int,
    eth_wei: int,
    *,
    tx_index: int = 0,
    log_index: int = 10,
    base_fee: int = 10**8,
) -> dict[str, Any]:
    return {
        "block_number": block,
        "tx_hash": _tx(tx_n),
        "tx_index": tx_index,
        "log_index": log_index,
        "burner": burner,
        "reth_wei": str(reth_wei),
        "eth_wei": str(eth_wei),
        "base_fee_wei": str(base_fee),
    }


def _build_panel_on_disk(
    panel_dir: Path,
    burns: list[dict[str, Any]],
    raw_receipts: list[dict[str, Any]],
    *,
    extra_evidence: list[tuple[str, bytes, int, bytes]] | None = None,
    trace: dict[str, Any] | None = None,
    fault: dict[str, str] | None = None,
) -> Path:
    """Write a fully verified ``panel.json`` + retained ``rpc/`` files with matching SHA-256."""
    rpc_dir = panel_dir / "rpc"
    rpc_dir.mkdir(parents=True, exist_ok=True)
    evidence: list[dict[str, Any]] = []
    panel_receipts: list[dict[str, Any]] = []

    def retain(method: str, req_bytes: bytes, status_code: int, resp_bytes: bytes) -> None:
        call_id = len(evidence) + 1
        req_rel = f"rpc/{call_id:03d}-{method}.request"
        resp_rel = f"rpc/{call_id:03d}-{method}.response"
        (panel_dir / req_rel).write_bytes(req_bytes)
        (panel_dir / resp_rel).write_bytes(resp_bytes)
        evidence.append(
            {
                "id": call_id,
                "method": method,
                "status_code": status_code,
                "request_sha256": sha256_hex(req_bytes),
                "response_sha256": sha256_hex(resp_bytes),
                "request_path": req_rel,
                "response_path": resp_rel,
            }
        )

    def record(method: str, params: list[Any], result: object) -> None:
        env = {"jsonrpc": "2.0", "id": len(evidence) + 1}
        retain(
            method,
            canonical_json({**env, "method": method, "params": params}),
            200,
            json.dumps({**env, "result": result}).encode(),
        )

    for pair in extra_evidence or ():
        retain(*pair)

    base_fee_by_tx = {b["tx_hash"]: b["base_fee_wei"] for b in burns}
    for raw_r in raw_receipts:
        tx_hash = raw_r["transactionHash"].lower()
        record("eth_getTransactionReceipt", [tx_hash], raw_r)
        eff = int(raw_r["effectiveGasPrice"], 16)
        bf_str = base_fee_by_tx.get(tx_hash)
        priority_str = None if bf_str is None else str(eff - int(bf_str))
        panel_receipts.append(
            {
                "tx_hash": tx_hash,
                "block_number": int(raw_r["blockNumber"], 16),
                "status": int(raw_r["status"], 16),
                "from": raw_r["from"].lower(),
                "to": None if raw_r.get("to") is None else raw_r["to"].lower(),
                "gas_used": int(raw_r["gasUsed"], 16),
                "effective_gas_price_wei": str(eff),
                "base_fee_wei": bf_str,
                "priority_fee_wei": priority_str,
                "logs": [
                    {
                        "address": lg["address"].lower(),
                        "topic0": lg["topics"][0].lower() if lg["topics"] else None,
                    }
                    for lg in raw_r["logs"]
                ],
            }
        )

    # Replayable data for every burn, including transactions without sampled receipts.
    txs = {receipt["transactionHash"] for receipt in raw_receipts}
    logs = [
        log
        for receipt in raw_receipts
        for log in receipt["logs"]
        if log["address"] == RETH_TOKEN and log["topics"][:1] == [TOKENS_BURNED_TOPIC0]
    ]
    logs.extend(
        {
            **_burn_log(
                burn["burner"], int(burn["reth_wei"]), int(burn["eth_wei"]), burn["log_index"]
            ),
            "blockNumber": hex(burn["block_number"]),
            "blockHash": _tx(burn["block_number"]),
            "transactionIndex": hex(burn["tx_index"]),
            "transactionHash": burn["tx_hash"],
        }
        for burn in burns
        if burn["tx_hash"] not in txs
    )
    query = {
        "address": RETH_TOKEN,
        "topics": [TOKENS_BURNED_TOPIC0],
        "fromBlock": hex(FROM_BLOCK),
        "toBlock": hex(TO_BLOCK),
    }
    fees = {burn["block_number"]: int(burn["base_fee_wei"]) for burn in burns}
    count = TO_BLOCK - FROM_BLOCK + 1
    fee_result = {
        "oldestBlock": hex(FROM_BLOCK),
        "baseFeePerGas": [hex(fees.get(b, 10**8)) for b in range(FROM_BLOCK, TO_BLOCK + 2)],
        "gasUsedRatio": [0.512345] * count,
    }
    record("eth_getLogs", [query], logs)
    record("eth_feeHistory", [hex(count), hex(TO_BLOCK), []], fee_result)
    if trace and trace["coinbase_transfer_wei"] is not None:
        tx = trace["tx_hash"]
        target = next(raw for raw in raw_receipts if raw["transactionHash"] == tx)
        miner = "0x" + "91" * 20
        record(
            "eth_getBlockByNumber",
            [target["blockNumber"], False],
            {
                "hash": target["blockHash"],
                "number": target["blockNumber"],
                "miner": miner,
                "baseFeePerGas": hex(int(base_fee_by_tx[tx])),
                "transactions": [tx],
            },
        )
        record(
            "debug_traceTransaction",
            [tx, TRACE_CONFIG],
            {
                "type": "CALL",
                "from": target["from"],
                "to": target["to"],
                "calls": [
                    {"type": "CALL", "to": miner, "value": hex(int(trace["coinbase_transfer_wei"]))}
                ],
            },
        )

    body = {
        "schema": BURN_PANEL_SCHEMA,
        "chain_id": 1,
        "source": URL,
        "head_block": TO_BLOCK,
        "head_block_hash": "0x" + "ab" * 32,
        "from_block": FROM_BLOCK,
        "to_block": TO_BLOCK,
        "retrieved_at": "2026-12-23T00:00:00Z",
        "requests_used": len(evidence),
        "rpc_cost_usd": "0",
        "fault": fault,
        "tracked_burner": TRACKED,
        "burns": burns,
        "receipts": panel_receipts,
        "trace_probe": trace
        or {"status": "skipped", "tx_hash": None, "coinbase_transfer_wei": None, "detail": "x"},
        "evidence": evidence,
        "execution_eligible": False,
        "release_permitted": False,
    }
    body["panel_sha256"] = sha256_hex(canonical_json(body))
    panel_path = panel_dir / "panel.json"
    panel_path.write_bytes(canonical_json(body))
    return panel_path


def _raw_receipt(
    block: int,
    tx_n: int,
    from_addr: str,
    gas_used: int,
    eff_price: int,
    logs: list[dict[str, Any]],
    *,
    to_addr: str | None = ROUTER,
) -> dict[str, Any]:
    location = {
        "transactionHash": _tx(tx_n),
        "transactionIndex": "0x0",
        "blockNumber": hex(block),
        "blockHash": _tx(block),
    }
    return {
        **location,
        "status": "0x1",
        "from": from_addr,
        "to": to_addr,
        "gasUsed": hex(gas_used),
        "effectiveGasPrice": hex(eff_price),
        "logs": [{**location, **log} for log in logs],
    }


def _rich_panel(panel_dir: Path) -> Path:
    """Build a multi-venue synthetic panel covering all 6 venue classes + non-receipt evidence."""
    # Tx 1 (block 24_000_010): Ekubo exact match (real mainnet tx 0xf65959...648f figures)
    b1 = _burn_entry(24_000_010, 1, BOT_EKUBO, REAL_EKUBO_RETH, REAL_EKUBO_ETH, base_fee=10**8)
    r1 = _raw_receipt(
        24_000_010,
        1,
        BOT_EKUBO,
        220_000,
        447_458_086,  # gas_cost = 98_440_778_920_000
        [
            _ekubo_log(BOT_EKUBO, EKUBO_ETH_RETH_POOL_ID, REAL_EKUBO_DELTA0, REAL_EKUBO_DELTA1),
            _burn_log(BOT_EKUBO, REAL_EKUBO_RETH, REAL_EKUBO_ETH),
        ],
    )

    # Tx 2 (block 24_000_020): UniV4 exact match (caller perspective: amount0 < 0, amount1 > 0)
    v4_reth = 5 * 10**17
    v4_eth_redeemed = 58 * 10**16  # 0.58 ETH
    v4_eth_paid = 57 * 10**16  # 0.57 ETH
    b2 = _burn_entry(24_000_020, 2, BOT_V4, v4_reth, v4_eth_redeemed, base_fee=10**8)
    r2 = _raw_receipt(
        24_000_020,
        2,
        BOT_V4,
        235_000,
        2 * 10**8,
        [
            _univ4_log(UNIV4_ETH_RETH_POOL_ID, BOT_V4, -v4_eth_paid, v4_reth),
            _burn_log(BOT_V4, v4_reth, v4_eth_redeemed),
        ],
    )

    # Tx 3 (block 24_000_030): UniV3 exact match on 0x553e (100 pips) with TWO burns in one tx
    v3_reth_a, v3_reth_b = 3 * 10**17, 1 * 10**17
    v3_reth_tot = v3_reth_a + v3_reth_b
    v3_eth_a, v3_eth_b = 345 * 10**15, 115 * 10**15
    v3_eth_paid = 456 * 10**15
    b3a = _burn_entry(24_000_030, 3, BOT_V3, v3_reth_a, v3_eth_a, log_index=10, base_fee=2 * 10**8)
    b3b = _burn_entry(24_000_030, 3, BOT_V3, v3_reth_b, v3_eth_b, log_index=11, base_fee=2 * 10**8)
    r3 = _raw_receipt(
        24_000_030,
        3,
        BOT_V3,
        310_000,
        3 * 10**8,
        [
            _univ3_log(POOL_V3_100, BOT_V3, BOT_V3, -v3_reth_tot, v3_eth_paid),
            _burn_log(BOT_V3, v3_reth_a, v3_eth_a, log_index=10),
            _burn_log(BOT_V3, v3_reth_b, v3_eth_b, log_index=11),
        ],
    )

    # Tx 4 (block 24_000_040): multi_venue (Ekubo + UniV4 split)
    m_reth = 2 * 10**18
    m_eth = 23 * 10**17
    b4 = _burn_entry(24_000_040, 4, BOT_MULTI, m_reth, m_eth, base_fee=5 * 10**8)
    r4 = _raw_receipt(
        24_000_040,
        4,
        BOT_MULTI,
        380_000,
        6 * 10**8,
        [
            _ekubo_log(BOT_MULTI, EKUBO_ETH_RETH_POOL_ID, 114 * 10**16, -(10**18)),
            _univ4_log(ALT_V4_POOL_ID, BOT_MULTI, -(114 * 10**16), 10**18),
            _burn_log(BOT_MULTI, m_reth, m_eth),
        ],
    )

    # Tx 5 (block 24_000_050): inventory_only (tracked burner, only rETH logs, traced coinbase)
    inv_reth = 2 * 10**16
    inv_eth = 23 * 10**15
    b5 = _burn_entry(24_000_050, 5, TRACKED, inv_reth, inv_eth, base_fee=10**7)
    r5 = _raw_receipt(
        24_000_050,
        5,
        TRACKED,
        145_000,
        10**8,
        [_burn_log(TRACKED, inv_reth, inv_eth)],
    )

    # Tx 6 (block 24_000_060): other venue (non-rETH non-Ekubo/V4/V3 log)
    o_reth = 15 * 10**18
    o_eth = 1725 * 10**16
    b6 = _burn_entry(24_000_060, 6, BOT_OTHER, o_reth, o_eth, base_fee=9 * 10**8)
    r6 = _raw_receipt(
        24_000_060,
        6,
        BOT_OTHER,
        290_000,
        10**9,
        [
            _transfer_log(WETH, BOT_OTHER, ROUTER, 17 * 10**18),
            _burn_log(BOT_OTHER, o_reth, o_eth),
        ],
    )

    # Tx 7 (block 24_000_070): unsampled burn (no receipt)
    b7 = _burn_entry(24_000_070, 7, BOT_UNLISTED, 8 * 10**16, 92 * 10**15, base_fee=10**8)

    head_req = canonical_json(
        {"jsonrpc": "2.0", "id": 1, "method": "eth_getBlockByNumber", "params": ["latest", False]}
    )
    head_resp = canonical_json(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"number": hex(TO_BLOCK), "hash": "0x" + "ab" * 32},
        }
    )
    trace = {
        "status": "supported",
        "tx_hash": _tx(5),
        "coinbase_transfer_wei": "7000",
        "detail": "callTracer supported",
    }
    return _build_panel_on_disk(
        panel_dir,
        [b1, b2, b3a, b3b, b4, b5, b6, b7],
        [r1, r2, r3, r4, r5, r6],
        extra_evidence=[("eth_getBlockByNumber", head_req, 200, head_resp)],
        trace=trace,
    )


# --------------------------------------------------------------------------- synthetic RPC node


def _encode_aggregate3_returns(items: list[tuple[bool, bytes]]) -> str:
    return "0x" + abi_encode(["(bool,bytes)[]"], [items]).hex()


class FakeArchiveNode:
    """Synthetic archive node verifying Multicall3 + StateView + QuoterV2 + ledger reservation."""

    def __init__(
        self,
        out_dir: Path,
        *,
        fail: dict[int, tuple[int, bytes]] | None = None,
        cap: int = 300,
        chain: str = "0x1",
        block_number_override: int | None = None,
        token0_override: str = RETH_TOKEN,
        fee_overrides: dict[str, int] | None = None,
        failed_mandatory: tuple[int, ...] = (),
        v3_sqrt: dict[str, int] | None = None,
        v3_liquidity: dict[str, int] | None = None,
        v4_states: dict[str, tuple[bool, int, int, int, int, bool, int]] | None = None,
        quoter_impact_bps: dict[int, int] | None = None,
        quoter_revert_fees: set[int] | None = None,
        quoter_revert_min_amount: dict[int, int] | None = None,
        quoter_corrupt_return: bool = False,
        exchange_rate_wad: int = 1_150_000_000_000_000_000,
    ) -> None:
        self.out_dir = out_dir
        self.fail = fail or {}
        self.policy = (BudgetPolicy("drpc", cap, 0),)
        self.reserved_before = 0
        self.calls: list[tuple[str, list[Any]]] = []
        self.chain = chain
        self.block_number_override = block_number_override
        self.token0_override = token0_override
        self.fee_overrides = fee_overrides or {}
        self.failed_mandatory = failed_mandatory
        # Default UniV3 spot ~ 1.156 WETH/rETH (sqrt = Q96 * 1.075)
        self.v3_sqrt = v3_sqrt or {
            POOL_V3_100: Q96 * 1076 // 1000,
            POOL_V3_500: Q96 * 1075 // 1000,
        }
        self.v3_liquidity = v3_liquidity or {POOL_V3_100: 10**21, POOL_V3_500: 10**22}
        # Default UniV4 StateView: token0=ETH, token1=rETH, sqrt ~ Q96 * 0.930 -> 1/P ~ 1.156
        self.v4_states = v4_states or {
            UNIV4_ETH_RETH_POOL_ID: (True, Q96 * 930 // 1000, -1451, 0, 100, True, 5 * 10**21),
            ALT_V4_POOL_ID: (True, Q96 * 931 // 1000, -1430, 0, 500, True, 2 * 10**21),
        }
        self.quoter_impact_bps = quoter_impact_bps or {100: 120, 500: 60}
        self.quoter_revert_fees = quoter_revert_fees or set()
        self.quoter_revert_min_amount = quoter_revert_min_amount or {}
        self.quoter_corrupt_return = quoter_corrupt_return
        self.exchange_rate_wad = exchange_rate_wad

    def __call__(self, url: str, body: bytes) -> tuple[int, bytes]:
        assert url == URL
        req = json.loads(body)
        method, params, call_id = req["method"], req["params"], req["id"]
        self.calls.append((method, params))
        with RpcBudget(self.out_dir / LEDGER_NAME, self.policy, read_only=True) as budget:
            assert budget.counts()["drpc"] == self.reserved_before + len(self.calls)
        if len(self.calls) in self.fail:
            return self.fail[len(self.calls)]
        if method == "eth_chainId":
            result: object = self.chain
        else:
            assert method == "eth_call"
            call_obj, tag = params
            assert call_obj["to"] == MULTICALL3
            raw_call = bytes.fromhex(call_obj["data"][2:])
            assert raw_call[:4] == SEL_AGGREGATE3
            (subcalls,) = abi_decode(["(address,bool,bytes)[]"], raw_call[4:])
            assert all(allow_fail is True for _, allow_fail, _ in subcalls)
            pre_block = int(tag, 16)
            result = _encode_aggregate3_returns(self._eval_subcalls(pre_block, subcalls))
        return 200, json.dumps({"jsonrpc": "2.0", "id": call_id, "result": result}).encode()

    def _eval_subcalls(
        self, pre_block: int, subcalls: Sequence[tuple[str, bool, bytes]]
    ) -> list[tuple[bool, bytes]]:
        items: list[tuple[bool, bytes]] = [
            (True, _word(self.block_number_override or pre_block)),
            (True, _word(0xFEED + pre_block)),
            (True, _word(self.exchange_rate_wad)),
        ]
        for addr, fee in UNIV3_POOLS:
            slot0 = _word(self.v3_sqrt[addr]) + _int_word(1400) + _word(0) * 5
            items.extend(
                [
                    (True, _address_word(self.token0_override)),
                    (True, _address_word(WETH)),
                    (True, _word(self.fee_overrides.get(addr, fee))),
                    (True, slot0),
                    (True, _word(self.v3_liquidity[addr])),
                ]
            )
        # Decode dynamic tail (StateView + QuoterV2) directly from the calldata
        for target, _, data in subcalls[len(items) :]:
            target_l = target.lower()
            sel = data[:4]
            if target_l == UNIV4_STATE_VIEW and sel == SEL_GET_SLOT0:
                pid = "0x" + data[4:36].hex()
                cfg = self.v4_states.get(pid)
                if cfg is None:
                    items.append((True, _word(0) * 4))  # uninitialized
                elif not cfg[0]:
                    items.append((False, b"\xde\xad\xbe\xef"))
                else:
                    _, sp, tick, pfee, lpfee, _, _ = cfg
                    items.append((True, _word(sp) + _int_word(tick) + _word(pfee) + _word(lpfee)))
            elif target_l == UNIV4_STATE_VIEW and sel == SEL_GET_LIQUIDITY:
                pid = "0x" + data[4:36].hex()
                cfg = self.v4_states.get(pid)
                if cfg is None:
                    items.append((True, _word(0)))
                elif not cfg[5]:
                    items.append((False, b""))
                else:
                    items.append((True, _word(cfg[6])))
            elif target_l == UNIV3_QUOTER_V2 and sel == SEL_QUOTE_EXACT_OUTPUT_SINGLE:
                ((t_in, t_out, amount_out, fee_pips, limit),) = abi_decode(
                    ["(address,address,uint256,uint24,uint160)"], data[4:]
                )
                assert t_in.lower() == WETH and t_out.lower() == RETH_TOKEN and limit == 0
                min_rev = self.quoter_revert_min_amount.get(fee_pips)
                if fee_pips in self.quoter_revert_fees or (
                    min_rev is not None and amount_out >= min_rev
                ):
                    items.append((False, b"\x08\xc3\x79\xa0" + b"\x00" * 32))
                elif self.quoter_corrupt_return:
                    items.append((True, _word(0) * 4))
                else:
                    pool_addr = POOL_V3_100 if fee_pips == 100 else POOL_V3_500
                    spot_cost = buy_cost_wei(
                        amount_out, effective_cost_wad(self.v3_sqrt[pool_addr], fee_pips)
                    )
                    impact_bps = self.quoter_impact_bps.get(fee_pips, 50)
                    amount_in = spot_cost + (spot_cost * impact_bps // 10_000) + 1
                    sqrt_after = self.v3_sqrt[pool_addr] + 1000
                    ticks = 3 if fee_pips == 100 else 1
                    gas_est = 145_000 if fee_pips == 100 else 115_000
                    items.append(
                        (
                            True,
                            _word(amount_in) + _word(sqrt_after) + _word(ticks) + _word(gas_est),
                        )
                    )
            else:
                raise AssertionError(f"unexpected subcall target={target_l} sel={sel.hex()}")

        for idx in self.failed_mandatory:
            items[idx] = (False, b"")
        return items


# --------------------------------------------------------------------------- 1. constants & math


def test_protocol_constants_and_selectors() -> None:
    assert EKUBO_CORE == "0x00000000000014aa86c5d3c41765bb24e11bd701"
    assert UNIV4_POOL_MANAGER == "0x000000000004444c5dc75cb358380d2e3de08a90"
    assert UNIV4_STATE_VIEW == "0x7ffe42c4a5deea5b0fec41c94c136cf115597227"
    assert UNIV3_QUOTER_V2 == "0x61ffe014ba17989e743c5f6cb21bf9697530b21e"
    assert EKUBO_ETH_RETH_POOL_ID.startswith("0x964a1828")
    assert EKUBO_ETH_RETH_POOL_ID.endswith("79758116")
    assert len(EKUBO_ETH_RETH_POOL_ID) == 66
    assert DIRECT_V4_IDS[0] == UNIV4_ETH_RETH_POOL_ID
    expected_v4_topic = (
        "0x" + keccak(b"Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24)").hex()
    )
    expected_v3_topic = (
        "0x" + keccak(b"Swap(address,address,int256,int256,uint160,uint128,int24)").hex()
    )
    assert expected_v4_topic == UNIV4_SWAP_TOPIC0
    assert expected_v3_topic == UNIV3_SWAP_TOPIC0
    assert bytes.fromhex("bd21704a") == SEL_QUOTE_EXACT_OUTPUT_SINGLE
    assert bytes.fromhex("c815641c") == SEL_GET_SLOT0
    assert bytes.fromhex("fa6793d5") == SEL_GET_LIQUIDITY


def test_integer_price_math_both_orientations_and_v4_fees() -> None:
    assert spot_rate_wad(Q96) == WAD
    assert inverse_spot_rate_wad(Q96) == WAD
    assert effective_cost_wad(Q96, 100) == 1_000_100_010_001_000_101
    assert inverse_effective_cost_wad(Q96, 100) == 1_000_100_010_001_000_101

    sqrt_inv = Q96 * 93 // 100  # token0=ETH, token1=rETH -> P < 1, 1/P > 1
    exact_inv = Fraction((1 << 192) * WAD, sqrt_inv * sqrt_inv)
    assert inverse_spot_rate_wad(sqrt_inv) == exact_inv.numerator // exact_inv.denominator
    exact_cost = exact_inv * 1_000_000 / 999_900
    assert inverse_effective_cost_wad(sqrt_inv, 100) == -(
        -exact_cost.numerator // exact_cost.denominator
    )
    assert (
        inverse_effective_cost_wad(sqrt_inv, 500)
        > inverse_effective_cost_wad(sqrt_inv, 100)
        > inverse_spot_rate_wad(sqrt_inv)
    )

    assert buy_cost_wei(3, WAD // 3 + 1) == 2
    assert buy_cost_wei(0, WAD) == 0

    # UniV4 directional protocol fee + LP fee combination
    proto = 250 | (500 << 12)  # zeroForOne=250, oneForZero=500
    assert v4_effective_swap_fee_pips(100, proto, zero_for_one=True) == 250 + 100 - (
        250 * 100 // 1_000_000
    )
    assert v4_effective_swap_fee_pips(100, proto, zero_for_one=False) == 500 + 100 - (
        500 * 100 // 1_000_000
    )
    assert v4_effective_swap_fee_pips(0x800000, 0, zero_for_one=True) is None
    with pytest.raises(MalformedResponse):
        v4_effective_swap_fee_pips(100, 1001, zero_for_one=True)

    a = {"address": "a", "liquidity": 1, "effective_cost_wad": 10}
    b = {"address": "b", "liquidity": 1, "effective_cost_wad": 9}
    dry = {"address": "c", "liquidity": 0, "effective_cost_wad": 1}
    none_cost = {"address": "d", "liquidity": 100, "effective_cost_wad": None}
    assert select_best_pool([a, b, dry, none_cost]) is b
    assert select_best_pool([dry, none_cost]) is None


# --------------------------------------------------------------------------- 2. log decoders


def test_ekubo_swap_decoder_exact_real_tx_and_boundaries() -> None:
    log116 = _ekubo_log(
        BOT_EKUBO, EKUBO_ETH_RETH_POOL_ID, REAL_EKUBO_DELTA0, REAL_EKUBO_DELTA1, extra_bytes=32
    )
    dec = decode_ekubo_swap_log(log116, 0)
    assert dec is not None
    assert dec["sender"] == BOT_EKUBO
    assert dec["pool_id"] == EKUBO_ETH_RETH_POOL_ID
    assert dec["delta0"] == REAL_EKUBO_DELTA0
    assert dec["delta1"] == REAL_EKUBO_DELTA1
    assert dec["data_bytes"] == 116
    assert dec["is_known_eth_reth_pool"] is True

    extreme = _ekubo_log(BOT_EKUBO, EKUBO_ETH_RETH_POOL_ID, (1 << 127) - 1, -(1 << 127))
    decoded = decode_ekubo_swap_log(extreme, 1)
    assert (
        decoded is not None
        and decoded["delta0"] == (1 << 127) - 1
        and decoded["delta1"] == -(1 << 127)
    )
    for extra_bytes in (0, 31, 33):
        bad = _ekubo_log(BOT_EKUBO, EKUBO_ETH_RETH_POOL_ID, 10, -9, extra_bytes=extra_bytes)
        with pytest.raises(MalformedResponse, match="116"):
            decode_ekubo_swap_log(bad, 2)
    with_topic = {**extreme, "topics": ["0x" + "aa" * 32]}
    assert decode_ekubo_swap_log(with_topic, 3) is None


def test_univ4_and_univ3_swap_decoders_strict_validation() -> None:
    v4 = decode_univ4_swap_log(
        _univ4_log(UNIV4_ETH_RETH_POOL_ID, BOT_V4, -12345, 10000, tick=-1500, fee_pips=300), 4
    )
    assert v4 is not None
    assert v4["pool_id"] == UNIV4_ETH_RETH_POOL_ID and v4["sender"] == BOT_V4
    assert v4["amount0"] == -12345 and v4["amount1"] == 10000
    assert v4["tick"] == -1500 and v4["fee_pips"] == 300 and v4["is_known_eth_reth_pool"] is True

    # Non-canonical int128 sign extension rejected
    bad_v4 = _univ4_log(UNIV4_ETH_RETH_POOL_ID, BOT_V4, 1, -1)
    bad_v4["data"] = "0x" + ("01" + "00" * 31) + bad_v4["data"][66:]
    with pytest.raises(MalformedResponse):
        decode_univ4_swap_log(bad_v4, 0)

    # Wrong data length rejected
    short_v4 = _univ4_log(UNIV4_ETH_RETH_POOL_ID, BOT_V4, 1, -1)
    short_v4["data"] = short_v4["data"][:-64]
    with pytest.raises(MalformedResponse):
        decode_univ4_swap_log(short_v4, 0)

    v3 = decode_univ3_swap_log(_univ3_log(POOL_V3_100, BOT_V3, ROUTER, -500, 600, tick=1200), 5)
    assert v3 is not None
    assert v3["pool_address"] == POOL_V3_100 and v3["amount0"] == -500 and v3["amount1"] == 600
    assert v3["known_reth_weth_fee_pips"] == 100 and v3["tick"] == 1200

    v3_unknown = decode_univ3_swap_log(_univ3_log(UNKNOWN_V3_POOL, BOT_V3, ROUTER, -5, 6), 6)
    assert v3_unknown is not None and v3_unknown["known_reth_weth_fee_pips"] is None


# --------------------------------------------------------------------------- 3. offline mode


def test_offline_receipts_only_real_ekubo_math_and_all_venues(tmp_path: Path) -> None:
    # Dedicated exact-wei check matching real mainnet tx 0xf65959...648f:
    # gas_used=3_000, effective_gas_price=32_813_592_971 -> exact gas_cost = 98_440_778_913_000 wei
    exact_dir = tmp_path / "exact_panel"
    exact_burn = _burn_entry(
        24_000_010, 1, BOT_EKUBO, REAL_EKUBO_RETH, REAL_EKUBO_ETH, base_fee=10**8
    )
    exact_receipt = _raw_receipt(
        24_000_010,
        1,
        BOT_EKUBO,
        3_000,
        32_813_592_971,
        [
            _ekubo_log(BOT_EKUBO, EKUBO_ETH_RETH_POOL_ID, REAL_EKUBO_DELTA0, REAL_EKUBO_DELTA1),
            _burn_log(BOT_EKUBO, REAL_EKUBO_RETH, REAL_EKUBO_ETH),
        ],
    )
    panel_path = _build_panel_on_disk(exact_dir, [exact_burn], [exact_receipt])
    out = tmp_path / "exact_out"
    report = reconstruct(panel_path, out, offline_receipts_only=True)
    assert report["schema"] == SCHEMA and report["mode"] == "offline_receipts_only"
    assert report["execution_eligible"] is False and report["release_permitted"] is False
    assert report["requests_used"] == 0 and report["fault"] is None
    assert not (out / LEDGER_NAME).exists() and not (out / "rpc").exists()
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    assert report["report_sha256"] == sha256_hex(canonical_json(body))

    fill = report["receipt_fills"][0]
    assert fill["venue_class"] == "ekubo_only" and fill["fill_match"] == "exact"
    assert fill["eth_paid_wei"] == str(REAL_EKUBO_DELTA0)
    assert fill["realized_gross_wei"] == "98462699908478"
    assert fill["gas_cost_wei"] == str(REAL_EKUBO_GAS_COST)
    assert fill["realized_net_before_bribe_wei"] == str(98_462_699_908_478 - REAL_EKUBO_GAS_COST)
    assert fill["realized_spread_bps"] == 127
    assert fill["gas_share_of_gross_bps"] == 9997

    # Rich multi-venue offline run
    rich_dir = tmp_path / "rich_panel"
    rich_path = _rich_panel(rich_dir)
    rich_out = tmp_path / "rich_out"
    rich = reconstruct(rich_path, rich_out, offline_receipts_only=True)
    assert rich["panel_evidence_verified"] == {
        "panel_evidence_entries_checked": 11,
        "receipt_response_files_verified": 6,
        "panel_receipts_matched": 6,
        "sha256_all_verified": True,
    }
    assert rich["receipt_aggregates"]["venue_counts"] == dict.fromkeys(VENUE_CLASSES, 1)
    by_tx = {r["tx_hash"]: r for r in rich["receipt_fills"]}
    assert by_tx[_tx(1)]["venue_class"] == "ekubo_only" and by_tx[_tx(1)]["fill_match"] == "exact"
    assert by_tx[_tx(2)]["venue_class"] == "univ4_only" and by_tx[_tx(2)]["fill_match"] == "exact"
    assert by_tx[_tx(2)]["observed_sign_convention"] == "reth_positive_eth_negative"
    assert by_tx[_tx(2)]["observed_pair_orientation"] == "token0_eth_token1_reth"
    assert by_tx[_tx(2)]["realized_gross_wei"] == str(10**16)
    assert by_tx[_tx(3)]["venue_class"] == "univ3_only" and by_tx[_tx(3)]["fill_match"] == "exact"
    assert by_tx[_tx(3)]["tx_burn_count"] == 2 and by_tx[_tx(3)]["realized_gross_wei"] == str(
        4 * 10**15
    )
    assert by_tx[_tx(4)]["venue_class"] == "multi_venue" and by_tx[_tx(4)]["eth_paid_wei"] is None
    assert (
        by_tx[_tx(5)]["venue_class"] == "inventory_only"
        and by_tx[_tx(5)]["coinbase_transfer_wei"] == "7000"
    )
    assert by_tx[_tx(6)]["venue_class"] == "other" and by_tx[_tx(6)]["eth_paid_wei"] is None
    assert rich["receipt_aggregates"]["univ4_sign_convention"] == {
        "matched_receipts": 1,
        "counts_by_convention": {"reth_positive_eth_negative": 1},
        "consistent": True,
    }
    assert rich["receipt_aggregates"]["by_venue"]["ekubo_only"]["n_exact_fill"] == 1
    assert rich["receipt_aggregates"]["by_size_bucket"]["0-0.01reth"]["n_receipts"] == 1
    assert rich["burns"] == [] and rich["overlap_comparisons"] == []


def test_dust_partial_sign_locking_and_foreign_token_guards(tmp_path: Path) -> None:
    pdir = tmp_path / "edge_panel"
    # 1. Ekubo 1-wei dust match
    b1 = _burn_entry(24_000_010, 1, BOT_EKUBO, 10**17, 115 * 10**15)
    r1 = _raw_receipt(
        24_000_010,
        1,
        BOT_EKUBO,
        220_000,
        10**8,
        [
            _ekubo_log(BOT_EKUBO, EKUBO_ETH_RETH_POOL_ID, 114 * 10**15, -(10**17 + 1)),
            _burn_log(BOT_EKUBO, 10**17, 115 * 10**15),
        ],
    )
    # 2. Ekubo partial (diff = 2 wei -> NOT matched!)
    b2 = _burn_entry(24_000_020, 2, BOT_EKUBO, 10**17, 115 * 10**15)
    r2 = _raw_receipt(
        24_000_020,
        2,
        BOT_EKUBO,
        220_000,
        10**8,
        [
            _ekubo_log(BOT_EKUBO, EKUBO_ETH_RETH_POOL_ID, 114 * 10**15, -(10**17 - 2)),
            _burn_log(BOT_EKUBO, 10**17, 115 * 10**15),
        ],
    )
    # 3. Ekubo unknown pool with foreign ERC-20 transfer -> refused as foreign_token_unverified
    b3 = _burn_entry(24_000_030, 3, BOT_EKUBO, 10**17, 115 * 10**15)
    r3 = _raw_receipt(
        24_000_030,
        3,
        BOT_EKUBO,
        220_000,
        10**8,
        [
            _transfer_log(USDC, BOT_EKUBO, EKUBO_CORE, 300_000_000),
            _ekubo_log(BOT_EKUBO, ALT_EKUBO_POOL_ID, 300_000_000, -(10**17)),
            _burn_log(BOT_EKUBO, 10**17, 115 * 10**15),
        ],
    )
    # 4. UniV4 reverse swap sells rETH, even when abs(amount1) equals the burn.
    b4 = _burn_entry(24_000_040, 4, BOT_V4, 10**17, 115 * 10**15)
    r4 = _raw_receipt(
        24_000_040,
        4,
        BOT_V4,
        230_000,
        10**8,
        [
            _univ4_log(UNIV4_ETH_RETH_POOL_ID, BOT_V4, 116 * 10**15, -(10**17)),
            _burn_log(BOT_V4, 10**17, 115 * 10**15),
        ],
    )
    # 5. Matching the amount on a different pool proves neither leg identity nor direction.
    b5 = _burn_entry(24_000_050, 5, BOT_V4, 10**17, 115 * 10**15)
    r5 = _raw_receipt(
        24_000_050,
        5,
        BOT_V4,
        230_000,
        10**8,
        [
            _univ4_log(ALT_V4_POOL_ID, BOT_V4, 10**17, -(114 * 10**15)),
            _burn_log(BOT_V4, 10**17, 115 * 10**15),
        ],
    )
    # 6. Unknown UniV3 pool -> refused as unknown_univ3_pool
    b6 = _burn_entry(24_000_060, 6, BOT_V3, 10**17, 115 * 10**15)
    r6 = _raw_receipt(
        24_000_060,
        6,
        BOT_V3,
        250_000,
        10**8,
        [
            _univ3_log(UNKNOWN_V3_POOL, BOT_V3, BOT_V3, -(10**17), 114 * 10**15),
            _burn_log(BOT_V3, 10**17, 115 * 10**15),
        ],
    )

    path = _build_panel_on_disk(pdir, [b1, b2, b3, b4, b5, b6], [r1, r2, r3, r4, r5, r6])
    report = reconstruct(path, tmp_path / "out", offline_receipts_only=True)
    by_tx = {r["tx_hash"]: r for r in report["receipt_fills"]}

    assert by_tx[_tx(1)]["fill_match"] == "dust_1wei" and by_tx[_tx(1)]["reth_diff_wei"] == "1"
    assert by_tx[_tx(1)]["realized_gross_wei"] == str(10**15)
    assert by_tx[_tx(2)]["fill_match"] == "partial" and by_tx[_tx(2)]["eth_paid_wei"] is None
    assert by_tx[_tx(2)]["reth_diff_wei"] == "-2"
    assert (
        by_tx[_tx(3)]["fill_match"] == "foreign_token_unverified"
        and by_tx[_tx(3)]["eth_paid_wei"] is None
    )
    assert by_tx[_tx(4)]["fill_match"] == "direction_mismatch"
    assert by_tx[_tx(4)]["realized_gross_wei"] is None
    assert by_tx[_tx(5)]["fill_match"] == "unknown_univ4_pool"
    assert by_tx[_tx(5)]["observed_pair_orientation"] is None
    assert by_tx[_tx(6)]["fill_match"] == "unknown_univ3_pool"
    assert report["receipt_aggregates"]["univ4_sign_convention"]["matched_receipts"] == 0
    assert report["receipt_aggregates"]["by_venue"]["ekubo_only"]["n_dust_1wei_fill"] == 1


@pytest.mark.parametrize(
    ("swaps", "expected"),
    [
        ([_ekubo_log(BOT_EKUBO, ALT_EKUBO_POOL_ID, 116, -100)], "unknown_ekubo_pool"),
        ([_ekubo_log(BOT_EKUBO, EKUBO_ETH_RETH_POOL_ID, -116, 100)], "direction_mismatch"),
        (
            [
                _ekubo_log(BOT_EKUBO, EKUBO_ETH_RETH_POOL_ID, 116, -100),
                _ekubo_log(BOT_EKUBO, EKUBO_ETH_RETH_POOL_ID, 0, 0, log_index=2),
            ],
            "direction_mismatch",
        ),
        ([_univ4_log(WSTETH_V4_POOL_ID, BOT_V4, -116, 100)], "unknown_univ4_pool"),
        ([_univ4_log(DIRECT_V4_IDS[0], BOT_V4, -100, 116)], "partial"),
        (
            [
                _univ4_log(DIRECT_V4_IDS[0], BOT_V4, -60, 50),
                _univ4_log(DIRECT_V4_IDS[1], BOT_V4, -56, 50, log_index=3),
            ],
            "multiple_univ4_pools",
        ),
        ([_univ4_log(DIRECT_V4_IDS[1], BOT_V4, -116, 100)], "exact"),
        ([_univ4_log(DIRECT_V4_IDS[0], BOT_V4, -116, 100)], "exact"),
    ],
)
def test_only_forward_direct_fills_are_priced(
    tmp_path: Path, swaps: list[dict[str, Any]], expected: str
) -> None:
    burner = BOT_EKUBO if swaps[0]["address"] == EKUBO_CORE else BOT_V4
    burn = _burn_entry(FROM_BLOCK, 1, burner, 100, 115)
    receipt = _raw_receipt(
        FROM_BLOCK, 1, burner, 230_000, 10**8, [*swaps, _burn_log(burner, 100, 115)]
    )
    panel = _build_panel_on_disk(tmp_path / "panel", [burn], [receipt])
    report = reconstruct(panel, tmp_path / "out", offline_receipts_only=True)
    row = report["receipt_fills"][0]
    assert row["fill_match"] == expected
    if expected == "exact":
        assert row["realized_gross_wei"] == "-1"
        assert row["gas_share_of_gross_bps"] is None
        assert row["observed_pair_orientation"] == "token0_eth_token1_reth"
        assert row["fill_pool_id_or_address"] in DIRECT_V4_IDS
    else:
        assert row["eth_paid_wei"] is None
        assert row["realized_gross_wei"] is None
        assert report["receipt_aggregates"]["all"]["n_exact_fill"] == 0


@pytest.mark.parametrize(
    "burn_log",
    [
        _burn_log(BOT_EKUBO, 100, 115),
        _burn_log(BOT_V4, 101, 115),
        _burn_log(BOT_V4, 100, 116),
        _burn_log(BOT_V4, 100, 115, log_index=11),
        {**_burn_log(BOT_V4, 100, 115), "data": "0x"},
    ],
)
def test_receipt_burn_must_match_panel_before_pricing(
    tmp_path: Path, burn_log: dict[str, Any]
) -> None:
    burn = _burn_entry(FROM_BLOCK, 1, BOT_V4, 100, 115)
    logs = [_univ4_log(DIRECT_V4_IDS[0], BOT_V4, -110, 100), burn_log]
    receipt = _raw_receipt(FROM_BLOCK, 1, BOT_V4, 230_000, 10**8, logs)
    panel = _build_panel_on_disk(tmp_path / "panel", [burn], [receipt])
    with pytest.raises(ValueError, match="TokensBurned"):
        reconstruct(panel, tmp_path / "out", offline_receipts_only=True)
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    "conflict",
    [
        {"transactionHash": _tx(2)},
        {"transactionIndex": "0x1"},
        {"blockNumber": hex(FROM_BLOCK + 1)},
        {"blockHash": _tx(FROM_BLOCK + 1)},
        {"logIndex": "0xa"},
    ],
)
def test_out_of_receipt_swap_identity_rejected(tmp_path: Path, conflict: dict[str, str]) -> None:
    burn = _burn_entry(FROM_BLOCK, 1, BOT_V4, 100, 115)
    swap = {**_univ4_log(DIRECT_V4_IDS[0], BOT_V4, -110, 100), **conflict}
    receipt = _raw_receipt(
        FROM_BLOCK, 1, BOT_V4, 230_000, 10**8, [swap, _burn_log(BOT_V4, 100, 115)]
    )
    panel = _build_panel_on_disk(tmp_path / "panel", [burn], [receipt])
    with pytest.raises(ValueError, match="inconsistent identity"):
        reconstruct(panel, tmp_path / "out", offline_receipts_only=True)


def test_offline_evidence_integrity_fails_closed(tmp_path: Path) -> None:
    pdir = tmp_path / "panel_dir"
    panel_path = _rich_panel(pdir)

    # 1. Tampered receipt response byte
    target = pdir / "rpc" / "002-eth_getTransactionReceipt.response"
    orig = target.read_bytes()
    target.write_bytes(orig + b" ")
    with pytest.raises(ValueError, match="response_sha256 mismatch"):
        reconstruct(panel_path, tmp_path / "o1", offline_receipts_only=True)
    target.write_bytes(orig)

    # 2. Tampered non-receipt evidence byte (eth_feeHistory)
    fee_resp = pdir / "rpc" / "009-eth_feeHistory.response"
    fee_orig = fee_resp.read_bytes()
    fee_resp.write_bytes(fee_orig + b" ")
    with pytest.raises(ValueError, match="response_sha256 mismatch"):
        reconstruct(panel_path, tmp_path / "o2", offline_receipts_only=True)
    fee_resp.write_bytes(fee_orig)

    # 3. Missing retained receipt file for a panel receipt
    missing_dir = tmp_path / "missing_panel"
    burn = _burn_entry(24_000_010, 1, TRACKED, 10**16, 115 * 10**14)
    raw_r = _raw_receipt(
        24_000_010, 1, TRACKED, 140_000, 10**8, [_burn_log(TRACKED, 10**16, 115 * 10**14)]
    )
    p_missing = _build_panel_on_disk(missing_dir, [burn], [raw_r])
    raw_panel = json.loads(p_missing.read_bytes())
    raw_panel["evidence"] = []
    raw_panel["panel_sha256"] = sha256_hex(
        canonical_json({k: v for k, v in raw_panel.items() if k != "panel_sha256"})
    )
    p_missing.write_bytes(canonical_json(raw_panel))
    with pytest.raises(ValueError, match="missing verified retained rpc/ response file"):
        reconstruct(p_missing, tmp_path / "o3", offline_receipts_only=True)

    # 4. Path escape in evidence entry
    esc_dir = tmp_path / "escape_panel"
    p_esc = _build_panel_on_disk(esc_dir, [burn], [raw_r])
    raw_esc = json.loads(p_esc.read_bytes())
    raw_esc["evidence"][0]["response_path"] = "../panel.json"
    raw_esc["panel_sha256"] = sha256_hex(
        canonical_json({k: v for k, v in raw_esc.items() if k != "panel_sha256"})
    )
    p_esc.write_bytes(canonical_json(raw_esc))
    with pytest.raises(ValueError, match="escapes rpc/"):
        reconstruct(p_esc, tmp_path / "o4", offline_receipts_only=True)

    # 5. Symlinked evidence file refused
    sym_dir = tmp_path / "sym_panel"
    p_sym = _build_panel_on_disk(sym_dir, [burn], [raw_r])
    resp_file = sym_dir / "rpc" / "001-eth_getTransactionReceipt.response"
    real_copy = sym_dir / "rpc" / "real.bin"
    real_copy.write_bytes(resp_file.read_bytes())
    resp_file.unlink()
    resp_file.symlink_to(real_copy)
    with pytest.raises(ValueError, match="symlink"):
        reconstruct(p_sym, tmp_path / "o5", offline_receipts_only=True)


# --------------------------------------------------------------------------- 4. multicall & quotes


def test_multicall_quoterv2_allowfailure_and_v4_stateview_edges() -> None:
    v4_ids = (UNIV4_ETH_RETH_POOL_ID, ALT_V4_POOL_ID, FOREIGN_V4_POOL_ID)
    amounts = (10**17, 5 * 10**18)
    calls = block_subcalls(24_000_009, v4_ids, amounts)
    data = encode_aggregate3(calls)
    assert data.startswith("0x" + SEL_AGGREGATE3.hex())

    # Check exact QuoterV2 calldata encoding
    q_call = encode_quote_exact_output_single(WETH, RETH_TOKEN, 10**17, 100, 0)
    assert q_call[:4] == SEL_QUOTE_EXACT_OUTPUT_SINGLE and len(q_call) == 4 + 160

    # Build returns:
    # - v4 pool 0 (known ETH/rETH): ok, token0=ETH token1=rETH
    # - v4 pool 1 (alt): dynamic fee flag 0x800000 -> effective_cost_wad=None
    # - v4 pool 2 (foreign USDC/ETH price ~ 3000): non_reth_eth_or_unverified -> not priced!
    # - amount 0 (0.1 rETH): fee=100 reverts (thin pool!), fee=500 succeeds
    # - amount 1 (5 rETH): BOTH fee=100 and fee=500 revert -> insufficient_liquidity!
    sqrt_v3 = Q96 * 1075 // 1000
    spot_500 = buy_cost_wei(10**17, effective_cost_wad(sqrt_v3, 500))
    quote_500_in = spot_500 + 250_000_000_000_000
    items: list[tuple[bool, bytes]] = [
        (True, _word(24_000_009)),
        (True, _word(0xABCD)),
        (True, _word(1_150_000_000_000_000_000)),
    ]
    for _, fee in UNIV3_POOLS:
        slot0 = _word(sqrt_v3) + _int_word(1400) + _word(0) * 5
        items.extend(
            [
                (True, _address_word(RETH_TOKEN)),
                (True, _address_word(WETH)),
                (True, _word(fee)),
                (True, slot0),
                (True, _word(10**21)),
            ]
        )
    # StateView pairs
    items.extend(
        [
            (True, _word(Q96 * 930 // 1000) + _int_word(-1450) + _word(0) + _word(100)),
            (True, _word(10**21)),
            (True, _word(Q96 * 931 // 1000) + _int_word(-1430) + _word(0) + _word(0x800000)),
            (True, _word(10**21)),
            (True, _word(Q96 * 55) + _int_word(80_000) + _word(0) + _word(500)),  # price ~ 3025
            (True, _word(10**21)),
        ]
    )
    # QuoterV2 results (2 amounts x 2 fees = 4)
    items.extend(
        [
            (False, b"\x08\xc3\x79\xa0" + b"\x00" * 32),  # 0.1 rETH fee=100 reverts
            (True, _word(quote_500_in) + _word(sqrt_v3 + 500) + _word(2) + _word(120_000)),
            (False, b""),  # 5 rETH fee=100 reverts
            (False, b"\x4e\x48\x7b\x71"),  # 5 rETH fee=500 reverts (Panic)
        ]
    )

    decoded = decode_aggregate3_raw(_encode_aggregate3_returns(items), len(calls))
    state = parse_block_state(24_000_010, decoded, v4_pool_ids=v4_ids, quote_amounts=amounts)
    assert state["best_univ4_spot_pool"] == UNIV4_ETH_RETH_POOL_ID
    assert state["univ4_pools"][0]["pair_orientation"] == "token0_eth_token1_reth"
    assert state["univ4_pools"][1]["swap_fee_pips"] is None
    assert state["univ4_pools"][1]["effective_cost_wad"] is None
    assert state["univ4_pools"][2]["pair_orientation"] == "non_reth_eth_or_unverified"
    assert state["univ4_pools"][2]["effective_cost_wad"] is None

    q_small = state["univ3_quoterv2_quotes"][str(10**17)]
    assert q_small[0]["status"] == "insufficient_liquidity"
    assert q_small[0]["revert_selector"] == "0x08c379a0"
    assert q_small[1]["status"] == "quoted" and q_small[1]["amount_in_wei"] == quote_500_in
    assert q_small[1]["price_impact_wei"] == 250_000_000_000_000

    q_big = state["univ3_quoterv2_quotes"][str(5 * 10**18)]
    assert all(q["status"] == "insufficient_liquidity" for q in q_big)
    assert q_big[1]["revert_selector"] == "0x4e487b71"


# --------------------------------------------------------------------------- 5. end-to-end full


def test_full_mode_end_to_end_overlap_and_quoterv2_impact(tmp_path: Path) -> None:
    pdir = tmp_path / "panel_dir"
    panel_path = _rich_panel(pdir)
    out = tmp_path / "out"
    # Make fee=100 revert on burns >= 10 rETH so block 24_000_060 (15 rETH) tests partial revert!
    node = FakeArchiveNode(
        out,
        quoter_impact_bps={100: 150, 500: 80},
        quoter_revert_min_amount={100: 10 * 10**18, 500: 14 * 10**18},
    )
    report = reconstruct(
        panel_path,
        out,
        rpc_url=URL,
        min_interval_ms=0,
        http_post=node,
        sleep=lambda _: None,
    )
    assert report["schema"] == SCHEMA and report["mode"] == "full" and report["fault"] is None
    assert report["execution_eligible"] is False and report["release_permitted"] is False
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    assert report["report_sha256"] == sha256_hex(canonical_json(body))
    assert json.loads((out / REPORT_NAME).read_bytes()) == report
    # 1 eth_chainId + 7 unique burn blocks
    assert report["requests_used"] == 8 and len(node.calls) == 8
    assert report["window"]["fetched_blocks"] == 7 and len(report["burns"]) == 8
    assert len(report["overlap_comparisons"]) == 6
    assert report["v4_pool_ids"] == list(DIRECT_V4_IDS)
    assert report["shadow_only"] is True
    assert report["direct_quote_validation"]["status"] == "insufficient_evidence"
    assert report["direct_quote_validation"]["matched_quotes"] == 0
    assert report["direct_quote_validation"]["median_absolute_error_bps"] is None
    assert report["direct_quote_validation"]["exact_receipts_by_pool"] == {
        EKUBO_ETH_RETH_POOL_ID: 1,
        DIRECT_V4_IDS[0]: 1,
        DIRECT_V4_IDS[1]: 0,
    }

    # Check Ekubo overlap comparison (tx 1): realized Ekubo cost vs UniV3 spot vs UniV3 QuoterV2
    ov = {r["tx_hash"]: r for r in report["overlap_comparisons"]}
    ek = ov[_tx(1)]
    assert ek["venue_class"] == "ekubo_only"
    assert ek["ekubo_realized_eth_paid_wei"] == str(REAL_EKUBO_DELTA0)
    assert ek["univ3_quoterv2_status"] == "quoted"
    assert int(ek["univ3_quoterv2_executable_cost_wei"]) > int(ek["univ3_spot_buy_cost_wei"])
    assert int(ek["univ3_price_impact_wei"]) > 0
    # Ekubo beat UniV3 QuoterV2 (positive savings!)
    assert int(ek["realized_vs_univ3_quoterv2_savings_wei"]) > 0
    assert ek["realized_vs_univ3_quoterv2_savings_bps"] > 0

    # Check multi-burn tx 3 overlap: uses exact tx total 4e17 for QuoterV2!
    v3_ov = ov[_tx(3)]
    assert v3_ov["tx_reth_burned_wei"] == str(4 * 10**17)
    assert v3_ov["univ3_quoterv2_status"] == "quoted"

    # Check 15 rETH burn (tx 6): both UniV3 pools reverted -> insufficient_liquidity honestly!
    big_ov = ov[_tx(6)]
    assert big_ov["univ3_quoterv2_status"] == "insufficient_liquidity"
    assert big_ov["univ3_quoterv2_executable_cost_wei"] is None

    # Check comparison aggregates
    ov_agg = report["comparison_aggregates"]["overlap"]
    assert ov_agg["n_receipts"] == 6
    assert ov_agg["univ3_quoterv2_quoted_n"] == 5
    assert ov_agg["univ3_quoterv2_insufficient_liquidity_n"] == 1
    assert ov_agg["ekubo_realized_vs_univ3"]["n_realized_overlap"] == 1
    assert ov_agg["ekubo_realized_vs_univ3"]["cheaper_than_univ3_quoterv2"]["share_bps"] == 10_000
    assert ov_agg["univ4_realized_vs_univ3"]["n_realized_overlap"] == 1
    assert ov_agg["univ3_realized_vs_univ3"]["n_realized_overlap"] == 1

    # Check block_quote_amounts included multi-burn tx total
    panel_obj = load_burn_panel(panel_path)
    assert block_quote_amounts(panel_obj, 24_000_030) == (10**17, 3 * 10**17, 4 * 10**17)


def test_unrelated_pool_near_exchange_rate_never_sets_eth_price(tmp_path: Path) -> None:
    panel = _rich_panel(tmp_path / "panel")
    out = tmp_path / "out"
    node = FakeArchiveNode(
        out,
        v4_states={WSTETH_V4_POOL_ID: (True, Q96 * 93 // 100, -1451, 0, 500, True, 10**21)},
    )
    report = reconstruct(
        panel,
        out,
        rpc_url=URL,
        v4_pool_ids=(WSTETH_V4_POOL_ID,),
        min_interval_ms=0,
        http_post=node,
    )
    assert report["fault"] is None and report["requests_used"] == 8
    for state in report["block_states"]:
        assert state["best_univ4_spot_pool"] is None
        unknown = next(p for p in state["univ4_pools"] if p["pool_id"] == WSTETH_V4_POOL_ID)
        assert unknown["status"] == "unknown_univ4_pool"
        assert unknown["effective_cost_wad"] is None
    assert all(row["univ4_spot_buy_cost_wei"] is None for row in report["burns"])


def test_direct_multicall_faults_and_panel_receipt_mismatch(tmp_path: Path) -> None:
    # Direct ReconstructionFault checks on parse_block_state
    calls = block_subcalls(24_000_009, (UNIV4_ETH_RETH_POOL_ID,), (10**17,))
    bad_items = [(False, b"")] + [(True, _word(1))] * (len(calls) - 1)
    with pytest.raises(ReconstructionFault) as info:
        parse_block_state(
            24_000_010, bad_items, v4_pool_ids=(UNIV4_ETH_RETH_POOL_ID,), quote_amounts=(10**17,)
        )
    assert info.value.error_type == "SubcallFailed"

    with pytest.raises(MalformedResponse):
        decode_aggregate3_raw("0x", len(calls))
    with pytest.raises(MalformedResponse):
        decode_aggregate3_raw("0xzz", len(calls))

    # Retained receipt disagreeing with panel gas_used fails closed
    pdir = tmp_path / "mismatch_panel"
    burn = _burn_entry(24_000_010, 1, TRACKED, 10**16, 115 * 10**14)
    raw_r = _raw_receipt(
        24_000_010, 1, TRACKED, 140_000, 10**8, [_burn_log(TRACKED, 10**16, 115 * 10**14)]
    )
    p_path = _build_panel_on_disk(pdir, [burn], [raw_r])
    # Rewrite retained receipt with altered gasUsed AND matching SHA-256; cross-check catches it
    tampered_r = {**raw_r, "gasUsed": hex(140_001)}
    resp_bytes = canonical_json({"jsonrpc": "2.0", "id": 1, "result": tampered_r})
    (pdir / "rpc" / "001-eth_getTransactionReceipt.response").write_bytes(resp_bytes)
    raw_panel = json.loads(p_path.read_bytes())
    raw_panel["evidence"][0]["response_sha256"] = sha256_hex(resp_bytes)
    raw_panel["panel_sha256"] = sha256_hex(
        canonical_json({k: v for k, v in raw_panel.items() if k != "panel_sha256"})
    )
    p_path.write_bytes(canonical_json(raw_panel))
    with pytest.raises(ValueError, match="gasUsed"):
        reconstruct(p_path, tmp_path / "o_mismatch", offline_receipts_only=True)

    # Full mode works cleanly on a panel with 0 sampled receipts
    zero_r_dir = tmp_path / "zero_receipts"
    p_zero = _build_panel_on_disk(zero_r_dir, [burn], [])
    out_zero = tmp_path / "out_zero"
    rep_zero = reconstruct(
        p_zero,
        out_zero,
        rpc_url=URL,
        min_interval_ms=0,
        http_post=FakeArchiveNode(out_zero),
        sleep=lambda _: None,
    )
    assert rep_zero["fault"] is None and rep_zero["receipt_fills"] == []
    assert rep_zero["overlap_comparisons"] == [] and len(rep_zero["burns"]) == 1


# --------------------------------------------------------------------------- 6. faults & resume


@pytest.mark.parametrize(
    ("node_kwargs", "error_type"),
    [
        ({"fail": {3: (429, b"")}}, "RateLimited"),
        ({"fail": {2: (500, b"")}}, "HttpStatus"),
        ({"fail": {2: (200, b'{"jsonrpc":"2.0","id":2,"error":{"code":-32000}}')}}, "JsonRpcError"),
        ({"fail": {2: (200, b'{"jsonrpc":"2.0","id":2,"result":1.5}')}}, "MalformedResponse"),
        ({"chain": "0x2"}, "ChainIdMismatch"),
        ({"failed_mandatory": (2,)}, "SubcallFailed"),
        ({"block_number_override": 999}, "BlockNumberMismatch"),
        ({"token0_override": WETH}, "PoolTokenMismatch"),
        ({"fee_overrides": {POOL_V3_100: 3000}}, "PoolFeeMismatch"),
        ({"quoter_corrupt_return": True}, "MalformedResponse"),
    ],
)
def test_one_shot_faults_write_partial_report_and_stop(
    tmp_path: Path, node_kwargs: dict[str, Any], error_type: str
) -> None:
    panel_path = _rich_panel(tmp_path / "panel_dir")
    out = tmp_path / "out"
    node = FakeArchiveNode(out, **node_kwargs)
    report = reconstruct(
        panel_path, out, rpc_url=URL, min_interval_ms=0, http_post=node, sleep=lambda _: None
    )
    assert report["fault"] is not None and report["fault"]["error_type"] == error_type
    assert len(node.calls) == report["requests_used"] <= 3
    # Offline receipt fills are STILL present even if archive RPC faulted!
    assert len(report["receipt_fills"]) == 6
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    assert report["report_sha256"] == sha256_hex(canonical_json(body))


def test_resume_replays_verified_responses_on_original_ledger(tmp_path: Path) -> None:
    panel_path = _rich_panel(tmp_path / "panel_dir")
    out = tmp_path / "out"
    first = FakeArchiveNode(out, fail={4: (429, b"")})
    partial = reconstruct(
        panel_path, out, rpc_url=URL, min_interval_ms=0, http_post=first, sleep=lambda _: None
    )
    assert partial["fault"]["error_type"] == "RateLimited"
    assert partial["requests_used"] == 4 and partial["window"]["fetched_blocks"] == 2

    second = FakeArchiveNode(out)
    second.reserved_before = 4
    resumed = reconstruct(
        panel_path,
        out,
        rpc_url=URL,
        min_interval_ms=0,
        resume=True,
        http_post=second,
        sleep=lambda _: None,
    )
    assert resumed["fault"] is None and resumed["replayed_responses"] == 3
    assert [m for m, _ in second.calls] == ["eth_call"] * 5  # remaining 5 blocks only
    assert resumed["requests_used"] == 9 and len(resumed["evidence"]) == 9
    assert resumed["window"]["fetched_blocks"] == 7
    assert (out / "executable_quotes.attempt-1.json").exists()
    assert (out / "resume-1.json").exists()

    # Compare against fresh full run -> identical burns & overlap comparisons!
    fresh_out = tmp_path / "fresh"
    fresh = reconstruct(
        panel_path,
        fresh_out,
        rpc_url=URL,
        min_interval_ms=0,
        http_post=FakeArchiveNode(fresh_out),
        sleep=lambda _: None,
    )
    assert fresh["burns"] == resumed["burns"]
    assert fresh["overlap_comparisons"] == resumed["overlap_comparisons"]
    assert fresh["comparison_aggregates"] == resumed["comparison_aggregates"]


def test_resume_refuses_tampered_mismatched_and_completed_runs(tmp_path: Path) -> None:
    panel_path = _rich_panel(tmp_path / "panel_dir")
    out = tmp_path / "out"
    reconstruct(
        panel_path,
        out,
        rpc_url=URL,
        min_interval_ms=0,
        http_post=FakeArchiveNode(out, fail={3: (429, b"")}),
        sleep=lambda _: None,
    )
    resp = out / "rpc" / "002-eth_call.response"
    orig = resp.read_bytes()
    resp.write_bytes(orig + b" ")
    with pytest.raises(ValueError, match="do not verify"):
        reconstruct(
            panel_path,
            out,
            rpc_url=URL,
            min_interval_ms=0,
            resume=True,
            http_post=FakeArchiveNode(out),
            sleep=lambda _: None,
        )
    resp.write_bytes(orig)

    with pytest.raises(ValueError, match="rpc-url"):
        reconstruct(
            panel_path,
            out,
            rpc_url="https://other.invalid/",
            min_interval_ms=0,
            resume=True,
            http_post=FakeArchiveNode(out),
            sleep=lambda _: None,
        )
    with pytest.raises(ValueError, match="policy changed"):
        reconstruct(
            panel_path,
            out,
            rpc_url=URL,
            max_requests=299,
            min_interval_ms=0,
            resume=True,
            http_post=FakeArchiveNode(out, cap=299),
            sleep=lambda _: None,
        )
    with pytest.raises(ValueError, match="v4_pool_ids"):
        reconstruct(
            panel_path,
            out,
            rpc_url=URL,
            v4_pool_ids=(FOREIGN_V4_POOL_ID,),
            min_interval_ms=0,
            resume=True,
            http_post=FakeArchiveNode(out),
            sleep=lambda _: None,
        )


def test_cli_offline_full_and_refusals(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    panel_path = _rich_panel(tmp_path / "panel_dir")

    # 1. Offline CLI returns 0
    off_out = tmp_path / "cli_off"
    code = main(["--panel", str(panel_path), "--out", str(off_out), "--offline-receipts-only"])
    assert code == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["mode"] == "offline_receipts_only" and summary["requests_used"] == 0
    assert summary["decoded_receipts"] == 6

    # 2. Refuses --resume with --offline-receipts-only
    assert (
        main(
            [
                "--panel",
                str(panel_path),
                "--out",
                str(tmp_path / "bad_combo"),
                "--offline-receipts-only",
                "--resume",
            ]
        )
        == 2
    )
    assert not (tmp_path / "bad_combo").exists()

    # 3. Refuses bad RPC URL without creating output
    assert (
        main(
            [
                "--panel",
                str(panel_path),
                "--out",
                str(tmp_path / "bad_url"),
                "--rpc-url",
                "http://insecure.invalid",
            ]
        )
        == 2
    )
    assert not (tmp_path / "bad_url").exists()

    # 4. Refuses max_blocks + 1 > max_requests
    assert (
        main(
            [
                "--panel",
                str(panel_path),
                "--out",
                str(tmp_path / "bad_cap"),
                "--rpc-url",
                URL,
                "--max-blocks",
                "10",
                "--max-requests",
                "10",
            ]
        )
        == 2
    )

    # 5. Faulted full CLI returns 1
    fault_out = tmp_path / "cli_fault"
    code = main(
        [
            "--panel",
            str(panel_path),
            "--out",
            str(fault_out),
            "--rpc-url",
            URL,
            "--min-interval-ms",
            "0",
        ],
        http_post=FakeArchiveNode(fault_out, fail={2: (429, b"")}),
    )
    assert code == 1 and (fault_out / REPORT_NAME).is_file()


@pytest.mark.parametrize(
    "defect",
    [
        "absent_logs",
        "wrong_filter",
        "gap",
        "empty_logs",
        "duplicate",
        "removed",
        "wrong_timestamp",
        "conflicting_hash",
        "missing_fee",
        "wrong_base",
        "wrong_priority",
        "request_bool",
        "response_bool",
        "missing_receipt",
        "count",
        "symlink_parent",
    ],
)
def test_resealed_evidence_must_reproduce_burn_and_fee(tmp_path: Path, defect: str) -> None:
    burn = _burn_entry(FROM_BLOCK, 1, BOT_V4, 100, 115)
    receipt = _raw_receipt(
        FROM_BLOCK,
        1,
        BOT_V4,
        230_000,
        10**8,
        [_univ4_log(DIRECT_V4_IDS[0], BOT_V4, -110, 100), _burn_log(BOT_V4, 100, 115)],
    )
    panel = _build_panel_on_disk(tmp_path / "real" / "input", [burn], [receipt])
    doc = json.loads(panel.read_bytes())
    records = doc["evidence"]
    if defect in ("absent_logs", "missing_fee"):
        del records[1 if defect == "absent_logs" else 2]
        doc["requests_used"] = len(records)
    elif defect == "count":
        doc["requests_used"] += 1
    elif defect == "wrong_priority":
        doc["receipts"][0]["priority_fee_wei"] = "50000000"
    elif defect == "missing_receipt":
        doc["receipts"] = []
    elif defect == "symlink_parent":
        (tmp_path / "alias").symlink_to(tmp_path / "real", target_is_directory=True)
        panel = tmp_path / "alias" / "input" / "panel.json"
    else:
        index = 2 if defect == "wrong_base" else (0 if defect.endswith("_bool") else 1)
        entry = records[index]
        kind = "request" if defect in ("wrong_filter", "gap", "request_bool") else "response"
        path = panel.parent / entry[f"{kind}_path"]
        obj = json.loads(path.read_bytes())
        if defect.endswith("_bool"):
            obj["id"] = True
        elif defect == "wrong_filter":
            obj["params"][0]["address"] = WETH
        elif defect == "gap":
            obj["params"][0]["toBlock"] = hex(TO_BLOCK - 1)
        elif defect == "empty_logs":
            obj["result"] = []
        elif defect == "duplicate":
            obj["result"].append(obj["result"][0])
        elif defect == "removed":
            obj["result"][0]["removed"] = True
        elif defect == "wrong_timestamp":
            log = obj["result"][0]
            log["data"] = log["data"][:-64] + _word(1_700_000_001).hex()
        elif defect == "conflicting_hash":
            obj["result"][0]["blockHash"] = _tx(123)
        elif defect == "wrong_base":
            obj["result"]["baseFeePerGas"][0] = "0x1"
        path.write_bytes(json.dumps(obj).encode())
        entry[f"{kind}_sha256"] = sha256_hex(path.read_bytes())
    doc["panel_sha256"] = compute_panel_sha256(doc)
    panel.write_bytes(canonical_json(doc))
    with pytest.raises(ValueError):
        reconstruct(panel, tmp_path / "out", offline_receipts_only=True)
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("defect", ["head", "height", "tx_slot", "log_slot", "out_of_order", "fee"])
def test_receipts_share_one_block_identity_and_order(tmp_path: Path, defect: str) -> None:
    block = TO_BLOCK if defect == "head" else FROM_BLOCK
    burns, receipts = [], []
    for i in range(2):
        tx_index = 0 if defect == "tx_slot" else (1 - i if defect == "out_of_order" else i)
        position = 2 * i
        fee = 10**8 + (i if defect == "fee" else 0)
        burn = _burn_entry(
            block,
            i + 1,
            BOT_V4,
            100,
            115,
            tx_index=tx_index,
            log_index=position + 1,
            base_fee=fee,
        )
        receipt = _raw_receipt(
            block,
            i + 1,
            BOT_V4,
            230_000,
            2 * 10**8,
            [
                _univ4_log(
                    DIRECT_V4_IDS[0],
                    BOT_V4,
                    -110,
                    100,
                    log_index=(0 if defect == "log_slot" else position),
                ),
                _burn_log(BOT_V4, 100, 115, position + 1),
            ],
        )
        for item in (receipt, *receipt["logs"]):
            item["transactionIndex"] = hex(tx_index)
            if defect == "height" and i == 1:
                item["blockHash"] = _tx(block + 1)
        burns.append(burn)
        receipts.append(receipt)
    path = _build_panel_on_disk(tmp_path / "panel", burns, receipts)
    with pytest.raises(ValueError):
        load_verified_panel_receipts(path)


@pytest.mark.parametrize("defect", ["payment", "reverted", "header_fee", "missing_trace"])
def test_retained_header_and_traced_cost_agree_with_panel(tmp_path: Path, defect: str) -> None:
    path = _rich_panel(tmp_path / "panel")
    doc = json.loads(path.read_bytes())
    if defect == "payment":
        doc["trace_probe"]["coinbase_transfer_wei"] = "1"
    elif defect == "missing_trace":
        doc["evidence"].pop()
        doc["requests_used"] -= 1
    else:
        entry = doc["evidence"][-1 if defect == "reverted" else -2]
        source = path.parent / entry["response_path"]
        response = json.loads(source.read_bytes())
        if defect == "reverted":
            response["result"]["error"] = "execution reverted"
        else:
            response["result"]["baseFeePerGas"] = "0x1"
        source.write_bytes(canonical_json(response))
        entry["response_sha256"] = sha256_hex(source.read_bytes())
    doc["panel_sha256"] = compute_panel_sha256(doc)
    path.write_bytes(canonical_json(doc))
    with pytest.raises(ValueError):
        load_verified_panel_receipts(path)


def test_export_retained_headers_and_head_fallback(tmp_path: Path) -> None:
    path = _rich_panel(tmp_path / "panel")
    doc = json.loads(path.read_bytes())
    headers: dict[int, dict[str, Any]] = {}
    head_hash = doc["head_block_hash"]
    payment = json.loads((path.parent / doc["evidence"][-2]["response_path"]).read_bytes())
    payment_block = int(payment["result"]["number"], 16)
    fallback = _build_panel_on_disk(tmp_path / "fallback", [doc["burns"][-1]], [])
    load_verified_panel_receipts(fallback, retained_headers=headers)
    assert headers == {TO_BLOCK: {"hash": head_hash}}
    panel, _, _ = load_verified_panel_receipts(path, retained_headers=headers)
    assert headers == {
        panel.head_block: {"hash": head_hash, "number": hex(TO_BLOCK)},
        payment_block: payment["result"],
    }
    load_verified_panel_receipts(fallback, retained_headers=headers)
    assert headers[TO_BLOCK]["number"] == hex(TO_BLOCK)


@pytest.mark.parametrize("defect", ["panel_head", "prior_hash", "prior_fee", "truncated"])
def test_retained_headers_reject_conflicts_without_partial_export(
    tmp_path: Path, defect: str
) -> None:
    path = _rich_panel(tmp_path / "panel")
    doc = json.loads(path.read_bytes())
    payment = json.loads((path.parent / doc["evidence"][-2]["response_path"]).read_bytes())
    payment_block = int(payment["result"]["number"], 16)
    headers: dict[int, dict[str, Any]] = {}
    if defect == "panel_head":
        doc["head_block_hash"] = _tx(101)
    elif defect == "prior_hash":
        headers[payment_block] = {"hash": _tx(101)}
    elif defect == "prior_fee":
        headers[payment_block] = {**payment["result"], "baseFeePerGas": "0x1"}
    else:
        doc["evidence"].pop()
        doc["requests_used"] -= 1
    doc["panel_sha256"] = compute_panel_sha256(doc)
    path.write_bytes(canonical_json(doc))
    before = repr(headers)
    with pytest.raises(ValueError):
        load_verified_panel_receipts(path, retained_headers=headers)
    assert repr(headers) == before
