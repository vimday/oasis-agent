"""Block identity, derived coverage and reorg invalidation for offline snapshots."""

import pytest

from oasis_agent.fastpath.block_snapshot import (
    BlockIdentity,
    SnapshotChain,
    SnapshotCoverage,
    SnapshotStatus,
)
from oasis_agent.fastpath.incremental_scanner import BlockPoolSnapshot
from oasis_agent.fastpath.pool_graph import PoolKind, PoolNode
from oasis_agent.fastpath.state_sync import ReorgDetectedError

CHAIN_ID = 8453
HASH_A = "0x" + "a1" * 32
HASH_B = "0x" + "b2" * 32
HASH_C = "0x" + "c3" * 32
ROOT_A = "0x" + "d4" * 32
ROOT_B = "0x" + "e5" * 32
DIGEST = "f" * 64


def _identity(
    number: int = 10,
    block_hash: str = HASH_A,
    parent_hash: str = HASH_B,
    state_root: str = ROOT_A,
) -> BlockIdentity:
    return BlockIdentity(
        chain_id=CHAIN_ID,
        block_number=number,
        block_hash=block_hash,
        parent_hash=parent_hash,
        state_root=state_root,
        source="publicnode_base",
        received_unix_ns=1_700_000_000_000_000_000,
        request_sha256=DIGEST,
        response_sha256=DIGEST,
    )


def _coverage(**overrides: object) -> SnapshotCoverage:
    fields: dict[str, object] = {
        "pages_expected": 2,
        "pages_read": 2,
        "ticks_expected": 1,
        "ticks_read": 1,
        "fee_read": True,
        "source_conflict": False,
        "note": "pinned header and Multicall3 exchange",
    }
    fields.update(overrides)
    return SnapshotCoverage(**fields)  # type: ignore[arg-type]


def test_identity_rejects_a_malformed_hash_or_digest() -> None:
    with pytest.raises(ValueError, match="32-byte hex hash"):
        _identity(block_hash="0xabc")
    with pytest.raises(ValueError, match="64-character hex digest"):
        BlockIdentity(
            chain_id=CHAIN_ID,
            block_number=1,
            block_hash=HASH_A,
            parent_hash=HASH_B,
            state_root=ROOT_A,
            source="s",
            received_unix_ns=1,
            request_sha256="nope",
            response_sha256=DIGEST,
        )
    with pytest.raises(ValueError, match="non-negative integer"):
        _identity(number=-1)
    with pytest.raises(ValueError, match="chain_id must be a positive integer"):
        BlockIdentity(
            chain_id=0,
            block_number=1,
            block_hash=HASH_A,
            parent_hash=HASH_B,
            state_root=ROOT_A,
            source="s",
            received_unix_ns=1,
            request_sha256=DIGEST,
            response_sha256=DIGEST,
        )


def test_the_exchange_digest_binds_every_call_in_order() -> None:
    first = BlockIdentity.from_exchange(
        chain_id=CHAIN_ID,
        block_number=10,
        block_hash=HASH_A,
        parent_hash=HASH_B,
        state_root=ROOT_A,
        source="s",
        received_unix_ns=1,
        request_digests=("a" * 64, "b" * 64),
        response_digests=("c" * 64, "d" * 64),
    )
    reordered = BlockIdentity.from_exchange(
        chain_id=CHAIN_ID,
        block_number=10,
        block_hash=HASH_A,
        parent_hash=HASH_B,
        state_root=ROOT_A,
        source="s",
        received_unix_ns=1,
        request_digests=("b" * 64, "a" * 64),
        response_digests=("d" * 64, "c" * 64),
    )
    assert first.request_sha256 != reordered.request_sha256
    assert first != reordered
    with pytest.raises(ValueError, match="matching request and response"):
        BlockIdentity.from_exchange(
            chain_id=CHAIN_ID,
            block_number=10,
            block_hash=HASH_A,
            parent_hash=HASH_B,
            state_root=ROOT_A,
            source="s",
            received_unix_ns=1,
            request_digests=("a" * 64,),
            response_digests=(),
        )


def test_coverage_status_is_derived_from_the_counts() -> None:
    assert _coverage().status is SnapshotStatus.COMPLETE
    assert _coverage(pages_read=1).status is SnapshotStatus.MISSING_PAGE
    assert _coverage(ticks_read=0).status is SnapshotStatus.TRUNCATED_TICKS
    assert _coverage(fee_read=False).status is SnapshotStatus.MISSING_FEE
    assert _coverage(source_conflict=True).status is SnapshotStatus.SOURCE_CONFLICT
    # A conflict outranks every other gap: it means the state itself is in doubt.
    assert _coverage(source_conflict=True, pages_read=0).status is SnapshotStatus.SOURCE_CONFLICT


def test_coverage_refuses_counts_that_cannot_be_true() -> None:
    with pytest.raises(ValueError, match="cannot exceed"):
        _coverage(pages_read=3)
    with pytest.raises(ValueError, match="cannot exceed"):
        _coverage(ticks_read=2)
    with pytest.raises(ValueError, match="must be a bool"):
        _coverage(fee_read=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="needs a note"):
        _coverage(note="")


def test_a_chain_accepts_a_contiguous_run_and_reports_gaps() -> None:
    chain = SnapshotChain()
    chain.append(_identity(number=10, block_hash=HASH_A, parent_hash=HASH_B))
    chain.append(_identity(number=11, block_hash=HASH_B, parent_hash=HASH_A, state_root=ROOT_B))
    assert chain.missing_heights == 0
    assert chain.head is not None and chain.head.block_number == 11
    chain.append(_identity(number=14, block_hash=HASH_C, parent_hash=HASH_B))
    assert chain.missing_heights == 2
    assert [identity.block_number for identity in chain.identities()] == [10, 11, 14]


def test_a_broken_parent_link_at_the_next_height_is_a_reorg() -> None:
    chain = SnapshotChain()
    chain.append(_identity(number=10, block_hash=HASH_A, parent_hash=HASH_B))
    with pytest.raises(ReorgDetectedError, match="does not continue"):
        chain.append(_identity(number=11, block_hash=HASH_B, parent_hash=HASH_C))


def test_a_same_height_conflict_and_a_regression_are_refused() -> None:
    chain = SnapshotChain()
    chain.append(_identity(number=10, block_hash=HASH_A, parent_hash=HASH_B))
    chain.append(_identity(number=10, block_hash=HASH_A, parent_hash=HASH_B))
    with pytest.raises(ReorgDetectedError, match="conflicting state"):
        chain.append(_identity(number=10, block_hash=HASH_C, parent_hash=HASH_B))
    with pytest.raises(ReorgDetectedError, match="regressed"):
        chain.append(_identity(number=9, block_hash=HASH_C, parent_hash=HASH_B))


def test_a_rollback_reports_exactly_what_it_supersedes() -> None:
    chain = SnapshotChain()
    chain.append(_identity(number=10, block_hash=HASH_A, parent_hash=HASH_B))
    chain.append(_identity(number=11, block_hash=HASH_B, parent_hash=HASH_A, state_root=ROOT_B))
    chain.append(_identity(number=12, block_hash=HASH_C, parent_hash=HASH_B))
    superseded = chain.rollback_to(10, HASH_A)
    assert [identity.block_number for identity in superseded] == [12, 11]
    assert [identity.block_number for identity in chain.identities()] == [10]
    with pytest.raises(ReorgDetectedError, match="not in the chain"):
        chain.rollback_to(12, HASH_C)
    with pytest.raises(ReorgDetectedError, match="hash mismatch"):
        chain.rollback_to(10, HASH_C)


def test_a_snapshot_declares_identity_and_coverage_together() -> None:
    pool = PoolNode(
        CHAIN_ID,
        "0x" + "aa" * 20,
        PoolKind.V2,
        "0x" + "11" * 20,
        "0x" + "22" * 20,
        18,
        6,
        3_000,
        10,
    )
    bare = BlockPoolSnapshot(
        block_number=10,
        timestamp_ms=1,
        pools=(pool,),
        base_tokens=("0x" + "11" * 20,),
        gas_cost_in_base=0,
        l1_fee_in_base=0,
    )
    assert bare.identity is None and bare.coverage is None
    bound = BlockPoolSnapshot(
        block_number=10,
        timestamp_ms=1,
        pools=(pool,),
        base_tokens=("0x" + "11" * 20,),
        gas_cost_in_base=0,
        l1_fee_in_base=0,
        identity=_identity(number=10),
        coverage=_coverage(),
    )
    assert bound.identity is not None and bound.coverage is not None
    with pytest.raises(ValueError, match="declared together"):
        BlockPoolSnapshot(
            block_number=10,
            timestamp_ms=1,
            pools=(pool,),
            base_tokens=("0x" + "11" * 20,),
            gas_cost_in_base=0,
            l1_fee_in_base=0,
            identity=_identity(number=10),
        )
    with pytest.raises(ValueError, match="different block height"):
        BlockPoolSnapshot(
            block_number=11,
            timestamp_ms=1,
            pools=(pool,),
            base_tokens=("0x" + "11" * 20,),
            gas_cost_in_base=0,
            l1_fee_in_base=0,
            identity=_identity(number=10),
            coverage=_coverage(),
        )
