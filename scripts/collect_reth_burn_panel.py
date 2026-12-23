"""Collect a ledger-bounded, read-only historical Rocket Pool rETH burn panel (Ethereum).

Observation only: no keys, no signing, no state changes. Every JSON-RPC request is reserved
on a fresh original SQLite ``RpcBudget`` ledger before I/O and never refunded. The first HTTP
non-200, HTTP 429, JSON-RPC error, transport failure, or malformed response stops the run
one-shot and writes a partial panel with ``fault`` set. The optional ``debug_traceTransaction``
probe is the final request, so its refusal is recorded as ``unsupported`` rather than a fault.

Raw request and response bytes are retained per call under ``rpc/`` with SHA-256 digests.
"""

import argparse
import json
import re
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, NamedTuple, NoReturn
from urllib.parse import urlsplit

import httpx
from eth_hash.auto import keccak

from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

SCHEMA = "oasis.reth-burn-panel.v1"
CHAIN_ID = 1
DEFAULT_RPC_URL = "https://ethereum-rpc.publicnode.com"
SOURCE_ALIAS = "publicnode"
RETH_ADDRESS = "0xae78736cd615f374d3085123a210448e74fc6393"
TRACKED_BURNER = "0x000000003f645570b6f04a9db0f0623c96a2b081"
TOKENS_BURNED_TOPIC0 = "0x" + keccak(b"TokensBurned(address,uint256,uint256,uint256)").hex()
TRACE_CONFIG: dict[str, object] = {
    "tracer": "callTracer",
    "timeout": "5s",
    "tracerConfig": {"onlyTopCall": False},
}
FEE_HISTORY_MAX_BLOCKS = 1024
DEFAULT_LOOKBACK_BLOCKS = 50_400
MAX_WINDOW_BLOCKS = 1_000_000
MAX_CONFIRMATIONS = 10_000
TRACKED_MIN_RECEIPTS = 20
MAX_RESPONSE_BYTES = 64 * 1024 * 1024
LEDGER_NAME = "original.sqlite3"
PANEL_NAME = "panel.json"
ALLOWED_METHODS = frozenset(
    {
        "eth_getBlockByNumber",
        "eth_getLogs",
        "eth_feeHistory",
        "eth_getTransactionReceipt",
        "debug_traceTransaction",
    }
)

HttpPost = Callable[[str, bytes], tuple[int, bytes]]

_QTY = re.compile(r"0x[0-9a-fA-F]{1,64}")
_HASH32 = re.compile(r"0x[0-9a-fA-F]{64}")
_ADDR = re.compile(r"0x[0-9a-fA-F]{40}")
_METHOD_SAFE = re.compile(r"[A-Za-z_]{1,48}")


class MalformedResponse(ValueError):
    """A provider response failed structural or semantic validation."""


class CollectorFault(Exception):
    """One-shot stop condition; carries the panel ``fault`` fields."""

    def __init__(self, stage: str, error_type: str, detail: str) -> None:
        super().__init__(f"{stage}: {error_type}: {detail}")
        self.stage, self.error_type, self.detail = stage, error_type, detail

    def as_dict(self) -> dict[str, str]:
        return {"stage": self.stage, "error_type": self.error_type, "detail": self.detail}


# --------------------------------------------------------------------------- validation


def _malformed(message: str) -> NoReturn:
    raise MalformedResponse(message)


def _qty(value: object, label: str) -> int:
    if not isinstance(value, str) or _QTY.fullmatch(value) is None:
        _malformed(f"{label} must be a hex quantity")
    return int(value, 16)


def _hash32(value: object, label: str) -> str:
    if not isinstance(value, str) or _HASH32.fullmatch(value) is None:
        _malformed(f"{label} must be a 32-byte hex string")
    return value.lower()


def _address(value: object, label: str) -> str:
    if not isinstance(value, str) or _ADDR.fullmatch(value) is None:
        _malformed(f"{label} must be a 20-byte hex address")
    return value.lower()


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            _malformed("duplicate JSON field")
        result[key] = value
    return result


def _reject_constant(_: str) -> NoReturn:
    _malformed("nonstandard JSON number")


def _reject_float(_: str) -> NoReturn:
    _malformed("floating-point JSON number")


class JsonFloatToken(str):
    """Opaque marker for a JSON float; never converted to a number or used in accounting."""

    __slots__ = ()


def _strict_json(raw: bytes, *, allow_float: bool = False) -> object:
    try:
        return json.loads(
            raw,
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_constant,
            parse_float=JsonFloatToken if allow_float else _reject_float,
        )
    except MalformedResponse:
        raise
    except (ValueError, UnicodeDecodeError) as exc:
        raise MalformedResponse(f"invalid JSON: {type(exc).__name__}") from exc


def validate_rpc_url(url: str) -> str:
    """Accept only a plain https URL without credentials, query, or fragment."""
    if not isinstance(url, str) or not url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ValueError("RPC URL must be a non-empty string without whitespace")
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise ValueError("RPC URL must use https")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError("RPC URL must not contain userinfo")
    if parts.query or "?" in url:
        raise ValueError("RPC URL must not contain a query")
    if parts.fragment or "#" in url:
        raise ValueError("RPC URL must not contain a fragment")
    if not parts.hostname:
        raise ValueError("RPC URL must contain a host")
    _ = parts.port  # raises ValueError on an invalid port
    return url


# --------------------------------------------------------------------------- pure helpers


def decode_tokens_burned_log(log: object) -> dict[str, Any]:
    """Decode one rETH ``TokensBurned`` log; reject removed, foreign, or malformed logs."""
    if not isinstance(log, dict):
        _malformed("log must be an object")
    if "removed" in log and log["removed"] is not False:
        _malformed("removed (reorged) log rejected")
    if _address(log.get("address"), "log.address") != RETH_ADDRESS:
        _malformed("log address is not rETH")
    topics = log.get("topics")
    if not isinstance(topics, list) or len(topics) != 2:
        _malformed("TokensBurned log must have exactly two topics")
    if _hash32(topics[0], "topic0") != TOKENS_BURNED_TOPIC0:
        _malformed("log topic0 is not TokensBurned")
    topic1 = _hash32(topics[1], "topic1")
    if topic1[2:26] != "0" * 24:
        _malformed("burner topic has nonzero high bytes")
    data = log.get("data")
    if not isinstance(data, str) or re.fullmatch(r"0x[0-9a-fA-F]{192}", data) is None:
        _malformed("TokensBurned data must be three 32-byte words")
    words = [int(data[2 + 64 * i : 2 + 64 * (i + 1)], 16) for i in range(3)]
    return {
        "block_number": _qty(log.get("blockNumber"), "log.blockNumber"),
        "block_hash": _hash32(log.get("blockHash"), "log.blockHash"),
        "tx_hash": _hash32(log.get("transactionHash"), "log.transactionHash"),
        "tx_index": _qty(log.get("transactionIndex"), "log.transactionIndex"),
        "log_index": _qty(log.get("logIndex"), "log.logIndex"),
        "burner": "0x" + topic1[26:],
        "reth_wei": words[0],
        "eth_wei": words[1],
        "time": words[2],
    }


def plan_fee_windows(burn_blocks: Sequence[int], to_block: int) -> list[tuple[int, int]]:
    """Return ``(oldest, count)`` windows covering only blocks that contain burns."""
    windows: list[tuple[int, int]] = []
    covered_until = -1
    for block in sorted(set(burn_blocks)):
        if block <= covered_until:
            continue
        end = min(block + FEE_HISTORY_MAX_BLOCKS - 1, to_block)
        if end < block:
            raise ValueError("burn block beyond panel range")
        windows.append((block, end - block + 1))
        covered_until = end
    return windows


def map_fee_history(result: object, oldest: int, count: int) -> dict[int, int]:
    """Map ``baseFeePerGas[i]`` to ``oldestBlock + i`` for the requested ``count`` blocks.

    The trailing entry for ``newest + 1`` is a projection and is deliberately not mapped.
    """
    if not isinstance(result, dict):
        _malformed("feeHistory result must be an object")
    reported = _qty(result.get("oldestBlock"), "oldestBlock")
    if reported != oldest:
        _malformed(f"feeHistory oldestBlock {reported} != requested {oldest}")
    fees = result.get("baseFeePerGas")
    if not isinstance(fees, list) or len(fees) < count:
        _malformed("feeHistory baseFeePerGas shorter than requested window")
    return {oldest + i: _qty(fees[i], "baseFeePerGas") for i in range(count)}


def _spread(items: Sequence[str], k: int) -> list[str]:
    n = len(items)
    if k <= 0 or n == 0:
        return []
    if k >= n:
        return list(items)
    if k == 1:
        return [items[(n - 1) // 2]]
    return [items[i * (n - 1) // (k - 1)] for i in range(k)]


def select_receipt_sample(
    burns: Sequence[dict[str, Any]], max_receipts: int, tracked: str = TRACKED_BURNER
) -> list[str]:
    """Deterministic stratified receipt sample of unique tx hashes, in burn order."""
    if max_receipts <= 0 or not burns:
        return []
    ordered = sorted(burns, key=lambda b: (b["block_number"], b["log_index"]))
    position: dict[str, int] = {}
    groups: dict[str, list[str]] = {}
    for burn in ordered:
        tx_hash = burn["tx_hash"]
        position.setdefault(tx_hash, len(position))
        txs = groups.setdefault(burn["burner"], [])
        if tx_hash not in txs:
            txs.append(tx_hash)
    burners = sorted(groups, key=lambda a: (a != tracked, a))
    quota = -(-max_receipts // len(burners))
    chosen: list[str] = []
    seen: set[str] = set()

    def take(tx_hash: str) -> None:
        if tx_hash not in seen and len(chosen) < max_receipts:
            seen.add(tx_hash)
            chosen.append(tx_hash)

    def round_robin(columns: list[list[str]]) -> None:
        depth = max((len(col) for col in columns), default=0)
        for i in range(depth):
            for col in columns:
                if i < len(col):
                    take(col[i])

    if tracked in groups:
        floor = min(TRACKED_MIN_RECEIPTS, max_receipts)
        for tx_hash in _spread(groups[tracked], max(quota, floor)):
            take(tx_hash)
    others = [a for a in burners if a != tracked]
    round_robin([_spread(groups[a], quota) for a in others])
    round_robin([[h for h in groups[a] if h not in seen] for a in burners])
    return sorted(chosen, key=position.__getitem__)


def coinbase_transfer_wei(frame: object, miner: str) -> int:
    """Sum successful CALL value transfers to ``miner`` in a callTracer tree."""
    total = 0
    stack: list[object] = [frame]
    while stack:
        node = stack.pop()
        if not isinstance(node, dict):
            _malformed("callTracer frame must be an object")
        if node.get("error"):
            continue  # reverted frames transfer nothing, including their subtrees
        kind = node.get("type")
        if kind == "CALL" and isinstance(node.get("to"), str) and node["to"].lower() == miner:
            value = node.get("value")
            total += 0 if value is None else _qty(value, "call.value")
        children = node.get("calls", [])
        if not isinstance(children, list):
            _malformed("callTracer calls must be a list")
        stack.extend(reversed(children))
    return total


def build_panel(fields: dict[str, Any]) -> dict[str, Any]:
    """Return the panel with ``panel_sha256`` over the canonical JSON of all other fields."""
    panel = {key: value for key, value in fields.items() if key != "panel_sha256"}
    panel["panel_sha256"] = sha256_hex(canonical_json(panel))
    return panel


# --------------------------------------------------------------------------- transport


def make_http_post(timeout_s: float = 30.0) -> HttpPost:
    """Return a bounded https poster: no redirects, capped response size."""
    client = httpx.Client(timeout=timeout_s, follow_redirects=False)

    def http_post(url: str, body: bytes) -> tuple[int, bytes]:
        with client.stream(
            "POST", url, content=body, headers={"Content-Type": "application/json"}
        ) as reply:
            chunks: list[bytes] = []
            size = 0
            for chunk in reply.iter_bytes():
                size += len(chunk)
                if size > MAX_RESPONSE_BYTES:
                    raise MalformedResponse("response exceeds size cap")
                chunks.append(chunk)
            return reply.status_code, b"".join(chunks)

    return http_post


# --------------------------------------------------------------------------- collector


class _Rpc:
    """Ledger-reserved JSON-RPC lane that retains raw bytes and evidence per call."""

    def __init__(
        self,
        root: Path,
        url: str,
        policy: BudgetPolicy,
        http_post: HttpPost,
        clock: Callable[[], int],
        sleep: Callable[[float], None],
    ) -> None:
        self.root, self.url, self.policies = root, url, (policy,)
        self.http_post, self.clock, self.sleep = http_post, clock, sleep
        self.count = 0
        self.evidence: list[dict[str, Any]] = []
        # Retained 200 responses from an earlier faulted run on this same ledger, keyed by
        # (method, canonical params). Replays spend no budget and add no new evidence.
        self.replay: dict[tuple[str, bytes], tuple[int, bytes]] = {}
        self.replayed = 0

    def used(self) -> int:
        with RpcBudget(self.root / LEDGER_NAME, self.policies, read_only=True) as budget:
            return budget.counts()[SOURCE_ALIAS]

    def remaining(self) -> int:
        return self.policies[0].max_requests - self.used()

    def call(
        self, stage: str, method: str, params: list[object], *, allow_float: bool = False
    ) -> object:
        if method not in ALLOWED_METHODS or _METHOD_SAFE.fullmatch(method) is None:
            raise CollectorFault(stage, "MethodNotAllowed", method)
        cached = self.replay.pop((method, canonical_json(params)), None)
        if cached is not None:
            self.replayed += 1
            return self._decode(stage, cached[1], cached[0], allow_float=allow_float)
        try:
            while True:
                with RpcBudget(
                    self.root / LEDGER_NAME, self.policies, require_existing=True
                ) as budget:
                    wait = budget.reserve_now(SOURCE_ALIAS, clock=self.clock)
                if not wait:
                    break
                self.sleep(wait / 1000 + 0.001)
        except ValueError as exc:
            raise CollectorFault(stage, "BudgetRefused", str(exc)) from exc
        self.count += 1
        call_id = self.count
        name = f"{call_id:03d}-{method}"
        body = canonical_json({"jsonrpc": "2.0", "id": call_id, "method": method, "params": params})
        request_path = f"rpc/{name}.request"
        response_path = f"rpc/{name}.response"
        (self.root / request_path).write_bytes(body)
        status, raw, transport_error = 0, b"", None
        try:
            status, raw = self.http_post(self.url, body)
        except (httpx.HTTPError, OSError, MalformedResponse) as exc:
            transport_error = exc
        (self.root / response_path).write_bytes(raw)
        self.evidence.append(
            {
                "id": call_id,
                "method": method,
                "status_code": status,
                "request_sha256": sha256_hex(body),
                "response_sha256": sha256_hex(raw),
                "request_path": request_path,
                "response_path": response_path,
            }
        )
        if transport_error is not None:
            raise CollectorFault(stage, "TransportError", type(transport_error).__name__)
        if status == 429:
            raise CollectorFault(stage, "RateLimited", "HTTP 429")
        if status != 200:
            raise CollectorFault(stage, "HttpStatus", f"HTTP {status}")
        return self._decode(stage, raw, call_id, allow_float=allow_float)

    def _decode(self, stage: str, raw: bytes, call_id: int, *, allow_float: bool) -> object:
        try:
            envelope = _strict_json(raw, allow_float=allow_float)
        except MalformedResponse as exc:
            raise CollectorFault(stage, "MalformedResponse", str(exc)) from exc
        if not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0":
            raise CollectorFault(stage, "MalformedResponse", "not a JSON-RPC 2.0 object")
        if envelope.get("id") != call_id:
            raise CollectorFault(stage, "MalformedResponse", "JSON-RPC id mismatch")
        if "error" in envelope:
            error = envelope["error"]
            code = error.get("code") if isinstance(error, dict) else None
            raise CollectorFault(stage, "JsonRpcError", f"code {code!r}")
        if "result" not in envelope:
            raise CollectorFault(stage, "MalformedResponse", "missing result")
        return envelope["result"]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


def collect(
    out_dir: Path,
    *,
    rpc_url: str = DEFAULT_RPC_URL,
    lookback_blocks: int | None = None,
    from_block: int | None = None,
    to_block: int | Literal["latest"] | None = None,
    confirmations: int = 0,
    max_window_blocks: int | None = None,
    logs_chunk_blocks: int = 2_000,
    max_receipts: int = 120,
    max_requests: int = 260,
    min_interval_ms: int = 150,
    probe_trace: bool = False,
    resume: bool = False,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], datetime] = _utc_now,
) -> dict[str, Any]:
    """Collect the panel into a fresh ``out_dir`` and return it (also written to disk).

    The block window is either ``lookback_blocks`` ending at the confirmed tip, or an explicit
    ``[from_block, to_block]`` where ``to_block=None`` means the observed head minus
    ``confirmations`` (the head is still pinned in the panel). ``max_window_blocks`` keeps only
    the oldest slice of a larger window so a caller can continue it later without gaps.
    """
    validate_rpc_url(rpc_url)
    if from_block is None:
        if to_block is not None:
            raise ValueError("to_block requires from_block")
        if lookback_blocks is None:
            lookback_blocks = DEFAULT_LOOKBACK_BLOCKS
    elif lookback_blocks is not None:
        raise ValueError("lookback_blocks and from_block are mutually exclusive")
    resolved_to_block: int | None = None if to_block == "latest" else to_block
    checks: list[tuple[str, object, int, int]] = [
        ("logs_chunk_blocks", logs_chunk_blocks, 1, 100_000),
        ("max_receipts", max_receipts, 0, 10_000),
        ("confirmations", confirmations, 0, MAX_CONFIRMATIONS),
    ]
    if lookback_blocks is not None:
        checks.append(("lookback_blocks", lookback_blocks, 1, MAX_WINDOW_BLOCKS))
    if from_block is not None:
        checks.append(("from_block", from_block, 0, 2**63 - 1))
    if resolved_to_block is not None:
        checks.append(("to_block", resolved_to_block, 0, 2**63 - 1))
    if max_window_blocks is not None:
        checks.append(("max_window_blocks", max_window_blocks, 1, MAX_WINDOW_BLOCKS))
    for label, value, low, high in checks:
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{label} must be an integer in {low}..{high}")
    if from_block is not None and resolved_to_block is not None:
        if resolved_to_block < from_block:
            raise ValueError("to_block must be >= from_block")
        if resolved_to_block - from_block + 1 > MAX_WINDOW_BLOCKS:
            raise ValueError(f"block window exceeds {MAX_WINDOW_BLOCKS} blocks")
    policy = BudgetPolicy(SOURCE_ALIAS, max_requests, min_interval_ms)
    if resume:
        rpc = _prepare_resume(
            out_dir, rpc_url, policy, http_post or make_http_post(), clock, sleep, now
        )
    else:
        if out_dir.exists() and (not out_dir.is_dir() or any(out_dir.iterdir())):
            raise FileExistsError(f"output directory must be new or empty: {out_dir}")
        (out_dir / "rpc").mkdir(parents=True, exist_ok=True)
        ledger = out_dir / LEDGER_NAME
        if ledger.exists():
            raise FileExistsError("refusing to reuse an existing RPC ledger")
        with RpcBudget(ledger, (policy,)):
            pass
        rpc = _Rpc(out_dir, rpc_url, policy, http_post or make_http_post(), clock, sleep)

    state: dict[str, Any] = {
        "head_block": None,
        "head_block_hash": None,
        "from_block": None,
        "to_block": None,
    }
    burns: list[dict[str, Any]] = []
    base_fees: dict[int, int] = {}
    receipts: list[dict[str, Any]] = []
    trace_probe: dict[str, Any] = {
        "status": "skipped",
        "tx_hash": None,
        "coinbase_transfer_wei": None,
        "detail": "trace probe not requested",
    }
    fault: dict[str, str] | None = None
    retrieved_at = now()
    try:
        _collect_steps(
            rpc,
            state,
            burns,
            base_fees,
            receipts,
            trace_probe,
            window=_Window(
                lookback_blocks, from_block, resolved_to_block, confirmations, max_window_blocks
            ),
            logs_chunk_blocks=logs_chunk_blocks,
            max_receipts=max_receipts,
            probe_trace=probe_trace,
        )
    except CollectorFault as exc:
        fault = exc.as_dict()

    burn_rows = [
        {
            "block_number": b["block_number"],
            "tx_hash": b["tx_hash"],
            "tx_index": b["tx_index"],
            "log_index": b["log_index"],
            "burner": b["burner"],
            "reth_wei": str(b["reth_wei"]),
            "eth_wei": str(b["eth_wei"]),
            "base_fee_wei": (
                str(base_fees[b["block_number"]]) if b["block_number"] in base_fees else None
            ),
        }
        for b in sorted(burns, key=lambda b: (b["block_number"], b["log_index"]))
    ]
    panel = build_panel(
        {
            "schema": SCHEMA,
            "chain_id": CHAIN_ID,
            "source": rpc_url,
            **state,
            "retrieved_at": retrieved_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "requests_used": rpc.used(),
            "rpc_cost_usd": "0",
            "fault": fault,
            "tracked_burner": TRACKED_BURNER,
            "burns": burn_rows,
            "receipts": receipts,
            "trace_probe": trace_probe,
            "evidence": rpc.evidence,
            "execution_eligible": False,
            "release_permitted": False,
        }
    )
    tmp = out_dir / (PANEL_NAME + ".tmp")
    tmp.write_bytes(canonical_json(panel))
    tmp.replace(out_dir / PANEL_NAME)
    return panel


def _wrap(stage: str, func: Callable[[], Any]) -> Any:
    try:
        return func()
    except MalformedResponse as exc:
        raise CollectorFault(stage, "MalformedResponse", str(exc)) from exc


def _prepare_resume(
    out_dir: Path,
    rpc_url: str,
    policy: BudgetPolicy,
    http_post: HttpPost,
    clock: Callable[[], int],
    sleep: Callable[[float], None],
    now: Callable[[], datetime],
) -> _Rpc:
    """Continue a faulted run on its original ledger, replaying retained 200 responses.

    The ledger is never recreated or replaced. Every retained request/response file must match
    its recorded SHA-256. Only responses with HTTP 200 are replayed; anything else is re-requested
    (and re-reserved). The previous panel is archived next to the new one.
    """
    panel_path = out_dir / PANEL_NAME
    ledger = out_dir / LEDGER_NAME
    if out_dir.is_symlink() or panel_path.is_symlink() or ledger.is_symlink():
        raise ValueError("resume refuses symlinked run paths")
    if not panel_path.is_file() or not ledger.is_file():
        raise FileNotFoundError("resume requires an existing panel.json and original ledger")
    raw_panel = panel_path.read_bytes()
    previous = json.loads(raw_panel)
    if not isinstance(previous, dict) or previous.get("schema") != SCHEMA:
        raise ValueError("resume: previous panel schema mismatch")
    body = {k: v for k, v in previous.items() if k != "panel_sha256"}
    if previous.get("panel_sha256") != sha256_hex(canonical_json(body)):
        raise ValueError("resume: previous panel_sha256 integrity check failed")
    if previous.get("source") != rpc_url:
        raise ValueError("resume: --rpc-url differs from the original run")
    if previous.get("fault") is None:
        raise ValueError("resume: previous run completed without a fault; nothing to resume")
    evidence = previous.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        raise ValueError("resume: previous panel has no evidence")

    rpc = _Rpc(out_dir, rpc_url, policy, http_post, clock, sleep)
    last_id = 0
    for entry in evidence:
        if not isinstance(entry, dict):
            raise ValueError("resume: malformed evidence entry")
        call_id = entry.get("id")
        if type(call_id) is not int or call_id <= last_id:
            raise ValueError("resume: evidence ids must be strictly increasing integers")
        last_id = call_id
        request = (out_dir / str(entry["request_path"])).read_bytes()
        response = (out_dir / str(entry["response_path"])).read_bytes()
        if sha256_hex(request) != entry.get("request_sha256") or sha256_hex(response) != entry.get(
            "response_sha256"
        ):
            raise ValueError(f"resume: retained bytes for evidence id {call_id} do not verify")
        if entry.get("status_code") != 200:
            continue
        decoded = json.loads(request)
        if decoded.get("id") != call_id or decoded.get("method") != entry.get("method"):
            raise ValueError(f"resume: retained request {call_id} does not match evidence")
        try:
            envelope = _strict_json(response, allow_float=True)
        except MalformedResponse:
            continue
        if (
            not isinstance(envelope, dict)
            or envelope.get("id") != call_id
            or "error" in envelope
            or "result" not in envelope
        ):
            continue
        rpc.replay[(str(decoded["method"]), canonical_json(decoded["params"]))] = (
            call_id,
            response,
        )
    rpc.count = last_id
    rpc.evidence = list(evidence)

    attempt = 1
    while (out_dir / f"panel.attempt-{attempt}.json").exists():
        attempt += 1
    archived = out_dir / f"panel.attempt-{attempt}.json"
    archived.write_bytes(raw_panel)
    (out_dir / f"resume-{attempt}.json").write_bytes(
        canonical_json(
            {
                "schema": "oasis.reth-burn-panel-resume.v1",
                "resumed_at": now().astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "previous_panel": archived.name,
                "previous_panel_sha256": previous["panel_sha256"],
                "previous_fault": previous["fault"],
                "previous_requests_used": previous.get("requests_used"),
                "replayable_responses": len(rpc.replay),
                "ledger": LEDGER_NAME,
            }
        )
    )
    return rpc


class _Window(NamedTuple):
    lookback_blocks: int | None
    from_block: int | None
    to_block: int | None
    confirmations: int
    max_window_blocks: int | None


def resolve_window(window: _Window, head: int) -> tuple[int, int]:
    """Return ``(from_block, to_block)`` for an observed head or raise ``CollectorFault``."""
    tip = head - window.confirmations
    if tip < 0:
        raise CollectorFault("window", "WindowAheadOfHead", f"head {head} below confirmations")
    if window.from_block is None:
        lookback = window.lookback_blocks or DEFAULT_LOOKBACK_BLOCKS
        start, end = max(0, tip - lookback + 1), tip
    else:
        start = window.from_block
        end = tip if window.to_block is None else window.to_block
        if start > end:
            raise CollectorFault(
                "window",
                "WindowAheadOfHead",
                f"from_block {start} > window end {end} (head {head})",
            )
        if end > head:
            raise CollectorFault("window", "WindowBeyondHead", f"to_block {end} > head {head}")
    if window.max_window_blocks is not None:
        end = min(end, start + window.max_window_blocks - 1)
    if end - start + 1 > MAX_WINDOW_BLOCKS:
        raise CollectorFault(
            "window", "WindowTooLarge", f"{end - start + 1} > {MAX_WINDOW_BLOCKS} blocks"
        )
    return start, end


def _collect_steps(
    rpc: _Rpc,
    state: dict[str, Any],
    burns: list[dict[str, Any]],
    base_fees: dict[int, int],
    receipts: list[dict[str, Any]],
    trace_probe: dict[str, Any],
    *,
    window: _Window,
    logs_chunk_blocks: int,
    max_receipts: int,
    probe_trace: bool,
) -> None:
    # a. head
    head = rpc.call("head", "eth_getBlockByNumber", ["latest", False])

    def parse_head() -> tuple[int, str]:
        if not isinstance(head, dict):
            _malformed("latest block must be an object")
        return _qty(head.get("number"), "head.number"), _hash32(head.get("hash"), "head.hash")

    head_number, head_hash = _wrap("head", parse_head)
    state.update(head_block=head_number, head_block_hash=head_hash)
    from_block, to_block = resolve_window(window, head_number)
    state.update(from_block=from_block, to_block=to_block)

    # b. logs
    block_hashes: dict[int, str] = {}
    seen_logs: set[tuple[str, int]] = set()
    start = from_block
    while start <= to_block:
        end = min(start + logs_chunk_blocks - 1, to_block)
        result = rpc.call(
            "logs",
            "eth_getLogs",
            [
                {
                    "address": RETH_ADDRESS,
                    "topics": [TOKENS_BURNED_TOPIC0],
                    "fromBlock": hex(start),
                    "toBlock": hex(end),
                }
            ],
        )

        def parse_logs(result: object = result, lo: int = start, hi: int = end) -> list[Any]:
            if not isinstance(result, list):
                _malformed("eth_getLogs result must be a list")
            decoded = []
            for item in result:
                burn = decode_tokens_burned_log(item)
                if not lo <= burn["block_number"] <= hi:
                    _malformed("log outside requested block range")
                key = (burn["tx_hash"], burn["log_index"])
                if key in seen_logs:
                    _malformed("duplicate log")
                known = block_hashes.get(burn["block_number"])
                if known is not None and known != burn["block_hash"]:
                    _malformed("conflicting block hash for one block number")
                block_hashes[burn["block_number"]] = burn["block_hash"]
                seen_logs.add(key)
                decoded.append(burn)
            return decoded

        burns.extend(_wrap("logs", parse_logs))
        start = end + 1

    # c. base fee per burn block
    for oldest, count in plan_fee_windows([b["block_number"] for b in burns], to_block):
        newest = oldest + count - 1
        # eth_feeHistory carries spec-mandated float `gasUsedRatio` fields; they are parsed as
        # opaque tokens and ignored. Only hex `baseFeePerGas` quantities are used.
        result = rpc.call(
            "fee_history",
            "eth_feeHistory",
            [hex(count), hex(newest), []],
            allow_float=True,
        )
        base_fees.update(
            _wrap(
                "fee_history",
                lambda result=result, oldest=oldest, count=count: map_fee_history(
                    result, oldest, count
                ),
            )
        )

    # d. receipts sample, capped to the remaining ledger allowance
    trace_reserve = min(2, rpc.remaining()) if probe_trace else 0
    cap = max(0, min(max_receipts, rpc.remaining() - trace_reserve))
    burn_block = {b["tx_hash"]: b["block_number"] for b in burns}
    for tx_hash in select_receipt_sample(burns, cap):
        result = rpc.call("receipts", "eth_getTransactionReceipt", [tx_hash])
        receipts.append(
            _wrap(
                "receipts",
                lambda result=result, tx_hash=tx_hash: _parse_receipt(
                    result, tx_hash, burn_block[tx_hash], block_hashes, base_fees
                ),
            )
        )

    # e. optional trace probe (always the final request)
    if probe_trace:
        _probe_trace(rpc, receipts, trace_probe)


def _parse_receipt(
    result: object,
    tx_hash: str,
    expected_block: int,
    block_hashes: dict[int, str],
    base_fees: dict[int, int],
) -> dict[str, Any]:
    if not isinstance(result, dict):
        _malformed("receipt missing or not an object")
    if _hash32(result.get("transactionHash"), "receipt.transactionHash") != tx_hash:
        _malformed("receipt transaction hash mismatch")
    block = _qty(result.get("blockNumber"), "receipt.blockNumber")
    block_hash = _hash32(result.get("blockHash"), "receipt.blockHash")
    if block != expected_block or block_hashes.get(block) != block_hash:
        _malformed("receipt block differs from burn log block (possible reorg)")
    status = _qty(result.get("status"), "receipt.status")
    if status not in {0, 1}:
        _malformed("receipt status must be 0 or 1")
    to_raw = result.get("to")
    effective = _qty(result.get("effectiveGasPrice"), "receipt.effectiveGasPrice")
    base_fee = base_fees.get(block)
    priority: int | None = None
    if base_fee is not None:
        if effective < base_fee:
            _malformed("effective gas price below base fee")
        priority = effective - base_fee
    raw_logs = result.get("logs")
    if not isinstance(raw_logs, list):
        _malformed("receipt logs must be a list")
    logs = []
    for item in raw_logs:
        if not isinstance(item, dict) or not isinstance(item.get("topics"), list):
            _malformed("receipt log malformed")
        topics = item["topics"]
        logs.append(
            {
                "address": _address(item.get("address"), "receipt.log.address"),
                "topic0": _hash32(topics[0], "receipt.log.topic0") if topics else None,
            }
        )
    if status == 1 and not any(
        log["address"] == RETH_ADDRESS and log["topic0"] == TOKENS_BURNED_TOPIC0 for log in logs
    ):
        _malformed("successful receipt lacks the TokensBurned log")
    return {
        "tx_hash": tx_hash,
        "block_number": block,
        "status": status,
        "from": _address(result.get("from"), "receipt.from"),
        "to": None if to_raw is None else _address(to_raw, "receipt.to"),
        "gas_used": _qty(result.get("gasUsed"), "receipt.gasUsed"),
        "effective_gas_price_wei": str(effective),
        "base_fee_wei": None if base_fee is None else str(base_fee),
        "priority_fee_wei": None if priority is None else str(priority),
        "logs": logs,
    }


def _probe_trace(rpc: _Rpc, receipts: list[dict[str, Any]], trace_probe: dict[str, Any]) -> None:
    target = next((r for r in receipts if r["from"] == TRACKED_BURNER), None)
    if target is None:
        target = next((r for r in receipts if r["to"] == TRACKED_BURNER), None)
    if target is None:
        trace_probe["detail"] = "no tracked-burner receipt in sample"
        return
    remaining = rpc.remaining()
    if remaining < 1:
        trace_probe["detail"] = "RPC ledger exhausted before trace probe"
        return
    tx_hash = target["tx_hash"]
    trace_probe["tx_hash"] = tx_hash
    miner: str | None = None
    if remaining >= 2:
        block = rpc.call(
            "trace_miner", "eth_getBlockByNumber", [hex(target["block_number"]), False]
        )

        def parse_miner() -> str:
            if not isinstance(block, dict):
                _malformed("trace block must be an object")
            if _qty(block.get("number"), "block.number") != target["block_number"]:
                _malformed("trace block number mismatch")
            return _address(block.get("miner"), "block.miner")

        miner = _wrap("trace_miner", parse_miner)
    try:
        frame = rpc.call("trace_probe", "debug_traceTransaction", [tx_hash, TRACE_CONFIG])
    except CollectorFault as exc:
        trace_probe.update(status="unsupported", detail=f"{exc.error_type}: {exc.detail}")
        return
    if not isinstance(frame, dict) or "type" not in frame:
        trace_probe.update(status="unsupported", detail="callTracer result malformed")
        return
    if miner is None:
        trace_probe.update(
            status="supported", detail="callTracer supported; miner unknown (no budget)"
        )
        return
    try:
        total = coinbase_transfer_wei(frame, miner)
    except MalformedResponse as exc:
        trace_probe.update(status="unsupported", detail=f"callTracer tree malformed: {exc}")
        return
    trace_probe.update(
        status="supported",
        coinbase_transfer_wei=str(total),
        detail=f"callTracer supported; CALL value to miner {miner}",
    )


# --------------------------------------------------------------------------- CLI


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--rpc-url", default=DEFAULT_RPC_URL)
    window = parser.add_mutually_exclusive_group()
    window.add_argument(
        "--lookback-blocks",
        type=int,
        default=None,
        help=f"window ending at the observed head (default {DEFAULT_LOOKBACK_BLOCKS})",
    )
    window.add_argument("--from-block", type=int, default=None, help="first block (<= head)")
    parser.add_argument(
        "--to-block",
        type=_to_block_arg,
        default=None,
        help="last block or 'latest' (pins the observed head); requires --from-block",
    )
    parser.add_argument("--logs-chunk-blocks", type=int, default=2_000)
    parser.add_argument("--max-receipts", type=int, default=120)
    parser.add_argument("--max-requests", type=int, default=260)
    parser.add_argument("--min-interval-ms", type=int, default=150)
    parser.add_argument("--probe-trace", action="store_true")
    parser.add_argument(
        "--resume",
        action="store_true",
        help="continue a faulted run in --out on its original ledger, replaying retained bytes",
    )
    return parser


def _to_block_arg(value: str) -> int | Literal["latest"]:
    if value == "latest":
        return "latest"
    if re.fullmatch(r"[0-9]{1,19}", value) is None:
        raise argparse.ArgumentTypeError("--to-block must be a block number or 'latest'")
    return int(value)


def main(argv: Sequence[str] | None = None, *, http_post: HttpPost | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.to_block is not None and args.from_block is None:
        parser.error("--to-block requires --from-block")
    try:
        panel = collect(
            args.out,
            rpc_url=args.rpc_url,
            lookback_blocks=args.lookback_blocks,
            from_block=args.from_block,
            to_block=args.to_block,
            logs_chunk_blocks=args.logs_chunk_blocks,
            max_receipts=args.max_receipts,
            max_requests=args.max_requests,
            min_interval_ms=args.min_interval_ms,
            probe_trace=args.probe_trace,
            resume=args.resume,
            http_post=http_post,
        )
    except (FileExistsError, FileNotFoundError, ValueError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    summary = {
        "panel": str(args.out / PANEL_NAME),
        "panel_sha256": panel["panel_sha256"],
        "burns": len(panel["burns"]),
        "receipts": len(panel["receipts"]),
        "requests_used": panel["requests_used"],
        "fault": panel["fault"],
        "trace_probe": panel["trace_probe"]["status"],
    }
    print(json.dumps(summary, sort_keys=True))
    return 1 if panel["fault"] is not None else 0


if __name__ == "__main__":
    raise SystemExit(main())
