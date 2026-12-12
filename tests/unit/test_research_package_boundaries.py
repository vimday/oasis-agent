"""Boundaries of the research desk layer: no execution path, no execution eligibility.

Two properties are enforced here rather than assumed:

1. No module under `src/oasis_agent/research/` reaches an execution, signing or broadcast
   module, statically or through any import it makes. The check parses the package source
   and walks the repository's own import graph, so it holds without importing anything.
2. Every artifact this layer serializes carries `execution_eligible: false`.

The spot experiment is the pattern this layer mirrors, so its own semantics are checked
here too: `spot_plan` is unmodified and a plan digest bound twice is refused by the
cross-experiment registry.
"""

import ast
import json
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal

import pytest

import scripts.build_review_package as build_cli
import scripts.check_trial_ledger as ledger_cli
import scripts.verify_research_package as verify_cli
from oasis_agent.launch.spot_experiment import COMPARATOR
from oasis_agent.launch.spot_plan import (
    PLAN_SCHEMA,
    PlanRefused,
    binding,
    canonical,
    plan_digest,
    require_unplanned,
    validate_plan,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.research import (
    desk as research_desk,
)
from oasis_agent.research import (
    input_manifest,
    plan_registry,
    review_package,
    trial_ledger,
)
from oasis_agent.research import (
    statistics as research_statistics,
)

from .test_research_review_package import build, build_argv, manifest_data, workspace, write_inputs
from .test_research_trial_ledger import record

ROOT = Path(__file__).parents[2]
SRC = ROOT / "src"
RESEARCH_PACKAGE = "oasis_agent.research"
# Signing, broadcasting and authority paths: reaching one of these would make a research
# artifact able to act, which no part of this layer may do.
FORBIDDEN_PREFIXES = ("oasis_agent.execution", "oasis_agent.live")
FORBIDDEN_BASENAMES = frozenset(
    {"signer", "signing", "broadcast", "wallet", "key_provider", "authority"}
)
# The layer is strategy-agnostic: it may reach the shared models and itself, nothing else.
ALLOWED_PREFIXES = ("oasis_agent.models", "oasis_agent.research")


def _modules() -> dict[str, Path]:
    """Every module of the installed package, by dotted name."""
    found: dict[str, Path] = {}
    for path in sorted(SRC.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        parts = path.relative_to(SRC).with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        found[".".join(parts)] = path
    return found


def _imports(path: Path, module: str) -> set[str]:
    """Every module this file imports at any depth, resolved statically."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    parts = module.split(".")
    is_package = path.name == "__init__.py"

    def resolve(level: int, base: str | None) -> str:
        if level == 0 and base:
            return base
        keep = len(parts) - level + (1 if is_package else 0)
        prefix = parts[:keep]
        return ".".join((*prefix, base)) if base else ".".join(prefix)

    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            found.add(resolve(node.level, node.module))
    return found


def _graph(modules: dict[str, Path]) -> dict[str, set[str]]:
    graph = {module: _imports(path, module) for module, path in modules.items()}
    for module, edges in graph.items():
        # Importing a module executes its packages, so a package init is an edge too.
        parts = module.split(".")
        edges |= {".".join(parts[:index]) for index in range(1, len(parts))}
    return graph


def _closure(graph: dict[str, set[str]], seeds: Iterable[str]) -> set[str]:
    seen = set(seeds)
    stack = list(seeds)
    while stack:
        for imported in graph.get(stack.pop(), ()):
            if imported not in seen:
                seen.add(imported)
                stack.append(imported)
    return seen


def _forbidden(module: str) -> bool:
    if any(module == prefix or module.startswith(f"{prefix}.") for prefix in FORBIDDEN_PREFIXES):
        return True
    return module.rsplit(".", 1)[-1] in FORBIDDEN_BASENAMES


def _allowed(module: str) -> bool:
    return module == "oasis_agent" or module.startswith(ALLOWED_PREFIXES)


def test_no_research_module_imports_an_execution_or_signing_path() -> None:
    modules = _modules()
    graph = _graph(modules)
    seeds = sorted(name for name in modules if name.startswith(RESEARCH_PACKAGE))
    # The package itself and its six modules; a missing module would hide a check.
    assert seeds == [
        "oasis_agent.research",
        "oasis_agent.research.desk",
        "oasis_agent.research.input_manifest",
        "oasis_agent.research.plan_registry",
        "oasis_agent.research.review_package",
        "oasis_agent.research.statistics",
        "oasis_agent.research.trial_ledger",
    ]
    closure = _closure(graph, seeds)
    forbidden = sorted(name for name in closure if _forbidden(name))
    assert not forbidden, f"the research layer reaches an execution or signing path: {forbidden}"
    # Only this repository's own modules are in scope; the standard library and pydantic
    # are not strategy code.
    outside = sorted(name for name in closure if name in modules and not _allowed(name))
    assert not outside, f"the research layer must stay strategy-agnostic: {outside}"


def test_every_serialized_artifact_carries_execution_eligible_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk = tmp_path / "desk"
    workspace(desk)
    inputs = write_inputs(desk)
    ledger = desk / "ledger.jsonl"
    trial_ledger.append_trial(ledger, record())
    registry = desk / "registry.jsonl"
    plan_registry.bind_plan(
        registry,
        plan_registry.validate_binding(
            {
                "plan_sha256": "a" * 64,
                "plan_schema_id": PLAN_SCHEMA,
                "trial_id": "trial-001",
            }
        ),
    )
    for path in (ledger, registry):
        for line in path.read_bytes().splitlines():
            assert json.loads(line)["execution_eligible"] is False
    gate = trial_ledger.multiple_testing_gate(
        trial_ledger.read_ledger(ledger), minimum_independent_holdout_windows=None
    )
    assert gate["execution_eligible"] is False
    manifest = input_manifest.validate_manifest(manifest_data())
    serialized = json.loads(canonical_json(manifest.model_dump(mode="json", by_alias=True)))
    assert serialized["execution_eligible"] is False
    assert build(desk)["execution_eligible"] is False
    # The three CLIs write artifacts of their own; each one carries the same literal.
    gate_path = tmp_path / "gate.json"
    monkeypatch.setattr(sys, "argv", ["x", "--ledger", str(ledger), "--out", str(gate_path)])
    assert ledger_cli.main() == 3
    assert json.loads(gate_path.read_bytes())["execution_eligible"] is False
    package_path = desk / "package.json"
    monkeypatch.setattr(sys, "argv", build_argv(inputs, package_path))
    assert build_cli.main() == 0
    assert json.loads(package_path.read_bytes())["execution_eligible"] is False
    record_path = tmp_path / "verification.json"
    monkeypatch.setattr(
        sys, "argv", ["x", "--package", str(package_path), "--out", str(record_path)]
    )
    assert verify_cli.main() == 0
    assert json.loads(record_path.read_bytes())["execution_eligible"] is False
    # Desk snapshot and detail also carry execution_eligible: False.
    desk_view = tmp_path / "desk-view"
    (desk_view / research_desk.PACKAGES_DIRNAME).mkdir(parents=True)
    (desk_view / research_desk.PACKAGES_DIRNAME / "pkg-001.json").write_bytes(
        package_path.read_bytes()
    )
    snap = research_desk.load_desk_snapshot(desk_view, raw_root=desk, code_root=desk)
    assert snap["execution_eligible"] is False
    assert all(row["execution_eligible"] is False for row in snap["packages"])
    detail = research_desk.load_desk_package_detail(
        desk_view, "pkg-001", raw_root=desk, code_root=desk
    )
    assert detail["execution_eligible"] is False
    # Statistical estimator outputs carry execution_eligible: False and edge_claim: not_supported.
    dsr_doc = research_statistics.deflated_sharpe_ratio(
        [10, 20, -5, 15], n_trials=1, min_observations=4
    )
    pbo_doc = research_statistics.probability_of_backtest_overfitting(
        [[10, 20, 30, 40, 15, 25, 35, 45], [-10, -5, 0, 5, -15, -10, -5, 0]], partitions=4
    )
    ci_doc = research_statistics.paired_cluster_ci(
        [
            {"cluster_id": "c1", "strategy_bps": 20, "baseline_bps": 0},
            {"cluster_id": "c2", "strategy_bps": 30, "baseline_bps": 10},
        ],
        min_clusters=2,
        bootstrap_resamples=200,
        seed=1,
    )
    for stat_doc in (dsr_doc, pbo_doc, ci_doc):
        assert stat_doc["execution_eligible"] is False
        assert stat_doc["edge_claim"] == "not_supported"


def test_spot_plan_semantics_are_unchanged_and_the_registry_refuses_a_second_binding(
    tmp_path: Path,
) -> None:
    plan = validate_plan(
        {
            "schema": PLAN_SCHEMA,
            "comparator": COMPARATOR,
            "window": {
                "start": 1_800_000_000,
                "end": 1_800_003_600,
                "label_cutoff": 1_800_007_800,
            },
        }
    )
    digest = plan_digest(plan)
    # The digest a registry compares is still sha256 over the canonical plan.
    assert digest == sha256_hex(canonical_json(canonical(plan)))
    # The spot guard itself is untouched: a planned session is never re-windowed.
    with pytest.raises(PlanRefused) as refused:
        require_unplanned({"plan_binding": binding(plan)})
    assert refused.value.category == "session_has_bound_plan"
    assert require_unplanned({"plan_binding": {}}) is None
    # Across experiments the same plan digest cannot be bound to a second trial.
    registry = tmp_path / "registry.jsonl"
    first = plan_registry.validate_binding(
        {"plan_sha256": digest, "plan_schema_id": PLAN_SCHEMA, "trial_id": "trial-001"}
    )
    second = plan_registry.validate_binding(
        {"plan_sha256": digest, "plan_schema_id": PLAN_SCHEMA, "trial_id": "trial-002"}
    )
    plan_registry.bind_plan(registry, first)
    with pytest.raises(plan_registry.PlanRegistryRefused) as refused:
        plan_registry.bind_plan(registry, second)
    assert refused.value.category == "plan_already_bound"
    with pytest.raises(plan_registry.PlanRegistryRefused) as refused:
        plan_registry.require_unplanned(registry, digest)
    assert refused.value.category == "plan_already_bound"
    assert plan_registry.planned_trial(registry, digest).trial_id == "trial-001"
    # A malformed digest refuses instead of reading as an unbound plan.
    with pytest.raises(plan_registry.PlanRegistryRefused) as refused:
        plan_registry.require_unplanned(registry, "not-a-digest")
    assert refused.value.category == "plan_digest_malformed"


def test_the_research_layer_holds_no_key_or_credential_material() -> None:
    """No research module names a key, a seed, a credentialed URL or a signing call."""
    banned = (
        "private_key",
        "PRIVATE_KEY",
        "signing_key",
        "mnemonic",
        "api_key",
        "API_KEY",
        "https://",
        "wss://",
        "send_raw_transaction",
        "sign_transaction",
        "broadcast_transaction",
    )
    for path in sorted((SRC / "oasis_agent" / "research").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        hits = [needle for needle in banned if needle in text]
        assert not hits, f"{path.name} names credential or signing material: {hits}"


def test_the_layer_declares_execution_eligible_only_as_the_literal_false() -> None:
    """Every model that declares eligibility declares the literal false, and requires it."""
    models: list[Any] = [
        trial_ledger.TrialEntry,
        input_manifest.ResearchInputManifest,
        plan_registry.PlanRegistryEntry,
        review_package.ReviewPackage,
        research_statistics.StatsEvidenceInput,
    ]
    for model in models:
        field = model.model_fields["execution_eligible"]
        assert field.annotation == Literal[False], model
        assert field.is_required(), model
