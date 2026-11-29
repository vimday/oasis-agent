"""Offline: how competing Base executors bid against each other in retained child blocks.

Reads only retained ``inspect_base_child_fills.py`` outputs (summary plus the original
``eth_getBlockReceipts`` responses) and makes no request. For each probed child block it takes the
first profitable fill above a 3,000,000 wei-per-gas priority floor as the winner, the next reverted
transaction to the same executor set as the runner-up, and reports their priority-fee ratio and
position gap. It also reports each winner's priority fee as a share of its anchor gross, whether
one sender sent more than one transaction to these targets in the same block, and the full cost
of every reverted transaction. The priority share is reported only for fills grossing at most
1 USD. Receipt block hashes are checked against the retained child hash.
"""

import argparse
import json
import statistics
from collections import Counter
from pathlib import Path

from oasis_agent.models.common import canonical_json, sha256_hex

USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
ARB_PRIORITY_FLOOR = 3_000_000  # wei per gas; excludes flat low-tip flow such as 2.5 Mwei bots
# Fills grossing over 1 USD in the anchor are large flow with near-zero tips, not contested arbs.
SMALL_GROSS_MICRO_USDC = 1_000_000


def gross_micro_usdc(row: dict, fill: dict) -> int:
    amount = int(fill["anchor_net_into_target_or_sender"])
    if row["anchor"] == USDC:
        return amount
    return amount * int(row["eth_price_micro_usdc"]) // 10**18


def wei_to_micro_usdc(row: dict, wei: int) -> int:
    return wei * int(row["eth_price_micro_usdc"]) // 10**18


def load(run: Path) -> list[tuple[dict, list[dict]]]:
    summary = json.loads((run / "summary.json").read_bytes())
    responses = sorted(run.glob("fills-*.response"))
    if len(responses) != len(summary["rows"]):
        raise RuntimeError(f"{run}: response count does not match rows")
    out = []
    for row, path in zip(summary["rows"], responses, strict=True):
        receipts = json.loads(path.read_bytes())["result"]
        if any(r["blockHash"] != row["child_hash"] for r in receipts):
            raise RuntimeError(f"{path}: receipt block hash differs from retained child hash")
        out.append((row, receipts))
    return out


def analyze(blocks: list[tuple[dict, list[dict]]]) -> dict[str, object]:
    targets = {
        t["to"] for row, _ in blocks for t in row["touched"] + row["reverted_to_same_targets"]
    }
    pairs, shares, losers = [], [], []
    winner_first = repeat_sender_blocks = 0
    for row, receipts in blocks:
        base_fee = int(row["child_base_fee"])
        fills = {t["hash"]: t for t in row["touched"]}
        txs = sorted(
            (int(r["transactionIndex"], 16), int(r["effectiveGasPrice"], 16) - base_fee, r)
            for r in receipts
            if r["to"] in targets
        )
        if any(n > 1 for n in Counter(r["from"] for _, _, r in txs).values()):
            repeat_sender_blocks += 1
        for _, _, r in txs:
            if r["status"] == "0x0":
                wei = int(r["gasUsed"], 16) * int(r["effectiveGasPrice"], 16) + int(r["l1Fee"], 16)
                losers.append(
                    {"gas": int(r["gasUsed"], 16), "micro_usdc": wei_to_micro_usdc(row, wei)}
                )
        winners = [
            (i, p, r)
            for i, p, r in txs
            if r["status"] == "0x1"
            and r["transactionHash"] in fills
            and int(fills[r["transactionHash"]]["anchor_net_into_target_or_sender"]) > 0
            and p > ARB_PRIORITY_FLOOR
        ]
        if not winners:
            continue
        index, priority, receipt = winners[0]
        fill = fills[receipt["transactionHash"]]
        gross = gross_micro_usdc(row, fill)
        priority_micro = int(fill["priority_fee_wei"]) * int(row["eth_price_micro_usdc"]) / 10**18
        shares.append((gross, priority_micro / gross))
        winner_first += index == txs[0][0]
        runner = next(((j, q) for j, q, r in txs if j > index and r["status"] == "0x0"), None)
        if runner:
            pairs.append(
                {
                    "height": row["height"],
                    "winner_priority": priority,
                    "runner_priority": runner[1],
                    "ratio": runner[1] / priority,
                    "position_gap": runner[0] - index,
                }
            )
    ratios = [p["ratio"] for p in pairs]
    small = [x for g, x in shares if g <= SMALL_GROSS_MICRO_USDC]
    costs = sorted(x["micro_usdc"] for x in losers)
    return {
        "blocks": len(blocks),
        "targets": len(targets),
        "winners": len(shares),
        "winner_first_among_targets": winner_first,
        "winners_small_gross": len(small),
        "priority_share_of_small_gross": {
            "median": round(statistics.median(small), 3),
            "min": round(min(small), 3),
            "max": round(max(small), 3),
        },
        "runner_ups": len(pairs),
        "runner_ratio": {
            "median": round(statistics.median(ratios), 3),
            "min": round(min(ratios), 3),
            "max": round(max(ratios), 3),
        },
        "runner_adjacent": sum(p["position_gap"] == 1 for p in pairs),
        "repeat_sender_blocks": repeat_sender_blocks,
        "reverted": {
            "count": len(losers),
            "gas_median": statistics.median(x["gas"] for x in losers),
            "micro_usdc_median": statistics.median(costs),
            "micro_usdc_p90": costs[int(len(costs) * 0.9)],
            "micro_usdc_max": costs[-1],
            "micro_usdc_sum": sum(costs),
        },
        "pairs": pairs,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("runs", type=Path, nargs="+")
    args = parser.parse_args()
    blocks = [b for run in args.runs for b in load(run)]
    result = analyze(blocks)
    result["schema"] = "oasis.base-bid-ladders.v1"
    result["inputs"] = [
        {"run": str(r), "summary_sha256": sha256_hex((r / "summary.json").read_bytes())}
        for r in args.runs
    ]
    result["source_sha256"] = sha256_hex(Path(__file__).read_bytes())
    result["requests"] = 0
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_bytes(canonical_json(result))
    print(json.dumps({k: v for k, v in result.items() if k != "pairs"}, indent=1))


if __name__ == "__main__":
    main()
