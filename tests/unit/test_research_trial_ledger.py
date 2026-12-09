"""Append-only trial ledger: chain verification, one trial per id, and the gate that
refuses to compute a multiple-testing statistic it cannot derive.

Every fixture here is synthetic and validates the ledger contract only: nothing here
measures a market, prices anything or claims an edge.
"""

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

import scripts.check_trial_ledger as ledger_cli
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.research.trial_ledger import (
    GATE_REASONS,
    GATE_SCHEMA,
    LINE_LIMIT,
    TRIAL_LEDGER_SCHEMA,
    ChainRefused,
    TrialEntry,
    TrialLedgerRefused,
    TrialRecord,
    append_chained_entry,
    append_trial,
    entry_digest,
    genesis_prev_sha256,
    multiple_testing_gate,
    read_ledger,
    validate_record,
)

DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
DIGEST_C = "c" * 64


def record_data(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "trial_id": "trial-001",
        "plan_sha256": DIGEST_A,
        "dataset_sha256": DIGEST_B,
        "trial_class": "exploration",
        "outcome": "completed",
        "parameters_sha256": DIGEST_C,
        "denominators": {
            "sample_unit": "block",
            "sample_denominator": 120,
            "independent_windows": 0,
            "unresolved_samples": 4,
        },
        "edge_claim": "not_supported",
        "correction": {"method": "none", "reason": "one exploratory trial, no family yet"},
    }
    return data | overrides


def record(**overrides: Any) -> TrialRecord:
    return validate_record(record_data(**overrides))


def lines(path: Path) -> list[bytes]:
    return path.read_bytes().split(b"\n")[:-1]


def entry_of(path: Path, index: int = -1) -> dict[str, Any]:
    raw = lines(path)[index]
    parsed = json.loads(raw)
    assert isinstance(parsed, dict)
    return parsed


def rewrite_line(path: Path, index: int, entry: dict[str, Any]) -> None:
    kept = lines(path)
    kept[index] = canonical_json(entry)
    path.write_bytes(b"\n".join(kept) + b"\n")


def test_append_writes_one_canonical_chained_line_per_trial(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    first = append_trial(ledger, record())
    second = append_trial(ledger, record(trial_id="trial-002", trial_class="calibration"))
    written = lines(ledger)
    assert len(written) == 2
    for line, entry in zip(written, (first, second), strict=True):
        assert line == canonical_json(entry.model_dump(mode="json", by_alias=True))
    assert first.sequence == 1
    assert first.prev_sha256 == genesis_prev_sha256(TRIAL_LEDGER_SCHEMA)
    assert second.sequence == 2
    assert second.prev_sha256 == first.entry_sha256
    for entry in (first, second):
        body = entry.model_dump(mode="json", by_alias=True)
        assert entry.entry_sha256 == entry_digest(body)
        assert body["schema"] == TRIAL_LEDGER_SCHEMA
        assert body["execution_eligible"] is False
        assert body["edge_claim"] == "not_supported"


def test_read_ledger_returns_the_whole_verified_chain(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    append_trial(ledger, record())
    append_trial(ledger, record(trial_id="trial-002"))
    verified = read_ledger(ledger)
    assert verified.path == ledger
    assert [entry.trial_id for entry in verified.entries] == ["trial-001", "trial-002"]
    assert verified.head_sha256 == verified.entries[-1].entry_sha256


def test_an_empty_ledger_verifies_at_the_genesis_head(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_bytes(b"")
    verified = read_ledger(ledger)
    assert verified.entries == ()
    assert verified.head_sha256 == genesis_prev_sha256(TRIAL_LEDGER_SCHEMA)


def test_a_repeated_trial_id_refuses_and_writes_nothing(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    append_trial(ledger, record())
    before = ledger.read_bytes()
    with pytest.raises(TrialLedgerRefused) as refused:
        append_trial(ledger, record(trial_id="trial-001", outcome="inconclusive"))
    assert refused.value.category == "trial_id_already_recorded"
    assert ledger.read_bytes() == before


def test_an_edited_line_refuses(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    append_trial(ledger, record())
    append_trial(ledger, record(trial_id="trial-002"))
    entry = entry_of(ledger, 0)
    entry["outcome"] = "blocked"
    rewrite_line(ledger, 0, entry)
    with pytest.raises(TrialLedgerRefused) as refused:
        read_ledger(ledger)
    assert refused.value.category == "entry_digest_mismatch"


def test_a_reordered_line_refuses(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    append_trial(ledger, record())
    append_trial(ledger, record(trial_id="trial-002"))
    kept = lines(ledger)
    ledger.write_bytes(b"\n".join([kept[1], kept[0]]) + b"\n")
    with pytest.raises(TrialLedgerRefused) as refused:
        read_ledger(ledger)
    assert refused.value.category == "chain_broken"


def test_an_inserted_line_refuses(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    append_trial(ledger, record())
    append_trial(ledger, record(trial_id="trial-002"))
    kept = lines(ledger)
    ledger.write_bytes(b"\n".join([kept[0], kept[0], kept[1]]) + b"\n")
    with pytest.raises(TrialLedgerRefused) as refused:
        read_ledger(ledger)
    assert refused.value.category == "chain_broken"


def test_a_dropped_tail_is_a_shorter_chain_with_another_head(tmp_path: Path) -> None:
    # An append-only chain cannot show that its own tail was removed; only a head digest
    # held elsewhere can, which is why a review package binds the head it read.
    ledger = tmp_path / "ledger.jsonl"
    append_trial(ledger, record())
    append_trial(ledger, record(trial_id="trial-002"))
    head = read_ledger(ledger).head_sha256
    kept = lines(ledger)
    ledger.write_bytes(kept[0] + b"\n")
    truncated = read_ledger(ledger)
    assert len(truncated.entries) == 1
    assert truncated.head_sha256 != head


def test_a_non_canonical_line_refuses(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    append_trial(ledger, record())
    entry = entry_of(ledger)
    kept = lines(ledger)
    kept[0] = json.dumps(entry, sort_keys=True, indent=None, separators=(", ", ": ")).encode()
    ledger.write_bytes(b"\n".join(kept) + b"\n")
    with pytest.raises(TrialLedgerRefused) as refused:
        read_ledger(ledger)
    assert refused.value.category == "line_not_canonical"


@pytest.mark.parametrize(
    ("raw", "category"),
    [
        (b'{"a":1,"a":2}', "line_duplicate_key"),
        (b"", "line_empty"),
        (b"[1]", "line_not_object"),
        (b"not json", "line_not_json"),
        (b"{" + b" " * (LINE_LIMIT + 1) + b"}", "line_too_large"),
    ],
)
def test_a_line_that_is_not_one_canonical_object_refuses(
    tmp_path: Path, raw: bytes, category: str
) -> None:
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_bytes(raw + b"\n")
    with pytest.raises(TrialLedgerRefused) as refused:
        read_ledger(ledger)
    assert refused.value.category == category


def test_an_unterminated_last_line_refuses(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    append_trial(ledger, record())
    ledger.write_bytes(ledger.read_bytes()[:-1])
    with pytest.raises(TrialLedgerRefused) as refused:
        read_ledger(ledger)
    assert refused.value.category == "line_unterminated"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("outcome", "profitable"),
        ("edge_claim", "supported"),
        ("execution_eligible", True),
        ("sample_denominator", 12.0),
        ("trial_id", "TRIAL 001"),
        ("plan_sha256", "A" * 64),
    ],
)
def test_a_line_the_strict_model_refuses_is_not_an_entry(
    tmp_path: Path, field: str, value: Any
) -> None:
    ledger = tmp_path / "ledger.jsonl"
    append_trial(ledger, record())
    entry = entry_of(ledger)
    if field == "sample_denominator":
        entry["denominators"][field] = value
    else:
        entry[field] = value
    rewrite_line(ledger, 0, entry)
    with pytest.raises(TrialLedgerRefused) as refused:
        read_ledger(ledger)
    assert refused.value.category == "entry_malformed"


def test_a_line_missing_or_adding_a_field_refuses(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    append_trial(ledger, record())
    entry = entry_of(ledger)
    missing = {k: v for k, v in entry.items() if k != "parameters_sha256"}
    rewrite_line(ledger, 0, missing)
    with pytest.raises(TrialLedgerRefused) as refused:
        read_ledger(ledger)
    assert refused.value.category == "entry_malformed"
    rewrite_line(ledger, 0, entry | {"note": "added after the fact"})
    with pytest.raises(TrialLedgerRefused) as refused:
        read_ledger(ledger)
    assert refused.value.category == "entry_malformed"


def test_a_line_of_another_schema_refuses(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    append_trial(ledger, record())
    entry = entry_of(ledger)
    rewrite_line(ledger, 0, entry | {"schema": "oasis.other.v1"})
    with pytest.raises(TrialLedgerRefused) as refused:
        read_ledger(ledger)
    assert refused.value.category == "entry_schema_mismatch"


def test_a_missing_ledger_refuses(tmp_path: Path) -> None:
    with pytest.raises(TrialLedgerRefused) as refused:
        read_ledger(tmp_path / "absent.jsonl")
    assert refused.value.category == "ledger_unreadable"


def test_a_body_may_not_carry_a_chain_field(tmp_path: Path) -> None:
    with pytest.raises(ChainRefused) as refused:
        append_chained_entry(
            tmp_path / "ledger.jsonl",
            schema=TRIAL_LEDGER_SCHEMA,
            model=TrialEntry,
            body={"sequence": 7},
        )
    assert refused.value.category == "entry_body_reserved_key"
    assert not (tmp_path / "ledger.jsonl").exists()


@pytest.mark.parametrize(
    ("overrides", "category"),
    [
        ({"trial_class": "final_holdout"}, "final_holdout_without_independent_window"),
        (
            {
                "denominators": {
                    "sample_unit": "block",
                    "sample_denominator": 2,
                    "independent_windows": 0,
                    "unresolved_samples": 3,
                }
            },
            "denominator_unresolved_exceeds_samples",
        ),
        ({"edge_claim": "supported"}, "record_malformed"),
        ({"plan_sha256": "abc"}, "record_malformed"),
        ({"trial_id": "Trial 1"}, "record_malformed"),
        ({"outcome": "profitable"}, "record_malformed"),
        ({"correction": {"method": "bonferroni", "reason": ""}}, "record_malformed"),
    ],
)
def test_a_record_that_breaks_the_contract_refuses(
    overrides: dict[str, Any], category: str
) -> None:
    with pytest.raises(TrialLedgerRefused) as refused:
        record(**overrides)
    assert refused.value.category == category


def test_a_record_missing_or_adding_a_field_refuses() -> None:
    data = record_data()
    del data["dataset_sha256"]
    with pytest.raises(TrialLedgerRefused) as refused:
        validate_record(data)
    assert refused.value.category == "record_malformed"
    with pytest.raises(TrialLedgerRefused) as refused:
        validate_record(record_data() | {"return_bps": 12})
    assert refused.value.category == "record_malformed"


def test_the_gate_refuses_without_a_preregistered_minimum(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    append_trial(ledger, record())
    document = multiple_testing_gate(read_ledger(ledger), minimum_independent_holdout_windows=None)
    assert document["schema"] == GATE_SCHEMA
    assert document["status"] == "not_estimable"
    assert document["reasons"] == [GATE_REASONS[0], GATE_REASONS[2]]
    assert document["preregistered_minimum_independent_holdout_windows"] is None
    assert document["preregistered_minimum_status"] == "owner_decision_unset"
    assert document["deflated_sharpe_ratio"] is None
    assert document["probability_of_backtest_overfitting"] is None
    assert document["estimators"] == "not_implemented"
    assert document["execution_eligible"] is False
    assert document["limits"]["economic_thresholds"] == "OWNER DECISION"
    assert document["gate_sha256"] == sha256_hex(
        canonical_json({k: v for k, v in document.items() if k != "gate_sha256"})
    )


def test_the_gate_counts_only_final_holdout_windows(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    append_trial(ledger, record())
    append_trial(
        ledger,
        record(
            trial_id="trial-002",
            trial_class="calibration",
            denominators={
                "sample_unit": "block",
                "sample_denominator": 10,
                "independent_windows": 9,
                "unresolved_samples": 0,
            },
        ),
    )
    append_trial(
        ledger,
        record(
            trial_id="trial-003",
            trial_class="final_holdout",
            denominators={
                "sample_unit": "window",
                "sample_denominator": 10,
                "independent_windows": 2,
                "unresolved_samples": 0,
            },
        ),
    )
    document = multiple_testing_gate(read_ledger(ledger), minimum_independent_holdout_windows=3)
    assert document["trials_total"] == 3
    assert document["trials_by_class"] == {
        "exploration": 1,
        "calibration": 1,
        "validation": 0,
        "final_holdout": 1,
    }
    assert document["final_holdout_trials"] == 1
    assert document["independent_final_holdout_windows"] == 2
    assert document["reasons"] == [GATE_REASONS[1], GATE_REASONS[2]]
    assert document["deflated_sharpe_ratio"] is None
    assert document["probability_of_backtest_overfitting"] is None


def test_the_gate_still_returns_no_number_when_the_minimum_is_met(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    append_trial(
        ledger,
        record(
            trial_class="final_holdout",
            denominators={
                "sample_unit": "window",
                "sample_denominator": 10,
                "independent_windows": 4,
                "unresolved_samples": 0,
            },
        ),
    )
    document = multiple_testing_gate(read_ledger(ledger), minimum_independent_holdout_windows=4)
    assert document["reasons"] == [GATE_REASONS[2]]
    assert document["status"] == "not_estimable"
    assert document["deflated_sharpe_ratio"] is None
    assert document["probability_of_backtest_overfitting"] is None
    assert document["preregistered_minimum_status"] == "caller_supplied"


@pytest.mark.parametrize("minimum", [0, -1, True])
def test_the_gate_refuses_a_minimum_that_is_not_a_positive_integer(
    tmp_path: Path, minimum: Any
) -> None:
    ledger = tmp_path / "ledger.jsonl"
    append_trial(ledger, record())
    with pytest.raises(TrialLedgerRefused) as refused:
        multiple_testing_gate(read_ledger(ledger), minimum_independent_holdout_windows=minimum)
    assert refused.value.category == "preregistered_minimum_invalid"


def test_competing_writers_serialize_under_the_lock(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    records = [record(trial_id=f"trial-{index:03d}") for index in range(12)]

    def write(entry: TrialRecord) -> None:
        append_trial(ledger, entry)

    with ThreadPoolExecutor(max_workers=4) as pool:
        for future in [pool.submit(write, entry) for entry in records]:
            future.result()
    verified = read_ledger(ledger)
    assert sorted(entry.trial_id for entry in verified.entries) == sorted(
        entry.trial_id for entry in records
    )
    assert [entry.sequence for entry in verified.entries] == list(range(1, 13))


def test_the_check_cli_verifies_the_chain_and_blocks_the_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    desk = tmp_path / "desk"
    desk.mkdir()
    ledger = desk / "ledger.jsonl"
    append_trial(
        ledger,
        record(
            trial_class="final_holdout",
            denominators={
                "sample_unit": "window",
                "sample_denominator": 10,
                "independent_windows": 2,
                "unresolved_samples": 0,
            },
        ),
    )
    out = tmp_path / "gate.json"
    monkeypatch.setattr(sys, "argv", ["x", "--ledger", str(ledger), "--out", str(out)])
    assert ledger_cli.main() == 3
    assert "not_estimable" in capsys.readouterr().out
    document = json.loads(out.read_bytes())
    assert document["schema"] == GATE_SCHEMA
    assert document["execution_eligible"] is False
    assert document["reasons"] == [GATE_REASONS[0], GATE_REASONS[2]]
    assert document["deflated_sharpe_ratio"] is None
    # A pre-registered minimum that the ledger meets still produces no number.
    out.unlink()
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "x",
            "--ledger",
            str(ledger),
            "--minimum-independent-holdout-windows",
            "2",
            "--out",
            str(out),
        ],
    )
    assert ledger_cli.main() == 3
    assert json.loads(out.read_bytes())["reasons"] == [GATE_REASONS[2]]


def test_the_check_cli_refuses_a_tampered_ledger_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    desk = tmp_path / "desk"
    desk.mkdir()
    ledger = desk / "ledger.jsonl"
    append_trial(ledger, record())
    entry = entry_of(ledger)
    rewrite_line(ledger, 0, entry | {"outcome": "blocked"})
    out = tmp_path / "gate.json"
    monkeypatch.setattr(sys, "argv", ["x", "--ledger", str(ledger), "--out", str(out)])
    assert ledger_cli.main() == 2
    assert "entry_digest_mismatch" in capsys.readouterr().err
    assert not out.exists()


def test_the_check_cli_refuses_an_output_inside_the_ledger_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk = tmp_path / "desk"
    desk.mkdir()
    ledger = desk / "ledger.jsonl"
    append_trial(ledger, record())
    monkeypatch.setattr(sys, "argv", ["x", "--ledger", str(ledger), "--out", str(desk / "g.json")])
    with pytest.raises(SystemExit) as exit_info:
        ledger_cli.main()
    assert exit_info.value.code == 2
    assert not (desk / "g.json").exists()


def test_the_check_cli_never_overwrites_an_existing_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk = tmp_path / "desk"
    desk.mkdir()
    ledger = desk / "ledger.jsonl"
    append_trial(ledger, record())
    out = tmp_path / "gate.json"
    out.write_bytes(b"retained")
    monkeypatch.setattr(sys, "argv", ["x", "--ledger", str(ledger), "--out", str(out)])
    assert ledger_cli.main() == 2
    assert out.read_bytes() == b"retained"
