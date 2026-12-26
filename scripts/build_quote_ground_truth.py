"""Build the tracked quote ground-truth corpus and the measured model-error table.

Inputs are the retained, read-only artifacts of the 2026-12-03 Base/Arbitrum fee reconciliation:
the per-hop quoter captures, the whole-cycle state-override simulation and the two replay audit
logs. Nothing is fetched, nothing is signed and no ledger is touched; the script only reads local
files and writes two tracked fixtures.

The corpus records what the retained evidence can and cannot support. A per-class error *bound* is
an economic screening threshold and therefore an owner decision: the table reports the measured
distribution and leaves `error_bound_pips` unset, so `quote_error.screen` refuses to screen until
the owner registers one.
"""

import argparse
import json
import re
from pathlib import Path
from typing import Any

from oasis_agent.fastpath.multichain_shadow import CHAINS
from oasis_agent.models.common import canonical_json, sha256_hex

CORPUS_SCHEMA = "oasis.quote-ground-truth.v1"
TABLE_SCHEMA = "oasis.model-error-table.v1"
RESEARCH_ROOT = Path("reports/research")
QUOTER_DIRS = (
    "l2-backrun-fees-20261203-quoter-base",
    "l2-backrun-fees-20261203-quoter-historical",
    "l2-backrun-fees-20261203-quoter-arbitrum",
    "l2-backrun-fees-20261203-quoter-arbitrum-official",
)
SIMULATION_DIRS = ("l2-backrun-fees-20261203-simulation-base",)
AUDIT_LOGS = (
    "l2-backrun-fees-20261203-replay/dec02.log",
    "l2-backrun-fees-20261203-replay/dec03.log",
)
COMPARISON = re.compile(r"^Comparison (\{.*\})$", re.MULTILINE)


def _sha256(path: Path) -> str:
    return sha256_hex(path.read_bytes())


def _factory_venues() -> dict[int, dict[str, str]]:
    """Factory address to venue, per chain, from the one chain configuration that is gated."""
    table: dict[int, dict[str, str]] = {}
    for chain in CHAINS.values():
        venues = table.setdefault(chain.chain_id, {})
        for factory, _fee, venue in (*chain.v2, *chain.velo_v2):
            venues[factory.lower()] = venue
        for factory, _tiers, venue in chain.v3:
            venues[factory.lower()] = venue
        for factory, _spacings, venue in chain.aero_cl:
            venues[factory.lower()] = venue
    return table


def _decimals(row: dict[str, Any], token: str) -> int | None:
    value = row.get("token_decimals", {}).get(token)
    return int(value) if isinstance(value, int) else None


def _delta_pips(delta: int, quote: int) -> int:
    """Signed relative deviation of the model from the quote, in pips of the quoted output."""
    return delta * 1_000_000 // quote


def _quoter_rows(root: Path, venues: dict[int, dict[str, str]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for name in QUOTER_DIRS:
        directory = root / name
        quote_path = directory / "quote.json"
        wire = next(iter(sorted(directory.glob("wire-*.jsonl.gz"))), None)
        payload = json.loads(quote_path.read_bytes())
        origin = {
            "origin_path": str(quote_path),
            "origin_sha256": _sha256(quote_path),
            "wire_path": str(wire) if wire else None,
            "wire_sha256": _sha256(wire) if wire else None,
            "code_sha256": payload.get("code_sha256"),
            "input_sha256": payload.get("input_sha256"),
            "heads_sha256": payload.get("heads_sha256"),
        }
        chain_venues = venues.get(int(payload["chain_id"]), {})
        source = payload.get("source")
        if not isinstance(source, str) or not source:
            raise SystemExit(f"{quote_path} does not name the source that served the quotes")
        for result in payload["results"]:
            if result.get("outcome") != "quoted" or not result.get("hops"):
                continue
            for hop in result["hops"]:
                factory = str(hop["factory"]).lower()
                venue = chain_venues.get(factory)
                if venue is None:
                    raise SystemExit(f"unknown factory {factory} in {quote_path}")
                model = hop.get("model_amount_out")
                quote_out = int(hop["amount_out"])
                delta = None if model is None else quote_out - int(model)
                rows.append(
                    {
                        "evidence": "quoter",
                        "chain_id": int(payload["chain_id"]),
                        "block_number": int(result["block_number"]),
                        "block_hash": result["block_hash"],
                        "source": source,
                        "retrieved_utc": result.get("retrieved_utc"),
                        "request_index_range": [
                            result.get("first_request"),
                            result.get("last_request"),
                        ],
                        "pool": hop["pool"],
                        "factory": factory,
                        "venue": venue,
                        "quoter": hop.get("quoter"),
                        "fee_pips": int(hop["fee_pips"]),
                        "tick_spacing": hop.get("tick_spacing"),
                        "ticks_crossed": hop.get("ticks_crossed"),
                        "token_in": hop["token_in"],
                        "token_out": hop["token_out"],
                        "decimals_in": _decimals(result, hop["token_in"]),
                        "decimals_out": _decimals(result, hop["token_out"]),
                        "amount_in": str(hop["amount_in"]),
                        "quote_amount_out": str(quote_out),
                        "model_amount_out": None if model is None else str(model),
                        "delta": None if delta is None else str(delta),
                        "delta_pips": None if delta is None else _delta_pips(delta, quote_out),
                        "runtime_sha256": result.get("runtime_sha256", {}).get(hop["pool"]),
                        "execution_eligible": False,
                        **origin,
                    }
                )
    return rows


def _simulation_rows(root: Path, venues: dict[int, dict[str, str]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for name in SIMULATION_DIRS:
        directory = root / name
        verify_path = directory / "verify.json"
        payload = json.loads(verify_path.read_bytes())
        for result in payload["results"]:
            local = result.get("local_hop_outputs")
            received = result.get("received_per_hop")
            if not local or not received:
                continue
            kinds = result.get("kinds") or []
            for index, pool in enumerate(result["pools"]):
                quote_out = int(received[index])
                model = int(local[index])
                delta = quote_out - model
                rows.append(
                    {
                        "evidence": "state_override_simulation",
                        "chain_id": int(payload["chain_id"]),
                        "block_number": int(result["pinned_block_number"]),
                        "block_hash": result["pinned_block_hash"],
                        "source": payload.get("source"),
                        "retrieved_utc": None,
                        "request_index_range": None,
                        "pool": pool,
                        # The whole-cycle capture records the pool kind, not the factory, so the
                        # venue stays unknown here instead of being inferred from a pool address.
                        "factory": None,
                        "venue": None,
                        "kind": kinds[index] if index < len(kinds) else None,
                        "quoter": None,
                        "fee_pips": None,
                        "tick_spacing": None,
                        "ticks_crossed": None,
                        # The retained route does not identify the individual hop assets.
                        **dict.fromkeys(("token_in", "token_out", "decimals_in", "decimals_out")),
                        "amount_in": str(result["amount_in"]) if index == 0 else None,
                        "quote_amount_out": str(quote_out),
                        "model_amount_out": str(model),
                        "delta": str(delta),
                        "delta_pips": _delta_pips(delta, quote_out),
                        "runtime_sha256": payload.get("simulator_runtime_sha256"),
                        "execution_eligible": False,
                        "origin_path": str(verify_path),
                        "origin_sha256": _sha256(verify_path),
                        "wire_path": None,
                        "wire_sha256": None,
                        "code_sha256": None,
                        "input_sha256": payload.get("source_summary_sha256"),
                        "heads_sha256": None,
                        "hop_index": index,
                        "hop_gas_used": result.get("hop_gas_used"),
                        "request_sha256": result.get("request_sha256"),
                    }
                )
    return rows


def _audits(root: Path) -> list[dict[str, Any]]:
    audits: list[dict[str, Any]] = []
    for name in AUDIT_LOGS:
        path = root / name
        text = path.read_text(encoding="utf-8")
        for match in COMPARISON.finditer(text):
            counters = json.loads(match.group(1))
            audits.append(
                {
                    "origin_path": str(path),
                    "origin_sha256": _sha256(path),
                    "line": text[: match.start()].count("\n") + 1,
                    "counters": counters,
                }
            )
    return audits


def _classes(rows: list[dict[str, Any]], audits: list[dict[str, Any]]) -> dict[str, Any]:
    """Per venue class: the measured deviation, with the screening bound left to the owner."""
    measured: dict[str, dict[str, Any]] = {}
    whole_cycle = {"observations": 0, "exact": 0, "max_abs_delta_pips": 0}
    for row in rows:
        if row["delta_pips"] is None:
            continue
        delta = int(row["delta_pips"])
        if row["venue"] is None:
            whole_cycle["observations"] += 1
            whole_cycle["exact"] += int(delta == 0)
            whole_cycle["max_abs_delta_pips"] = max(whole_cycle["max_abs_delta_pips"], abs(delta))
            continue
        entry = measured.setdefault(
            row["venue"],
            {"observations": 0, "exact": 0, "max_abs_delta_pips": 0},
        )
        entry["observations"] += 1
        entry["exact"] += int(delta == 0)
        entry["max_abs_delta_pips"] = max(entry["max_abs_delta_pips"], abs(delta))
    audited: dict[str, dict[str, int]] = {}
    for audit in audits:
        for key, value in audit["counters"].items():
            if not key.endswith("_observed"):
                continue
            venue = key[: -len("_observed")]
            entry = audited.setdefault(venue, {"observations": 0, "exact": 0})
            entry["observations"] += int(value)
            entry["exact"] += int(audit["counters"].get(f"{venue}_v2_fee_fixed_exact", 0))
    classes: dict[str, Any] = {}
    for venue in sorted({*measured, *audited}):
        direct = measured.get(venue, {"observations": 0, "exact": 0, "max_abs_delta_pips": 0})
        audit = audited.get(venue, {"observations": 0, "exact": 0})
        classes[venue] = {
            "venue": venue,
            "quoter_observations": direct["observations"],
            "quoter_exact": direct["exact"],
            "max_abs_delta_pips": direct["max_abs_delta_pips"],
            "audit_observations": audit["observations"],
            "audit_exact_after_fee_fix": audit["exact"],
            "note": _note(direct, audit),
            "error_bound_pips": None,
            "error_bound_status": "OWNER DECISION - not registered",
            "status": "research_filter_only",
        }
    classes["whole_cycle_simulation"] = {
        "venue": "whole_cycle_simulation",
        "quoter_observations": whole_cycle["observations"],
        "quoter_exact": whole_cycle["exact"],
        "max_abs_delta_pips": whole_cycle["max_abs_delta_pips"],
        "audit_observations": 0,
        "audit_exact_after_fee_fix": 0,
        "note": _note(whole_cycle, {"observations": 0, "exact": 0}),
        "error_bound_pips": None,
        "error_bound_status": "OWNER DECISION - not registered",
        "status": "research_filter_only",
    }
    return classes


def _note(direct: dict[str, Any], audit: dict[str, int]) -> str:
    """State what the retained evidence supports, without turning it into a bound."""
    if audit["observations"] and not audit["exact"]:
        return (
            "the retained audit priced these hops with the discovery-default fee and reproduced "
            "none of them; a post-fix quoter row that matches does not bound the class"
        )
    if audit["observations"] and audit["exact"] == audit["observations"]:
        return (
            "every retained audit hop reproduced the model after the fee-unit fix; "
            "a bound stays an owner decision"
        )
    if direct["observations"] and direct["exact"] == direct["observations"]:
        return (
            "every retained comparison reproduced the model exactly; "
            "a bound stays an owner decision"
        )
    return "no retained model comparison for this class"


def _row_counts(rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_evidence: dict[str, int] = {}
    for row in rows:
        by_evidence[row["evidence"]] = by_evidence.get(row["evidence"], 0) + 1
    return {
        "total": len(rows),
        "with_model_comparison": sum(1 for row in rows if row["delta"] is not None),
        "quoter_only": sum(1 for row in rows if row["delta"] is None),
        "by_evidence": by_evidence,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--research-root", type=Path, default=RESEARCH_ROOT)
    parser.add_argument("--corpus-out", type=Path, required=True)
    parser.add_argument("--table-out", type=Path, required=True)
    args = parser.parse_args()
    venues = _factory_venues()
    rows = _quoter_rows(args.research_root, venues) + _simulation_rows(args.research_root, venues)
    audits = _audits(args.research_root)
    corpus = {
        "schema": CORPUS_SCHEMA,
        "execution_eligible": False,
        "edge_claim": "not_supported",
        "rows": rows,
        "audits": audits,
    }
    corpus_bytes = canonical_json(corpus)
    args.corpus_out.write_bytes(corpus_bytes)
    table = {
        "schema_version": TABLE_SCHEMA,
        "execution_eligible": False,
        "edge_claim": "not_supported",
        "status": "research_filter_only",
        "source_corpus_sha256": sha256_hex(corpus_bytes),
        "row_counts": _row_counts(rows),
        "classes": _classes(rows, audits),
    }
    args.table_out.write_bytes(canonical_json(table))
    print(
        json.dumps(
            {
                "rows": len(rows),
                "audits": len(audits),
                "classes": sorted(table["classes"]),
                "corpus_sha256": table["source_corpus_sha256"],
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
