"""Synthetic Prague execution headers and independent Ethereum Bloom vectors."""

from typing import Any

import pytest
from eth_hash.auto import keccak

from oasis_agent.evidence.state_trie import PRAGUE_FIELDS
from oasis_agent.evm.rlp import encode
from oasis_agent.fastpath.burn_competition import RETH_TOKEN, TOKENS_BURNED_TOPIC0
from oasis_agent.fastpath.ekubo_math import EKUBO_CORE
from scripts.reth_forward_headers import HeaderAudit
from scripts.reth_swap_logs import DEFAULT_UNIV4_POOL_IDS, UNIV4_POOL_MANAGER, UNIV4_SWAP_TOPIC0

C1, E8 = DEFAULT_UNIV4_POOL_IDS
EXTRA = "0x" + "aa" * 32


def _header(*terms: str, number: int = 100, parent: str = EXTRA) -> dict[str, Any]:
    bloom = bytearray(256)
    for term in terms:
        digest = keccak(bytes.fromhex(term[2:]))
        for i in range(0, 6, 2):
            bit = (digest[i] % 8) * 256 + digest[i + 1]
            bloom[255 - bit // 8] |= 1 << (bit % 8)
    raw = {name: "0x" + "00" * width if width >= 0 else "0x0" for name, width in PRAGUE_FIELDS}
    raw.update(
        number=hex(number),
        timestamp=hex(1_770_000_000 + 12 * number),
        parentHash=parent,
        logsBloom="0x" + bloom.hex(),
        gasLimit=hex(30_000_000),
        gasUsed=hex(21_000),
        baseFeePerGas=hex(10**8),
    )
    fields = [
        int(raw[name], 16) if width < 0 else bytes.fromhex(raw[name][2:])
        for name, width in PRAGUE_FIELDS
    ]
    return {**raw, "hash": "0x" + keccak(encode(fields)).hex()}


def _log(header: dict[str, Any]) -> dict[str, Any]:
    return {
        "address": UNIV4_POOL_MANAGER,
        "topics": [UNIV4_SWAP_TOPIC0, C1, EXTRA],
        "blockNumber": header["number"],
        "blockHash": header["hash"],
        "logIndex": "0x0",
        "removed": False,
    }


def test_repeated_header_checks_every_response_and_counts_exclusions_once() -> None:
    first = _header(UNIV4_POOL_MANAGER, UNIV4_SWAP_TOPIC0, C1, EXTRA, EKUBO_CORE)
    second = _header(RETH_TOKEN, TOKENS_BURNED_TOPIC0, number=101, parent=first["hash"])
    audit = HeaderAudit()
    audit.header(first)
    audit.header(first.copy())
    log = _log(first)
    audit.logs([log, {**log, "address": EKUBO_CORE, "topics": [], "logIndex": "0x1"}])
    audit.logs([log])
    audit.header(second)
    audit.logs([])
    summary = audit.summary()
    assert summary["header_queries"] == 3 and summary["unique_headers"] == 2
    assert summary["log_rows_including_repeats"] == 3
    excluded = {"burn": 1, "ekubo_emitter_only": 1, C1[:10]: 1, E8[:10]: 2}
    assert summary["bloom_excludes_event_or_emitter_in_blocks"] == excluded
    assert summary["unresolved_by_bloom"] == {k: 2 - v for k, v in excluded.items()}
    for flag in (
        "canonical_chain_independently_verified",
        "receipt_trie_verified",
        "log_completeness_verified",
        "counts_toward_5bps_gate",
        "execution_eligible",
        "release_permitted",
    ):
        assert summary[flag] is False
    with pytest.raises(ValueError):
        audit.logs([log])


def test_unobserved_bloom_positive_stays_unresolved() -> None:
    audit = HeaderAudit()
    audit.header(_header(UNIV4_POOL_MANAGER, UNIV4_SWAP_TOPIC0, E8, EKUBO_CORE, RETH_TOKEN))
    audit.logs([])
    assert audit.summary()["unresolved_by_bloom"] == {
        "burn": 0,
        "ekubo_emitter_only": 1,
        C1[:10]: 0,
        E8[:10]: 1,
    }


@pytest.mark.parametrize("missing", [UNIV4_POOL_MANAGER, UNIV4_SWAP_TOPIC0, C1, EXTRA])
def test_bloom_requires_address_and_all_indexed_topics(missing: str) -> None:
    audit = HeaderAudit()
    header = _header(
        *(t for t in (UNIV4_POOL_MANAGER, UNIV4_SWAP_TOPIC0, C1, EXTRA) if t != missing)
    )
    audit.header(header)
    with pytest.raises(ValueError, match="Bloom"):
        audit.logs([_log(header)])


@pytest.mark.parametrize("field", ["hash", "logsBloom", "extraData", "number", "requestsHash"])
def test_duplicate_poll_cannot_skip_rlp_validation(field: str) -> None:
    audit = HeaderAudit()
    head = _header()
    audit.header(head)
    change = {
        "hash": EXTRA,
        "logsBloom": "0x" + "01" * 256,
        "extraData": "0xaa",
        "number": True,
        "requestsHash": EXTRA,
    }
    with pytest.raises(ValueError):
        audit.header({**head, field: change[field]})
    assert audit.summary()["header_queries"] == 1


def test_individually_valid_headers_cannot_conflict_or_regress() -> None:
    first = _header()
    audit = HeaderAudit()
    audit.header(first)
    for bad in (_header(RETH_TOKEN), _header(number=99), _header(number=101)):
        with pytest.raises(ValueError):
            audit.header(bad)
    assert audit.summary()["unique_headers"] == 1


@pytest.mark.parametrize(
    "change",
    [
        {"address": "0x1234"},
        {"address": []},
        {"topics": None},
        {"topics": [True]},
        {"topics": [C1] * 5},
        {"topics": [RETH_TOKEN]},
        {"blockHash": EXTRA},
        {"blockNumber": "0x12"},
        {"removed": 0},
        {"logIndex": "0x00"},
    ],
)
def test_invalid_or_duplicate_logs_never_partially_increment_the_summary(
    change: dict[str, Any],
) -> None:
    audit = HeaderAudit()
    head = _header(UNIV4_POOL_MANAGER, UNIV4_SWAP_TOPIC0, C1, EXTRA)
    log = _log(head)
    with pytest.raises(ValueError):
        audit.logs([])
    audit.header(head)
    invalid_batches: tuple[object, ...] = (
        None,
        {},
        [log, log],
        [log, {**log, "logIndex": "0x1", **change}],
    )
    for invalid in invalid_batches:
        with pytest.raises(ValueError):
            audit.logs(invalid)
    assert audit.summary()["log_rows_including_repeats"] == 0
