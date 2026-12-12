"""Pure research computations and read-only research desk inspection.

No network, persistence, signing or execution. Every desk read runs on the bounded
observation worker, re-verifies hash chains and package digests from retained bytes,
and fails closed on missing, corrupt or busy sources.
"""

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException

from ..launch.batch_scoring import BatchRequest, BatchResult, score_batch
from ..launch.models import StrictModel
from ..launch.scoring import Candidate, ScorePolicy, ScoreResult, score_candidate
from ..research.desk import (
    DESK_SCHEMA,
    ResearchDeskError,
    load_desk_package_detail,
    load_desk_snapshot,
)
from ..research.review_package import INDEPENDENCE, INDEPENDENT_TIME_PROOF
from .databases import ReadOnlyError
from .deps import AppState, State

router = APIRouter(prefix="/api/v1/research", tags=["research"])


class ScoreRequest(StrictModel):
    candidate: Candidate
    policy: ScorePolicy


@router.post("/token-score", response_model=ScoreResult)
def token_score(request: ScoreRequest, _state: State) -> ScoreResult:
    return score_candidate(request.candidate, request.policy)


@router.post("/batch-score", response_model=BatchResult)
def batch_score(request: BatchRequest, _state: State) -> BatchResult:
    try:
        return score_batch(request)
    except ValueError:
        raise HTTPException(status_code=422, detail="Batch evidence binding failed") from None


def _unconfigured_desk() -> dict[str, Any]:
    return {
        "schema": DESK_SCHEMA,
        "execution_eligible": False,
        "configured": False,
        "integrity": "unconfigured",
        "independence": INDEPENDENCE,
        "independent_time_proof": INDEPENDENT_TIME_PROOF,
        "raw_root_checked": False,
        "code_root_checked": False,
        "trial_ledger": None,
        "plan_registry": None,
        "packages_summary": None,
        "packages": [],
        "cross_check_conflicts": [],
        "limits": {
            "edge_claim": "not_supported",
            "promotion": "not_claimed",
            "authority": "read_only_inspection_no_execution",
        },
    }


def _read_desk(state: AppState) -> dict[str, Any]:
    desk_dir: Path | None = state.config.databases.research_desk
    if desk_dir is None:
        return _unconfigured_desk()
    raw_root = desk_dir if (desk_dir / "raw").is_dir() else None
    try:
        return load_desk_snapshot(desk_dir, raw_root=raw_root)
    except ResearchDeskError as exc:
        raise ReadOnlyError(f"research desk {exc.code}: {exc.category}", code=exc.code) from exc


def _read_desk_package(state: AppState, package_id: str) -> dict[str, Any]:
    desk_dir: Path | None = state.config.databases.research_desk
    if desk_dir is None:
        raise HTTPException(status_code=404, detail="research desk not configured")
    raw_root = desk_dir if (desk_dir / "raw").is_dir() else None
    try:
        return load_desk_package_detail(desk_dir, package_id, raw_root=raw_root)
    except KeyError:
        raise HTTPException(status_code=404, detail="review package not found") from None
    except ResearchDeskError as exc:
        raise ReadOnlyError(f"research desk {exc.code}: {exc.category}", code=exc.code) from exc


@router.get("/desk")
async def research_desk(state: State) -> dict[str, Any]:
    """Read-only verified snapshot of the configured Research Desk directory."""
    return await state.reader.run(lambda _databases: _read_desk(state))


@router.get("/desk/packages/{package_id}")
async def research_desk_package(package_id: str, state: State) -> dict[str, Any]:
    """Read-only verified canonical JSON of one named review package."""
    return await state.reader.run(lambda _databases: _read_desk_package(state, package_id))
