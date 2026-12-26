"""Two-provider retained account NAV, including v4 fees and both USD feeds.

Feed pin provenance is recorded in docs/verification/BASE_LP_RESEARCH_CHECKPOINTS.md.
Every capture verifies them again; a declaration alone supplies no observed price.
USD values floor each asset leg. Raw units and feed answers never pass through float.
"""

import json
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from eth_abi.abi import decode, encode

from ..evidence.exact_capture import (
    decode_header,
    require_code_hash,
    successful_results,
    validate_session_pair,
    wire_envelope,
)
from ..evidence.rpc_validation import restore_exchanges, rpc_quantity
from ..evidence.store import EvidenceStore
from ..execution.account_capture import SessionFactory
from ..farming.positions import position_id
from ..models.common import (
    BlockRef,
    EvidenceRef,
    canonical_json,
    evidence_ref_from_json,
    sha256_hex,
)
from ..rpc.transport import RpcExchange
from ..uniswap_v4.liquidity_math import MAX_TICK, sqrt_price_at_tick
from .acquisition import acquire_pair
from .config import LiveConfig, PublicUsdConfig
from .nav_errors import NavRefusal as NavRefusal  # noqa: PLC0414 - preserve public exception API
from .positions import _call, collect_position_outcome, replay_position_outcome
from .public_usd_prices import POLICY as PUBLIC_PRICE_POLICY
from .public_usd_prices import fetch_public_prices, verify_public_prices
from .state import Position
from .v4lp import position_amounts
from .wallet import WalletBalance, WalletScope, capture_wallet, replay_wallet

USDC_USD_FEED = "0x7e860098f58bbfc8648a4311b374b1d669a2bc6b"
ETH_USD_FEED = "0x71041dddad3595f9ced3dccfbe3d1f4b0a16bb70"
FEED_RUNTIME = "0xbd6f524cdc4268b6bd1bb6f77a8821faeea9c52ee9e0afa0b6d948ce82c966c2"
MAX_HEAD_AGE_SECONDS = 120
# The USDC/USD round may be up to its own ceiling old; outside this band it never values NAV.
USDC_STABLE_BAND_BPS = 200


def require_usdc_nav_band(answer: int) -> None:
    """Apply the fixed NAV band to an authenticated eight-decimal USDC answer."""
    if abs(answer - 10**8) * 10_000 > USDC_STABLE_BAND_BPS * 10**8:
        raise NavRefusal("NAV USDC / USD answer outside stable band")


def feed_max_age(c: LiveConfig, usdc: bool) -> int:
    """Per-feed staleness ceiling, each bounded by the owner's 1800-second maximum."""
    return c.usdc_oracle_max_age_seconds if usdc else c.oracle_max_age_seconds


def _abi(types: list[str], raw: object) -> tuple[object, ...]:
    if not isinstance(raw, str) or not raw.startswith("0x"):
        raise NavRefusal("valuation ABI bytes missing")
    data = bytes.fromhex(raw[2:])
    values = tuple(decode(types, data))
    if encode(types, values) != data:
        raise NavRefusal("noncanonical valuation ABI")
    return values


def requests(
    c: LiveConfig, block: BlockRef, position: Position | None, *, inventory_checked: bool = True
) -> list[tuple[str, list[object]]]:
    pin = {"blockHash": block.block_hash, "requireCanonical": True}
    result: list[tuple[str, list[object]]] = [
        ("eth_chainId", []),
        ("eth_getBlockByNumber", [hex(block.number), False]),
        ("eth_getCode", [c.state_view, pin]),
        _call(c.state_view, "getSlot0(bytes32)", ["bytes32"], [bytes.fromhex(c.pool_id[2:])], pin),
    ]
    for feed in (c.eth_usd_feed, USDC_USD_FEED):
        result.append(("eth_getCode", [feed, pin]))
        result.extend(
            _call(feed, sig, [], [], pin)
            for sig in ("decimals()", "description()", "latestRoundData()")
        )
    if inventory_checked:
        result.extend(
            [
                ("eth_getCode", [c.position_manager, pin]),
                _call(c.position_manager, "balanceOf(address)", ["address"], [c.account], pin),
            ]
        )
    if position is not None:
        core = position_id(c.position_manager, position.lower, position.upper, position.token_id)
        result.extend(
            [
                _call(
                    c.state_view,
                    "getPositionInfo(bytes32,bytes32)",
                    ["bytes32", "bytes32"],
                    [bytes.fromhex(c.pool_id[2:]), bytes.fromhex(core[2:])],
                    pin,
                ),
                _call(
                    c.state_view,
                    "getFeeGrowthInside(bytes32,int24,int24)",
                    ["bytes32", "int24", "int24"],
                    [bytes.fromhex(c.pool_id[2:]), position.lower, position.upper],
                    pin,
                ),
            ]
        )
    result.append(("eth_getBlockByNumber", [hex(block.number), False]))
    return result


def _feed_answers(c: LiveConfig, block: BlockRef, vals: tuple[object, ...]) -> list[int]:
    if block.timestamp is None:
        raise NavRefusal("NAV block timestamp missing")
    answers = []
    for i, description in ((4, "ETH / USD"), (8, "USDC / USD")):
        require_code_hash(vals[i], FEED_RUNTIME)
        if _abi(["uint8"], vals[i + 1]) != (8,) or _abi(["string"], vals[i + 2]) != (description,):
            raise NavRefusal("NAV feed identity/decimals changed")
        round_id, answer, started, updated, answered = _abi(
            ["uint80", "int256", "uint256", "uint256", "uint80"], vals[i + 3]
        )
        if (
            type(answer) is not int
            or type(updated) is not int
            or type(started) is not int
            or type(round_id) is not int
            or type(answered) is not int
        ):
            raise NavRefusal("invalid feed integers")
        if (
            round_id <= 0
            or answer <= 0
            or answered < round_id
            or not 0 < started <= updated
            or not 0 <= block.timestamp - updated <= feed_max_age(c, i == 8)
        ):
            raise NavRefusal(f"NAV {description} feed incomplete, stale or future")
        if i == 8:
            # Freshness alone never admits a stablecoin answer outside the approved band.
            require_usdc_nav_band(answer)
        answers.append(answer)
    return answers


@dataclass(frozen=True, slots=True)
class AccountValue:
    wallet: WalletBalance
    sqrt_price: int
    tick: int
    eth_answer: int
    usdc_answer: int
    principal0: int
    principal1: int
    fee0: int
    fee1: int
    nav_micros: int

    @property
    def position_micros(self) -> int:
        return (self.principal0 + self.fee0) * self.eth_answer // 10**20 + (
            self.principal1 + self.fee1
        ) * self.usdc_answer // 10**8


@dataclass(frozen=True, slots=True)
class NavCapture:
    wallet: EvidenceRef
    position: Position | None
    position_evidence: EvidenceRef | None
    exchanges: tuple[RpcExchange, ...]
    inventory_checked: bool = field(default=True, kw_only=True)

    def _requests(self, c: LiveConfig, block: BlockRef) -> list[tuple[str, list[object]]]:
        return requests(c, block, self.position, inventory_checked=self.inventory_checked)

    def _prices(
        self, store: EvidenceStore, c: LiveConfig, block: BlockRef, vals: tuple[object, ...]
    ) -> list[int]:
        return _feed_answers(c, block, vals)

    def reconstruct(self, store: EvidenceStore, c: LiveConfig) -> AccountValue:
        proof = replay_wallet(store, self.wallet)
        wallet = proof.reconstruct()
        block = wallet.header.ref
        if proof.scope != WalletScope.from_config(c) or c.eth_usd_feed != ETH_USD_FEED:
            raise NavRefusal("valuation scope differs from pinned Base policy")
        if block.timestamp is None or (self.position is None) != (self.position_evidence is None):
            raise NavRefusal("position or timestamp evidence missing")
        if self.position is not None and self.position_evidence is not None:
            p = replay_position_outcome(store, self.position_evidence)
            if (
                p.block != block
                or self.position_evidence.source != self.wallet.source
                or p.scope.account != c.account
                or p.scope.pool_id != c.pool_id
                or p.scope.position_manager != c.position_manager
                or p.scope.state_view != c.state_view
                or p.scope.position_manager_hash != c.expected_pins["position_manager"]
                or p.scope.state_view_hash != c.expected_pins["state_view"]
                or (
                    p.scope.token_id,
                    p.scope.lower,
                    p.scope.upper,
                    p.scope.liquidity,
                    p.scope.burned,
                )
                != (
                    self.position.token_id,
                    self.position.lower,
                    self.position.upper,
                    self.position.liquidity,
                    False,
                )
            ):
                raise NavRefusal("NAV position proof differs from declared holding")
        if sum(len(x.request_payload) + len(x.response_payload) for x in self.exchanges) > 500_000:
            raise NavRefusal("NAV evidence byte budget exceeded")
        vals = successful_results(self.exchanges, self._requests(c, block))
        if (
            rpc_quantity(vals[0]) != c.chain_id
            or decode_header(vals[1], chain_id=c.chain_id) != wallet.header
            or decode_header(vals[-1], chain_id=c.chain_id) != wallet.header
        ):
            raise NavRefusal("NAV chain/header changed")
        require_code_hash(vals[2], c.expected_pins["state_view"])
        if self.inventory_checked:
            index = -5 if self.position is not None else -3
            require_code_hash(vals[index], c.expected_pins["position_manager"])
            count = _abi(["uint256"], vals[index + 1])[0]
            if count != int(self.position is not None):
                raise NavRefusal("NAV position inventory differs from declared holding")
        sqrt, tick, _, _ = _abi(["uint160", "int24", "uint24", "uint24"], vals[3])
        if type(sqrt) is not int or type(tick) is not int:
            raise NavRefusal("NAV pool price and tick must be integers")
        if tick >= MAX_TICK or not sqrt_price_at_tick(tick) <= sqrt <= sqrt_price_at_tick(tick + 1):
            raise NavRefusal("NAV pool price/tick inconsistent")
        answers = self._prices(store, c, block, vals)
        principal0 = principal1 = fee0 = fee1 = 0
        if self.position is not None:
            liquidity, last0, last1 = _abi(["uint128", "uint256", "uint256"], vals[-3])
            growth0, growth1 = _abi(["uint256", "uint256"], vals[-2])
            if liquidity != self.position.liquidity:
                raise NavRefusal("manager/core liquidity disagreement")
            if (
                type(liquidity) is not int
                or type(last0) is not int
                or type(last1) is not int
                or type(growth0) is not int
                or type(growth1) is not int
            ):
                raise NavRefusal("NAV liquidity and fee growth must be integers")
            fee0 = ((growth0 - last0) % 2**256) * liquidity // 2**128
            fee1 = ((growth1 - last1) % 2**256) * liquidity // 2**128
            if max(fee0, fee1) >= 2**127:
                raise NavRefusal("claimable fees exceed protocol signed balance bounds")
            principal0, principal1 = position_amounts(
                sqrt, self.position.lower, self.position.upper, liquidity
            )
        # Each wallet/position leg floors independently, never inflating NAV.
        nav = (
            wallet.native * answers[0] // 10**20
            + wallet.token * answers[1] // 10**8
            + (principal0 + fee0) * answers[0] // 10**20
            + (principal1 + fee1) * answers[1] // 10**8
        )
        return AccountValue(
            wallet, sqrt, tick, answers[0], answers[1], principal0, principal1, fee0, fee1, nav
        )

    def payload(self, store: EvidenceStore, c: LiveConfig) -> bytes:
        return canonical_json(
            {
                "schema": "oasis.live-nav.v2" if self.inventory_checked else "oasis.live-nav.v1",
                "config_hash": sha256_hex(canonical_json(asdict(c))),
                "wallet": asdict(self.wallet),
                "position": asdict(self.position) if self.position else None,
                "position_evidence": asdict(self.position_evidence)
                if self.position_evidence
                else None,
                "value": asdict(self.reconstruct(store, c)),
                "execution_eligible": False,
            }
        )


def replay_nav(store: EvidenceStore, ref: EvidenceRef, c: LiveConfig) -> NavCapture:
    if isinstance(c, PublicUsdConfig):
        return replay_public_nav(store, ref, c)
    record = store.get_record(ref)
    if ref.kind != "live_nav" or record.request_payload is None:
        raise NavRefusal("NAV raw proof missing")
    d = json.loads(record.payload)
    if d.get("schema") not in {"oasis.live-nav.v1", "oasis.live-nav.v2"}:
        raise NavRefusal("NAV schema unsupported")
    capture = NavCapture(
        evidence_ref_from_json(d["wallet"]),
        Position(**d["position"]) if d["position"] else None,
        evidence_ref_from_json(d["position_evidence"]) if d["position_evidence"] else None,
        restore_exchanges(record.request_payload, record.raw_response_payload),
        inventory_checked=d["schema"] == "oasis.live-nav.v2",
    )
    if (
        ref.block != capture.wallet.block
        or ref.source != capture.wallet.source
        or capture.payload(store, c) != record.payload
    ):
        raise NavRefusal("NAV interpretation contradicts raw bytes")
    return capture


def replay_nav_quorum(
    store: EvidenceStore,
    refs: tuple[EvidenceRef, ...],
    c: LiveConfig,
    *,
    sources: tuple[str, str],
) -> AccountValue:
    """Rebuild an expected historical pair; this does not establish current freshness."""
    if (
        len(refs) != 2
        or len(sources) != 2
        or not all(isinstance(s, str) and s for s in sources)
        or sources[0] == sources[1]
        or tuple(r.source for r in refs) != sources
        or refs[0].block is None
        or refs[0].block != refs[1].block
    ):
        raise NavRefusal("NAV checkpoint requires its declared source pair and one block")
    captures = [replay_nav(store, ref, c) for ref in refs]
    if (
        captures[0].position != captures[1].position
        or captures[0].inventory_checked != captures[1].inventory_checked
    ):
        raise NavRefusal("NAV checkpoint position declarations disagree")
    values = [p.reconstruct(store, c) for p in captures]
    calls = captures[0]._requests(c, refs[0].block)
    # Equal rounded NAV alone can hide different rounds or fee-growth state.
    if values[0] != values[1] or successful_results(
        captures[0].exchanges, calls
    ) != successful_results(captures[1].exchanges, calls):
        raise NavRefusal("NAV checkpoint raw observations disagree")
    return values[0]


def nav_fresh_until(
    store: EvidenceStore,
    refs: tuple[EvidenceRef, ...],
    c: LiveConfig,
    *,
    sources: tuple[str, str],
) -> int:
    """Derive the last usable second from raw quorum head and both feed clocks.

    Consumers must compare their clock again after slow work and immediately
    before key use. Historical checkpoint replay deliberately remains timeless.
    """
    value = replay_nav_quorum(store, refs, c, sources=sources)
    block = value.wallet.header.ref
    if block.timestamp is None:
        raise NavRefusal("NAV block timestamp missing")
    capture = replay_nav(store, refs[0], c)
    if not capture.inventory_checked:
        raise NavRefusal("NAV historical proof lacks current position inventory")
    if isinstance(c, PublicUsdConfig):
        if not isinstance(capture, PublicNavCapture):
            raise NavRefusal("public NAV proof type differs")
        return int(replay_public_prices(store, capture.price_evidence, c, block)["valid_until"])
    values = successful_results(capture.exchanges, capture._requests(c, block))
    deadlines = [block.timestamp + MAX_HEAD_AGE_SECONDS]
    for index, usdc in ((7, False), (11, True)):
        updated = _abi(["uint80", "int256", "uint256", "uint256", "uint80"], values[index])[3]
        if type(updated) is not int:
            raise NavRefusal("NAV feed timestamp must be an integer")
        deadlines.append(updated + feed_max_age(c, usdc))
    return min(deadlines)


def capture_nav(
    store: EvidenceStore,
    c: LiveConfig,
    block: BlockRef,
    position: Position | None,
    *,
    sources: tuple[str, str],
    sessions: SessionFactory,
    public_prices: bytes | None = None,
    observed_at_ms: int | None = None,
) -> tuple[AccountValue, tuple[EvidenceRef, EvidenceRef]]:
    if isinstance(c, PublicUsdConfig):
        return capture_public_nav(
            store,
            c,
            block,
            position,
            sources=sources,
            sessions=sessions,
            raw_prices=public_prices,
            now_ms=observed_at_ms,
        )
    if public_prices is not None or observed_at_ms is not None:
        raise NavRefusal("Chainlink NAV cannot consume a public USD price bundle")
    calls = requests(c, block, position)
    pair = (sessions(sources[0]), sessions(sources[1]))
    validate_session_pair(*pair)
    if (pair[0][2], pair[1][2]) != sources:
        raise NavRefusal("NAV source aliases changed")
    # Retain the canonical wire order for replay, but validate its pricing prefix
    # before doing inventory reads. Successful acquisition adds no RPC requests.
    prefix = calls[:12]

    def verify_prices() -> None:
        opening = []
        for session in pair:
            vals = successful_results(session[1].exchanges, prefix)
            header = decode_header(vals[1], chain_id=c.chain_id)
            if rpc_quantity(vals[0]) != c.chain_id or header.ref != block:
                raise NavRefusal("NAV chain/header changed")
            _feed_answers(c, block, vals)
            opening.append(vals)
        if opening[0] != opening[1]:
            raise NavRefusal("NAV raw observations disagree")

    acquire_pair(pair, calls, checkpoint=(len(prefix), verify_prices))
    wallets = capture_wallet(store, c, block, sources=sources, sessions=sessions)
    positions = (
        None
        if position is None
        else collect_position_outcome(
            store,
            c,
            block,
            token_id=position.token_id,
            lower=position.lower,
            upper=position.upper,
            liquidity=position.liquidity,
            burned=False,
            sources=sources,
            sessions=sessions,
        )
    )
    captures = []
    for i, session in enumerate(pair):
        captures.append(
            NavCapture(
                wallets[i], position, positions[i] if positions else None, session[1].exchanges
            )
        )
    if captures[0].reconstruct(store, c) != captures[1].reconstruct(store, c):
        raise NavRefusal("NAV providers disagree")
    # Compare complete observed rounds/core state too, not only rounded valuations.
    results = [successful_results(x.exchanges, requests(c, block, position)) for x in captures]
    if results[0] != results[1]:
        raise NavRefusal("NAV raw observations disagree")
    refs = tuple(
        store.put(
            "live_nav",
            p.payload(store, c),
            block,
            p.wallet.source,
            request=wire_envelope(p.exchanges, response=False),
            raw_response=wire_envelope(p.exchanges, response=True),
            interpretation={"execution_eligible": False},
        )
        for p in captures
    )
    for ref in refs:
        replay_nav(store, ref, c)
    return captures[0].reconstruct(store, c), (refs[0], refs[1])


PUBLIC_NAV_KIND = "live_public_usd_nav"
PUBLIC_PRICE_KIND = "live_public_usd_prices"


def require_public_price_policy(c: LiveConfig) -> None:
    if not isinstance(c, PublicUsdConfig) or c.usd_price_source != PUBLIC_PRICE_POLICY:
        raise NavRefusal("explicit public USD pricing configuration required")
    c.validate()


def replay_public_prices(
    store: EvidenceStore, ref: EvidenceRef, c: LiveConfig, block: BlockRef
) -> dict[str, Any]:
    require_public_price_policy(c)
    if ref.kind != PUBLIC_PRICE_KIND or ref.source != PUBLIC_PRICE_POLICY or ref.block != block:
        raise NavRefusal("public USD price scope differs")
    record = store.get_record(ref)
    if record.request_payload is None:
        raise NavRefusal("public USD raw observations missing")
    request = json.loads(record.request_payload)
    if set(request) != {"config_hash", "observed_at_ms"} or request["config_hash"] != sha256_hex(
        canonical_json(asdict(c))
    ):
        raise NavRefusal("public USD configuration binding differs")
    value = verify_public_prices(
        record.raw_response_payload, c, block, now_ms=request["observed_at_ms"]
    )
    if record.payload != canonical_json(value):
        raise NavRefusal("public USD interpretation contradicts raw observations")
    return value


@dataclass(frozen=True, slots=True)
class PublicNavCapture(NavCapture):
    price_evidence: EvidenceRef

    def _requests(self, c: LiveConfig, block: BlockRef) -> list[tuple[str, list[object]]]:
        calls = requests(c, block, self.position, inventory_checked=self.inventory_checked)
        return calls[:4] + calls[12:]

    def _prices(
        self, store: EvidenceStore, c: LiveConfig, block: BlockRef, vals: tuple[object, ...]
    ) -> list[int]:
        result = replay_public_prices(store, self.price_evidence, c, block)
        return [int(result["prices"][feed]) for feed in ("ETH", "USDC")]

    def payload(self, store: EvidenceStore, c: LiveConfig) -> bytes:
        result = json.loads(NavCapture.payload(self, store, c))
        result.update(
            schema="oasis.live-public-usd-nav.v1", price_evidence=asdict(self.price_evidence)
        )
        return canonical_json(result)


def replay_public_nav(store: EvidenceStore, ref: EvidenceRef, c: LiveConfig) -> PublicNavCapture:
    require_public_price_policy(c)
    record = store.get_record(ref)
    if ref.kind != PUBLIC_NAV_KIND or record.request_payload is None:
        raise NavRefusal("public USD NAV raw proof missing")
    data = json.loads(record.payload)
    if data.get("schema") != "oasis.live-public-usd-nav.v1":
        raise NavRefusal("public USD NAV schema differs")
    proof = PublicNavCapture(
        evidence_ref_from_json(data["wallet"]),
        Position(**data["position"]) if data["position"] else None,
        evidence_ref_from_json(data["position_evidence"]) if data["position_evidence"] else None,
        restore_exchanges(record.request_payload, record.raw_response_payload),
        evidence_ref_from_json(data["price_evidence"]),
    )
    if (
        ref.block != proof.wallet.block
        or ref.source != proof.wallet.source
        or proof.payload(store, c) != record.payload
    ):
        raise NavRefusal("public USD NAV interpretation contradicts raw proofs")
    return proof


def capture_public_nav(
    store: EvidenceStore,
    c: LiveConfig,
    block: BlockRef,
    position: Position | None,
    *,
    sources: tuple[str, str],
    sessions: SessionFactory,
    raw_prices: bytes | None = None,
    now_ms: int | None = None,
) -> tuple[AccountValue, tuple[EvidenceRef, EvidenceRef]]:
    require_public_price_policy(c)
    # The configuration is opt-in. Default Chainlink acquisition never calls HTTPS.
    raw = fetch_public_prices() if raw_prices is None else raw_prices
    observed = time.time_ns() // 1_000_000 if now_ms is None else now_ms
    verified = verify_public_prices(raw, c, block, now_ms=observed)
    wallets = capture_wallet(store, c, block, sources=sources, sessions=sessions)
    prices = store.put(
        PUBLIC_PRICE_KIND,
        canonical_json(verified),
        block,
        PUBLIC_PRICE_POLICY,
        request=canonical_json(
            {"config_hash": sha256_hex(canonical_json(asdict(c))), "observed_at_ms": observed}
        ),
        raw_response=raw,
        interpretation={"execution_eligible": False},
    )
    positions = (
        None
        if position is None
        else collect_position_outcome(
            store,
            c,
            block,
            token_id=position.token_id,
            lower=position.lower,
            upper=position.upper,
            liquidity=position.liquidity,
            burned=False,
            sources=sources,
            sessions=sessions,
        )
    )
    pair = (sessions(sources[0]), sessions(sources[1]))
    validate_session_pair(*pair)
    if (pair[0][2], pair[1][2]) != sources:
        raise NavRefusal("public NAV source aliases differ")
    prototypes = [
        PublicNavCapture(wallets[i], position, positions[i] if positions else None, (), prices)
        for i in range(2)
    ]
    calls = prototypes[0]._requests(c, block)
    acquire_pair(pair, calls)
    proofs = [
        PublicNavCapture(
            wallets[i], position, positions[i] if positions else None, pair[i][1].exchanges, prices
        )
        for i in range(2)
    ]
    values = [p.reconstruct(store, c) for p in proofs]
    if values[0] != values[1] or successful_results(
        proofs[0].exchanges, calls
    ) != successful_results(proofs[1].exchanges, calls):
        raise NavRefusal("public NAV raw providers disagree")
    refs = tuple(
        store.put(
            PUBLIC_NAV_KIND,
            p.payload(store, c),
            block,
            p.wallet.source,
            request=wire_envelope(p.exchanges, response=False),
            raw_response=wire_envelope(p.exchanges, response=True),
            interpretation={"execution_eligible": False},
        )
        for p in proofs
    )
    for ref in refs:
        replay_public_nav(store, ref, c)
    return values[0], (refs[0], refs[1])
