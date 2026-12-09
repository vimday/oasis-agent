"""Typed research input manifest: three explicit layers, fail-closed, unknown items visible.

The fixtures are synthetic and validate the manifest contract only: they say nothing about
any real dataset, pool or market.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.research.input_manifest import (
    MANIFEST_FILE_LIMIT,
    MANIFEST_SCHEMA,
    InputManifestRefused,
    manifest_digest,
    parse_manifest,
    read_manifest,
    validate_manifest,
)

RAW = b'{"block":12}'
RAW_DIGEST = sha256_hex(RAW)
REQUEST_DIGEST = "a" * 64
DECODER_DIGEST = "c" * 64
OTHER_DIGEST = "d" * 64
BLOCK_HASH = "0x" + "b" * 64
RETRIEVED_AT = "2026-12-09T00:00:00+00:00"


def raw_ref(**overrides: Any) -> dict[str, Any]:
    ref: dict[str, Any] = {
        "path": f"raw/{RAW_DIGEST}.json",
        "sha256": RAW_DIGEST,
        "byte_length": len(RAW),
        "kind": "chain_evidence",
        "source": "local_fork",
        "retrieved_at": RETRIEVED_AT,
        "request_sha256": REQUEST_DIGEST,
        "raw_response_sha256": RAW_DIGEST,
        "interpretation_sha256": None,
        "chain_id": 8453,
        "block_number": 12,
        "block_hash": BLOCK_HASH,
    }
    return ref | overrides


def decoded_ref(**overrides: Any) -> dict[str, Any]:
    ref: dict[str, Any] = {
        "schema_id": "oasis.pool-snapshot.v1",
        "raw_sha256": RAW_DIGEST,
        "decoder_module": "src/oasis_agent/fastpath/state_sync.py",
        "decoder_sha256": DECODER_DIGEST,
        "record_count": 3,
        "unresolved_records": 1,
    }
    return ref | overrides


def assumed(**overrides: Any) -> dict[str, Any]:
    layer: dict[str, Any] = {
        "coverage": {"unit": "block", "expected": 10, "observed": 10},
        "gaps": [],
        "reorgs": [],
        "time_uncertainty": {"basis": "block_timestamp", "max_abs_error_ms": 2_000},
        "cl_state": {"status": "exact", "detail": "pool state rebuilt from retained logs"},
        "exact_tick_coverage": {"expected": 4, "exact": 4},
        "source_quorum": {
            "sources": ["local_fork", "public_rpc"],
            "independent_confirmations": 2,
            "required_confirmations": 2,
            "quorum_met": True,
        },
    }
    return layer | overrides


def manifest_data(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "schema": MANIFEST_SCHEMA,
        "execution_eligible": False,
        "raw_bytes": [raw_ref()],
        "decoded": [decoded_ref()],
        "assumed": assumed(),
        "unresolved": [],
    }
    return data | overrides


def refuse(data: dict[str, Any]) -> str:
    with pytest.raises(InputManifestRefused) as refused:
        validate_manifest(data)
    return refused.value.category


def test_a_valid_manifest_round_trips_and_keeps_unknown_items_visible() -> None:
    data = manifest_data(
        raw_bytes=[
            raw_ref(
                kind="offline_artifact",
                source="retained_replay",
                request_sha256=None,
                interpretation_sha256=None,
                chain_id=None,
                block_number=None,
                block_hash=None,
            )
        ],
        assumed=assumed(
            coverage={"unit": "block", "expected": 10, "observed": 8},
            gaps=[
                {
                    "kind": "missing_block",
                    "unit": "block",
                    "first": 4,
                    "last": 5,
                    "description": "two blocks were never delivered",
                }
            ],
        ),
        unresolved=[
            {
                "layer": "assumed",
                "field": "assumed.coverage",
                "reason": "two blocks of the expected range are absent",
            }
        ],
    )
    manifest = validate_manifest(data)
    serialized = canonical_json(manifest.model_dump(mode="json", by_alias=True))
    assert json.loads(serialized) == data
    assert manifest_digest(manifest) == sha256_hex(serialized)
    assert validate_manifest(json.loads(serialized)) == manifest
    # An absent value stays null and an unresolved item stays listed, never dropped.
    retained = json.loads(serialized)["raw_bytes"][0]
    assert retained["interpretation_sha256"] is None
    assert retained["request_sha256"] is None
    assert retained["chain_id"] is None
    assert retained["block_number"] is None
    assert retained["block_hash"] is None
    assert len(json.loads(serialized)["unresolved"]) == 1
    assert json.loads(serialized)["execution_eligible"] is False


def test_the_digest_changes_with_the_declared_inputs() -> None:
    base = validate_manifest(manifest_data())
    other = validate_manifest(manifest_data(raw_bytes=[raw_ref(source="public_rpc")]))
    assert manifest_digest(base) != manifest_digest(other)
    assert base.digest == manifest_digest(base)


def test_an_offline_artifact_needs_no_chain_binding() -> None:
    manifest = validate_manifest(
        manifest_data(
            raw_bytes=[
                raw_ref(
                    kind="offline_artifact",
                    source="retained_replay",
                    request_sha256=None,
                    chain_id=None,
                    block_number=None,
                    block_hash=None,
                )
            ]
        )
    )
    assert manifest.raw_bytes[0].kind == "offline_artifact"


@pytest.mark.parametrize(
    "missing", ["schema", "execution_eligible", "raw_bytes", "decoded", "assumed", "unresolved"]
)
def test_a_missing_required_field_refuses(missing: str) -> None:
    data = manifest_data()
    del data[missing]
    assert refuse(data) == "manifest_malformed"


def test_a_missing_nested_field_refuses() -> None:
    data = manifest_data()
    del data["assumed"]["time_uncertainty"]
    assert refuse(data) == "manifest_malformed"
    data = manifest_data()
    del data["raw_bytes"][0]["retrieved_at"]
    assert refuse(data) == "manifest_malformed"


def test_an_extra_field_refuses() -> None:
    assert refuse(manifest_data(note="added later")) == "manifest_malformed"
    data = manifest_data()
    data["assumed"]["coverage"]["note"] = "added later"
    assert refuse(data) == "manifest_malformed"


def test_execution_eligible_must_stay_false() -> None:
    assert refuse(manifest_data(execution_eligible=True)) == "manifest_malformed"


def test_a_float_quantity_refuses() -> None:
    data = manifest_data()
    data["assumed"]["coverage"]["observed"] = 10.0
    assert refuse(data) == "manifest_malformed"


@pytest.mark.parametrize(
    ("path", "category"),
    [
        ("raw/payload.json", "raw_path_not_content_addressed"),
        (f"/raw/{RAW_DIGEST}.json", "raw_path_not_relative"),
        (f"raw/../{RAW_DIGEST}.json", "raw_path_not_relative"),
        (f"raw\\{RAW_DIGEST}.json", "raw_path_not_relative"),
    ],
)
def test_a_retained_path_must_be_relative_and_content_addressed(path: str, category: str) -> None:
    assert refuse(manifest_data(raw_bytes=[raw_ref(path=path)])) == category


def test_the_retained_bytes_must_be_the_raw_response() -> None:
    assert (
        refuse(manifest_data(raw_bytes=[raw_ref(raw_response_sha256=OTHER_DIGEST)]))
        == "raw_response_not_retained_bytes"
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("chain_id", None),
        ("block_number", None),
        ("block_hash", None),
        ("request_sha256", None),
    ],
)
def test_chain_evidence_needs_its_full_binding(field: str, value: Any) -> None:
    data = manifest_data(raw_bytes=[raw_ref(**{field: value})])
    assert refuse(data) == "chain_evidence_binding_incomplete"


def test_an_offline_artifact_cannot_claim_a_chain_binding() -> None:
    data = manifest_data(raw_bytes=[raw_ref(kind="offline_artifact")])
    assert refuse(data) == "offline_artifact_chain_binding_unexpected"


def test_a_timestamp_must_carry_a_zone() -> None:
    data = manifest_data(raw_bytes=[raw_ref(retrieved_at="2026-12-09T00:00:00")])
    assert refuse(data) == "timestamp_not_iso8601_with_zone"
    data = manifest_data(
        assumed=assumed(
            reorgs=[
                {
                    "block_number": 12,
                    "orphaned_hash": BLOCK_HASH,
                    "canonical_hash": "0x" + "e" * 64,
                    "detected_at": "yesterday",
                }
            ]
        )
    )
    assert refuse(data) == "timestamp_not_iso8601_with_zone"


def test_a_decoded_view_must_name_retained_bytes() -> None:
    data = manifest_data(decoded=[decoded_ref(raw_sha256=OTHER_DIGEST)])
    assert refuse(data) == "decoded_raw_reference_unknown"


def test_one_payload_path_or_view_cannot_be_listed_twice() -> None:
    assert refuse(manifest_data(raw_bytes=[raw_ref(), raw_ref()])) == "raw_bytes_duplicate_digest"
    shared = f"raw/{RAW_DIGEST}/{OTHER_DIGEST}.json"
    data = manifest_data(
        raw_bytes=[
            raw_ref(path=shared),
            raw_ref(
                path=shared,
                sha256=OTHER_DIGEST,
                raw_response_sha256=OTHER_DIGEST,
            ),
        ],
        decoded=[decoded_ref(), decoded_ref(raw_sha256=OTHER_DIGEST)],
    )
    assert refuse(data) == "raw_bytes_duplicate_path"
    assert refuse(manifest_data(decoded=[decoded_ref(), decoded_ref()])) == "decoded_duplicate_view"


@pytest.mark.parametrize(
    "layer",
    [
        {"coverage": {"unit": "block", "expected": 10, "observed": 8}},
        {
            "cl_state": {"status": "approximate", "detail": "state rebuilt from retained logs"},
            "exact_tick_coverage": {"expected": 4, "exact": 2},
        },
    ],
)
def test_a_shortfall_must_be_declared_as_a_gap(layer: dict[str, Any]) -> None:
    data = manifest_data(assumed=assumed(**layer))
    assert refuse(data) == "coverage_shortfall_undeclared"


def test_an_unpriced_or_unreconciled_gap_must_stay_visible() -> None:
    gap = {
        "kind": "unpriced",
        "unit": "block",
        "first": None,
        "last": None,
        "description": "no price was established for this block",
    }
    data = manifest_data(
        assumed=assumed(
            coverage={"unit": "block", "expected": 10, "observed": 9},
            gaps=[gap],
        )
    )
    assert refuse(data) == "unresolved_items_not_declared"
    listed = manifest_data(
        assumed=assumed(coverage={"unit": "block", "expected": 10, "observed": 9}, gaps=[gap]),
        unresolved=[
            {"layer": "assumed", "field": "assumed.gaps[0]", "reason": "no price for one block"}
        ],
    )
    assert validate_manifest(listed).unresolved[0].layer == "assumed"


@pytest.mark.parametrize(
    ("status", "ticks"),
    [
        ("exact", {"expected": 4, "exact": 3}),
        ("unresolved", {"expected": 4, "exact": 1}),
        ("not_applicable", {"expected": 4, "exact": 0}),
    ],
)
def test_the_concentrated_liquidity_state_must_match_the_tick_coverage(
    status: str, ticks: dict[str, int]
) -> None:
    data = manifest_data(
        assumed=assumed(
            cl_state={"status": status, "detail": "state rebuilt from retained logs"},
            exact_tick_coverage=ticks,
            gaps=[
                {
                    "kind": "missing_tick",
                    "unit": "tick",
                    "first": None,
                    "last": None,
                    "description": "ticks outside the retained range",
                }
            ],
        )
    )
    assert refuse(data) == "cl_state_tick_coverage_conflict"


def test_an_unresolved_state_with_no_ticks_is_accepted() -> None:
    manifest = validate_manifest(
        manifest_data(
            assumed=assumed(
                cl_state={"status": "unresolved", "detail": "no pool state was reconstructed"},
                exact_tick_coverage={"expected": 4, "exact": 0},
                gaps=[
                    {
                        "kind": "missing_tick",
                        "unit": "tick",
                        "first": 0,
                        "last": 3,
                        "description": "no tick was reconstructed",
                    }
                ],
            )
        )
    )
    assert manifest.assumed.cl_state.status == "unresolved"


@pytest.mark.parametrize(
    "uncertainty",
    [
        {"basis": "unknown", "max_abs_error_ms": 0},
        {"basis": "host_clock", "max_abs_error_ms": None},
    ],
)
def test_time_uncertainty_must_be_consistent(uncertainty: dict[str, Any]) -> None:
    data = manifest_data(assumed=assumed(time_uncertainty=uncertainty))
    assert refuse(data) == "time_uncertainty_inconsistent"


def test_an_unknown_time_basis_stays_visible_without_a_bound() -> None:
    manifest = validate_manifest(
        manifest_data(
            assumed=assumed(time_uncertainty={"basis": "unknown", "max_abs_error_ms": None})
        )
    )
    assert manifest.assumed.time_uncertainty.max_abs_error_ms is None


@pytest.mark.parametrize(
    ("quorum", "category"),
    [
        (
            {
                "sources": ["local_fork", "public_rpc"],
                "independent_confirmations": 1,
                "required_confirmations": 2,
                "quorum_met": True,
            },
            "source_quorum_inconsistent",
        ),
        (
            {
                "sources": ["local_fork"],
                "independent_confirmations": 2,
                "required_confirmations": 1,
                "quorum_met": True,
            },
            "source_quorum_inconsistent",
        ),
        (
            {
                "sources": ["local_fork", "local_fork"],
                "independent_confirmations": 2,
                "required_confirmations": 1,
                "quorum_met": True,
            },
            "source_quorum_sources_repeated",
        ),
    ],
)
def test_the_source_quorum_must_match_its_counts(quorum: dict[str, Any], category: str) -> None:
    assert refuse(manifest_data(assumed=assumed(source_quorum=quorum))) == category


@pytest.mark.parametrize(
    ("gap", "category"),
    [
        (
            {
                "kind": "missing_block",
                "unit": "block",
                "first": 4,
                "last": None,
                "description": "one bound only",
            },
            "gap_range_incomplete",
        ),
        (
            {
                "kind": "missing_block",
                "unit": "block",
                "first": 9,
                "last": 4,
                "description": "reversed",
            },
            "gap_range_reversed",
        ),
    ],
)
def test_a_gap_range_must_be_complete_and_ordered(gap: dict[str, Any], category: str) -> None:
    data = manifest_data(
        assumed=assumed(
            coverage={"unit": "block", "expected": 10, "observed": 9},
            gaps=[gap],
        )
    )
    assert refuse(data) == category


def test_a_reorg_needs_two_different_hashes() -> None:
    data = manifest_data(
        assumed=assumed(
            reorgs=[
                {
                    "block_number": 12,
                    "orphaned_hash": BLOCK_HASH,
                    "canonical_hash": BLOCK_HASH,
                    "detected_at": RETRIEVED_AT,
                }
            ]
        )
    )
    assert refuse(data) == "reorg_hashes_equal"


def test_counts_cannot_exceed_their_population() -> None:
    data = manifest_data()
    data["assumed"]["coverage"] = {"unit": "block", "expected": 4, "observed": 5}
    assert refuse(data) == "coverage_observed_exceeds_expected"
    data = manifest_data()
    data["assumed"]["exact_tick_coverage"] = {"expected": 2, "exact": 3}
    assert refuse(data) == "tick_coverage_exact_exceeds_expected"
    assert (
        refuse(manifest_data(decoded=[decoded_ref(record_count=1, unresolved_records=2)]))
        == "decoded_unresolved_exceeds_records"
    )


@pytest.mark.parametrize(
    ("raw", "category"),
    [
        (b'{"schema":"a","schema":"b"}', "manifest_duplicate_key"),
        (b"{", "manifest_not_json"),
        (b"[]", "manifest_malformed"),
        (b"{" + b" " * (MANIFEST_FILE_LIMIT + 1) + b"}", "manifest_too_large"),
    ],
)
def test_parsing_refuses_anything_but_one_strict_object(raw: bytes, category: str) -> None:
    with pytest.raises(InputManifestRefused) as refused:
        parse_manifest(raw)
    assert refused.value.category == category


def test_read_manifest_reads_retained_bytes_and_refuses_a_missing_file(tmp_path: Path) -> None:
    path = tmp_path / "manifest.json"
    path.write_bytes(canonical_json(manifest_data()) + b"\n")
    assert read_manifest(path).digest == validate_manifest(manifest_data()).digest
    with pytest.raises(InputManifestRefused) as refused:
        read_manifest(tmp_path / "absent.json")
    assert refused.value.category == "manifest_unreadable"
