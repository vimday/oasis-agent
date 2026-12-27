"""Streaming single-source Ethereum header and log Bloom checks for retained rETH runs."""

import re
from typing import Any

from eth_hash.auto import keccak

from oasis_agent.evidence.log_bloom import log_emitter_mask
from oasis_agent.evidence.state_trie import prague_header
from oasis_agent.fastpath.burn_competition import RETH_TOKEN, TOKENS_BURNED_TOPIC0
from oasis_agent.fastpath.ekubo_math import EKUBO_CORE
from scripts.reth_swap_logs import DEFAULT_UNIV4_POOL_IDS, UNIV4_POOL_MANAGER, UNIV4_SWAP_TOPIC0


def _uint64(value: object) -> int:
    if type(value) is not str or not re.fullmatch(r"0x(?:0|[1-9a-fA-F][0-9a-fA-F]{0,15})", value):
        raise ValueError("invalid log or header quantity")
    return int(value, 16)


def _hash(value: object) -> str:
    if type(value) is not str or not re.fullmatch("0x[0-9a-fA-F]{64}", value):
        raise ValueError("expected a 32-byte block hash or indexed topic")
    return value.lower()


def _topic_mask(word: object) -> int:
    digest = keccak(bytes.fromhex(_hash(word)[2:]))
    bits = 0
    for offset in (0, 2, 4):
        bits |= 1 << (int.from_bytes(digest[offset : offset + 2], "big") & 2047)
    return bits


_V4_SWAP = log_emitter_mask(UNIV4_POOL_MANAGER) | _topic_mask(UNIV4_SWAP_TOPIC0)
_MASKS = {
    "burn": log_emitter_mask(RETH_TOKEN) | _topic_mask(TOKENS_BURNED_TOPIC0),
    # Core Swap is anonymous. Its pool ID is data, so it has no indexed Bloom bits.
    "ekubo_emitter_only": log_emitter_mask(EKUBO_CORE),
    **{pid[:10]: _V4_SWAP | _topic_mask(pid) for pid in DEFAULT_UNIV4_POOL_IDS},
}


class HeaderAudit:
    """Check a monotone poll stream, retaining only the current header's identity and Bloom."""

    def __init__(self) -> None:
        self._height = -1
        self._digest: str | None = None
        self._bloom = 0
        self._unique = 0
        self._queries = 0
        self._rows = 0
        self._excluded = dict.fromkeys(_MASKS, 0)

    def header(self, raw: object) -> None:
        """Check every RLP commitment, even for a repeated latest-block poll."""
        if type(raw) is not dict:
            raise ValueError("expected an RPC header")
        number = _uint64(raw.get("number"))
        digest = _hash(raw.get("hash"))
        snapshot, _ = prague_header(raw, number, digest)
        if number < self._height or (number == self._height and digest != self._digest):
            raise ValueError("regressed or conflicting header")
        if number != self._height:
            if (
                self._digest is not None
                and number == self._height + 1
                and snapshot.parent_hash != self._digest
            ):
                raise ValueError("adjacent header parent mismatch")
            bloom = int(raw["logsBloom"], 16)
            self._height, self._digest, self._bloom = number, digest, bloom
            self._unique += 1
            for name, mask in _MASKS.items():
                if bloom & mask != mask:
                    self._excluded[name] += 1
        self._queries += 1

    def logs(self, raw_result: object) -> None:
        """Check one result atomically. Receipt logs can repeat earlier filtered observations."""
        if self._digest is None or type(raw_result) is not list:
            raise ValueError("expected logs after a verified header")
        slots: set[int] = set()
        for log in raw_result:
            if (
                type(log) is not dict
                or _hash(log.get("blockHash")) != self._digest
                or _uint64(log.get("blockNumber")) != self._height
                or log.get("removed") is not False
            ):
                raise ValueError("log disagrees with current header")
            slot = _uint64(log.get("logIndex"))
            if slot in slots:
                raise ValueError("duplicate log index in one result")
            slots.add(slot)
            address, topics = log.get("address"), log.get("topics")
            if (
                type(address) is not str
                or not re.fullmatch("0x[0-9a-fA-F]{40}", address)
                or type(topics) is not list
                or len(topics) > 4
            ):
                raise ValueError("invalid emitter or indexed topics")
            mask = log_emitter_mask(address)
            for topic in topics:
                mask |= _topic_mask(topic)
            if self._bloom & mask != mask:
                raise ValueError("log emitter or indexed topic missing from header Bloom")
        self._rows += len(raw_result)

    def summary(self) -> dict[str, Any]:
        """A Bloom hit may be a collision or combine terms from different logs."""
        return {
            "scope": "single_source_only_header_and_observed_log_membership",
            "unique_headers": self._unique,
            "header_queries": self._queries,
            "log_rows_including_repeats": self._rows,
            "bloom_excludes_event_or_emitter_in_blocks": self._excluded.copy(),
            "unresolved_by_bloom": {k: self._unique - n for k, n in self._excluded.items()},
            "canonical_chain_independently_verified": False,
            "receipt_trie_verified": False,
            "log_completeness_verified": False,
            "requests_used": 0,
            "counts_toward_5bps_gate": False,
            "promotion_evaluated": False,
            "execution_eligible": False,
            "release_permitted": False,
        }
