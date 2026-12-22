"""Exact integer numeraire valuation and cross-anchor ranking for fastpath candidates."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import cmp_to_key
from pathlib import Path
from typing import Final

from .bridge import require_int
from .pool_graph import CycleCandidate, PoolKind, PoolNode

BASE_CHAIN_ID: Final[int] = 8453
DEFAULT_BASE_WETH_ADDRESS: Final[str] = "0x4200000000000000000000000000000000000006"
DEFAULT_BASE_USDC_ADDRESS: Final[str] = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
USD_MICROS_DECIMALS: Final[int] = 6
DEFAULT_USD_QUOTE_CURRENCY: Final[str] = "USD_MICROS"
DEFAULT_MAX_STALENESS_MS: Final[int] = 1_800_000
_Q192: Final[int] = 1 << 192
_MAX_TOKEN_DECIMALS: Final[int] = 36


class NumeraireValuationError(ValueError):
    """Raised when numeraire pricing, staleness, or valuation checks fail closed."""


def _require_true_int(
    value: object,
    name: str,
    *,
    non_negative: bool = False,
    positive: bool = False,
) -> int:
    try:
        checked = require_int(value, name, non_negative=non_negative)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise NumeraireValuationError(str(exc)) from exc
    if positive and checked <= 0:
        raise NumeraireValuationError(f"{name} must be positive")
    return checked


def _normalize_token(token: object, name: str = "token") -> str:
    if not isinstance(token, str):
        raise NumeraireValuationError(f"{name} must be a non-empty string")
    normalized = token.strip().lower()
    if not normalized:
        raise NumeraireValuationError(f"{name} must be a non-empty string")
    return normalized


def _normalize_non_empty(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise NumeraireValuationError(f"{name} must be a non-empty string")
    stripped = value.strip()
    if not stripped:
        raise NumeraireValuationError(f"{name} must be a non-empty string")
    return stripped


def _parse_base10_int(value: object, name: str) -> int:
    if isinstance(value, bool):
        raise NumeraireValuationError(f"{name} must be an integer or base-10 string")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise NumeraireValuationError(f"{name} must be a non-empty base-10 integer string")
        try:
            return int(stripped, 10)
        except ValueError as exc:
            raise NumeraireValuationError(
                f"{name} must be a valid base-10 integer string: {value!r}"
            ) from exc
    raise NumeraireValuationError(f"{name} must be an integer or base-10 string")


def _integer_median(values: Sequence[int]) -> int:
    if not values:
        raise NumeraireValuationError("cannot compute median of empty sequence")
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) // 2


@dataclass(frozen=True, slots=True)
class NumeraireRate:
    """Exact rational rate mapping one raw base unit of `token` to `quote_currency`."""

    chain_id: int
    token: str
    decimals: int
    rate_numerator: int
    rate_denominator: int
    source: str
    block_number: int
    timestamp_ms: int
    max_staleness_ms: int
    quote_currency: str = DEFAULT_USD_QUOTE_CURRENCY

    def __post_init__(self) -> None:
        chain_id = _require_true_int(self.chain_id, "chain_id", positive=True)
        token = _normalize_token(self.token, "token")
        decimals = _require_true_int(self.decimals, "decimals", non_negative=True)
        if decimals > _MAX_TOKEN_DECIMALS:
            raise NumeraireValuationError(f"decimals must be in 0..{_MAX_TOKEN_DECIMALS}")
        quote_currency = _normalize_non_empty(self.quote_currency, "quote_currency")
        num = _require_true_int(self.rate_numerator, "rate_numerator", positive=True)
        den = _require_true_int(self.rate_denominator, "rate_denominator", positive=True)
        source = _normalize_non_empty(self.source, "source")
        block_number = _require_true_int(self.block_number, "block_number", non_negative=True)
        timestamp_ms = _require_true_int(self.timestamp_ms, "timestamp_ms", non_negative=True)
        max_staleness_ms = _require_true_int(
            self.max_staleness_ms, "max_staleness_ms", non_negative=True
        )
        object.__setattr__(self, "chain_id", chain_id)
        object.__setattr__(self, "token", token)
        object.__setattr__(self, "decimals", decimals)
        object.__setattr__(self, "quote_currency", quote_currency)
        object.__setattr__(self, "rate_numerator", num)
        object.__setattr__(self, "rate_denominator", den)
        object.__setattr__(self, "source", source)
        object.__setattr__(self, "block_number", block_number)
        object.__setattr__(self, "timestamp_ms", timestamp_ms)
        object.__setattr__(self, "max_staleness_ms", max_staleness_ms)


class NumerairePriceBook:
    """Fail-closed registry of exact rational numeraire rates keyed by (chain_id, token)."""

    def __init__(self, rates: Sequence[NumeraireRate] = ()) -> None:
        self._rates: dict[tuple[int, str], NumeraireRate] = {}
        for rate in rates:
            self.add_rate(rate)

    def add_rate(self, rate: NumeraireRate) -> None:
        if not isinstance(rate, NumeraireRate):
            raise NumeraireValuationError("rate must be a NumeraireRate")
        key = (rate.chain_id, rate.token)
        existing = self._rates.get(key)
        if existing is not None and existing != rate:
            raise NumeraireValuationError(
                f"conflicting rate for chain_id={rate.chain_id} token={rate.token}"
            )
        self._rates[key] = rate

    def __len__(self) -> int:
        return len(self._rates)

    def rates(self) -> tuple[NumeraireRate, ...]:
        return tuple(self._rates[key] for key in sorted(self._rates))

    def get_rate(self, chain_id: int, token: str, *, as_of_ms: int) -> NumeraireRate:
        checked_chain = _require_true_int(chain_id, "chain_id", positive=True)
        normalized_token = _normalize_token(token, "token")
        checked_as_of = _require_true_int(as_of_ms, "as_of_ms", non_negative=True)
        rate = self._rates.get((checked_chain, normalized_token))
        if rate is None:
            raise NumeraireValuationError(
                f"missing numeraire rate for chain_id={checked_chain} token={normalized_token}"
            )
        if checked_as_of < rate.timestamp_ms:
            raise NumeraireValuationError(
                f"future numeraire rate for {normalized_token}: "
                f"as_of_ms={checked_as_of} < timestamp_ms={rate.timestamp_ms}"
            )
        age_ms = checked_as_of - rate.timestamp_ms
        if age_ms > rate.max_staleness_ms:
            raise NumeraireValuationError(
                f"stale numeraire rate for {normalized_token}: "
                f"age_ms={age_ms} > max_staleness_ms={rate.max_staleness_ms}"
            )
        return rate

    def value_profit_usd_micros(
        self,
        chain_id: int,
        token: str,
        raw_amount: int,
        *,
        as_of_ms: int,
    ) -> int:
        """Convert signed profit/delta using conservative floor toward -infinity."""
        checked_amount = _require_true_int(raw_amount, "raw_amount")
        rate = self.get_rate(chain_id, token, as_of_ms=as_of_ms)
        return (checked_amount * rate.rate_numerator) // rate.rate_denominator

    def value_cost_usd_micros(
        self,
        chain_id: int,
        token: str,
        raw_amount: int,
        *,
        as_of_ms: int,
    ) -> int:
        """Convert nonnegative cost/principal using conservative ceil rounding."""
        checked_amount = _require_true_int(raw_amount, "raw_amount", non_negative=True)
        rate = self.get_rate(chain_id, token, as_of_ms=as_of_ms)
        return (checked_amount * rate.rate_numerator + rate.rate_denominator - 1) // (
            rate.rate_denominator
        )

    def compare_amounts(
        self,
        chain_id: int,
        token_a: str,
        raw_a: int,
        token_b: str,
        raw_b: int,
        *,
        as_of_ms: int,
    ) -> int:
        """Exact cross-multiplied comparison returning -1, 0, or +1 with zero rounding loss."""
        checked_a = _require_true_int(raw_a, "raw_a")
        checked_b = _require_true_int(raw_b, "raw_b")
        rate_a = self.get_rate(chain_id, token_a, as_of_ms=as_of_ms)
        rate_b = self.get_rate(chain_id, token_b, as_of_ms=as_of_ms)
        if rate_a.quote_currency != rate_b.quote_currency:
            raise NumeraireValuationError(
                f"quote currency mismatch: {rate_a.quote_currency} != {rate_b.quote_currency}"
            )
        lhs = checked_a * rate_a.rate_numerator * rate_b.rate_denominator
        rhs = checked_b * rate_b.rate_numerator * rate_a.rate_denominator
        if lhs < rhs:
            return -1
        if lhs > rhs:
            return 1
        return 0


def _scale_to_usd_micros(raw_micros_quote: int, quote_decimals: int) -> tuple[int, int]:
    """Return (numerator, denominator) scaling raw quote units into USD_MICROS (1e6)."""
    if quote_decimals == USD_MICROS_DECIMALS:
        return raw_micros_quote, 1
    if quote_decimals < USD_MICROS_DECIMALS:
        return raw_micros_quote * (10 ** (USD_MICROS_DECIMALS - quote_decimals)), 1
    return raw_micros_quote, 10 ** (quote_decimals - USD_MICROS_DECIMALS)


def _quote_weth_micro_usdc_from_pool(
    pool: PoolNode,
    weth_norm: str,
    usdc_norm: str,
) -> tuple[int, int, int] | None:
    """Return (micro_usdc_per_weth, weth_decimals, usdc_decimals) or None if pool invalid."""
    t0 = _normalize_token(pool.token0, "pool.token0")
    t1 = _normalize_token(pool.token1, "pool.token1")
    if {t0, t1} != {weth_norm, usdc_norm}:
        return None

    weth_is_0 = t0 == weth_norm
    weth_decimals = pool.decimals0 if weth_is_0 else pool.decimals1
    usdc_decimals = pool.decimals1 if weth_is_0 else pool.decimals0
    if not (
        0 <= weth_decimals <= _MAX_TOKEN_DECIMALS and 0 <= usdc_decimals <= _MAX_TOKEN_DECIMALS
    ):
        return None

    weth_unit = 10**weth_decimals
    raw_usdc_per_weth: int | None = None
    if pool.kind in (PoolKind.V3, PoolKind.SLIPSTREAM, PoolKind.V4) or (
        pool.sqrt_price_x96 is not None
    ):
        sqrt_p = pool.sqrt_price_x96
        if sqrt_p is None or sqrt_p <= 0:
            return None
        sqrt_p_sq = sqrt_p * sqrt_p
        if weth_is_0:
            raw_usdc_per_weth = (sqrt_p_sq * weth_unit) // _Q192
        else:
            raw_usdc_per_weth = (_Q192 * weth_unit) // sqrt_p_sq
    elif pool.reserve0 is not None and pool.reserve1 is not None:
        r0, r1 = pool.reserve0, pool.reserve1
        if r0 <= 0 or r1 <= 0:
            return None
        raw_usdc_per_weth = (r1 * weth_unit) // r0 if weth_is_0 else (r0 * weth_unit) // r1
    else:
        return None

    if raw_usdc_per_weth <= 0:
        return None
    num, den = _scale_to_usd_micros(raw_usdc_per_weth, usdc_decimals)
    micro_usdc_per_weth = num // den
    if micro_usdc_per_weth <= 0:
        return None
    return micro_usdc_per_weth, weth_decimals, usdc_decimals


def derive_base_weth_usdc_price_book(
    pools: Sequence[PoolNode],
    *,
    block_number: int,
    timestamp_ms: int,
    max_staleness_ms: int = DEFAULT_MAX_STALENESS_MS,
    weth_address: str = DEFAULT_BASE_WETH_ADDRESS,
    usdc_address: str = DEFAULT_BASE_USDC_ADDRESS,
) -> NumerairePriceBook:
    """Derive a USD_MICROS price book using the exact integer median WETH/USDC pool price."""
    checked_block = _require_true_int(block_number, "block_number", non_negative=True)
    checked_ts = _require_true_int(timestamp_ms, "timestamp_ms", non_negative=True)
    checked_staleness = _require_true_int(max_staleness_ms, "max_staleness_ms", non_negative=True)
    weth_norm = _normalize_token(weth_address, "weth_address")
    usdc_norm = _normalize_token(usdc_address, "usdc_address")
    if weth_norm == usdc_norm:
        raise NumeraireValuationError("weth_address and usdc_address must differ")

    quotes: list[int] = []
    chain_id: int | None = None
    weth_decimals: int | None = None
    usdc_decimals: int | None = None

    for pool in pools:
        derived = _quote_weth_micro_usdc_from_pool(pool, weth_norm, usdc_norm)
        if derived is None:
            continue
        micro_usdc_per_weth, pool_weth_dec, pool_usdc_dec = derived
        if chain_id is None:
            chain_id = pool.chain_id
        elif chain_id != pool.chain_id:
            raise NumeraireValuationError(
                f"conflicting chain_ids across WETH/USDC pools: {chain_id} != {pool.chain_id}"
            )
        if weth_decimals is None:
            weth_decimals = pool_weth_dec
        elif weth_decimals != pool_weth_dec:
            raise NumeraireValuationError(
                f"conflicting WETH decimals: {weth_decimals} != {pool_weth_dec}"
            )
        if usdc_decimals is None:
            usdc_decimals = pool_usdc_dec
        elif usdc_decimals != pool_usdc_dec:
            raise NumeraireValuationError(
                f"conflicting USDC decimals: {usdc_decimals} != {pool_usdc_dec}"
            )
        quotes.append(micro_usdc_per_weth)

    if not quotes or chain_id is None or weth_decimals is None or usdc_decimals is None:
        raise NumeraireValuationError("no valid WETH/USDC pools available to derive price book")

    median_weth_micro_usdc = _integer_median(quotes)
    usdc_num, usdc_den = _scale_to_usd_micros(1, usdc_decimals)
    source_tag = f"median_weth_usdc_pools:{len(quotes)}"

    return NumerairePriceBook(
        (
            NumeraireRate(
                chain_id=chain_id,
                token=weth_norm,
                decimals=weth_decimals,
                quote_currency=DEFAULT_USD_QUOTE_CURRENCY,
                rate_numerator=median_weth_micro_usdc,
                rate_denominator=10**weth_decimals,
                source=source_tag,
                block_number=checked_block,
                timestamp_ms=checked_ts,
                max_staleness_ms=checked_staleness,
            ),
            NumeraireRate(
                chain_id=chain_id,
                token=usdc_norm,
                decimals=usdc_decimals,
                quote_currency=DEFAULT_USD_QUOTE_CURRENCY,
                rate_numerator=usdc_num,
                rate_denominator=usdc_den,
                source="usdc_par_usd_micros",
                block_number=checked_block,
                timestamp_ms=checked_ts,
                max_staleness_ms=checked_staleness,
            ),
        )
    )


@dataclass(frozen=True, slots=True)
class ValuedCandidate:
    """Cycle candidate annotated with exact rational and conservative micro-USD values."""

    candidate: CycleCandidate
    net_profit_usd_micros: int
    gross_profit_usd_micros: int
    cost_usd_micros: int
    principal_usd_micros: int
    exact_net_num: int
    exact_net_den: int
    valuation_block_number: int
    valuation_timestamp_ms: int
    route_key: str


def _candidate_route_key(candidate: CycleCandidate) -> str:
    pools_part = "->".join(hop.pool_id.lower() for hop in candidate.hops)
    return f"{candidate.chain_id}:{candidate.base_token.lower()}:{pools_part}"


def _compare_valued_candidates(left: ValuedCandidate, right: ValuedCandidate) -> int:
    lhs = left.exact_net_num * right.exact_net_den
    rhs = right.exact_net_num * left.exact_net_den
    if lhs > rhs:
        return -1
    if lhs < rhs:
        return 1
    if left.cost_usd_micros != right.cost_usd_micros:
        return -1 if left.cost_usd_micros < right.cost_usd_micros else 1
    if len(left.candidate.hops) != len(right.candidate.hops):
        return -1 if len(left.candidate.hops) < len(right.candidate.hops) else 1
    if left.principal_usd_micros != right.principal_usd_micros:
        return -1 if left.principal_usd_micros < right.principal_usd_micros else 1
    if left.route_key != right.route_key:
        return -1 if left.route_key < right.route_key else 1
    return 0


def rank_candidates_by_numeraire(
    candidates: Sequence[CycleCandidate],
    price_book: NumerairePriceBook,
    *,
    as_of_ms: int,
) -> tuple[ValuedCandidate, ...]:
    """Rank candidates descending by exact cross-multiplied USD_MICROS net profit."""
    checked_as_of = _require_true_int(as_of_ms, "as_of_ms", non_negative=True)
    valued: list[ValuedCandidate] = []
    quote_currency: str | None = None

    for candidate in candidates:
        chain_id = _require_true_int(candidate.chain_id, "candidate.chain_id", positive=True)
        base_token = _normalize_token(candidate.base_token, "candidate.base_token")
        optimal_in = _require_true_int(
            candidate.optimal_amount_in, "candidate.optimal_amount_in", non_negative=True
        )
        amount_out = _require_true_int(
            candidate.amount_out, "candidate.amount_out", non_negative=True
        )
        gas_cost = _require_true_int(
            candidate.gas_cost_in_base, "candidate.gas_cost_in_base", non_negative=True
        )
        l1_fee = _require_true_int(
            candidate.l1_fee_in_base, "candidate.l1_fee_in_base", non_negative=True
        )
        net_raw = _require_true_int(candidate.net_profit, "candidate.net_profit")
        total_cost_raw = gas_cost + l1_fee
        gross_raw = amount_out - optimal_in
        if gross_raw - total_cost_raw != net_raw:
            raise NumeraireValuationError(
                f"inconsistent candidate arithmetic for {_candidate_route_key(candidate)}: "
                f"gross({gross_raw}) - cost({total_cost_raw}) != net({net_raw})"
            )

        rate = price_book.get_rate(chain_id, base_token, as_of_ms=checked_as_of)
        if quote_currency is None:
            quote_currency = rate.quote_currency
        elif quote_currency != rate.quote_currency:
            raise NumeraireValuationError(
                f"mixed quote currencies in ranking: {quote_currency} != {rate.quote_currency}"
            )

        valued.append(
            ValuedCandidate(
                candidate=candidate,
                net_profit_usd_micros=price_book.value_profit_usd_micros(
                    chain_id, base_token, net_raw, as_of_ms=checked_as_of
                ),
                gross_profit_usd_micros=price_book.value_profit_usd_micros(
                    chain_id, base_token, gross_raw, as_of_ms=checked_as_of
                ),
                cost_usd_micros=price_book.value_cost_usd_micros(
                    chain_id, base_token, total_cost_raw, as_of_ms=checked_as_of
                ),
                principal_usd_micros=price_book.value_cost_usd_micros(
                    chain_id, base_token, optimal_in, as_of_ms=checked_as_of
                ),
                exact_net_num=net_raw * rate.rate_numerator,
                exact_net_den=rate.rate_denominator,
                valuation_block_number=rate.block_number,
                valuation_timestamp_ms=rate.timestamp_ms,
                route_key=_candidate_route_key(candidate),
            )
        )

    valued.sort(key=cmp_to_key(_compare_valued_candidates))
    return tuple(valued)


def _anchor_to_token(anchor: str) -> str:
    norm = _normalize_token(anchor, "anchor")
    if norm == "weth" or norm == DEFAULT_BASE_WETH_ADDRESS:
        return DEFAULT_BASE_WETH_ADDRESS
    if norm == "usdc" or norm == DEFAULT_BASE_USDC_ADDRESS:
        return DEFAULT_BASE_USDC_ADDRESS
    raise NumeraireValuationError(f"unsupported anchor token in w3000 summary: {anchor!r}")


def _build_price_book_for_eth_micro_usdc(
    eth_price_micro_usdc: int,
    *,
    block_number: int,
    source: str,
) -> NumerairePriceBook:
    return NumerairePriceBook(
        (
            NumeraireRate(
                chain_id=BASE_CHAIN_ID,
                token=DEFAULT_BASE_WETH_ADDRESS,
                decimals=18,
                quote_currency=DEFAULT_USD_QUOTE_CURRENCY,
                rate_numerator=eth_price_micro_usdc,
                rate_denominator=10**18,
                source=source,
                block_number=block_number,
                timestamp_ms=0,
                max_staleness_ms=0,
            ),
            NumeraireRate(
                chain_id=BASE_CHAIN_ID,
                token=DEFAULT_BASE_USDC_ADDRESS,
                decimals=6,
                quote_currency=DEFAULT_USD_QUOTE_CURRENCY,
                rate_numerator=1,
                rate_denominator=1,
                source="usdc_par_usd_micros",
                block_number=block_number,
                timestamp_ms=0,
                max_staleness_ms=0,
            ),
        )
    )


def _nearest_price(
    height: int,
    prices_by_height: Mapping[int, int],
) -> tuple[int, int]:
    if height in prices_by_height:
        return prices_by_height[height], height
    best_height = min(prices_by_height, key=lambda h: (abs(h - height), h))
    return prices_by_height[best_height], best_height


def _raw_item_to_valued_dict(
    item: Mapping[str, object],
    book: NumerairePriceBook,
    *,
    source_section: str,
) -> dict[str, object]:
    raw_anchor = str(item["anchor"])
    token = _anchor_to_token(raw_anchor)
    raw_net_field = "net" if "net" in item else "net_after_envelope"
    raw_net = _parse_base10_int(item[raw_net_field], raw_net_field)
    net_usd_micros = book.value_profit_usd_micros(BASE_CHAIN_ID, token, raw_net, as_of_ms=0)
    raw_pools = item.get("pools")
    pools = [str(p).lower() for p in raw_pools] if isinstance(raw_pools, list) else []
    return {
        "anchor": "WETH" if token == DEFAULT_BASE_WETH_ADDRESS else "USDC",
        "token": token,
        "raw_net": str(raw_net),
        "net_usd_micros": net_usd_micros,
        "hop_count": len(pools),
        "pools": pools,
        "scan": str(item.get("scan") or item.get("scan_label") or ""),
        "source_section": source_section,
    }


def _find_inversions_in_group(
    height: int,
    entries: Sequence[Mapping[str, object]],
    book: NumerairePriceBook,
    *,
    price_micro_usdc: int,
    price_source_height: int,
    source_section: str,
) -> tuple[dict[str, object] | None, int]:
    valued = [
        _raw_item_to_valued_dict(entry, book, source_section=source_section) for entry in entries
    ]
    naive_best = max(
        valued,
        key=lambda v: (int(str(v["raw_net"])), -int(str(v["hop_count"])), str(v["pools"])),
    )

    def _cmp_exact(left: Mapping[str, object], right: Mapping[str, object]) -> int:
        cmp_val = book.compare_amounts(
            BASE_CHAIN_ID,
            str(left["token"]),
            int(str(left["raw_net"])),
            str(right["token"]),
            int(str(right["raw_net"])),
            as_of_ms=0,
        )
        if cmp_val != 0:
            return -cmp_val
        return int(str(left["hop_count"])) - int(str(right["hop_count"]))

    exact_best = min(valued, key=cmp_to_key(_cmp_exact))

    pairwise_inversions = 0
    for i, a in enumerate(valued):
        raw_a = int(str(a["raw_net"]))
        tok_a = str(a["token"])
        for b in valued[i + 1 :]:
            raw_b = int(str(b["raw_net"]))
            tok_b = str(b["token"])
            if tok_a == tok_b:
                continue
            cmp_exact = book.compare_amounts(BASE_CHAIN_ID, tok_a, raw_a, tok_b, raw_b, as_of_ms=0)
            if (raw_a > raw_b and cmp_exact < 0) or (raw_b > raw_a and cmp_exact > 0):
                pairwise_inversions += 1

    winner_inverted = (
        naive_best["anchor"] != exact_best["anchor"] or naive_best["pools"] != exact_best["pools"]
    )
    if not winner_inverted:
        return None, pairwise_inversions
    return (
        {
            "height": height,
            "source_section": source_section,
            "eth_price_micro_usdc": str(price_micro_usdc),
            "price_source_height": price_source_height,
            "naive_winner": naive_best,
            "exact_winner": exact_best,
            "pairwise_inversions": pairwise_inversions,
        },
        pairwise_inversions,
    )


def audit_w3000_numeraire_inversions(probe_summary_path: Path) -> dict[str, object]:
    """Audit naive raw-unit ranking vs exact USD_MICROS ranking on a w3000 probe summary."""
    raw = json.loads(probe_summary_path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise NumeraireValuationError("probe summary JSON root must be an object")
    probes = raw.get("probes")
    positives = raw.get("positives")
    if not isinstance(probes, list) or not isinstance(positives, list):
        raise NumeraireValuationError("probe summary must contain 'probes' and 'positives' lists")

    prices_by_height: dict[int, int] = {}
    for entry in probes:
        if not isinstance(entry, Mapping):
            continue
        height = _require_true_int(entry.get("height"), "probe.height", positive=True)
        price = _parse_base10_int(entry.get("eth_price_micro_usdc"), "probe.eth_price_micro_usdc")
        if price <= 0:
            raise NumeraireValuationError(f"non-positive eth_price_micro_usdc at height {height}")
        existing = prices_by_height.get(height)
        if existing is not None and existing != price:
            raise NumeraireValuationError(
                f"conflicting eth_price_micro_usdc at height {height}: {existing} != {price}"
            )
        prices_by_height[height] = price

    if not prices_by_height:
        raise NumeraireValuationError("probe summary contains no eth_price_micro_usdc quotes")

    positives_by_height: dict[int, list[Mapping[str, object]]] = {}
    for entry in positives:
        if not isinstance(entry, Mapping):
            continue
        height = _require_true_int(entry.get("height"), "positive.height", positive=True)
        positives_by_height.setdefault(height, []).append(entry)

    probes_by_height: dict[int, list[Mapping[str, object]]] = {}
    for entry in probes:
        if not isinstance(entry, Mapping) or entry.get("stage") != "H":
            continue
        height = _require_true_int(entry.get("height"), "probe.height", positive=True)
        probes_by_height.setdefault(height, []).append(entry)

    multi_anchor_heights: list[int] = []
    winner_inversions: list[dict[str, object]] = []
    total_pairwise_inversions = 0
    height_summaries: list[dict[str, object]] = []

    for section_name, grouped in (
        ("positives", positives_by_height),
        ("probes_H", probes_by_height),
    ):
        for height in sorted(grouped):
            entries = grouped[height]
            anchors = {_anchor_to_token(str(item["anchor"])) for item in entries}
            if len(anchors) < 2:
                continue
            if section_name == "positives":
                multi_anchor_heights.append(height)
            price_micro_usdc, price_height = _nearest_price(height, prices_by_height)
            book = _build_price_book_for_eth_micro_usdc(
                price_micro_usdc,
                block_number=price_height,
                source=f"probe_summary:{price_height}",
            )
            inversion, pairwise = _find_inversions_in_group(
                height,
                entries,
                book,
                price_micro_usdc=price_micro_usdc,
                price_source_height=price_height,
                source_section=section_name,
            )
            total_pairwise_inversions += pairwise
            valued = [
                _raw_item_to_valued_dict(entry, book, source_section=section_name)
                for entry in entries
            ]
            best_by_anchor: dict[str, dict[str, object]] = {}
            for v in valued:
                anchor = str(v["anchor"])
                prev = best_by_anchor.get(anchor)
                if prev is None or int(str(v["net_usd_micros"])) > int(str(prev["net_usd_micros"])):
                    best_by_anchor[anchor] = v
            height_summaries.append(
                {
                    "height": height,
                    "source_section": section_name,
                    "eth_price_micro_usdc": str(price_micro_usdc),
                    "price_source_height": price_height,
                    "candidate_count": len(entries),
                    "best_by_anchor": best_by_anchor,
                    "pairwise_inversions": pairwise,
                    "winner_inverted": inversion is not None,
                }
            )
            if inversion is not None:
                winner_inversions.append(inversion)

    return {
        "schema": "oasis.numeraire-inversion-audit.v1",
        "probe_summary_path": str(probe_summary_path),
        "positive_height_count": len(positives_by_height),
        "multi_anchor_heights": multi_anchor_heights,
        "multi_anchor_height_count": len(multi_anchor_heights),
        "winner_inversion_count": len(winner_inversions),
        "total_pairwise_inversions": total_pairwise_inversions,
        "winner_inversions": winner_inversions,
        "multi_anchor_summaries": height_summaries,
    }
