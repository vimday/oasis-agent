"""Offline synthetic manager logs and receipts for the natural swap monitor."""

from copy import deepcopy
from typing import Any

import pytest

from oasis_agent.fastpath.burn_competition import RETH_TOKEN
from oasis_agent.fastpath.cl_tick_probe import UNIV4_C1ACF514_POOL_ID, UNIV4_E8CD99D0_POOL_ID
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    EKUBO_ETH_RETH_POOL_ID,
    encode_ekubo_pool_state_word,
)
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick
from scripts.reth_natural_receipts import (
    UNIV4_POOL_MANAGER,
    extract_targets,
    natural_filter,
    natural_transactions,
    scan_managers,
    validate_block_receipt_ranges,
    validate_natural_receipt,
)
from tests.unit import test_reconstruct_reth_burn_executable_quotes as q
from tests.unit.test_reth_shadow_monitor import _block_26694373_multicall_kwargs

HEIGHT = 26_800_000
TX = q._tx(18)
HEAD: dict[str, Any] = {
    "number": hex(HEIGHT),
    "hash": q._tx(HEIGHT),
    "parentHash": q._tx(HEIGHT - 1),
    "baseFeePerGas": "0x64",
    "transactions": [TX],
    "timestamp": hex(1_700_000_000),
}


def _fixture(*, paid: int = 110, out: int = 100, forward: bool = False) -> dict[str, Any]:
    swap = q._univ4_log(
        UNIV4_E8CD99D0_POOL_ID,
        q.BOT_V4,
        -paid,
        out,
        log_index=0,
        tick=0,
        sqrt_price=1 << 96,
        fee_pips=500,
    )
    logs = [swap, q._transfer_log(RETH_TOKEN, UNIV4_POOL_MANAGER, q.BOT_V4, out, 1)]
    if forward:
        logs.append(q._transfer_log(RETH_TOKEN, q.BOT_V4, q.BOT_OTHER, out, 2))
    return q._raw_receipt(HEIGHT, 18, q.BOT_V4, 200_000, 101, logs)


def test_realized_direction_and_exact_transfer() -> None:
    receipt = _fixture()
    logs = receipt["logs"][:1]
    assert natural_filter(q._tx(HEIGHT)) == {
        "blockHash": q._tx(HEIGHT),
        "address": [EKUBO_CORE, UNIV4_POOL_MANAGER],
    }
    assert natural_transactions(HEAD, logs) == (TX,)
    (row,) = validate_natural_receipt(HEAD, logs, TX, receipt)
    assert row["status"] == "candidate"
    assert row["direction"] == "eth_to_reth"
    assert row["reth_out_wei"] == "100"
    assert row["realized_eth_in_wei"] == "110"
    assert row["burn_in_receipt"] is False
    assert row["pool_leg_diagnostic"]["delivery"] == "direct"


@pytest.mark.parametrize(
    ("pool_id", "boundary", "fee"),
    [(UNIV4_E8CD99D0_POOL_ID, -1530, 625), (UNIV4_C1ACF514_POOL_ID, -1435, 20_500)],
)
def test_v4_exhausted_liquidity_requires_exact_aligned_left_crossing(
    pool_id: str, boundary: int, fee: int
) -> None:
    paid, out = 6_994_769_115_833_550, 6 * 10**15
    receipt = _fixture(paid=paid, out=out)
    swap = receipt["logs"][0]
    for tick, price, liquidity, valid in (
        (boundary - 1, sqrt_price_at_tick(boundary), 0, True),
        (boundary - 1, sqrt_price_at_tick(boundary), 1, True),
        (boundary - 1, sqrt_price_at_tick(boundary) - 1, 1, True),
        (boundary - 1, sqrt_price_at_tick(boundary) - 1, 0, False),
        (boundary - 1, sqrt_price_at_tick(boundary) + 1, 0, False),
        (boundary, sqrt_price_at_tick(boundary), 0, False),
        (boundary - 2, sqrt_price_at_tick(boundary - 1), 0, False),
        (boundary - 2, sqrt_price_at_tick(boundary - 1), 1, False),
    ):
        swap.update(
            q._univ4_log(
                pool_id,
                q.BOT_V4,
                -paid,
                out,
                tick=tick,
                sqrt_price=price,
                liquidity=liquidity,
                fee_pips=fee,
                log_index=0,
            )
        )
        (row,) = validate_natural_receipt(HEAD, [swap], TX, receipt)
        assert row["status"] == ("candidate" if valid else "invalid_swap_state")
        assert row["pool_leg_diagnostic"]["status"] == (
            "delivered" if valid else "invalid_swap_state"
        )


def _ekubo(reverse: bool = False) -> dict[str, Any]:
    state = _block_26694373_multicall_kwargs()
    swap = q._ekubo_log(
        q.BOT_EKUBO,
        EKUBO_ETH_RETH_POOL_ID,
        -110 if reverse else 110,
        100 if reverse else -100,
        log_index=0,
    )
    swap["data"] = (
        swap["data"][:-64]
        + encode_ekubo_pool_state_word(
            state["ekubo_sqrt_raw"], state["ekubo_tick"], state["ekubo_liq"]
        ).hex()
    )
    transfer = q._transfer_log(RETH_TOKEN, EKUBO_CORE, q.BOT_EKUBO, 100, 1)
    return q._raw_receipt(HEIGHT, 18, q.BOT_EKUBO, 200_000, 101, [swap, transfer])


@pytest.mark.parametrize("reverse", [True, False])
def test_ekubo_anonymous_swap_ignores_unrelated_manager_events(reverse: bool) -> None:
    receipt = _ekubo(reverse)
    event = receipt["logs"][0]
    unrelated = {**event, "data": "0xabcd", "logIndex": "0x2"}
    receipt["logs"].append(unrelated)
    assert not extract_targets({"logs": [unrelated]})
    assert extract_targets(receipt)
    assert not natural_transactions(HEAD, [unrelated])
    assert natural_transactions(HEAD, [unrelated, event]) == (TX,)
    _, counts = scan_managers(HEAD, [unrelated, event, {**event, "logIndex": "0x3"}])
    assert counts["logs"] == 3 and counts["ekubo_swaps"] == counts["target_swaps"] == 2
    assert counts["swap_transactions"] == counts["blocks_with_targets"] == 1
    (row,) = validate_natural_receipt(HEAD, [unrelated, event], TX, receipt)
    assert row["venue"] == "ekubo"
    assert row["pool_id"] == EKUBO_ETH_RETH_POOL_ID
    assert row["direction"] == ("reth_to_eth" if reverse else "eth_to_reth")
    assert row["status"] == ("reverse_direction" if reverse else "candidate")
    assert row["pool_leg_diagnostic"]["status"] == ("reverse_direction" if reverse else "delivered")
    assert row["reth_out_wei"] == (None if reverse else "100")
    assert row["realized_eth_in_wei"] == (None if reverse else "110")


@pytest.mark.parametrize("direction", ["eth_to_reth", "reth_to_eth", "unknown"])
def test_second_v4_pool_keeps_nonforward_amounts_unknown(direction: str) -> None:
    receipt = _fixture()
    event = receipt["logs"][0]
    a, b = {"eth_to_reth": (-110, 100), "reth_to_eth": (110, -100), "unknown": (0, 0)}[direction]
    event.update(
        q._univ4_log(
            UNIV4_C1ACF514_POOL_ID,
            q.BOT_V4,
            a,
            b,
            tick=0,
            sqrt_price=1 << 96,
            fee_pips=20_500,
            log_index=0,
        )
    )
    (row,) = validate_natural_receipt(HEAD, [event], TX, receipt)
    assert row["direction"] == direction
    if direction == "unknown":
        assert row["pool_leg_diagnostic"]["status"] == "invalid_direction"
    assert (row["status"] == "candidate") == (direction == "eth_to_reth")
    assert (row["realized_eth_in_wei"] is not None) == (direction == "eth_to_reth")


def test_manager_order_by_log_index_and_unique_transaction_census() -> None:
    a = _fixture()["logs"][0]
    b = {**a, "logIndex": "0x5", "transactionHash": q._tx(19), "transactionIndex": "0x1"}
    header = {**HEAD, "transactions": [TX, q._tx(19)]}
    assert natural_transactions(header, [b, {**a, "logIndex": "0x2"}, a]) == (TX, q._tx(19))
    with pytest.raises(ValueError):
        natural_transactions(header, [b, {**a, "logIndex": "0x6"}])
    with pytest.raises(ValueError):
        validate_natural_receipt(header, [a, {**b, "logIndex": "0x1"}], TX, _fixture())


def test_manager_scan_cross_checks_burn_receipts_without_target_swaps() -> None:
    receipt = _fixture()
    other = receipt["logs"][0]
    other["topics"][1] = q._tx(12345)
    receipt["logs"].append({**receipt["logs"][1], **q._burn_log(q.BOT_V4, 100, 115, 2)})
    known = {TX: receipt}
    assert natural_transactions(HEAD, [other], burn_receipts=known) == ()
    for bad in ([], [{**other, "logIndex": "0x2"}], [{**other, "data": other["data"][:-2] + "ff"}]):
        with pytest.raises(ValueError, match="manager logs"):
            scan_managers(HEAD, bad, burn_receipts=known)
    # A fabricated unrelated swap on the actual burn slot must also be rejected.
    receipt["logs"] = receipt["logs"][2:]
    with pytest.raises(ValueError, match="manager logs"):
        scan_managers(HEAD, [{**other, "logIndex": "0x2"}], burn_receipts=known)


def test_target_cannot_be_hidden_among_non_target_swaps() -> None:
    receipt = _fixture()
    swap = receipt["logs"][0]
    other = deepcopy(swap)
    other["topics"][1] = q._tx(12345)
    other["logIndex"] = "0x2"
    receipt["logs"].append(other)
    assert not natural_transactions(HEAD, [other])
    assert not extract_targets({"logs": [other]})
    assert natural_transactions(HEAD, [other, swap]) == (TX,)
    (row,) = validate_natural_receipt(HEAD, [other, swap], TX, receipt)
    assert row["status"] == "multiple_swaps"
    with pytest.raises(ValueError):
        validate_natural_receipt(HEAD, [other], TX, receipt)
    other["topics"][1] = UNIV4_C1ACF514_POOL_ID
    other["data"] = other["data"][:-64] + q._word(20_500).hex()
    rows = validate_natural_receipt(HEAD, [other, swap], TX, receipt)
    assert [row["log_index"] for row in rows] == [0, 2]
    assert {row["status"] for row in rows} == {"multiple_swaps"}
    assert {row["pool_leg_diagnostic"]["status"] for row in rows} == {"multiple_manager_swaps"}
    # The strict early return must not hide an invalid target swap from diagnostics.
    other["data"] = other["data"][:-64] + "00" * 32
    rows = validate_natural_receipt(HEAD, [other, swap], TX, receipt)
    assert rows[1]["status"] == "multiple_swaps"
    assert rows[1]["pool_leg_diagnostic"]["status"] == "invalid_swap_state"


@pytest.mark.parametrize("ekubo", [True, False])
def test_forwarded_output_has_its_own_ordered_transfer_evidence(ekubo: bool) -> None:
    receipt = _ekubo() if ekubo else _fixture()
    swap, payout = receipt["logs"]
    actor = q.BOT_EKUBO if ekubo else q.BOT_V4
    manager = EKUBO_CORE if ekubo else UNIV4_POOL_MANAGER
    relay = {**payout, **q._transfer_log(RETH_TOKEN, actor, q.BOT_OTHER, 100, 2)}
    receipt["logs"].append(relay)
    (row,) = validate_natural_receipt(HEAD, [swap], TX, receipt)
    assert row["status"] == "ambiguous_reth_flow"
    leg = row["pool_leg_diagnostic"]
    assert leg["status"] == "delivered" and leg["delivery"] == "forwarded"
    assert (leg["transfer_log_index"], leg["downstream_log_index"]) == (1, 2)
    assert leg["counts_toward_threshold"] is leg["counts_toward_direct_5bps_gate"] is False
    for bad in (
        q._transfer_log(RETH_TOKEN, actor, q.BOT_OTHER, 99, 2),
        q._transfer_log(RETH_TOKEN, actor, actor, 100, 2),
        q._transfer_log(RETH_TOKEN, actor, "0x" + "00" * 20, 100, 2),
        q._transfer_log(RETH_TOKEN, actor, manager, 100, 2),
        q._transfer_log(RETH_TOKEN, manager, actor, 100, 2),
    ):
        receipt["logs"][-1] = {**relay, **bad}
        (excluded,) = validate_natural_receipt(HEAD, [swap], TX, receipt)
        assert excluded["pool_leg_diagnostic"]["status"] == "ambiguous_reth_flow"


def test_separate_manager_deliveries_do_not_share_one_transfer() -> None:
    receipt = _fixture()
    swap = receipt["logs"][0]
    other, payout = _ekubo()["logs"]
    other["logIndex"], payout["logIndex"] = "0x2", "0x3"
    receipt["logs"].append(other)
    first, second = validate_natural_receipt(HEAD, [swap, other], TX, receipt)
    assert first["status"] == second["status"] == "multiple_swaps"
    assert first["pool_leg_diagnostic"]["delivery"] == "direct"
    assert second["pool_leg_diagnostic"]["status"] == "missing_reth_transfer"
    receipt["logs"].append(payout)
    rows = validate_natural_receipt(HEAD, [swap, other], TX, receipt)
    assert [r["pool_leg_diagnostic"]["transfer_log_index"] for r in rows] == [1, 3]
    assert {r["pool_leg_diagnostic"]["status"] for r in rows} == {"delivered"}


@pytest.mark.parametrize(
    "defect", ["none", "burner", "zero_leg", "burn_amount", "order", "absent_leg"]
)
def test_burn_requires_the_entire_exact_flow(defect: str) -> None:
    receipt = _fixture()
    swap, transfer = receipt["logs"]
    destroy = {**transfer, **q._transfer_log(RETH_TOKEN, q.BOT_V4, "0x" + "00" * 20, 100, 2)}
    burn = {**transfer, **q._burn_log(q.BOT_V4, 100, 111, 3)}
    receipt["logs"].extend([destroy, burn])
    if defect == "burner":
        burn["topics"][1] = q._address_topic(q.BOT_OTHER)
    elif defect == "zero_leg":
        destroy["topics"][2] = q._address_topic(q.BOT_OTHER)
    elif defect == "burn_amount":
        burn.update(q._burn_log(q.BOT_V4, 99, 111, 3))
    elif defect == "order":
        receipt["logs"][-2:] = [burn, destroy]
        burn["logIndex"], destroy["logIndex"] = "0x2", "0x3"
    elif defect == "absent_leg":
        receipt["logs"].pop(2)
        burn["logIndex"] = "0x2"
    (row,) = validate_natural_receipt(HEAD, [swap], TX, receipt)
    assert row["burn_in_receipt"] is True
    assert (row["status"] == "candidate") == (defect == "none")
    if defect == "none":
        assert row["pool_leg_diagnostic"]["delivery"] == "burned"


@pytest.mark.parametrize(
    "defect",
    [
        "missing",
        "amount",
        "foreign_emitter",
        "self",
        "zero",
        "foreign_recipient",
        "netted",
        "sender",
        "malformed",
        "foreign_token",
        "impossible_fee",
        "invalid_ekubo_tail",
    ],
)
def test_no_ambiguous_fills_promoted(defect: str) -> None:
    receipt = _ekubo() if defect == "invalid_ekubo_tail" else _fixture()
    swap, transfer = receipt["logs"]
    if defect == "missing":
        receipt["logs"].pop()
    elif defect == "amount":
        transfer["data"] = "0x" + q._word(99).hex()
    elif defect == "foreign_emitter":
        transfer["address"] = q.BOT_OTHER
    elif defect in ("self", "zero", "foreign_recipient"):
        recipient = {
            "self": UNIV4_POOL_MANAGER,
            "zero": "0x" + "00" * 20,
            "foreign_recipient": q.BOT_OTHER,
        }[defect]
        transfer["topics"][2] = q._address_topic(recipient)
    elif defect == "sender":
        transfer["topics"][1] = q._address_topic(EKUBO_CORE)
    elif defect in ("netted", "foreign_token"):
        token = q.BOT_OTHER if defect == "foreign_token" else RETH_TOKEN
        receipt["logs"].append({**transfer, "logIndex": "0x2", "address": token})
    elif defect == "malformed":
        transfer["topics"][1] = q._tx(1 << 240)
    elif defect in ("impossible_fee", "invalid_ekubo_tail"):
        swap["data"] = swap["data"][:-64] + "00" * 32
    (row,) = validate_natural_receipt(HEAD, [swap], TX, receipt)
    assert row["status"] != "candidate"
    leg = row["pool_leg_diagnostic"]
    if defect == "foreign_recipient":
        assert leg["status"] == "delivered" and leg["delivery"] == "third_party"
    else:
        assert leg["status"] != "delivered"


@pytest.mark.parametrize(
    "defect",
    [
        "missing_header",
        "duplicate_header_tx",
        "missing_swap",
        "extra_swap",
        "duplicated",
        "removed",
        "missing_removed",
        "wrong_manager",
        "event_data",
        "wrong_tx",
        "bad_tx_index",
        "block_hash",
        "block_number",
        "log_slot",
        "failed_tx",
        "fee",
        "gas",
        "wrong_from",
        "other_log_data",
        "noncanonical",
        "malformed_ekubo",
        "malformed_v4",
    ],
)
def test_conflicting_manager_and_receipt_evidence_is_rejected(defect: str) -> None:
    receipt = _ekubo() if defect == "malformed_ekubo" else _fixture()
    logs = deepcopy(receipt["logs"][:1])
    event = logs[0]
    head = deepcopy(HEAD)
    if defect == "missing_header":
        del head["baseFeePerGas"]
    elif defect == "duplicate_header_tx":
        head["transactions"] = [TX, TX]
    elif defect == "missing_swap":
        logs.clear()
    elif defect == "extra_swap":
        logs.append({**event, "logIndex": "0x3"})
    elif defect == "duplicated":
        logs.append(event)
    elif defect == "removed":
        event["removed"] = True
    elif defect == "missing_removed":
        del receipt["logs"][1]["removed"]
    elif defect == "wrong_manager":
        event["address"] = q.BOT_V4
    elif defect == "event_data":
        event["data"] = "0x" + q._int_word(-111).hex() + event["data"][66:]
    elif defect == "wrong_tx":
        event["transactionHash"] = q._tx(90)
    elif defect == "bad_tx_index":
        event["transactionIndex"] = "0x2"
    elif defect == "block_hash":
        receipt["blockHash"] = q._tx(90)
    elif defect == "block_number":
        event["blockNumber"] = "0x1"
    elif defect == "log_slot":
        event["logIndex"] = "0x2"
    elif defect == "failed_tx":
        receipt["status"] = "0x0"
    elif defect == "fee":
        receipt["effectiveGasPrice"] = "0x1"
    elif defect == "gas":
        receipt["gasUsed"] = "0x0"
    elif defect == "wrong_from":
        receipt["from"] = "0x1"
    elif defect == "other_log_data":
        receipt["logs"][1]["data"] = "0x1"
    elif defect == "noncanonical":
        event["logIndex"] = "0x00"
    elif defect in ("malformed_v4", "malformed_ekubo"):
        event["data"] = event["data"][:-2]
        receipt["logs"][0] = deepcopy(event)
    with pytest.raises(ValueError):
        validate_natural_receipt(head, logs, TX, receipt)


@pytest.mark.parametrize(
    ("index", "start", "valid"),
    [(1, 1, False), (1, 2, True), (1, 3, False), (2, 1, False), (2, 2, True), (2, 3, True)],
)
def test_combined_receipt_ranges_include_non_manager_logs(
    index: int, start: int, valid: bool
) -> None:
    # The first transfer occupies slot 1. A second transaction can claim the same slot
    # before its swap without changing either manager log in the block-wide query.
    first, second = _fixture(), _fixture()
    tx = q._tx(19)
    second["logs"].insert(
        0, {**second["logs"][0], "address": q.BOT_OTHER, "topics": [], "data": "0x"}
    )
    for entry in [second, *second["logs"]]:
        entry.update(transactionHash=tx, transactionIndex=hex(index))
    for offset, log in enumerate(second["logs"]):
        log["logIndex"] = hex(start + offset)
    header = {**HEAD, "transactions": [TX, *([q._tx(20)] if index == 2 else []), tx]}
    logs = [first["logs"][0], second["logs"][1]]
    receipts = {tx: second, TX: first}
    for key, receipt in receipts.items():
        assert validate_natural_receipt(header, logs, key, receipt)[0]["status"] == "candidate"
    if valid:
        validate_block_receipt_ranges(receipts)
    else:
        with pytest.raises(ValueError):
            validate_block_receipt_ranges(receipts)


def test_combined_receipt_ranges_permit_empty_block_and_reject_duplicate_positions() -> None:
    validate_block_receipt_ranges({})
    validate_block_receipt_ranges({TX: _fixture()})
    with pytest.raises(ValueError):
        validate_block_receipt_ranges({TX: _fixture(), q._tx(19): _fixture()})
