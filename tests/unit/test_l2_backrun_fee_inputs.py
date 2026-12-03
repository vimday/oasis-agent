"""Regress pool fees that differ from the discovery default or change at another block."""

from importlib import import_module
from pathlib import Path

import pytest
from eth_abi.abi import encode

from oasis_agent.fastpath.live_shadow_runner import ShadowRunnerError
from oasis_agent.fastpath.pool_graph import PoolKind
from oasis_agent.uniswap_v4.liquidity_math import Q96

AERO_V2 = "0x" + "11" * 20
AERO_CL = "0x" + "22" * 20
UNI_V3 = "0x" + "33" * 20


class PinnedLane:
    def __init__(self, snapshots):
        self.snapshots = snapshots

    def multicall(self, calls, block_hash):
        snapshot = self.snapshots[block_hash]
        return [(True, snapshot[pool, data]) for pool, _, data in calls], ""


@pytest.fixture
def scanner(monkeypatch):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root / "docs" / "verification" / "fixtures"))
    return import_module("run_multichain_block_shadow")


@pytest.fixture
def pools(scanner):
    chain = scanner.CHAINS["base"]
    token0, token1 = sorted((chain.native, chain.stable))
    ((factory, _, _),) = chain.velo_v2
    return [
        scanner.Spec(
            AERO_V2,
            PoolKind.V2,
            "aerodrome_v2",
            token0,
            token1,
            3_000,
            None,
            volatile_fee_factory=factory,
        ),
        scanner.Spec(UNI_V3, PoolKind.V3, "uniswap_v3", token0, token1, 500, 10),
        scanner.Spec(AERO_CL, PoolKind.V3, "aerodrome_cl", token0, token1, 500, 10),
    ]


def snapshot(scanner, pools, *, volatile_bps, cl_fee):
    reserves = encode(["uint256", "uint256", "uint256"], [10**18, 10**6, 0])
    data = {
        (scanner.MULTICALL3, scanner.sel("getChainId()")): encode(["uint256"], [8453]),
        (AERO_V2, scanner.sel("getReserves()")): reserves,
        (
            pools[0].volatile_fee_factory,
            scanner.sel("getFee(address,bool)", ["address", "bool"], (AERO_V2, False)),
        ): encode(["uint256"], [volatile_bps]),
        (AERO_CL, scanner.sel("fee()")): cl_fee,
    }
    for pool in (UNI_V3, AERO_CL):
        data[pool, scanner.sel("slot0()")] = encode(["uint160", "int24"], [Q96, 0])
        data[pool, scanner.sel("liquidity()")] = encode(["uint128"], [10**18])
        for bitmap_word in (-1, 0, 1):
            data[pool, scanner.sel("tickBitmap(int16)", ["int16"], (bitmap_word,))] = bytes(32)
    return data


def test_backrun_reads_pool_fees_at_each_snapshot(scanner, pools):
    first = "0x" + "11" * 32
    second = "0x" + "22" * 32
    lane = PinnedLane(
        {
            first: snapshot(scanner, pools, volatile_bps=30, cl_fee=encode(["uint24"], [2500])),
            second: snapshot(scanner, pools, volatile_bps=40, cl_fee=encode(["uint24"], [154])),
        }
    )

    first_state, _, first_skipped = scanner.read_state(
        lane, scanner.CHAINS["base"], pools, first, 1
    )
    second_state, _, second_skipped = scanner.read_state(
        lane, scanner.CHAINS["base"], pools, second, 2
    )

    assert not first_skipped and not second_skipped
    assert {pool: node.fee_pips for pool, node in first_state.items()} == {
        AERO_V2: 3_000,
        UNI_V3: 500,
        AERO_CL: 2_500,
    }
    assert {pool: node.fee_pips for pool, node in second_state.items()} == {
        AERO_V2: 4_000,
        UNI_V3: 500,
        AERO_CL: 154,
    }


@pytest.mark.parametrize(
    ("volatile_bps", "cl_fee"), [(1000, (2500).to_bytes(32, "big")), (30, b"")]
)
def test_backrun_rejects_invalid_pinned_fees(scanner, pools, volatile_bps, cl_fee):
    block_hash = "0x" + "11" * 32
    lane = PinnedLane(
        {block_hash: snapshot(scanner, pools, volatile_bps=volatile_bps, cl_fee=cl_fee)}
    )

    with pytest.raises(ShadowRunnerError):
        scanner.read_state(lane, scanner.CHAINS["base"], pools, block_hash, 1)
