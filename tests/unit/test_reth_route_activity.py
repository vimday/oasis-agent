"""Synthetic manager stream. No transfers, calls or receipts imply a proven route."""

import json
from typing import Any

import pytest

from oasis_agent.fastpath.burn_competition import RETH_TOKEN
from oasis_agent.fastpath.cl_tick_probe import UNIV4_C1ACF514_POOL_ID
from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_POOL_ID
from oasis_agent.fastpath.reth_wsteth_hop import WSTETH_TOKEN, ZERO_ADDRESS
from oasis_agent.fastpath.reth_wsteth_quoter import (
    EKUBO_ETH_WSTETH_POOL_CONFIG,
    EKUBO_ETH_WSTETH_POOL_ID,
    UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
    UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
    compute_ekubo_pool_id,
    compute_univ4_pool_id,
)
from scripts.reth_natural_receipts import scan_managers
from scripts.reth_route_activity import RouteActivity
from tests.unit import test_reconstruct_reth_burn_executable_quotes as q
from tests.unit.test_reth_natural_receipts import HEAD

EK = EKUBO_ETH_WSTETH_POOL_ID
V4 = UNIV4_WSTETH_RETH_PRIMARY_POOL_ID
ALT = UNIV4_WSTETH_RETH_SECONDARY_POOL_ID


def _ekubo(delta: int = -100, pid: str = EK) -> dict[str, Any]:
    return q._ekubo_log(q.BOT_EKUBO, pid, 110 if delta < 0 else -110, delta)


def _v4(amount: int = -100, pid: str = V4) -> dict[str, Any]:
    return q._univ4_log(pid, q.BOT_V4, amount, 90 if amount < 0 else -90)


def _block(*transactions: list[dict[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    header = {**HEAD, "transactions": [q._tx(i + 1) for i in range(len(transactions))]}
    logs: list[dict[str, Any]] = []
    for i, tx in enumerate(transactions):
        for log in tx:
            logs.append(
                {
                    **log,
                    "transactionHash": header["transactions"][i],
                    "transactionIndex": hex(i),
                    "blockNumber": header["number"],
                    "blockHash": header["hash"],
                    "logIndex": hex(len(logs)),
                }
            )
    scan_managers(header, logs)
    return header, logs


def test_pool_keys_and_diagnostic_scope() -> None:
    assert compute_ekubo_pool_id(ZERO_ADDRESS, WSTETH_TOKEN, EKUBO_ETH_WSTETH_POOL_CONFIG) == EK
    assert compute_univ4_pool_id(WSTETH_TOKEN, RETH_TOKEN, 100, 1) == V4
    assert compute_univ4_pool_id(WSTETH_TOKEN, RETH_TOKEN, 2_500, 25) == ALT
    activity = RouteActivity()
    activity.observe(*_block())
    out = activity.summary()
    assert json.loads(json.dumps(out)) == out
    assert set(out["by_pool"]) == {EK, V4, ALT}
    assert out["blocks_scanned"] == 1 and out["blocks_with_related_swaps"] == 0
    assert out["related_swaps"] == out["two_hop_candidates"] == 0
    assert out["requests_used"] == 0
    for key in (
        "settlement_verified",
        "counts_toward_5bps_gate",
        "acceptance_evaluated",
        "execution_eligible",
        "release_permitted",
    ):
        assert out[key] is False


@pytest.mark.parametrize("pool", [V4, ALT])
def test_candidates_count_once_by_sign_in_either_execution_order(pool: str) -> None:
    activity = RouteActivity()
    header, logs = _block(
        [_ekubo(), _v4(pid=pool)],
        [_v4(pid=pool), _ekubo()],
        [_v4(100, pool), _ekubo(100)],
    )
    activity.observe(header, logs[::-1])
    out = activity.summary()
    assert out["blocks_with_related_swaps"] == 1
    assert out["related_transactions"] == 3 and out["related_swaps"] == 6
    assert out["same_tx_both_legs"] == out["two_hop_candidates"] == 3
    assert out["candidates_by_direction"] == {"eth_to_reth": 2, "reth_to_eth": 1}
    assert out["by_pool"][EK]["eth_to_wsteth"] == 2
    assert out["by_pool"][EK]["wsteth_to_eth"] == 1
    assert out["by_pool"][pool]["wsteth_to_reth"] == 2
    assert out["by_pool"][pool]["reth_to_wsteth"] == 1
    assert out["by_pool"][pool]["transactions"] == 3
    assert out["settlement_verified"] is False and out["counts_toward_5bps_gate"] is False


def test_no_inference_from_prefix_manager_mismatch_other_tx_or_direct_pools() -> None:
    activity = RouteActivity()
    activity.observe(
        *_block(
            [_ekubo(pid=EK[:10] + "ab" * 28), _v4()],
            [_ekubo(), _v4(pid=V4[:10] + "ab" * 28)],
            [_ekubo(pid=V4), _v4(pid=EK)],
            [_ekubo(pid=EKUBO_ETH_RETH_POOL_ID), _v4(pid=UNIV4_C1ACF514_POOL_ID)],
        )
    )
    out = activity.summary()
    assert out["related_swaps"] == out["related_transactions"] == 2
    assert out["two_hop_candidates"] == out["same_tx_both_legs"] == 0


def test_mixed_or_unbalanced_routes_remain_visible_without_pairing() -> None:
    activity = RouteActivity()
    activity.observe(
        *_block(
            [_ekubo(), _v4(-99)],
            [_ekubo(), _v4(100)],
            [_ekubo(), _v4(), _v4(pid=UNIV4_C1ACF514_POOL_ID)],
            [_ekubo(), _ekubo(), _v4()],
            [_ekubo(0), _v4(0)],
        )
    )
    out = activity.summary()
    assert out["same_tx_both_legs"] == 5 and out["two_hop_candidates"] == 0
    assert out["excluded_same_tx"] == {
        "additional_manager_swaps": 2,
        "incompatible_direction": 2,
        "wsteth_amount_mismatch": 1,
    }
    assert out["by_pool"][EK]["transactions"] == 5
    assert out["by_pool"][EK]["swaps"] == 6
    assert out["by_pool"][V4]["unknown_direction"] == 1


def test_failed_or_duplicate_block_does_not_change_totals() -> None:
    activity = RouteActivity()
    header, logs = _block([_ekubo()], [_v4()])
    before = activity.summary()
    with pytest.raises(ValueError):
        activity.observe(header, [logs[0], {**logs[1], "data": "0x00"}])
    assert activity.summary() == before
    activity.observe(header, logs)
    saved = activity.summary()
    with pytest.raises(ValueError):
        activity.observe(header, logs)
    assert activity.summary() == saved
    saved["by_pool"][EK]["swaps"] = 999
    assert activity.summary()["by_pool"][EK]["swaps"] == 1


def test_counts_accumulate_across_blocks_but_legs_do_not() -> None:
    activity = RouteActivity()
    header, logs = _block([_ekubo()])
    activity.observe(header, logs)
    # A non-Swap event emitted by Core must not create another leg.
    non_swap = {**_ekubo(), "topics": [q._tx(99)]}
    next_head, later = _block([non_swap, _v4()])
    next_head.update(
        number=hex(int(header["number"], 16) + 1),
        parentHash=header["hash"],
        hash=q._tx(101),
        timestamp=hex(int(header["timestamp"], 16) + 12),
        transactions=[q._tx(2)],
    )
    for row in later:
        row.update(
            blockHash=next_head["hash"], blockNumber=next_head["number"], transactionHash=q._tx(2)
        )
    activity.observe(next_head, later)
    out = activity.summary()
    assert out["blocks_scanned"] == out["blocks_with_related_swaps"] == 2
    assert out["related_transactions"] == out["related_swaps"] == 2
    assert out["same_tx_both_legs"] == out["two_hop_candidates"] == 0
