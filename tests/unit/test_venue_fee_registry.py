"""The venue fee registry: units, sources and the refusals that keep a fee honest."""

import pytest
from pydantic import ValidationError

from oasis_agent.fastpath import multichain_shadow as scanner
from oasis_agent.fastpath.live_shadow_runner import ShadowRunnerError
from oasis_agent.fastpath.pool_graph import PoolKind
from oasis_agent.fastpath.venue_fees import (
    PIPS_PER_BPS,
    UNMODELLED_FEE_VENUES,
    VenueFeeSpec,
    decode_venue_fee,
)

POOL = "0x" + "22" * 20
FACTORY = "0x" + "42" * 20


def _spec(**overrides: object) -> VenueFeeSpec:
    fields: dict[str, object] = {
        "chain_id": 8453,
        "venue": "aerodrome_cl",
        "pool_kind": PoolKind.V3,
        "fee_source": "pool_fee_uint24",
        "unit": "pips",
    }
    fields.update(overrides)
    return VenueFeeSpec(**fields)  # type: ignore[arg-type]


def test_pool_fee_word_is_decoded_in_pips() -> None:
    spec = _spec()
    assert decode_venue_fee(spec, (2_500).to_bytes(32, "big")) == 2_500


def test_factory_fee_word_is_basis_points_and_converted() -> None:
    spec = _spec(
        venue="aerodrome_v2", pool_kind=PoolKind.V2, fee_source="factory_get_fee_bps", unit="bps"
    )
    # 30 bps is 3_000 pips; reading it as pips would price a 0.30% pool as 0.003%.
    assert decode_venue_fee(spec, (30).to_bytes(32, "big")) == 30 * PIPS_PER_BPS


@pytest.mark.parametrize("raw", [b"", (2_500).to_bytes(31, "big"), (0).to_bytes(32, "big")])
def test_malformed_or_out_of_range_pool_fee_is_refused(raw: bytes) -> None:
    with pytest.raises(ShadowRunnerError):
        decode_venue_fee(_spec(), raw)


@pytest.mark.parametrize("raw", [b"", (0).to_bytes(32, "big"), (1_000).to_bytes(32, "big")])
def test_malformed_or_out_of_range_factory_fee_is_refused(raw: bytes) -> None:
    spec = _spec(
        venue="aerodrome_v2", pool_kind=PoolKind.V2, fee_source="factory_get_fee_bps", unit="bps"
    )
    with pytest.raises(ShadowRunnerError):
        decode_venue_fee(spec, raw)


@pytest.mark.parametrize("source", ["v3_static_tier", "v4_slot0_dynamic"])
def test_a_source_that_is_not_a_fee_call_cannot_be_decoded(source: str) -> None:
    """A tick-spacing default or any other inferred value has no path through the registry."""
    spec = _spec(
        fee_source=source, pool_kind=PoolKind.V4 if source == "v4_slot0_dynamic" else PoolKind.V3
    )
    with pytest.raises(ValueError, match="not read from a fee call"):
        decode_venue_fee(spec, (500).to_bytes(32, "big"))


def test_unit_and_pool_kind_must_match_the_declared_source() -> None:
    with pytest.raises(ValidationError, match="denominated in bps"):
        _spec(fee_source="factory_get_fee_bps", unit="pips", pool_kind=PoolKind.V2)
    with pytest.raises(ValidationError, match="does not apply"):
        _spec(pool_kind=PoolKind.V2)
    with pytest.raises(ValidationError, match="denominated in pips"):
        _spec(unit="bps")


def test_verification_block_is_all_or_nothing() -> None:
    assert not _spec().verified
    with pytest.raises(ValidationError, match="all-or-nothing"):
        _spec(quoter="0x" + "ab" * 20)
    verified = _spec(
        quoter="0x" + "ab" * 20,
        runtime_sha256="a" * 64,
        verified_block_hash="0x" + "cd" * 32,
        verified_source="publicnode_base",
    )
    assert verified.verified


def test_unknown_keys_are_refused() -> None:
    with pytest.raises(ValidationError):
        _spec(tick_spacing_fee=500)


def test_the_shadow_issues_the_declared_fee_call_and_nothing_else() -> None:
    """The call that is issued and the word that is decoded come from one function."""
    chain = scanner.CHAINS["base"]
    velo = _spec(
        venue="aerodrome_v2", pool_kind=PoolKind.V2, fee_source="factory_get_fee_bps", unit="bps"
    )
    cl = _spec()
    static = _spec(venue="uniswap_v3", fee_source="v3_static_tier")
    specs = [
        scanner.Spec(
            POOL,
            PoolKind.V2,
            "aerodrome_v2",
            chain.native,
            chain.stable,
            3_000,
            None,
            volatile_fee_factory=FACTORY,
            fee_spec=velo,
        ),
        scanner.Spec(
            POOL, PoolKind.V3, "aerodrome_cl", chain.native, chain.stable, 500, 10, fee_spec=cl
        ),
        scanner.Spec(
            POOL, PoolKind.V3, "uniswap_v3", chain.native, chain.stable, 500, 10, fee_spec=static
        ),
    ]
    calls = scanner.price_calls(chain, specs)
    assert (POOL, False, scanner.sel("fee()")) in calls
    assert (
        FACTORY,
        False,
        scanner.sel("getFee(address,bool)", ["address", "bool"], (POOL, False)),
    ) in calls
    # A static tier is never read from a call, so exactly two fee calls exist for three pools.
    assert sum(1 for _, _, data in calls if data == scanner.sel("fee()")) == 1
    assert scanner._fee_call(specs[2]) is None


def test_a_declared_factory_source_without_a_factory_is_refused() -> None:
    chain = scanner.CHAINS["base"]
    spec = _spec(
        venue="aerodrome_v2", pool_kind=PoolKind.V2, fee_source="factory_get_fee_bps", unit="bps"
    )
    broken = scanner.Spec(
        POOL, PoolKind.V2, "aerodrome_v2", chain.native, chain.stable, 3_000, None, fee_spec=spec
    )
    with pytest.raises(RuntimeError, match="without a factory"):
        scanner.price_calls(chain, [broken])


def test_unmodelled_fee_venues_are_named_not_silently_priced() -> None:
    assert "camelot_v2" in UNMODELLED_FEE_VENUES


def test_a_hand_built_per_pool_fee_spec_without_a_source_is_refused() -> None:
    """A tail-discovered pool must declare its fee source, not inherit a discovery default."""
    chain = scanner.CHAINS["base"]
    cl = scanner.Spec(
        POOL, PoolKind.V3, "aerodrome_cl", chain.native, chain.stable, 500, 200, fee_spec=None
    )
    with pytest.raises(RuntimeError, match="must declare a pool fee"):
        scanner.price_calls(chain, [cl])
    velo = scanner.Spec(
        POOL, PoolKind.V2, "aerodrome_v2", chain.native, chain.stable, 3_000, None, fee_spec=None
    )
    with pytest.raises(RuntimeError, match="must declare a factory getFee"):
        scanner.price_calls(chain, [velo])
