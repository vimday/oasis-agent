"""Isolate WETH -> wstETH -> rETH burn paths in already verified L1 receipts.

These are retrospective event matches. No transaction trace, native balance
reconciliation, preissued price, or assessment of profitability is implied.
"""

import re
from collections import Counter
from collections.abc import Mapping
from typing import Any

from eth_hash.auto import keccak

from oasis_agent.fastpath.burn_competition import RETH_TOKEN, WETH
from oasis_agent.fastpath.cl_depth_quote import (
    UNISWAP_MAX_TICK,
    UNISWAP_MIN_TICK,
    UNIV4_MAX_PROTOCOL_FEE,
    calculate_univ4_swap_fee,
)
from oasis_agent.fastpath.reth_direct_quotes import _v4_price_matches_tick
from oasis_agent.fastpath.reth_wsteth_hop import (
    ERC20_TRANSFER_TOPIC0,
    UNIV4_POOL_MANAGER,
    UNIV4_WSTETH_RETH_POOL_ID,
    WSTETH_TOKEN,
    ZERO_ADDRESS,
)
from oasis_agent.fastpath.reth_wsteth_quoter import (
    UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
    UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
)
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick
from scripts.collect_reth_burn_panel import decode_tokens_burned_log
from scripts.reconstruct_reth_burn_executable_quotes import decode_univ3_swap_log
from scripts.reth_forward_receipts import _receipt_range
from scripts.reth_natural_receipts import _swap
from scripts.reth_swap_logs import _address, _hash32, _raw_log_fields, _reth_deposit, _topic_address

# Mainnet Uniswap v3 factory, token0=wstETH, token1=WETH, fee=100 pips.
V3_POOL = "0x109830a1aaad605bbf02a9dfa7b0b92ec2fb7daa"
_DEPOSIT = "0x" + keccak(b"Deposit(address,uint256)").hex()
_STEPS = (
    "wsteth_transfer",
    "weth_deposit",
    "weth_payment",
    "v3_swap",
    "v4_swap",
    "reth_delivery",
    "reth_burn_transfer",
    "tokens_burned",
)
_MAX_FEE = calculate_univ4_swap_fee(
    UNIV4_WSTETH_RETH_PRIMARY_LP_FEE, UNIV4_MAX_PROTOCOL_FEE, zero_for_one=True
)


class _Excluded(ValueError):
    """A fixed reason for excluding one receipt from this narrow event pattern."""


def _movement(
    log: Mapping[str, Any], asset: str, parties: tuple[str, ...], amount: int, step: str
) -> None:
    address, topics, data, _ = _raw_log_fields(log, 0)
    signature = _DEPOSIT if len(parties) == 1 else ERC20_TRANSFER_TOPIC0
    if (
        address != asset
        or not topics
        or topics[0] != signature
        or tuple(_topic_address(t, step) for t in topics[1:]) != parties
        or len(data) != 32
        or int.from_bytes(data, "big") != amount
    ):
        raise _Excluded(step + "_mismatch")


def _match(tx: str, raw: Mapping[str, Any]) -> dict[str, Any]:
    logs = raw["logs"]
    if not isinstance(logs, list) or len(logs) < len(_STEPS):
        raise _Excluded("missing_route_events")
    if _hash32(raw["transactionHash"], "receipt") != tx:
        raise _Excluded("receipt_identity")
    burn = decode_tokens_burned_log(logs[-1])
    _receipt_range(raw, tx, burn["tx_index"], [burn])
    caller = burn["burner"]
    if (
        _address(raw["to"], "receipt.to") != caller
        or caller in {ZERO_ADDRESS, V3_POOL, UNIV4_POOL_MANAGER, RETH_TOKEN, WSTETH_TOKEN, WETH}
        or min(burn["time"], burn["eth_wei"], burn["reth_wei"]) <= 0
    ):
        raise _Excluded("burn_identity_or_amount")

    # rETH may first receive EtherDeposited events. No other events may precede,
    # interrupt or follow the complete eight-event settlement sequence.
    start = len(logs) - len(_STEPS)
    for i, log in enumerate(logs[:start]):
        address, topics, data, _ = _raw_log_fields(log, i)
        deposit = _reth_deposit(address, topics, data)
        if deposit is None or not deposit[0] or deposit[1] != burn["time"]:
            raise _Excluded("unexpected_additional_events")

    # V3 pays token0 to the manager before requesting WETH in the caller's callback.
    path = logs[start:]
    v3 = decode_univ3_swap_log(path[3], start + 3)
    if (
        v3 is None
        or v3["pool_address"] != V3_POOL
        or v3["sender"] != caller
        or v3["recipient"] != UNIV4_POOL_MANAGER
        or not v3["amount0"] < 0 < v3["amount1"]
        or not v3["liquidity"]
        or not UNISWAP_MIN_TICK <= v3["tick"] < UNISWAP_MAX_TICK
        or not sqrt_price_at_tick(v3["tick"])
        <= v3["sqrt_price_x96"]
        < sqrt_price_at_tick(v3["tick"] + 1)
    ):
        raise _Excluded("v3_swap_mismatch")
    weth, intermediate = v3["amount1"], -v3["amount0"]
    v4 = _swap(path[4], start + 4)
    if (
        v4 is None
        or "amount0" not in v4
        or v4["pool_id"] != UNIV4_WSTETH_RETH_POOL_ID
        or v4["sender"] != caller
        or v4["amount0"] != -intermediate
        or v4["amount1"] != burn["reth_wei"]
        or not v4["liquidity"]
        or not UNIV4_WSTETH_RETH_PRIMARY_LP_FEE <= v4["fee_pips"] <= _MAX_FEE
        or not _v4_price_matches_tick(
            v4["sqrt_price_x96"], v4["tick"], UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING
        )
    ):
        raise _Excluded("v4_swap_mismatch")
    reth = v4["amount1"]
    _movement(path[0], WSTETH_TOKEN, (V3_POOL, UNIV4_POOL_MANAGER), intermediate, _STEPS[0])
    _movement(path[1], WETH, (caller,), weth, _STEPS[1])
    _movement(path[2], WETH, (caller, V3_POOL), weth, _STEPS[2])
    _movement(path[5], RETH_TOKEN, (UNIV4_POOL_MANAGER, caller), reth, _STEPS[5])
    _movement(path[6], RETH_TOKEN, (caller, ZERO_ADDRESS), reth, _STEPS[6])
    return {
        "block_number": burn["block_number"],
        "block_hash": burn["block_hash"],
        "tx_index": burn["tx_index"],
        "log_indices": {
            key: int(log["logIndex"], 16) for key, log in zip(_STEPS, path, strict=True)
        },
        "v3_pool_address": V3_POOL,
        "v4_pool_id": v4["pool_id"],
        "v4_swap_fee_pips": v4["fee_pips"],
        "ether_deposited_events": start,
        "weth_paid_wei": str(weth),
        "wsteth_transferred_wei": str(intermediate),
        "reth_received_wei": str(reth),
        "reth_burned_wei": str(burn["reth_wei"]),
        "eth_redeemed_wei": str(burn["eth_wei"]),
    }


def wsteth_burn_routes(receipts: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Consume only receipt entries already bound to raw bytes by the forward reader."""
    comparisons = []
    ids = Counter(e["evidence_id"] for e in receipts.values() if type(e.get("evidence_id")) is int)
    for tx, entry in receipts.items():
        row = {"tx_hash": tx, "status": "excluded", "counts_toward_threshold": False}
        try:
            ident = entry["evidence_id"]
            if type(ident) is not int or ident <= 0 or ids[ident] != 1:
                raise _Excluded("invalid_evidence_id")
            row["evidence_id"] = ident
            for key in ("request_sha256", "response_sha256"):
                if not re.fullmatch("[0-9a-f]{64}", entry[key]):
                    raise _Excluded("invalid_evidence_hash")
                row[key] = entry[key]
            details = _match(tx, entry["raw_receipt"])
        except _Excluded as exc:
            row["reason"] = str(exc)
        except LookupError, ValueError, TypeError, AttributeError:
            row["reason"] = "invalid_receipt_or_event"
        else:
            row.update(details, status="matched", reason=None)
        comparisons.append(row)
    return {
        "schema": "oasis.reth-wsteth-burn-routes.v1",
        "scope": "receipt_only_weth_wsteth_reth_burn",
        "transactions": len(comparisons),
        "matched_routes": sum(r["status"] == "matched" for r in comparisons),
        "comparisons": comparisons,
        "requests_used": 0,
        "counts_toward_direct_pool_swaps": False,
        "counts_toward_5bps_gate": False,
        "acceptance_evaluated": False,
        "promotion_evaluated": False,
        "execution_eligible": False,
        "release_permitted": False,
    }
