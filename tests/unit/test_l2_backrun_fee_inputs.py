"""Regress pool fees that differ from the discovery default or change at another block."""

import pytest
from eth_abi.abi import encode

from oasis_agent.fastpath import multichain_shadow as scanner
from oasis_agent.fastpath.live_shadow_runner import ShadowRunnerError
from oasis_agent.fastpath.pool_graph import PoolKind
from oasis_agent.fastpath.venue_fees import VenueFeeSpec
from oasis_agent.uniswap_v4.liquidity_math import Q96

AERO_V2 = "0x" + "11" * 20
AERO_CL = "0x" + "22" * 20
UNI_V3 = "0x" + "33" * 20
CHAIN_ID = 8453


class PinnedLane:
    """A pinned lane whose subcalls answer from a fixed snapshot; an absent word fails."""

    def __init__(self, snapshots):
        self.snapshots = snapshots

    def multicall(self, calls, block_hash):
        snapshot = self.snapshots[block_hash]
        return [
            (True, snapshot[pool, data]) if (pool, data) in snapshot else (False, b"")
            for pool, _, data in calls
        ], ""


@pytest.fixture
def pools():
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
            fee_spec=VenueFeeSpec(
                chain_id=CHAIN_ID,
                venue="aerodrome_v2",
                pool_kind=PoolKind.V2,
                fee_source="factory_get_fee_bps",
                unit="bps",
            ),
        ),
        scanner.Spec(
            UNI_V3,
            PoolKind.V3,
            "uniswap_v3",
            token0,
            token1,
            500,
            10,
            fee_spec=VenueFeeSpec(
                chain_id=CHAIN_ID,
                venue="uniswap_v3",
                pool_kind=PoolKind.V3,
                fee_source="v3_static_tier",
                unit="pips",
            ),
        ),
        scanner.Spec(
            AERO_CL,
            PoolKind.V3,
            "aerodrome_cl",
            token0,
            token1,
            500,
            10,
            fee_spec=VenueFeeSpec(
                chain_id=CHAIN_ID,
                venue="aerodrome_cl",
                pool_kind=PoolKind.V3,
                fee_source="pool_fee_uint24",
                unit="pips",
            ),
        ),
    ]


def snapshot(pools, *, volatile_bps, cl_fee):
    reserves = encode(["uint256", "uint256", "uint256"], [10**18, 10**6, 0])
    data = {
        (scanner.MULTICALL3, scanner.sel("getChainId()")): encode(["uint256"], [CHAIN_ID]),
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


def test_backrun_reads_pool_fees_at_each_snapshot(pools):
    chain = scanner.CHAINS["base"]
    first = "0x" + "11" * 32
    second = "0x" + "22" * 32
    lane = PinnedLane(
        {
            first: snapshot(pools, volatile_bps=30, cl_fee=encode(["uint24"], [2500])),
            second: snapshot(pools, volatile_bps=40, cl_fee=encode(["uint24"], [154])),
        }
    )

    first_state, _, first_skipped = scanner.read_state(lane, chain, pools, first, 1)
    second_state, _, second_skipped = scanner.read_state(lane, chain, pools, second, 2)

    assert not first_skipped and not second_skipped
    # The Slipstream pool is priced by its own fee(), never by the tick-spacing default of 500.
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
def test_backrun_rejects_invalid_pinned_fees(pools, volatile_bps, cl_fee):
    chain = scanner.CHAINS["base"]
    block_hash = "0x" + "11" * 32
    lane = PinnedLane({block_hash: snapshot(pools, volatile_bps=volatile_bps, cl_fee=cl_fee)})

    with pytest.raises(ShadowRunnerError):
        scanner.read_state(lane, chain, pools, block_hash, 1)


def test_declared_dynamic_fee_source_without_its_call_is_refused(pools):
    """A dynamic source is never replaced by the discovery fee when its call is missing."""
    chain = scanner.CHAINS["base"]
    block_hash = "0x" + "11" * 32
    data = snapshot(pools, volatile_bps=30, cl_fee=encode(["uint24"], [2500]))
    del data[AERO_CL, scanner.sel("fee()")]
    lane = PinnedLane({block_hash: data})

    with pytest.raises(RuntimeError, match="failed subcall"):
        scanner.read_state(lane, chain, pools, block_hash, 1)
