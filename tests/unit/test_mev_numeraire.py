"""Unit tests for integer numeraire valuation and cross-anchor candidate ranking."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from oasis_agent.fastpath.numeraire import (
    BASE_CHAIN_ID,
    DEFAULT_BASE_USDC_ADDRESS,
    DEFAULT_BASE_WETH_ADDRESS,
    NumerairePriceBook,
    NumeraireRate,
    NumeraireValuationError,
    audit_w3000_numeraire_inversions,
    derive_base_weth_usdc_price_book,
    rank_candidates_by_numeraire,
)
from oasis_agent.fastpath.pool_graph import CycleCandidate, CycleHop, PoolKind, PoolNode

_RETAINED_W3000_PROBE = Path(
    "/Users/metaverse/funspace/oasis-agent/reports/research/"
    "base-log-probe-w3000-20261129/summary.json"
)


def _make_book(
    eth_price_micro_usdc: int = 1_640_000_000, *, ts_ms: int = 1_000
) -> NumerairePriceBook:
    return NumerairePriceBook(
        (
            NumeraireRate(
                chain_id=BASE_CHAIN_ID,
                token=DEFAULT_BASE_WETH_ADDRESS,
                decimals=18,
                rate_numerator=eth_price_micro_usdc,
                rate_denominator=10**18,
                source="test_eth_oracle",
                block_number=100,
                timestamp_ms=ts_ms,
                max_staleness_ms=10_000,
            ),
            NumeraireRate(
                chain_id=BASE_CHAIN_ID,
                token=DEFAULT_BASE_USDC_ADDRESS,
                decimals=6,
                rate_numerator=1,
                rate_denominator=1,
                source="test_usdc_par",
                block_number=100,
                timestamp_ms=ts_ms,
                max_staleness_ms=10_000,
            ),
        )
    )


def _make_candidate(
    base_token: str,
    pool_ids: tuple[str, ...],
    *,
    amount_in: int,
    amount_out: int,
    gas_cost: int,
    l1_fee: int = 0,
) -> CycleCandidate:
    net = amount_out - amount_in - gas_cost - l1_fee
    hops = tuple(
        CycleHop(
            pool_id=pid,
            kind=PoolKind.V3,
            token_in=base_token,
            token_out=base_token,
            amount_in=amount_in,
            amount_out=amount_out,
        )
        for pid in pool_ids
    )
    return CycleCandidate(
        chain_id=BASE_CHAIN_ID,
        base_token=base_token,
        hops=hops,
        optimal_amount_in=amount_in,
        amount_out=amount_out,
        gas_cost_in_base=gas_cost,
        l1_fee_in_base=l1_fee,
        net_profit=net,
    )


def test_floor_profit_and_ceil_cost_rounding() -> None:
    book = _make_book(eth_price_micro_usdc=2_000_000_000)
    # 1 wei at $2,000/ETH is 2e-9 micro-USD: floor(pos)=0, floor(neg)=-1, ceil(cost)=1.
    assert (
        book.value_profit_usd_micros(BASE_CHAIN_ID, DEFAULT_BASE_WETH_ADDRESS, 1, as_of_ms=1_000)
        == 0
    )
    assert (
        book.value_profit_usd_micros(BASE_CHAIN_ID, DEFAULT_BASE_WETH_ADDRESS, -1, as_of_ms=1_000)
        == -1
    )
    assert (
        book.value_cost_usd_micros(BASE_CHAIN_ID, DEFAULT_BASE_WETH_ADDRESS, 0, as_of_ms=1_000) == 0
    )
    assert (
        book.value_cost_usd_micros(BASE_CHAIN_ID, DEFAULT_BASE_WETH_ADDRESS, 1, as_of_ms=1_000) == 1
    )
    # Exact boundary: 5e8 wei * 2e9 / 1e18 == 1 micro-USD exactly.
    assert (
        book.value_cost_usd_micros(
            BASE_CHAIN_ID, DEFAULT_BASE_WETH_ADDRESS, 500_000_000, as_of_ms=1_000
        )
        == 1
    )
    assert (
        book.value_profit_usd_micros(
            BASE_CHAIN_ID, DEFAULT_BASE_WETH_ADDRESS, 500_000_000, as_of_ms=1_000
        )
        == 1
    )


def test_exact_cross_multiplied_comparison_and_inversion() -> None:
    book = _make_book(eth_price_micro_usdc=1_640_110_580)
    # 1e9 wei (~1.64 micro-USD) vs 2 micro-USDC -> USDC is strictly larger despite smaller raw int.
    assert (
        book.compare_amounts(
            BASE_CHAIN_ID,
            DEFAULT_BASE_WETH_ADDRESS,
            1_000_000_000,
            DEFAULT_BASE_USDC_ADDRESS,
            2,
            as_of_ms=1_000,
        )
        == -1
    )
    # Sub-micro-USD precision: 1 wei > 0 micro-USDC even though floor(1 wei) == 0!
    assert (
        book.compare_amounts(
            BASE_CHAIN_ID,
            DEFAULT_BASE_WETH_ADDRESS,
            1,
            DEFAULT_BASE_USDC_ADDRESS,
            0,
            as_of_ms=1_000,
        )
        == 1
    )
    # Equal exact value.
    assert (
        book.compare_amounts(
            BASE_CHAIN_ID,
            DEFAULT_BASE_WETH_ADDRESS,
            10**18,
            DEFAULT_BASE_USDC_ADDRESS,
            1_640_110_580,
            as_of_ms=1_000,
        )
        == 0
    )

    weth_cand = _make_candidate(
        DEFAULT_BASE_WETH_ADDRESS,
        ("0xpoola", "0xpoolb"),
        amount_in=10**17,
        amount_out=10**17 + 100_000_000_000_000,  # ~0.164 USD
        gas_cost=5_000_000_000_000,
    )
    usdc_cand = _make_candidate(
        DEFAULT_BASE_USDC_ADDRESS,
        ("0xpoolc", "0xpoold"),
        amount_in=100_000_000,
        amount_out=100_500_000,  # 0.50 USD
        gas_cost=10_000,
    )
    ranked = rank_candidates_by_numeraire((weth_cand, usdc_cand), book, as_of_ms=1_500)
    assert [v.candidate.base_token for v in ranked] == [
        DEFAULT_BASE_USDC_ADDRESS,
        DEFAULT_BASE_WETH_ADDRESS,
    ]
    assert ranked[0].net_profit_usd_micros == 490_000
    assert ranked[1].net_profit_usd_micros < ranked[0].net_profit_usd_micros


def test_fail_closed_stale_future_missing_and_conflict() -> None:
    book = _make_book(ts_ms=1_000)
    with pytest.raises(NumeraireValuationError, match="missing"):
        book.get_rate(BASE_CHAIN_ID, "0xdeadbeef", as_of_ms=1_000)
    with pytest.raises(NumeraireValuationError, match="future"):
        book.get_rate(BASE_CHAIN_ID, DEFAULT_BASE_WETH_ADDRESS, as_of_ms=999)
    with pytest.raises(NumeraireValuationError, match="stale"):
        book.get_rate(BASE_CHAIN_ID, DEFAULT_BASE_WETH_ADDRESS, as_of_ms=11_001)
    # Exact staleness boundary is accepted.
    assert (
        book.get_rate(BASE_CHAIN_ID, DEFAULT_BASE_WETH_ADDRESS, as_of_ms=11_000).block_number == 100
    )

    conflicting = NumeraireRate(
        chain_id=BASE_CHAIN_ID,
        token=DEFAULT_BASE_WETH_ADDRESS,
        decimals=18,
        rate_numerator=9_999_000_000,
        rate_denominator=10**18,
        source="other",
        block_number=100,
        timestamp_ms=1_000,
        max_staleness_ms=10_000,
    )
    with pytest.raises(NumeraireValuationError, match="conflicting"):
        book.add_rate(conflicting)


def test_rejects_bool_float_and_negative_inputs() -> None:
    with pytest.raises(NumeraireValuationError):
        NumeraireRate(
            chain_id=True,  # type: ignore[arg-type]
            token=DEFAULT_BASE_WETH_ADDRESS,
            decimals=18,
            rate_numerator=100,
            rate_denominator=1,
            source="bad",
            block_number=1,
            timestamp_ms=1,
            max_staleness_ms=1,
        )
    with pytest.raises(NumeraireValuationError):
        NumeraireRate(
            chain_id=BASE_CHAIN_ID,
            token=DEFAULT_BASE_WETH_ADDRESS,
            decimals=18,
            rate_numerator=1.5,  # type: ignore[arg-type]
            rate_denominator=1,
            source="bad",
            block_number=1,
            timestamp_ms=1,
            max_staleness_ms=1,
        )
    book = _make_book()
    with pytest.raises(NumeraireValuationError):
        book.value_profit_usd_micros(BASE_CHAIN_ID, DEFAULT_BASE_WETH_ADDRESS, True, as_of_ms=1_000)  # type: ignore[arg-type]
    with pytest.raises(NumeraireValuationError):
        book.value_cost_usd_micros(BASE_CHAIN_ID, DEFAULT_BASE_WETH_ADDRESS, -5, as_of_ms=1_000)
    with pytest.raises(NumeraireValuationError):
        book.compare_amounts(
            BASE_CHAIN_ID,
            DEFAULT_BASE_WETH_ADDRESS,
            1.0,  # type: ignore[arg-type]
            DEFAULT_BASE_USDC_ADDRESS,
            1,
            as_of_ms=1_000,
        )


def test_derive_base_weth_usdc_price_book_median_and_order_independence() -> None:
    # V2 pool: 10 WETH vs 20,000 USDC -> 2,000_000_000 micro-USDC per WETH
    p_v2 = PoolNode(
        chain_id=BASE_CHAIN_ID,
        pool_id="0xv2",
        kind=PoolKind.V2,
        token0=DEFAULT_BASE_WETH_ADDRESS,
        token1=DEFAULT_BASE_USDC_ADDRESS,
        decimals0=18,
        decimals1=6,
        fee_pips=3000,
        reserve0=10 * 10**18,
        reserve1=20_000 * 10**6,
    )
    # Reversed V2 pool: 21,000 USDC vs 10 WETH -> 2,100_000_000
    p_v2_rev = PoolNode(
        chain_id=BASE_CHAIN_ID,
        pool_id="0xv2rev",
        kind=PoolKind.V2,
        token0=DEFAULT_BASE_USDC_ADDRESS,
        token1=DEFAULT_BASE_WETH_ADDRESS,
        decimals0=6,
        decimals1=18,
        fee_pips=3000,
        reserve0=21_000 * 10**6,
        reserve1=10 * 10**18,
    )
    # V3 pool with exact sqrtPriceX96 for price 2500e6 / 1e18 = 2.5e-9 -> sqrt = 5e-5 * 2^96
    sqrt_p = (5 * (1 << 96)) // 100_000
    p_v3 = PoolNode(
        chain_id=BASE_CHAIN_ID,
        pool_id="0xv3",
        kind=PoolKind.V3,
        token0=DEFAULT_BASE_WETH_ADDRESS,
        token1=DEFAULT_BASE_USDC_ADDRESS,
        decimals0=18,
        decimals1=6,
        fee_pips=500,
        sqrt_price_x96=sqrt_p,
    )
    # Median of [2.0e9, 2.1e9, 2.5e9] is 2.1e9!
    book = derive_base_weth_usdc_price_book(
        (p_v2, p_v2_rev, p_v3),
        block_number=555,
        timestamp_ms=10_000,
    )
    weth_rate = book.get_rate(BASE_CHAIN_ID, DEFAULT_BASE_WETH_ADDRESS, as_of_ms=10_000)
    assert weth_rate.rate_numerator == 2_100_000_000
    assert weth_rate.rate_denominator == 10**18
    assert (
        book.get_rate(BASE_CHAIN_ID, DEFAULT_BASE_USDC_ADDRESS, as_of_ms=10_000).rate_numerator == 1
    )

    with pytest.raises(NumeraireValuationError, match="no valid WETH/USDC pools"):
        derive_base_weth_usdc_price_book((), block_number=555, timestamp_ms=10_000)


def test_decimal_independence_metamorphic() -> None:
    # A 6-decimal token and an 18-decimal token worth the exact same USD should compare equal.
    book = NumerairePriceBook(
        (
            NumeraireRate(
                chain_id=BASE_CHAIN_ID,
                token="0xtoken6",
                decimals=6,
                rate_numerator=3_000_000,
                rate_denominator=10**6,
                source="meta",
                block_number=1,
                timestamp_ms=0,
                max_staleness_ms=100,
            ),
            NumeraireRate(
                chain_id=BASE_CHAIN_ID,
                token="0xtoken18",
                decimals=18,
                rate_numerator=3_000_000,
                rate_denominator=10**18,
                source="meta",
                block_number=1,
                timestamp_ms=0,
                max_staleness_ms=100,
            ),
        )
    )
    assert (
        book.compare_amounts(
            BASE_CHAIN_ID, "0xtoken6", 7 * 10**6, "0xtoken18", 7 * 10**18, as_of_ms=0
        )
        == 0
    )
    assert (
        book.value_profit_usd_micros(BASE_CHAIN_ID, "0xtoken6", 7 * 10**6, as_of_ms=0)
        == book.value_profit_usd_micros(BASE_CHAIN_ID, "0xtoken18", 7 * 10**18, as_of_ms=0)
        == 21_000_000
    )


def test_audit_w3000_numeraire_inversions_synthetic(tmp_path: Path) -> None:
    summary = {
        "probes": [
            {
                "height": 100,
                "stage": "H",
                "anchor": DEFAULT_BASE_WETH_ADDRESS,
                "eth_price_micro_usdc": "2000000000",
                "net_after_envelope": "100000000000000",
                "pools": ["0xa", "0xb"],
            }
        ],
        "positives": [
            {
                "height": 100,
                "anchor": "WETH",
                "net": "100000000000000",
                "pools": ["0xa", "0xb"],
                "scan": "bloom_complete",
            },
            {
                "height": 100,
                "anchor": "USDC",
                "net": "500000",
                "pools": ["0xc", "0xd"],
                "scan": "bloom_complete",
            },
        ],
    }
    path = tmp_path / "summary.json"
    path.write_text(json.dumps(summary), encoding="utf-8")
    audit = audit_w3000_numeraire_inversions(path)
    assert audit["multi_anchor_height_count"] == 1
    assert audit["winner_inversion_count"] == 1
    assert audit["total_pairwise_inversions"] == 1


@pytest.mark.skipif(
    not _RETAINED_W3000_PROBE.is_file(), reason="retained w3000 artifact unavailable"
)
def test_audit_w3000_numeraire_inversions_retained() -> None:
    audit = audit_w3000_numeraire_inversions(_RETAINED_W3000_PROBE)
    assert audit["positive_height_count"] == 36
    assert audit["multi_anchor_height_count"] == 8
    assert isinstance(audit["total_pairwise_inversions"], int)
