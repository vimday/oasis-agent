"""Verifiable block identity, explicit coverage and reorg invalidation for offline snapshots.

A snapshot that only records a height and a timestamp cannot be replayed or defended: the same
height can carry a different state after a reorg, a truncated tick window looks like a real depth,
and a missing fee word looks like a zero fee. This module gives every snapshot three things:

- a :class:`BlockIdentity` bound to chain id, block number and hash, parent hash, state root,
  source, receive clock and the digests of the pinned exchange set;
- a :class:`SnapshotCoverage` whose status is *derived* from its counts, so a declaration cannot
  claim completeness the counts do not support;
- a :class:`SnapshotChain` that refuses a height regression, a same-height conflict and a broken
  parent link, and that reports exactly which snapshots a rollback supersedes.

Nothing here signs, sends or reserves a request; it only describes and checks retained evidence.
"""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Self

from ..models.common import canonical_json, sha256_hex
from .state_sync import ReorgDetectedError

_HASH32 = 66
_DIGEST = 64


def _hash32(value: object, name: str) -> str:
    if not isinstance(value, str) or len(value) != _HASH32 or not value.startswith("0x"):
        raise ValueError(f"{name} must be a 32-byte hex hash")
    int(value, 16)
    return value


def _digest(value: object, name: str) -> str:
    if not isinstance(value, str) or len(value) != _DIGEST:
        raise ValueError(f"{name} must be a 64-character hex digest")
    int(value, 16)
    return value


def _count(value: object, name: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


class SnapshotStatus(StrEnum):
    """What a snapshot can and cannot support, derived from its coverage counts."""

    COMPLETE = "complete"
    MISSING_PAGE = "missing_page"
    TRUNCATED_TICKS = "truncated_ticks"
    MISSING_FEE = "missing_fee"
    SOURCE_CONFLICT = "source_conflict"


@dataclass(frozen=True, slots=True)
class SnapshotCoverage:
    """Declared coverage counts; the status is derived, never asserted."""

    pages_expected: int
    pages_read: int
    ticks_expected: int
    ticks_read: int
    fee_read: bool
    source_conflict: bool
    note: str

    def __post_init__(self) -> None:
        for name in ("pages_expected", "pages_read", "ticks_expected", "ticks_read"):
            _count(getattr(self, name), name)
        if self.pages_read > self.pages_expected:
            raise ValueError("pages read cannot exceed pages expected")
        if self.ticks_read > self.ticks_expected:
            raise ValueError("ticks read cannot exceed ticks expected")
        for name in ("fee_read", "source_conflict"):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"{name} must be a bool")
        if not self.note:
            raise ValueError("coverage needs a note stating what the counts mean")

    @property
    def status(self) -> SnapshotStatus:
        if self.source_conflict:
            return SnapshotStatus.SOURCE_CONFLICT
        if self.pages_read < self.pages_expected:
            return SnapshotStatus.MISSING_PAGE
        if not self.fee_read:
            return SnapshotStatus.MISSING_FEE
        if self.ticks_read < self.ticks_expected:
            return SnapshotStatus.TRUNCATED_TICKS
        return SnapshotStatus.COMPLETE

    @property
    def complete(self) -> bool:
        return self.status is SnapshotStatus.COMPLETE


@dataclass(frozen=True, slots=True)
class BlockIdentity:
    """The block a snapshot's state belongs to, and the exchange that produced it.

    ``request_sha256`` and ``response_sha256`` are digests over the *ordered* request and response
    digests of this snapshot's pinned exchange set, so one pair binds every call that built it.
    """

    chain_id: int
    block_number: int
    block_hash: str
    parent_hash: str
    state_root: str
    source: str
    received_unix_ns: int
    request_sha256: str
    response_sha256: str

    def __post_init__(self) -> None:
        if type(self.chain_id) is not int or self.chain_id <= 0:
            raise ValueError("chain_id must be a positive integer")
        _count(self.block_number, "block_number")
        _hash32(self.block_hash, "block_hash")
        _hash32(self.parent_hash, "parent_hash")
        _hash32(self.state_root, "state_root")
        if not isinstance(self.source, str) or not self.source:
            raise ValueError("source must name the provider that served the state")
        if type(self.received_unix_ns) is not int or self.received_unix_ns <= 0:
            raise ValueError("received_unix_ns must be a positive integer")
        _digest(self.request_sha256, "request_sha256")
        _digest(self.response_sha256, "response_sha256")

    @classmethod
    def from_exchange(
        cls,
        *,
        chain_id: int,
        block_number: int,
        block_hash: str,
        parent_hash: str,
        state_root: str,
        source: str,
        received_unix_ns: int,
        request_digests: tuple[str, ...],
        response_digests: tuple[str, ...],
    ) -> Self:
        if not request_digests or len(request_digests) != len(response_digests):
            raise ValueError("an exchange set needs matching request and response digests")
        for digest in (*request_digests, *response_digests):
            _digest(digest, "exchange digest")
        return cls(
            chain_id=chain_id,
            block_number=block_number,
            block_hash=block_hash,
            parent_hash=parent_hash,
            state_root=state_root,
            source=source,
            received_unix_ns=received_unix_ns,
            request_sha256=sha256_hex(canonical_json(list(request_digests))),
            response_sha256=sha256_hex(canonical_json(list(response_digests))),
        )


@dataclass
class SnapshotChain:
    """Accepted block identities in height order, with rollback reporting."""

    _by_height: dict[int, BlockIdentity] = field(default_factory=dict)
    _gaps: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self._by_height, dict):
            raise TypeError("the chain keeps identities by height")

    @property
    def missing_heights(self) -> int:
        """Heights the chain never observed between accepted identities."""
        return self._gaps

    def append(self, identity: BlockIdentity) -> None:
        """Accept one identity, or refuse a regression, a conflict or a broken parent link.

        A parent link is only enforced across contiguous heights: a gap means the chain is
        incomplete, which is reported, not silently treated as a continuation.
        """
        known = self._by_height.get(identity.block_number)
        if known is not None:
            if known == identity:
                return
            raise ReorgDetectedError(
                f"conflicting state at height {identity.block_number}: "
                f"{known.block_hash} then {identity.block_hash}"
            )
        if self._by_height:
            head = self._by_height[max(self._by_height)]
            if identity.block_number <= head.block_number:
                raise ReorgDetectedError(
                    f"height {identity.block_number} regressed below {head.block_number}"
                )
            if identity.block_number == head.block_number + 1:
                if identity.parent_hash != head.block_hash:
                    raise ReorgDetectedError(
                        f"parent {identity.parent_hash} does not continue {head.block_hash}"
                    )
            else:
                self._gaps += identity.block_number - head.block_number - 1
        self._by_height[identity.block_number] = identity

    def rollback_to(self, block_number: int, expected_block_hash: str) -> tuple[BlockIdentity, ...]:
        """Drop every identity above ``block_number`` and return them, newest first.

        A candidate derived from a returned identity is superseded: it must not be reported, and
        any exposure it justified must be frozen until the replacement state is read.
        """
        _count(block_number, "block_number")
        _hash32(expected_block_hash, "expected_block_hash")
        retained = self._by_height.get(block_number)
        if retained is None:
            raise ReorgDetectedError(f"height {block_number} is not in the chain")
        if retained.block_hash != expected_block_hash:
            raise ReorgDetectedError(
                f"rollback hash mismatch at {block_number}: "
                f"expected {retained.block_hash}, got {expected_block_hash}"
            )
        superseded = tuple(
            self._by_height.pop(height)
            for height in sorted((h for h in self._by_height if h > block_number), reverse=True)
        )
        return superseded

    @property
    def head(self) -> BlockIdentity | None:
        return self._by_height[max(self._by_height)] if self._by_height else None

    def identities(self) -> tuple[BlockIdentity, ...]:
        return tuple(self._by_height[height] for height in sorted(self._by_height))
