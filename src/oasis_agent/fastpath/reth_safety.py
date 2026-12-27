"""Strict, bounded projection of admitted rETH shadow results for the read-only console."""

import re
from typing import Any, cast

from oasis_agent.fastpath.reth_recovery import SAFETY_V2, Recovery, checked_amount
from oasis_agent.fastpath.shadow_guard import GuardState, GuardStatus
from oasis_agent.models.common import canonical_json, sha256_hex

RECENT_LIMIT = 12
SOFT_FAULTS = frozenset(
    {
        "basis_stress_exceeded",
        "rebalance_profit_below_minimum",
        "coverage_gap",
        "stale_head",
        "post_state_only",
        "collateral_depleted",
        "missing_liquidity",
        "spread_closed",
        "dust_sentinel_breach",
        "no_positive_ev",
        "probe_unprofitable",
        "pricing_block_unknown",
        "insufficient_collateral",
        "insufficient_dex_depth",
        "insufficient_gas_reserve",
        "inventory_cap_exceeded",
        "inventory_profit_below_minimum",
        "inventory_bribe_share_exceeded",
        "redemption_mismatch",
        "unrebalanced_fill_limit",
    }
)
HARD_FAULTS = frozenset(
    {
        "burn_order_mismatch",
        "decision_mismatch",
        "duplicate_burn",
        "fill_mismatch",
        "invalid_input",
        "ledger_mismatch",
        "pricing_block_mismatch",
        "quote_mismatch",
        "rebalance_mismatch",
        "snapshot_mismatch",
        "unexplained_residual",
        "reserve_mismatch",
        "opening_ledger_mismatch",
        "kernel_disagreement",
        "chain_discontinuity",
        "observation_failure",
        "replayed_evidence",
        "reorg_detected",
        "stale_or_conflicting_head",
        "invalid_chain",
        "invalid_observation",
    }
)
TRADE_AMOUNTS = (
    "reth_burned_wei",
    "eth_received_wei",
    "replacement_cost_wei",
    "gas_cost_wei",
    "bribe_wei",
    "replacement_profit_wei",
    "inventory_basis_delta_wei",
    "net_profit_wei",
)
_POSITION = (
    "inventory_reth_wei",
    "inventory_eth_wei",
    "mark_wei",
    "collateral_eth_wei",
    "next_burn_reserve_wei",
    "dust_wei",
)
_SNAPSHOT = (
    "last_block",
    "last_timestamp",
    "block_hash",
    "pricing_block",
    "unrebalanced_fills",
    "max_unrebalanced_fills",
)
_CONTRIBUTIONS = ("inventory_mtm_wei", "rebalance_net_wei", "trade_net_wei")
_AMOUNTS = (*_POSITION, *_CONTRIBUTIONS, "net_profit_wei", "last_net_profit_wei")
_FLAGS = {
    "schema": "reth_burn_safety_v1",
    "source": "virtual_shadow",
    "execution_eligible": False,
    "release_permitted": False,
}


def seal_reth_report(body: dict[str, object]) -> dict[str, object]:
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def empty_reth_report() -> dict[str, object]:
    """No observations yet. Unknown amounts stay null, including cumulative P&L."""
    return seal_reth_report(
        {
            **_FLAGS,
            **GuardState().to_dict(),
            "blocks": 0,
            **dict.fromkeys(_SNAPSHOT),
            "trade_count": 0,
            "blocked_blocks": 0,
            "recent_trades": [],
            "journal_sha256": None,
            **dict.fromkeys(_AMOUNTS),
        }
    )


def _counter(raw: object) -> int:
    if type(raw) is not int or not 0 <= raw < 2**53:
        raise ValueError("invalid rETH counter")
    return raw


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError("inconsistent rETH safety report")


def checked_trade_total(rows: object, count: int, last_block: int) -> int:
    if not isinstance(rows, list) or len(rows) != count:
        raise ValueError("invalid rETH trade window")
    previous = (-1, -1)
    tx_blocks: dict[str, int] = {}
    total = 0
    for row in rows:
        if not isinstance(row, dict) or set(row) != {
            "block_number",
            "tx_hash",
            "log_index",
            *TRADE_AMOUNTS,
        }:
            raise ValueError("invalid rETH trade")
        block, index = _counter(row["block_number"]), _counter(row["log_index"])
        tx = row["tx_hash"]
        _require(isinstance(tx, str) and re.fullmatch("0x[0-9a-f]{64}", tx) is not None)
        _require(
            previous < (block, index)
            and block <= last_block
            and tx_blocks.setdefault(tx, block) == block
        )
        previous = (block, index)
        burned, received, cost, gas, bribe, profit, basis, net = (
            checked_amount(row[key], signed=key in TRADE_AMOUNTS[5:]) for key in TRADE_AMOUNTS
        )
        _require(burned > 0 and cost > 0 and profit == received - cost - gas - bribe)
        _require(profit >= 0 and net == profit + basis)
        total += net
    return total


def validated_reth_summary(report: object) -> dict[str, object]:
    """Check types, authority, counters, guard semantics and both P&L identities."""
    flags = _FLAGS.copy()
    keys = set(empty_reth_report())
    if isinstance(report, dict) and report.get("schema") == SAFETY_V2:
        flags["schema"] = SAFETY_V2
        keys.add("recovery")
    if not isinstance(report, dict) or set(report) != keys:
        raise ValueError("invalid rETH safety schema")
    body: dict[str, Any] = report.copy()
    digest = body.pop("report_sha256")
    _require(all(body[k] is v if type(v) is bool else body[k] == v for k, v in flags.items()))
    _require(isinstance(body["reasons"], list))
    state = GuardState(
        cast(GuardStatus, body["status"]), tuple(body["reasons"]), body["healthy_streak"]
    )
    _require(_counter(body["recovery_required"]) == state.to_dict()["recovery_required"])
    if state.status in ("halted", "recovering"):
        _require(set(state.reasons) <= SOFT_FAULTS)
    if state.status == "locked":
        _require(bool(set(state.reasons) & HARD_FAULTS))
        _require(set(state.reasons) <= SOFT_FAULTS | HARD_FAULTS)
    blocks, blocked, count = (
        _counter(body[key]) for key in ("blocks", "blocked_blocks", "trade_count")
    )
    _require(blocked <= blocks and (not count or blocks > blocked))
    head = body["journal_sha256"]
    if blocks or not state.allows_shadow or head is not None:
        _require(isinstance(head, str) and re.fullmatch("[0-9a-f]{64}", head) is not None)
    if not blocks:
        _require(all(body[k] is None for k in _SNAPSHOT))
        _require(all(body[k] is None for k in _AMOUNTS) and body["recent_trades"] == [])
        _require(state.status in ("active", "locked", "stopped"))
    else:
        last = _counter(body["last_block"])
        _require(_counter(body["last_timestamp"]) > 0 and last >= blocks - 1)
        _require(
            isinstance(body["block_hash"], str)
            and re.fullmatch("0x[0-9a-f]{64}", body["block_hash"]) is not None
        )
        _require(_counter(body["pricing_block"]) in (last, last - 1))
        _require(body["pricing_block"] != last or not state.allows_shadow)
        _require(_counter(body["max_unrebalanced_fills"]) > 0)
        _require(
            _counter(body["unrebalanced_fills"]) <= body["max_unrebalanced_fills"]
            or not state.allows_shadow
        )
        _require(blocked >= state.healthy_streak)
        _require(state.status not in ("halted", "recovering") or blocked > state.healthy_streak)
        amounts = {k: checked_amount(body[k], signed=k not in _POSITION) for k in _AMOUNTS}
        _require(amounts["mark_wei"] > 0)
        if state.allows_shadow:
            _require(amounts["collateral_eth_wei"] * 10**18 >= amounts["mark_wei"])
            _require(
                min(amounts["inventory_reth_wei"], amounts["inventory_eth_wei"])
                >= amounts["dust_wei"]
            )
        _require(sum(amounts[k] for k in _CONTRIBUTIONS) == amounts["net_profit_wei"])
        if blocks == 1:
            _require(amounts["last_net_profit_wei"] == amounts["net_profit_wei"])
            _require(amounts["inventory_mtm_wei"] == 0)
        trade_total = checked_trade_total(body["recent_trades"], min(count, RECENT_LIMIT), last)
        if count <= RECENT_LIMIT:
            _require(amounts["trade_net_wei"] == trade_total)
    if "recovery" in body:
        recovery = Recovery.read(body["recovery"])
        recovery.check(state, blocks, blocked)
        if blocks:
            last_traded = bool(count and body["recent_trades"][-1]["block_number"] == last)
            if state.status not in ("locked", "stopped"):
                _require(
                    last_traded
                    == (recovery.action == "admitted" and recovery.evidence == "inventory")
                )
            if recovery.probe.status == "verified":
                _require(body["pricing_block"] == last - 1)
                _require(
                    (recovery.probe.size or 0) * amounts["mark_wei"]
                    <= amounts["collateral_eth_wei"] * 10**18
                )
                if recovery.action != "admitted":
                    _require(
                        (recovery.probe.size or 0) + amounts["dust_wei"]
                        <= amounts["inventory_reth_wei"]
                    )
                    _require(body["unrebalanced_fills"] < body["max_unrebalanced_fills"])
    else:
        _require("probe_unprofitable" not in state.reasons)
    _require(sha256_hex(canonical_json(body)) == digest)
    return dict(report)
