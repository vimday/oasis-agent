"""Deterministic receipt and block sampling for rETH burn research."""

from collections.abc import Sequence

from oasis_agent.fastpath.burn_competition import BurnPanel


def _spread[T](items: Sequence[T], k: int) -> list[T]:
    n = len(items)
    if k <= 0 or n == 0:
        return []
    if k >= n:
        return list(items)
    if k == 1:
        return [items[(n - 1) // 2]]
    return [items[i * (n - 1) // (k - 1)] for i in range(k)]


def select_blocks(panel: BurnPanel, max_blocks: int) -> list[int]:
    """Deterministic stratified sample of unique burn blocks, ascending.

    All blocks holding a sampled receipt come first (evenly spread if they alone exceed the cap);
    the remaining quota is split evenly between tracked-burner blocks and all other burn blocks,
    each spread evenly by block number, with any shortfall in one stratum refilled by the other.
    """
    if type(max_blocks) is not int or max_blocks < 0:
        raise ValueError("max_blocks must be a non-negative integer")
    receipt_txs = {receipt.tx_hash for receipt in panel.receipts}
    all_blocks = {burn.block_number for burn in panel.burns}
    receipt_blocks = sorted({b.block_number for b in panel.burns if b.tx_hash in receipt_txs})
    if len(receipt_blocks) >= max_blocks:
        return sorted(_spread(receipt_blocks, max_blocks))
    chosen = set(receipt_blocks)
    remaining = max_blocks - len(chosen)
    tracked_all = {b.block_number for b in panel.burns if b.burner == panel.tracked_burner}
    tracked = sorted(tracked_all - chosen)
    rest = sorted(all_blocks - tracked_all - chosen)
    k_tracked = min(len(tracked), (remaining + 1) // 2)
    k_rest = min(len(rest), remaining - k_tracked)
    k_tracked = min(len(tracked), remaining - k_rest)
    chosen.update(_spread(tracked, k_tracked))
    chosen.update(_spread(rest, k_rest))
    return sorted(chosen)
