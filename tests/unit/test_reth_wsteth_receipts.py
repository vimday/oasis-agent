"""Synthetic receipts for the isolated WETH / wstETH / rETH burn diagnostic."""

import json
from copy import deepcopy
from typing import Any

import pytest
from eth_abi.abi import encode
from eth_hash.auto import keccak

from oasis_agent.fastpath.burn_competition import RETH_TOKEN, WETH
from oasis_agent.fastpath.reth_wsteth_hop import (
    UNIV4_POOL_MANAGER,
    UNIV4_WSTETH_RETH_POOL_ID,
    WSTETH_TOKEN,
    ZERO_ADDRESS,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts.reth_wsteth_receipts import V3_POOL, wsteth_burn_routes
from tests.unit import test_reconstruct_reth_burn_executable_quotes as q
from tests.unit.test_reth_burn_funding import _deposit as _reth_topup

WETH_IN = 300_000_000_000_000_000
INTERMEDIATE = 240_000_000_000_000_000
RETH_OUT = 256_000_000_000_000_000
CALLER = q.ROUTER


def _entry(n: int = 1, *, prefix: bool = True) -> dict[str, Any]:
    deposit = {
        "address": WETH,
        "topics": ["0x" + keccak(b"Deposit(address,uint256)").hex(), q._address_topic(CALLER)],
        "data": "0x" + q._word(WETH_IN).hex(),
        "removed": False,
    }
    logs = [
        *([_reth_topup(10**16)] if prefix else []),
        q._transfer_log(WSTETH_TOKEN, V3_POOL, UNIV4_POOL_MANAGER, INTERMEDIATE),
        deposit,
        q._transfer_log(WETH, CALLER, V3_POOL, WETH_IN),
        q._univ3_log(
            V3_POOL,
            CALLER,
            UNIV4_POOL_MANAGER,
            -INTERMEDIATE,
            WETH_IN,
            sqrt_price=1 << 96,
            tick=0,
        ),
        q._univ4_log(
            UNIV4_WSTETH_RETH_POOL_ID,
            CALLER,
            -INTERMEDIATE,
            RETH_OUT,
            sqrt_price=1 << 96,
            tick=0,
            fee_pips=125,
        ),
        q._transfer_log(RETH_TOKEN, UNIV4_POOL_MANAGER, CALLER, RETH_OUT),
        q._transfer_log(RETH_TOKEN, CALLER, ZERO_ADDRESS, RETH_OUT),
        q._burn_log(CALLER, RETH_OUT, 302 * 10**15),
    ]
    for i, log in enumerate(logs):
        log["logIndex"] = hex(20 + i)
    raw = q._raw_receipt(26_800_000 + n, n, q.BOT_V4, 250_000, 10**8, logs, to_addr=CALLER)
    return {
        "raw_receipt": raw,
        "evidence_id": n,
        "request_sha256": sha256_hex(canonical_json([q._tx(n)])),
        "response_sha256": sha256_hex(canonical_json(raw)),
    }


def test_mainnet_pool_address_from_factory_and_standalone_empty_scan() -> None:
    # Mainnet v3 factory and UniswapV3Pool creation bytecode hash.
    factory = bytes.fromhex("1f98431c8ad98523631ae4a59f267346ea31f984")
    code_hash = bytes.fromhex("e34f199b19b2b4f4 7f68442619d55552 7d244f78a3297ea8 9325f843f87b8b54")
    salt = keccak(encode(["address", "address", "uint24"], [WSTETH_TOKEN, WETH, 100]))
    assert "0x" + keccak(b"\xff" + factory + salt + code_hash)[-20:].hex() == V3_POOL
    out = wsteth_burn_routes({})
    assert out["transactions"] == out["matched_routes"] == 0
    assert out["comparisons"] == []


@pytest.mark.parametrize("prefix", [True, False])
def test_exact_sequence_preserves_each_integer_and_evidence_pointer(prefix: bool) -> None:
    entry = _entry(prefix=prefix)
    before = deepcopy(entry)
    result = wsteth_burn_routes({q._tx(1): entry})
    assert result["transactions"] == result["matched_routes"] == 1
    assert json.loads(json.dumps(result)) == result
    assert result["requests_used"] == 0 and result["counts_toward_5bps_gate"] is False
    assert result["release_permitted"] is False and result["execution_eligible"] is False
    (row,) = result["comparisons"]
    assert row["status"] == "matched" and row["reason"] is None
    assert row["weth_paid_wei"] == str(WETH_IN)
    assert row["wsteth_transferred_wei"] == str(INTERMEDIATE)
    assert row["reth_received_wei"] == row["reth_burned_wei"] == str(RETH_OUT)
    assert row["eth_redeemed_wei"] == str(302 * 10**15)
    assert row["tx_hash"] == q._tx(1) and row["tx_index"] == 0
    assert row["log_indices"]["v3_swap"] == 23 + int(prefix)
    assert row["log_indices"]["tokens_burned"] == 27 + int(prefix)
    assert row["counts_toward_threshold"] is False
    for key in ("evidence_id", "request_sha256", "response_sha256"):
        assert row[key] == entry[key]
    assert entry == before


def _assert_isolated(item: dict[str, Any]) -> None:
    item["response_sha256"] = sha256_hex(canonical_json(item["raw_receipt"]))
    out = wsteth_burn_routes({q._tx(1): item, q._tx(2): _entry(2)})
    assert out["transactions"] == 2 and out["matched_routes"] == 1
    failed, good = out["comparisons"]
    assert failed["status"] == "excluded" and failed["reason"]
    assert good["status"] == "matched"


@pytest.mark.parametrize(
    ("pos", "index", "value"),
    [
        (0, 0, 0),  # unlike funding attribution, a route prefix must fund a positive amount
        (0, 1, 1),  # conflicting rETH deposit time
        (1, 0, INTERMEDIATE + 1),
        (2, 0, WETH_IN + 1),
        (3, 0, WETH_IN - 1),
        (4, 0, INTERMEDIATE),  # reversed V3 sign
        (4, 1, 0),
        (4, 2, 1),  # price disagrees with tick
        (5, 0, -INTERMEDIATE - 1),
        (5, 1, RETH_OUT - 1),
        (5, 1, 0),
        (5, 5, 0),  # fee below the fixed LP fee
        (6, 0, RETH_OUT + 1),
        (7, 0, RETH_OUT - 1),
        (8, 0, RETH_OUT - 1),
        (8, 1, 0),
    ],
)
def test_conflicting_event_word(pos: int, index: int, value: int) -> None:
    item = _entry()
    event = item["raw_receipt"]["logs"][pos]
    data = bytearray.fromhex(event["data"][2:])
    data[index * 32 : (index + 1) * 32] = q._int_word(value)
    event["data"] = "0x" + data.hex()
    _assert_isolated(item)


@pytest.mark.parametrize(
    ("sender", "reason"),
    [(0, "unexpected_additional_events"), (1 << 160, "invalid_receipt_or_event")],
)
def test_invalid_depositor_keeps_the_route_exclusion_reason(sender: int, reason: str) -> None:
    item = _entry()
    item["raw_receipt"]["logs"][0]["topics"][1] = q._tx(sender)
    item["response_sha256"] = sha256_hex(canonical_json(item["raw_receipt"]))
    (row,) = wsteth_burn_routes({q._tx(1): item})["comparisons"]
    assert row["status"] == "excluded" and row["reason"] == reason


@pytest.mark.parametrize(
    ("pos", "index"),
    [
        (1, 1),
        (1, 2),
        (2, 1),
        (3, 1),
        (3, 2),
        (4, 1),
        (4, 2),
        (5, 1),
        (5, 2),
        (6, 1),
        (6, 2),
        (7, 1),
        (7, 2),
        (8, 1),
    ],
)
def test_wrong_indexed_participant_or_pool(pos: int, index: int) -> None:
    item = _entry()
    item["raw_receipt"]["logs"][pos]["topics"][index] = q._address_topic(q.BOT_OTHER)
    _assert_isolated(item)


@pytest.mark.parametrize("pos", [0, 1, 2, 3, 4, 5, 6, 7, 8])
def test_spoofed_event_emitter(pos: int) -> None:
    item = _entry()
    item["raw_receipt"]["logs"][pos]["address"] = q.BOT_OTHER
    _assert_isolated(item)


@pytest.mark.parametrize("extra", [2, 4, 5, 6, 8])
def test_extra_deposit_swap_foreign_transfer_or_burn(extra: int) -> None:
    item = _entry()
    logs = item["raw_receipt"]["logs"]
    event = deepcopy(logs[extra])
    if extra == 6:
        event["address"] = q.BOT_OTHER
    logs.insert(1, event)
    for i, log in enumerate(logs):
        log["logIndex"] = hex(20 + i)
    _assert_isolated(item)


@pytest.mark.parametrize(
    "defect",
    ["destination", "order", "repeated_index", "removed", "other_hash", "failed", "id", "digest"],
)
def test_receipt_evidence_mismatch(defect: str) -> None:
    item = _entry()
    raw = item["raw_receipt"]
    logs = raw["logs"]
    if defect == "destination":
        raw["to"] = q.BOT_OTHER
    elif defect == "order":
        logs[1], logs[2] = logs[2], logs[1]
        for i, log in enumerate(logs):
            log["logIndex"] = hex(20 + i)
    elif defect == "repeated_index":
        logs[3]["logIndex"] = logs[2]["logIndex"]
    elif defect == "removed":
        logs[4]["removed"] = True
    elif defect == "other_hash":
        logs[1]["transactionHash"] = q._tx(2)
    elif defect == "failed":
        raw["status"] = "0x0"
    elif defect == "id":
        item["evidence_id"] = True
    else:
        item["request_sha256"] = "missing"
    _assert_isolated(item)


def test_two_incomplete_transactions_cannot_be_combined() -> None:
    a, b = _entry(), _entry(2)
    del a["raw_receipt"]["logs"][4]
    del b["raw_receipt"]["logs"][5]
    assert wsteth_burn_routes({q._tx(1): a, q._tx(2): b})["matched_routes"] == 0
