"""Explain rETH burn sizes retrospectively from verified child receipts.

Only EtherDeposited events before the TokensBurned log enter the estimate.
Log order cannot establish call order, the full balance or the funding source.
"""

import re
from collections import Counter
from collections.abc import Mapping
from typing import Any

from oasis_agent.fastpath.burn_competition import (
    ETHER_DEPOSITED_TOPIC0,
    RETH_TOKEN,
    TOKENS_BURNED_TOPIC0,
)
from oasis_agent.fastpath.cl_depth_quote import WAD
from oasis_agent.models.common import ZERO_ADDRESS, canonical_json
from scripts.collect_reth_burn_panel import decode_tokens_burned_log
from scripts.reth_forward_receipts import _quantity, _receipt_range
from scripts.reth_size_opportunities import _amount, burn_size_opportunities
from scripts.reth_swap_logs import _hash32, _raw_log_fields, _reth_deposit

_LIMIT = 1 << 256


def _receipt(row: Mapping[str, Any], entry: Mapping[str, Any]) -> tuple[dict[str, Any], int, int]:
    tx = row["tx_hash"]
    raw = entry.get("raw_receipt") if isinstance(entry, Mapping) else None
    if (
        not isinstance(raw, Mapping)
        or not isinstance(raw.get("logs"), list)
        or _hash32(raw.get("transactionHash"), "receipt hash") != tx
        or _quantity(raw, "blockNumber") != row["block_number"]
    ):
        raise ValueError("missing or conflicting burn receipt")
    deposits = []
    burns = []
    for pos, log in enumerate(raw["logs"]):
        address, topics, data, index = _raw_log_fields(log, pos)
        if address != RETH_TOKEN or not topics:
            continue
        if topics[0] == TOKENS_BURNED_TOPIC0:
            burns.append(decode_tokens_burned_log(log))
        elif topics[0] == ETHER_DEPOSITED_TOPIC0:
            deposit = _reth_deposit(address, topics, data)
            if deposit is None:
                raise ValueError("invalid rETH EtherDeposited event")
            deposits.append((index, *deposit))
    start, end = _receipt_range(raw, tx, row["tx_index"], burns)
    if not burns or sum(b["reth_wei"] for b in burns) != int(row["tx_reth_burned_wei"]):
        raise ValueError("receipt burns disagree with the transaction quantity")
    # _read_capture already tied each TokensBurned time to the child header.
    timestamp = burns[0]["time"]
    redeemed = sum(b["eth_wei"] for b in burns)
    deposited = sum(amount for _, amount, _ in deposits)
    if (
        not 0 < timestamp < 1 << 64
        or any(t != timestamp for _, _, t in deposits)
        or any(
            b["time"] != timestamp
            or not b["reth_wei"]
            or not b["eth_wei"]
            or b["burner"] == ZERO_ADDRESS
            for b in burns
        )
        or redeemed >= _LIMIT
        or deposited >= _LIMIT
    ):
        raise ValueError("invalid rETH amounts or inconsistent event times")
    result: dict[str, Any] = {
        "tx_hash": tx,
        "block_number": row["block_number"],
        "block_hash": burns[0]["block_hash"],
        "tx_index": row["tx_index"],
        "timestamp": timestamp,
        "tx_reth_burned_wei": row["tx_reth_burned_wei"],
        "redeemed_eth_wei": str(redeemed),
        "burn_events": len(burns),
        "parent_source": row["parent_source"],
        "parent_collateral_wei": row["parent_collateral_wei"],
        "parent_exchange_rate_wad": row["parent_exchange_rate_wad"],
        "status": "multiple_burns" if len(burns) != 1 else row["parent_status"],
        "burn_log_index": None,
        "deposits_before_burn_wei": None,
        "deposits_after_burn_wei": None,
        "deposit_log_indices_before_burn": None,
        "parent_floor_reth_wei": None,
        "funded_floor_reth_wei": None,
        "parent_floor_match": None,
        "funded_floor_match": None,
        "residual_eth_wei": None,
    }
    # _read_capture supplies these references to the original RPC bytes.
    if any(k in entry for k in ("evidence_id", "request_sha256", "response_sha256")):
        ident = entry.get("evidence_id")
        if type(ident) is not int or ident <= 0:
            raise ValueError("invalid burn receipt evidence id")
        result["receipt_evidence_id"] = ident
        for key in ("request_sha256", "response_sha256"):
            digest = entry.get(key)
            if type(digest) is not str or not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError("invalid burn receipt evidence digest")
            result["receipt_" + key] = digest
    if len(burns) == 1:
        slot = burns[0]["log_index"]
        before = sum(a for i, a, _ in deposits if i < slot)
        result.update(
            burn_log_index=slot,
            deposits_before_burn_wei=str(before),
            deposits_after_burn_wei=str(deposited - before),
            deposit_log_indices_before_burn=[i for i, _, _ in deposits if i < slot],
        )
        if result["status"] == "compared":
            collateral = int(row["parent_collateral_wei"])
            rate = int(row["parent_exchange_rate_wad"])
            funded = collateral + before
            quantity = funded * WAD // rate
            if funded >= _LIMIT or quantity >= _LIMIT:
                raise ValueError("funded quantity exceeds uint256")
            result.update(
                parent_floor_reth_wei=row["parent_floor"]["nearest_reth_wei"],
                funded_floor_reth_wei=str(quantity),
                parent_floor_match=row["parent_floor"]["exact"],
                funded_floor_match=quantity == burns[0]["reth_wei"],
                residual_eth_wei=str(redeemed - funded),
            )
    return result, start, end


def burn_funding_diagnostic(
    sizes: Mapping[str, Any], receipts: Mapping[str, Mapping[str, Any]]
) -> dict[str, Any]:
    """Compare the parent floor with the same floor including child transaction deposits.

    The caller supplies a single verified window's burn_size_opportunities
    output and its complete burn receipt mapping from _read_capture.
    """
    if (
        not isinstance(sizes, Mapping)
        or not isinstance(sizes.get("published_sizes_wei"), list)
        or not isinstance(sizes.get("comparisons"), list)
        or not isinstance(receipts, Mapping)
    ):
        raise ValueError("invalid burn sizing or receipt inputs")
    levels = tuple(_amount(s) for s in sizes["published_sizes_wei"])
    # Recompute ordering, unique transactions, aggregate counts and parent eligibility.
    checked = burn_size_opportunities(sizes["comparisons"], levels)
    if canonical_json(checked) != canonical_json(sizes):
        raise ValueError("inconsistent burn sizing projection")
    rows = checked["comparisons"]
    if receipts.keys() != {r["tx_hash"] for r in rows}:
        raise ValueError("burn receipts differ from sizing transactions")
    comparisons = []
    evidence_ids: set[int] = set()
    exclusions: Counter[str] = Counter()
    parent_hits = funded_hits = compared = 0
    previous = None
    last = -1
    for row in rows:
        item, start, end = _receipt(row, receipts[row["tx_hash"]])
        if "receipt_evidence_id" in item:
            if item["receipt_evidence_id"] in evidence_ids:
                raise ValueError("reused burn receipt evidence id")
            evidence_ids.add(item["receipt_evidence_id"])
        if previous is not None:
            if item["block_number"] == previous["block_number"]:
                if (
                    item["block_hash"] != previous["block_hash"]
                    or item["timestamp"] != previous["timestamp"]
                    or start <= last
                    or (item["tx_index"] == previous["tx_index"] + 1 and start != last + 1)
                ):
                    raise ValueError("conflicting block receipts")
            elif item["timestamp"] <= previous["timestamp"]:
                raise ValueError("non-increasing burn block times")
        previous, last = item, end
        if item["status"] == "compared":
            compared += 1
            parent_hits += item["parent_floor_match"]
            funded_hits += item["funded_floor_match"]
        else:
            exclusions[item["status"]] += 1
        comparisons.append(item)
    return {
        "scope": "retrospective_same_receipt_burn_funding",
        "post_burn_explanation_only": True,
        "residual_definition": "redeemed_eth_minus_parent_collateral_minus_pre_burn_deposits",
        "other_flows_reconciled": False,
        "counts_toward_threshold": False,
        "counts_toward_direct_5bps_gate": False,
        "transactions": len(rows),
        "compared_transactions": compared,
        "parent_floor_matches": parent_hits,
        "funded_floor_matches": funded_hits,
        "exclusions": dict(exclusions),
        "comparisons": comparisons,
    }
