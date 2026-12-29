"""Offline unit & CLI tests for multi-run rETH burn campaign attribution.

All campaigns, panels, and retained ``rpc/`` receipt files are 100% synthetic — zero network
calls, zero RPC requests, zero private keys.
"""

import json
import stat
from collections.abc import Mapping
from copy import deepcopy
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.burn_competition import (
    BURN_PANEL_SCHEMA,
    RETH_TOKEN,
    TOKENS_BURNED_TOPIC0,
    compute_panel_sha256,
)
from oasis_agent.fastpath.cl_tick_probe import UNIV4_C1ACF514_POOL_ID
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    EKUBO_ETH_RETH_POOL_ID,
    encode_ekubo_pool_state_word,
)
from oasis_agent.fastpath.reth_wsteth_hop import (
    EKUBO_ETH_WSTETH_POOL_ID_PREFIX,
    ERC20_TRANSFER_TOPIC0,
    UNIV3_SWAP_TOPIC0,
    UNIV4_POOL_MANAGER,
    UNIV4_SWAP_TOPIC0,
    UNIV4_WSTETH_RETH_POOL_ID,
    WSTETH_TOKEN,
    ZERO_ADDRESS,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts import analyze_reth_campaign_attribution as cli

# Low-entropy synthetic pool IDs & addresses (non-secret for detect-secrets).
EKUBO_WSTETH_POOL_ID = EKUBO_ETH_WSTETH_POOL_ID_PREFIX + "00" * 28
EKUBO_ALT_WSTETH_POOL_ID = "0x" + "ab" * 32
UNIV4_ALT_WSTETH_POOL_ID = "0x" + "cd" * 32
UNIV3_POOL = "0x" + "33" * 20
TRACKED = "0x000000003f645570b6f04a9db0f0623c96a2b081"

Q96 = 1 << 96
BLOCK_BASE = 26_712_528
TS_BASE = 1_798_264_000


def _tx(n: int) -> str:
    return f"0x{n:064x}"


def _addr(n: int) -> str:
    return f"0x{n:040x}"


def _bhash(block: int) -> str:
    return f"0x{block:064x}"


def _word(value: int) -> bytes:
    return value.to_bytes(32, "big")


def _int_word(value: int) -> bytes:
    return value.to_bytes(32, "big", signed=True)


def _addr_topic(address: str) -> str:
    return "0x" + "00" * 12 + address[2:].lower()


def _assert_no_floats(value: object, path: str = "$") -> None:
    assert not isinstance(value, float), f"float found at {path}: {value!r}"
    if isinstance(value, dict):
        for k, v in value.items():
            assert not isinstance(k, float), f"float key found at {path}"
            _assert_no_floats(v, f"{path}.{k}")
    elif isinstance(value, list | tuple):
        for i, v in enumerate(value):
            _assert_no_floats(v, f"{path}[{i}]")


def _ekubo_swap_log(
    sender: str,
    pool_id: str,
    delta0: int,
    delta1: int,
    *,
    log_index: int,
) -> dict[str, Any]:
    suffix = encode_ekubo_pool_state_word(1 << 80, -180_000, 10**20)
    payload = (
        bytes.fromhex(sender[2:])
        + bytes.fromhex(pool_id[2:])
        + delta0.to_bytes(16, "big", signed=True)
        + delta1.to_bytes(16, "big", signed=True)
        + suffix
    )
    return {
        "address": EKUBO_CORE,
        "topics": [],
        "data": "0x" + payload.hex(),
        "logIndex": hex(log_index),
        "removed": False,
    }


def _univ4_swap_log(
    pool_id: str,
    sender: str,
    amount0: int,
    amount1: int,
    *,
    log_index: int,
) -> dict[str, Any]:
    data = (
        _int_word(amount0)
        + _int_word(amount1)
        + _word(Q96 * 96 // 100)
        + _word(10**21)
        + _int_word(-750)
        + _word(100)
    )
    return {
        "address": UNIV4_POOL_MANAGER,
        "topics": [UNIV4_SWAP_TOPIC0, pool_id, _addr_topic(sender)],
        "data": "0x" + data.hex(),
        "logIndex": hex(log_index),
        "removed": False,
    }


def _univ3_swap_log(
    pool_address: str,
    sender: str,
    recipient: str,
    amount0: int,
    amount1: int,
    *,
    log_index: int,
) -> dict[str, Any]:
    data = _int_word(amount0) + _int_word(amount1) + _word(Q96) + _word(10**20) + _int_word(1200)
    return {
        "address": pool_address,
        "topics": [UNIV3_SWAP_TOPIC0, _addr_topic(sender), _addr_topic(recipient)],
        "data": "0x" + data.hex(),
        "logIndex": hex(log_index),
        "removed": False,
    }


def _transfer_log(token: str, src: str, dst: str, amount: int, *, log_index: int) -> dict[str, Any]:
    return {
        "address": token,
        "topics": [ERC20_TRANSFER_TOPIC0, _addr_topic(src), _addr_topic(dst)],
        "data": "0x" + _word(amount).hex(),
        "logIndex": hex(log_index),
        "removed": False,
    }


def _burn_log(
    burner: str, reth_wei: int, eth_wei: int, *, log_index: int, ts: int = TS_BASE
) -> dict[str, Any]:
    return {
        "address": RETH_TOKEN,
        "topics": [TOKENS_BURNED_TOPIC0, _addr_topic(burner)],
        "data": "0x" + (_word(reth_wei) + _word(eth_wei) + _word(ts)).hex(),
        "logIndex": hex(log_index),
        "removed": False,
    }


def _make_receipt(
    logs: list[dict[str, Any]],
    *,
    tx_n: int,
    block: int,
    tx_index: int = 0,
    from_addr: str | None = None,
    to_addr: str | None = None,
    gas_used: int = 230_000,
    effective_gas_price_wei: int = 150_000_000,
) -> dict[str, Any]:
    tx_hash = _tx(tx_n)
    bhash = _bhash(block)
    sender = from_addr or _addr(0x100 + tx_n)
    target = to_addr or _addr(0x200 + tx_n)
    enriched: list[dict[str, Any]] = []
    for log in logs:
        item = dict(log)
        item["transactionHash"] = tx_hash
        item["blockNumber"] = hex(block)
        item["blockHash"] = bhash
        item["transactionIndex"] = hex(tx_index)
        enriched.append(item)
    return {
        "transactionHash": tx_hash,
        "blockNumber": hex(block),
        "blockHash": bhash,
        "transactionIndex": hex(tx_index),
        "status": "0x1",
        "from": sender,
        "to": target,
        "gasUsed": hex(gas_used),
        "effectiveGasPrice": hex(effective_gas_price_wei),
        "logs": enriched,
    }


def _inventory_receipt(
    *,
    tx_n: int,
    block: int,
    burner: str,
    reth_wei: int,
    eth_wei: int,
    effective_gas_price_wei: int,
    gas_used: int = 120_000,
    from_addr: str | None = None,
    multi_burn: bool = False,
) -> dict[str, Any]:
    if multi_burn:
        half_reth = reth_wei // 2
        rem_reth = reth_wei - half_reth
        half_eth = eth_wei // 2
        rem_eth = eth_wei - half_eth
        logs = [
            _transfer_log(RETH_TOKEN, burner, ZERO_ADDRESS, half_reth, log_index=1),
            _burn_log(burner, half_reth, half_eth, log_index=2),
            _transfer_log(RETH_TOKEN, burner, ZERO_ADDRESS, rem_reth, log_index=3),
            _burn_log(burner, rem_reth, rem_eth, log_index=4),
        ]
    else:
        logs = [
            _transfer_log(RETH_TOKEN, burner, ZERO_ADDRESS, reth_wei, log_index=1),
            _burn_log(burner, reth_wei, eth_wei, log_index=2),
        ]
    return _make_receipt(
        logs,
        tx_n=tx_n,
        block=block,
        from_addr=from_addr or burner,
        to_addr=RETH_TOKEN,
        gas_used=gas_used,
        effective_gas_price_wei=effective_gas_price_wei,
    )


def _direct_receipt(
    *,
    tx_n: int,
    block: int,
    burner: str,
    venue: str,
    pool_id: str,
    reth_wei: int,
    eth_in_wei: int,
    eth_wei: int,
    effective_gas_price_wei: int,
    gas_used: int = 210_000,
    break_conservation: bool = False,
) -> dict[str, Any]:
    if venue == "ekubo":
        swap = _ekubo_swap_log(burner, pool_id, eth_in_wei, -reth_wei, log_index=1)
        source_venue = EKUBO_CORE
    else:
        swap = _univ4_swap_log(pool_id, burner, -eth_in_wei, reth_wei, log_index=1)
        source_venue = UNIV4_POOL_MANAGER
    rx_amount = reth_wei - 1 if break_conservation else reth_wei
    logs = [
        swap,
        _transfer_log(RETH_TOKEN, source_venue, burner, rx_amount, log_index=2),
        _transfer_log(RETH_TOKEN, burner, ZERO_ADDRESS, reth_wei, log_index=3),
        _burn_log(burner, reth_wei, eth_wei, log_index=4),
    ]
    return _make_receipt(
        logs,
        tx_n=tx_n,
        block=block,
        from_addr=burner,
        to_addr=burner,
        gas_used=gas_used,
        effective_gas_price_wei=effective_gas_price_wei,
    )


def _wsteth_two_hop_receipt(
    *,
    tx_n: int,
    block: int,
    burner: str,
    reth_wei: int,
    eth_in_wei: int,
    wsteth_wei: int,
    eth_wei: int,
    effective_gas_price_wei: int,
    ekubo_pool_id: str = EKUBO_WSTETH_POOL_ID,
    univ4_pool_id: str = UNIV4_WSTETH_RETH_POOL_ID,
    gas_used: int = 250_000,
) -> dict[str, Any]:
    logs = [
        _ekubo_swap_log(burner, ekubo_pool_id, eth_in_wei, -wsteth_wei, log_index=1),
        _transfer_log(WSTETH_TOKEN, EKUBO_CORE, UNIV4_POOL_MANAGER, wsteth_wei, log_index=2),
        _univ4_swap_log(univ4_pool_id, burner, -wsteth_wei, reth_wei, log_index=3),
        _transfer_log(RETH_TOKEN, UNIV4_POOL_MANAGER, burner, reth_wei, log_index=4),
        _transfer_log(RETH_TOKEN, burner, ZERO_ADDRESS, reth_wei, log_index=5),
        _burn_log(burner, reth_wei, eth_wei, log_index=6),
    ]
    return _make_receipt(
        logs,
        tx_n=tx_n,
        block=block,
        from_addr=burner,
        to_addr=burner,
        gas_used=gas_used,
        effective_gas_price_wei=effective_gas_price_wei,
    )


def _other_multi_venue_receipt(
    *,
    tx_n: int,
    block: int,
    burner: str,
    reth_wei: int,
    eth_wei: int,
    effective_gas_price_wei: int,
    gas_used: int = 260_000,
) -> dict[str, Any]:
    logs = [
        _univ3_swap_log(UNIV3_POOL, burner, burner, -reth_wei, eth_wei, log_index=1),
        _burn_log(burner, reth_wei, eth_wei, log_index=2),
    ]
    return _make_receipt(
        logs,
        tx_n=tx_n,
        block=block,
        from_addr=burner,
        to_addr=burner,
        gas_used=gas_used,
        effective_gas_price_wei=effective_gas_price_wei,
    )


def _write_rpc_pair(
    rpc_dir: Path, call_id: int, method: str, params: list[Any], result: object
) -> dict[str, Any]:
    req_rel = f"rpc/{call_id:03d}-{method}.request"
    resp_rel = f"rpc/{call_id:03d}-{method}.response"
    req_bytes = canonical_json(
        {"jsonrpc": "2.0", "id": call_id, "method": method, "params": params}
    )
    resp_bytes = canonical_json({"jsonrpc": "2.0", "id": call_id, "result": result})
    (rpc_dir.parent / req_rel).write_bytes(req_bytes)
    (rpc_dir.parent / resp_rel).write_bytes(resp_bytes)
    return {
        "id": call_id,
        "method": method,
        "status_code": 200,
        "request_sha256": sha256_hex(req_bytes),
        "response_sha256": sha256_hex(resp_bytes),
        "request_path": req_rel,
        "response_path": resp_rel,
    }


def _build_run(
    run_dir: Path,
    receipts: list[dict[str, Any]],
    *,
    from_block: int,
    to_block: int,
    include_rpc: bool = True,
    fee_overrides: Mapping[str, tuple[int | None, int | None]] | None = None,
) -> Path:
    run_dir.mkdir(parents=True, exist_ok=True)
    rpc_dir = run_dir / "rpc"
    if include_rpc:
        rpc_dir.mkdir(exist_ok=True)
    evidence: list[dict[str, Any]] = []
    burns: list[dict[str, Any]] = []
    panel_receipts: list[dict[str, Any]] = []

    call_id = 1
    for receipt in receipts:
        block = int(receipt["blockNumber"], 16)
        tx_hash = receipt["transactionHash"]
        tx_index = int(receipt["transactionIndex"], 16)
        eff_price = int(receipt["effectiveGasPrice"], 16)
        if fee_overrides is not None and tx_hash in fee_overrides:
            base_fee_opt, priority_fee_opt = fee_overrides[tx_hash]
        else:
            base_fee_opt = min(eff_price, 50_000_000)
            priority_fee_opt = eff_price - base_fee_opt
        panel_logs = [
            {
                "address": log["address"].lower(),
                "topic0": log["topics"][0].lower() if log["topics"] else None,
            }
            for log in receipt["logs"]
        ]
        panel_receipts.append(
            {
                "tx_hash": tx_hash,
                "block_number": block,
                "status": int(receipt["status"], 16),
                "from": receipt["from"].lower(),
                "to": None if receipt["to"] is None else receipt["to"].lower(),
                "gas_used": int(receipt["gasUsed"], 16),
                "effective_gas_price_wei": str(eff_price),
                "base_fee_wei": None if base_fee_opt is None else str(base_fee_opt),
                "priority_fee_wei": None if priority_fee_opt is None else str(priority_fee_opt),
                "logs": panel_logs,
            }
        )
        for log in receipt["logs"]:
            if (
                log["address"].lower() == RETH_TOKEN
                and log["topics"]
                and log["topics"][0].lower() == TOKENS_BURNED_TOPIC0
            ):
                data = bytes.fromhex(log["data"][2:])
                burns.append(
                    {
                        "block_number": block,
                        "tx_hash": tx_hash,
                        "tx_index": tx_index,
                        "log_index": int(log["logIndex"], 16),
                        "burner": "0x" + log["topics"][1][26:].lower(),
                        "reth_wei": str(int.from_bytes(data[0:32], "big")),
                        "eth_wei": str(int.from_bytes(data[32:64], "big")),
                        "base_fee_wei": None if base_fee_opt is None else str(base_fee_opt),
                    }
                )
        if include_rpc:
            evidence.append(
                _write_rpc_pair(rpc_dir, call_id, "eth_getTransactionReceipt", [tx_hash], receipt)
            )
            call_id += 1

    body: dict[str, Any] = {
        "schema": BURN_PANEL_SCHEMA,
        "chain_id": 1,
        "source": "https://example.invalid/rpc",
        "head_block": to_block + 6,
        "head_block_hash": _bhash(to_block + 6),
        "from_block": from_block,
        "to_block": to_block,
        "retrieved_at": "2026-12-29T10:00:00Z",
        "requests_used": len(evidence),
        "rpc_cost_usd": "0",
        "fault": None,
        "tracked_burner": TRACKED,
        "burns": burns,
        "receipts": panel_receipts,
        "trace_probe": {
            "status": "skipped",
            "tx_hash": None,
            "coinbase_transfer_wei": None,
            "detail": "synthetic campaign run",
        },
        "evidence": evidence,
        "execution_eligible": False,
        "release_permitted": False,
    }
    body["panel_sha256"] = compute_panel_sha256(body)
    panel_path = run_dir / "panel.json"
    panel_path.write_bytes(canonical_json(body))
    return panel_path


# ---------------------------------------------------------------------------
# End-to-end multi-run aggregation, dedup, matrices & CLI checks
# ---------------------------------------------------------------------------


def test_multi_run_campaign_dedup_all_classes_and_matrices(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    burner_a = _addr(0x11)
    burner_b = _addr(0x22)
    burner_c = _addr(0x33)

    # 8 distinct receipts covering all 5 route classes, 5 gas-price buckets, and 4 burn sizes.
    r1_inv = _inventory_receipt(
        tx_n=1,
        block=BLOCK_BASE,
        burner=burner_a,
        reth_wei=49_999_999_999_999_999,  # lt_0_05_reth (boundary)
        eth_wei=58_000_000_000_000_000,
        effective_gas_price_wei=99_999_999,  # lt_0_1_gwei (boundary)
    )
    r2_direct_ek = _direct_receipt(
        tx_n=2,
        block=BLOCK_BASE + 1,
        burner=burner_a,
        venue="ekubo",
        pool_id=EKUBO_ETH_RETH_POOL_ID,
        reth_wei=50_000_000_000_000_000,  # 0_05_to_0_2_reth (lower boundary)
        eth_in_wei=57_500_000_000_000_000,
        eth_wei=58_500_000_000_000_000,
        effective_gas_price_wei=100_000_000,  # 0_1_to_0_3_gwei (lower boundary)
    )
    r3_wsteth_canon = _wsteth_two_hop_receipt(
        tx_n=3,
        block=BLOCK_BASE + 2,
        burner=burner_b,
        reth_wei=199_999_999_999_999_999,  # 0_05_to_0_2_reth (upper boundary)
        eth_in_wei=230_000_000_000_000_000,
        wsteth_wei=195_000_000_000_000_000,
        eth_wei=233_000_000_000_000_000,
        effective_gas_price_wei=299_999_999,  # 0_1_to_0_3_gwei (upper boundary)
    )
    r4_wsteth_canon2 = _wsteth_two_hop_receipt(
        tx_n=4,
        block=BLOCK_BASE + 3,
        burner=burner_b,
        reth_wei=200_000_000_000_000_000,  # 0_2_to_1_0_reth (lower boundary)
        eth_in_wei=231_000_000_000_000_000,
        wsteth_wei=196_000_000_000_000_000,
        eth_wei=235_000_000_000_000_000,
        effective_gas_price_wei=300_000_000,  # 0_3_to_0_6_gwei (lower boundary)
    )
    r5_wsteth_alt = _wsteth_two_hop_receipt(
        tx_n=5,
        block=BLOCK_BASE + 4,
        burner=burner_b,
        reth_wei=999_999_999_999_999_999,  # 0_2_to_1_0_reth (upper boundary)
        eth_in_wei=1_150_000_000_000_000_000,
        wsteth_wei=975_000_000_000_000_000,
        eth_wei=1_170_000_000_000_000_000,
        effective_gas_price_wei=599_999_999,  # 0_3_to_0_6_gwei (upper boundary)
        ekubo_pool_id=EKUBO_ALT_WSTETH_POOL_ID,
        univ4_pool_id=UNIV4_ALT_WSTETH_POOL_ID,
    )
    r6_direct_v4 = _direct_receipt(
        tx_n=6,
        block=BLOCK_BASE + 5,
        burner=burner_a,
        venue="univ4",
        pool_id=UNIV4_C1ACF514_POOL_ID,
        reth_wei=1_000_000_000_000_000_000,  # gte_1_0_reth (lower boundary)
        eth_in_wei=1_160_000_000_000_000_000,
        eth_wei=1_175_000_000_000_000_000,
        effective_gas_price_wei=600_000_000,  # 0_6_to_1_5_gwei (lower boundary)
    )
    r7_other = _other_multi_venue_receipt(
        tx_n=7,
        block=BLOCK_BASE + 6,
        burner=burner_c,
        reth_wei=1_500_000_000_000_000_000,  # gte_1_0_reth
        eth_wei=1_750_000_000_000_000_000,
        effective_gas_price_wei=1_499_999_999,  # 0_6_to_1_5_gwei (upper boundary)
    )
    r8_unverified = _direct_receipt(
        tx_n=8,
        block=BLOCK_BASE + 7,
        burner=burner_c,
        venue="ekubo",
        pool_id=EKUBO_ETH_RETH_POOL_ID,
        reth_wei=2_000_000_000_000_000_000,  # gte_1_0_reth
        eth_in_wei=2_300_000_000_000_000_000,
        eth_wei=2_330_000_000_000_000_000,
        effective_gas_price_wei=1_500_000_000,  # gte_1_5_gwei (lower boundary)
        break_conservation=True,
    )

    campaign_dir = tmp_path / "campaign"
    runs_dir = campaign_dir / "runs"
    # Overlap r3_wsteth_canon across runs 0001 and 0002 to exercise deterministic deduplication.
    _build_run(
        runs_dir / "0001-start",
        [r1_inv, r2_direct_ek, r3_wsteth_canon],
        from_block=BLOCK_BASE,
        to_block=BLOCK_BASE + 3,
        include_rpc=True,
    )
    _build_run(
        runs_dir / "0002-middle",
        [
            deepcopy(r3_wsteth_canon),
            r4_wsteth_canon2,
            r5_wsteth_alt,
            r6_direct_v4,
            r7_other,
            r8_unverified,
        ],
        from_block=BLOCK_BASE + 2,
        to_block=BLOCK_BASE + 10,
        include_rpc=True,
    )
    # Empty zero-receipt run with no rpc/ directory is valid in strict mode.
    _build_run(
        runs_dir / "0003-quiet",
        [],
        from_block=BLOCK_BASE + 11,
        to_block=BLOCK_BASE + 20,
        include_rpc=False,
    )
    # Incomplete run dir without panel.json & stray non-dir file under runs/ must be ignored.
    (runs_dir / "0004-in-progress").mkdir(parents=True)
    (runs_dir / "notes.txt").write_text("ignored", encoding="utf-8")

    out1 = tmp_path / "out" / "attr1.json"
    out2 = tmp_path / "out" / "attr2.json"
    assert cli.main(["--campaign-dir", str(campaign_dir), "--out", str(out1)]) == 0
    stdout_summary = json.loads(capsys.readouterr().out)
    assert cli.main(["--campaign-dir", str(campaign_dir), "--out", str(out2)]) == 0
    _ = capsys.readouterr()

    assert out1.read_bytes() == out2.read_bytes()
    assert stat.S_IMODE(out1.stat().st_mode) == 0o644

    report = json.loads(out1.read_bytes())
    _assert_no_floats(report)
    assert cli.verify_campaign_attribution_report(report) is True

    # Top-level schema, authority locks, and run provenance.
    assert report["schema"] == "oasis.reth-campaign-attribution.v1"
    assert report["chain_id"] == 1
    assert report["requests_used"] == 0
    assert report["campaign_dir"] == str(campaign_dir)
    assert report["runs_scanned"] == 3
    assert report["raw_logs_verified_runs"] == 2
    assert report["from_block"] == BLOCK_BASE
    assert report["to_block"] == BLOCK_BASE + 20
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False
    assert [d["run_id"] for d in report["run_digests"]] == [
        "0001-start",
        "0002-middle",
        "0003-quiet",
    ]
    assert [d["receipts_count"] for d in report["run_digests"]] == [3, 6, 0]
    assert [d["raw_receipt_logs_available"] for d in report["run_digests"]] == [True, True, False]

    # Stdout summary check.
    assert stdout_summary["schema"] == "oasis.reth-campaign-attribution.v1"
    assert stdout_summary["unique_receipts"] == 8
    assert stdout_summary["report_sha256"] == report["report_sha256"]
    assert stdout_summary["execution_eligible"] is False
    assert stdout_summary["counts_toward_direct_5bps_gate"] is False

    # Route-class stratification & exact reduced Fractions.
    summary = report["summary"]
    assert summary["unique_receipts"] == 8
    assert summary["conservation_verified_count"] == 6  # inv(1) + direct(2) + wsteth(3)
    assert summary["unknown_burn_size_count"] == 0
    assert summary["route_class_counts"] == {
        "inventory_only": 1,
        "direct_eth_reth": 2,
        "wsteth_two_hop": 3,
        "other_multi_venue": 1,
        "unverified_conservation": 1,
    }
    assert summary["route_class_share_bps"] == {
        "inventory_only": 1250,
        "direct_eth_reth": 2500,
        "wsteth_two_hop": 3750,
        "other_multi_venue": 1250,
        "unverified_conservation": 1250,
    }
    for rc, count in summary["route_class_counts"].items():
        frac = Fraction(count, 8)
        assert summary["route_class_shares"][rc] == {
            "numerator": frac.numerator,
            "denominator": frac.denominator,
            "share_bps": (count * 10_000) // 8,
        }

    expected_total_reth = (
        49_999_999_999_999_999
        + 50_000_000_000_000_000
        + 199_999_999_999_999_999
        + 200_000_000_000_000_000
        + 999_999_999_999_999_999
        + 1_000_000_000_000_000_000
        + 1_500_000_000_000_000_000
        + 2_000_000_000_000_000_000
    )
    assert summary["total_reth_burned_wei"] == str(expected_total_reth)
    assert summary["route_class_reth_burned_wei"]["direct_eth_reth"] == str(
        1_050_000_000_000_000_000
    )
    assert summary["route_class_reth_burned_wei"]["wsteth_two_hop"] == str(
        1_399_999_999_999_999_998
    )

    # Direct pool counts and wstETH pool pair counts (canonical 10-char prefix pairs).
    assert summary["direct_pool_counts"] == dict(
        sorted({EKUBO_ETH_RETH_POOL_ID: 1, UNIV4_C1ACF514_POOL_ID: 1}.items())
    )
    assert summary["wsteth_pool_pair_counts"] == {
        "0xabababab->0xcdcdcdcd": 1,
        "0xb89fdd4f->0xf24af07c": 2,
    }

    # Verify exact ordered bucket keys on the in-memory report and equality with canonical JSON.
    in_mem = cli.analyze_campaign_attribution(campaign_dir)
    assert in_mem == report
    assert list(in_mem["summary"]["base_fee_regime_matrix"]) == [
        "lt_0_1_gwei",
        "0_1_to_0_3_gwei",
        "0_3_to_0_6_gwei",
        "0_6_to_1_5_gwei",
        "gte_1_5_gwei",
    ]
    assert list(in_mem["summary"]["burn_size_matrix"]) == [
        "lt_0_05_reth",
        "0_05_to_0_2_reth",
        "0_2_to_1_0_reth",
        "gte_1_0_reth",
    ]

    # Base-fee regime matrix: exact 5 buckets (canonical JSON sorts keys lexicographically).
    bf_matrix = summary["base_fee_regime_matrix"]
    assert set(bf_matrix) == {
        "lt_0_1_gwei",
        "0_1_to_0_3_gwei",
        "0_3_to_0_6_gwei",
        "0_6_to_1_5_gwei",
        "gte_1_5_gwei",
    }
    assert bf_matrix["lt_0_1_gwei"]["total_receipts"] == 1
    assert bf_matrix["0_1_to_0_3_gwei"]["total_receipts"] == 2
    assert bf_matrix["0_3_to_0_6_gwei"]["total_receipts"] == 2
    assert bf_matrix["0_6_to_1_5_gwei"]["total_receipts"] == 2
    assert bf_matrix["gte_1_5_gwei"]["total_receipts"] == 1
    assert bf_matrix["gte_1_5_gwei"]["max_wei_exclusive"] is None
    assert bf_matrix["0_3_to_0_6_gwei"]["route_class_share_bps"]["wsteth_two_hop"] == 10_000

    # Burn-size matrix: exact 4 buckets.
    bs_matrix = summary["burn_size_matrix"]
    assert set(bs_matrix) == {
        "lt_0_05_reth",
        "0_05_to_0_2_reth",
        "0_2_to_1_0_reth",
        "gte_1_0_reth",
    }
    assert bs_matrix["lt_0_05_reth"]["total_receipts"] == 1
    assert bs_matrix["0_05_to_0_2_reth"]["total_receipts"] == 2
    assert bs_matrix["0_2_to_1_0_reth"]["total_receipts"] == 2
    assert bs_matrix["gte_1_0_reth"]["total_receipts"] == 3
    assert bs_matrix["gte_1_0_reth"]["max_wei_exclusive"] is None

    # Top burners: burner_b (3 receipts, ~1.40 rETH) before burner_a (3 receipts, ~1.10 rETH)
    # before burner_c (2 receipts).
    assert [b["address"] for b in summary["top_burners"]] == [burner_b, burner_a, burner_c]
    assert summary["top_burners"][0]["receipt_count"] == 3
    assert summary["top_burners"][0]["share_bps"] == 3750
    assert summary["top_burners"][1]["receipt_count"] == 3
    assert summary["top_burners"][2]["receipt_count"] == 2


def test_top_burners_tie_breaking_truncation_and_from_fallback(tmp_path: Path) -> None:
    campaign_dir = tmp_path / "campaign_burners"
    run_dir = campaign_dir / "runs" / "0001-burners"

    # Build 12 distinct burners:
    # - addr(0x01): 2 receipts, 3.0 rETH total (rank 1)
    # - addr(0x02): 2 receipts, 2.0 rETH total (rank 2 — tie count, lower burned)
    # - addr(0x03): 1 receipt,  5.0 rETH (rank 3 — tie count 1, highest burned)
    # - addr(0x04) & addr(0x05): 1 receipt each, same 4.0 rETH -> 0x04 before 0x05 (addr tiebreak)
    # - addr(0x06)..addr(0x0c): 7 more with 1 receipt each (including a multi-burn tx whose burner
    #   is None and falls back to from_address = addr(0x06)!).
    receipts: list[dict[str, Any]] = [
        _inventory_receipt(
            tx_n=1,
            block=BLOCK_BASE,
            burner=_addr(1),
            reth_wei=1_500_000_000_000_000_000,
            eth_wei=1_700_000_000_000_000_000,
            effective_gas_price_wei=100_000_000,
        ),
        _inventory_receipt(
            tx_n=2,
            block=BLOCK_BASE + 1,
            burner=_addr(1),
            reth_wei=1_500_000_000_000_000_000,
            eth_wei=1_700_000_000_000_000_000,
            effective_gas_price_wei=100_000_000,
        ),
        _inventory_receipt(
            tx_n=3,
            block=BLOCK_BASE + 2,
            burner=_addr(2),
            reth_wei=1_000_000_000_000_000_000,
            eth_wei=1_150_000_000_000_000_000,
            effective_gas_price_wei=100_000_000,
        ),
        _inventory_receipt(
            tx_n=4,
            block=BLOCK_BASE + 3,
            burner=_addr(2),
            reth_wei=1_000_000_000_000_000_000,
            eth_wei=1_150_000_000_000_000_000,
            effective_gas_price_wei=100_000_000,
        ),
        _inventory_receipt(
            tx_n=5,
            block=BLOCK_BASE + 4,
            burner=_addr(3),
            reth_wei=5_000_000_000_000_000_000,
            eth_wei=5_800_000_000_000_000_000,
            effective_gas_price_wei=100_000_000,
        ),
        # Deliberately insert 0x05 before 0x04 with identical burned wei to verify address tiebreak.
        _inventory_receipt(
            tx_n=6,
            block=BLOCK_BASE + 5,
            burner=_addr(5),
            reth_wei=4_000_000_000_000_000_000,
            eth_wei=4_600_000_000_000_000_000,
            effective_gas_price_wei=100_000_000,
        ),
        _inventory_receipt(
            tx_n=7,
            block=BLOCK_BASE + 6,
            burner=_addr(4),
            reth_wei=4_000_000_000_000_000_000,
            eth_wei=4_600_000_000_000_000_000,
            effective_gas_price_wei=100_000_000,
        ),
        # Multi-burn receipt: decoder sets burner=None, so top_burners falls back to from_address!
        _inventory_receipt(
            tx_n=8,
            block=BLOCK_BASE + 7,
            burner=_addr(0xFF),
            from_addr=_addr(6),
            reth_wei=3_500_000_000_000_000_000,
            eth_wei=4_000_000_000_000_000_000,
            effective_gas_price_wei=100_000_000,
            multi_burn=True,
        ),
    ]
    receipts.extend(
        _inventory_receipt(
            tx_n=20 + idx,
            block=BLOCK_BASE + idx,
            burner=_addr(idx),
            reth_wei=(20 - idx) * 10**17,
            eth_wei=(22 - idx) * 10**17,
            effective_gas_price_wei=100_000_000,
        )
        for idx in range(7, 13)
    )

    _build_run(run_dir, receipts, from_block=BLOCK_BASE, to_block=BLOCK_BASE + 20, include_rpc=True)
    report = cli.analyze_campaign_attribution(campaign_dir)
    assert cli.verify_campaign_attribution_report(report) is True

    top = report["summary"]["top_burners"]
    assert len(top) == 10
    assert [entry["address"] for entry in top[:6]] == [
        _addr(1),
        _addr(2),
        _addr(3),
        _addr(4),
        _addr(5),
        _addr(6),
    ]
    assert top[5]["total_reth_burned_wei"] == str(3_500_000_000_000_000_000)


def test_zero_receipt_campaign_and_unknown_burn_size_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Zero-receipt campaign preserves panel block bounds and outputs zeroed shares/matrices.
    empty_campaign = tmp_path / "empty_campaign"
    _build_run(
        empty_campaign / "runs" / "0001-empty",
        [],
        from_block=BLOCK_BASE,
        to_block=BLOCK_BASE + 5,
        include_rpc=False,
    )
    empty_report = cli.analyze_campaign_attribution(empty_campaign)
    assert cli.verify_campaign_attribution_report(empty_report) is True
    assert empty_report["from_block"] == BLOCK_BASE
    assert empty_report["to_block"] == BLOCK_BASE + 5
    empty_summary = empty_report["summary"]
    assert empty_summary["unique_receipts"] == 0
    assert empty_summary["top_burners"] == []
    assert all(v == 0 for v in empty_summary["route_class_share_bps"].values())
    assert all(
        s == {"numerator": 0, "denominator": 1, "share_bps": 0}
        for s in empty_summary["route_class_shares"].values()
    )

    # 2. Receipt with reth_burned_wei=None lands in unknown_burn_size_count, and missing panel
    # block bounds fall back cleanly to min/max receipt block_number.
    fallback_campaign = tmp_path / "fallback_campaign"
    run_dir = fallback_campaign / "runs" / "0001-fallback"
    run_dir.mkdir(parents=True)
    minimal_panel = {"schema": BURN_PANEL_SCHEMA}
    panel_bytes = canonical_json(minimal_panel)
    panel_path = run_dir / "panel.json"
    panel_path.write_bytes(panel_bytes)
    panel_file_sha = sha256_hex(panel_bytes)

    def _fake_analyze_panel(path: Path, *, rpc_dir_override: Path | None = None) -> dict[str, Any]:
        assert path == panel_path
        assert rpc_dir_override is None
        return {
            "schema": "oasis.reth-wsteth-hop-analysis.v1",
            "chain_id": 1,
            "input_mode": "panel",
            "input_file_sha256": panel_file_sha,
            "input_declared_sha256": "a" * 64,
            "input_verification": {
                "self_hash_verified": True,
                "evidence_entries_verified": 2,
                "receipt_files_verified": 2,
                "raw_receipt_logs_available": True,
            },
            "requests_used": 0,
            "attributions": [
                {
                    "tx_hash": _tx(901),
                    "block_number": 27_000_010,
                    "tx_index": 0,
                    "route_class": "unverified_conservation",
                    "reth_burned_wei": None,
                    "eth_redeemed_wei": None,
                    "effective_gas_price_wei": "120000000",
                    "gas_used": 21_000,
                    "conservation_verified": False,
                    "burner": None,
                    "from_address": _addr(0x55),
                    "leg1_pool_id": None,
                    "leg2_pool_id": None,
                    "counts_toward_direct_5bps_gate": False,
                    "execution_eligible": False,
                    "release_permitted": False,
                },
                {
                    "tx_hash": _tx(902),
                    "block_number": 27_000_025,
                    "tx_index": 1,
                    "route_class": "inventory_only",
                    "reth_burned_wei": "100000000000000000",
                    "eth_redeemed_wei": "116000000000000000",
                    "effective_gas_price_wei": "450000000",
                    "gas_used": 115_000,
                    "conservation_verified": True,
                    "burner": _addr(0x66),
                    "from_address": _addr(0x66),
                    "leg1_pool_id": None,
                    "leg2_pool_id": None,
                    "counts_toward_direct_5bps_gate": False,
                    "execution_eligible": False,
                    "release_permitted": False,
                },
            ],
            "counts_toward_direct_5bps_gate": False,
            "execution_eligible": False,
            "release_permitted": False,
        }

    monkeypatch.setattr(cli, "analyze_panel", _fake_analyze_panel)
    fb_report = cli.analyze_campaign_attribution(fallback_campaign)
    assert cli.verify_campaign_attribution_report(fb_report) is True
    assert fb_report["from_block"] == 27_000_010
    assert fb_report["to_block"] == 27_000_025
    fb_sum = fb_report["summary"]
    assert fb_sum["unique_receipts"] == 2
    assert fb_sum["unknown_burn_size_count"] == 1
    assert sum(b["total_receipts"] for b in fb_sum["base_fee_regime_matrix"].values()) == 2
    assert sum(b["total_receipts"] for b in fb_sum["burn_size_matrix"].values()) == 1


# ---------------------------------------------------------------------------
# Fail-closed rejections: summary-only, cross-run conflict, tamper, symlinks
# ---------------------------------------------------------------------------


def test_summary_only_refused_by_default_and_allowed_with_flag(tmp_path: Path) -> None:
    campaign_dir = tmp_path / "summary_only_campaign"
    rec = _inventory_receipt(
        tx_n=50,
        block=BLOCK_BASE,
        burner=_addr(0x50),
        reth_wei=10**17,
        eth_wei=115 * 10**15,
        effective_gas_price_wei=150_000_000,
    )
    _build_run(
        campaign_dir / "runs" / "0001-sum",
        [rec],
        from_block=BLOCK_BASE,
        to_block=BLOCK_BASE + 5,
        include_rpc=False,
    )

    out_strict = tmp_path / "strict.json"
    assert cli.main(["--campaign-dir", str(campaign_dir), "--out", str(out_strict)]) == 2
    assert not out_strict.exists()

    out_allowed = tmp_path / "allowed.json"
    assert (
        cli.main(
            [
                "--campaign-dir",
                str(campaign_dir),
                "--allow-summary-only",
                "--out",
                str(out_allowed),
            ]
        )
        == 0
    )
    report = json.loads(out_allowed.read_bytes())
    assert cli.verify_campaign_attribution_report(report) is True
    assert report["raw_logs_verified_runs"] == 0
    assert report["run_digests"][0]["raw_receipt_logs_available"] is False
    assert report["summary"]["unique_receipts"] == 1


@pytest.mark.parametrize(
    "conflict_kind",
    [
        "block_number",
        "route_class",
        "reth_burned_wei",
        "eth_redeemed_wei",
        "effective_gas_price_wei",
        "gas_used",
        "conservation_verified",
    ],
)
def test_cross_run_tx_hash_conflict_fails_closed(tmp_path: Path, conflict_kind: str) -> None:
    campaign_dir = tmp_path / f"conflict_{conflict_kind}"
    burner = _addr(0x77)
    base_kwargs: dict[str, Any] = {
        "tx_n": 77,
        "block": BLOCK_BASE + 1,
        "burner": burner,
        "venue": "ekubo",
        "pool_id": EKUBO_ETH_RETH_POOL_ID,
        "reth_wei": 100_000_000_000_000_000,
        "eth_in_wei": 115_000_000_000_000_000,
        "eth_wei": 117_000_000_000_000_000,
        "effective_gas_price_wei": 200_000_000,
        "gas_used": 210_000,
    }
    first = _direct_receipt(**base_kwargs)

    if conflict_kind == "block_number":
        second = _direct_receipt(**{**base_kwargs, "block": BLOCK_BASE + 2})
    elif conflict_kind == "route_class":
        second = _inventory_receipt(
            tx_n=77,
            block=BLOCK_BASE + 1,
            burner=burner,
            reth_wei=base_kwargs["reth_wei"],
            eth_wei=base_kwargs["eth_wei"],
            effective_gas_price_wei=base_kwargs["effective_gas_price_wei"],
            gas_used=base_kwargs["gas_used"],
        )
    elif conflict_kind == "reth_burned_wei":
        second = _direct_receipt(**{**base_kwargs, "reth_wei": 100_000_000_000_000_001})
    elif conflict_kind == "eth_redeemed_wei":
        second = _direct_receipt(**{**base_kwargs, "eth_wei": 117_000_000_000_000_001})
    elif conflict_kind == "effective_gas_price_wei":
        second = _direct_receipt(**{**base_kwargs, "effective_gas_price_wei": 200_000_001})
    elif conflict_kind == "gas_used":
        second = _direct_receipt(**{**base_kwargs, "gas_used": 210_001})
    else:
        second = _direct_receipt(**{**base_kwargs, "break_conservation": True})

    _build_run(
        campaign_dir / "runs" / "0001-a",
        [first],
        from_block=BLOCK_BASE,
        to_block=BLOCK_BASE + 5,
        include_rpc=True,
    )
    _build_run(
        campaign_dir / "runs" / "0002-b",
        [second],
        from_block=BLOCK_BASE,
        to_block=BLOCK_BASE + 5,
        include_rpc=True,
    )

    with pytest.raises(ValueError, match="cross-run conflict"):
        cli.analyze_campaign_attribution(campaign_dir)

    out_path = tmp_path / f"out_{conflict_kind}.json"
    assert cli.main(["--campaign-dir", str(campaign_dir), "--out", str(out_path)]) == 2
    assert not out_path.exists()


def test_fail_closed_tampered_panel_rpc_floats_and_empty_runs(tmp_path: Path) -> None:
    rec = _wsteth_two_hop_receipt(
        tx_n=88,
        block=BLOCK_BASE,
        burner=_addr(0x88),
        reth_wei=200_000_000_000_000_000,
        eth_in_wei=230_000_000_000_000_000,
        wsteth_wei=195_000_000_000_000_000,
        eth_wei=234_000_000_000_000_000,
        effective_gas_price_wei=250_000_000,
    )

    # 1. Tampered panel_sha256.
    c_tamper_panel = tmp_path / "tamper_panel"
    p_path = _build_run(
        c_tamper_panel / "runs" / "0001",
        [rec],
        from_block=BLOCK_BASE,
        to_block=BLOCK_BASE + 2,
        include_rpc=True,
    )
    pdoc = json.loads(p_path.read_bytes())
    pdoc["requests_used"] = 999
    p_path.write_bytes(canonical_json(pdoc))
    out1 = tmp_path / "out_tamper_panel.json"
    assert cli.main(["--campaign-dir", str(c_tamper_panel), "--out", str(out1)]) == 2
    assert not out1.exists()

    # 2. Tampered rpc/ response file.
    c_tamper_rpc = tmp_path / "tamper_rpc"
    _build_run(
        c_tamper_rpc / "runs" / "0001",
        [rec],
        from_block=BLOCK_BASE,
        to_block=BLOCK_BASE + 2,
        include_rpc=True,
    )
    resp_file = min((c_tamper_rpc / "runs" / "0001" / "rpc").glob("*.response"))
    resp_file.write_bytes(b"{}")
    out2 = tmp_path / "out_tamper_rpc.json"
    assert cli.main(["--campaign-dir", str(c_tamper_rpc), "--out", str(out2)]) == 2
    assert not out2.exists()

    # 3. Float inside panel.json rejected.
    c_float = tmp_path / "float_panel"
    p_float = _build_run(
        c_float / "runs" / "0001",
        [rec],
        from_block=BLOCK_BASE,
        to_block=BLOCK_BASE + 2,
        include_rpc=True,
    )
    p_float.write_bytes(b'{"from_block": 1.5}')
    out3 = tmp_path / "out_float.json"
    assert cli.main(["--campaign-dir", str(c_float), "--out", str(out3)]) == 2
    assert not out3.exists()

    # 4. Zero runs under runs/ rejected.
    c_empty = tmp_path / "no_runs"
    (c_empty / "runs").mkdir(parents=True)
    out4 = tmp_path / "out_empty.json"
    assert cli.main(["--campaign-dir", str(c_empty), "--out", str(out4)]) == 2
    assert not out4.exists()


def test_refuses_symlinks_and_output_overwrite(tmp_path: Path) -> None:
    rec = _inventory_receipt(
        tx_n=99,
        block=BLOCK_BASE,
        burner=_addr(0x99),
        reth_wei=10**17,
        eth_wei=115 * 10**15,
        effective_gas_price_wei=150_000_000,
    )
    real_campaign = tmp_path / "real_campaign"
    _build_run(
        real_campaign / "runs" / "0001",
        [rec],
        from_block=BLOCK_BASE,
        to_block=BLOCK_BASE + 1,
        include_rpc=True,
    )

    # 1. Symlinked --campaign-dir.
    link_campaign = tmp_path / "link_campaign"
    link_campaign.symlink_to(real_campaign)
    assert cli.main(["--campaign-dir", str(link_campaign), "--out", str(tmp_path / "o1.json")]) == 2

    # 2. Symlinked runs/.
    c_link_runs = tmp_path / "c_link_runs"
    c_link_runs.mkdir()
    (c_link_runs / "runs").symlink_to(real_campaign / "runs")
    assert cli.main(["--campaign-dir", str(c_link_runs), "--out", str(tmp_path / "o2.json")]) == 2

    # 3. Symlinked run subdir under runs/.
    c_link_run = tmp_path / "c_link_run"
    (c_link_run / "runs").mkdir(parents=True)
    (c_link_run / "runs" / "0001").symlink_to(real_campaign / "runs" / "0001")
    assert cli.main(["--campaign-dir", str(c_link_run), "--out", str(tmp_path / "o3.json")]) == 2

    # 4. Symlinked panel.json.
    c_link_panel = tmp_path / "c_link_panel"
    run_lp = c_link_panel / "runs" / "0001"
    run_lp.mkdir(parents=True)
    (run_lp / "panel.json").symlink_to(real_campaign / "runs" / "0001" / "panel.json")
    assert cli.main(["--campaign-dir", str(c_link_panel), "--out", str(tmp_path / "o4.json")]) == 2

    # 5. Symlinked rpc/.
    c_link_rpc = tmp_path / "c_link_rpc"
    run_lr = c_link_rpc / "runs" / "0001"
    run_lr.mkdir(parents=True)
    (run_lr / "panel.json").write_bytes(
        (real_campaign / "runs" / "0001" / "panel.json").read_bytes()
    )
    (run_lr / "rpc").symlink_to(real_campaign / "runs" / "0001" / "rpc")
    assert cli.main(["--campaign-dir", str(c_link_rpc), "--out", str(tmp_path / "o5.json")]) == 2

    # 6. Existing --out overwrite refusal preserves sentinel.
    existing = tmp_path / "existing.json"
    existing.write_bytes(b"sentinel-bytes")
    assert cli.main(["--campaign-dir", str(real_campaign), "--out", str(existing)]) == 2
    assert existing.read_bytes() == b"sentinel-bytes"

    # 7. Dangling symlink --out refusal never creates target.
    dangling_target = tmp_path / "dangling_target.json"
    dangling_out = tmp_path / "dangling_out.json"
    dangling_out.symlink_to(dangling_target)
    assert cli.main(["--campaign-dir", str(real_campaign), "--out", str(dangling_out)]) == 2
    assert not dangling_target.exists()

    # 8. Symlinked --out parent refusal.
    real_out_dir = tmp_path / "real_out_dir"
    real_out_dir.mkdir()
    link_out_dir = tmp_path / "link_out_dir"
    link_out_dir.symlink_to(real_out_dir)
    assert (
        cli.main(["--campaign-dir", str(real_campaign), "--out", str(link_out_dir / "out.json")])
        == 2
    )
    assert not (real_out_dir / "out.json").exists()


def test_verify_campaign_attribution_report_rejects_tampering(tmp_path: Path) -> None:
    campaign_dir = tmp_path / "seal_campaign"
    rec = _wsteth_two_hop_receipt(
        tx_n=101,
        block=BLOCK_BASE,
        burner=_addr(0xA1),
        reth_wei=250_000_000_000_000_000,
        eth_in_wei=288_000_000_000_000_000,
        wsteth_wei=245_000_000_000_000_000,
        eth_wei=292_000_000_000_000_000,
        effective_gas_price_wei=350_000_000,
    )
    _build_run(
        campaign_dir / "runs" / "0001",
        [rec],
        from_block=BLOCK_BASE,
        to_block=BLOCK_BASE + 1,
        include_rpc=True,
    )
    good = cli.analyze_campaign_attribution(campaign_dir)
    assert cli.verify_campaign_attribution_report(good) is True
    assert cli.verify_campaign_attribution_report("not-a-dict") is False

    # 1. Tampered digest.
    bad_hash = deepcopy(good)
    bad_hash["report_sha256"] = "0" * 64
    assert cli.verify_campaign_attribution_report(bad_hash) is False

    # 2. Tampered body without updating report_sha256.
    bad_body = deepcopy(good)
    bad_body["runs_scanned"] = 2
    assert cli.verify_campaign_attribution_report(bad_body) is False

    # 3. Re-sealed report with any flipped authority flag must still be rejected.
    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        flipped = deepcopy(good)
        flipped[flag] = True
        resealed = cli.seal_campaign_attribution_report(flipped)
        assert cli.verify_campaign_attribution_report(resealed) is False

    # 4. Injected float rejected.
    float_doc = deepcopy(good)
    float_doc["summary"]["route_class_share_bps"]["wsteth_two_hop"] = 10000.0
    assert cli.verify_campaign_attribution_report(float_doc) is False

    # 5. Re-sealed report with inconsistent matrix total rejected.
    bad_matrix = deepcopy(good)
    bad_matrix["summary"]["base_fee_regime_matrix"]["lt_0_1_gwei"]["total_receipts"] = 1
    bad_matrix["summary"]["base_fee_regime_matrix"]["lt_0_1_gwei"]["route_class_counts"][
        "wsteth_two_hop"
    ] = 1
    bad_matrix["summary"]["base_fee_regime_matrix"]["lt_0_1_gwei"]["route_class_share_bps"][
        "wsteth_two_hop"
    ] = 10_000
    assert (
        cli.verify_campaign_attribution_report(cli.seal_campaign_attribution_report(bad_matrix))
        is False
    )

    # 6. Re-sealed report with non-zero requests_used rejected.
    bad_reqs = deepcopy(good)
    bad_reqs["requests_used"] = 1
    assert (
        cli.verify_campaign_attribution_report(cli.seal_campaign_attribution_report(bad_reqs))
        is False
    )


def test_accepts_retained_fee_history_rpc_with_zero_float_output(tmp_path: Path) -> None:
    """Real collect_reth_burn_panel runs retain eth_feeHistory (with gasUsedRatio float) in rpc/."""
    campaign_dir = tmp_path / "fee_history_campaign"
    run_dir = campaign_dir / "runs" / "0001-real-shape"
    rec = _inventory_receipt(
        tx_n=120,
        block=BLOCK_BASE,
        burner=_addr(0xC0),
        reth_wei=100_000_000_000_000_000,
        eth_wei=116_000_000_000_000_000,
        effective_gas_price_wei=200_000_000,
    )
    panel_path = _build_run(
        run_dir,
        [rec],
        from_block=BLOCK_BASE,
        to_block=BLOCK_BASE + 1,
        include_rpc=True,
    )
    rpc_dir = run_dir / "rpc"
    fh_req_bytes = canonical_json(
        {"jsonrpc": "2.0", "id": 2, "method": "eth_feeHistory", "params": ["0x1", hex(BLOCK_BASE)]}
    )
    fh_resp_bytes = (
        b'{"jsonrpc":"2.0","id":2,"result":'
        b'{"oldestBlock":"0x1979b00","baseFeePerGas":["0x5f5e100","0x5f5e100"],'
        b'"gasUsedRatio":[0.5]}}'
    )
    (rpc_dir / "002-eth_feeHistory.request").write_bytes(fh_req_bytes)
    (rpc_dir / "002-eth_feeHistory.response").write_bytes(fh_resp_bytes)

    pdoc = json.loads(panel_path.read_bytes())
    pdoc["evidence"].append(
        {
            "id": 2,
            "method": "eth_feeHistory",
            "status_code": 200,
            "request_sha256": sha256_hex(fh_req_bytes),
            "response_sha256": sha256_hex(fh_resp_bytes),
            "request_path": "rpc/002-eth_feeHistory.request",
            "response_path": "rpc/002-eth_feeHistory.response",
        }
    )
    pdoc["requests_used"] = len(pdoc["evidence"])
    pdoc["panel_sha256"] = compute_panel_sha256(pdoc)
    panel_path.write_bytes(canonical_json(pdoc))

    out_path = tmp_path / "fee_history_out.json"
    assert cli.main(["--campaign-dir", str(campaign_dir), "--out", str(out_path)]) == 0
    report = json.loads(out_path.read_bytes())
    _assert_no_floats(report)
    assert cli.verify_campaign_attribution_report(report) is True
    assert report["summary"]["unique_receipts"] == 1


# ---------------------------------------------------------------------------
# Wave 35: true base_fee_wei split, bidding channels, gas_used quantiles
# ---------------------------------------------------------------------------


def test_true_base_fee_vs_effective_gas_price_separation_and_bidding_channels(
    tmp_path: Path,
) -> None:
    burner_a = _addr(0xB1)
    burner_b = _addr(0xB2)

    # r1 (inventory_only): high effective (1.8 gwei), LOW true base_fee (0.08 gwei) -> huge tip!
    r1 = _inventory_receipt(
        tx_n=301,
        block=BLOCK_BASE,
        burner=burner_a,
        reth_wei=100_000_000_000_000_000,
        eth_wei=116_000_000_000_000_000,
        effective_gas_price_wei=1_800_000_000,  # gte_1_5_gwei
        gas_used=110_000,
    )
    # r2 (inventory_only): zero priority fee (coinbase.transfer / builder tip proxy)
    r2 = _inventory_receipt(
        tx_n=302,
        block=BLOCK_BASE + 1,
        burner=burner_a,
        reth_wei=150_000_000_000_000_000,
        eth_wei=174_000_000_000_000_000,
        effective_gas_price_wei=120_000_000,  # 0_1_to_0_3_gwei
        gas_used=130_000,
    )
    # r3 (wsteth_two_hop): zero priority fee at 0.35 gwei true base_fee
    r3 = _wsteth_two_hop_receipt(
        tx_n=303,
        block=BLOCK_BASE + 2,
        burner=burner_b,
        reth_wei=200_000_000_000_000_000,
        eth_in_wei=230_000_000_000_000_000,
        wsteth_wei=195_000_000_000_000_000,
        eth_wei=234_000_000_000_000_000,
        effective_gas_price_wei=350_000_000,  # 0_3_to_0_6_gwei
        gas_used=250_000,
    )
    # r4 (wsteth_two_hop): zero priority fee at 0.70 gwei true base_fee
    r4 = _wsteth_two_hop_receipt(
        tx_n=304,
        block=BLOCK_BASE + 3,
        burner=burner_b,
        reth_wei=250_000_000_000_000_000,
        eth_in_wei=287_000_000_000_000_000,
        wsteth_wei=244_000_000_000_000_000,
        eth_wei=292_000_000_000_000_000,
        effective_gas_price_wei=700_000_000,  # 0_6_to_1_5_gwei
        gas_used=260_000,
    )
    # r5 (wsteth_two_hop): positive priority fee derived from base_fee ONLY (priority_fee=None!)
    r5 = _wsteth_two_hop_receipt(
        tx_n=305,
        block=BLOCK_BASE + 4,
        burner=burner_b,
        reth_wei=300_000_000_000_000_000,
        eth_in_wei=345_000_000_000_000_000,
        wsteth_wei=293_000_000_000_000_000,
        eth_wei=351_000_000_000_000_000,
        effective_gas_price_wei=1_900_000_000,  # gte_1_5_gwei
        gas_used=270_000,
    )
    # r6 (direct_eth_reth): even n=2 positive tips to verify lower-median (NOT average)
    r6 = _direct_receipt(
        tx_n=306,
        block=BLOCK_BASE + 5,
        burner=burner_a,
        venue="ekubo",
        pool_id=EKUBO_ETH_RETH_POOL_ID,
        reth_wei=120_000_000_000_000_000,
        eth_in_wei=138_000_000_000_000_000,
        eth_wei=140_000_000_000_000_000,
        effective_gas_price_wei=250_000_000,  # 0_1_to_0_3_gwei
        gas_used=200_000,
    )
    r7 = _direct_receipt(
        tx_n=307,
        block=BLOCK_BASE + 6,
        burner=burner_a,
        venue="univ4",
        pool_id=UNIV4_C1ACF514_POOL_ID,
        reth_wei=180_000_000_000_000_000,
        eth_in_wei=207_000_000_000_000_000,
        eth_wei=210_000_000_000_000_000,
        effective_gas_price_wei=2_000_000_000,  # gte_1_5_gwei
        gas_used=220_000,
    )

    fee_overrides: dict[str, tuple[int | None, int | None]] = {
        _tx(301): (80_000_000, 1_720_000_000),  # true: lt_0_1_gwei; eff: gte_1_5_gwei
        _tx(302): (120_000_000, 0),  # true & eff: 0_1_to_0_3_gwei
        _tx(303): (350_000_000, 0),  # true & eff: 0_3_to_0_6_gwei
        _tx(304): (700_000_000, 0),  # true & eff: 0_6_to_1_5_gwei
        _tx(305): (1_600_000_000, None),  # derived priority = 300_000_000; true: gte_1_5_gwei
        _tx(306): (200_000_000, 50_000_000),  # true: 0_1_to_0_3_gwei; tip = 50M
        _tx(307): (500_000_000, 1_500_000_000),  # true: 0_3_to_0_6_gwei; eff: gte_1_5_gwei
    }

    campaign_dir = tmp_path / "wave35_separation"
    _build_run(
        campaign_dir / "runs" / "0001-split",
        [r1, r2, r3, r4, r5, r6, r7],
        from_block=BLOCK_BASE,
        to_block=BLOCK_BASE + 10,
        include_rpc=True,
        fee_overrides=fee_overrides,
    )

    report = cli.analyze_campaign_attribution(campaign_dir)
    _assert_no_floats(report)
    assert cli.verify_campaign_attribution_report(report) is True

    summary = report["summary"]
    assert summary["unknown_base_fee_count"] == 0
    assert list(summary["true_base_fee_regime_matrix"]) == [
        "lt_0_1_gwei",
        "0_1_to_0_3_gwei",
        "0_3_to_0_6_gwei",
        "0_6_to_1_5_gwei",
        "gte_1_5_gwei",
    ]

    # Effective gas price vs true base_fee_wei MUST diverge cleanly!
    eff_counts = {k: v["total_receipts"] for k, v in summary["base_fee_regime_matrix"].items()}
    true_counts = {
        k: v["total_receipts"] for k, v in summary["true_base_fee_regime_matrix"].items()
    }
    assert eff_counts == {
        "lt_0_1_gwei": 0,
        "0_1_to_0_3_gwei": 2,
        "0_3_to_0_6_gwei": 1,
        "0_6_to_1_5_gwei": 1,
        "gte_1_5_gwei": 3,
    }
    assert true_counts == {
        "lt_0_1_gwei": 1,  # r1 (0.08 gwei true vs 1.8 gwei effective!)
        "0_1_to_0_3_gwei": 2,  # r2, r6
        "0_3_to_0_6_gwei": 2,  # r3, r7 (0.5 gwei true vs 2.0 gwei effective!)
        "0_6_to_1_5_gwei": 1,  # r4
        "gte_1_5_gwei": 1,  # r5 (1.6 gwei true)
    }
    assert (
        sum(true_counts.values()) + summary["unknown_base_fee_count"] == summary["unique_receipts"]
    )
    assert summary["true_base_fee_regime_matrix"]["lt_0_1_gwei"]["total_reth_burned_wei"] == str(
        100_000_000_000_000_000
    )

    # Bidding channel split & exact wei sums / lower-median integer priority fees.
    bidding = summary["bidding_channel_matrix"]
    assert list(bidding) == list(cli.ROUTE_CLASSES)

    # inventory_only: r1 (tip=1_720_000_000, gas=110_000), r2 (tip=0, gas=130_000) -> lower median=0
    assert bidding["inventory_only"] == {
        "known_priority_fee_count": 2,
        "unknown_priority_fee_count": 0,
        "zero_priority_fee_count": 1,
        "positive_priority_fee_count": 1,
        "zero_priority_share_bps": 5000,
        "priority_fee_paid_sum_wei": str(110_000 * 1_720_000_000),
        "median_priority_fee_wei": 0,
    }
    # wsteth_two_hop: r3(0), r4(0), r5(derived 300_000_000, gas=270_000) -> 2/3 zero (6666 bps)
    assert bidding["wsteth_two_hop"] == {
        "known_priority_fee_count": 3,
        "unknown_priority_fee_count": 0,
        "zero_priority_fee_count": 2,
        "positive_priority_fee_count": 1,
        "zero_priority_share_bps": 6666,
        "priority_fee_paid_sum_wei": str(270_000 * 300_000_000),
        "median_priority_fee_wei": 0,
    }
    # direct_eth_reth: r6(tip=50M, gas=200k), r7(tip=1500M, gas=220k) -> lower median = 50_000_000!
    assert bidding["direct_eth_reth"] == {
        "known_priority_fee_count": 2,
        "unknown_priority_fee_count": 0,
        "zero_priority_fee_count": 0,
        "positive_priority_fee_count": 2,
        "zero_priority_share_bps": 0,
        "priority_fee_paid_sum_wei": str(200_000 * 50_000_000 + 220_000 * 1_500_000_000),
        "median_priority_fee_wei": 50_000_000,
    }
    # Empty route classes have zero counts, "0" paid sum, and None median.
    for empty_rc in ("other_multi_venue", "unverified_conservation"):
        assert bidding[empty_rc] == {
            "known_priority_fee_count": 0,
            "unknown_priority_fee_count": 0,
            "zero_priority_fee_count": 0,
            "positive_priority_fee_count": 0,
            "zero_priority_share_bps": 0,
            "priority_fee_paid_sum_wei": "0",
            "median_priority_fee_wei": None,
        }


def test_gas_used_by_route_class_quantiles_and_empty_classes(tmp_path: Path) -> None:
    burner = _addr(0xD1)
    receipts: list[dict[str, Any]] = []

    # 5 inventory_only receipts in unsorted order: [100k, 110k, 125k, 140k, 180k].
    for idx, gas in enumerate((180_000, 100_000, 140_000, 110_000, 125_000)):
        receipts.append(
            _inventory_receipt(
                tx_n=400 + idx,
                block=BLOCK_BASE + idx,
                burner=burner,
                reth_wei=100_000_000_000_000_000,
                eth_wei=116_000_000_000_000_000,
                effective_gas_price_wei=150_000_000,
                gas_used=gas,
            )
        )
    # 4 wsteth_two_hop receipts: [240k, 250k, 265k, 310k].
    for idx, gas in enumerate((310_000, 250_000, 240_000, 265_000)):
        receipts.append(
            _wsteth_two_hop_receipt(
                tx_n=420 + idx,
                block=BLOCK_BASE + 10 + idx,
                burner=burner,
                reth_wei=200_000_000_000_000_000,
                eth_in_wei=230_000_000_000_000_000,
                wsteth_wei=195_000_000_000_000_000,
                eth_wei=234_000_000_000_000_000,
                effective_gas_price_wei=200_000_000,
                gas_used=gas,
            )
        )
    # 1 direct_eth_reth receipt: [205k].
    receipts.append(
        _direct_receipt(
            tx_n=440,
            block=BLOCK_BASE + 20,
            burner=burner,
            venue="ekubo",
            pool_id=EKUBO_ETH_RETH_POOL_ID,
            reth_wei=150_000_000_000_000_000,
            eth_in_wei=172_000_000_000_000_000,
            eth_wei=175_000_000_000_000_000,
            effective_gas_price_wei=180_000_000,
            gas_used=205_000,
        )
    )
    # Leave other_multi_venue and unverified_conservation empty (n == 0).

    campaign_dir = tmp_path / "gas_quantiles"
    _build_run(
        campaign_dir / "runs" / "0001-gas",
        receipts,
        from_block=BLOCK_BASE,
        to_block=BLOCK_BASE + 25,
        include_rpc=True,
    )
    report = cli.analyze_campaign_attribution(campaign_dir)
    _assert_no_floats(report)
    assert cli.verify_campaign_attribution_report(report) is True

    gas_stats = report["summary"]["gas_used_by_route_class"]
    assert list(gas_stats) == list(cli.ROUTE_CLASSES)
    assert gas_stats["inventory_only"] == {
        "n": 5,
        "min": 100_000,
        "p25": 110_000,
        "median": 125_000,
        "p75": 140_000,
        "max": 180_000,
    }
    assert gas_stats["wsteth_two_hop"] == {
        "n": 4,
        "min": 240_000,
        "p25": 240_000,
        "median": 250_000,
        "p75": 265_000,
        "max": 310_000,
    }
    assert gas_stats["direct_eth_reth"] == {
        "n": 1,
        "min": 205_000,
        "p25": 205_000,
        "median": 205_000,
        "p75": 205_000,
        "max": 205_000,
    }
    for empty_rc in ("other_multi_venue", "unverified_conservation"):
        assert gas_stats[empty_rc] == {
            "n": 0,
            "min": None,
            "p25": None,
            "median": None,
            "p75": None,
            "max": None,
        }


def test_missing_base_fee_wei_counts_as_unknown_and_never_guesses(tmp_path: Path) -> None:
    burner = _addr(0xE1)
    r_known = _inventory_receipt(
        tx_n=501,
        block=BLOCK_BASE,
        burner=burner,
        reth_wei=100_000_000_000_000_000,
        eth_wei=116_000_000_000_000_000,
        effective_gas_price_wei=150_000_000,
        gas_used=115_000,
    )
    r_both_none = _inventory_receipt(
        tx_n=502,
        block=BLOCK_BASE + 1,
        burner=burner,
        reth_wei=200_000_000_000_000_000,
        eth_wei=232_000_000_000_000_000,
        effective_gas_price_wei=400_000_000,
        gas_used=120_000,
    )
    # base_fee_wei=None even when priority_fee_wei is populated: MUST treat both as None!
    r_no_base_with_tip = _direct_receipt(
        tx_n=503,
        block=BLOCK_BASE + 2,
        burner=burner,
        venue="ekubo",
        pool_id=EKUBO_ETH_RETH_POOL_ID,
        reth_wei=300_000_000_000_000_000,
        eth_in_wei=345_000_000_000_000_000,
        eth_wei=350_000_000_000_000_000,
        effective_gas_price_wei=900_000_000,
        gas_used=210_000,
    )

    campaign_dir = tmp_path / "unknown_base_fee"
    _build_run(
        campaign_dir / "runs" / "0001-unknown",
        [r_known, r_both_none, r_no_base_with_tip],
        from_block=BLOCK_BASE,
        to_block=BLOCK_BASE + 5,
        include_rpc=True,
        fee_overrides={
            _tx(501): (150_000_000, 0),
            _tx(502): (None, None),
            _tx(503): (None, 50_000_000),
        },
    )

    report = cli.analyze_campaign_attribution(campaign_dir)
    _assert_no_floats(report)
    assert cli.verify_campaign_attribution_report(report) is True

    summary = report["summary"]
    assert summary["unique_receipts"] == 3
    assert summary["unknown_base_fee_count"] == 2
    tbf_matrix = summary["true_base_fee_regime_matrix"]
    assert sum(b["total_receipts"] for b in tbf_matrix.values()) == 1
    assert tbf_matrix["0_1_to_0_3_gwei"]["total_receipts"] == 1
    assert tbf_matrix["0_1_to_0_3_gwei"]["total_reth_burned_wei"] == str(100_000_000_000_000_000)
    # Effective gas price matrix still retains all 3 receipts.
    assert sum(b["total_receipts"] for b in summary["base_fee_regime_matrix"].values()) == 3

    bidding = summary["bidding_channel_matrix"]
    assert bidding["inventory_only"] == {
        "known_priority_fee_count": 1,
        "unknown_priority_fee_count": 1,
        "zero_priority_fee_count": 1,
        "positive_priority_fee_count": 0,
        "zero_priority_share_bps": 10_000,
        "priority_fee_paid_sum_wei": "0",
        "median_priority_fee_wei": 0,
    }
    assert bidding["direct_eth_reth"] == {
        "known_priority_fee_count": 0,
        "unknown_priority_fee_count": 1,
        "zero_priority_fee_count": 0,
        "positive_priority_fee_count": 0,
        "zero_priority_share_bps": 0,
        "priority_fee_paid_sum_wei": "0",
        "median_priority_fee_wei": None,
    }


@pytest.mark.parametrize(
    ("case_name", "base_fee", "priority_fee"),
    [
        ("sum_below_effective", 100_000_000, 40_000_000),
        ("sum_above_effective", 150_000_000, 100_000_000),
        ("base_above_effective_no_priority", 250_000_000, None),
        ("priority_above_effective_no_base", None, 250_000_000),
    ],
)
def test_panel_receipt_fee_arithmetic_mismatch_fails_closed(
    tmp_path: Path,
    case_name: str,
    base_fee: int | None,
    priority_fee: int | None,
) -> None:
    rec = _inventory_receipt(
        tx_n=601,
        block=BLOCK_BASE,
        burner=_addr(0xF1),
        reth_wei=100_000_000_000_000_000,
        eth_wei=116_000_000_000_000_000,
        effective_gas_price_wei=200_000_000,
        gas_used=120_000,
    )
    campaign_dir = tmp_path / f"arith_{case_name}"
    _build_run(
        campaign_dir / "runs" / "0001-bad-fee",
        [rec],
        from_block=BLOCK_BASE,
        to_block=BLOCK_BASE + 2,
        include_rpc=True,
        fee_overrides={_tx(601): (base_fee, priority_fee)},
    )

    with pytest.raises(ValueError):
        cli.analyze_campaign_attribution(campaign_dir)

    out_path = tmp_path / f"out_{case_name}.json"
    assert cli.main(["--campaign-dir", str(campaign_dir), "--out", str(out_path)]) == 2
    assert not out_path.exists()


def test_panel_receipt_fee_extractor_direct_and_attribution_binding_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Direct unit test of _extract_panel_receipt_fees when effective < base_fee (priority=None),
    # duplicate tx_hash, or panel receipt disagrees with attribution gas_used / effective_gas_price.
    with pytest.raises(ValueError, match="fee mismatch"):
        cli._extract_panel_receipt_fees(
            {
                "receipts": [
                    {
                        "tx_hash": _tx(610),
                        "effective_gas_price_wei": "100000000",
                        "gas_used": 100_000,
                        "base_fee_wei": "150000000",
                        "priority_fee_wei": None,
                    }
                ]
            },
            "panel",
        )

    with pytest.raises(ValueError, match="duplicates tx_hash"):
        cli._extract_panel_receipt_fees(
            {
                "receipts": [
                    {
                        "tx_hash": _tx(611),
                        "effective_gas_price_wei": "100000000",
                        "gas_used": 100_000,
                        "base_fee_wei": "100000000",
                        "priority_fee_wei": "0",
                    },
                    {
                        "tx_hash": _tx(611).upper().replace("0X", "0x"),
                        "effective_gas_price_wei": "100000000",
                        "gas_used": 100_000,
                        "base_fee_wei": "100000000",
                        "priority_fee_wei": "0",
                    },
                ]
            },
            "panel",
        )

    # Attribution gas_used disagrees with panel.json receipt gas_used -> fail closed.
    campaign_dir = tmp_path / "gas_disagree"
    run_dir = campaign_dir / "runs" / "0001-disagree"
    run_dir.mkdir(parents=True)
    panel_doc = {
        "schema": BURN_PANEL_SCHEMA,
        "receipts": [
            {
                "tx_hash": _tx(612),
                "effective_gas_price_wei": "200000000",
                "gas_used": 120_000,
                "base_fee_wei": "150000000",
                "priority_fee_wei": "50000000",
            }
        ],
    }
    panel_bytes = canonical_json(panel_doc)
    panel_path = run_dir / "panel.json"
    panel_path.write_bytes(panel_bytes)
    panel_file_sha = sha256_hex(panel_bytes)

    def _mismatch_analyze(path: Path, *, rpc_dir_override: Path | None = None) -> dict[str, Any]:
        assert path == panel_path
        assert rpc_dir_override is None
        return {
            "schema": "oasis.reth-wsteth-hop-analysis.v1",
            "chain_id": 1,
            "input_file_sha256": panel_file_sha,
            "input_declared_sha256": "b" * 64,
            "input_verification": {
                "self_hash_verified": True,
                "raw_receipt_logs_available": True,
            },
            "requests_used": 0,
            "attributions": [
                {
                    "tx_hash": _tx(612),
                    "block_number": BLOCK_BASE,
                    "tx_index": 0,
                    "route_class": "inventory_only",
                    "reth_burned_wei": "100000000000000000",
                    "eth_redeemed_wei": "116000000000000000",
                    "effective_gas_price_wei": "200000000",
                    "gas_used": 120_001,  # disagrees with panel.receipts[0].gas_used!
                    "conservation_verified": True,
                    "burner": _addr(0x61),
                    "from_address": _addr(0x61),
                    "leg1_pool_id": None,
                    "leg2_pool_id": None,
                    "counts_toward_direct_5bps_gate": False,
                    "execution_eligible": False,
                    "release_permitted": False,
                }
            ],
            "counts_toward_direct_5bps_gate": False,
            "execution_eligible": False,
            "release_permitted": False,
        }

    monkeypatch.setattr(cli, "analyze_panel", _mismatch_analyze)
    with pytest.raises(ValueError, match="gas_used"):
        cli.analyze_campaign_attribution(campaign_dir)


@pytest.mark.parametrize(
    ("case_name", "run1_fee", "run2_fee"),
    [
        ("different_base_fee_same_effective", (50_000_000, 150_000_000), (80_000_000, 120_000_000)),
        ("known_vs_unknown_base_fee", (50_000_000, 150_000_000), (None, None)),
    ],
)
def test_cross_run_base_fee_and_priority_fee_conflict_fails_closed(
    tmp_path: Path,
    case_name: str,
    run1_fee: tuple[int | None, int | None],
    run2_fee: tuple[int | None, int | None],
) -> None:
    rec = _direct_receipt(
        tx_n=701,
        block=BLOCK_BASE + 1,
        burner=_addr(0x71),
        venue="ekubo",
        pool_id=EKUBO_ETH_RETH_POOL_ID,
        reth_wei=100_000_000_000_000_000,
        eth_in_wei=115_000_000_000_000_000,
        eth_wei=117_000_000_000_000_000,
        effective_gas_price_wei=200_000_000,
        gas_used=210_000,
    )
    campaign_dir = tmp_path / f"basefee_conflict_{case_name}"
    _build_run(
        campaign_dir / "runs" / "0001-a",
        [rec],
        from_block=BLOCK_BASE,
        to_block=BLOCK_BASE + 5,
        include_rpc=True,
        fee_overrides={_tx(701): run1_fee},
    )
    _build_run(
        campaign_dir / "runs" / "0002-b",
        [deepcopy(rec)],
        from_block=BLOCK_BASE,
        to_block=BLOCK_BASE + 5,
        include_rpc=True,
        fee_overrides={_tx(701): run2_fee},
    )

    with pytest.raises(ValueError, match=r"cross-run conflict.*base_fee_wei"):
        cli.analyze_campaign_attribution(campaign_dir)

    out_path = tmp_path / f"out_{case_name}.json"
    assert cli.main(["--campaign-dir", str(campaign_dir), "--out", str(out_path)]) == 2
    assert not out_path.exists()


def test_verify_campaign_attribution_report_wave35_tamper_and_wave34_backward_compat(
    tmp_path: Path,
) -> None:
    burner = _addr(0x91)
    r1 = _wsteth_two_hop_receipt(
        tx_n=801,
        block=BLOCK_BASE,
        burner=burner,
        reth_wei=200_000_000_000_000_000,
        eth_in_wei=230_000_000_000_000_000,
        wsteth_wei=195_000_000_000_000_000,
        eth_wei=234_000_000_000_000_000,
        effective_gas_price_wei=350_000_000,
        gas_used=250_000,
    )
    r2 = _wsteth_two_hop_receipt(
        tx_n=802,
        block=BLOCK_BASE + 1,
        burner=burner,
        reth_wei=250_000_000_000_000_000,
        eth_in_wei=287_000_000_000_000_000,
        wsteth_wei=244_000_000_000_000_000,
        eth_wei=292_000_000_000_000_000,
        effective_gas_price_wei=450_000_000,
        gas_used=280_000,
    )
    r3 = _inventory_receipt(
        tx_n=803,
        block=BLOCK_BASE + 2,
        burner=burner,
        reth_wei=100_000_000_000_000_000,
        eth_wei=116_000_000_000_000_000,
        effective_gas_price_wei=180_000_000,
        gas_used=120_000,
    )
    campaign_dir = tmp_path / "wave35_verify"
    _build_run(
        campaign_dir / "runs" / "0001-v",
        [r1, r2, r3],
        from_block=BLOCK_BASE,
        to_block=BLOCK_BASE + 5,
        include_rpc=True,
        fee_overrides={
            _tx(801): (350_000_000, 0),
            _tx(802): (350_000_000, 100_000_000),
            _tx(803): (120_000_000, 60_000_000),
        },
    )
    good = cli.analyze_campaign_attribution(campaign_dir)
    assert cli.verify_campaign_attribution_report(good) is True

    # 1. Wave 34 backward compatibility: omitting all 4 Wave 35 keys still verifies cleanly!
    wave34_report = deepcopy(good)
    for key in (
        "true_base_fee_regime_matrix",
        "unknown_base_fee_count",
        "bidding_channel_matrix",
        "gas_used_by_route_class",
    ):
        del wave34_report["summary"][key]
    assert (
        cli.verify_campaign_attribution_report(cli.seal_campaign_attribution_report(wave34_report))
        is True
    )

    # 2. Unpaired true_base_fee_regime_matrix / unknown_base_fee_count rejected.
    missing_ubf = deepcopy(good)
    del missing_ubf["summary"]["unknown_base_fee_count"]
    assert (
        cli.verify_campaign_attribution_report(cli.seal_campaign_attribution_report(missing_ubf))
        is False
    )
    missing_tbf = deepcopy(good)
    del missing_tbf["summary"]["true_base_fee_regime_matrix"]
    assert (
        cli.verify_campaign_attribution_report(cli.seal_campaign_attribution_report(missing_tbf))
        is False
    )

    # 3. Unknown summary key rejected.
    extra_key = deepcopy(good)
    extra_key["summary"]["unexpected_metric"] = 1
    assert (
        cli.verify_campaign_attribution_report(cli.seal_campaign_attribution_report(extra_key))
        is False
    )

    # 4. Tampered true_base_fee_regime_matrix receipt sum rejected.
    bad_tbf_sum = deepcopy(good)
    bad_tbf_sum["summary"]["unknown_base_fee_count"] = 1
    assert (
        cli.verify_campaign_attribution_report(cli.seal_campaign_attribution_report(bad_tbf_sum))
        is False
    )

    # 5. Tampered bidding_channel_matrix invariants rejected.
    # 5a. zero + positive != known
    bad_bid_split = deepcopy(good)
    bad_bid_split["summary"]["bidding_channel_matrix"]["wsteth_two_hop"][
        "zero_priority_fee_count"
    ] = 2
    assert (
        cli.verify_campaign_attribution_report(cli.seal_campaign_attribution_report(bad_bid_split))
        is False
    )
    # 5b. wrong zero_priority_share_bps
    bad_bid_bps = deepcopy(good)
    bad_bid_bps["summary"]["bidding_channel_matrix"]["wsteth_two_hop"][
        "zero_priority_share_bps"
    ] = 5001
    assert (
        cli.verify_campaign_attribution_report(cli.seal_campaign_attribution_report(bad_bid_bps))
        is False
    )
    # 5c. median > 0 when lower-median must be 0 (wsteth_two_hop has n=2, zero=1 -> mid=0 -> 0!)
    bad_bid_med = deepcopy(good)
    bad_bid_med["summary"]["bidding_channel_matrix"]["wsteth_two_hop"][
        "median_priority_fee_wei"
    ] = 1
    assert (
        cli.verify_campaign_attribution_report(cli.seal_campaign_attribution_report(bad_bid_med))
        is False
    )
    # 5d. median == 0 when zero == 0 (inventory_only has n=1, zero=0, positive=1 -> must be > 0!)
    bad_bid_med_zero = deepcopy(good)
    bad_bid_med_zero["summary"]["bidding_channel_matrix"]["inventory_only"][
        "median_priority_fee_wei"
    ] = 0
    assert (
        cli.verify_campaign_attribution_report(
            cli.seal_campaign_attribution_report(bad_bid_med_zero)
        )
        is False
    )
    # 5e. non-None median on empty class (direct_eth_reth has known=0)
    bad_bid_empty_med = deepcopy(good)
    bad_bid_empty_med["summary"]["bidding_channel_matrix"]["direct_eth_reth"][
        "median_priority_fee_wei"
    ] = 0
    assert (
        cli.verify_campaign_attribution_report(
            cli.seal_campaign_attribution_report(bad_bid_empty_med)
        )
        is False
    )
    # 5f. non-zero priority_fee_paid_sum_wei when positive == 0
    bad_bid_paid = deepcopy(good)
    bad_bid_paid["summary"]["bidding_channel_matrix"]["direct_eth_reth"][
        "priority_fee_paid_sum_wei"
    ] = "1"
    assert (
        cli.verify_campaign_attribution_report(cli.seal_campaign_attribution_report(bad_bid_paid))
        is False
    )
    # 5g. cross-table unknown mismatch (bidding unknown != unknown_base_fee_count)
    bad_cross_unknown = deepcopy(good)
    bad_cross_unknown["summary"]["bidding_channel_matrix"]["inventory_only"] = {
        "known_priority_fee_count": 0,
        "unknown_priority_fee_count": 1,
        "zero_priority_fee_count": 0,
        "positive_priority_fee_count": 0,
        "zero_priority_share_bps": 0,
        "priority_fee_paid_sum_wei": "0",
        "median_priority_fee_wei": None,
    }
    assert (
        cli.verify_campaign_attribution_report(
            cli.seal_campaign_attribution_report(bad_cross_unknown)
        )
        is False
    )

    # 6. Tampered gas_used_by_route_class invariants rejected.
    # 6a. n != route_class_counts[rc]
    bad_gas_n = deepcopy(good)
    bad_gas_n["summary"]["gas_used_by_route_class"]["wsteth_two_hop"]["n"] = 3
    assert (
        cli.verify_campaign_attribution_report(cli.seal_campaign_attribution_report(bad_gas_n))
        is False
    )
    # 6b. out-of-order quantiles (p25 > median)
    bad_gas_order = deepcopy(good)
    bad_gas_order["summary"]["gas_used_by_route_class"]["wsteth_two_hop"]["p25"] = 270_000
    assert (
        cli.verify_campaign_attribution_report(cli.seal_campaign_attribution_report(bad_gas_order))
        is False
    )
    # 6c. non-None quantile when n == 0
    bad_gas_empty = deepcopy(good)
    bad_gas_empty["summary"]["gas_used_by_route_class"]["direct_eth_reth"]["min"] = 0
    assert (
        cli.verify_campaign_attribution_report(cli.seal_campaign_attribution_report(bad_gas_empty))
        is False
    )
    # 6d. n == 1 with min != max
    bad_gas_singleton = deepcopy(good)
    bad_gas_singleton["summary"]["gas_used_by_route_class"]["inventory_only"]["max"] = 120_001
    assert (
        cli.verify_campaign_attribution_report(
            cli.seal_campaign_attribution_report(bad_gas_singleton)
        )
        is False
    )
    # 6e. float quantile rejected
    bad_gas_float = deepcopy(good)
    bad_gas_float["summary"]["gas_used_by_route_class"]["inventory_only"]["median"] = 120000.0
    assert cli.verify_campaign_attribution_report(bad_gas_float) is False
