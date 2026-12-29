"""Replay one retained rETH shadow session against independently decoded panel receipts.

Only an exact preissued level can satisfy the price test. A frozen curve evaluated
between two valid levels and a post-hoc reprice are separate diagnostic cohorts.
"""

import re
from abc import ABC, abstractmethod
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

from eth_hash.auto import keccak

from oasis_agent.fastpath.burn_competition import (
    RETH_TOKEN,
    TOKENS_BURNED_TOPIC0,
    BurnPanel,
    BurnRecord,
)
from oasis_agent.fastpath.cl_tick_bitmap import (
    ExactTickLiquidityDecode,
    ExactTickLiquidityPlan,
    build_bitmap_word_plan,
    build_exact_tick_liquidity_plan,
    decode_exact_tick_liquidity_with_profiles,
    extract_tick_bitmap_discovery,
)
from oasis_agent.fastpath.cl_tick_probe import (
    build_adjacent_tick_probe_plan,
    extract_anchor_ticks_from_pools,
)
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_RETH_VENUE,
)
from oasis_agent.fastpath.reth_direct_multitick import (
    DEFAULT_MAX_TICKS_PER_POOL,
    MAX_TICKS_PER_POOL,
    MIN_TICKS_PER_POOL,
    MULTITICK_BOUNDARY_STATUS,
    MULTITICK_LADDER_SCHEMA,
    MULTITICK_PLAN_SCHEMA,
    build_multitick_pool_ladder,
    evaluate_frozen_multitick_curve,
    multitick_ladder_plan,
)
from oasis_agent.fastpath.reth_direct_quotes import direct_quotes_for_size, valid_direct_swap_state
from oasis_agent.fastpath.reth_quote_ladder import (
    build_ladder,
    curve_quote,
    ladder_plan,
    parse_ladder_sizes,
)
from oasis_agent.fastpath.reth_recovery import SAFETY_V2
from oasis_agent.fastpath.reth_shadow_monitor import (
    BITMAP_REFRESH_REASON_BRACKET_EXIT,
    BITMAP_REFRESH_REASON_MINIPOOL_PARENT_TRIGGER,
    BITMAP_REFRESH_REASON_STALE_CACHE,
    MAX_BITMAP_EKUBO_STEPS,
    MAX_BITMAP_MAX_TICKS_PER_VENUE,
    MAX_BITMAP_WORDS_PER_VENUE,
    MIN_BITMAP_EKUBO_STEPS,
    MIN_BITMAP_MAX_TICKS_PER_VENUE,
    MIN_BITMAP_WORDS_PER_VENUE,
    SHADOW_REPORT_SCHEMA,
    BitmapTickCache,
    build_shadow_report,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts import run_reth_burn_live_shadow as shadow
from scripts.collect_reth_burn_panel import decode_tokens_burned_log
from scripts.reth_forward_headers import HeaderAudit
from scripts.reth_forward_receipts import ordered_forward_transactions
from scripts.reth_natural_receipts import (
    natural_filter,
    scan_managers,
    validate_block_receipt_ranges,
    validate_natural_receipt,
)
from scripts.reth_route_activity import RouteActivity
from scripts.reth_slot_poll import SLOT_MS

THRESHOLD_BPS = 5
SINGLE_TICK_PLAN_SCHEMA = "reth_direct_ladder_plan.v2"
POOL_IDS = (EKUBO_ETH_RETH_POOL_ID, *(pid for _, pid in shadow.UNIV4_POOLS))
_TRANSFER = "0x" + keccak(b"Transfer(address,address,uint256)").hex()
_ZERO = "0x" + "00" * 20
_MANAGER = "0x000000000004444c5dc75cb358380d2e3de08a90"
_MAX_DOCUMENT = 64 * 1024 * 1024


def _int(value: object, label: str, maximum: int = 2**64 - 1) -> int:
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError(f"invalid {label}")
    return value


def _utc_ms(text: str) -> int:
    if not isinstance(text, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", text
    ):
        raise ValueError("expected UTC shadow timestamp")
    return shadow._quote_time_ms(datetime.fromisoformat(text))


def _file(path: Path, limit: int) -> bytes:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise ValueError("missing, symlinked or oversized shadow evidence")
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError("oversized evidence")
    return data


def _decode_poll(raw: dict[str, Any], *, synchronous: bool) -> dict[str, Any]:
    """Decode the same ordered header identity for every retained latest-head poll."""
    header = shadow.decode_block_header(raw)
    if synchronous:
        ordered_forward_transactions(headers={header["block_number"]: raw}, logs=[])
    if not isinstance(raw.get("transactions"), list):
        raise ValueError("missing transaction positions")
    txs = tuple(shadow._hash32(tx, "header transaction") for tx in raw["transactions"])
    header["transactions"] = txs
    header["transactions_sha256"] = sha256_hex(canonical_json(txs))
    return header


def _publication_status(
    quoted_at_ms: object, bound_ms: object, child_timestamp: object
) -> str | None:
    """Require generation and its post-write bound to precede the child slot."""
    generated = _int(quoted_at_ms, "quote timestamp")
    published = _int(bound_ms, "publication bound")
    deadline = _int(child_timestamp, "child timestamp") * 1000
    if published < generated:
        raise ValueError("publication bound precedes quote generation")
    if generated >= deadline:
        return "late_quote"
    return "publication_unconfirmed" if published >= deadline else None


@dataclass(frozen=True)
class Frame:
    number: int
    block_hash: str
    parent_hash: str
    timestamp: int
    base_fee: int
    quoted_at_ms: int
    size: int
    pools: list[dict[str, Any]]
    quotes: dict[str, dict[str, Any]]
    ladder: dict[str, Any] | None
    state_id: int
    burns: dict[tuple[str, int], dict[str, Any]]
    report_hash: str
    header_digests: dict[str, str]
    state_digests: dict[str, str]
    header_id: int = 0
    tick_id: int = 0
    logs_id: int = 0
    cached_bitmap: bool = False
    transactions_sha256: str | None = None
    collateral_wei: int | None = None
    exchange_rate_wad: int | None = None
    published_by_ms: int | None = None
    minipool_withdrawals: tuple[tuple[str, int], ...] | None = None
    parent_minipool_prediction: dict[str, Any] | None = None

    @property
    def publication_bound_ms(self) -> int:
        """Standalone legacy replay has only the original generation clock."""
        return self.quoted_at_ms if self.published_by_ms is None else self.published_by_ms

    def publication_status(self, child_timestamp: int) -> str | None:
        return _publication_status(self.quoted_at_ms, self.publication_bound_ms, child_timestamp)

    def check_repeat(self, header: Mapping[str, Any]) -> None:
        if (
            header["block_number"] != self.number
            or header["block_hash"] != self.block_hash
            or header["timestamp"] != self.timestamp
            or header["parent_hash"] != self.parent_hash
            or header["base_fee_wei"] != self.base_fee
            or header["transactions_sha256"] != self.transactions_sha256
            or (
                self.minipool_withdrawals is not None
                and header.get("minipool_withdrawals") != self.minipool_withdrawals
            )
        ):
            raise ValueError("regressed or conflicting shadow poll")

    def check_slot_time(self, timestamp: int, *, same_height: bool = False) -> None:
        """A competing head may share a slot. A child must advance by whole slots."""
        elapsed_ms = (timestamp - self.timestamp) * 1000
        if elapsed_ms < (0 if same_height else SLOT_MS) or elapsed_ms % SLOT_MS:
            raise ValueError("inconsistent Ethereum slot timestamps")

    def depth_verified(
        self, pool_id: str, amount: int, eth_in_wei: str, single: Mapping[str, Any] | None = None
    ) -> bool:
        """A cached v4 bitmap can omit new positions even before its first known tick."""
        if not self.cached_bitmap or pool_id == EKUBO_ETH_RETH_POOL_ID:
            return True
        if single is None:
            single = next(
                q for q in direct_quotes_for_size(self.pools, amount) if q["pool_id"] == pool_id
            )
        return bool(single["status"] == "quoted" and single["eth_in_wei"] == eth_in_wei)

    def __post_init__(self) -> None:
        if self.header_id == 0:
            object.__setattr__(self, "header_id", self.state_id - 1)
        if self.tick_id == 0:
            object.__setattr__(self, "tick_id", self.state_id)
        if self.logs_id == 0:
            object.__setattr__(self, "logs_id", self.tick_id + 1)


@dataclass
class SynchronousReceipts:
    """Raw results from the same ordered RPC stream, before receipt validation."""

    headers: dict[int, dict[str, Any]] = field(default_factory=dict)
    logs: list[dict[str, Any]] = field(default_factory=list)
    receipts: dict[str, dict[str, Any]] = field(default_factory=dict)
    evidence_ids: dict[str, int] = field(default_factory=dict)
    natural_events: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    natural_log_ids: dict[int, int] = field(default_factory=dict)
    manager_counts: Counter[str] = field(default_factory=Counter)
    related_routes: RouteActivity = field(default_factory=RouteActivity)


class _CaptureReader(ABC):
    """Verify retained bytes and complete frames, without deciding quote acceptance."""

    head_conflict: dict[str, Any] | None = None

    @abstractmethod
    def _expected_frames(self, report: dict[str, Any]) -> int:
        """Validate the session terminator before any capture data can be consumed."""

    def _finish_polls(self, last: Frame, polls: int) -> int:
        return polls

    def __init__(
        self, path: Path, expected_plan_sha256: str | None, *, verify_headers: bool = False
    ) -> None:
        self.header_audit = HeaderAudit() if verify_headers else None
        self.root = path.parent
        if self.root.is_symlink() or (self.root / "rpc").is_symlink():
            raise ValueError("symlinked shadow directory")
        raw = _file(path, _MAX_DOCUMENT)
        report = shadow.strict_json_loads(raw)
        if not isinstance(report, dict) or report.get("schema") != SHADOW_REPORT_SCHEMA:
            raise ValueError("invalid shadow schema")
        if (
            report.get("execution_eligible") is not False
            or report.get("release_permitted") is not False
            or _int(report.get("chain_id"), "chain") != 1
            or build_shadow_report(report) != report
        ):
            raise ValueError("unsealed, incomplete or unsafe shadow session")
        self.report = report
        self.file_hash = sha256_hex(raw)
        self.source_hash = sha256_hex(shadow.validate_rpc_url(report["source"]).encode())
        self.entries = report["evidence"]
        self.config = report["config"]
        if (
            not isinstance(self.entries, list)
            or not isinstance(self.config, dict)
            or self.config.get("capture_direct_quotes") is not True
            or self.config.get("pricing_mode") != "block"
            or self.config.get("v4_orientation") != "eth_reth"
            or type(self.config.get("read_adjacent_ticks")) is not bool
            or _int(report["requests_used"], "request count") != len(self.entries)
            or len(self.entries) > _int(report["request_cap"], "request cap", 1_000_000)
            or report["request_cap"] != _int(self.config["max_requests"], "max requests")
        ):
            raise ValueError("shadow evidence or capture configuration mismatch")
        self.expected_frames = self._expected_frames(report)
        self.requires_journal = report.get("safety", {}).get("schema") == SAFETY_V2
        self.index = 0
        self.multitick = False
        self.max_ticks_per_pool = 0
        self.bitmap_refresh_blocks = _int(
            self.config.get("bitmap_refresh_blocks"), "bitmap interval"
        )
        self.plan = self._plan(expected_plan_sha256)
        self.plan_pinned = expected_plan_sha256 is not None
        self.capture_parent_minipool_quotes = self.config.get(
            "capture_parent_minipool_quotes", False
        )
        if type(self.capture_parent_minipool_quotes) is not bool or (
            self.capture_parent_minipool_quotes and self.plan is None
        ):
            raise ValueError("invalid parent minipool quote capture mode")
        self.revalidate_bitmap_on_minipool_block = self.config.get(
            "revalidate_bitmap_on_minipool_block", False
        )
        if type(self.revalidate_bitmap_on_minipool_block) is not bool or (
            self.revalidate_bitmap_on_minipool_block
            and (not self.capture_parent_minipool_quotes or self.bitmap_refresh_blocks <= 0)
        ):
            raise ValueError("invalid minipool bitmap revalidation configuration")
        self.natural = self.config.get("capture_natural_swaps", False)
        if type(self.natural) is not bool or (
            self.natural
            and (not self.multitick or self.config.get("capture_burn_receipts") is not True)
        ):
            raise ValueError("invalid natural swap capture mode")
        if self.multitick:
            if not (self.config["read_adjacent_ticks"] or self.bitmap_refresh_blocks > 0):
                raise ValueError("multitick shadow capture requires tick discovery")
            if self.bitmap_refresh_blocks > 0:
                words = _int(
                    self.config.get("bitmap_words_per_venue"),
                    "bitmap words",
                    MAX_BITMAP_WORDS_PER_VENUE,
                )
                max_bm_ticks = _int(
                    self.config.get("bitmap_max_ticks_per_venue"),
                    "bitmap max ticks",
                    MAX_BITMAP_MAX_TICKS_PER_VENUE,
                )
                ekubo_steps = _int(
                    self.config.get("bitmap_ekubo_steps"),
                    "bitmap ekubo steps",
                    MAX_BITMAP_EKUBO_STEPS,
                )
                if (
                    words < MIN_BITMAP_WORDS_PER_VENUE
                    or max_bm_ticks < MIN_BITMAP_MAX_TICKS_PER_VENUE
                    or ekubo_steps < MIN_BITMAP_EKUBO_STEPS
                ):
                    raise ValueError("invalid bitmap discovery configuration")
                self.bitmap_words_per_venue = words
                self.bitmap_max_ticks_per_venue = max_bm_ticks
                self.bitmap_ekubo_steps = ekubo_steps
            else:
                self.bitmap_words_per_venue = 0
                self.bitmap_max_ticks_per_venue = 0
                self.bitmap_ekubo_steps = 0
        else:
            if self.bitmap_refresh_blocks != 0:
                raise ValueError("shadow evidence or capture configuration mismatch")
            if (
                "direct_quote_mode" in self.config
                or "direct_quote_max_ticks_per_pool" in self.config
            ):
                raise ValueError("unexpected multitick config fields for single-tick capture")
            self.bitmap_words_per_venue = 0
            self.bitmap_max_ticks_per_venue = 0
            self.bitmap_ekubo_steps = 0

    def _plan(self, expected: str | None) -> dict[str, Any] | None:
        manifest = self.root / shadow.DIRECT_PLAN_NAME
        frames = self.root / shadow.DIRECT_QUOTES_DIR
        if "direct_quote_plan" not in self.config:
            if expected is not None or any(
                p.is_symlink() or p.exists() for p in (manifest, frames)
            ):
                raise ValueError("missing direct quote plan")
            return None
        raw = self.config["direct_quote_plan"]
        if (
            not isinstance(raw, dict)
            or not isinstance(raw.get("sizes_wei"), list)
            or not 2 <= len(raw["sizes_wei"]) <= 32
            or not all(isinstance(q, str) and len(q) <= 39 for q in raw["sizes_wei"])
            or frames.is_symlink()
            or not frames.is_dir()
        ):
            raise ValueError("invalid direct quote plan or frame directory")
        sizes = parse_ladder_sizes(",".join(raw["sizes_wei"]))
        schema = raw.get("schema")
        if schema == SINGLE_TICK_PLAN_SCHEMA:
            plan = ladder_plan(self.probe, sizes)
            self.multitick = False
        elif schema == MULTITICK_PLAN_SCHEMA:
            max_ticks = _int(
                raw.get("max_ticks_per_pool"), "max_ticks_per_pool", MAX_TICKS_PER_POOL
            )
            if max_ticks < MIN_TICKS_PER_POOL:
                raise ValueError("invalid multitick max_ticks_per_pool")
            if (
                self.config.get("direct_quote_mode") != shadow.DIRECT_QUOTE_MODE_MULTITICK
                or _int(
                    self.config.get("direct_quote_max_ticks_per_pool"),
                    "direct_quote_max_ticks_per_pool",
                    MAX_TICKS_PER_POOL,
                )
                != max_ticks
            ):
                raise ValueError("multitick plan disagrees with shadow config")
            plan = multitick_ladder_plan(self.probe, sizes, max_ticks_per_pool=max_ticks)
            self.multitick = True
            self.max_ticks_per_pool = max_ticks
        else:
            raise ValueError("unsupported direct quote plan schema")
        if (
            canonical_json(plan) != canonical_json(raw)
            or _file(manifest, 16_384) != canonical_json(plan)
            or (expected is not None and plan["plan_sha256"] != expected)
        ):
            raise ValueError("direct quote plan mismatch")
        return plan

    @property
    def probe(self) -> int:
        value = self.config["probe_size_reth_wei"]
        if not isinstance(value, str) or not re.fullmatch("[1-9][0-9]{0,38}", value):
            raise ValueError("invalid fixed output size")
        return _int(int(value), "fixed output", 2**127 - 1)

    def _take_guarded_multicall(
        self,
        subcalls: Sequence[tuple[str, bool, bytes]],
        block_number: int,
        block_hash: str,
    ) -> list[tuple[bool, bytes]]:
        guarded = [(shadow.MULTICALL3, False, shadow.SEL_GET_BLOCK_NUMBER), *subcalls]
        encoded = self.take(
            "eth_call",
            [
                {"to": shadow.MULTICALL3, "data": shadow.encode_aggregate3(guarded)},
                {"blockHash": block_hash, "requireCanonical": True},
            ],
        )
        decoded = shadow.decode_aggregate3_raw(encoded, len(guarded))
        ok_block, raw_block = decoded[0]
        if not ok_block or shadow._word_uint(raw_block, "getBlockNumber") != block_number:
            raise ValueError("guarded multicall block number mismatch")
        return decoded[1:]

    def _ladder(
        self,
        capture: dict[str, Any],
        pools: list[dict[str, Any]],
        number: int,
        block_hash: str,
        *,
        initialized_ticks_by_pool: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    ) -> dict[str, Any] | None:
        if self.plan is None:
            if "ladder" in capture or any(
                key in capture
                for key in ("direct_quote_mode", "tick_evidence_id", "initialized_ticks_by_pool")
            ):
                raise ValueError("unexpected quote ladder without a plan")
            return None
        # These independent files are written before the collector reads the block's logs.
        # They are local integrity evidence, not a trusted timestamp or external witness.
        frame = self.root / shadow.DIRECT_QUOTES_DIR / f"{self.index:03d}.json"
        committed = {
            "block_number": number,
            "block_hash": block_hash,
            "capture": {k: v for k, v in capture.items() if k != "logs_evidence_id"},
        }
        frame_limit = 512 * 1024 if self.multitick else 256 * 1024
        if _file(frame, frame_limit) != canonical_json(committed):
            raise ValueError("quote frame commitment mismatch")
        if self.multitick:
            if initialized_ticks_by_pool is None:
                raise ValueError("missing reconstructed ticks for multitick ladder")
            if capture.get("direct_quote_mode") != shadow.DIRECT_QUOTE_MODE_MULTITICK:
                raise ValueError("missing multitick direct_quote_mode")
            expected_ticks = shadow.serialize_direct_ticks_by_pool(initialized_ticks_by_pool)
            if canonical_json(capture.get("initialized_ticks_by_pool")) != canonical_json(
                expected_ticks
            ):
                raise ValueError("capture initialized_ticks_by_pool disagrees with raw RPC bytes")
            expected = build_multitick_pool_ladder(pools, initialized_ticks_by_pool, self.plan)
        else:
            if any(
                key in capture
                for key in ("direct_quote_mode", "tick_evidence_id", "initialized_ticks_by_pool")
            ):
                raise ValueError("unexpected multitick capture fields in single-tick session")
            expected = build_ladder(pools, self.plan)
        if canonical_json(capture.get("ladder")) != canonical_json(expected):
            raise ValueError("quote ladder disagrees with plan or raw pool state")
        return expected

    def _parent_minipool_prediction(
        self,
        capture: Mapping[str, Any],
        pools: Sequence[Mapping[str, Any]],
        withdrawals: Sequence[tuple[str, int]],
        state: Mapping[str, Any],
        *,
        initialized_ticks_by_pool: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    ) -> dict[str, Any] | None:
        if not self.capture_parent_minipool_quotes:
            if "parent_minipool_prediction" in capture:
                raise ValueError(
                    "unexpected parent_minipool_prediction without capture_parent_minipool_quotes"
                )
            return None
        recorded = capture.get("parent_minipool_prediction")
        if not isinstance(recorded, dict):
            raise ValueError("missing parent_minipool_prediction in capture")
        digest = recorded.get("prediction_sha256")
        if type(digest) is not str or re.fullmatch("[0-9a-f]{64}", digest) is None:
            raise ValueError("invalid parent_minipool_prediction sha256")
        body = {k: v for k, v in recorded.items() if k != "prediction_sha256"}
        if sha256_hex(canonical_json(body)) != digest:
            raise ValueError("tampered parent_minipool_prediction sha256")
        direct_quote_mode = (
            shadow.DIRECT_QUOTE_MODE_MULTITICK
            if self.multitick
            else shadow.DIRECT_QUOTE_MODE_SINGLE_TICK
        )
        expected = shadow.build_parent_minipool_prediction(
            pools=pools,
            withdrawals=withdrawals,
            verified_minipools=state["verified_minipools"],
            parent_collateral_wei=state["reth_total_collateral_wei"],
            parent_exchange_rate_wad=state["exchange_rate_wad"],
            direct_quote_mode=direct_quote_mode,
            initialized_ticks_by_pool=initialized_ticks_by_pool if self.multitick else None,
            max_ticks_per_pool=(
                self.max_ticks_per_pool if self.multitick else DEFAULT_MAX_TICKS_PER_POOL
            ),
        )
        if canonical_json(recorded) != canonical_json(expected):
            raise ValueError("parent_minipool_prediction disagrees with raw RPC bytes")
        return expected

    def _exchange(self, method: str, params: list[Any], status: int) -> bytes:
        if self.index >= len(self.entries):
            raise ValueError("truncated shadow evidence")
        entry = self.entries[self.index]
        self.index += 1
        if (
            not isinstance(entry, dict)
            or _int(entry["id"], "evidence id") != self.index
            or entry["method"] != method
            or _int(entry["status_code"], "HTTP status") != status
        ):
            raise ValueError("unexpected shadow evidence order or status")
        raw = []
        for kind in ("request", "response"):
            relative = f"rpc/{self.index:03d}-{method}.{kind}"
            if entry[f"{kind}_path"] != relative:
                raise ValueError("invalid shadow evidence path")
            data = _file(self.root / relative, shadow.MAX_RESPONSE_BYTES)
            if sha256_hex(data) != entry[f"{kind}_sha256"]:
                raise ValueError("shadow evidence digest mismatch")
            raw.append(data)
        expected = {"jsonrpc": "2.0", "id": self.index, "method": method, "params": params}
        if raw[0] != canonical_json(expected):
            raise ValueError(f"unexpected retained {method} request")
        return raw[1]

    def _take_result(self, method: str, params: list[Any]) -> Any:
        """Verify one retained JSON-RPC exchange before assigning it to a header stream."""
        result = shadow.strict_json_loads(self._exchange(method, params, 200))
        if (
            not isinstance(result, dict)
            or result.get("jsonrpc") != "2.0"
            or _int(result.get("id"), "response id") != self.index
            or "error" in result
            or "result" not in result
        ):
            raise ValueError("invalid retained shadow response")
        return result["result"]

    def take(self, method: str, params: list[Any]) -> Any:
        value = self._take_result(method, params)
        if self.header_audit is not None:
            if method == "eth_getBlockByNumber":
                self.header_audit.header(value)
            elif method == "eth_getLogs":
                self.header_audit.logs(value)
            elif method == "eth_getTransactionReceipt":
                if not isinstance(value, dict):
                    raise ValueError("missing receipt for header verification")
                self.header_audit.logs(value.get("logs"))
        return value

    def digest_pair(self, ident: int) -> dict[str, str]:
        return {key: self.entries[ident - 1][key] for key in ("request_sha256", "response_sha256")}

    def _take_natural(
        self, number: int, block_hash: str, burns: Mapping[str, None], raw: SynchronousReceipts
    ) -> None:
        """Replay the two queries in capture order, keeping non-burn receipts out of the panel."""
        header = raw.headers[number]
        logs = self.take("eth_getLogs", [natural_filter(block_hash)])
        logs_id = raw.natural_log_ids[number] = self.index
        events: list[dict[str, Any]] = []
        raw.natural_events[number] = events
        block_receipts = {tx: raw.receipts[tx] for tx in burns}
        transactions, counts = scan_managers(header, logs, burn_receipts=block_receipts)
        if "slot_poll" in self.config:
            raw.related_routes.observe(header, logs)
        raw.manager_counts.update(counts)
        for tx in transactions:
            reused = tx in burns
            if reused:
                receipt, ident = raw.receipts[tx], raw.evidence_ids[tx]
            else:
                receipt = self.take("eth_getTransactionReceipt", [tx])
                ident = self.index
            rows = validate_natural_receipt(header, logs, tx, receipt)
            if not rows or any(row["burn_in_receipt"] is not reused for row in rows):
                raise ValueError("swap receipt disagrees with burn query")
            block_receipts[tx] = receipt
            events.extend(
                {
                    **row,
                    "shadow_report_sha256": self.report["report_sha256"],
                    "manager_logs_evidence_id": logs_id,
                    "manager_logs": self.digest_pair(logs_id),
                    "receipt_reused": reused,
                    "receipt_evidence_id": ident,
                    "receipt_request_sha256": self.digest_pair(ident)["request_sha256"],
                    "receipt_response_sha256": self.digest_pair(ident)["response_sha256"],
                }
                for row in rows
            )
        validate_block_receipt_ranges(block_receipts)
        if len(events) != counts["target_swaps"]:
            raise ValueError("missing receipt for a target swap")

    def frames(
        self,
        panel_headers: Mapping[int, Mapping[str, Any]],
        *,
        synchronous: SynchronousReceipts | None = None,
        preceding: Frame | None = None,
    ) -> Iterator[Frame]:
        if self.config.get("capture_burn_receipts", False) is not (synchronous is not None):
            raise ValueError("receipt capture mode mismatch, use the matching offline replay")
        if synchronous is not None and (not self.plan_pinned or self.plan is None):
            raise ValueError("synchronous receipts require a pinned quote ladder")
        if self.take("eth_chainId", []) != "0x1":
            raise ValueError("shadow chain mismatch")
        blocks = self.report["blocks"]
        if not isinstance(blocks, list) or not blocks or len(blocks) != self.expected_frames:
            raise ValueError("incomplete shadow blocks")
        size = self.probe
        frame_names: set[str] = set()
        start = _utc_ms(self.report["started_at"])
        end = _utc_ms(self.report["retrieved_at"]) + 999
        anchors: dict[str, int] = {}
        bitmap_cache = BitmapTickCache()
        last_ekubo_tick: int | None = None
        prior: Frame | None = None
        polls = 0
        seen_hashes: set[str] = set()
        seen_txs: set[str] = set()
        for block_idx, block in enumerate(blocks):
            if not isinstance(block, dict) or not isinstance(
                block.get("direct_quote_capture"), dict
            ):
                raise ValueError("missing direct capture")
            capture = block["direct_quote_capture"]
            # A resumed monitor can repoll the last verified head before the next
            # one arrives. Keep these RPCs in the current window's evidence count.
            poll_reference = prior if prior is not None else preceding
            repeated = False
            while True:
                raw = self.take("eth_getBlockByNumber", ["latest", False])
                polls += 1
                header = _decode_poll(raw, synchronous=synchronous is not None)
                if self.capture_parent_minipool_quotes:
                    header["minipool_withdrawals"] = shadow.extract_block_withdrawals(raw)
                number, block_hash = header["block_number"], header["block_hash"]
                if poll_reference is None or number > poll_reference.number:
                    break
                poll_reference.check_repeat(header)
                repeated = True
            txs = header["transactions"]
            if (
                "slot_poll" in self.config
                and poll_reference is not None
                and number == poll_reference.number + 1
            ):
                poll_reference.check_slot_time(header["timestamp"])
            if prior is None and preceding is not None and repeated:
                if number != preceding.number + 1:
                    raise ValueError("nonconsecutive first head after repeated shadow poll")
                prior = preceding
            if (
                block_hash in seen_hashes
                or header["parent_hash"] == block_hash
                or (
                    prior
                    and (
                        header["timestamp"] <= prior.timestamp
                        or (
                            number == prior.number + 1 and header["parent_hash"] != prior.block_hash
                        )
                    )
                )
                or _int(block["block_number"], "block number") != number
                or _int(block["pricing_block_number"], "pricing block") != number
                or block["block_hash"] != block_hash
                or _int(block["timestamp"], "block timestamp") != header["timestamp"]
                or block["base_fee_wei"] != str(header["base_fee_wei"])
            ):
                raise ValueError("inconsistent shadow header or parent")
            if len(set(txs)) != len(txs) or not seen_txs.isdisjoint(txs):
                raise ValueError("duplicate shadow transaction")
            seen_txs.update(txs)
            seen_hashes.add(block_hash)
            retained = panel_headers.get(number)
            if retained is not None and any(
                key in retained and canonical_json(retained[key]) != canonical_json(raw.get(key))
                for key in (
                    "number",
                    "hash",
                    "timestamp",
                    "parentHash",
                    "baseFeePerGas",
                    "transactions",
                    *(("withdrawals",) if self.capture_parent_minipool_quotes else ()),
                )
            ):
                raise ValueError("panel and shadow header conflict")
            header_id = self.index
            minipool_withdrawals: tuple[tuple[str, int], ...] = (
                header["minipool_withdrawals"] if self.capture_parent_minipool_quotes else ()
            )
            scheduled_bitmap_reason: str | None = (
                bitmap_cache.scheduled_refresh_reason(block_idx, self.bitmap_refresh_blocks)
                if self.bitmap_refresh_blocks > 0
                else None
            )
            plan = None
            piggyback_exact_plan: ExactTickLiquidityPlan | None = None
            if self.bitmap_refresh_blocks > 0:
                if scheduled_bitmap_reason is None and bitmap_cache.populated:
                    piggyback_exact_plan = bitmap_cache.build_piggyback_plan(
                        ekubo_tick=last_ekubo_tick,
                        ekubo_steps=self.bitmap_ekubo_steps,
                    )
            elif self.config["read_adjacent_ticks"]:
                plan = build_adjacent_tick_probe_plan(
                    anchors or None,
                    steps_per_venue=_int(self.config["adjacent_tick_steps"], "steps"),
                    v4_orientation="eth_reth",
                )
            subcalls = shadow.build_block_subcalls(
                tick_probe_plan=plan,
                exact_tick_plan=piggyback_exact_plan,
                minipool_withdrawals=minipool_withdrawals,
            )
            encoded = self.take(
                "eth_call",
                [
                    {"to": shadow.MULTICALL3, "data": shadow.encode_aggregate3(subcalls)},
                    {"blockHash": block_hash, "requireCanonical": True},
                ],
            )
            state_id = self.index
            decoded_subcalls = shadow.decode_aggregate3_raw(encoded, len(subcalls))
            state = shadow.parse_multicall_state(
                number,
                decoded_subcalls,
                tick_probe_plan=plan,
                exact_tick_plan=piggyback_exact_plan,
                probe_size_reth_wei=size,
                minipool_withdrawals=minipool_withdrawals,
            )
            pools = state["pools"]
            if self.requires_journal and any(
                block.get(key) != str(state[key])
                for key in ("reth_total_collateral_wei", "exchange_rate_wad")
            ):
                raise ValueError("shadow collateral or exchange rate disagrees with raw state")
            if canonical_json(block["pools"]) != canonical_json(
                [shadow._pool_json(pool) for pool in pools]
            ):
                raise ValueError("shadow pools disagree with retained Multicall3 response")
            anchors.update(extract_anchor_ticks_from_pools(pools))

            rebuilt_ticks_by_pool: dict[str, tuple[dict[str, Any], ...]] | None = None
            cached_bitmap = False
            if self.bitmap_refresh_blocks > 0:
                live_pools = {pool["venue"]: pool for pool in pools}
                ekubo_pool = live_pools.get(EKUBO_ETH_RETH_VENUE)
                live_ekubo_tick: int | None = (
                    ekubo_pool["tick"]
                    if ekubo_pool is not None
                    and ekubo_pool.get("usable") is True
                    and type(ekubo_pool.get("tick")) is int
                    else None
                )
                refresh_reason = scheduled_bitmap_reason
                piggyback_decode: ExactTickLiquidityDecode | None = state["exact_tick_decode"]
                if refresh_reason is None:
                    if bitmap_cache.bracket_exits(live_pools):
                        refresh_reason = BITMAP_REFRESH_REASON_BRACKET_EXIT
                    elif (
                        piggyback_decode is None
                        or bitmap_cache.stale_venues(piggyback_decode)
                        or (
                            live_ekubo_tick is not None
                            and EKUBO_ETH_RETH_VENUE not in piggyback_decode.depth_profiles
                        )
                    ):
                        refresh_reason = BITMAP_REFRESH_REASON_STALE_CACHE
                    elif self.revalidate_bitmap_on_minipool_block and state["verified_minipools"]:
                        refresh_reason = BITMAP_REFRESH_REASON_MINIPOOL_PARENT_TRIGGER
                if refresh_reason is not None:
                    bitmap_plan = build_bitmap_word_plan(
                        live_pools,
                        words_per_venue=self.bitmap_words_per_venue,
                    )
                    if bitmap_plan.subcalls:
                        pass2_results = self._take_guarded_multicall(
                            bitmap_plan.subcalls, number, block_hash
                        )
                        discovery = extract_tick_bitmap_discovery(
                            bitmap_plan,
                            pass2_results,
                            max_ticks_per_venue=self.bitmap_max_ticks_per_venue,
                        )
                    else:
                        discovery = {}
                    brackets, discovered_ticks = bitmap_cache.select_refresh_ticks(discovery)
                    exact_plan = build_exact_tick_liquidity_plan(
                        discovered_ticks,
                        ekubo_tick=live_ekubo_tick,
                        ekubo_steps=self.bitmap_ekubo_steps,
                        anchor_ticks_by_venue={v: d.active_tick for v, d in discovery.items()},
                    )
                    pass3_results = (
                        self._take_guarded_multicall(exact_plan.subcalls, number, block_hash)
                        if exact_plan.subcalls
                        else []
                    )
                    final_exact_decode = decode_exact_tick_liquidity_with_profiles(
                        exact_plan, pass3_results, live_pools=live_pools
                    )
                    bitmap_cache.apply_refresh(
                        number,
                        discovery=discovery,
                        brackets=brackets,
                        decoded=final_exact_decode,
                    )
                else:
                    if piggyback_decode is None:
                        raise ValueError("missing piggybacked bitmap tick decode")
                    bitmap_cache.observe_cache_hit(piggyback_decode)
                    cached_bitmap = True
                    final_exact_decode = piggyback_decode
                if live_ekubo_tick is not None:
                    last_ekubo_tick = live_ekubo_tick
                rebuilt_ticks_by_pool = shadow.extract_direct_ticks_from_exact_decode(
                    final_exact_decode,
                    max_ticks_per_pool=self.max_ticks_per_pool,
                )
            elif self.multitick:
                if plan is None:
                    raise ValueError("missing adjacent tick probe plan for multitick replay")
                minipool_tail = 2 * len(minipool_withdrawals)
                tick_start = len(decoded_subcalls) - minipool_tail - len(plan.subcalls)
                rebuilt_ticks_by_pool = shadow.extract_direct_ticks_from_probe(
                    plan,
                    decoded_subcalls[tick_start : tick_start + len(plan.subcalls)],
                    pools,
                    max_ticks_per_pool=self.max_ticks_per_pool,
                )

            tick_id = self.index
            if (
                _int(capture.get("header_evidence_id"), "header") != header_id
                or _int(capture.get("state_evidence_id"), "state") != state_id
            ):
                raise ValueError("capture evidence id mismatch")
            if self.multitick and _int(capture.get("tick_evidence_id"), "tick") != tick_id:
                raise ValueError("capture evidence id mismatch")

            quotes = direct_quotes_for_size(pools, size)
            if canonical_json(capture["quotes"]) != canonical_json(quotes):
                raise ValueError("direct quotes disagree with raw pool state")
            ladder = self._ladder(
                capture,
                pools,
                number,
                block_hash,
                initialized_ticks_by_pool=rebuilt_ticks_by_pool,
            )
            parent_prediction = self._parent_minipool_prediction(
                capture,
                pools,
                minipool_withdrawals,
                state,
                initialized_ticks_by_pool=rebuilt_ticks_by_pool,
            )
            if ladder is not None:
                frame_names.add(f"{tick_id:03d}.json")
            instant = _int(capture["quoted_at_ms"], "quote timestamp")
            if (
                not start <= instant <= end
                or instant < header["timestamp"] * 1000
                or (prior and instant <= prior.quoted_at_ms)
            ):
                raise ValueError("inconsistent shadow quote clock")
            block_filter = (
                {"blockHash": block_hash}
                if synchronous is not None
                else {"fromBlock": hex(number), "toBlock": hex(number)}
            )
            logs = self.take(
                "eth_getLogs",
                [
                    {
                        "address": RETH_TOKEN,
                        "topics": [TOKENS_BURNED_TOPIC0],
                        **block_filter,
                    }
                ],
            )
            logs_id = self.index
            if _int(capture.get("logs_evidence_id"), "logs") != logs_id:
                raise ValueError("capture evidence id mismatch")
            if not isinstance(logs, list):
                raise ValueError("missing burn logs or transaction positions")
            burns = {}
            indices = set()
            for log in logs:
                b = decode_tokens_burned_log(log)
                if (
                    b["block_number"] != number
                    or b["block_hash"] != block_hash
                    or b["time"] != header["timestamp"]
                    or b["log_index"] in indices
                    or b["tx_index"] >= len(txs)
                    or txs[b["tx_index"]] != b["tx_hash"]
                ):
                    raise ValueError("shadow event conflicts with its header")
                indices.add(b["log_index"])
                burns[b["tx_hash"], b["log_index"]] = b
            if synchronous is not None:
                synchronous.headers[number] = raw
                synchronous.logs.extend(
                    sorted(logs, key=lambda log: shadow._qty(log["logIndex"], "log index"))
                )
                tx_order = dict.fromkeys(tx for tx, _ in sorted(burns, key=lambda k: k[1]))
                for tx in tx_order:
                    receipt = self.take("eth_getTransactionReceipt", [tx])
                    if not isinstance(receipt, dict) or tx in synchronous.receipts:
                        raise ValueError("missing or repeated synchronous receipt")
                    synchronous.receipts[tx] = receipt
                    synchronous.evidence_ids[tx] = self.index
                if self.natural:
                    self._take_natural(number, block_hash, tx_order, synchronous)
            prior = Frame(
                number,
                block_hash,
                header["parent_hash"],
                header["timestamp"],
                header["base_fee_wei"],
                instant,
                size,
                pools,
                {q["pool_id"]: q for q in quotes},
                ladder,
                state_id,
                burns,
                self.report["report_sha256"],
                self.digest_pair(header_id),
                self.digest_pair(state_id),
                header_id=header_id,
                tick_id=tick_id,
                logs_id=logs_id,
                cached_bitmap=cached_bitmap,
                transactions_sha256=header["transactions_sha256"],
                collateral_wei=state["reth_total_collateral_wei"],
                exchange_rate_wad=state["exchange_rate_wad"],
                minipool_withdrawals=(
                    minipool_withdrawals if self.capture_parent_minipool_quotes else None
                ),
                parent_minipool_prediction=parent_prediction,
            )
            yield prior
        if self.plan is not None:
            for path in (self.root / shadow.DIRECT_QUOTES_DIR).iterdir():
                if path.name not in frame_names:
                    raise ValueError("unaccounted quote frame")
        if prior is None:
            raise ValueError("missing last complete frame")
        polls = self._finish_polls(prior, polls)
        if self.index != len(self.entries) or _int(self.report["polls_made"], "polls") != polls:
            raise ValueError("unaccounted shadow calls")


class _Evidence(_CaptureReader):
    """Only an entirely successful, full-length session can reach the quote gates."""

    def _expected_frames(self, report: dict[str, Any]) -> int:
        if (
            report.get("fault", True) is not None
            or report.get("stop_reason") != "max_blocks_reached"
        ):
            raise ValueError("unsealed, incomplete or unsafe shadow session")
        return _int(report["config"]["max_blocks"], "block count", 10_000)


def _verify_burn_set(frame: Frame, burns: Sequence[BurnRecord]) -> None:
    if len(frame.burns) != len(burns):
        raise ValueError("shadow and panel burn sets differ")
    for b in burns:
        raw = frame.burns.get((b.tx_hash, b.log_index))
        if not raw or (
            raw["tx_index"],
            raw["burner"],
            raw["reth_wei"],
            raw["eth_wei"],
            frame.base_fee,
        ) != (b.tx_index, b.burner, b.reth_wei, b.eth_wei, b.base_fee_wei):
            raise ValueError("shadow and panel burn identity or fee conflict")


def _direct_transfer(
    raw: Mapping[str, Any],
    b: BurnRecord,
    swap: Mapping[str, Any],
    venue: str,
) -> bool:
    # A same-amount swap elsewhere in a receipt cannot fund this burn.
    if swap["sender"] != b.burner or b.burner == _ZERO:
        return False
    pool = EKUBO_CORE if venue == "ekubo" else _MANAGER
    moves = []
    positions = []
    for log in raw["logs"]:
        topics = [s.lower() for s in log["topics"]]
        if log["address"].lower() != RETH_TOKEN or not topics or topics[0] != _TRANSFER:
            continue
        if (
            len(topics) != 3
            or any(not t.startswith("0x" + "0" * 24) for t in topics[1:])
            or len(log["data"]) != 66
            or log.get("removed") is not False
        ):
            return False
        moves.append(("0x" + topics[1][26:], "0x" + topics[2][26:], int(log["data"], 16)))
        positions.append(int(log["logIndex"], 16))
    return (
        moves == [(pool, b.burner, b.reth_wei), (b.burner, _ZERO, b.reth_wei)]
        and swap["log_index"] < positions[0] < positions[1] < b.log_index
    )


def _fill_reason(
    fill: Mapping[str, Any], raw: Mapping[str, Any], b: BurnRecord, frame: Frame
) -> str | None:
    if fill["block_hash"] != frame.block_hash:
        raise ValueError("receipt and shadow block hash mismatch")
    if fill["tx_burn_count"] != 1:
        return "multiple_burns"
    venue = fill["fill_venue"]
    if venue not in ("univ4", "ekubo") or fill["fill_match"] != "exact":
        return "not_exact_direct_swap"
    if fill["fill_pool_id_or_address"] not in POOL_IDS:
        return "foreign_pool"
    (swap,) = fill[venue + "_swaps"]
    data = bytes.fromhex(raw["logs"][swap["receipt_log_position"]]["data"][2:])
    if not valid_direct_swap_state(fill["fill_pool_id_or_address"], swap, data):
        return "invalid_swap_state"
    first_log = int(raw["logs"][0]["logIndex"], 16)
    if (
        int(raw["status"], 16) != 1
        or int(raw["gasUsed"], 16) <= 0
        or int(fill["eth_paid_wei"]) <= 0
        or int(fill["reth_bought_wei"]) != b.reth_wei
        or any(
            log.get("removed") is not False or int(log["logIndex"], 16) != first_log + i
            for i, log in enumerate(raw["logs"])
        )
    ):
        return "unverified_receipt"
    event = next(log for log in raw["logs"] if int(log["logIndex"], 16) == b.log_index)
    if decode_tokens_burned_log(event) != frame.burns[b.tx_hash, b.log_index]:
        raise ValueError("receipt and shadow burn logs disagree")
    if not _direct_transfer(raw, b, swap, venue):
        return "unverified_reth_flow"
    return None


def _ratio(value: Fraction) -> dict[str, str]:
    return {"numerator": str(value.numerator), "denominator": str(value.denominator)}


def summarize_errors(errors: Sequence[Fraction]) -> dict[str, Any]:
    """Use the exact average of the middle pair. Round up only for the integer display."""
    ordered = sorted(errors)
    n = len(ordered)
    middle = (ordered[(n - 1) // 2] + ordered[n // 2]) / 2 if n else None
    return {
        "matched_quotes": n,
        "median_absolute_error_bps": None
        if middle is None
        else -(-middle.numerator // middle.denominator),
        "median_exact_bps": None if middle is None else _ratio(middle),
        "within_threshold": None if middle is None else middle <= THRESHOLD_BPS,
    }


def _multitick_curve_quote(
    ladder: Mapping[str, Any], pool_id: str, reth_out_wei: int
) -> dict[str, Any]:
    """Evaluate an off-rung fill strictly inside ``(lower_reth_wei, upper_bound]``."""
    levels = ladder["levels"]
    sizes = [int(level["reth_out_wei"]) for level in levels]
    right = bisect_left(sizes, reth_out_wei)
    base: dict[str, Any] = {
        "status": "outside_ladder",
        "eth_in_wei": None,
        "lower_reth_wei": None,
        "upper_reth_wei": None,
        "upper_kind": None,
    }
    if not 0 < right < len(sizes):
        return base
    pool_rows = [next(q for q in level["quotes"] if q["pool_id"] == pool_id) for level in levels]
    quoted_count = 0
    for pos, item in enumerate(pool_rows):
        if item["status"] == "quoted":
            if pos != quoted_count:
                raise ValueError("quoted multitick levels must form a contiguous prefix")
            quoted_count += 1
    lo = sizes[right - 1]
    curve = ladder["curves"][pool_id]
    if curve is None or right > quoted_count:
        return {
            **base,
            "status": MULTITICK_BOUNDARY_STATUS,
            "lower_reth_wei": str(lo),
            "upper_reth_wei": str(sizes[right]),
        }
    if right == quoted_count:
        depth_limit = curve.get("multi_tick_depth_limit")
        if depth_limit is None or any(
            item["status"] != MULTITICK_BOUNDARY_STATUS for item in pool_rows[right:]
        ):
            return {
                **base,
                "status": MULTITICK_BOUNDARY_STATUS,
                "lower_reth_wei": str(lo),
                "upper_reth_wei": str(sizes[right]),
            }
        limit = int(depth_limit["reth_out_wei"])
        if not lo < limit < sizes[right]:
            raise ValueError("inconsistent multi_tick_depth_limit bracket")
        if reth_out_wei > limit:
            return {
                **base,
                "status": MULTITICK_BOUNDARY_STATUS,
                "lower_reth_wei": str(lo),
                "upper_reth_wei": str(limit),
                "upper_kind": "depth_limit",
            }
        hi, upper_kind = limit, "depth_limit"
    else:
        hi, upper_kind = sizes[right], "level"
    cost = evaluate_frozen_multitick_curve(pool_id, curve, reth_out_wei)
    return {
        "status": "quoted",
        "eth_in_wei": str(cost),
        "lower_reth_wei": str(lo),
        "upper_reth_wei": str(hi),
        "upper_kind": upper_kind,
    }


def _match_row(
    evidence: _Evidence,
    b: BurnRecord,
    frame: Frame,
    prior: Frame | None,
    fill: Mapping[str, Any] | None,
    receipts: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, Any], Fraction | None]:
    row: dict[str, Any] = {
        "tx_hash": b.tx_hash,
        "block_number": b.block_number,
        "block_hash": frame.block_hash,
        "tx_index": b.tx_index,
        "log_index": b.log_index,
        "burner": b.burner,
        "reth_out_wei": str(b.reth_wei),
        "parent_hash": frame.parent_hash,
        "child_header_evidence_id": frame.header_id,
        "child_logs_evidence_id": frame.logs_id,
        "child_header": evidence.digest_pair(frame.header_id),
        "child_logs": evidence.digest_pair(frame.logs_id),
    }
    if fill is None:
        return {**row, "status": "missing_receipt"}, None
    row.update(
        receipt_request_sha256=receipts[b.tx_hash]["request_sha256"],
        receipt_response_sha256=fill["receipt_response_sha256"],
        receipt_evidence_id=fill["receipt_evidence_id"],
        pool_id=fill["fill_pool_id_or_address"],
        fill_match=fill["fill_match"],
    )
    reason = _fill_reason(fill, receipts[b.tx_hash]["raw_receipt"], b, frame)
    if reason is not None:
        return {**row, "status": reason}, None
    paid = int(fill["eth_paid_wei"])
    row["realized_eth_in_wei"] = str(paid)
    if prior is None or prior.number + 1 != frame.number:
        return {**row, "status": "missing_parent_capture"}, None
    row.update(
        quote_block_number=prior.number,
        quoted_at_ms=prior.quoted_at_ms,
        state_evidence_id=prior.state_id,
        parent_header_evidence_id=prior.header_id,
        parent_header=prior.header_digests,
        state=prior.state_digests,
        child_timestamp=frame.timestamp,
        predeclared_reth_out_wei=str(prior.size),
    )
    if evidence.multitick:
        row["tick_evidence_id"] = prior.tick_id
    if evidence.config.get("capture_burn_receipts") is True:
        row["quote_shadow_report_sha256"] = prior.report_hash
    if prior.published_by_ms is not None:
        row["published_by_ms"] = prior.published_by_ms
    if reason := prior.publication_status(frame.timestamp):
        return {**row, "status": reason}, None
    pid = fill["fill_pool_id_or_address"]
    if b.reth_wei > 2**127 - 1:
        return {**row, "status": "unsupported_amount"}, None
    if prior.ladder is not None and prior.ladder.get("schema") == MULTITICK_LADDER_SCHEMA:
        row.update(ladder_sha256=prior.ladder["ladder_sha256"], probe_size_reth_wei=str(prior.size))
        level = next(
            (v for v in prior.ladder["levels"] if v["reth_out_wei"] == str(b.reth_wei)), None
        )
        if level is not None:
            quote = next(q for q in level["quotes"] if q["pool_id"] == pid)
            row.update(
                quote_kind="preissued",
                predeclared_reth_out_wei=str(b.reth_wei),
                counts_toward_threshold=quote["status"] == "quoted",
            )
            if quote["status"] == "quoted":
                row["ticks_crossed"] = quote["ticks_crossed"]
            status = "matched"
        else:
            quote = _multitick_curve_quote(prior.ladder, pid, b.reth_wei)
            row.update(
                quote_kind="frozen_curve",
                predeclared_reth_out_wei=None,
                counts_toward_threshold=False,
                lower_reth_wei=quote["lower_reth_wei"],
                upper_reth_wei=quote["upper_reth_wei"],
                upper_kind=quote["upper_kind"],
            )
            status = "curve_paired"
    elif prior.ladder is not None:
        row.update(ladder_sha256=prior.ladder["ladder_sha256"], probe_size_reth_wei=str(prior.size))
        level = next(
            (v for v in prior.ladder["levels"] if v["reth_out_wei"] == str(b.reth_wei)), None
        )
        if level is not None:
            quote = next(q for q in level["quotes"] if q["pool_id"] == pid)
            row.update(quote_kind="preissued", predeclared_reth_out_wei=str(b.reth_wei))
            status = "matched"
        else:
            quote = curve_quote(prior.ladder, pid, b.reth_wei)
            row.update(
                quote_kind="frozen_curve",
                predeclared_reth_out_wei=None,
                lower_reth_wei=quote["lower_reth_wei"],
                upper_reth_wei=quote["upper_reth_wei"],
                upper_kind=quote["upper_kind"],
            )
            status = "curve_paired"
    elif prior.size == b.reth_wei:
        quote = prior.quotes[pid]
        row["quote_kind"] = "preissued"
        status = "matched"
    else:
        quote = next(
            q for q in direct_quotes_for_size(prior.pools, b.reth_wei) if q["pool_id"] == pid
        )
        row["quote_kind"] = "resized_after_fill"
        status = "resized_after_fill"
    row["depth_status"] = quote["status"]
    if quote["status"] != "quoted":
        return {**row, "status": "unpriced"}, None
    if not prior.depth_verified(pid, b.reth_wei, quote["eth_in_wei"]):
        return {**row, "status": "bitmap_not_revalidated", "counts_toward_threshold": False}, None
    quoted = int(quote["eth_in_wei"])
    error = Fraction(abs(quoted - paid) * 10_000, paid)
    return {
        **row,
        "status": status,
        "quoted_eth_in_wei": str(quoted),
        "difference_wei": str(quoted - paid),
        "absolute_error_bps": _ratio(error),
    }, error


def _share_bps(count: int, total: int) -> int | None:
    return count * 10_000 // total if total else None


def _coverage(
    probe: int,
    in_window: set[str],
    outside_txs: set[str],
    by_tx: Mapping[str, Mapping[str, Any]],
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Keep missing receipts and missed blocks visible in the transaction census."""
    # Use the panel as the denominator, including burns not captured by the monitor.
    # A failed transfer check must not improve coverage by dropping a candidate.
    known = {
        tx: f["fill_pool_id_or_address"]
        for tx, f in by_tx.items()
        if tx in in_window
        and f["fill_match"] == "exact"
        and f["fill_pool_id_or_address"] in POOL_IDS
    }
    indexed = {r["tx_hash"]: r for r in rows}

    def cohort(txs: set[str]) -> dict[str, Any]:
        statuses = Counter(
            indexed[tx]["status"] if tx in indexed else "missing_capture" for tx in txs
        )
        exact = statuses["matched"]
        curve = statuses["curve_paired"]
        observed = [indexed[tx] for tx in txs if tx in indexed]
        levels = Counter(r["reth_out_wei"] for r in observed if r["status"] == "matched")
        brackets = Counter(
            (int(r["lower_reth_wei"]), int(r["upper_reth_wei"]), r["upper_kind"])
            for r in observed
            if r["status"] == "curve_paired"
        )
        base = levels[str(probe)]
        return {
            "known_direct_transactions": len(txs),
            "baseline_probe_matches": base,
            "level_matches": exact,
            "additional_level_matches": exact - base,
            "curve_pairs": curve,
            "depth_limit_pairs": sum(
                count for (_, _, kind), count in brackets.items() if kind == "depth_limit"
            ),
            "paired_transactions": exact + curve,
            "unpaired_transactions": len(txs) - exact - curve,
            "level_share_of_known_direct_bps": _share_bps(exact, len(txs)),
            "paired_share_of_known_direct_bps": _share_bps(exact + curve, len(txs)),
            "outcomes": dict(sorted(statuses.items())),
            "level_hits_by_reth_wei": dict(sorted(levels.items(), key=lambda item: int(item[0]))),
            "curve_intervals": [
                {
                    "lower_reth_wei": str(lo),
                    "upper_reth_wei": str(hi),
                    "upper_kind": kind,
                    "pairs": count,
                }
                for (lo, hi, kind), count in sorted(brackets.items())
            ],
        }

    all_direct = cohort(set(known))
    total = len(in_window) + len(outside_txs)
    sampled = len(in_window.intersection(by_tx))
    return {
        **all_direct,
        "session_burn_transactions": total,
        "in_panel_transactions": len(in_window),
        "outside_panel_transactions": len(outside_txs),
        "panel_transactions_in_capture_gaps": len(in_window.difference(indexed)),
        "missing_receipt_transactions": len(in_window) - sampled,
        "sampled_other_transactions": sampled - len(known),
        "paired_share_of_session_bps": _share_bps(all_direct["paired_transactions"], total),
        "depth_refusals": dict(
            Counter(r["depth_status"] for r in rows if r["status"] == "unpriced")
        ),
        "by_pool": {
            pid: cohort({tx for tx, pool in known.items() if pool == pid}) for pid in POOL_IDS
        },
    }


def _compare(
    evidence: _Evidence,
    panel: BurnPanel,
    fills: Sequence[Mapping[str, Any]],
    receipts: Mapping[str, Mapping[str, Any]],
    frames: Iterable[Frame],
    *,
    preceding: Frame | None = None,
) -> dict[str, Any]:
    by_block: dict[int, list[BurnRecord]] = defaultdict(list)
    for b in panel.burns:
        by_block[b.block_number].append(b)
    by_tx = {f["tx_hash"]: f for f in fills}
    prior = preceding
    checked = 0
    seen: set[str] = set()
    rows = []
    retrospective = []
    curves: dict[str, list[Fraction]] = {pid: [] for pid in POOL_IDS}
    errors: dict[str, list[Fraction]] = {pid: [] for pid in POOL_IDS}
    overlaps = 0
    first = None
    uncovered = 0
    outside_txs: set[str] = set()
    for frame in frames:
        if first is None:
            first = frame.number
            if prior is not None and (
                prior.number + 1 != first
                or frame.parent_hash != prior.block_hash
                or frame.timestamp <= prior.timestamp
            ):
                raise ValueError("conflicting parent across forward windows")
        if panel.from_block <= frame.number <= panel.to_block:
            overlaps += 1
            burns = by_block.get(frame.number, [])
            _verify_burn_set(frame, burns)
            checked += len(burns)
            for b in sorted(burns, key=lambda item: item.log_index):
                if b.tx_hash in seen:
                    continue
                seen.add(b.tx_hash)
                row, error = _match_row(evidence, b, frame, prior, by_tx.get(b.tx_hash), receipts)
                rows.append(row)
                if error is not None:
                    if row["status"] == "matched":
                        errors[row["pool_id"]].append(error)
                    elif row["status"] == "curve_paired":
                        curves[row["pool_id"]].append(error)
                    else:
                        retrospective.append(error)
        else:
            uncovered += len(frame.burns)
            outside_txs.update(tx for tx, _ in frame.burns)
        prior = frame
    if first is None or prior is None:
        raise ValueError("empty capture")
    outside = sum(not first <= b.block_number <= prior.number for b in panel.burns)
    gaps = len(panel.burns) - outside - checked
    in_window = {b.tx_hash for b in panel.burns if first <= b.block_number <= prior.number}
    if not in_window.isdisjoint(outside_txs):
        raise ValueError("burn transaction conflicts across shadow and panel windows")
    coverage = _coverage(evidence.probe, in_window, outside_txs, by_tx, rows)
    counts = Counter(r["status"] for r in rows)
    per_pool = {pid: summarize_errors(group) for pid, group in errors.items()}
    combined = summarize_errors([x for group in errors.values() for x in group])
    # An aggregate can hide a failed venue or a missing receipt. Report both.
    # Record every blocker, including unsampled burns, without treating a curve
    # evaluation or a retrospective resize as a published fixed-size quote.
    blockers = {
        "pools_without_level_matches": [pid for pid, group in errors.items() if not group],
        "burns_in_capture_gaps": gaps,
        "burns_outside_panel": uncovered,
        "transactions_without_level_match": {k: v for k, v in counts.items() if k != "matched"},
    }
    incomplete = any(blockers.values())
    curve_summary = summarize_errors([x for group in curves.values() for x in group])
    curve_summary["pooled_within_threshold"] = curve_summary.pop("within_threshold")
    if any(p["within_threshold"] is False for p in (combined, *per_pool.values())):
        status = "outside_threshold"
    elif incomplete:
        status = "insufficient_evidence"
    else:
        status = "within_threshold"
    return {
        "pooled_within_threshold": combined.pop("within_threshold"),
        **combined,
        "within_threshold": None
        if incomplete and status != "outside_threshold"
        else status == "within_threshold",
        "status": status,
        "reason": None
        if status != "insufficient_evidence"
        else "missing_pool_or_unmatched_observation",
        "threshold_bps": THRESHOLD_BPS,
        "by_pool": per_pool,
        "scope": (
            "preissued_fixed_exact_output_single_tick"
            if evidence.plan is None
            else (
                "preissued_ladder_exact_output_multitick"
                if evidence.multitick
                else "preissued_ladder_exact_output_single_tick"
            )
        ),
        "direct_quote_plan": evidence.plan,
        "plan_pin_matched": True if evidence.plan_pinned else None,
        "coverage": coverage,
        "fixed_size_blockers": blockers,
        "frozen_curve": {
            **curve_summary,
            "by_pool": {pid: summarize_errors(group) for pid, group in curves.items()},
            "counts_toward_threshold": False,
        },
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "retrospective_only": summarize_errors(retrospective),
        "median_rounding": "ceiling_for_display_only",
        "denominator": "realized_eth_in_wei",
        "source_clock_independently_verified": False,
        "independent_chain_verification": False,
        "shadow_report_sha256": evidence.report["report_sha256"],
        "shadow_file_sha256": evidence.file_hash,
        "shadow_source_sha256": evidence.source_hash,
        "panel_source_sha256": sha256_hex(panel.source.encode()),
        "panel_retrieved_at": panel.retrieved_at,
        "shadow_retrieved_at": evidence.report["retrieved_at"],
        "evidence_count": evidence.index,
        "overlapping_blocks": overlaps,
        "overlapping_burns": checked,
        "panel_burns_outside_capture": outside,
        "panel_burns_in_capture_gaps": gaps,
        "shadow_burns_outside_panel": uncovered,
        "comparison_counts": dict(counts),
        "comparisons": rows,
    }


def _match_parent_predicted_row(
    evidence: _Evidence,
    b: BurnRecord,
    frame: Frame,
    prior: Frame | None,
    fill: Mapping[str, Any] | None,
    receipts: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, Any], Fraction | None]:
    """Pair one child burn fill against pre-issued parent-minipool-predicted quotes only."""
    row: dict[str, Any] = {
        "tx_hash": b.tx_hash,
        "block_number": b.block_number,
        "block_hash": frame.block_hash,
        "tx_index": b.tx_index,
        "log_index": b.log_index,
        "burner": b.burner,
        "reth_out_wei": str(b.reth_wei),
        "parent_hash": frame.parent_hash,
        "child_header_evidence_id": frame.header_id,
        "child_logs_evidence_id": frame.logs_id,
        "child_header": evidence.digest_pair(frame.header_id),
        "child_logs": evidence.digest_pair(frame.logs_id),
        "counts_toward_static_direct_5bps_gate": False,
    }
    if fill is None:
        return {**row, "status": "missing_receipt"}, None
    row.update(
        receipt_request_sha256=receipts[b.tx_hash]["request_sha256"],
        receipt_response_sha256=fill["receipt_response_sha256"],
        receipt_evidence_id=fill["receipt_evidence_id"],
        pool_id=fill["fill_pool_id_or_address"],
        fill_match=fill["fill_match"],
    )
    reason = _fill_reason(fill, receipts[b.tx_hash]["raw_receipt"], b, frame)
    if reason is not None:
        return {**row, "status": reason}, None
    paid = int(fill["eth_paid_wei"])
    row["realized_eth_in_wei"] = str(paid)
    if prior is None or prior.number + 1 != frame.number:
        return {**row, "status": "missing_parent_capture"}, None
    row.update(
        quote_block_number=prior.number,
        quoted_at_ms=prior.quoted_at_ms,
        state_evidence_id=prior.state_id,
        parent_header_evidence_id=prior.header_id,
        parent_header=prior.header_digests,
        state=prior.state_digests,
        child_timestamp=frame.timestamp,
    )
    if evidence.multitick:
        row["tick_evidence_id"] = prior.tick_id
    if evidence.config.get("capture_burn_receipts") is True:
        row["quote_shadow_report_sha256"] = prior.report_hash
    if prior.published_by_ms is not None:
        row["published_by_ms"] = prior.published_by_ms
    if reason := prior.publication_status(frame.timestamp):
        return {**row, "status": reason}, None
    pid = fill["fill_pool_id_or_address"]
    if b.reth_wei > 2**127 - 1:
        return {**row, "status": "unsupported_amount"}, None
    prediction = prior.parent_minipool_prediction
    if prediction is None:
        return {**row, "status": "missing_parent_prediction"}, None
    row.update(
        prediction_sha256=prediction["prediction_sha256"],
        predicted_sizes_wei=prediction["predicted_sizes_wei"],
        verified_minipools_count=len(prediction["verified_minipools"]),
    )
    level = next(
        (lvl for lvl in prediction["levels"] if lvl["reth_out_wei"] == str(b.reth_wei)),
        None,
    )
    if level is None:
        miss_status = (
            "no_parent_minipool_prediction"
            if not prediction["predicted_sizes_wei"]
            else "amount_not_predicted"
        )
        return {**row, "status": miss_status, "predeclared_reth_out_wei": None}, None
    quote = next(q for q in level["quotes"] if q["pool_id"] == pid)
    row.update(
        quote_kind="preissued",
        predeclared_reth_out_wei=str(b.reth_wei),
        depth_status=quote["status"],
    )
    if evidence.multitick and quote["status"] == "quoted":
        row["ticks_crossed"] = quote["ticks_crossed"]
    if quote["status"] != "quoted":
        return {**row, "status": "unpriced"}, None
    if not prior.depth_verified(pid, b.reth_wei, quote["eth_in_wei"]):
        return {**row, "status": "bitmap_not_revalidated"}, None
    quoted = int(quote["eth_in_wei"])
    error = Fraction(abs(quoted - paid) * 10_000, paid)
    return {
        **row,
        "status": "matched",
        "quoted_eth_in_wei": str(quoted),
        "difference_wei": str(quoted - paid),
        "absolute_error_bps": _ratio(error),
    }, error


def _parent_predicted_coverage(
    in_window: set[str],
    outside_txs: set[str],
    by_tx: Mapping[str, Mapping[str, Any]],
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Summarize exact 0-wei parent-predicted pre-issued hits across known direct fills."""
    known = {
        tx: f["fill_pool_id_or_address"]
        for tx, f in by_tx.items()
        if tx in in_window
        and f["fill_match"] == "exact"
        and f["fill_pool_id_or_address"] in POOL_IDS
    }
    indexed = {r["tx_hash"]: r for r in rows}

    def cohort(txs: set[str]) -> dict[str, Any]:
        statuses = Counter(
            indexed[tx]["status"] if tx in indexed else "missing_capture" for tx in txs
        )
        exact = statuses["matched"]
        observed = [indexed[tx] for tx in txs if tx in indexed]
        levels = Counter(r["reth_out_wei"] for r in observed if r["status"] == "matched")
        return {
            "known_direct_transactions": len(txs),
            "exact_predicted_matches": exact,
            "unmatched_transactions": len(txs) - exact,
            "predicted_hit_share_of_known_direct_bps": _share_bps(exact, len(txs)),
            "outcomes": dict(sorted(statuses.items())),
            "matched_sizes_by_reth_wei": dict(
                sorted(levels.items(), key=lambda item: int(item[0]))
            ),
        }

    all_direct = cohort(set(known))
    total = len(in_window) + len(outside_txs)
    sampled = len(in_window.intersection(by_tx))
    return {
        **all_direct,
        "session_burn_transactions": total,
        "in_panel_transactions": len(in_window),
        "outside_panel_transactions": len(outside_txs),
        "panel_transactions_in_capture_gaps": len(in_window.difference(indexed)),
        "missing_receipt_transactions": len(in_window) - sampled,
        "sampled_other_transactions": sampled - len(known),
        "depth_refusals": dict(
            Counter(r["depth_status"] for r in rows if r["status"] == "unpriced")
        ),
        "by_pool": {
            pid: cohort({tx for tx, pool in known.items() if pool == pid}) for pid in POOL_IDS
        },
    }


def _compare_parent_predicted(
    evidence: _Evidence,
    panel: BurnPanel,
    fills: Sequence[Mapping[str, Any]],
    receipts: Mapping[str, Mapping[str, Any]],
    frames: Iterable[Frame],
    *,
    preceding: Frame | None = None,
) -> dict[str, Any]:
    """Evaluate child direct-pool fills strictly against parent-minipool-predicted quotes."""
    by_block: dict[int, list[BurnRecord]] = defaultdict(list)
    for b in panel.burns:
        by_block[b.block_number].append(b)
    by_tx = {f["tx_hash"]: f for f in fills}
    prior = preceding
    checked = 0
    seen: set[str] = set()
    rows: list[dict[str, Any]] = []
    errors: dict[str, list[Fraction]] = {pid: [] for pid in POOL_IDS}
    overlaps = 0
    first: int | None = None
    uncovered = 0
    outside_txs: set[str] = set()
    for frame in frames:
        if first is None:
            first = frame.number
            if prior is not None and (
                prior.number + 1 != first
                or frame.parent_hash != prior.block_hash
                or frame.timestamp <= prior.timestamp
            ):
                raise ValueError("conflicting parent across forward windows")
        if panel.from_block <= frame.number <= panel.to_block:
            overlaps += 1
            burns = by_block.get(frame.number, [])
            _verify_burn_set(frame, burns)
            checked += len(burns)
            for b in sorted(burns, key=lambda item: item.log_index):
                if b.tx_hash in seen:
                    continue
                seen.add(b.tx_hash)
                row, error = _match_parent_predicted_row(
                    evidence, b, frame, prior, by_tx.get(b.tx_hash), receipts
                )
                rows.append(row)
                if error is not None and row["status"] == "matched":
                    errors[row["pool_id"]].append(error)
        else:
            uncovered += len(frame.burns)
            outside_txs.update(tx for tx, _ in frame.burns)
        prior = frame
    if first is None or prior is None:
        raise ValueError("empty capture")
    outside = sum(not first <= b.block_number <= prior.number for b in panel.burns)
    gaps = len(panel.burns) - outside - checked
    in_window = {b.tx_hash for b in panel.burns if first <= b.block_number <= prior.number}
    if not in_window.isdisjoint(outside_txs):
        raise ValueError("burn transaction conflicts across shadow and panel windows")
    coverage = _parent_predicted_coverage(in_window, outside_txs, by_tx, rows)
    counts = Counter(r["status"] for r in rows)
    per_pool = {pid: summarize_errors(group) for pid, group in errors.items()}
    combined = summarize_errors([x for group in errors.values() for x in group])
    blockers = {
        "pools_without_predicted_matches": [pid for pid, group in errors.items() if not group],
        "burns_in_capture_gaps": gaps,
        "burns_outside_panel": uncovered,
        "transactions_without_predicted_match": {k: v for k, v in counts.items() if k != "matched"},
    }
    incomplete = any(blockers.values())
    if any(p["within_threshold"] is False for p in (combined, *per_pool.values())):
        status = "outside_threshold"
    elif incomplete:
        status = "insufficient_evidence"
    else:
        status = "within_threshold"
    return {
        "pooled_within_threshold": combined.pop("within_threshold"),
        **combined,
        "within_threshold": None
        if incomplete and status != "outside_threshold"
        else status == "within_threshold",
        "status": status,
        "reason": None
        if status != "insufficient_evidence"
        else "missing_pool_or_unmatched_observation",
        "threshold_bps": THRESHOLD_BPS,
        "by_pool": per_pool,
        "scope": (
            "preissued_parent_minipool_exact_output_multitick"
            if evidence.multitick
            else "preissued_parent_minipool_exact_output_single_tick"
        ),
        "coverage": coverage,
        "blockers": blockers,
        "counts_toward_threshold": False,
        "counts_toward_static_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "overlapping_blocks": overlaps,
        "overlapping_burns": checked,
        "comparison_counts": dict(counts),
        "comparisons": rows,
    }


def validate_direct_quotes(
    path: Path | None,
    panel: BurnPanel,
    fills: Sequence[Mapping[str, Any]],
    receipts: Mapping[str, Mapping[str, Any]],
    panel_headers: Mapping[int, Mapping[str, Any]],
    expected_plan_sha256: str | None = None,
) -> dict[str, Any]:
    counts = {
        pid: sum(f["fill_match"] == "exact" and f["fill_pool_id_or_address"] == pid for f in fills)
        for pid in POOL_IDS
    }
    if path is None:
        if expected_plan_sha256 is not None:
            raise ValueError("expected plan requires direct quote shadow")
        return {
            "status": "insufficient_evidence",
            "reason": "no_same_pool_executable_ekubo_or_univ4_quotes",
            "threshold_bps": THRESHOLD_BPS,
            "matched_quotes": 0,
            "median_absolute_error_bps": None,
            "exact_receipts_by_pool": counts,
        }
    try:
        evidence = _Evidence(path, expected_plan_sha256)
        if evidence.capture_parent_minipool_quotes:
            captured = list(evidence.frames(panel_headers))
            result = _compare(evidence, panel, fills, receipts, captured)
            result["parent_predicted_quote_validation"] = _compare_parent_predicted(
                evidence, panel, fills, receipts, captured
            )
        else:
            result = _compare(evidence, panel, fills, receipts, evidence.frames(panel_headers))
    except (
        IndexError,
        KeyError,
        TypeError,
        AttributeError,
        OSError,
        OverflowError,
        shadow.ShadowMonitorFault,
    ) as exc:
        raise ValueError("malformed or incomplete direct quote evidence") from exc
    return {**result, "exact_receipts_by_pool": counts}
