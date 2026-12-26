"""Offline unit tests for scripts/collect_reth_burn_bribe_traces.py (synthetic transports)."""

import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest

from oasis_agent.fastpath.burn_bribe_model import fit_bribe_model, load_bribe_traces
from oasis_agent.fastpath.burn_competition import (
    BASE_FEE_BAND_LABELS,
    BURN_PANEL_SCHEMA,
    ETHER_DEPOSITED_TOPIC0,
    RETH_TOKEN,
    TOKENS_BURNED_TOPIC0,
    WETH,
    BurnerClass,
    load_burn_panel,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts.collect_reth_burn_bribe_traces import (
    ALLOWED_METHODS,
    ALLOWED_METHODS_WITH_RECEIPTS,
    INVENTORY_ONLY_VENUE,
    LEDGER_NAME,
    SCHEMA,
    SEL_DISTRIBUTE_BALANCE,
    SEL_RETH_BURN,
    SELECTION_FILTERS_NAME,
    SELECTION_FILTERS_SCHEMA,
    SOURCE_ALIAS,
    TRACE_CONFIG,
    TRACES_NAME,
    VENUE_ADDRESSES,
    CollectorFault,
    MalformedResponse,
    _Rpc,
    collect_bribe_traces,
    load_excluded_tx_hashes,
    main,
    parse_block_header,
    parse_fetched_receipt,
    select_trace_receipts,
    validate_rpc_url,
    walk_call_tree,
)

INV = "0x000000003f645570b6f04a9db0f0623c96a2b081"
ATM = "0x" + "a1" * 20
BOT = "0x" + "c0" * 20
MINER_A = "0x" + "95" * 20
MINER_B = "0x" + "96" * 20
MP1 = "0x" + "11" * 20
MP2 = "0x" + "22" * 20
DELEGATE = "0x" + "de" * 20
HOST = "example" + ".invalid"
URL = "https://" + HOST + "/rpc"
FROM_BLOCK, TO_BLOCK = 20_000_000, 20_005_000
HEAD_HASH = "0x" + "ab" * 32


def _tx(n: int) -> str:
    return "0x" + f"{n:064x}"


def _bhash(block: int) -> str:
    return "0x" + f"{block:064x}"


def _burn(
    block: int,
    tx_n: int,
    burner: str,
    reth: int,
    *,
    eth: int | None = None,
    tx_index: int = 0,
    log_index: int = 0,
    fee: int = 100_000_000,
) -> dict[str, Any]:
    return {
        "block_number": block,
        "tx_hash": _tx(tx_n),
        "tx_index": tx_index,
        "log_index": log_index,
        "burner": burner,
        "reth_wei": str(reth),
        "eth_wei": str(reth * 11 // 10 if eth is None else eth),
        "base_fee_wei": str(fee),
    }


def _receipt(
    block: int,
    tx_n: int,
    burner: str,
    *,
    atomic: bool,
    gas: int = 200_000,
    base_fee: int = 100_000_000,
    priority_per_gas: int = 10_000_000,
    minipool_logs: int = 1,
) -> dict[str, Any]:
    logs = [{"address": RETH_TOKEN, "topic0": TOKENS_BURNED_TOPIC0}]
    for _ in range(minipool_logs):
        logs.insert(0, {"address": RETH_TOKEN, "topic0": ETHER_DEPOSITED_TOPIC0})
    if atomic:
        logs.insert(0, {"address": WETH, "topic0": "0x" + "dd" * 32})
    effective = base_fee + priority_per_gas
    return {
        "tx_hash": _tx(tx_n),
        "block_number": block,
        "status": 1,
        "from": burner,
        "to": BOT,
        "gas_used": gas,
        "effective_gas_price_wei": str(effective),
        "base_fee_wei": str(base_fee),
        "priority_fee_wei": str(priority_per_gas),
        "logs": logs,
    }


def _panel_dict(burns: list[dict[str, Any]], receipts: list[dict[str, Any]]) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema": BURN_PANEL_SCHEMA,
        "chain_id": 1,
        "source": URL,
        "head_block": TO_BLOCK,
        "head_block_hash": HEAD_HASH,
        "from_block": FROM_BLOCK,
        "to_block": TO_BLOCK,
        "retrieved_at": "2026-12-23T00:00:00Z",
        "requests_used": 1,
        "rpc_cost_usd": "0",
        "fault": None,
        "tracked_burner": INV,
        "burns": burns,
        "receipts": receipts,
        "trace_probe": {
            "status": "skipped",
            "tx_hash": None,
            "coinbase_transfer_wei": None,
            "detail": "not requested",
        },
        "evidence": [],
        "execution_eligible": False,
        "release_permitted": False,
    }
    body["panel_sha256"] = sha256_hex(canonical_json(body))
    return body


def _default_panel() -> dict[str, Any]:
    burns = [
        _burn(20_000_010, 1, INV, 10**17, fee=100_000_000),  # inventory, block A
        # Two burns in one atomic tx on block B
        _burn(20_000_020, 2, ATM, 3 * 10**17, tx_index=1, log_index=1, fee=250_000_000),
        _burn(20_000_020, 2, ATM, 2 * 10**17, tx_index=1, log_index=2, fee=250_000_000),
        # Second receipt sharing block B (verifies eth_getBlockByNumber called once!)
        _burn(20_000_020, 3, INV, 5 * 10**16, tx_index=2, log_index=5, fee=250_000_000),
        # Third block C
        _burn(20_000_030, 4, ATM, 2 * 10**18, fee=500_000_000),
    ]
    receipts = [
        _receipt(20_000_010, 1, INV, atomic=False, gas=180_000, base_fee=100_000_000),
        _receipt(
            20_000_020,
            2,
            ATM,
            atomic=True,
            gas=320_000,
            base_fee=250_000_000,
            priority_per_gas=50_000_000,
            minipool_logs=2,
        ),
        _receipt(
            20_000_020,
            3,
            INV,
            atomic=False,
            gas=150_000,
            base_fee=250_000_000,
            priority_per_gas=0,
            minipool_logs=0,
        ),
        _receipt(
            20_000_030,
            4,
            ATM,
            atomic=True,
            gas=410_000,
            base_fee=500_000_000,
            priority_per_gas=100_000_000,
            minipool_logs=1,
        ),
    ]
    return _panel_dict(burns, receipts)


def _write_panel(tmp_path: Path, panel: dict[str, Any] | None = None) -> Path:
    path = tmp_path / "panel.json"
    path.write_bytes(canonical_json(panel or _default_panel()))
    return path


def _call_frame(
    *,
    miner: str = MINER_A,
    coinbase_wei: int = 0,
    minipools: list[tuple[str, int]] | None = None,
    burn_gas: int = 65_000,
    venues: list[str] | None = None,
    reverted_children: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    children: list[dict[str, Any]] = []
    for mp_addr, gas in minipools or []:
        children.append(
            {
                "type": "CALL",
                "from": BOT,
                "to": mp_addr,
                "input": SEL_DISTRIBUTE_BALANCE + "00" * 31 + "01",
                "gasUsed": hex(gas),
                "calls": [
                    # Proxy delegatecall should NOT double-count distributeBalance!
                    {
                        "type": "DELEGATECALL",
                        "from": mp_addr,
                        "to": DELEGATE,
                        "input": SEL_DISTRIBUTE_BALANCE + "00" * 31 + "01",
                        "gasUsed": hex(gas - 2_000),
                    }
                ],
            }
        )
    children.extend(
        {
            "type": "CALL",
            "from": BOT,
            "to": VENUE_ADDRESSES[venue],
            "input": "0x128acb08",
            "gasUsed": hex(45_000),
        }
        for venue in venues or []
    )
    if burn_gas > 0:
        children.append(
            {
                "type": "CALL",
                "from": BOT,
                "to": RETH_TOKEN,
                "input": SEL_RETH_BURN + "00" * 32,
                "gasUsed": hex(burn_gas),
            }
        )
    if coinbase_wei > 0:
        children.append(
            {
                "type": "CALL",
                "from": BOT,
                "to": miner,
                "value": hex(coinbase_wei),
                "gasUsed": hex(2_300),
            }
        )
    children.extend(reverted_children or [])
    return {
        "type": "CALL",
        "from": INV,
        "to": BOT,
        "input": "0xdeadbeef",
        "gasUsed": hex(200_000),
        "calls": children,
    }


class FakeNode:
    """Synthetic JSON-RPC node; verifies every request was reserved on the ledger BEFORE I/O."""

    def __init__(
        self,
        out_dir: Path,
        *,
        panel: dict[str, Any] | None = None,
        fail: dict[int, tuple[int, bytes] | Exception] | None = None,
        cap: int = 120,
        frames: dict[str, dict[str, Any]] | None = None,
        block_overrides: dict[int, dict[str, Any]] | None = None,
        chain_id: str = "0x1",
    ) -> None:
        self.out_dir = out_dir
        self.panel = panel or _default_panel()
        self.fail = fail or {}
        self.frames = frames or {}
        self.block_overrides = block_overrides or {}
        self.chain_id = chain_id
        self.calls: list[tuple[str, list[Any]]] = []
        self.policy = (BudgetPolicy(SOURCE_ALIAS, cap, 0),)
        self.reserved_before = 0

    def _default_block(self, block_num: int) -> dict[str, Any]:
        txs = [r["tx_hash"] for r in self.panel["receipts"] if r["block_number"] == block_num]
        fees = [r["base_fee_wei"] for r in self.panel["receipts"] if r["block_number"] == block_num]
        base_fee = int(fees[0]) if fees and fees[0] is not None else 100_000_000
        block_hash = HEAD_HASH if block_num == TO_BLOCK else _bhash(block_num)
        miner = MINER_A if block_num % 20 == 10 else MINER_B
        header: dict[str, Any] = {
            "number": hex(block_num),
            "hash": block_hash,
            "miner": miner,
            "baseFeePerGas": hex(base_fee),
            "transactions": txs,
        }
        header.update(self.block_overrides.get(block_num, {}))
        return header

    def _default_frame(self, tx_hash: str) -> dict[str, Any]:
        if tx_hash in self.frames:
            return self.frames[tx_hash]
        if tx_hash == _tx(1):
            return _call_frame(miner=MINER_A, coinbase_wei=50_000, minipools=[(MP1, 90_000)])
        if tx_hash == _tx(2):
            return _call_frame(
                miner=MINER_B,
                coinbase_wei=400_000_000_000_000,
                minipools=[(MP1, 80_000), (MP2, 85_000)],
                venues=["univ4", "ekubo"],
            )
        if tx_hash == _tx(3):
            return _call_frame(miner=MINER_B, coinbase_wei=0, minipools=[], burn_gas=60_000)
        return _call_frame(
            miner=MINER_A,
            coinbase_wei=900_000_000_000_000,
            minipools=[(MP1, 88_000)],
            venues=["morpho", "univ3_001"],
        )

    def __call__(self, url: str, body: bytes) -> tuple[int, bytes]:
        assert url == URL
        request = json.loads(body)
        method, params, call_id = request["method"], request["params"], request["id"]
        self.calls.append((method, params))
        with RpcBudget(self.out_dir / LEDGER_NAME, self.policy, read_only=True) as budget:
            assert budget.counts()[SOURCE_ALIAS] == self.reserved_before + len(self.calls)
        override = self.fail.get(len(self.calls))
        if isinstance(override, Exception):
            raise override
        if override is not None:
            return override
        if method == "eth_chainId":
            result: object = self.chain_id
        elif method == "eth_getBlockByNumber":
            tag, full_tx = params
            assert full_tx is False
            result = self._default_block(int(tag, 16))
        else:
            assert method == "debug_traceTransaction"
            tx_hash, cfg = params
            assert cfg == TRACE_CONFIG
            result = self._default_frame(tx_hash)
        return 200, json.dumps({"jsonrpc": "2.0", "id": call_id, "result": result}).encode()


def _run(
    tmp_path: Path,
    node: FakeNode | None = None,
    *,
    panel: dict[str, Any] | None = None,
    **kwargs: Any,
) -> tuple[dict[str, Any], FakeNode]:
    out = tmp_path / "out"
    node = node or FakeNode(out, panel=panel)
    doc = collect_bribe_traces(
        _write_panel(tmp_path, panel),
        out,
        rpc_url=URL,
        min_interval_ms=0,
        http_post=node,
        sleep=lambda _: None,
        **kwargs,
    )
    return doc, node


# --------------------------------------------------------------------------- selection tests


def test_select_trace_receipts_prioritizes_inventory_and_stratifies_atomic() -> None:
    burns: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []
    tx_id = 1
    # 20 inventory receipts across blocks 20_000_001..20_000_020
    for i in range(20):
        blk = FROM_BLOCK + 1 + i
        burns.append(_burn(blk, tx_id, INV, 5 * 10**16, fee=70_000_000))
        receipts.append(_receipt(blk, tx_id, INV, atomic=False, base_fee=70_000_000))
        tx_id += 1
    # 40 atomic receipts across 4 (base_fee_band, size_bucket) strata (10 each)
    strata_specs = [
        (30_000_000, 5 * 10**15),  # 0-0.05gwei, 0-0.01reth
        (150_000_000, 5 * 10**16),  # 0.1-0.2gwei, 0.01-0.1reth
        (300_000_000, 5 * 10**17),  # 0.2-0.4gwei, 0.1-1reth
        (900_000_000, 2 * 10**18),  # 0.8gwei+, 1-10reth
    ]
    for s_idx, (fee, size) in enumerate(strata_specs):
        for j in range(10):
            blk = FROM_BLOCK + 100 + s_idx * 100 + j
            burns.append(_burn(blk, tx_id, ATM, size, fee=fee))
            receipts.append(_receipt(blk, tx_id, ATM, atomic=True, base_fee=fee))
            tx_id += 1

    panel = load_burn_panel(_panel_dict(burns, receipts))
    # Cap 16: half (8) inventory spread evenly across 20, remaining 8 split 2 per atomic stratum
    chosen = select_trace_receipts(panel, 16)
    assert chosen == select_trace_receipts(panel, 16)
    assert len(chosen) == 16
    for candidate in chosen:
        assert candidate.receipt is not None
        assert candidate.block_number == candidate.receipt.block_number
    assert [c.block_number for c in chosen] == sorted(c.block_number for c in chosen)
    inv_picked = [c for c in chosen if c.burner_class is BurnerClass.INVENTORY_LIKE]
    atm_picked = [c for c in chosen if c.burner_class is BurnerClass.ATOMIC_LIKE]
    assert len(inv_picked) == 8 and len(atm_picked) == 8
    # Spread covers both first and last inventory block
    assert inv_picked[0].block_number == FROM_BLOCK + 1
    assert inv_picked[-1].block_number == FROM_BLOCK + 20
    # Every atomic (band, size) stratum got exactly 2 receipts, including first & last block
    stratum_counts: dict[tuple[int, int], list[int]] = {}
    for item in atm_picked:
        stratum_counts.setdefault((item.base_fee_band_index, item.size_bucket_index), []).append(
            item.block_number
        )
    assert len(stratum_counts) == 4
    assert all(len(blks) == 2 for blks in stratum_counts.values())

    # Cap 50: all 20 inventory receipts (< half=25) + 30 atomic receipts
    chosen_50 = select_trace_receipts(panel, 50)
    assert len(chosen_50) == 50
    assert sum(1 for c in chosen_50 if c.burner_class is BurnerClass.INVENTORY_LIKE) == 20
    assert sum(1 for c in chosen_50 if c.burner_class is BurnerClass.ATOMIC_LIKE) == 30

    # Cap 1 prioritizes inventory; cap 0 returns empty
    assert len(select_trace_receipts(panel, 1)) == 1
    assert select_trace_receipts(panel, 1)[0].burner_class is BurnerClass.INVENTORY_LIKE
    assert select_trace_receipts(panel, 0) == []


def test_select_trace_receipts_refills_from_inventory_when_atomic_scarce() -> None:
    burns = [_burn(FROM_BLOCK + i, i, INV, 10**16) for i in range(1, 11)]
    receipts = [_receipt(FROM_BLOCK + i, i, INV, atomic=False) for i in range(1, 11)]
    burns.append(_burn(FROM_BLOCK + 50, 50, ATM, 10**17))
    receipts.append(_receipt(FROM_BLOCK + 50, 50, ATM, atomic=True))
    panel = load_burn_panel(_panel_dict(burns, receipts))
    chosen = select_trace_receipts(panel, 8)
    assert len(chosen) == 8
    assert sum(1 for c in chosen if c.burner_class is BurnerClass.ATOMIC_LIKE) == 1
    assert sum(1 for c in chosen if c.burner_class is BurnerClass.INVENTORY_LIKE) == 7
    with pytest.raises(ValueError):
        select_trace_receipts(panel, -1)
    with pytest.raises(TypeError):
        select_trace_receipts({}, 5)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- call tree walker


def test_walk_call_tree_skips_reverted_subtrees_and_counts_all_fields() -> None:
    assert SEL_DISTRIBUTE_BALANCE == "0x54efc6e5"
    assert SEL_RETH_BURN == "0x42966c68"
    miner_mixed = "0x" + "95" * 10 + "AB" * 10
    miner_lower = miner_mixed.lower()
    reverted_with_nested_bribe: list[dict[str, Any]] = [
        {
            "type": "CALL",
            "from": BOT,
            "to": VENUE_ADDRESSES["fluid"],
            "error": "execution reverted",
            "value": hex(999_999),
            "calls": [
                # Successful-looking child inside reverted parent MUST be skipped!
                {
                    "type": "CALL",
                    "from": VENUE_ADDRESSES["fluid"],
                    "to": miner_lower,
                    "value": hex(777_777),
                },
                {
                    "type": "CALL",
                    "from": VENUE_ADDRESSES["fluid"],
                    "to": MP2,
                    "input": SEL_DISTRIBUTE_BALANCE + "00" * 32,
                    "gasUsed": hex(99_000),
                },
            ],
        },
        {
            "type": "CALL",
            "from": BOT,
            "to": miner_lower,
            "revertReason": "out of gas",
            "value": hex(888_888),
        },
    ]
    frame = _call_frame(
        miner=miner_mixed,
        coinbase_wei=12_345,
        minipools=[(MP1, 90_000), (MP1, 70_000)],  # same target called twice
        burn_gas=65_000,
        venues=["ekubo", "univ4", "univ3_001", "univ3_005", "morpho"],
        reverted_children=reverted_with_nested_bribe,
    )
    # Add a SELFDESTRUCT bribe, a DELEGATECALL to miner (must be ignored), and a foreign burn
    frame["calls"].extend(
        [
            {"type": "SELFDESTRUCT", "from": BOT, "to": miner_lower, "value": hex(555)},
            {"type": "DELEGATECALL", "from": BOT, "to": miner_lower, "value": hex(1_000_000)},
            {
                "type": "CALL",
                "from": BOT,
                "to": WETH,
                "input": SEL_RETH_BURN + "00" * 32,
                "gasUsed": hex(40_000),
            },
        ]
    )
    parsed = walk_call_tree(frame, miner_lower)
    assert parsed["coinbase_transfer_wei"] == 12_345 + 555
    assert parsed["traced_minipool_calls"] == 2
    assert parsed["traced_minipool_targets"] == [MP1]
    assert parsed["distribute_calls_gas_used"] == 160_000
    assert parsed["burn_call_gas_used"] == 65_000
    assert parsed["venues"] == ["ekubo", "morpho", "univ3_001", "univ3_005", "univ4"]

    # Inventory-only tx (no venues touched)
    inv_parsed = walk_call_tree(_call_frame(miner=MINER_A, coinbase_wei=0), MINER_A)
    assert inv_parsed["venues"] == [INVENTORY_ONLY_VENUE]
    assert inv_parsed["coinbase_transfer_wei"] == 0


@pytest.mark.parametrize(
    "bad_frame",
    [
        "not-a-dict",
        {},
        {"type": "CALL", "to": "0xbad"},
        {"type": "CALL", "to": MINER_A, "value": "1234"},
        {"type": "CALL", "to": MINER_A, "gasUsed": "nothex"},
        {"type": "CALL", "to": MINER_A, "input": "0x123"},
        {"type": "CALL", "to": MINER_A, "calls": "not-a-list"},
    ],
)
def test_walk_call_tree_rejects_malformed(bad_frame: object) -> None:
    with pytest.raises(MalformedResponse):
        walk_call_tree(bad_frame, MINER_A)


def test_parse_block_header_validations() -> None:
    panel = load_burn_panel(_default_panel())
    good = {
        "number": hex(TO_BLOCK),
        "hash": HEAD_HASH,
        "miner": MINER_A,
        "baseFeePerGas": hex(100_000_000),
        "transactions": [_tx(1)],
    }
    parsed = parse_block_header(
        good, TO_BLOCK, panel=panel, expected_tx_hashes=[_tx(1)], expected_base_fee=100_000_000
    )
    assert parsed["block_hash"] == HEAD_HASH and parsed["miner"] == MINER_A

    with pytest.raises(CollectorFault) as bad_hash:
        parse_block_header(
            {**good, "hash": "0x" + "ff" * 32},
            TO_BLOCK,
            panel=panel,
            expected_tx_hashes=[_tx(1)],
            expected_base_fee=100_000_000,
        )
    assert bad_hash.value.error_type == "BlockHashMismatch"

    with pytest.raises(CollectorFault) as bad_tx:
        parse_block_header(
            {**good, "transactions": [_tx(99)]},
            TO_BLOCK,
            panel=panel,
            expected_tx_hashes=[_tx(1)],
            expected_base_fee=100_000_000,
        )
    assert bad_tx.value.error_type == "TxNotInBlock"


# --------------------------------------------------------------------------- end-to-end collector


def test_full_collection_dedupes_blocks_and_roundtrips_through_loader(tmp_path: Path) -> None:
    doc, node = _run(tmp_path)
    assert doc["schema"] == SCHEMA and doc["fault"] is None
    assert doc["execution_eligible"] is False and doc["release_permitted"] is False
    body = {k: v for k, v in doc.items() if k != "trace_sha256"}
    assert doc["trace_sha256"] == sha256_hex(canonical_json(body))
    assert json.loads((tmp_path / "out" / TRACES_NAME).read_bytes()) == doc

    # 1 eth_chainId + 3 unique blocks (block 20_000_020 fetched ONCE!) + 4 traces = 8 calls
    methods = [m for m, _ in node.calls]
    assert methods == [
        "eth_chainId",
        "eth_getBlockByNumber",
        "debug_traceTransaction",
        "eth_getBlockByNumber",
        "debug_traceTransaction",
        "debug_traceTransaction",  # shared block 20_000_020: no second block call!
        "eth_getBlockByNumber",
        "debug_traceTransaction",
    ]
    assert doc["requests_used"] == 8 and len(doc["evidence"]) == 8
    assert doc["window"]["selected_blocks"] == 3 and doc["window"]["fetched_blocks"] == 3
    assert doc["window"]["fetched_traces"] == 4

    # Verify raw evidence files match recorded digests
    for entry in doc["evidence"]:
        req_bytes = (tmp_path / "out" / entry["request_path"]).read_bytes()
        res_bytes = (tmp_path / "out" / entry["response_path"]).read_bytes()
        assert sha256_hex(req_bytes) == entry["request_sha256"]
        assert sha256_hex(res_bytes) == entry["response_sha256"]

    # Check exact arithmetic on multi-burn atomic tx (_tx(2))
    by_tx = {t["tx_hash"]: t for t in doc["traces"]}
    t2 = by_tx[_tx(2)]
    assert t2["tx_burn_count"] == 2
    assert t2["reth_burned_wei"] == str(5 * 10**17)
    eth2 = 3 * 10**17 * 11 // 10 + 2 * 10**17 * 11 // 10
    assert t2["eth_redeemed_wei"] == str(eth2)
    prio2 = 50_000_000 * 320_000
    coinbase2 = 400_000_000_000_000
    total2 = prio2 + coinbase2
    assert t2["priority_fee_paid_wei"] == str(prio2)
    assert t2["base_fee_burned_wei"] == str(250_000_000 * 320_000)
    assert t2["coinbase_transfer_wei"] == str(coinbase2)
    assert t2["total_builder_payment_wei"] == str(total2)
    assert t2["builder_payment_bps_of_eth_redeemed"] == total2 * 10_000 // eth2
    assert t2["coinbase_share_of_builder_bps"] == coinbase2 * 10_000 // total2
    assert t2["traced_minipool_calls"] == 2
    assert t2["traced_minipool_targets"] == [MP1, MP2]
    assert t2["distribute_calls_gas_used"] == 165_000
    assert t2["burn_call_gas_used"] == 65_000
    assert t2["venues"] == ["ekubo", "univ4"]

    # Zero-payment tx (_tx(3)): coinbase_share_of_builder_bps is None
    t3 = by_tx[_tx(3)]
    assert t3["total_builder_payment_wei"] == "0"
    assert t3["coinbase_share_of_builder_bps"] is None
    assert t3["venues"] == ["inventory_only"]

    # Round-trip through strict model loader
    dataset = load_bribe_traces(tmp_path / "out" / TRACES_NAME)
    assert dataset.trace_sha256 == doc["trace_sha256"]
    assert len(dataset.traces) == 4


# --------------------------------------------------------------------------- fault & resume tests


@pytest.mark.parametrize(
    ("node_kwargs", "error_type"),
    [
        ({"fail": {3: (429, b"")}}, "RateLimited"),
        ({"fail": {3: (502, b"bad gateway")}}, "HttpStatus"),
        ({"fail": {3: httpx.ConnectError("boom")}}, "TransportError"),
        (
            {"fail": {3: (200, b'{"jsonrpc":"2.0","id":3,"error":{"code":-32000}}')}},
            "JsonRpcError",
        ),
        ({"fail": {2: (200, b'{"jsonrpc":"2.0","id":2,"result":{"x":1.5}}')}}, "MalformedResponse"),
        (
            {"fail": {2: (200, b'{"jsonrpc":"2.0","id":2,"id":2,"result":{}}')}},
            "MalformedResponse",
        ),
        ({"chain_id": "0x2"}, "ChainIdMismatch"),
        ({"block_overrides": {20_000_010: {"number": hex(999)}}}, "BlockNumberMismatch"),
        ({"block_overrides": {20_000_010: {"baseFeePerGas": hex(777)}}}, "BaseFeeMismatch"),
        ({"block_overrides": {20_000_010: {"transactions": []}}}, "TxNotInBlock"),
        (
            {"frames": {_tx(1): {"type": "CALL", "error": "execution reverted"}}},
            "MalformedResponse",
        ),
    ],
)
def test_faults_stop_one_shot_with_partial_document(
    tmp_path: Path, node_kwargs: dict[str, Any], error_type: str
) -> None:
    node = FakeNode(tmp_path / "out", **node_kwargs)
    doc, _ = _run(tmp_path, node)
    assert doc["fault"] is not None
    assert doc["fault"]["error_type"] == error_type
    assert len(node.calls) == doc["requests_used"] <= 3
    assert doc["window"]["fetched_traces"] == 0
    # Partial faulted output still loads cleanly with valid trace_sha256
    dataset = load_bribe_traces(tmp_path / "out" / TRACES_NAME)
    assert dataset.fault is not None and dataset.fault.error_type == error_type


def test_resume_replays_verified_responses_on_original_ledger(tmp_path: Path) -> None:
    out = tmp_path / "out"
    # Fail on call 5 (trace of _tx(2)) after chainId, block1, trace1, block2 succeeded
    first = FakeNode(out, fail={5: (429, b"")})
    partial, _ = _run(tmp_path, first)
    assert partial["fault"]["error_type"] == "RateLimited"
    assert partial["requests_used"] == 5 and partial["window"]["fetched_traces"] == 1

    # Resume on same original ledger: calls 1..4 replay (0 budget), 4 remaining calls execute
    second = FakeNode(out)
    second.reserved_before = 5
    resumed, _ = _run(tmp_path, second, resume=True)
    assert resumed["fault"] is None
    assert resumed["replayed_responses"] == 4
    assert [m for m, _ in second.calls] == [
        "debug_traceTransaction",
        "debug_traceTransaction",
        "eth_getBlockByNumber",
        "debug_traceTransaction",
    ]
    assert resumed["requests_used"] == 9 and len(resumed["evidence"]) == 9
    assert [e["id"] for e in resumed["evidence"]] == list(range(1, 10))
    assert (out / "bribe_traces.attempt-1.json").is_file()
    resume_meta = json.loads((out / "resume-1.json").read_bytes())
    assert resume_meta["execution_eligible"] is False and resume_meta["release_permitted"] is False
    resume_body = {k: v for k, v in resume_meta.items() if k != "report_sha256"}
    assert resume_meta["report_sha256"] == sha256_hex(canonical_json(resume_body))

    # Traces match a fresh full run identically
    fresh_dir = tmp_path / "fresh"
    fresh_dir.mkdir()
    fresh, _ = _run(fresh_dir)
    assert resumed["traces"] == fresh["traces"] and resumed["blocks"] == fresh["blocks"]


def test_resume_hits_budget_refused_without_resetting_original_ledger(tmp_path: Path) -> None:
    out = tmp_path / "out"
    # Tight cap of 8 (exact minimum for fresh run); fail call 5 so resume needs 9 > 8 total
    first = FakeNode(out, fail={5: (429, b"")}, cap=8)
    p1, _ = _run(tmp_path, first, max_requests=8)
    assert p1["fault"]["error_type"] == "RateLimited" and p1["requests_used"] == 5

    second = FakeNode(out, cap=8)
    second.reserved_before = 5
    p2, _ = _run(tmp_path, second, max_requests=8, resume=True)
    assert p2["fault"]["error_type"] == "BudgetRefused"
    assert p2["requests_used"] == 8 and p2["window"]["fetched_traces"] == 3


def test_resume_retries_semantic_200_fault_across_multiple_attempts(tmp_path: Path) -> None:
    out = tmp_path / "out"
    # Attempt 1: HTTP 200 on call 2 with wrong block number (semantic fault)
    n1 = FakeNode(out, block_overrides={20_000_010: {"number": hex(999)}})
    p1, _ = _run(tmp_path, n1)
    assert p1["fault"]["error_type"] == "BlockNumberMismatch" and p1["requests_used"] == 2

    # Attempt 2: call 1 (chainId) replays; call 2 is re-requested and hits 429
    n2 = FakeNode(out, fail={1: (429, b"")})
    n2.reserved_before = 2
    p2, _ = _run(tmp_path, n2, resume=True)
    assert p2["fault"]["error_type"] == "RateLimited" and p2["replayed_responses"] == 1
    assert p2["requests_used"] == 3 and (out / "bribe_traces.attempt-1.json").is_file()

    # Attempt 3: call 1 replays; call 2's stale bad 200 is NOT replayed; full run succeeds!
    n3 = FakeNode(out)
    n3.reserved_before = 3
    p3, _ = _run(tmp_path, n3, resume=True)
    assert p3["fault"] is None and p3["replayed_responses"] == 1
    assert p3["window"]["fetched_traces"] == 4
    assert (out / "bribe_traces.attempt-2.json").is_file()


def test_resume_refuses_tampered_mismatched_completed_and_symlinked_runs(tmp_path: Path) -> None:
    out = tmp_path / "out"
    _run(tmp_path, FakeNode(out, fail={3: (429, b"")}))

    # Tampered response bytes
    resp = out / "rpc" / "002-eth_getBlockByNumber.response"
    orig = resp.read_bytes()
    resp.write_bytes(orig + b" ")
    with pytest.raises(ValueError, match="do not verify"):
        _run(tmp_path, FakeNode(out), resume=True)
    resp.write_bytes(orig)

    # Mismatched RPC URL
    with pytest.raises(ValueError, match="rpc-url"):
        collect_bribe_traces(
            _write_panel(tmp_path), out, rpc_url="https://other.invalid", resume=True
        )

    # Changed ledger budget cap
    with pytest.raises(ValueError, match="policy changed"):
        _run(tmp_path, FakeNode(out), resume=True, max_requests=119)

    # Symlinked output directory refused
    link = tmp_path / "symlink_out"
    os.symlink(out, link)
    with pytest.raises(ValueError, match="symlink"):
        collect_bribe_traces(_write_panel(tmp_path), link, rpc_url=URL, resume=True)

    # Completed run cannot be resumed
    done = tmp_path / "done"
    done.mkdir()
    _run(done)
    with pytest.raises(ValueError, match="nothing to resume"):
        _run(done, FakeNode(done / "out"), resume=True)


# --------------------------------------------------------------------------- budget, URL, CLI


def test_budget_cap_validation_and_url_checks(tmp_path: Path) -> None:
    # Exact planned count (1 + 3 + 4 = 8) succeeds; cap=7 is refused pre-flight
    out = tmp_path / "out"
    doc, _ = _run(tmp_path, FakeNode(out, cap=8), max_requests=8)
    assert doc["fault"] is None and doc["requests_used"] == 8

    too_small = tmp_path / "too_small"
    too_small.mkdir()
    with pytest.raises(ValueError, match="exceeds max_requests"):
        _run(too_small, FakeNode(too_small / "out"), max_requests=7)

    for bad_url in (
        "http://" + HOST,
        "https://" + "u" + ":" + "p@" + HOST,
        "https://" + HOST + "?key=1",
        "https://" + HOST + "#frag",
        "https://" + HOST + "/ bad",
    ):
        with pytest.raises(ValueError):
            validate_rpc_url(bad_url)


def test_cli_exit_codes_and_out_dir_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    panel_path = _write_panel(tmp_path)
    bad_out = tmp_path / "bad_out"
    assert (
        main(
            [
                "--panel",
                str(panel_path),
                "--out-dir",
                str(bad_out),
                "--rpc-url",
                "http://insecure.invalid",
            ]
        )
        == 2
    )
    assert not bad_out.exists()

    ok_out = tmp_path / "ok_out"
    code_ok = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(ok_out),
            "--rpc-url",
            URL,
            "--max-traces",
            "4",
            "--max-requests",
            "12",
            "--min-interval-ms",
            "0",
        ],
        http_post=FakeNode(ok_out, cap=12),
    )
    assert code_ok == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["fetched_traces"] == 4 and summary["fault"] is None

    fault_out = tmp_path / "fault_out"
    code_fault = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(fault_out),
            "--rpc-url",
            URL,
            "--min-interval-ms",
            "0",
        ],
        http_post=FakeNode(fault_out, fail={3: (429, b"")}),
    )
    assert code_fault == 1


# --------------------------------------------------------------------------- Wave 11 extensions


def _rpc_receipt(
    block: int,
    tx_hash: str,
    *,
    block_hash: str | None = None,
    burner: str = INV,
    atomic: bool = False,
    status: int = 1,
    gas_used: int = 195_000,
    effective_gas_price: int = 500_000_000,
    minipool_logs: int = 1,
    include_burn_log: bool = True,
) -> dict[str, Any]:
    logs: list[dict[str, Any]] = []
    if atomic:
        logs.append({"address": WETH, "topics": ["0x" + "dd" * 32], "data": "0x"})
    logs.extend(
        {"address": RETH_TOKEN, "topics": [ETHER_DEPOSITED_TOPIC0], "data": "0x"}
        for _ in range(minipool_logs)
    )
    if include_burn_log:
        logs.append({"address": RETH_TOKEN, "topics": [TOKENS_BURNED_TOPIC0], "data": "0x"})
    return {
        "transactionHash": tx_hash,
        "blockNumber": hex(block),
        "blockHash": _bhash(block) if block_hash is None else block_hash,
        "status": hex(status),
        "from": burner,
        "to": BOT,
        "gasUsed": hex(gas_used),
        "effectiveGasPrice": hex(effective_gas_price),
        "logs": logs,
    }


class ExtendedFakeNode(FakeNode):
    """FakeNode that also serves ``eth_getTransactionReceipt`` and full-panel block tx lists."""

    def __init__(
        self,
        out_dir: Path,
        *,
        panel: dict[str, Any],
        rpc_receipts: dict[str, dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(out_dir, panel=panel, **kwargs)
        self.rpc_receipts = rpc_receipts or {}

    def _default_block(self, block_num: int) -> dict[str, Any]:
        txs = sorted(
            {b["tx_hash"] for b in self.panel["burns"] if b["block_number"] == block_num}
            | {r["tx_hash"] for r in self.panel["receipts"] if r["block_number"] == block_num}
        )
        fees = [
            b["base_fee_wei"]
            for b in self.panel["burns"]
            if b["block_number"] == block_num and b["base_fee_wei"] is not None
        ]
        base_fee = int(fees[0]) if fees else 100_000_000
        block_hash = HEAD_HASH if block_num == TO_BLOCK else _bhash(block_num)
        miner = MINER_A if block_num % 2 == 0 else MINER_B
        header: dict[str, Any] = {
            "number": hex(block_num),
            "hash": block_hash,
            "miner": miner,
            "baseFeePerGas": hex(base_fee),
            "transactions": txs,
        }
        header.update(self.block_overrides.get(block_num, {}))
        return header

    def __call__(self, url: str, body: bytes) -> tuple[int, bytes]:
        assert url == URL
        request = json.loads(body)
        method, params, call_id = request["method"], request["params"], request["id"]
        self.calls.append((method, params))
        with RpcBudget(self.out_dir / LEDGER_NAME, self.policy, read_only=True) as budget:
            assert budget.counts()[SOURCE_ALIAS] == self.reserved_before + len(self.calls)
        override = self.fail.get(len(self.calls))
        if isinstance(override, Exception):
            raise override
        if override is not None:
            return override
        if method == "eth_chainId":
            result: object = self.chain_id
        elif method == "eth_getBlockByNumber":
            tag, full_tx = params
            assert full_tx is False
            result = self._default_block(int(tag, 16))
        elif method == "eth_getTransactionReceipt":
            (tx_hash,) = params
            result = self.rpc_receipts[tx_hash]
        else:
            assert method == "debug_traceTransaction"
            tx_hash, cfg = params
            assert cfg == TRACE_CONFIG
            result = self._default_frame(tx_hash)
        return 200, json.dumps({"jsonrpc": "2.0", "id": call_id, "result": result}).encode()


def test_select_trace_receipts_base_fee_bounds_and_exclude_tx_hashes() -> None:
    burns = [
        _burn(FROM_BLOCK + 1, 1, INV, 10**17, fee=150_000_000),  # 0.1-0.2
        _burn(FROM_BLOCK + 2, 2, INV, 10**17, fee=200_000_000),  # exact min boundary
        _burn(FROM_BLOCK + 3, 3, ATM, 2 * 10**17, fee=350_000_000),  # 0.2-0.4
        _burn(FROM_BLOCK + 4, 4, INV, 10**17, fee=400_000_000),  # exact max boundary
        _burn(FROM_BLOCK + 5, 5, ATM, 5 * 10**17, fee=900_000_000),  # 0.8+
        {**_burn(FROM_BLOCK + 6, 6, INV, 10**17, fee=250_000_000), "base_fee_wei": None},
    ]
    receipts = [
        _receipt(FROM_BLOCK + 1, 1, INV, atomic=False, base_fee=150_000_000),
        _receipt(FROM_BLOCK + 2, 2, INV, atomic=False, base_fee=200_000_000),
        _receipt(FROM_BLOCK + 3, 3, ATM, atomic=True, base_fee=350_000_000),
        _receipt(FROM_BLOCK + 4, 4, INV, atomic=False, base_fee=400_000_000),
        _receipt(FROM_BLOCK + 5, 5, ATM, atomic=True, base_fee=900_000_000),
        {
            **_receipt(FROM_BLOCK + 6, 6, INV, atomic=False, base_fee=250_000_000),
            "base_fee_wei": None,
            "priority_fee_wei": None,
        },
    ]
    panel = load_burn_panel(_panel_dict(burns, receipts))

    # min_base_fee_wei skips < 200M and None
    high = select_trace_receipts(panel, 10, min_base_fee_wei=200_000_000)
    assert [c.tx_hash for c in high] == [_tx(2), _tx(3), _tx(4), _tx(5)]

    # max_base_fee_wei skips > 400M and None
    capped = select_trace_receipts(panel, 10, max_base_fee_wei=400_000_000)
    assert [c.tx_hash for c in capped] == [_tx(1), _tx(2), _tx(3), _tx(4)]

    # Both bounds + case-insensitive exclude_tx_hashes
    bounded = select_trace_receipts(
        panel,
        10,
        min_base_fee_wei=200_000_000,
        max_base_fee_wei=400_000_000,
        exclude_tx_hashes={_tx(3).upper()},
    )
    assert [c.tx_hash for c in bounded] == [_tx(2), _tx(4)]

    # Fail closed on invalid filter arguments
    with pytest.raises(ValueError, match="min_base_fee_wei"):
        select_trace_receipts(panel, 10, min_base_fee_wei=-1)
    with pytest.raises(ValueError, match="min_base_fee_wei"):
        select_trace_receipts(panel, 10, min_base_fee_wei=True)
    with pytest.raises(ValueError, match="<="):
        select_trace_receipts(panel, 10, min_base_fee_wei=500_000_000, max_base_fee_wei=200_000_000)
    with pytest.raises(ValueError, match="exclude_tx_hashes"):
        select_trace_receipts(panel, 10, exclude_tx_hashes={"not-a-hash"})
    with pytest.raises(TypeError, match="not a string"):
        select_trace_receipts(panel, 10, exclude_tx_hashes=_tx(1))
    with pytest.raises(TypeError, match="prioritize_highest_base_fee_bands"):
        select_trace_receipts(
            panel,
            10,
            prioritize_highest_base_fee_bands=1,  # type: ignore[arg-type]
        )
    with pytest.raises(TypeError, match="include_panel_burns"):
        select_trace_receipts(panel, 10, include_panel_burns=1)  # type: ignore[arg-type]


def test_select_trace_receipts_prioritizes_highest_base_fee_bands_cleanly() -> None:
    burns: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []
    tx_id = 1

    def add_group(count: int, burner: str, atomic: bool, fee: int | None) -> None:
        nonlocal tx_id
        for _ in range(count):
            blk = FROM_BLOCK + tx_id
            b = _burn(blk, tx_id, burner, 10**17 * (1 + tx_id % 3), fee=fee or 100_000_000)
            r = _receipt(blk, tx_id, burner, atomic=atomic, base_fee=fee or 100_000_000)
            if fee is None:
                b["base_fee_wei"] = None
                r["base_fee_wei"] = None
                r["priority_fee_wei"] = None
            burns.append(b)
            receipts.append(r)
            tx_id += 1

    # Low band + unknown band (must NEVER outrank known high bands!)
    add_group(4, INV, False, 70_000_000)  # 0.05-0.1gwei
    add_group(4, ATM, True, 70_000_000)
    add_group(3, INV, False, None)  # unknown base fee
    # 0.2-0.4gwei (abundant)
    add_group(10, INV, False, 250_000_000)
    add_group(10, ATM, True, 250_000_000)
    # 0.4-0.8gwei (scarce: 5 inv + 1 atm = 6)
    add_group(5, INV, False, 500_000_000)
    add_group(1, ATM, True, 500_000_000)
    # 0.8gwei+ (rarest: 1 inv + 1 atm = 2)
    add_group(1, INV, False, 950_000_000)
    add_group(1, ATM, True, 950_000_000)

    panel = load_burn_panel(_panel_dict(burns, receipts))
    # Cap 12: ALL 2 from 0.8+, ALL 6 from 0.4-0.8, and balanced 2 inv + 2 atm from 0.2-0.4!
    chosen = select_trace_receipts(panel, 12, prioritize_highest_base_fee_bands=True)
    assert len(chosen) == 12
    assert chosen == select_trace_receipts(panel, 12, prioritize_highest_base_fee_bands=True)
    assert [c.block_number for c in chosen] == sorted(c.block_number for c in chosen)

    by_band: dict[str, list[BurnerClass]] = {}
    for item in chosen:
        label = (
            BASE_FEE_BAND_LABELS[item.base_fee_band_index]
            if item.base_fee_band_index < len(BASE_FEE_BAND_LABELS)
            else "unknown"
        )
        by_band.setdefault(label, []).append(item.burner_class)

    assert len(by_band["0.8gwei+"]) == 2
    assert by_band["0.8gwei+"].count(BurnerClass.INVENTORY_LIKE) == 1
    assert by_band["0.8gwei+"].count(BurnerClass.ATOMIC_LIKE) == 1
    assert len(by_band["0.4-0.8gwei"]) == 6
    assert by_band["0.4-0.8gwei"].count(BurnerClass.INVENTORY_LIKE) == 5
    assert by_band["0.4-0.8gwei"].count(BurnerClass.ATOMIC_LIKE) == 1
    assert len(by_band["0.2-0.4gwei"]) == 4
    assert by_band["0.2-0.4gwei"].count(BurnerClass.INVENTORY_LIKE) == 2
    assert by_band["0.2-0.4gwei"].count(BurnerClass.ATOMIC_LIKE) == 2
    assert "0.05-0.1gwei" not in by_band
    assert "unknown" not in by_band


def test_exclude_traces_flag_and_selection_filters_sidecar(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    panel_path = _write_panel(tmp_path)
    # Wave 1: collect first 2 receipts (_tx(1) at 0.1gwei and _tx(2) at 0.25gwei)
    out1 = tmp_path / "run1"
    doc1 = collect_bribe_traces(
        panel_path,
        out1,
        rpc_url=URL,
        max_traces=2,
        max_requests=10,
        min_interval_ms=0,
        http_post=FakeNode(out1, cap=10),
        sleep=lambda _: None,
    )
    assert doc1["fault"] is None and len(doc1["traces"]) == 2
    run1_traces_path = out1 / TRACES_NAME
    excluded, meta = load_excluded_tx_hashes([run1_traces_path])
    assert excluded == {t["tx_hash"] for t in doc1["traces"]}
    assert meta[0]["trace_sha256"] == doc1["trace_sha256"]

    # Wave 2 via CLI: min_base_fee_wei=200M, exclude run1, prioritize high bands
    out2 = tmp_path / "run2"
    rc = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(out2),
            "--rpc-url",
            URL,
            "--max-traces",
            "10",
            "--max-requests",
            "20",
            "--min-interval-ms",
            "0",
            "--min-base-fee-wei",
            "200000000",
            "--exclude-traces",
            str(run1_traces_path),
            "--prioritize-highest-base-fee-bands",
        ],
        http_post=FakeNode(out2, cap=20),
    )
    assert rc == 0
    _ = json.loads(capsys.readouterr().out)
    doc2 = json.loads((out2 / TRACES_NAME).read_bytes())
    assert doc2["fault"] is None
    assert not (set(doc2["selected_tx_hashes"]) & excluded)
    assert all(int(t["base_fee_wei"]) >= 200_000_000 for t in doc2["traces"])
    # Strict loader accepts collected bribe_traces.json unchanged
    ds2 = load_bribe_traces(out2 / TRACES_NAME)
    assert ds2.trace_sha256 == doc2["trace_sha256"]

    # Sidecar selection_filters.json is hash-sealed and binds trace_sha256
    filters_doc = json.loads((out2 / SELECTION_FILTERS_NAME).read_bytes())
    assert filters_doc["schema"] == SELECTION_FILTERS_SCHEMA
    assert filters_doc["trace_sha256"] == doc2["trace_sha256"]
    assert filters_doc["min_base_fee_wei"] == "200000000"
    assert filters_doc["max_base_fee_wei"] is None
    assert filters_doc["prioritize_highest_base_fee_bands"] is True
    assert filters_doc["include_panel_burns"] is False
    assert filters_doc["excluded_tx_hash_count"] == len(excluded)
    assert filters_doc["execution_eligible"] is False
    assert filters_doc["release_permitted"] is False
    f_body = {k: v for k, v in filters_doc.items() if k != "report_sha256"}
    assert filters_doc["report_sha256"] == sha256_hex(canonical_json(f_body))

    # Passing BOTH run1 and run2 to --exclude-traces leaves 0 high-fee candidates -> exit 2
    out3 = tmp_path / "run3"
    rc_empty = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(out3),
            "--rpc-url",
            URL,
            "--min-base-fee-wei",
            "200000000",
            "--exclude-traces",
            str(run1_traces_path),
            "--exclude-traces",
            str(out2 / TRACES_NAME),
        ],
        http_post=FakeNode(out3, cap=20),
    )
    assert rc_empty == 2 and not out3.exists()

    # Tampered --exclude-traces file fails closed on trace_sha256
    tampered = tmp_path / "tampered_traces.json"
    bad_doc = dict(doc1, requests_used=doc1["requests_used"] + 1)
    tampered.write_bytes(canonical_json(bad_doc))
    with pytest.raises(ValueError, match="trace_sha256 integrity check failed"):
        load_excluded_tx_hashes([tampered])

    # Symlinked --exclude-traces refused
    link = tmp_path / "exclude_link.json"
    os.symlink(run1_traces_path, link)
    with pytest.raises(ValueError, match="symlink"):
        load_excluded_tx_hashes([link])


def test_include_panel_burns_fetches_receipts_and_default_forbids_receipt_method(
    tmp_path: Path,
) -> None:
    assert "eth_getTransactionReceipt" not in ALLOWED_METHODS
    assert "eth_getTransactionReceipt" in ALLOWED_METHODS_WITH_RECEIPTS

    # 2 sampled receipts (0.1gwei inv, 0.25gwei atm) + 2 unsampled high burns (0.5gwei, 0.9gwei)
    burns = [
        _burn(FROM_BLOCK + 10, 1, INV, 10**17, fee=100_000_000),
        _burn(FROM_BLOCK + 20, 2, ATM, 3 * 10**17, fee=250_000_000),
        _burn(FROM_BLOCK + 30, 3, INV, 4 * 10**17, fee=500_000_000),  # unsampled!
        _burn(FROM_BLOCK + 40, 4, ATM, 8 * 10**17, fee=900_000_000),  # unsampled 0.8+!
    ]
    receipts = [
        _receipt(FROM_BLOCK + 10, 1, INV, atomic=False, base_fee=100_000_000),
        _receipt(FROM_BLOCK + 20, 2, ATM, atomic=True, base_fee=250_000_000),
    ]
    panel_dict = _panel_dict(burns, receipts)
    panel_path = _write_panel(tmp_path, panel_dict)

    # Default mode (include_panel_burns=False) NEVER selects unsampled burns or calls receipt RPC
    out_default = tmp_path / "default_out"
    node_default = ExtendedFakeNode(out_default, panel=panel_dict, cap=20)
    doc_default = collect_bribe_traces(
        panel_path,
        out_default,
        rpc_url=URL,
        max_traces=10,
        max_requests=20,
        min_interval_ms=0,
        min_base_fee_wei=200_000_000,
        http_post=node_default,
        sleep=lambda _: None,
    )
    assert doc_default["selected_tx_hashes"] == [_tx(2)]
    assert all(m != "eth_getTransactionReceipt" for m, _ in node_default.calls)

    # Directly confirm default _Rpc blocks eth_getTransactionReceipt
    rpc_guard = _Rpc(
        out_default,
        URL,
        BudgetPolicy(SOURCE_ALIAS, 20, 0),
        node_default,
        lambda: 0,
        lambda _: None,
    )
    with pytest.raises(CollectorFault) as blocked:
        rpc_guard.call("test", "eth_getTransactionReceipt", [_tx(3)])
    assert blocked.value.error_type == "MethodNotAllowed"

    # Now run with include_panel_burns=True + prioritize_highest_base_fee_bands=True
    rpc_receipts = {
        _tx(3): _rpc_receipt(
            FROM_BLOCK + 30,
            _tx(3),
            burner=INV,
            atomic=False,
            gas_used=193_500,
            effective_gas_price=500_000_000,
            minipool_logs=1,
        ),
        _tx(4): _rpc_receipt(
            FROM_BLOCK + 40,
            _tx(4),
            burner=ATM,
            atomic=True,
            gas_used=240_000,
            effective_gas_price=950_000_000,
            minipool_logs=2,
        ),
    }
    frames = {
        _tx(2): _call_frame(miner=MINER_A, coinbase_wei=100_000, venues=["univ4"]),
        _tx(3): _call_frame(miner=MINER_A, coinbase_wei=50_000, minipools=[(MP1, 88_000)]),
        _tx(4): _call_frame(
            miner=MINER_A,
            coinbase_wei=300_000_000_000_000,
            minipools=[(MP1, 80_000), (MP2, 82_000)],
            venues=["ekubo"],
        ),
    }

    # Planned requests = 1 chainId + 3 blocks + 2 fetched receipts + 3 traces = 9.
    # Cap=8 must fail pre-flight!
    out_tight = tmp_path / "tight"
    with pytest.raises(ValueError, match="exceeds max_requests"):
        collect_bribe_traces(
            panel_path,
            out_tight,
            rpc_url=URL,
            max_traces=10,
            max_requests=8,
            min_interval_ms=0,
            min_base_fee_wei=200_000_000,
            prioritize_highest_base_fee_bands=True,
            include_panel_burns=True,
            http_post=ExtendedFakeNode(
                out_tight, panel=panel_dict, rpc_receipts=rpc_receipts, frames=frames, cap=8
            ),
            sleep=lambda _: None,
        )
    assert not out_tight.exists()

    # Exact cap=9 succeeds!
    out_burns = tmp_path / "burns_out"
    node_burns = ExtendedFakeNode(
        out_burns, panel=panel_dict, rpc_receipts=rpc_receipts, frames=frames, cap=9
    )
    doc = collect_bribe_traces(
        panel_path,
        out_burns,
        rpc_url=URL,
        max_traces=10,
        max_requests=9,
        min_interval_ms=0,
        min_base_fee_wei=200_000_000,
        prioritize_highest_base_fee_bands=True,
        include_panel_burns=True,
        http_post=node_burns,
        sleep=lambda _: None,
    )
    assert doc["fault"] is None and doc["requests_used"] == 9
    assert doc["selected_tx_hashes"] == [_tx(2), _tx(3), _tx(4)]
    receipt_calls = [
        params[0] for m, params in node_burns.calls if m == "eth_getTransactionReceipt"
    ]
    # ZERO receipt RPC call for _tx(2) (already in panel.receipts!); fetched for _tx(3) and _tx(4)!
    assert receipt_calls == [_tx(3), _tx(4)]

    # Verify raw rpc/ request+response bytes match recorded digests
    for entry in doc["evidence"]:
        req_sha = sha256_hex((out_burns / entry["request_path"]).read_bytes())
        res_sha = sha256_hex((out_burns / entry["response_path"]).read_bytes())
        assert req_sha == entry["request_sha256"]
        assert res_sha == entry["response_sha256"]

    by_tx = {t["tx_hash"]: t for t in doc["traces"]}
    assert by_tx[_tx(3)]["gas_used"] == 193_500
    assert by_tx[_tx(3)]["effective_gas_price_wei"] == "500000000"
    assert by_tx[_tx(3)]["receipt_class"] == "inventory_like"
    assert by_tx[_tx(3)]["base_fee_band"] == "0.4-0.8gwei"
    assert by_tx[_tx(4)]["gas_used"] == 240_000
    assert by_tx[_tx(4)]["effective_gas_price_wei"] == "950000000"
    assert by_tx[_tx(4)]["receipt_class"] == "atomic_like"
    assert by_tx[_tx(4)]["receipt_minipool_logs"] == 2
    assert by_tx[_tx(4)]["base_fee_band"] == "0.8gwei+"
    assert by_tx[_tx(4)]["priority_fee_paid_wei"] == str(50_000_000 * 240_000)

    # Round-trips directly through strict burn_bribe_model loader + fitter!
    ds = load_bribe_traces(out_burns / TRACES_NAME)
    model = fit_bribe_model(ds)
    assert model.find_cell(BurnerClass.INVENTORY_LIKE, "0.4-0.8gwei").n == 1
    assert model.find_cell(BurnerClass.ATOMIC_LIKE, "0.8gwei+").n == 1

    # Sidecar records panel receipt vs panel burn counts
    sidecar = json.loads((out_burns / SELECTION_FILTERS_NAME).read_bytes())
    assert sidecar["include_panel_burns"] is True
    assert sidecar["selected_from_panel_receipts"] == 1
    assert sidecar["selected_from_panel_burns"] == 2


def test_include_panel_burns_receipt_faults_and_resume(tmp_path: Path) -> None:
    burns = [
        _burn(FROM_BLOCK + 10, 1, INV, 10**17, fee=100_000_000),
        _burn(FROM_BLOCK + 30, 3, INV, 4 * 10**17, fee=500_000_000),
    ]
    receipts = [_receipt(FROM_BLOCK + 10, 1, INV, atomic=False, base_fee=100_000_000)]
    panel_dict = _panel_dict(burns, receipts)
    panel_path = _write_panel(tmp_path, panel_dict)
    good_receipt = _rpc_receipt(
        FROM_BLOCK + 30, _tx(3), burner=INV, effective_gas_price=500_000_000
    )

    # Unit checks on parse_fetched_receipt
    with pytest.raises(CollectorFault) as bad_status:
        parse_fetched_receipt(
            {**good_receipt, "status": "0x0"},
            expected_tx_hash=_tx(3),
            expected_block=FROM_BLOCK + 30,
            expected_block_hash=_bhash(FROM_BLOCK + 30),
            block_base_fee=500_000_000,
        )
    assert bad_status.value.error_type == "ReceiptStatusNotSuccess"

    with pytest.raises(CollectorFault) as bad_bhash:
        parse_fetched_receipt(
            {**good_receipt, "blockHash": "0x" + "ff" * 32},
            expected_tx_hash=_tx(3),
            expected_block=FROM_BLOCK + 30,
            expected_block_hash=_bhash(FROM_BLOCK + 30),
            block_base_fee=500_000_000,
        )
    assert bad_bhash.value.error_type == "ReceiptBlockHashMismatch"

    with pytest.raises(MalformedResponse, match="TokensBurned"):
        parse_fetched_receipt(
            _rpc_receipt(FROM_BLOCK + 30, _tx(3), include_burn_log=False),
            expected_tx_hash=_tx(3),
            expected_block=FROM_BLOCK + 30,
            expected_block_hash=_bhash(FROM_BLOCK + 30),
            block_base_fee=500_000_000,
        )

    # Fault on eth_getTransactionReceipt (call 3: 429) -> stops one-shot -> resume completes!
    out = tmp_path / "resume_burn"
    node1 = ExtendedFakeNode(
        out,
        panel=panel_dict,
        rpc_receipts={_tx(3): good_receipt},
        frames={_tx(3): _call_frame(miner=MINER_A, coinbase_wei=1_000)},
        fail={3: (429, b"")},
        cap=10,
    )
    partial = collect_bribe_traces(
        panel_path,
        out,
        rpc_url=URL,
        max_traces=5,
        max_requests=10,
        min_interval_ms=0,
        min_base_fee_wei=200_000_000,
        include_panel_burns=True,
        http_post=node1,
        sleep=lambda _: None,
    )
    assert partial["fault"]["error_type"] == "RateLimited"
    assert partial["requests_used"] == 3 and partial["window"]["fetched_traces"] == 0

    node2 = ExtendedFakeNode(
        out,
        panel=panel_dict,
        rpc_receipts={_tx(3): good_receipt},
        frames={_tx(3): _call_frame(miner=MINER_A, coinbase_wei=1_000)},
        cap=10,
    )
    node2.reserved_before = 3
    resumed = collect_bribe_traces(
        panel_path,
        out,
        rpc_url=URL,
        max_traces=5,
        max_requests=10,
        min_interval_ms=0,
        min_base_fee_wei=200_000_000,
        include_panel_burns=True,
        resume=True,
        http_post=node2,
        sleep=lambda _: None,
    )
    assert resumed["fault"] is None
    assert resumed["replayed_responses"] == 2  # chainId + block replayed!
    assert [m for m, _ in node2.calls] == ["eth_getTransactionReceipt", "debug_traceTransaction"]
    assert resumed["requests_used"] == 5 and len(resumed["traces"]) == 1
    assert load_bribe_traces(out / TRACES_NAME).trace_sha256 == resumed["trace_sha256"]
