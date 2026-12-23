"""Unit tests for ``oasis_agent.fastpath.burn_bribe_model`` (100% offline, pure integer)."""

import json
import os
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.burn_bribe_model import (
    BRIBE_MODEL_SCHEMA,
    BRIBE_TRACES_SCHEMA,
    MINIPOOL_BUCKETS,
    BribeLevel,
    BribeQuantile,
    assign_traced_minipool_bucket,
    bribe_model_to_dict,
    compute_trace_sha256,
    estimate_required_builder_payment,
    estimate_required_builder_payment_wei,
    fit_bribe_model,
    load_bribe_traces,
    summarize_quantiles,
)
from oasis_agent.fastpath.burn_competition import (
    BASE_FEE_BAND_LABELS,
    SIZE_BUCKET_LABELS,
    BurnerClass,
    assign_base_fee_band,
    assign_size_bucket,
)
from oasis_agent.models.common import canonical_json, sha256_hex

INV = "0x000000003f645570b6f04a9db0f0623c96a2b081"
ATM = "0x" + "a1" * 20
UNK = "0x" + "b2" * 20
MINER = "0x" + "95" * 20
MP1 = "0x" + "11" * 20
MP2 = "0x" + "22" * 20
MP3 = "0x" + "33" * 20
PANEL_SHA = "a" * 64
FROM_BLOCK = 20_000_000
TO_BLOCK = 20_010_000


def _tx(n: int) -> str:
    return "0x" + f"{n:064x}"


def _bhash(n: int) -> str:
    return "0x" + f"{n:064x}"


def _make_trace(
    idx: int,
    *,
    burner_class: str = "atomic_like",
    receipt_class: str | None = None,
    base_fee_wei: int = 150_000_000,  # 0.1-0.2gwei
    priority_per_gas: int = 20_000_000,
    gas_used: int = 250_000,
    coinbase_wei: int = 100_000_000_000_000,
    reth_wei: int = 10**18,
    eth_wei: int | None = None,
    traced_minipools: int = 1,
    burn_call_gas: int = 65_000,
    distribute_gas: int = 85_000,
    venues: list[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    blk = FROM_BLOCK + idx
    bhash = _bhash(blk)
    effective = base_fee_wei + priority_per_gas
    priority_paid = max(0, effective - base_fee_wei) * gas_used
    base_burned = base_fee_wei * gas_used
    total_payment = priority_paid + coinbase_wei
    eth_redeemed = reth_wei * 11 // 10 if eth_wei is None else eth_wei
    builder_bps = (total_payment * 10_000) // eth_redeemed if eth_redeemed > 0 else None
    coinbase_bps = (coinbase_wei * 10_000) // total_payment if total_payment > 0 else None
    targets = [MP1, MP2, MP3][: min(traced_minipools, 3)]
    burner = (
        INV if burner_class == "inventory_like" else (ATM if burner_class == "atomic_like" else UNK)
    )
    rcpt_cls = receipt_class or (
        "inventory_like" if burner_class == "inventory_like" else "atomic_like"
    )
    resolved_venues = venues or (
        ["inventory_only"] if burner_class == "inventory_like" else ["univ4"]
    )
    block_row = {
        "block_number": blk,
        "block_hash": bhash,
        "miner": MINER,
        "base_fee_wei": str(base_fee_wei),
    }
    trace_row = {
        "tx_hash": _tx(idx),
        "block_number": blk,
        "block_hash": bhash,
        "tx_index": 0,
        "miner": MINER,
        "burner": burner,
        "burner_class": burner_class,
        "receipt_class": rcpt_cls,
        "base_fee_band": BASE_FEE_BAND_LABELS[assign_base_fee_band(base_fee_wei)],
        "size_bucket": SIZE_BUCKET_LABELS[assign_size_bucket(reth_wei)],
        "tx_burn_count": 1,
        "reth_burned_wei": str(reth_wei),
        "eth_redeemed_wei": str(eth_redeemed),
        "gas_used": gas_used,
        "effective_gas_price_wei": str(effective),
        "base_fee_wei": str(base_fee_wei),
        "priority_fee_paid_wei": str(priority_paid),
        "base_fee_burned_wei": str(base_burned),
        "coinbase_transfer_wei": str(coinbase_wei),
        "total_builder_payment_wei": str(total_payment),
        "builder_payment_bps_of_eth_redeemed": builder_bps,
        "coinbase_share_of_builder_bps": coinbase_bps,
        "traced_minipool_calls": traced_minipools,
        "traced_minipool_targets": targets,
        "receipt_minipool_logs": traced_minipools,
        "burn_call_gas_used": burn_call_gas,
        "distribute_calls_gas_used": distribute_gas,
        "venues": resolved_venues,
    }
    return block_row, trace_row


def _make_dataset(
    pairs: list[tuple[dict[str, Any], dict[str, Any]]],
    *,
    fault: dict[str, str] | None = None,
) -> dict[str, Any]:
    blocks = [b for b, _ in pairs]
    traces = [t for _, t in pairs]
    selected = [t["tx_hash"] for t in traces]
    doc: dict[str, Any] = {
        "schema": BRIBE_TRACES_SCHEMA,
        "chain_id": 1,
        "source": "https://example.invalid/rpc",
        "source_alias": "drpc",
        "panel_sha256": PANEL_SHA,
        "window": {
            "from_block": FROM_BLOCK,
            "to_block": TO_BLOCK,
            "panel_receipts": max(1, len(traces)),
            "max_traces": 48,
            "selected_traces": len(selected),
            "selected_blocks": len(blocks),
            "fetched_blocks": len(blocks),
            "fetched_traces": len(traces),
        },
        "retrieved_at": "2026-12-23T00:00:00Z",
        "requests_used": 1 + len(blocks) + len(traces),
        "request_cap": 120,
        "replayed_responses": 0,
        "rpc_cost_usd": "0",
        "fault": fault,
        "tracer_config": {"tracer": "callTracer", "tracerConfig": {"onlyTopCall": False}},
        "selected_tx_hashes": selected,
        "blocks": blocks,
        "traces": traces,
        "evidence": [],
        "execution_eligible": False,
        "release_permitted": False,
        "trace_sha256": "",
    }
    doc["trace_sha256"] = compute_trace_sha256(doc)
    return doc


def _reseal(doc: dict[str, Any]) -> dict[str, Any]:
    out = dict(doc)
    out["trace_sha256"] = compute_trace_sha256(out)
    return out


# --------------------------------------------------------------------------- loader validation


def test_load_bribe_traces_valid_file_and_mapping(tmp_path: Path) -> None:
    raw = _make_dataset([_make_trace(1), _make_trace(2, burner_class="inventory_like")])
    path = tmp_path / "bribe_traces.json"
    path.write_bytes(canonical_json(raw))

    from_file = load_bribe_traces(path)
    from_dict = load_bribe_traces(raw)
    assert from_file == from_dict
    assert from_file.execution_eligible is False and from_file.release_permitted is False
    assert from_file.trace_sha256 == raw["trace_sha256"]
    assert len(from_file.traces) == 2


def test_load_bribe_traces_rejects_tampering_floats_dupes_and_symlinks(tmp_path: Path) -> None:
    raw = _make_dataset([_make_trace(1)])
    # Tampered sha
    bad_sha = dict(raw, trace_sha256="0" * 64)
    with pytest.raises(ValueError, match="trace_sha256 mismatch"):
        load_bribe_traces(bad_sha)

    # Extra key
    with pytest.raises(ValueError, match="unknown keys"):
        load_bribe_traces(_reseal({**raw, "extra": 1}))

    # Execution / release flags must stay false
    with pytest.raises(ValueError, match="execution_eligible"):
        load_bribe_traces(_reseal({**raw, "execution_eligible": True}))
    with pytest.raises(ValueError, match="release_permitted"):
        load_bribe_traces(_reseal({**raw, "release_permitted": True}))

    # Wrong schema / chain_id
    with pytest.raises(ValueError, match="schema"):
        load_bribe_traces(_reseal({**raw, "schema": "oasis.other.v1"}))
    with pytest.raises(ValueError, match="chain_id"):
        load_bribe_traces(_reseal({**raw, "chain_id": 8453}))

    # Python float anywhere inside mapping
    with pytest.raises(TypeError, match="float"):
        load_bribe_traces({**raw, "requests_used": 1.5})

    # Float literal and duplicate key in JSON file
    p_float = tmp_path / "float.json"
    p_float.write_text('{"a": 1.5}')
    with pytest.raises(ValueError, match="float"):
        load_bribe_traces(p_float)

    p_dupe = tmp_path / "dupe.json"
    p_dupe.write_text('{"a": 1, "a": 2}')
    with pytest.raises(ValueError, match="duplicate"):
        load_bribe_traces(p_dupe)

    p_nan = tmp_path / "nan.json"
    p_nan.write_text('{"a": NaN}')
    with pytest.raises(ValueError, match="non-finite"):
        load_bribe_traces(p_nan)

    # Symlink file refused
    real = tmp_path / "real.json"
    real.write_bytes(canonical_json(raw))
    link = tmp_path / "link.json"
    os.symlink(real, link)
    with pytest.raises(ValueError, match="symlink"):
        load_bribe_traces(link)


def test_load_bribe_traces_enforces_accounting_and_cross_references() -> None:
    base = _make_dataset([_make_trace(1)])

    def mutate_trace(**updates: Any) -> dict[str, Any]:
        doc = json.loads(canonical_json(base))
        doc["traces"][0].update(updates)
        return _reseal(doc)

    # Priority fee mismatch
    with pytest.raises(ValueError, match="priority_fee_paid_wei"):
        load_bribe_traces(mutate_trace(priority_fee_paid_wei="1"))

    # Base fee burned mismatch
    with pytest.raises(ValueError, match="base_fee_burned_wei"):
        load_bribe_traces(mutate_trace(base_fee_burned_wei="1"))

    # Total builder payment != priority + coinbase
    with pytest.raises(ValueError, match="total_builder_payment_wei"):
        load_bribe_traces(mutate_trace(total_builder_payment_wei="999"))

    # Bps mismatch
    with pytest.raises(ValueError, match="builder_payment_bps_of_eth_redeemed"):
        load_bribe_traces(mutate_trace(builder_payment_bps_of_eth_redeemed=9999))
    with pytest.raises(ValueError, match="coinbase_share_of_builder_bps"):
        load_bribe_traces(mutate_trace(coinbase_share_of_builder_bps=1))

    # Band / size mismatch
    with pytest.raises(ValueError, match="base_fee_band"):
        load_bribe_traces(mutate_trace(base_fee_band="0.8gwei+"))
    with pytest.raises(ValueError, match="size_bucket"):
        load_bribe_traces(mutate_trace(size_bucket="10reth+"))

    # Venue invariant
    with pytest.raises(ValueError, match="inventory_only"):
        load_bribe_traces(mutate_trace(venues=["inventory_only", "univ4"]))
    with pytest.raises(ValueError, match="unknown labels"):
        load_bribe_traces(mutate_trace(venues=["mystery_dex"]))

    # Targets > traced calls
    with pytest.raises(ValueError, match="traced_minipool_targets"):
        load_bribe_traces(mutate_trace(traced_minipool_calls=0))

    # uint256 overflow rejected fail-closed
    with pytest.raises(ValueError, match="uint256"):
        load_bribe_traces(mutate_trace(reth_burned_wei=str(1 << 256)))

    # Zero eth redeemed & zero total builder payment allowed with None bps
    zero_raw = _make_dataset([_make_trace(1, priority_per_gas=0, coinbase_wei=0, eth_wei=0)])
    loaded = load_bribe_traces(zero_raw)
    assert loaded.traces[0].builder_payment_bps_of_eth_redeemed is None
    assert loaded.traces[0].coinbase_share_of_builder_bps is None


# --------------------------------------------------------------------------- fit & quantiles


def test_fit_bribe_model_quantiles_and_gas_by_minipool_buckets() -> None:
    # Build 4 atomic traces in 0.1-0.2gwei with exact known coinbase & priority values
    # and distinct minipool counts (0, 1, 2, 5 -> 0d, 1d, 2d, 3d+)
    pairs = [
        _make_trace(
            1,
            burner_class="atomic_like",
            base_fee_wei=150_000_000,
            priority_per_gas=10_000_000,
            gas_used=200_000,
            coinbase_wei=100_000_000_000_000,  # total = 102e12
            eth_wei=10**18,  # bps = 1
            traced_minipools=0,
            burn_call_gas=60_000,
            distribute_gas=0,
            venues=["ekubo"],
        ),
        _make_trace(
            2,
            burner_class="atomic_like",
            base_fee_wei=150_000_000,
            priority_per_gas=20_000_000,
            gas_used=300_000,
            coinbase_wei=300_000_000_000_000,  # total = 306e12
            eth_wei=10**18,  # bps = 3
            traced_minipools=1,
            burn_call_gas=65_000,
            distribute_gas=80_000,
            venues=["univ4"],
        ),
        _make_trace(
            3,
            burner_class="atomic_like",
            base_fee_wei=150_000_000,
            priority_per_gas=30_000_000,
            gas_used=400_000,
            coinbase_wei=500_000_000_000_000,  # total = 512e12
            eth_wei=10**18,  # bps = 5
            traced_minipools=2,
            burn_call_gas=70_000,
            distribute_gas=170_000,
            venues=["univ4", "morpho"],
        ),
        _make_trace(
            4,
            burner_class="atomic_like",
            base_fee_wei=150_000_000,
            priority_per_gas=40_000_000,
            gas_used=550_000,
            coinbase_wei=900_000_000_000_000,  # total = 922e12
            eth_wei=10**18,  # bps = 9
            traced_minipools=5,  # -> 3d+
            burn_call_gas=75_000,
            distribute_gas=350_000,
            venues=["univ3_001"],
        ),
        # 2 inventory traces in 0.05-0.1gwei
        _make_trace(
            5,
            burner_class="inventory_like",
            base_fee_wei=70_000_000,
            priority_per_gas=0,
            gas_used=140_000,
            coinbase_wei=50_000_000_000_000,
            eth_wei=10**18,
            traced_minipools=0,
            burn_call_gas=58_000,
            distribute_gas=0,
            venues=["inventory_only"],
        ),
        _make_trace(
            6,
            burner_class="inventory_like",
            base_fee_wei=70_000_000,
            priority_per_gas=5_000_000,
            gas_used=230_000,
            coinbase_wei=150_000_000_000_000,
            eth_wei=10**18,
            traced_minipools=3,  # -> 3d+
            burn_call_gas=62_000,
            distribute_gas=220_000,
            venues=["inventory_only"],
        ),
    ]
    dataset = load_bribe_traces(_make_dataset(pairs))
    model = fit_bribe_model(dataset, min_samples=2)

    assert model.traces_used == 6
    assert model.partial_dataset is False
    assert model.execution_eligible is False and model.release_permitted is False

    # Verify nearest-rank p25/p50/p75/p90 on 4-element atomic cell:
    # ranks for n=4: p25->1, p50->2, p75->3, p90->4
    cell = model.find_cell(BurnerClass.ATOMIC_LIKE, "0.1-0.2gwei")
    assert cell.n == 4 and cell.nonzero_coinbase_count == 4
    assert cell.coinbase_transfer_wei.p25 == 100_000_000_000_000
    assert cell.coinbase_transfer_wei.p50 == 300_000_000_000_000
    assert cell.coinbase_transfer_wei.p75 == 500_000_000_000_000
    assert cell.coinbase_transfer_wei.p90 == 900_000_000_000_000
    assert cell.priority_fee_paid_wei.p25 == 2_000_000_000_000
    assert cell.priority_fee_paid_wei.p50 == 6_000_000_000_000
    assert cell.priority_fee_paid_wei.p75 == 12_000_000_000_000
    assert cell.priority_fee_paid_wei.p90 == 22_000_000_000_000
    assert cell.builder_payment_bps_of_eth_redeemed.p25 == 1
    assert cell.builder_payment_bps_of_eth_redeemed.p50 == 3
    assert cell.builder_payment_bps_of_eth_redeemed.p75 == 5
    assert cell.builder_payment_bps_of_eth_redeemed.p90 == 9
    assert cell.coinbase_share_of_builder_bps.n == 4
    assert cell.coinbase_share_of_builder_bps.min is not None
    assert cell.coinbase_share_of_builder_bps.max is not None
    assert 0 <= cell.coinbase_share_of_builder_bps.min <= cell.coinbase_share_of_builder_bps.max

    # Gas by traced minipool bucket (0d/1d/2d/3d+)
    gas_map = {b.minipool_bucket: b for b in model.gas_by_traced_minipool_count}
    assert tuple(gas_map) == MINIPOOL_BUCKETS
    assert gas_map["0d"].gas_used.n == 2 and gas_map["0d"].gas_used.p50 == 140_000
    assert gas_map["1d"].gas_used.n == 1 and gas_map["1d"].gas_used.p50 == 300_000
    assert gas_map["2d"].gas_used.n == 1 and gas_map["2d"].gas_used.p50 == 400_000
    assert gas_map["3d+"].gas_used.n == 2 and gas_map["3d+"].gas_used.max == 550_000

    # Bucket helper sanity
    assert assign_traced_minipool_bucket(0) == "0d"
    assert assign_traced_minipool_bucket(1) == "1d"
    assert assign_traced_minipool_bucket(2) == "2d"
    assert assign_traced_minipool_bucket(3) == "3d+"
    assert assign_traced_minipool_bucket(99) == "3d+"

    # Venue counts
    venues = dict(model.venue_counts)
    assert venues["univ4"] == 2 and venues["inventory_only"] == 2 and venues["morpho"] == 1


def test_fit_bribe_model_rejects_empty_and_optionally_partial() -> None:
    empty = load_bribe_traces(_make_dataset([]))
    with pytest.raises(ValueError, match="empty"):
        fit_bribe_model(empty)

    partial = load_bribe_traces(
        _make_dataset(
            [_make_trace(1)],
            fault={"stage": "trace:0x02", "error_type": "RateLimited", "detail": "HTTP 429"},
        )
    )
    assert fit_bribe_model(partial, allow_partial=True).partial_dataset is True
    with pytest.raises(ValueError, match="faulted"):
        fit_bribe_model(partial, allow_partial=False)


# --------------------------------------------------------------------------- hierarchical estimator


def test_estimate_required_builder_payment_hierarchy_and_rounding() -> None:
    # Cell (atomic_like, 0.1-0.2gwei): 2 traces -> satisfies min_samples=2
    # Cell (atomic_like, 0.4-0.8gwei): 0 traces -> falls back to class (atomic_like, n=2)
    # Cell (inventory_like, 0.05-0.1gwei): 1 trace (< min_samples=2) -> class also n=1 (<2) ->
    #   falls back to global (n=3 >= 2)!
    pairs = [
        _make_trace(
            1,
            burner_class="atomic_like",
            base_fee_wei=150_000_000,
            priority_per_gas=0,
            coinbase_wei=500_000_000_000_000,  # 5 bps of 1 ETH
            eth_wei=10**18,
        ),
        _make_trace(
            2,
            burner_class="atomic_like",
            base_fee_wei=150_000_000,
            priority_per_gas=0,
            coinbase_wei=1_500_000_000_000_000,  # 15 bps of 1 ETH
            eth_wei=10**18,
        ),
        _make_trace(
            3,
            burner_class="inventory_like",
            base_fee_wei=70_000_000,
            priority_per_gas=0,
            coinbase_wei=100_000_000_000_000,  # 1 bps of 1 ETH
            eth_wei=10**18,
        ),
    ]
    model = fit_bribe_model(load_bribe_traces(_make_dataset(pairs)), min_samples=2)

    # 1. CELL hit: atomic_like @ 0.1-0.2gwei
    # n=2: p50 -> rank 1 -> abs=5e14, bps=5; p75 -> rank 2 -> abs=15e14, bps=15
    est_cell = estimate_required_builder_payment(
        model, BurnerClass.ATOMIC_LIKE, "0.1-0.2gwei", 10 * 10**18 + 1, quantile="p50"
    )
    assert est_cell.level is BribeLevel.CELL and est_cell.sample_count == 2
    expected_bps_wei = Fraction((10 * 10**18 + 1) * 5, 10_000)
    expected_ceil = -(-expected_bps_wei.numerator // expected_bps_wei.denominator)
    assert est_cell.bps_based_wei == expected_ceil
    assert est_cell.payment_wei == expected_ceil
    assert (
        estimate_required_builder_payment_wei(
            model, "atomic_like", "0.1-0.2gwei", 10 * 10**18 + 1, quantile=BribeQuantile.P50
        )
        == expected_ceil
    )

    # Small burn: absolute floor prevents underestimating cost
    est_small = estimate_required_builder_payment(
        model, "atomic_like", "0.1-0.2gwei", 10**15, quantile="p50"
    )
    assert est_small.bps_based_wei < est_small.absolute_wei
    assert est_small.payment_wei == 500_000_000_000_000

    # 2. CLASS fallback: atomic_like @ 0.4-0.8gwei has 0 traces -> uses atomic_like class marginal
    est_class = estimate_required_builder_payment(
        model, "atomic_like", "0.4-0.8gwei", 10**18, quantile="p75"
    )
    assert est_class.level is BribeLevel.CLASS and est_class.sample_count == 2
    assert est_class.payment_wei == 1_500_000_000_000_000

    # 3. GLOBAL fallback: inventory_like has n=1 (< min_samples=2) -> falls back to global (n=3)
    # global sorted total payments: [1e14, 5e14, 15e14] -> p50 (rank 2) = 5e14
    est_global = estimate_required_builder_payment(
        model, "inventory_like", "0.05-0.1gwei", 10**18, quantile="p50"
    )
    assert est_global.level is BribeLevel.GLOBAL and est_global.sample_count == 3
    assert est_global.payment_wei == 500_000_000_000_000


def test_estimator_monotonicity_and_invalid_inputs() -> None:
    pairs = [
        _make_trace(i, coinbase_wei=i * 10**14, priority_per_gas=i * 10**7, eth_wei=10**18)
        for i in range(1, 6)
    ]
    model = fit_bribe_model(load_bribe_traces(_make_dataset(pairs)))

    # Monotone in quantile
    qs = [
        estimate_required_builder_payment_wei(
            model, "atomic_like", "0.1-0.2gwei", 3 * 10**18, quantile=q
        )
        for q in ("p25", "p50", "p75", "p90")
    ]
    assert all(type(v) is int for v in qs)
    assert qs == sorted(qs)

    # Monotone in eth_redeemed_wei
    sizes = [0, 1, 10**15, 10**18, 5 * 10**18, 50 * 10**18]
    vals = [
        estimate_required_builder_payment_wei(model, "atomic_like", "0.1-0.2gwei", s) for s in sizes
    ]
    assert vals == sorted(vals)

    # Invalid arguments fail closed
    with pytest.raises(ValueError, match="burner_class"):
        estimate_required_builder_payment_wei(model, "invalid_cls", "0.1-0.2gwei", 10**18)
    with pytest.raises(ValueError, match="base_fee_band"):
        estimate_required_builder_payment_wei(model, "atomic_like", "bad-band", 10**18)
    with pytest.raises(ValueError, match="quantile"):
        estimate_required_builder_payment_wei(
            model, "atomic_like", "0.1-0.2gwei", 10**18, quantile="p99"
        )
    with pytest.raises(ValueError, match="non-negative"):
        estimate_required_builder_payment_wei(model, "atomic_like", "0.1-0.2gwei", -1)
    with pytest.raises(TypeError):
        estimate_required_builder_payment_wei(model, "atomic_like", "0.1-0.2gwei", True)
    with pytest.raises(TypeError):
        estimate_required_builder_payment_wei(
            model,
            "atomic_like",
            "0.1-0.2gwei",
            1.5,  # type: ignore[arg-type]
        )


def test_bribe_model_to_dict_has_self_sha256_and_no_floats() -> None:
    dataset = load_bribe_traces(_make_dataset([_make_trace(1), _make_trace(2)]))
    model = fit_bribe_model(dataset)
    report = bribe_model_to_dict(model)
    assert report["schema"] == BRIBE_MODEL_SCHEMA
    assert report["execution_eligible"] is False and report["release_permitted"] is False
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    assert report["report_sha256"] == sha256_hex(canonical_json(body))
    # Strict JSON round-trip with float rejection succeeds
    encoded = canonical_json(report)
    decoded = json.loads(
        encoded.decode("utf-8"),
        parse_float=lambda tok: (_ for _ in ()).throw(ValueError(f"float {tok}")),
    )
    assert decoded == report

    # Empty summary helper sanity
    empty_q = summarize_quantiles([])
    assert empty_q.n == 0 and empty_q.quantile("p50") is None
