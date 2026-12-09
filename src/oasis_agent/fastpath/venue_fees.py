"""Typed venue fee sources: the single place that decides how a pool's fee is read.

Two defect classes were found in the multichain block shadow on 2026-12-03 and are the reason
this module exists:

- Aerodrome V2's ``getFee(pool, false)`` returns **basis points**, and the scanner fed the raw
  word into a parts-per-million field, pricing a 0.30% pool as 0.003%.
- Aerodrome CL (SlipStream) pools carry their own ``fee()``, and the scanner priced every pool
  with the tick-spacing default from the factory instead.

Both are unit/source confusions, so a fee is now declared by an explicit
:class:`VenueFeeSpec` and decoded by :func:`decode_venue_fee`. A spec either names the on-chain
call it is read from or it is absent; a price is never inferred from a discovery default, a
tick spacing, or a neighbouring pool. ``decode_venue_fee`` fails closed: a source that is not
read from a fee call raises instead of returning a guess.

A spec's verification block (``quoter``, ``runtime_sha256``, ``verified_block_hash``,
``verified_source``) is all-or-nothing. ``None`` means "not verified here" and stays visible;
it is never upgraded by assumption.
"""

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .live_shadow_runner import decode_aero_factory_fee_pips, decode_slipstream_fee_pips
from .pool_graph import PoolKind

# Parts per million over basis points: 30 bps is 3_000 pips.
PIPS_PER_BPS = 100
FeeSource = Literal[
    "pool_fee_uint24",
    "factory_get_fee_bps",
    "v3_static_tier",
    "v4_slot0_dynamic",
]
# Sources whose value is read from a call at the quote block; the rest are immutable per pool.
DYNAMIC_FEE_SOURCES = frozenset({"pool_fee_uint24", "factory_get_fee_bps", "v4_slot0_dynamic"})
# Venues whose fee is not a single configured constant and is not modelled by any source above.
# A candidate that routes through one of them carries an unknown cost, never a modelled fee.
UNMODELLED_FEE_VENUES = frozenset({"camelot_v2"})


class VenueFeeSpec(BaseModel):
    """How one venue's pool fee is obtained, in explicit units."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    chain_id: int = Field(gt=0, lt=1 << 64)
    venue: str = Field(pattern=r"^[a-z0-9][a-z0-9_]{0,63}$")
    pool_kind: PoolKind
    fee_source: FeeSource
    unit: Literal["pips", "bps"]
    quoter: str | None = Field(default=None, pattern=r"^0x[a-f0-9]{40}$")
    runtime_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    verified_block_hash: str | None = Field(default=None, pattern=r"^0x[a-f0-9]{64}$")
    verified_source: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")

    @model_validator(mode="after")
    def _contract(self) -> Self:
        expected = {
            "pool_fee_uint24": ("pips", (PoolKind.V3, PoolKind.SLIPSTREAM)),
            "factory_get_fee_bps": ("bps", (PoolKind.V2,)),
            "v3_static_tier": ("pips", (PoolKind.V3, PoolKind.SLIPSTREAM)),
            "v4_slot0_dynamic": ("pips", (PoolKind.V4,)),
        }[self.fee_source]
        unit, kinds = expected
        if self.unit != unit:
            raise ValueError(f"{self.fee_source} is denominated in {unit}, not {self.unit}")
        if self.pool_kind not in kinds:
            raise ValueError(f"{self.fee_source} does not apply to {self.pool_kind.value} pools")
        verification = (
            self.quoter,
            self.runtime_sha256,
            self.verified_block_hash,
            self.verified_source,
        )
        if any(item is None for item in verification) != all(item is None for item in verification):
            raise ValueError("the verification block is all-or-nothing")
        return self

    @property
    def verified(self) -> bool:
        """True only when the fee source's code identity was pinned on a named source."""
        return self.quoter is not None

    @property
    def dynamic(self) -> bool:
        return self.fee_source in DYNAMIC_FEE_SOURCES


def decode_venue_fee(spec: VenueFeeSpec, raw: bytes) -> int:
    """Fee in pips from the pinned call's return data; a non-call source is refused."""
    if spec.fee_source == "pool_fee_uint24":
        return decode_slipstream_fee_pips(raw)
    if spec.fee_source == "factory_get_fee_bps":
        return decode_aero_factory_fee_pips(raw)
    raise ValueError(f"{spec.fee_source} is not read from a fee call")
