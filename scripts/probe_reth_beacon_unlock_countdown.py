#!/usr/bin/env python3
"""Bounded read-only Ethereum Beacon Chain validator exit-epoch & UTC unlock countdown probe.

Consumes a verified Wave 49 ``oasis.reth-saturn-exit-unlock-probe.v1`` report, queries the free
standard Eth2 Beacon REST API (default ``https://ethereum-beacon-api.publicnode.com``) in bounded
batches, cross-verifies every returned validator's ``withdrawal_credentials`` against its parent
Rocket Pool Saturn-1 Megapool (supporting both ``0x01`` execution and ``0x02`` Pectra compounding
withdrawal credentials), and computes exact pure-integer epoch/slot/UTC unlock countdowns.

Endpoints used (strict allowlist):
1. ``GET {beacon_url}/eth/v1/beacon/genesis`` -> pins Mainnet ``genesis_time`` (``1606824023``) and
   ``genesis_validators_root`` (``0x4b363db9...``).
2. ``GET {beacon_url}/eth/v1/beacon/headers/head`` -> pins ``head_root``, ``head_slot``,
   ``head_epoch = head_slot // 32``, and ``head_timestamp_s = genesis_time + head_slot * 12``.
3. ``POST {beacon_url}/eth/v1/beacon/states/{state_id}/validators`` (``state_id`` in
   ``finalized`` | ``head``, default ``finalized``) with JSON ``{"ids": [...]}`` chunked
   ``<= --validator-batch-size`` (default ``64``, range ``1..128``).

Security & authority invariants:
- Observation only: ZERO private keys, ZERO signing, ZERO broadcasts, ZERO paid RPC
  (``rpc_cost_usd_micros: 0``), never reads ``.env``.
- Every HTTP request is reserved BEFORE I/O on an original SQLite ``RpcBudget`` ledger and never
  refunded; worst-case preflight quota is checked before any network I/O.
- Single-shot stop (ZERO retries) on HTTP 429, non-200 HTTP, transport error, malformed JSON,
  float/NaN/duplicate JSON fields, Mainnet genesis mismatch, non-canonical head, unrequested or
  duplicate pubkeys, or ``withdrawal_credentials`` mismatch against the parent Megapool.
- Raw request/response SHA-256 provenance recorded for every call and sealed with
  ``evidence_digest_sha256`` and top-level canonical ``report_sha256``.
- 100% pure Python ``int`` accounting (ZERO ``float``, ZERO ``assert``).
- Locked non-authority flags:
  ``execution_eligible: false``, ``release_permitted: false``,
  ``promotion_evaluated: false``, ``counts_toward_direct_5bps_gate: false``.
- Refuses symlinks, symlink ancestors, and output overwrites.
"""

import argparse
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, NoReturn
from urllib.parse import urlsplit

import httpx

# Keep the direct script entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc import reth_public
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts.probe_reth_saturn_exit_unlocks import (
    PROBE_SCHEMA as SATURN_EXIT_UNLOCKS_SCHEMA,
)
from scripts.probe_reth_saturn_exit_unlocks import (
    WATCH_STATUSES as SATURN_WATCH_STATUSES,
)
from scripts.probe_reth_saturn_exit_unlocks import (
    verify_saturn_exit_unlock_report,
)

PROBE_SCHEMA: Final[str] = "oasis.reth-beacon-unlock-countdown.v1"
CHAIN_ID: Final[int] = 1
DEFAULT_BEACON_URL: Final[str] = "https://ethereum-beacon-api.publicnode.com"
SOURCE_ALIAS: Final[str] = "publicnode_beacon"

# Canonical Ethereum Mainnet Beacon Chain constants.
SLOTS_PER_EPOCH: Final[int] = 32
SECONDS_PER_SLOT: Final[int] = 12
FAR_FUTURE_EPOCH: Final[int] = (1 << 64) - 1
UINT64_MAX: Final[int] = (1 << 64) - 1
JS_MAX_SAFE_INT: Final[int] = (1 << 53) - 1
# Upper bound for finite epochs so epoch*32 and genesis_time + slot*12 stay safely in JS safe ints.
MAX_FINITE_EPOCH: Final[int] = 100_000_000_000
MAINNET_GENESIS_TIME: Final[int] = 1_606_824_023
MAINNET_GENESIS_VALIDATORS_ROOT: Final[str] = (
    "0x4b363db94e286120d76eb905340fdd4e54bfe9f06bf33ff6cf5ad27f511bfe95"
)

WAD: Final[int] = 10**18
GWEI_PER_ETH: Final[int] = 10**9
SECONDS_24H: Final[int] = 86_400
SECONDS_7D: Final[int] = 604_800
NONE_SECONDS_SORT_SENTINEL: Final[int] = 10**18

ZERO_ADDRESS: Final[str] = "0x0000000000000000000000000000000000000000"
ZERO_HASH32: Final[str] = "0x" + "0" * 64
ZERO_PUBKEY48: Final[str] = "0x" + "0" * 96

DEFAULT_STATE_ID: Final[str] = "finalized"
STATE_IDS: Final[frozenset[str]] = frozenset({"finalized", "head"})

DEFAULT_VALIDATOR_BATCH_SIZE: Final[int] = 64
MIN_VALIDATOR_BATCH_SIZE: Final[int] = 1
MAX_VALIDATOR_BATCH_SIZE: Final[int] = 128

DEFAULT_MAX_REQUESTS: Final[int] = 60
MIN_MAX_REQUESTS: Final[int] = 1
MAX_MAX_REQUESTS: Final[int] = 1_000

DEFAULT_MIN_INTERVAL_MS: Final[int] = 100
MAX_MIN_INTERVAL_MS: Final[int] = 60_000

DEFAULT_HTTP_TIMEOUT_S: Final[int] = 30
MIN_HTTP_TIMEOUT_S: Final[int] = 1
MAX_HTTP_TIMEOUT_S: Final[int] = 300

MAX_RESPONSE_BYTES: Final[int] = 32 * 1024 * 1024
MAX_INPUT_FILE_BYTES: Final[int] = 32 * 1024 * 1024
MAX_TRACKED_MEGAPOOLS: Final[int] = 256
MAX_VALIDATORS_PER_MEGAPOOL: Final[int] = 10_000

KNOWN_BEACON_VALIDATOR_STATUSES: Final[frozenset[str]] = frozenset(
    {
        "pending_initialized",
        "pending_queued",
        "active_ongoing",
        "active_exiting",
        "active_slashed",
        "exited_unslashed",
        "exited_slashed",
        "withdrawal_possible",
        "withdrawal_done",
    }
)

UNLOCK_READINESS_STATES: Final[frozenset[str]] = frozenset(
    {
        "already_unlocked",
        "ready_now",
        "imminent_lt_24h",
        "near_lt_7d",
        "delayed_gt_7d",
        "delayed_slashed",
        "unknown_far_future",
    }
)

_ALLOWED_ENDPOINTS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("GET", "/eth/v1/beacon/genesis"),
        ("GET", "/eth/v1/beacon/headers/head"),
        ("POST", "/eth/v1/beacon/states/finalized/validators"),
        ("POST", "/eth/v1/beacon/states/head/validators"),
    }
)

_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_LOWER_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{40}$")
_HEX_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{64}$")
_LOWER_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_HEX_PUBKEY48_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{96}$")
_LOWER_PUBKEY48_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{96}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")

_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "provenance",
        "summary",
        "megapools",
        "evidence",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "report_sha256",
    }
)
_PROVENANCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "chain_id",
        "beacon_url_redacted",
        "state_id",
        "genesis_time",
        "genesis_validators_root",
        "slots_per_epoch",
        "seconds_per_slot",
        "head_slot",
        "head_epoch",
        "head_root",
        "head_timestamp_s",
        "exit_unlocks_schema",
        "exit_unlocks_sha256",
        "exit_unlocks_block_number",
        "exit_unlocks_block_hash",
        "validator_batch_size",
        "requests_used",
        "rpc_cost_usd_micros",
        "evidence_count",
        "evidence_digest_sha256",
    }
)
_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "megapools_tracked",
        "validators_requested",
        "validators_resolved",
        "slashed_validators_total",
        "ready_for_final_balance_total",
        "far_future_validators_total",
        "megapools_ready_now",
        "megapools_imminent_lt_24h",
        "megapools_near_lt_7d",
        "megapools_delayed_slashed",
        "megapools_delayed_gt_7d",
        "megapools_unknown_far_future",
        "total_locked_protocol_share_eth_wei",
        "ready_now_protocol_share_eth_wei",
        "imminent_24h_protocol_share_eth_wei",
    }
)
_MEGAPOOL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "address",
        "node_address",
        "watch_status",
        "protocol_share_eth_wei",
        "distributable_balance_wei",
        "exiting_validator_count",
        "exiting_pubkeys_captured",
        "exiting_validators_resolved",
        "all_exiting_pubkeys_resolved",
        "status_counts",
        "slashed_count",
        "ready_for_final_balance_count",
        "far_future_exit_count",
        "total_validator_balance_gwei",
        "max_withdrawable_epoch",
        "earliest_unlock_slot",
        "epochs_until_unlock",
        "seconds_until_unlock",
        "earliest_unlock_timestamp_s",
        "unlock_readiness",
        "validators",
    }
)
_VALIDATOR_KEYS: Final[frozenset[str]] = frozenset(
    {
        "validator_id",
        "pubkey_hex",
        "beacon_index",
        "status",
        "balance_gwei",
        "effective_balance_gwei",
        "withdrawal_credentials",
        "withdrawal_credentials_verified",
        "slashed",
        "activation_epoch",
        "exit_epoch",
        "withdrawable_epoch",
        "ready_for_final_balance",
        "epochs_until_withdrawable",
        "withdrawable_slot",
        "seconds_until_withdrawable",
        "withdrawable_timestamp_s",
    }
)
_EVIDENCE_ENTRY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "id",
        "stage",
        "method",
        "endpoint",
        "status_code",
        "request_sha256",
        "response_sha256",
    }
)

type HttpRequest = Callable[[str, str, bytes | None], tuple[int, bytes]]
validate_beacon_url = reth_public.validate_rpc_url


class MalformedResponse(ValueError):
    """A Beacon Chain REST API response failed structural or semantic validation."""


class BeaconCountdownFault(RuntimeError):
    """Single-shot stop fault for the read-only Beacon unlock countdown probe."""

    def __init__(
        self,
        stage: str,
        error_type: str,
        detail: str,
        *,
        requests_used: int = 0,
        evidence: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        super().__init__(f"{stage}: {error_type}: {detail}")
        self.stage = stage
        self.error_type = error_type
        self.detail = detail
        self.requests_used = requests_used
        self.evidence = [dict(item) for item in evidence]


def _authority_flags() -> dict[str, bool]:
    return {
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


# ---------------------------------------------------------------------------
# Strict JSON, zero-float, authority, URL redaction, and safe filesystem helpers
# ---------------------------------------------------------------------------


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise MalformedResponse(f"duplicate JSON field: {key!r}")
        result[key] = value
    return result


def _reject_number(_: str) -> NoReturn:
    raise MalformedResponse("nonstandard or floating-point JSON number")


def strict_json_loads(raw: bytes) -> object:
    """Parse UTF-8 JSON while rejecting duplicate keys, floats, and NaN/Infinity."""
    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_number,
            parse_float=_reject_number,
        )
    except MalformedResponse:
        raise
    except (UnicodeDecodeError, ValueError) as exc:
        raise MalformedResponse(f"invalid JSON: {type(exc).__name__}") from exc


def _contains_float(value: object) -> bool:
    if isinstance(value, float):
        return True
    if isinstance(value, Mapping):
        return any(_contains_float(k) or _contains_float(v) for k, v in value.items())
    if isinstance(value, list | tuple):
        return any(_contains_float(item) for item in value)
    return False


def _has_unlocked_nested_authority(obj: object) -> bool:
    if isinstance(obj, Mapping):
        for flag in (
            "execution_eligible",
            "release_permitted",
            "promotion_evaluated",
            "counts_toward_direct_5bps_gate",
        ):
            if flag in obj and obj[flag] is not False:
                return True
        return any(_has_unlocked_nested_authority(child) for child in obj.values())
    if isinstance(obj, list | tuple):
        return any(_has_unlocked_nested_authority(child) for child in obj)
    return False


def redact_beacon_url(url: str) -> str:
    """Validate and redact an HTTPS Beacon API URL so path tokens cannot leak into provenance."""
    validate_beacon_url(url)
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port is not None else host
    path = parts.path if parts.path in {"", "/"} else "/<redacted>"
    return f"{parts.scheme}://{netloc}{path}"


def _is_macos_system_alias(part: Path) -> bool:
    return (
        sys.platform == "darwin"
        and part.parent == Path("/")
        and part.name in {"var", "tmp"}
        and part.resolve() == Path("/private") / part.name
    )


def _reject_symlink_ancestors(path: Path, label: str) -> None:
    for part in (path, *path.absolute().parents):
        if part.is_symlink() and not _is_macos_system_alias(part):
            raise ValueError(f"refusing symlink component in {label}: {part}")


def _preflight_exclusive_output(out_path: Path, label: str) -> Path:
    _reject_symlink_ancestors(out_path, label)
    if out_path.is_symlink() or out_path.exists():
        raise FileExistsError(
            f"refusing to overwrite existing path or symlink ({label}): {out_path}"
        )
    parent = out_path.parent
    if parent.exists():
        _reject_symlink_ancestors(parent, f"{label} parent")
        if not parent.is_dir():
            raise ValueError(f"{label} parent is not a directory: {parent}")
    return parent


def _write_exclusive_bytes(out_path: Path, encoded: bytes, *, label: str, suffix: str) -> None:
    parent = _preflight_exclusive_output(out_path, label)
    if not parent.exists():
        parent.mkdir(parents=True, exist_ok=True)
    _reject_symlink_ancestors(parent, f"{label} parent")
    if not parent.is_dir():
        raise ValueError(f"{label} parent is not a directory: {parent}")
    with tempfile.NamedTemporaryFile(
        dir=parent, prefix=".tmp-beacon-countdown-", suffix=suffix
    ) as staged:
        staged.write(encoded)
        staged.flush()
        os.fchmod(staged.fileno(), 0o644)
        os.fsync(staged.fileno())
        os.link(staged.name, out_path)


def write_exclusive_canonical_json(out_path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write canonical JSON (0644) to a new path; refuse symlinks and overwrites."""
    if _contains_float(payload):
        raise ValueError("refusing to write JSON payload containing floats")
    encoded = canonical_json(payload) + b"\n"
    _write_exclusive_bytes(out_path, encoded, label="--output-json", suffix=".json")


def write_exclusive_markdown(out_path: Path, content: str) -> None:
    """Atomically write UTF-8 Markdown (0644) to a new path; refuse symlinks and overwrites."""
    encoded = content.encode("utf-8")
    _write_exclusive_bytes(out_path, encoded, label="--output-md", suffix=".md")


def _read_regular_file_bytes(path: Path, *, label: str, max_bytes: int) -> bytes:
    _reject_symlink_ancestors(path, label)
    if path.is_symlink() or not path.exists() or not path.is_file():
        raise ValueError(f"{label} must be an existing regular non-symlink file: {path}")
    size = path.stat().st_size
    if size > max_bytes:
        raise ValueError(f"{label} exceeds max size ({size} > {max_bytes})")
    return path.read_bytes()


# ---------------------------------------------------------------------------
# Pure-integer scalar, credential, countdown, and ranking helpers
# ---------------------------------------------------------------------------


def _is_nonneg_int(value: object) -> bool:
    return type(value) is int and value >= 0


def _is_pos_int(value: object) -> bool:
    return type(value) is int and value >= 1


def _is_sha256(value: object) -> bool:
    return type(value) is str and _SHA256_RE.fullmatch(value) is not None


def _is_lower_addr(value: object) -> bool:
    return type(value) is str and _LOWER_ADDR_RE.fullmatch(value) is not None


def _is_lower_hash32(value: object) -> bool:
    return type(value) is str and _LOWER_HASH32_RE.fullmatch(value) is not None


def _is_lower_pubkey48(value: object) -> bool:
    return (
        type(value) is str
        and _LOWER_PUBKEY48_RE.fullmatch(value) is not None
        and value != ZERO_PUBKEY48
    )


def _is_nonneg_dec_str(value: object) -> bool:
    return type(value) is str and _NONNEG_DEC_RE.fullmatch(value) is not None


def _parse_uint64_dec_str(value: object, label: str) -> int:
    if not _is_nonneg_dec_str(value):
        raise MalformedResponse(f"{label} must be a canonical non-negative decimal uint64 string")
    parsed = int(str(value), 10)
    if parsed > UINT64_MAX:
        raise MalformedResponse(f"{label} exceeds uint64 range")
    return parsed


def _parse_hash32(value: object, label: str) -> str:
    if type(value) is not str or _HEX_HASH32_RE.fullmatch(value) is None:
        raise MalformedResponse(f"{label} must be a 32-byte 0x hex string")
    return value.lower()


def _parse_pubkey48(value: object, label: str) -> str:
    if type(value) is not str or _HEX_PUBKEY48_RE.fullmatch(value) is None:
        raise MalformedResponse(f"{label} must be a 48-byte 0x hex string")
    lowered = value.lower()
    if lowered == ZERO_PUBKEY48:
        raise MalformedResponse(f"{label} must not be all-zero")
    return lowered


def _ceil_div(numerator: int, denominator: int) -> int:
    if numerator <= 0:
        return 0
    return (numerator + denominator - 1) // denominator


def expected_megapool_withdrawal_credentials(megapool_address: str) -> tuple[str, str]:
    """Return exact ``0x01`` execution and ``0x02`` Pectra compounding withdrawal credentials."""
    if not _is_lower_addr(megapool_address) or megapool_address == ZERO_ADDRESS:
        raise ValueError("megapool_address must be a non-zero lowercase 20B hex address")
    addr_hex = megapool_address[2:]
    return (
        f"0x01{'0' * 22}{addr_hex}",
        f"0x02{'0' * 22}{addr_hex}",
    )


def verify_withdrawal_credentials_for_megapool(
    withdrawal_credentials: str, megapool_address: str
) -> bool:
    """Return True iff ``withdrawal_credentials`` matches ``0x01`` or ``0x02`` for Megapool."""
    if not _is_lower_hash32(withdrawal_credentials):
        return False
    cred_01, cred_02 = expected_megapool_withdrawal_credentials(megapool_address)
    return withdrawal_credentials in (cred_01, cred_02)


def compute_validator_countdown(
    *,
    status: str,
    withdrawable_epoch: int,
    head_slot: int,
    head_epoch: int,
    genesis_time: int,
) -> dict[str, Any]:
    """Compute exact pure-integer readiness & slot/UTC countdown for one Beacon validator."""
    ready_for_final_balance = status in ("withdrawal_possible", "withdrawal_done") or (
        withdrawable_epoch != FAR_FUTURE_EPOCH and withdrawable_epoch <= head_epoch
    )
    if withdrawable_epoch == FAR_FUTURE_EPOCH:
        return {
            "ready_for_final_balance": ready_for_final_balance,
            "epochs_until_withdrawable": None,
            "withdrawable_slot": None,
            "seconds_until_withdrawable": None,
            "withdrawable_timestamp_s": None,
        }
    epochs_until = max(0, withdrawable_epoch - head_epoch)
    withdrawable_slot = withdrawable_epoch * SLOTS_PER_EPOCH
    seconds_until = max(0, withdrawable_slot - head_slot) * SECONDS_PER_SLOT
    withdrawable_ts = genesis_time + withdrawable_slot * SECONDS_PER_SLOT
    return {
        "ready_for_final_balance": ready_for_final_balance,
        "epochs_until_withdrawable": epochs_until,
        "withdrawable_slot": withdrawable_slot,
        "seconds_until_withdrawable": seconds_until,
        "withdrawable_timestamp_s": withdrawable_ts,
    }


def classify_megapool_unlock_readiness(
    *,
    exiting_validator_count: int,
    resolved_count: int,
    far_future_exit_count: int,
    all_exiting_pubkeys_resolved: bool,
    epochs_until_unlock: int | None,
    seconds_until_unlock: int | None,
    slashed_count: int,
) -> str:
    """Classify one watched Megapool's Beacon unlock readiness using exact pure-integer rules."""
    if exiting_validator_count == 0:
        return "already_unlocked"
    if (
        resolved_count == 0
        or far_future_exit_count > 0
        or epochs_until_unlock is None
        or seconds_until_unlock is None
    ):
        return "unknown_far_future"
    if epochs_until_unlock == 0 and all_exiting_pubkeys_resolved:
        return "ready_now"
    if seconds_until_unlock <= SECONDS_24H:
        return "imminent_lt_24h"
    if seconds_until_unlock <= SECONDS_7D:
        return "near_lt_7d"
    if slashed_count > 0:
        return "delayed_slashed"
    return "delayed_gt_7d"


def megapool_countdown_sort_key(row: Mapping[str, Any]) -> tuple[int, int, int, str]:
    """Return exact soonest-unlock deterministic sort tuple for one Megapool countdown row."""
    readiness = str(row["unlock_readiness"])
    rank = (
        0
        if readiness == "ready_now"
        else 1
        if readiness == "imminent_lt_24h"
        else 2
        if readiness == "near_lt_7d"
        else 3
        if readiness == "delayed_gt_7d"
        else 4
        if readiness == "delayed_slashed"
        else 5
    )
    secs = row["seconds_until_unlock"]
    secs_key = NONE_SECONDS_SORT_SENTINEL if secs is None else int(secs)
    proto = int(str(row["protocol_share_eth_wei"]), 10)
    return (rank, secs_key, -proto, str(row["address"]))


def sort_megapool_countdowns(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return deterministically sorted copy of Megapool countdown rows by soonest unlock."""
    return [dict(item) for item in sorted(rows, key=megapool_countdown_sort_key)]


def worst_case_preflight_requests(
    *,
    validators_to_request: int,
    validator_batch_size: int,
) -> int:
    """Return exact HTTP requests required: genesis + head + ceil(pubkeys / batch_size)."""
    batches = _ceil_div(validators_to_request, validator_batch_size)
    return 2 + batches


def load_verified_exit_unlocks_input(
    path: Path,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[tuple[str, str, int]]]:
    """Fail-closed verify Wave 49 ``oasis.reth-saturn-exit-unlock-probe.v1`` and extract pubkeys."""
    raw = _read_regular_file_bytes(
        path, label="--exit-unlocks-json", max_bytes=MAX_INPUT_FILE_BYTES
    )
    parsed = strict_json_loads(raw)
    if not isinstance(parsed, Mapping) or not verify_saturn_exit_unlock_report(parsed):
        raise ValueError(
            f"--exit-unlocks-json failed fail-closed {SATURN_EXIT_UNLOCKS_SCHEMA} verification: "
            f"{path}"
        )
    prov = parsed["provenance"]
    source_meta: dict[str, Any] = {
        "exit_unlocks_schema": SATURN_EXIT_UNLOCKS_SCHEMA,
        "exit_unlocks_sha256": str(parsed["report_sha256"]),
        "exit_unlocks_block_number": int(prov["block_number"]),
        "exit_unlocks_block_hash": str(prov["block_hash"]),
    }

    watched_raw = parsed["watched_megapools"]
    if len(watched_raw) > MAX_TRACKED_MEGAPOOLS:
        raise ValueError(
            f"watched_megapools count ({len(watched_raw)}) exceeds cap ({MAX_TRACKED_MEGAPOOLS})"
        )

    megapool_specs: list[dict[str, Any]] = []
    pubkey_targets: list[tuple[str, str, int]] = []  # (pubkey_hex, megapool_addr, validator_id)
    seen_pubkeys: set[str] = set()

    for row in watched_raw:
        mp_addr = str(row["address"])
        node_addr = None if row["node_address"] is None else str(row["node_address"])
        exiting_entries = [v for v in row["exiting_validators"] if v["exiting"] is True]
        captured_for_mp: list[tuple[int, str]] = []
        for v in exiting_entries:
            pk = v["pubkey_hex"]
            if pk is None:
                continue
            pk_str = str(pk)
            if pk_str in seen_pubkeys:
                raise ValueError(
                    f"duplicate exiting validator pubkey across watched_megapools: {pk_str}"
                )
            seen_pubkeys.add(pk_str)
            vid = int(v["validator_id"])
            captured_for_mp.append((vid, pk_str))
            pubkey_targets.append((pk_str, mp_addr, vid))

        megapool_specs.append(
            {
                "address": mp_addr,
                "node_address": node_addr,
                "watch_status": str(row["status"]),
                "protocol_share_eth_wei": str(row["protocol_share_eth_wei"]),
                "distributable_balance_wei": str(row["distributable_balance_wei"]),
                "exiting_validator_count": int(row["exiting_validator_count"]),
                "captured_exiting": captured_for_mp,
            }
        )

    return source_meta, megapool_specs, pubkey_targets


# ---------------------------------------------------------------------------
# Ledger-bounded single-shot Eth2 Beacon REST API client
# ---------------------------------------------------------------------------


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


def _sleep_ms(wait_ms: int) -> None:
    if wait_ms <= 0:
        return
    time.sleep((wait_ms + 1) / 1000)


def make_http_request(timeout_s: int = DEFAULT_HTTP_TIMEOUT_S) -> tuple[httpx.Client, HttpRequest]:
    """Create a bounded no-redirect httpx client for GET/POST Eth2 Beacon REST API requests."""
    client = httpx.Client(timeout=timeout_s, follow_redirects=False, trust_env=False)

    def http_request(method: str, url: str, body: bytes | None) -> tuple[int, bytes]:
        if method not in ("GET", "POST"):
            raise MalformedResponse(f"disallowed HTTP method: {method!r}")
        headers = {"Accept": "application/json"}
        if method == "POST":
            headers["Content-Type"] = "application/json"
        with client.stream(
            method,
            url,
            content=body,
            headers=headers,
            follow_redirects=False,
        ) as reply:
            chunks: list[bytes] = []
            size = 0
            for chunk in reply.iter_bytes():
                size += len(chunk)
                if size > MAX_RESPONSE_BYTES:
                    raise MalformedResponse("response exceeds size cap")
                chunks.append(chunk)
            return reply.status_code, b"".join(chunks)

    return client, http_request


class _BeaconProbeClient:
    """Original-ledger bounded Eth2 Beacon REST API lane with single-shot stop & SHA-256."""

    def __init__(
        self,
        ledger_path: Path,
        base_url: str,
        policy: BudgetPolicy,
        http_request: HttpRequest,
        clock: Callable[[], int],
        sleep_ms: Callable[[int], None],
    ) -> None:
        self.ledger_path = ledger_path
        self.base_url = base_url.rstrip("/")
        self.policies = (policy,)
        self.http_request = http_request
        self.clock = clock
        self.sleep_ms = sleep_ms
        self.count = 0
        self.evidence: list[dict[str, Any]] = []

    def used_on_ledger(self) -> int:
        with RpcBudget(self.ledger_path, self.policies, read_only=True) as budget:
            return budget.counts()[SOURCE_ALIAS]

    def remaining_on_ledger(self) -> int:
        return self.policies[0].max_requests - self.used_on_ledger()

    def request_json(
        self,
        stage: str,
        method: str,
        endpoint: str,
        body_obj: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if (method, endpoint) not in _ALLOWED_ENDPOINTS:
            raise BeaconCountdownFault(
                stage,
                "EndpointNotAllowed",
                f"{method} {endpoint}",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if method == "GET" and body_obj is not None:
            raise BeaconCountdownFault(
                stage,
                "InvalidRequest",
                "GET request must not carry a JSON body",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if method == "POST" and body_obj is None:
            raise BeaconCountdownFault(
                stage,
                "InvalidRequest",
                "POST request requires a JSON body",
                requests_used=self.count,
                evidence=self.evidence,
            )

        try:
            while True:
                with RpcBudget(self.ledger_path, self.policies, require_existing=True) as budget:
                    wait = budget.reserve_now(SOURCE_ALIAS, clock=self.clock)
                if not wait:
                    break
                self.sleep_ms(wait)
        except ValueError as exc:
            raise BeaconCountdownFault(
                stage,
                "BudgetRefused",
                str(exc),
                requests_used=self.count,
                evidence=self.evidence,
            ) from exc

        self.count += 1
        call_id = self.count
        body_bytes = None if body_obj is None else canonical_json(body_obj)
        req_hash_input = f"{method} {endpoint}\n".encode() + (body_bytes or b"")
        url = f"{self.base_url}{endpoint}"
        status = 0
        raw = b""
        transport_error: Exception | None = None
        try:
            status, raw = self.http_request(method, url, body_bytes)
        except (httpx.HTTPError, OSError, MalformedResponse) as exc:
            transport_error = exc

        self.evidence.append(
            {
                "id": call_id,
                "stage": stage,
                "method": method,
                "endpoint": endpoint,
                "status_code": status,
                "request_sha256": sha256_hex(req_hash_input),
                "response_sha256": sha256_hex(raw),
            }
        )

        if transport_error is not None:
            raise BeaconCountdownFault(
                stage,
                "TransportError",
                type(transport_error).__name__,
                requests_used=self.count,
                evidence=self.evidence,
            )
        if status == 429:
            raise BeaconCountdownFault(
                stage,
                "RateLimited",
                "HTTP 429",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if status != 200:
            raise BeaconCountdownFault(
                stage,
                "HttpStatus",
                f"HTTP {status}",
                requests_used=self.count,
                evidence=self.evidence,
            )

        try:
            parsed = strict_json_loads(raw)
        except MalformedResponse as exc:
            raise BeaconCountdownFault(
                stage,
                "MalformedResponse",
                str(exc),
                requests_used=self.count,
                evidence=self.evidence,
            ) from exc

        if not isinstance(parsed, dict):
            raise BeaconCountdownFault(
                stage,
                "MalformedResponse",
                "Beacon API response must be a JSON object",
                requests_used=self.count,
                evidence=self.evidence,
            )
        return parsed


# ---------------------------------------------------------------------------
# Beacon response decoders (fail-closed)
# ---------------------------------------------------------------------------


def parse_beacon_genesis(envelope: Mapping[str, Any]) -> tuple[int, str]:
    """Decode and verify Ethereum Mainnet ``/eth/v1/beacon/genesis`` response."""
    data = envelope.get("data")
    if not isinstance(data, dict):
        raise MalformedResponse("genesis.data must be an object")
    genesis_time = _parse_uint64_dec_str(data.get("genesis_time"), "genesis.data.genesis_time")
    genesis_root = _parse_hash32(
        data.get("genesis_validators_root"), "genesis.data.genesis_validators_root"
    )
    if genesis_time != MAINNET_GENESIS_TIME:
        raise MalformedResponse(
            f"unexpected genesis_time {genesis_time} != Mainnet {MAINNET_GENESIS_TIME}"
        )
    if genesis_root != MAINNET_GENESIS_VALIDATORS_ROOT:
        raise MalformedResponse(
            f"unexpected genesis_validators_root {genesis_root} != Mainnet "
            f"{MAINNET_GENESIS_VALIDATORS_ROOT}"
        )
    return genesis_time, genesis_root


def parse_beacon_head_header(
    envelope: Mapping[str, Any], *, genesis_time: int
) -> tuple[str, int, int, int]:
    """Decode ``/eth/v1/beacon/headers/head`` into ``(root, slot, epoch, timestamp_s)``."""
    data = envelope.get("data")
    if not isinstance(data, dict):
        raise MalformedResponse("headers/head.data must be an object")
    if "canonical" in data and data["canonical"] is not True:
        raise MalformedResponse("headers/head.data.canonical must be true")
    head_root = _parse_hash32(data.get("root"), "headers/head.data.root")
    if head_root == ZERO_HASH32:
        raise MalformedResponse("headers/head.data.root must not be zero")
    header = data.get("header")
    if not isinstance(header, dict):
        raise MalformedResponse("headers/head.data.header must be an object")
    message = header.get("message")
    if not isinstance(message, dict):
        raise MalformedResponse("headers/head.data.header.message must be an object")
    head_slot = _parse_uint64_dec_str(message.get("slot"), "headers/head.data.header.message.slot")
    if head_slot > MAX_FINITE_EPOCH * SLOTS_PER_EPOCH:
        raise MalformedResponse(f"head_slot {head_slot} exceeds finite bound")
    head_epoch = head_slot // SLOTS_PER_EPOCH
    head_timestamp_s = genesis_time + head_slot * SECONDS_PER_SLOT
    return head_root, head_slot, head_epoch, head_timestamp_s


def parse_beacon_validators_batch(
    envelope: Mapping[str, Any],
    *,
    requested_pubkeys: Sequence[str],
    state_id: str,
) -> dict[str, dict[str, Any]]:
    """Decode ``POST /eth/v1/beacon/states/{state_id}/validators`` batch fail-closed."""
    if "execution_optimistic" in envelope and type(envelope["execution_optimistic"]) is not bool:
        raise MalformedResponse("validators.execution_optimistic must be a bool")
    if "finalized" in envelope:
        if type(envelope["finalized"]) is not bool:
            raise MalformedResponse("validators.finalized must be a bool")
        if state_id == "finalized" and envelope["finalized"] is not True:
            raise MalformedResponse("finalized state query returned finalized=false")

    data = envelope.get("data")
    if not isinstance(data, list):
        raise MalformedResponse("validators.data must be a list")

    requested_set = set(requested_pubkeys)
    out: dict[str, dict[str, Any]] = {}

    for idx, item in enumerate(data):
        ilabel = f"validators.data[{idx}]"
        if not isinstance(item, dict):
            raise MalformedResponse(f"{ilabel} must be an object")
        beacon_index = _parse_uint64_dec_str(item.get("index"), f"{ilabel}.index")
        if beacon_index > JS_MAX_SAFE_INT:
            raise MalformedResponse(f"{ilabel}.index exceeds JS safe integer bound")
        balance_gwei = _parse_uint64_dec_str(item.get("balance"), f"{ilabel}.balance")
        status = item.get("status")
        if type(status) is not str or status not in KNOWN_BEACON_VALIDATOR_STATUSES:
            raise MalformedResponse(f"{ilabel}.status invalid: {status!r}")

        val = item.get("validator")
        if not isinstance(val, dict):
            raise MalformedResponse(f"{ilabel}.validator must be an object")
        pubkey = _parse_pubkey48(val.get("pubkey"), f"{ilabel}.validator.pubkey")
        if pubkey not in requested_set:
            raise MalformedResponse(f"{ilabel}.validator.pubkey was not requested: {pubkey}")
        if pubkey in out:
            raise MalformedResponse(f"{ilabel}.validator.pubkey duplicate in response: {pubkey}")
        wc = _parse_hash32(
            val.get("withdrawal_credentials"), f"{ilabel}.validator.withdrawal_credentials"
        )
        eff_balance_gwei = _parse_uint64_dec_str(
            val.get("effective_balance"), f"{ilabel}.validator.effective_balance"
        )
        slashed = val.get("slashed")
        if type(slashed) is not bool:
            raise MalformedResponse(f"{ilabel}.validator.slashed must be a strict bool")
        if status in ("active_slashed", "exited_slashed") and slashed is not True:
            raise MalformedResponse(f"{ilabel} status {status!r} conflicts with slashed=False")

        act_epoch = _parse_uint64_dec_str(
            val.get("activation_epoch"), f"{ilabel}.validator.activation_epoch"
        )
        exit_epoch = _parse_uint64_dec_str(val.get("exit_epoch"), f"{ilabel}.validator.exit_epoch")
        withdrawable_epoch = _parse_uint64_dec_str(
            val.get("withdrawable_epoch"), f"{ilabel}.validator.withdrawable_epoch"
        )
        for ep_name, ep_val in (
            ("activation_epoch", act_epoch),
            ("exit_epoch", exit_epoch),
            ("withdrawable_epoch", withdrawable_epoch),
        ):
            if ep_val != FAR_FUTURE_EPOCH and ep_val > MAX_FINITE_EPOCH:
                raise MalformedResponse(f"{ilabel}.validator.{ep_name} exceeds finite bound")

        out[pubkey] = {
            "beacon_index": beacon_index,
            "status": status,
            "balance_gwei": balance_gwei,
            "effective_balance_gwei": eff_balance_gwei,
            "withdrawal_credentials": wc,
            "slashed": slashed,
            "activation_epoch": act_epoch,
            "exit_epoch": exit_epoch,
            "withdrawable_epoch": withdrawable_epoch,
        }
    return out


# ---------------------------------------------------------------------------
# Parameter validation, ledger setup, sealing, and main probe
# ---------------------------------------------------------------------------


def _validate_probe_params(
    *,
    beacon_url: str,
    state_id: str,
    validator_batch_size: int,
    max_requests: int,
    min_interval_ms: int,
    http_timeout_s: int,
) -> str:
    redacted_url = redact_beacon_url(beacon_url)
    if type(state_id) is not str or state_id not in STATE_IDS:
        raise ValueError(f"state_id must be one of {sorted(STATE_IDS)}")
    checks: tuple[tuple[str, object, int, int], ...] = (
        (
            "validator_batch_size",
            validator_batch_size,
            MIN_VALIDATOR_BATCH_SIZE,
            MAX_VALIDATOR_BATCH_SIZE,
        ),
        ("max_requests", max_requests, MIN_MAX_REQUESTS, MAX_MAX_REQUESTS),
        ("min_interval_ms", min_interval_ms, 0, MAX_MIN_INTERVAL_MS),
        ("http_timeout_s", http_timeout_s, MIN_HTTP_TIMEOUT_S, MAX_HTTP_TIMEOUT_S),
    )
    for label, value, low, high in checks:
        if type(value) is not int or not (low <= value <= high):
            raise ValueError(f"{label} must be an integer in {low}..{high}")
    return redacted_url


def _prepare_ledger(*, ledger_path: Path, policy: BudgetPolicy) -> None:
    _reject_symlink_ancestors(ledger_path, "--ledger-path")
    if ledger_path.is_symlink():
        raise ValueError(f"refusing symlink ledger: {ledger_path}")
    if ledger_path.exists():
        if not ledger_path.is_file():
            raise ValueError(f"ledger path is not a regular file: {ledger_path}")
        with RpcBudget(ledger_path, (policy,), require_existing=True):
            pass
    else:
        parent = ledger_path.parent
        if not parent.exists():
            parent.mkdir(parents=True, exist_ok=True)
        _reject_symlink_ancestors(parent, "ledger parent")
        with RpcBudget(ledger_path, (policy,)):
            pass


def seal_beacon_unlock_countdown_report(body: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` over all fields except ``report_sha256``."""
    stripped = {k: v for k, v in body.items() if k != "report_sha256"}
    if _contains_float(stripped):
        raise ValueError("cannot seal report containing floats")
    digest = sha256_hex(canonical_json(stripped))
    return {**stripped, "report_sha256": digest}


def probe_beacon_unlock_countdown(
    *,
    exit_unlocks_json: Path,
    ledger_path: Path,
    beacon_url: str = DEFAULT_BEACON_URL,
    state_id: str = DEFAULT_STATE_ID,
    validator_batch_size: int = DEFAULT_VALIDATOR_BATCH_SIZE,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    min_interval_ms: int = DEFAULT_MIN_INTERVAL_MS,
    http_timeout_s: int = DEFAULT_HTTP_TIMEOUT_S,
    http_request: HttpRequest | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep_ms: Callable[[int], None] = _sleep_ms,
) -> dict[str, Any]:
    """Run bounded read-only Eth2 Beacon validator exit-epoch & UTC unlock countdown probe."""
    redacted_url = _validate_probe_params(
        beacon_url=beacon_url,
        state_id=state_id,
        validator_batch_size=validator_batch_size,
        max_requests=max_requests,
        min_interval_ms=min_interval_ms,
        http_timeout_s=http_timeout_s,
    )
    source_meta, megapool_specs, pubkey_targets = load_verified_exit_unlocks_input(
        exit_unlocks_json
    )

    preflight_needed = worst_case_preflight_requests(
        validators_to_request=len(pubkey_targets),
        validator_batch_size=validator_batch_size,
    )
    if max_requests < preflight_needed:
        raise BeaconCountdownFault(
            "preflight",
            "BudgetRefused",
            f"max_requests ({max_requests}) below worst-case preflight ({preflight_needed})",
            requests_used=0,
            evidence=(),
        )

    policy = BudgetPolicy(SOURCE_ALIAS, max_requests, min_interval_ms)
    _prepare_ledger(ledger_path=ledger_path, policy=policy)

    owned_client: httpx.Client | None = None
    if http_request is None:
        owned_client, active_request = make_http_request(http_timeout_s)
    else:
        active_request = http_request

    client = _BeaconProbeClient(ledger_path, beacon_url, policy, active_request, clock, sleep_ms)
    remaining = client.remaining_on_ledger()
    if remaining < preflight_needed:
        if owned_client is not None:
            owned_client.close()
        raise BeaconCountdownFault(
            "preflight",
            "BudgetRefused",
            f"remaining ledger quota ({remaining}) below worst-case preflight ({preflight_needed})",
            requests_used=0,
            evidence=(),
        )

    pubkey_to_megapool = {pk: mp_addr for pk, mp_addr, _ in pubkey_targets}
    resolved_by_pubkey: dict[str, dict[str, Any]] = {}

    try:
        # Phase 1: Pin Mainnet Beacon genesis.
        genesis_env = client.request_json("genesis", "GET", "/eth/v1/beacon/genesis")
        try:
            genesis_time, genesis_root = parse_beacon_genesis(genesis_env)
        except MalformedResponse as exc:
            raise BeaconCountdownFault(
                "genesis",
                "GenesisMismatch",
                str(exc),
                requests_used=client.count,
                evidence=client.evidence,
            ) from exc

        # Phase 2: Pin current Beacon head slot/epoch/timestamp.
        head_env = client.request_json("head_header", "GET", "/eth/v1/beacon/headers/head")
        try:
            head_root, head_slot, head_epoch, head_timestamp_s = parse_beacon_head_header(
                head_env, genesis_time=genesis_time
            )
        except MalformedResponse as exc:
            raise BeaconCountdownFault(
                "head_header",
                "MalformedResponse",
                str(exc),
                requests_used=client.count,
                evidence=client.evidence,
            ) from exc

        # Phase 3: Batch-query validator states and cross-verify Megapool withdrawal_credentials.
        validators_endpoint = f"/eth/v1/beacon/states/{state_id}/validators"
        ordered_pubkeys = [pk for pk, _, _ in pubkey_targets]
        for offset in range(0, len(ordered_pubkeys), validator_batch_size):
            batch = ordered_pubkeys[offset : offset + validator_batch_size]
            val_env = client.request_json(
                "validators",
                "POST",
                validators_endpoint,
                body_obj={"ids": batch},
            )
            try:
                batch_parsed = parse_beacon_validators_batch(
                    val_env,
                    requested_pubkeys=batch,
                    state_id=state_id,
                )
            except MalformedResponse as exc:
                raise BeaconCountdownFault(
                    "validators",
                    "MalformedResponse",
                    str(exc),
                    requests_used=client.count,
                    evidence=client.evidence,
                ) from exc

            for pk, vrec in batch_parsed.items():
                parent_mp = pubkey_to_megapool[pk]
                if not verify_withdrawal_credentials_for_megapool(
                    vrec["withdrawal_credentials"], parent_mp
                ):
                    raise BeaconCountdownFault(
                        "validators",
                        "WithdrawalCredentialsMismatch",
                        (
                            f"validator {pk} withdrawal_credentials "
                            f"{vrec['withdrawal_credentials']} does not match Megapool {parent_mp}"
                        ),
                        requests_used=client.count,
                        evidence=client.evidence,
                    )
                resolved_by_pubkey[pk] = vrec
    finally:
        if owned_client is not None:
            owned_client.close()

    # Phase 4: Compute exact pure-integer per-validator & per-Megapool unlock countdowns.
    raw_megapools: list[dict[str, Any]] = []
    for spec in megapool_specs:
        mp_addr = spec["address"]
        exiting_cnt = spec["exiting_validator_count"]
        captured_exiting: list[tuple[int, str]] = spec["captured_exiting"]

        val_rows: list[dict[str, Any]] = []
        status_counts_raw: dict[str, int] = {}
        slashed_count = 0
        ready_count = 0
        far_future_count = 0
        total_bal_gwei = 0
        finite_withdrawable_epochs: list[int] = []

        for vid, pk in captured_exiting:
            resolved_rec = resolved_by_pubkey.get(pk)
            if resolved_rec is None:
                continue
            status = str(resolved_rec["status"])
            withdrawable_epoch = int(resolved_rec["withdrawable_epoch"])
            countdown = compute_validator_countdown(
                status=status,
                withdrawable_epoch=withdrawable_epoch,
                head_slot=head_slot,
                head_epoch=head_epoch,
                genesis_time=genesis_time,
            )
            status_counts_raw[status] = status_counts_raw.get(status, 0) + 1
            if resolved_rec["slashed"]:
                slashed_count += 1
            if countdown["ready_for_final_balance"]:
                ready_count += 1
            if withdrawable_epoch == FAR_FUTURE_EPOCH:
                far_future_count += 1
            else:
                finite_withdrawable_epochs.append(withdrawable_epoch)
            total_bal_gwei += int(resolved_rec["balance_gwei"])

            val_rows.append(
                {
                    "validator_id": vid,
                    "pubkey_hex": pk,
                    "beacon_index": int(resolved_rec["beacon_index"]),
                    "status": status,
                    "balance_gwei": str(resolved_rec["balance_gwei"]),
                    "effective_balance_gwei": str(resolved_rec["effective_balance_gwei"]),
                    "withdrawal_credentials": str(resolved_rec["withdrawal_credentials"]),
                    "withdrawal_credentials_verified": True,
                    "slashed": bool(resolved_rec["slashed"]),
                    "activation_epoch": str(resolved_rec["activation_epoch"]),
                    "exit_epoch": str(resolved_rec["exit_epoch"]),
                    "withdrawable_epoch": str(withdrawable_epoch),
                    **countdown,
                }
            )

        val_rows.sort(key=lambda item: int(item["validator_id"]))
        status_counts = {k: status_counts_raw[k] for k in sorted(status_counts_raw)}
        resolved_cnt = len(val_rows)
        all_resolved = resolved_cnt == exiting_cnt

        if exiting_cnt == 0 or resolved_cnt == 0 or far_future_count > 0:
            max_w_epoch: int | None = None
            earliest_slot: int | None = None
            epochs_until_unlock: int | None = None
            seconds_until_unlock: int | None = None
            earliest_ts: int | None = None
        else:
            max_w_epoch = max(finite_withdrawable_epochs)
            earliest_slot = max_w_epoch * SLOTS_PER_EPOCH
            epochs_until_unlock = max(0, max_w_epoch - head_epoch)
            seconds_until_unlock = max(0, earliest_slot - head_slot) * SECONDS_PER_SLOT
            earliest_ts = genesis_time + earliest_slot * SECONDS_PER_SLOT

        readiness = classify_megapool_unlock_readiness(
            exiting_validator_count=exiting_cnt,
            resolved_count=resolved_cnt,
            far_future_exit_count=far_future_count,
            all_exiting_pubkeys_resolved=all_resolved,
            epochs_until_unlock=epochs_until_unlock,
            seconds_until_unlock=seconds_until_unlock,
            slashed_count=slashed_count,
        )

        raw_megapools.append(
            {
                "address": mp_addr,
                "node_address": spec["node_address"],
                "watch_status": spec["watch_status"],
                "protocol_share_eth_wei": spec["protocol_share_eth_wei"],
                "distributable_balance_wei": spec["distributable_balance_wei"],
                "exiting_validator_count": exiting_cnt,
                "exiting_pubkeys_captured": len(captured_exiting),
                "exiting_validators_resolved": resolved_cnt,
                "all_exiting_pubkeys_resolved": all_resolved,
                "status_counts": status_counts,
                "slashed_count": slashed_count,
                "ready_for_final_balance_count": ready_count,
                "far_future_exit_count": far_future_count,
                "total_validator_balance_gwei": str(total_bal_gwei),
                "max_withdrawable_epoch": max_w_epoch,
                "earliest_unlock_slot": earliest_slot,
                "epochs_until_unlock": epochs_until_unlock,
                "seconds_until_unlock": seconds_until_unlock,
                "earliest_unlock_timestamp_s": earliest_ts,
                "unlock_readiness": readiness,
                "validators": val_rows,
            }
        )

    megapools = sort_megapool_countdowns(raw_megapools)

    evidence_list = list(client.evidence)
    evidence_digest = sha256_hex(canonical_json(evidence_list))
    provenance: dict[str, Any] = {
        "chain_id": CHAIN_ID,
        "beacon_url_redacted": redacted_url,
        "state_id": state_id,
        "genesis_time": genesis_time,
        "genesis_validators_root": genesis_root,
        "slots_per_epoch": SLOTS_PER_EPOCH,
        "seconds_per_slot": SECONDS_PER_SLOT,
        "head_slot": head_slot,
        "head_epoch": head_epoch,
        "head_root": head_root,
        "head_timestamp_s": head_timestamp_s,
        **source_meta,
        "validator_batch_size": validator_batch_size,
        "requests_used": client.count,
        "rpc_cost_usd_micros": 0,
        "evidence_count": len(evidence_list),
        "evidence_digest_sha256": evidence_digest,
    }

    summary: dict[str, Any] = {
        "megapools_tracked": len(megapools),
        "validators_requested": len(pubkey_targets),
        "validators_resolved": sum(m["exiting_validators_resolved"] for m in megapools),
        "slashed_validators_total": sum(m["slashed_count"] for m in megapools),
        "ready_for_final_balance_total": sum(m["ready_for_final_balance_count"] for m in megapools),
        "far_future_validators_total": sum(m["far_future_exit_count"] for m in megapools),
        "megapools_ready_now": sum(1 for m in megapools if m["unlock_readiness"] == "ready_now"),
        "megapools_imminent_lt_24h": sum(
            1 for m in megapools if m["unlock_readiness"] == "imminent_lt_24h"
        ),
        "megapools_near_lt_7d": sum(1 for m in megapools if m["unlock_readiness"] == "near_lt_7d"),
        "megapools_delayed_slashed": sum(
            1 for m in megapools if m["unlock_readiness"] == "delayed_slashed"
        ),
        "megapools_delayed_gt_7d": sum(
            1 for m in megapools if m["unlock_readiness"] == "delayed_gt_7d"
        ),
        "megapools_unknown_far_future": sum(
            1 for m in megapools if m["unlock_readiness"] == "unknown_far_future"
        ),
        "total_locked_protocol_share_eth_wei": str(
            sum(
                int(m["protocol_share_eth_wei"], 10)
                for m in megapools
                if m["exiting_validator_count"] > 0
            )
        ),
        "ready_now_protocol_share_eth_wei": str(
            sum(
                int(m["protocol_share_eth_wei"], 10)
                for m in megapools
                if m["unlock_readiness"] == "ready_now"
            )
        ),
        "imminent_24h_protocol_share_eth_wei": str(
            sum(
                int(m["protocol_share_eth_wei"], 10)
                for m in megapools
                if m["unlock_readiness"] == "imminent_lt_24h"
            )
        ),
    }

    report = seal_beacon_unlock_countdown_report(
        {
            "schema": PROBE_SCHEMA,
            "provenance": provenance,
            "summary": summary,
            "megapools": megapools,
            "evidence": evidence_list,
            **_authority_flags(),
        }
    )
    if not verify_beacon_unlock_countdown_report(report):
        raise ValueError(
            "internal self-verification failed on freshly built beacon countdown probe"
        )
    return report


# ---------------------------------------------------------------------------
# Fail-closed verifier
# ---------------------------------------------------------------------------


def _verify_provenance(prov: object, evidence: object) -> tuple[int, int, int, int] | None:
    if not isinstance(prov, Mapping) or set(prov) != _PROVENANCE_KEYS:
        return None
    if type(prov["chain_id"]) is not int or prov["chain_id"] != CHAIN_ID:
        return None
    beacon_url = prov["beacon_url_redacted"]
    if type(beacon_url) is not str or not beacon_url.startswith("https://"):
        return None
    if any(ch.isspace() or ch in "?#@" for ch in beacon_url):
        return None
    state_id = prov["state_id"]
    if type(state_id) is not str or state_id not in STATE_IDS:
        return None
    genesis_time = prov["genesis_time"]
    genesis_root = prov["genesis_validators_root"]
    slots_per_epoch = prov["slots_per_epoch"]
    seconds_per_slot = prov["seconds_per_slot"]
    head_slot = prov["head_slot"]
    head_epoch = prov["head_epoch"]
    head_root = prov["head_root"]
    head_ts = prov["head_timestamp_s"]
    val_batch = prov["validator_batch_size"]
    requests_used = prov["requests_used"]
    rpc_cost = prov["rpc_cost_usd_micros"]
    ev_count = prov["evidence_count"]
    ev_digest = prov["evidence_digest_sha256"]

    if (
        type(genesis_time) is not int
        or genesis_time != MAINNET_GENESIS_TIME
        or genesis_root != MAINNET_GENESIS_VALIDATORS_ROOT
        or type(slots_per_epoch) is not int
        or slots_per_epoch != SLOTS_PER_EPOCH
        or type(seconds_per_slot) is not int
        or seconds_per_slot != SECONDS_PER_SLOT
        or not _is_nonneg_int(head_slot)
        or head_slot > MAX_FINITE_EPOCH * SLOTS_PER_EPOCH
        or not _is_nonneg_int(head_epoch)
        or head_epoch != head_slot // SLOTS_PER_EPOCH
        or not _is_lower_hash32(head_root)
        or head_root == ZERO_HASH32
        or not _is_pos_int(head_ts)
        or head_ts != genesis_time + head_slot * SECONDS_PER_SLOT
        or prov["exit_unlocks_schema"] != SATURN_EXIT_UNLOCKS_SCHEMA
        or not _is_sha256(prov["exit_unlocks_sha256"])
        or not _is_nonneg_int(prov["exit_unlocks_block_number"])
        or not _is_lower_hash32(prov["exit_unlocks_block_hash"])
        or prov["exit_unlocks_block_hash"] == ZERO_HASH32
        or type(val_batch) is not int
        or not (MIN_VALIDATOR_BATCH_SIZE <= val_batch <= MAX_VALIDATOR_BATCH_SIZE)
        or type(requests_used) is not int
        or requests_used < 2
        or type(rpc_cost) is not int
        or rpc_cost != 0
        or type(ev_count) is not int
        or ev_count != requests_used
        or not _is_sha256(ev_digest)
    ):
        return None

    if not isinstance(evidence, list) or len(evidence) != ev_count:
        return None
    expected_id = 1
    expected_val_ep = f"/eth/v1/beacon/states/{state_id}/validators"
    for entry in evidence:
        if not isinstance(entry, Mapping) or set(entry) != _EVIDENCE_ENTRY_KEYS:
            return None
        method = entry["method"]
        endpoint = entry["endpoint"]
        if (
            type(entry["id"]) is not int
            or entry["id"] != expected_id
            or type(entry["stage"]) is not str
            or not entry["stage"].strip()
            or (method, endpoint) not in _ALLOWED_ENDPOINTS
            or (expected_id == 1 and (method, endpoint) != ("GET", "/eth/v1/beacon/genesis"))
            or (expected_id == 2 and (method, endpoint) != ("GET", "/eth/v1/beacon/headers/head"))
            or (expected_id >= 3 and (method, endpoint) != ("POST", expected_val_ep))
            or type(entry["status_code"]) is not int
            or entry["status_code"] != 200
            or not _is_sha256(entry["request_sha256"])
            or not _is_sha256(entry["response_sha256"])
        ):
            return None
        expected_id += 1
    if sha256_hex(canonical_json(evidence)) != ev_digest:
        return None

    return genesis_time, head_slot, head_epoch, val_batch


def _verify_validators_for_megapool(
    validators: object,
    *,
    megapool_addr: str,
    genesis_time: int,
    head_slot: int,
    head_epoch: int,
    seen_pubkeys: set[str],
) -> tuple[dict[str, int], int, int, int, int, list[int]] | None:
    if not isinstance(validators, list):
        return None
    prev_vid = -1
    status_counts: dict[str, int] = {}
    slashed_cnt = 0
    ready_cnt = 0
    far_future_cnt = 0
    total_bal_gwei = 0
    finite_epochs: list[int] = []

    for item in validators:
        if not isinstance(item, Mapping) or set(item) != _VALIDATOR_KEYS:
            return None
        vid = item["validator_id"]
        pk = item["pubkey_hex"]
        b_idx = item["beacon_index"]
        status = item["status"]
        bal_s = item["balance_gwei"]
        eff_s = item["effective_balance_gwei"]
        wc = item["withdrawal_credentials"]
        wc_ok = item["withdrawal_credentials_verified"]
        slashed = item["slashed"]
        act_s = item["activation_epoch"]
        exit_s = item["exit_epoch"]
        w_s = item["withdrawable_epoch"]

        if (
            not _is_nonneg_int(vid)
            or vid >= MAX_VALIDATORS_PER_MEGAPOOL
            or vid <= prev_vid
            or not _is_lower_pubkey48(pk)
            or pk in seen_pubkeys
            or not _is_nonneg_int(b_idx)
            or b_idx > JS_MAX_SAFE_INT
            or type(status) is not str
            or status not in KNOWN_BEACON_VALIDATOR_STATUSES
            or not _is_nonneg_dec_str(bal_s)
            or not _is_nonneg_dec_str(eff_s)
            or not _is_lower_hash32(wc)
            or wc_ok is not True
            or not verify_withdrawal_credentials_for_megapool(wc, megapool_addr)
            or type(slashed) is not bool
            or (status in ("active_slashed", "exited_slashed") and slashed is not True)
            or not _is_nonneg_dec_str(act_s)
            or not _is_nonneg_dec_str(exit_s)
            or not _is_nonneg_dec_str(w_s)
        ):
            return None

        bal_i = int(bal_s, 10)
        eff_i = int(eff_s, 10)
        act_i = int(act_s, 10)
        exit_i = int(exit_s, 10)
        w_i = int(w_s, 10)
        if bal_i > UINT64_MAX or eff_i > UINT64_MAX:
            return None
        for ep_v in (act_i, exit_i, w_i):
            if ep_v > UINT64_MAX or (ep_v != FAR_FUTURE_EPOCH and ep_v > MAX_FINITE_EPOCH):
                return None

        expected_cd = compute_validator_countdown(
            status=status,
            withdrawable_epoch=w_i,
            head_slot=head_slot,
            head_epoch=head_epoch,
            genesis_time=genesis_time,
        )
        for cd_key, cd_val in expected_cd.items():
            if item[cd_key] != cd_val or type(item[cd_key]) is not type(cd_val):
                return None

        prev_vid = vid
        seen_pubkeys.add(pk)
        status_counts[status] = status_counts.get(status, 0) + 1
        if slashed:
            slashed_cnt += 1
        if expected_cd["ready_for_final_balance"]:
            ready_cnt += 1
        if w_i == FAR_FUTURE_EPOCH:
            far_future_cnt += 1
        else:
            finite_epochs.append(w_i)
        total_bal_gwei += bal_i

    ordered_counts = {k: status_counts[k] for k in sorted(status_counts)}
    return ordered_counts, slashed_cnt, ready_cnt, far_future_cnt, total_bal_gwei, finite_epochs


def _verify_body(
    summary: object,
    megapools: object,
    *,
    genesis_time: int,
    head_slot: int,
    head_epoch: int,
    requests_used: int,
    validator_batch_size: int,
) -> bool:
    if not isinstance(summary, Mapping) or set(summary) != _SUMMARY_KEYS:
        return False
    if not isinstance(megapools, list) or len(megapools) > MAX_TRACKED_MEGAPOOLS:
        return False

    seen_addrs: set[str] = set()
    seen_pubkeys: set[str] = set()
    prev_sort: tuple[int, int, int, str] | None = None

    validators_requested = 0
    validators_resolved = 0
    slashed_total = 0
    ready_total = 0
    far_future_total = 0
    ready_now_cnt = 0
    imminent_cnt = 0
    near_cnt = 0
    delayed_slashed_cnt = 0
    delayed_gt_7d_cnt = 0
    unknown_far_future_cnt = 0
    locked_proto_sum = 0
    ready_now_proto_sum = 0
    imminent_proto_sum = 0

    for row in megapools:
        if not isinstance(row, Mapping) or set(row) != _MEGAPOOL_KEYS:
            return False
        addr = row["address"]
        node_addr = row["node_address"]
        watch_status = row["watch_status"]
        proto_s = row["protocol_share_eth_wei"]
        dist_s = row["distributable_balance_wei"]
        exiting_cnt = row["exiting_validator_count"]
        captured_cnt = row["exiting_pubkeys_captured"]
        resolved_cnt = row["exiting_validators_resolved"]
        all_resolved = row["all_exiting_pubkeys_resolved"]
        status_counts = row["status_counts"]
        slashed_cnt = row["slashed_count"]
        ready_cnt = row["ready_for_final_balance_count"]
        far_future_cnt = row["far_future_exit_count"]
        bal_s = row["total_validator_balance_gwei"]
        max_w_epoch = row["max_withdrawable_epoch"]
        earliest_slot = row["earliest_unlock_slot"]
        epochs_until = row["epochs_until_unlock"]
        seconds_until = row["seconds_until_unlock"]
        earliest_ts = row["earliest_unlock_timestamp_s"]
        readiness = row["unlock_readiness"]

        if (
            not _is_lower_addr(addr)
            or addr == ZERO_ADDRESS
            or addr in seen_addrs
            or (
                node_addr is not None
                and (not _is_lower_addr(node_addr) or node_addr == ZERO_ADDRESS)
            )
            or type(watch_status) is not str
            or watch_status not in SATURN_WATCH_STATUSES
            or not _is_nonneg_dec_str(proto_s)
            or not _is_nonneg_dec_str(dist_s)
            or not _is_nonneg_int(exiting_cnt)
            or exiting_cnt > MAX_VALIDATORS_PER_MEGAPOOL
            or not _is_nonneg_int(captured_cnt)
            or not _is_nonneg_int(resolved_cnt)
            or not (0 <= resolved_cnt <= captured_cnt <= exiting_cnt)
            or type(all_resolved) is not bool
            or all_resolved is not (resolved_cnt == exiting_cnt)
            or not isinstance(status_counts, Mapping)
            or not _is_nonneg_int(slashed_cnt)
            or not _is_nonneg_int(ready_cnt)
            or not _is_nonneg_int(far_future_cnt)
            or not _is_nonneg_dec_str(bal_s)
            or type(readiness) is not str
            or readiness not in UNLOCK_READINESS_STATES
        ):
            return False

        proto_wei = int(proto_s, 10)
        dist_wei = int(dist_s, 10)
        if proto_wei > dist_wei:
            return False
        if (watch_status == "exit_locked") != (exiting_cnt > 0):
            return False

        val_checked = _verify_validators_for_megapool(
            row["validators"],
            megapool_addr=addr,
            genesis_time=genesis_time,
            head_slot=head_slot,
            head_epoch=head_epoch,
            seen_pubkeys=seen_pubkeys,
        )
        if val_checked is None:
            return False
        (
            exp_status_counts,
            exp_slashed,
            exp_ready,
            exp_far_future,
            exp_bal_gwei,
            finite_epochs,
        ) = val_checked
        if (
            len(row["validators"]) != resolved_cnt
            or dict(status_counts) != exp_status_counts
            or list(status_counts.keys()) != sorted(exp_status_counts.keys())
            or slashed_cnt != exp_slashed
            or ready_cnt != exp_ready
            or far_future_cnt != exp_far_future
            or int(bal_s, 10) != exp_bal_gwei
        ):
            return False

        if exiting_cnt == 0 or resolved_cnt == 0 or far_future_cnt > 0:
            exp_max_w: int | None = None
            exp_slot: int | None = None
            exp_epochs: int | None = None
            exp_secs: int | None = None
            exp_ts: int | None = None
        else:
            exp_max_w = max(finite_epochs)
            exp_slot = exp_max_w * SLOTS_PER_EPOCH
            exp_epochs = max(0, exp_max_w - head_epoch)
            exp_secs = max(0, exp_slot - head_slot) * SECONDS_PER_SLOT
            exp_ts = genesis_time + exp_slot * SECONDS_PER_SLOT

        for actual, expected in (
            (max_w_epoch, exp_max_w),
            (earliest_slot, exp_slot),
            (epochs_until, exp_epochs),
            (seconds_until, exp_secs),
            (earliest_ts, exp_ts),
        ):
            if actual != expected or type(actual) is not type(expected):
                return False

        exp_readiness = classify_megapool_unlock_readiness(
            exiting_validator_count=exiting_cnt,
            resolved_count=resolved_cnt,
            far_future_exit_count=far_future_cnt,
            all_exiting_pubkeys_resolved=all_resolved,
            epochs_until_unlock=exp_epochs,
            seconds_until_unlock=exp_secs,
            slashed_count=exp_slashed,
        )
        if readiness != exp_readiness:
            return False

        sort_key = megapool_countdown_sort_key(row)
        if prev_sort is not None and not (prev_sort < sort_key):
            return False
        prev_sort = sort_key
        seen_addrs.add(addr)

        validators_requested += captured_cnt
        validators_resolved += resolved_cnt
        slashed_total += exp_slashed
        ready_total += exp_ready
        far_future_total += exp_far_future
        if exiting_cnt > 0:
            locked_proto_sum += proto_wei
        if readiness == "ready_now":
            ready_now_cnt += 1
            ready_now_proto_sum += proto_wei
        elif readiness == "imminent_lt_24h":
            imminent_cnt += 1
            imminent_proto_sum += proto_wei
        elif readiness == "near_lt_7d":
            near_cnt += 1
        elif readiness == "delayed_slashed":
            delayed_slashed_cnt += 1
        elif readiness == "delayed_gt_7d":
            delayed_gt_7d_cnt += 1
        elif readiness == "unknown_far_future":
            unknown_far_future_cnt += 1

    expected_requests = worst_case_preflight_requests(
        validators_to_request=validators_requested,
        validator_batch_size=validator_batch_size,
    )
    if requests_used != expected_requests:
        return False

    expected_summary: dict[str, Any] = {
        "megapools_tracked": len(megapools),
        "validators_requested": validators_requested,
        "validators_resolved": validators_resolved,
        "slashed_validators_total": slashed_total,
        "ready_for_final_balance_total": ready_total,
        "far_future_validators_total": far_future_total,
        "megapools_ready_now": ready_now_cnt,
        "megapools_imminent_lt_24h": imminent_cnt,
        "megapools_near_lt_7d": near_cnt,
        "megapools_delayed_slashed": delayed_slashed_cnt,
        "megapools_delayed_gt_7d": delayed_gt_7d_cnt,
        "megapools_unknown_far_future": unknown_far_future_cnt,
        "total_locked_protocol_share_eth_wei": str(locked_proto_sum),
        "ready_now_protocol_share_eth_wei": str(ready_now_proto_sum),
        "imminent_24h_protocol_share_eth_wei": str(imminent_proto_sum),
    }
    return dict(summary) == expected_summary


def verify_beacon_unlock_countdown_report(payload: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-beacon-unlock-countdown.v1`` reports."""
    if not isinstance(payload, Mapping) or _contains_float(payload):
        return False
    if _has_unlocked_nested_authority(payload):
        return False
    if set(payload) != _REPORT_KEYS:
        return False
    if payload["schema"] != PROBE_SCHEMA:
        return False
    for flag, expected in _authority_flags().items():
        if payload[flag] is not expected:
            return False

    report_sha = payload["report_sha256"]
    if not _is_sha256(report_sha):
        return False
    body = {k: v for k, v in payload.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != report_sha:
        return False

    prov_checked = _verify_provenance(payload["provenance"], payload["evidence"])
    if prov_checked is None:
        return False
    genesis_time, head_slot, head_epoch, val_batch = prov_checked

    return _verify_body(
        payload["summary"],
        payload["megapools"],
        genesis_time=genesis_time,
        head_slot=head_slot,
        head_epoch=head_epoch,
        requests_used=int(payload["provenance"]["requests_used"]),
        validator_batch_size=val_batch,
    )


# ---------------------------------------------------------------------------
# Pure-integer deterministic Markdown formatter (zero floats)
# ---------------------------------------------------------------------------


def _fmt_wei_eth(wei_str: str, *, decimals: int = 6) -> str:
    wei = int(wei_str, 10)
    scale = 10 ** (18 - decimals)
    whole, rem = divmod(wei, WAD)
    frac = rem // scale
    return f"{whole:,}.{frac:0{decimals}d}"


def _fmt_gwei_eth(gwei_str: str, *, decimals: int = 4) -> str:
    gwei = int(gwei_str, 10)
    scale = 10 ** (9 - decimals)
    whole, rem = divmod(gwei, GWEI_PER_ETH)
    frac = rem // scale
    return f"{whole:,}.{frac:0{decimals}d}"


def _fmt_utc(ts_s: int | None) -> str:
    if ts_s is None:
        return "N/A"
    return datetime.fromtimestamp(ts_s, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fmt_countdown_seconds(secs: int | None) -> str:
    if secs is None:
        return "unknown"
    if secs == 0:
        return "0s (ready)"
    days, rem = divmod(secs, SECONDS_24H)
    hours, rem = divmod(rem, 3_600)
    minutes, seconds = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours:02d}h {minutes:02d}m"
    if hours > 0:
        return f"{hours}h {minutes:02d}m"
    if minutes > 0:
        return f"{minutes}m {seconds:02d}s"
    return f"{seconds}s"


def render_beacon_unlock_countdown_markdown(report: Mapping[str, Any]) -> str:
    """Render deterministic zero-float Markdown report for a verified Beacon countdown probe."""
    if not verify_beacon_unlock_countdown_report(report):
        raise ValueError("cannot render Markdown for unverified beacon unlock countdown report")

    prov = report["provenance"]
    s = report["summary"]
    megapools = report["megapools"]

    lines = [
        "# Rocket Pool Saturn-1 Beacon Chain Validator Exit-Epoch & UTC Unlock Countdown",
        "",
        (
            "> **Shadow Read-Only Evidence**: `execution_eligible=false`, "
            "`release_permitted=false`, `promotion_evaluated=false`, "
            "`counts_toward_direct_5bps_gate=false`, `rpc_cost_usd_micros=0`."
        ),
        "",
        "## 1. Beacon Chain & Source Provenance",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Schema | `{report['schema']}` |",
        f"| Report SHA-256 | `{report['report_sha256']}` |",
        f"| Chain ID | `{prov['chain_id']}` |",
        f"| Beacon API Endpoint (Redacted) | `{prov['beacon_url_redacted']}` |",
        f"| State ID | `{prov['state_id']}` |",
        (
            f"| Genesis Time / Root | `{prov['genesis_time']}` "
            f"(`{_fmt_utc(prov['genesis_time'])}`) / `{prov['genesis_validators_root']}` |"
        ),
        (
            f"| Head Slot / Epoch | `{prov['head_slot']:,}` / `{prov['head_epoch']:,}` "
            f"(`{_fmt_utc(prov['head_timestamp_s'])}`) |"
        ),
        f"| Head Root | `{prov['head_root']}` |",
        (
            f"| Source Exit-Unlocks Probe | `{prov['exit_unlocks_schema']}` @ block "
            f"`{prov['exit_unlocks_block_number']:,}` (`{prov['exit_unlocks_sha256'][:12]}...`) |"
        ),
        (
            f"| Batch Size / Requests / Cost | `{prov['validator_batch_size']}` / "
            f"`{prov['requests_used']}` calls (`{prov['rpc_cost_usd_micros']}` USD micros) |"
        ),
        f"| Evidence Digest SHA-256 | `{prov['evidence_digest_sha256']}` |",
        "",
        "## 2. Unlock Countdown Summary",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Megapools Tracked | `{s['megapools_tracked']:,}` |",
        (
            f"| Exiting Validators Requested / Resolved | "
            f"`{s['validators_requested']:,}` / `{s['validators_resolved']:,}` |"
        ),
        (
            f"| Ready for Final Balance / Slashed / Far-Future | "
            f"`{s['ready_for_final_balance_total']:,}` / "
            f"`{s['slashed_validators_total']:,}` / `{s['far_future_validators_total']:,}` |"
        ),
        (
            f"| Readiness Breakdown (Ready / <24h / <7d / >7d / Slashed / Unknown) | "
            f"`{s['megapools_ready_now']:,}` / `{s['megapools_imminent_lt_24h']:,}` / "
            f"`{s['megapools_near_lt_7d']:,}` / `{s['megapools_delayed_gt_7d']:,}` / "
            f"`{s['megapools_delayed_slashed']:,}` / `{s['megapools_unknown_far_future']:,}` |"
        ),
        (
            f"| Total Locked Protocol Share ETH | "
            f"`{_fmt_wei_eth(s['total_locked_protocol_share_eth_wei'])} ETH` |"
        ),
        (
            f"| Ready-Now / Imminent (<24h) Protocol Share ETH | "
            f"`{_fmt_wei_eth(s['ready_now_protocol_share_eth_wei'])} ETH` / "
            f"`{_fmt_wei_eth(s['imminent_24h_protocol_share_eth_wei'])} ETH` |"
        ),
        "",
        "## 3. Tracked Megapools (Ranked by Soonest Beacon Unlock)",
        "",
    ]

    if megapools:
        lines.extend(
            [
                (
                    "| Rank | Readiness | Megapool | Resolved / Exiting | Slashed | "
                    "Max Withdrawable Epoch | Countdown | Earliest Unlock (UTC) | "
                    "Protocol Share | Validator Balance |"
                ),
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for rank, mp in enumerate(megapools, start=1):
            max_ep = (
                "N/A"
                if mp["max_withdrawable_epoch"] is None
                else f"{mp['max_withdrawable_epoch']:,}"
            )
            lines.append(
                f"| {rank} | `{mp['unlock_readiness']}` | `{mp['address']}` | "
                f"`{mp['exiting_validators_resolved']:,}/{mp['exiting_validator_count']:,}` | "
                f"`{mp['slashed_count']:,}` | `{max_ep}` | "
                f"`{_fmt_countdown_seconds(mp['seconds_until_unlock'])}` | "
                f"`{_fmt_utc(mp['earliest_unlock_timestamp_s'])}` | "
                f"`{_fmt_wei_eth(mp['protocol_share_eth_wei'])} ETH` | "
                f"`{_fmt_gwei_eth(mp['total_validator_balance_gwei'])} ETH` |"
            )
    else:
        lines.append("_No Megapools tracked._")

    lines.extend(["", "## 4. Per-Validator Beacon Status & Withdrawal Countdown", ""])
    any_vals = any(mp["validators"] for mp in megapools)
    if any_vals:
        lines.extend(
            [
                (
                    "| Megapool | Val ID | Beacon Index | Status | Slashed | "
                    "Exit Epoch | Withdrawable Epoch | Countdown | Ready | Balance |"
                ),
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for mp in megapools:
            mp_addr = mp["address"]
            for v in mp["validators"]:
                exit_ep = (
                    "FAR_FUTURE"
                    if int(v["exit_epoch"], 10) == FAR_FUTURE_EPOCH
                    else f"{int(v['exit_epoch'], 10):,}"
                )
                w_ep = (
                    "FAR_FUTURE"
                    if int(v["withdrawable_epoch"], 10) == FAR_FUTURE_EPOCH
                    else f"{int(v['withdrawable_epoch'], 10):,}"
                )
                lines.append(
                    f"| `{mp_addr}` | `{v['validator_id']}` | `{v['beacon_index']:,}` | "
                    f"`{v['status']}` | `{v['slashed']}` | `{exit_ep}` | `{w_ep}` | "
                    f"`{_fmt_countdown_seconds(v['seconds_until_withdrawable'])}` | "
                    f"`{v['ready_for_final_balance']}` | "
                    f"`{_fmt_gwei_eth(v['balance_gwei'])} ETH` |"
                )
    else:
        lines.append("_No exiting validators resolved from Beacon API._")

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Bounded read-only Ethereum Mainnet Beacon Chain validator exit-epoch & "
            "UTC unlock countdown probe for Rocket Pool Saturn-1 Megapools."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--exit-unlocks-json",
        type=Path,
        required=True,
        help="Sealed Wave 49 oasis.reth-saturn-exit-unlock-probe.v1 JSON report.",
    )
    parser.add_argument(
        "--ledger-path",
        type=Path,
        required=True,
        help="Original SQLite RpcBudget ledger path (reserved before I/O, never refunded).",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        required=True,
        help="New output path for sealed canonical JSON report (refuses overwrite & symlinks).",
    )
    parser.add_argument(
        "--output-md",
        type=Path,
        default=None,
        help="Optional new output path for deterministic zero-float Markdown report.",
    )
    parser.add_argument(
        "--beacon-url",
        default=DEFAULT_BEACON_URL,
        help=f"Plain HTTPS Mainnet Eth2 Beacon REST API base URL (default {DEFAULT_BEACON_URL}).",
    )
    parser.add_argument(
        "--state-id",
        choices=("finalized", "head"),
        default=DEFAULT_STATE_ID,
        help=f"Beacon state identifier for validator queries (default {DEFAULT_STATE_ID}).",
    )
    parser.add_argument(
        "--validator-batch-size",
        type=int,
        default=DEFAULT_VALIDATOR_BATCH_SIZE,
        help=(
            f"Validator pubkeys per Beacon POST batch ({MIN_VALIDATOR_BATCH_SIZE}.."
            f"{MAX_VALIDATOR_BATCH_SIZE}, default {DEFAULT_VALIDATOR_BATCH_SIZE})."
        ),
    )
    parser.add_argument(
        "--max-requests",
        type=int,
        default=DEFAULT_MAX_REQUESTS,
        help=(
            f"Cumulative Beacon API request budget cap ({MIN_MAX_REQUESTS}.."
            f"{MAX_MAX_REQUESTS}, default {DEFAULT_MAX_REQUESTS})."
        ),
    )
    parser.add_argument(
        "--min-interval-ms",
        type=int,
        default=DEFAULT_MIN_INTERVAL_MS,
        help=(
            f"Minimum integer millisecond interval between requests "
            f"(0..{MAX_MIN_INTERVAL_MS}, default {DEFAULT_MIN_INTERVAL_MS})."
        ),
    )
    parser.add_argument(
        "--http-timeout-s",
        type=int,
        default=DEFAULT_HTTP_TIMEOUT_S,
        help=(
            f"HTTP request timeout in seconds ({MIN_HTTP_TIMEOUT_S}..{MAX_HTTP_TIMEOUT_S}, "
            f"default {DEFAULT_HTTP_TIMEOUT_S})."
        ),
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    http_request: HttpRequest | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep_ms: Callable[[int], None] = _sleep_ms,
) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        _preflight_exclusive_output(args.output_json, "--output-json")
        out_resolved = args.output_json.resolve(strict=False)
        ledger_resolved = args.ledger_path.resolve(strict=False)
        src_resolved = args.exit_unlocks_json.resolve(strict=False)
        if out_resolved in (ledger_resolved, src_resolved):
            raise ValueError("--output-json must differ from --ledger-path and --exit-unlocks-json")
        if args.output_md is not None:
            md_resolved = args.output_md.resolve(strict=False)
            if md_resolved in (out_resolved, ledger_resolved, src_resolved):
                raise ValueError(
                    "--output-md must differ from --output-json, --ledger-path, "
                    "and --exit-unlocks-json"
                )
            _preflight_exclusive_output(args.output_md, "--output-md")

        report = probe_beacon_unlock_countdown(
            exit_unlocks_json=args.exit_unlocks_json,
            ledger_path=args.ledger_path,
            beacon_url=args.beacon_url,
            state_id=args.state_id,
            validator_batch_size=args.validator_batch_size,
            max_requests=args.max_requests,
            min_interval_ms=args.min_interval_ms,
            http_timeout_s=args.http_timeout_s,
            http_request=http_request,
            clock=clock,
            sleep_ms=sleep_ms,
        )
        markdown_text = (
            render_beacon_unlock_countdown_markdown(report) if args.output_md is not None else None
        )
        write_exclusive_canonical_json(args.output_json, report)
        if args.output_md is not None and markdown_text is not None:
            write_exclusive_markdown(args.output_md, markdown_text)
    except BeaconCountdownFault as exc:
        print(
            f"beacon countdown fault ({exc.stage}/{exc.error_type}): {exc.detail}",
            file=sys.stderr,
        )
        return 1
    except (OSError, ValueError, TypeError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    prov = report["provenance"]
    s = report["summary"]
    print(
        json.dumps(
            {
                "schema": report["schema"],
                "output_json": str(args.output_json),
                "output_md": None if args.output_md is None else str(args.output_md),
                "head_slot": prov["head_slot"],
                "head_epoch": prov["head_epoch"],
                "head_timestamp_s": prov["head_timestamp_s"],
                "requests_used": prov["requests_used"],
                "megapools_tracked": s["megapools_tracked"],
                "validators_requested": s["validators_requested"],
                "validators_resolved": s["validators_resolved"],
                "slashed_validators_total": s["slashed_validators_total"],
                "ready_for_final_balance_total": s["ready_for_final_balance_total"],
                "megapools_ready_now": s["megapools_ready_now"],
                "megapools_imminent_lt_24h": s["megapools_imminent_lt_24h"],
                "total_locked_protocol_share_eth_wei": s["total_locked_protocol_share_eth_wei"],
                "ready_now_protocol_share_eth_wei": s["ready_now_protocol_share_eth_wei"],
                "report_sha256": report["report_sha256"],
                **_authority_flags(),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
