"""Production rejection paths must work even when Python removes assertions."""

import subprocess
import sys
from pathlib import Path

import pytest

from oasis_agent.execution.candidate_arbiter import ArbiterError, UnifiedCandidateArbiter

from .test_candidate_arbiter import _make_candidate


def test_closed_durable_arbiter_never_falls_back_to_memory(tmp_path: Path) -> None:
    path = tmp_path / "arbiter.db"
    arbiter = UnifiedCandidateArbiter(db_path=path)
    arbiter.close()
    with pytest.raises(ArbiterError, match="closed"):
        arbiter.submit_candidate(_make_candidate("after-close"), current_epoch=1)
    with pytest.raises(ArbiterError, match="closed"):
        arbiter.halt("after-close")
    assert not arbiter.is_halted
    with UnifiedCandidateArbiter(db_path=path) as reopened:
        assert reopened.metrics().used_global_usd_micros == 0
        assert not reopened.is_halted


def test_optimized_runtime_refuses_missing_settlement_and_loss_baselines() -> None:
    program = """
from oasis_agent.live.chain import ChainError
from oasis_agent.live.runner import LiveLoop
from oasis_agent.live.state import LoopState

loop = object.__new__(LiveLoop)
loop.state = LoopState(mode="shadow")
for call, expected in (
    (loop._poll_pending, ChainError),
    (loop._resolve_pending, ChainError),
    (lambda: loop._burned_in({}), ChainError),
    (lambda: loop.state.losses(0.0), ValueError),
):
    try:
        call()
    except expected:
        continue
    raise RuntimeError("missing settlement evidence accepted")
if loop.state.settlement_attempts != 0:
    raise RuntimeError("invalid poll consumed an attempt")
"""
    subprocess.run([sys.executable, "-B", "-O", "-c", program], check=True, timeout=30)
