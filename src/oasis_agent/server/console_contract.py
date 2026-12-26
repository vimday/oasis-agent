"""Response validation and API-to-console ownership, checked against OpenAPI in tests.

This is navigation metadata, never authorization. Routes and signer policies
retain responsibility for enforcing their own capabilities.
"""

from typing import Literal


def validate_projection(value: object, *, exact: bool = False, depth: int = 0) -> None:
    """Keep retained values representable inside a UTF-8 response envelope.

    Leave nesting headroom for response models and their serializers. Evidence
    payloads with decimal literals require byte preservation to avoid rounding.
    """
    if depth > 64:
        raise ValueError("console data nested too deeply")
    if isinstance(value, dict):
        for key, child in value.items():
            key.encode("utf-8")
            validate_projection(child, exact=exact, depth=depth + 1)
    elif isinstance(value, list):
        for child in value:
            validate_projection(child, exact=exact, depth=depth + 1)
    elif isinstance(value, str):
        value.encode("utf-8")
    elif exact and isinstance(value, float):
        raise ValueError("evidence number needs its original representation")


def endpoint_kind(
    path: str, methods: tuple[str, ...]
) -> Literal["read", "rpc_probe", "analysis", "operation"]:
    """Describe what a request does independently of its navigation target."""
    if path in {"/api/v1/chains/{chain_id}/chain", "/api/v1/chains/{chain_id}/pool"}:
        return "rpc_probe"
    if path in {"/api/v1/research/token-score", "/api/v1/research/batch-score"}:
        return "analysis"
    return "read" if methods == ("GET",) else "operation"


CONSOLE_VIEWS: dict[str, str] = {
    "/api/v1/research/token-score": "research",
    "/api/v1/research/batch-score": "research",
    "/api/v1/research/desk": "research",
    "/api/v1/research/desk/packages/{package_id}": "research",
    "/api/v1/meta": "system",
    "/api/v1/metrics": "system",
    "/api/v1/health": "system",
    "/api/v1/status": "overview",
    "/api/v1/live/status": "execution",
    "/api/v1/observations": "observations",
    "/api/v1/decisions": "decisions",
    "/api/v1/decisions/{seq}": "decisions",
    "/api/v1/evidence": "evidence",
    "/api/v1/evidence/{evidence_key}": "evidence",
    "/api/v1/readiness": "overview",
    "/api/v1/journal/lp": "execution",
    "/api/v1/journal/lp/events": "execution",
    "/api/v1/p2/halt-proofs": "execution",
    "/api/v1/p2/gates": "gates",
    "/api/v1/p2/gates/{gate}/approval": "gates",
    "/api/v1/p2/gates/{gate}/approval/{approval_id}/confirm": "gates",
    "/api/v1/runs": "ops",
    "/api/v1/runs/shadow": "ops",
    "/api/v1/runs/{run_id}": "ops",
    "/api/v1/runs/{run_id}/stop": "ops",
    "/api/v1/ops": "ops",
    "/api/v1/chains": "chains",
    "/api/v1/chains/{chain_id}/chain": "chains",
    "/api/v1/chains/{chain_id}/pool": "chains",
    "/api/v1/alerts": "chains",
    "/api/v1/configuration": "ops",
    "/api/v1/configuration/validate": "ops",
    "/api/v1/campaigns": "ops",
    "/api/v1/campaigns/rpc/{name}": "ops",
    "/api/v1/campaigns/{name}": "ops",
    "/api/v1/campaigns/{name}/configuration": "ops",
    "/api/v1/campaigns/{name}/apply": "ops",
    "/api/v1/campaigns/{name}/start": "ops",
    "/api/v1/campaigns/{name}/stop": "ops",
    "/api/v1/campaigns/{name}/snapshot": "ops",
    **{
        f"/api/v1/launch/{part}": "launch"
        for part in ("targets", "decisions", "candidates", "quotes", "approvals", "dashboard")
    },
    **{
        f"/api/v1/spot/{part}": "spot"
        for part in ("report", "decisions", "assessments", "fill-proof")
    },
    **{
        f"/api/v1/radar/{part}": "research"
        for part in ("summary", "catalysts", "engines", "portfolio", "capacity", "reth-burn")
    },
}
