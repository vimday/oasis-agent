"""The retained quote ground truth, its provenance and the screening it can and cannot support."""

import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from oasis_agent.fastpath.quote_error import (
    ModelErrorTable,
    ScreeningDecision,
    VenueErrorClass,
    load_error_table,
    screen,
    screen_route,
    summarize,
)
from oasis_agent.models.common import canonical_json, sha256_hex

REPO = Path(__file__).resolve().parents[2]
CORPUS = REPO / "docs/verification/fixtures/l2_quote_corpus_20261203.json"
TABLE = REPO / "docs/verification/fixtures/l2_model_error_bound_20261203.json"
CORPUS_SCHEMA = "oasis.quote-ground-truth.v1"
TABLE_SCHEMA = "oasis.model-error-table.v1"


@pytest.fixture(scope="module")
def corpus() -> dict:
    return json.loads(CORPUS.read_bytes())


@pytest.fixture(scope="module")
def table_payload() -> dict:
    return json.loads(TABLE.read_bytes())


def test_the_corpus_is_bound_to_the_table_by_digest(corpus, table_payload) -> None:
    assert corpus["schema"] == CORPUS_SCHEMA
    assert table_payload["schema_version"] == TABLE_SCHEMA
    assert table_payload["source_corpus_sha256"] == sha256_hex(canonical_json(corpus))
    assert corpus["execution_eligible"] is False
    assert table_payload["execution_eligible"] is False
    assert corpus["edge_claim"] == table_payload["edge_claim"] == "not_supported"


def test_every_row_recomputes_its_delta(corpus) -> None:
    for row in corpus["rows"]:
        quote = int(row["quote_amount_out"])
        assert quote > 0
        if row["model_amount_out"] is None:
            assert row["delta"] is None and row["delta_pips"] is None
            continue
        delta = quote - int(row["model_amount_out"])
        assert int(row["delta"]) == delta
        assert row["delta_pips"] == delta * 1_000_000 // quote
        assert row["execution_eligible"] is False


def test_every_row_binds_its_origin_and_never_carries_a_secret(corpus) -> None:
    for row in corpus["rows"]:
        assert len(row["origin_sha256"]) == 64
        assert row["chain_id"] > 0
        assert row["block_hash"].startswith("0x") and len(row["block_hash"]) == 66
        origin = REPO / row["origin_path"]
        if origin.exists():
            assert sha256_hex(origin.read_bytes()) == row["origin_sha256"]
        serialized = json.dumps(row)
        # A public endpoint may be named; a credentialed one, an auth header or key material
        # may not appear anywhere in a row.
        for url in re.findall(r"https?://[^\s\"']+", serialized):
            assert not re.search(r"(?i)(key|token|secret|auth|@)", url), url
        assert not re.search(
            r"(?i)(private_key|mnemonic|seed_phrase|authorization|bearer )", serialized
        )


def test_the_retained_hop_counts_match_the_reconciliation_record(corpus, table_payload) -> None:
    counters = [audit["counters"] for audit in corpus["audits"]]
    assert sum(c.get("aerodrome_v2_observed", 0) for c in counters) == 28
    assert sum(c.get("uniswap_v3_observed", 0) for c in counters) == 39
    assert sum(c.get("aerodrome_cl_observed", 0) for c in counters) == 13
    by_origin: dict[str, int] = {}
    for row in corpus["rows"]:
        by_origin[row["origin_path"]] = by_origin.get(row["origin_path"], 0) + 1
    assert by_origin["reports/research/l2-backrun-fees-20261203-quoter-base/quote.json"] == 12
    assert (
        by_origin["reports/research/l2-backrun-fees-20261203-quoter-arbitrum-official/quote.json"]
        == 5
    )
    counts = table_payload["row_counts"]
    assert counts["total"] == len(corpus["rows"])
    assert counts["with_model_comparison"] + counts["quoter_only"] == counts["total"]


def test_the_cl_class_is_not_bounded_by_the_retained_evidence(table_payload) -> None:
    cl = table_payload["classes"]["aerodrome_cl"]
    assert cl["audit_observations"] == 13
    assert cl["audit_exact_after_fee_fix"] == 0
    assert cl["error_bound_pips"] is None
    assert "does not bound the class" in cl["note"]


def test_no_class_carries_an_invented_bound(table_payload) -> None:
    for entry in table_payload["classes"].values():
        assert entry["error_bound_pips"] is None
        assert entry["error_bound_status"].startswith("OWNER DECISION")


def _table(**overrides: object) -> ModelErrorTable:
    classes: dict[str, VenueErrorClass] = {
        "uniswap_v3": VenueErrorClass(
            venue="uniswap_v3",
            quoter_observations=12,
            quoter_exact=12,
            max_abs_delta_pips=0,
            audit_observations=39,
            audit_exact_after_fee_fix=39,
            note="measured",
            error_bound_pips=None,
            error_bound_status="OWNER DECISION - not registered",
            status="research_filter_only",
        )
    }
    classes.update(overrides)  # type: ignore[arg-type]
    return ModelErrorTable(
        schema_version=TABLE_SCHEMA,
        execution_eligible=False,
        edge_claim="not_supported",
        status="research_filter_only",
        source_corpus_sha256="a" * 64,
        row_counts={
            "total": 1,
            "with_model_comparison": 1,
            "quoter_only": 0,
            "by_evidence": {"quoter": 1},
        },
        classes=classes,
    )


def test_screening_without_a_registered_bound_is_not_estimable() -> None:
    decision = screen(_table(), "uniswap_v3", model_gross=1_000, full_cost=10)
    assert decision.status == "not_estimable"
    assert decision.lower_gross is None
    assert "no registered error bound" in decision.reason


def test_a_registered_bound_can_only_reject_or_accept_never_inflate() -> None:
    bounded = _table(
        uniswap_v3=VenueErrorClass(
            venue="uniswap_v3",
            quoter_observations=12,
            quoter_exact=12,
            max_abs_delta_pips=0,
            audit_observations=39,
            audit_exact_after_fee_fix=39,
            note="measured",
            error_bound_pips=10_000,
            error_bound_status="registered for this test only",
            status="research_filter_only",
        )
    )
    kept = screen(bounded, "uniswap_v3", model_gross=1_000, full_cost=100)
    assert kept.status == "positive" and kept.lower_gross == 990
    dropped = screen(bounded, "uniswap_v3", model_gross=1_000, full_cost=990)
    assert dropped.status == "rejected"
    assert dropped.lower_gross == 990


def test_an_unknown_venue_class_is_refused() -> None:
    with pytest.raises(KeyError, match="no registered error class"):
        screen(_table(), "camelot_v2", model_gross=1_000, full_cost=10)


def test_non_integer_or_negative_amounts_are_refused() -> None:
    table = _table()
    with pytest.raises(TypeError):
        screen(table, "uniswap_v3", model_gross=1.0, full_cost=10)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="non-negative"):
        screen(table, "uniswap_v3", model_gross=-1, full_cost=10)


def test_rates_over_positives_stay_unmeasurable(table_payload) -> None:
    table = ModelErrorTable(**table_payload)
    decisions = [screen(table, "uniswap_v3", model_gross=1_000, full_cost=10)]
    summary = summarize(decisions)
    assert summary.not_estimable == 1 and summary.positives == 0
    assert summary.timely_rate == "not_estimable"
    assert summary.survival_rate == "not_estimable"
    assert "no registered error bound" in summary.reason


def test_the_table_rejects_an_execution_claim_or_a_mismatched_schema(table_payload) -> None:
    payload = dict(table_payload)
    payload["execution_eligible"] = True
    with pytest.raises(ValidationError):
        ModelErrorTable(**payload)
    payload = dict(table_payload)
    payload["schema_version"] = "oasis.model-error-table.v2"
    with pytest.raises(ValidationError):
        ModelErrorTable(**payload)


def test_the_table_refuses_a_class_key_that_disagrees_with_its_venue(table_payload) -> None:
    payload = json.loads(json.dumps(table_payload))
    payload["classes"]["uniswap_v3"]["venue"] = "aerodrome_cl"
    with pytest.raises(ValidationError, match="disagrees with its venue"):
        ModelErrorTable(**payload)


def test_row_counts_must_reconcile(table_payload) -> None:
    payload = json.loads(json.dumps(table_payload))
    payload["row_counts"]["quoter_only"] += 1
    with pytest.raises(ValidationError, match="reconcile"):
        ModelErrorTable(**payload)


def test_the_committed_table_parses_as_the_registered_model(table_payload) -> None:
    table = ModelErrorTable(**table_payload)
    assert set(table.classes) == set(table_payload["classes"])
    assert all(not entry.bounded for entry in table.classes.values())
    assert isinstance(screen(table, "aerodrome_cl", 10, 1), ScreeningDecision)


def test_screen_route_matches_single_hop_and_compounds_conservatively(table_payload) -> None:
    # Unbounded committed table stays not_estimable across multi-hop routes.
    unbounded = load_error_table(TABLE)
    decision = screen_route(unbounded, ["uniswap_v3", "aerodrome_cl"], 10_000, 10)
    assert decision.status == "not_estimable"
    assert decision.lower_gross is None

    # Register explicit test bounds on two venues: single-hop equals screen(), multi-hop adds.
    payload = json.loads(json.dumps(table_payload))
    payload["classes"]["uniswap_v3"]["error_bound_pips"] = 10_000  # 1%
    payload["classes"]["aerodrome_v2"]["error_bound_pips"] = 20_000  # 2%
    bounded = ModelErrorTable(**payload)
    assert screen_route(bounded, ["uniswap_v3"], 10_000, 100) == screen(
        bounded, "uniswap_v3", 10_000, 100
    )
    two_hop = screen_route(bounded, ["uniswap_v3", "aerodrome_v2"], 10_000, 9_700)
    assert two_hop.error_bound_pips == 30_000
    assert two_hop.lower_gross == 9_700
    assert two_hop.status == "rejected"
    two_hop_ok = screen_route(bounded, ["uniswap_v3", "aerodrome_v2"], 10_000, 9_699)
    assert two_hop_ok.status == "positive"

    # Unregistered venue stays not_estimable instead of crashing or assuming zero error.
    unknown = screen_route(bounded, ["uniswap_v3", "camelot_v2"], 10_000, 1)
    assert unknown.status == "not_estimable"
    assert "camelot_v2" in unknown.reason
