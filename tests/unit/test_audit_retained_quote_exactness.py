"""The retained-wire lane of the offline quote exactness audit."""

import gzip
import json
import sys
from pathlib import Path

import pytest
from eth_abi.abi import encode

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from audit_retained_quote_exactness import RecordedLane

from oasis_agent.fastpath import multichain_shadow as shadow
from oasis_agent.fastpath.multicall_universe import (
    MULTICALL3,
    _encode_aggregate3_calldata,
)

BLOCK = "0x" + "a1" * 32
POOL = "0x" + "b2" * 20


def _wire(tmp_path: Path, calls: list[tuple[str, bool, bytes]]) -> Path:
    results = [(True, bytes(32)), (True, encode(["uint256", "uint256"], [10**18, 10**6]))]
    response = "0x" + encode(["(bool,bytes)[]"], [results]).hex()
    frames = [
        {
            "request": json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "eth_getBlockByNumber",
                    "params": ["latest", False],
                }
            ),
            "response": json.dumps(
                {"jsonrpc": "2.0", "id": 1, "result": {"number": "0x1", "hash": BLOCK}}
            ),
        },
        {
            "request": json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "eth_call",
                    "params": [
                        {"to": MULTICALL3, "data": _encode_aggregate3_calldata(calls)},
                        {"blockHash": BLOCK, "requireCanonical": True},
                    ],
                }
            ),
            "response": json.dumps({"jsonrpc": "2.0", "id": 2, "result": response}),
        },
    ]
    path = tmp_path / "wire-main.jsonl.gz"
    with gzip.open(path, "wt") as handle:
        for frame in frames:
            handle.write(json.dumps(frame) + "\n")
    return path


def test_the_lane_indexes_retained_calls_by_block_target_and_calldata(tmp_path: Path) -> None:
    calls = [
        (MULTICALL3, False, shadow.sel("getChainId()")),
        (POOL, False, shadow.sel("getReserves()")),
    ]
    lane = RecordedLane(_wire(tmp_path, calls))

    assert lane.first_head is not None and lane.first_head["hash"] == BLOCK
    decoded, _ = lane.multicall(calls, BLOCK)
    assert [ok for ok, _ in decoded] == [True, True]
    assert lane.selector_counts() == {
        shadow.sel("getChainId()")[:4].hex(): 1,
        shadow.sel("getReserves()")[:4].hex(): 1,
    }


def test_an_absent_call_names_the_selectors_it_could_not_find(tmp_path: Path) -> None:
    calls = [
        (MULTICALL3, False, shadow.sel("getChainId()")),
        (POOL, False, shadow.sel("getReserves()")),
    ]
    lane = RecordedLane(_wire(tmp_path, calls))
    missing = [*calls, (POOL, False, shadow.sel("fee()"))]

    with pytest.raises(KeyError) as error:
        lane.multicall(missing, BLOCK)
    message = str(error.value)
    assert "1 retained calls are absent" in message
    assert shadow.sel("fee()")[:4].hex() in message


def test_a_frame_without_a_response_is_skipped(tmp_path: Path) -> None:
    path = tmp_path / "wire-main.jsonl.gz"
    with gzip.open(path, "wt") as handle:
        handle.write(
            json.dumps(
                {
                    "request": json.dumps(
                        {"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": []}
                    ),
                    "response": None,
                }
            )
            + "\n"
        )
    lane = RecordedLane(path)
    assert lane.first_head is None and lane.selector_counts() == {}
