"""Dual-mode executable quote & receipt-fill reconstructor for Rocket Pool rETH burns.

Observation only: no keys, no signing, no broadcasts, no state changes.

Submodes:
1. ``--offline-receipts-only`` (ZERO RPC calls): loads a retained ``oasis.reth-burn-panel.v1``
   panel and re-hashes every retained file in ``panel["evidence"]`` fail-closed against its
   recorded SHA-256. Decodes raw receipt logs for Ekubo Core anonymous swaps, Uniswap v4
   ``PoolManager`` ``Swap`` events, and Uniswap v3 ``Swap`` events, classifies each receipt by
   venue (``ekubo_only``, ``univ4_only``, ``univ3_only``, ``multi_venue``, ``inventory_only``,
   ``other``), checks direct-pool identity, swap direction and the raw ``TokensBurned`` logs,
   and computes exact realized gross, net-before-bribe, spread bps, and gas share of gross bps
   for single-venue fills matching ``tx_reth_burned_wei`` (exact or within 1 wei dust tolerance).
   With ``--direct-quote-shadow``, replays block-pinned, preissued exact-output quotes
   against independently captured receipts. Multi-level sessions report separately
   exact level matches, interior curve evaluations and unpriced transactions.
   Dust, post-hoc resizing and curve evaluations do not qualify for the fixed-size test.
2. Full mode (default): runs BOTH the offline receipt-fill decoder AND ledger-bounded archive
   pre-state ``N - 1`` reads via one ``Multicall3.aggregate3`` ``eth_call`` per selected burn
   block. Each call bundles ``getBlockNumber()``, ``getBlockHash(N - 2)``,
   ``rETH.getExchangeRate()``, UniV3 ``0x553e``/``0xa4e0`` spot state, UniV4 ``StateView``
   ``getSlot0``/``getLiquidity`` (with ``allowFailure=True``), and UniV3 ``QuoterV2``
   ``quoteExactOutputSingle`` for both fee tiers ``100`` and ``500`` on exact burn ``reth_wei``
   amounts (with ``allowFailure=True`` so thin-pool reverts record ``insufficient_liquidity``
   honestly instead of faulting the block). Compares ``univ3_quoterv2_executable_cost_wei``
   (with multi-tick price impact) against ``spot_upper_bound`` and realized venue fills on
   overlapping blocks.

All financial math is strict pure integers (wei, bps, wad); costs are ceiled and profits floored.
Every JSON-RPC call in full mode is reserved before I/O on an original SQLite ``RpcBudget``
ledger (never refunded or reset), with one-shot stop on faults and verified ``--resume`` replay.
"""

import argparse
import json
import re
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import urlsplit

import httpx
from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode
from eth_abi.exceptions import DecodingError
from eth_hash.auto import keccak

from oasis_agent.fastpath.burn_competition import (
    BASE_FEE_BAND_LABELS,
    BPS_SCALE,
    RETH_TOKEN,
    SIZE_BUCKET_LABELS,
    TOKENS_BURNED_TOPIC0,
    WETH,
    BurnerClass,
    BurnPanel,
    BurnRecord,
    ReceiptRecord,
    assign_base_fee_band,
    assign_size_bucket,
    classify_burners,
    classify_receipt,
    integer_stats,
    load_burn_panel,
    nearest_rank,
)
from oasis_agent.fastpath.cl_tick_probe import UNIV4_C1ACF514_POOL_ID, UNIV4_E8CD99D0_POOL_ID
from oasis_agent.fastpath.ekubo_math import EKUBO_CORE, EKUBO_ETH_RETH_POOL_ID
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

# Keep the original file entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import collect_reth_burn_panel as panel_codec
from scripts.replay_reth_direct_quotes import validate_direct_quotes

SCHEMA = "oasis.reth-burn-executable-quotes.v1"
RESUME_SCHEMA = "oasis.reth-burn-executable-quotes-resume.v1"
CHAIN_ID = 1
DEFAULT_RPC_URL = "https://eth.drpc.org"
SOURCE_ALIAS = "drpc"

MULTICALL3 = "0xca11bde05977b3631167028862be2a173976ca11"
UNIV4_POOL_MANAGER = "0x000000000004444c5dc75cb358380d2e3de08a90"
UNIV4_STATE_VIEW = "0x7ffe42c4a5deea5b0fec41c94c136cf115597227"
UNIV3_QUOTER_V2 = "0x61ffe014ba17989e743c5f6cb21bf9697530b21e"

# (pool address, expected fee in pips); token0 must be rETH and token1 WETH.
UNIV3_POOLS: tuple[tuple[str, int], ...] = (
    ("0x553e9c493678d8606d6a5ba284643db2110df823", 100),
    ("0xa4e0faa58465a2d369aa21b3e42d43374c6f9613", 500),
)
KNOWN_UNIV3_POOL_FEES: dict[str, int] = dict(UNIV3_POOLS)

# Mainnet direct pools from the shadow monitor. Both have native ETH as currency0.
# A receipt, a nearby spot price or a CLI-supplied pool ID cannot extend this set.
UNIV4_ETH_RETH_POOL_ID = UNIV4_C1ACF514_POOL_ID
DEFAULT_UNIV4_POOL_IDS = (UNIV4_C1ACF514_POOL_ID, UNIV4_E8CD99D0_POOL_ID)

UNIV4_SWAP_TOPIC0 = (
    "0x" + keccak(b"Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24)").hex()
)
UNIV3_SWAP_TOPIC0 = (
    "0x" + keccak(b"Swap(address,address,int256,int256,uint160,uint128,int24)").hex()
)
ERC20_TRANSFER_TOPIC0 = "0x" + keccak(b"Transfer(address,address,uint256)").hex()

VENUE_CLASSES: tuple[str, ...] = (
    "ekubo_only",
    "univ4_only",
    "univ3_only",
    "multi_venue",
    "inventory_only",
    "other",
)
EXACT_MATCH_KINDS = frozenset({"exact", "exact_multi_swap"})
DUST_MATCH_KINDS = frozenset({"dust_1wei", "dust_1wei_multi_swap"})

EKUBO_SWAP_DATA_BYTES = 116
DUST_TOLERANCE_WEI = 1

WAD = 10**18
FEE_DENOMINATOR = 1_000_000
MAX_PROTOCOL_FEE = 1_000
PROTOCOL_FEE_MASK = 0xFFF
Q192 = 1 << 192
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_PANEL_BYTES = 64 * 1024 * 1024
LEDGER_NAME = "original.sqlite3"
REPORT_NAME = "executable_quotes.json"
ALLOWED_METHODS = frozenset({"eth_chainId", "eth_call"})

HttpPost = Callable[[str, bytes], tuple[int, bytes]]


def _selector(signature: str) -> bytes:
    return keccak(signature.encode())[:4]


SEL_AGGREGATE3 = _selector("aggregate3((address,bool,bytes)[])")
SEL_GET_BLOCK_NUMBER = _selector("getBlockNumber()")
SEL_GET_BLOCK_HASH = _selector("getBlockHash(uint256)")
SEL_GET_EXCHANGE_RATE = _selector("getExchangeRate()")
SEL_TOKEN0 = _selector("token0()")
SEL_TOKEN1 = _selector("token1()")
SEL_FEE = _selector("fee()")
SEL_SLOT0 = _selector("slot0()")
SEL_LIQUIDITY = _selector("liquidity()")
SEL_GET_SLOT0 = _selector("getSlot0(bytes32)")
SEL_GET_LIQUIDITY = _selector("getLiquidity(bytes32)")
SEL_QUOTE_EXACT_OUTPUT_SINGLE = _selector(
    "quoteExactOutputSingle((address,address,uint256,uint24,uint160))"
)

HEADER_SUBCALLS = 3
UNIV3_POOL_SUBCALLS = 5
UNIV3_SPOT_SUBCALLS = UNIV3_POOL_SUBCALLS * len(UNIV3_POOLS)
MANDATORY_SUBCALLS = HEADER_SUBCALLS + UNIV3_SPOT_SUBCALLS

_HEX_DATA = re.compile(r"0x(?:[0-9a-fA-F]{2})*")
_QTY = re.compile(r"0x[0-9a-fA-F]{1,64}")
_HASH32 = re.compile(r"0x[0-9a-fA-F]{64}")
_ADDR = re.compile(r"0x[0-9a-fA-F]{40}")
_METHOD_SAFE = re.compile(r"[A-Za-z_]{1,48}")


class MalformedResponse(ValueError):
    """A provider response or retained receipt artifact failed strict validation."""


class ReconstructionFault(Exception):
    """One-shot stop condition; carries the ``fault`` fields of the output report."""

    def __init__(self, stage: str, error_type: str, detail: str) -> None:
        super().__init__(f"{stage}: {error_type}: {detail}")
        self.stage, self.error_type, self.detail = stage, error_type, detail

    def as_dict(self) -> dict[str, str]:
        return {"stage": self.stage, "error_type": self.error_type, "detail": self.detail}


def _malformed(message: str) -> NoReturn:
    raise MalformedResponse(message)


def _ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return -(-numerator // denominator)


# --------------------------------------------------------------------------- strict JSON & hex


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            _malformed("duplicate JSON field")
        result[key] = value
    return result


def _reject_number(_: str) -> NoReturn:
    _malformed("nonstandard or floating-point JSON number")


def _strict_json(raw: bytes) -> object:
    try:
        return json.loads(
            raw,
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_number,
            parse_float=_reject_number,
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


def _hex_bytes(value: object, label: str) -> bytes:
    if not isinstance(value, str) or _HEX_DATA.fullmatch(value) is None:
        _malformed(f"{label} must be 0x-prefixed even-length hex")
    return bytes.fromhex(value[2:])


def _word_uint(data: bytes, label: str, bits: int = 256) -> int:
    if len(data) != 32:
        _malformed(f"{label} must return exactly one 32-byte word")
    value = int.from_bytes(data, "big")
    if value >> bits:
        _malformed(f"{label} exceeds uint{bits}")
    return value


def _word_address(data: bytes, label: str) -> str:
    return "0x" + _word_uint(data, label, 160).to_bytes(20, "big").hex()


def _abi_signed_word(data: bytes, bits: int, label: str) -> int:
    if len(data) != 32:
        _malformed(f"{label} must be a 32-byte ABI word")
    value = int.from_bytes(data, "big", signed=True)
    lo = -(1 << (bits - 1))
    hi = (1 << (bits - 1)) - 1
    if not lo <= value <= hi:
        _malformed(f"{label} is not a canonically sign-extended int{bits}")
    return value


def _topic_address(topic: str, label: str) -> str:
    normalized = _hash32(topic, label)
    if normalized[2:26] != "0" * 24:
        _malformed(f"{label} indexed address has nonzero high bytes")
    return "0x" + normalized[26:]


# --------------------------------------------------------------------------- pure integer math


def spot_rate_wad(sqrt_price_x96: int) -> int:
    """Floor of token1 per token0 scaled by 1e18."""
    if type(sqrt_price_x96) is not int or not 0 < sqrt_price_x96 < (1 << 160):
        raise ValueError("sqrtPriceX96 must be a positive uint160")
    return (sqrt_price_x96 * sqrt_price_x96 * WAD) >> 192


def inverse_spot_rate_wad(sqrt_price_x96: int) -> int:
    """Floor of token0 per token1 scaled by 1e18."""
    if type(sqrt_price_x96) is not int or not 0 < sqrt_price_x96 < (1 << 160):
        raise ValueError("sqrtPriceX96 must be a positive uint160")
    return (Q192 * WAD) // (sqrt_price_x96 * sqrt_price_x96)


def effective_cost_wad(sqrt_price_x96: int, fee_pips: int) -> int:
    """Ceil of fee-inclusive token1 paid per token0 bought (1e18 scale)."""
    if type(fee_pips) is not int or not 0 <= fee_pips < FEE_DENOMINATOR:
        raise ValueError("fee_pips must be in 0..999999")
    spot_rate_wad(sqrt_price_x96)
    return _ceil_div(
        sqrt_price_x96 * sqrt_price_x96 * WAD * FEE_DENOMINATOR,
        Q192 * (FEE_DENOMINATOR - fee_pips),
    )


def inverse_effective_cost_wad(sqrt_price_x96: int, fee_pips: int) -> int:
    """Ceil of fee-inclusive token0 paid per token1 bought (1e18 scale)."""
    if type(fee_pips) is not int or not 0 <= fee_pips < FEE_DENOMINATOR:
        raise ValueError("fee_pips must be in 0..999999")
    spot_rate_wad(sqrt_price_x96)
    return _ceil_div(
        Q192 * WAD * FEE_DENOMINATOR,
        sqrt_price_x96 * sqrt_price_x96 * (FEE_DENOMINATOR - fee_pips),
    )


def buy_cost_wei(reth_wei: int, cost_wad: int) -> int:
    """Ceil of the ETH/WETH spent to buy ``reth_wei`` at ``cost_wad``."""
    if type(reth_wei) is not int or reth_wei < 0 or type(cost_wad) is not int or cost_wad <= 0:
        raise ValueError("reth_wei must be >= 0 and cost_wad > 0")
    return _ceil_div(reth_wei * cost_wad, WAD)


def v4_effective_swap_fee_pips(
    lp_fee: int, protocol_fee_config: int, *, zero_for_one: bool
) -> int | None:
    """Return canonical UniV4 combined swap fee in pips, or None for dynamic/100% fees."""
    if type(lp_fee) is not int or not 0 <= lp_fee <= 0xFFFFFF:
        _malformed("v4 lpFee outside uint24")
    if type(protocol_fee_config) is not int or not 0 <= protocol_fee_config <= 0xFFFFFF:
        _malformed("v4 protocolFee outside uint24")
    dir_proto = (
        protocol_fee_config & PROTOCOL_FEE_MASK if zero_for_one else protocol_fee_config >> 12
    )
    if dir_proto > MAX_PROTOCOL_FEE:
        _malformed(f"v4 directional protocolFee {dir_proto} exceeds {MAX_PROTOCOL_FEE}")
    if lp_fee >= FEE_DENOMINATOR:
        return None
    swap_fee = dir_proto + lp_fee - (dir_proto * lp_fee // FEE_DENOMINATOR)
    return None if swap_fee >= FEE_DENOMINATOR else swap_fee


def select_best_pool(pools: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """Lowest effective cost among pools with nonzero liquidity; ties keep earlier pool."""
    best: Mapping[str, Any] | None = None
    for pool in pools:
        liquidity = pool.get("liquidity")
        cost = pool.get("effective_cost_wad")
        if liquidity is None or liquidity <= 0 or cost is None:
            continue
        if best is None or cost < best["effective_cost_wad"]:
            best = pool
    return best


def _share(numerator: int, denominator: int) -> dict[str, int | None]:
    return {
        "numerator": numerator,
        "denominator": denominator,
        "share_bps": (numerator * BPS_SCALE // denominator) if denominator > 0 else None,
    }


def _allocate_ceil(total: int, weight: int, weight_sum: int, count: int) -> int:
    if count == 1:
        return total
    if weight_sum <= 0:
        return _ceil_div(total, count)
    return _ceil_div(total * weight, weight_sum)


# --------------------------------------------------------------------------- offline receipt loader


def _safe_child_file(root: Path, rpc_dir: Path, rel_path: str, label: str) -> Path:
    if not isinstance(rel_path, str) or not rel_path or rel_path.startswith("/"):
        raise ValueError(f"{label} must be a relative path inside rpc/")
    if Path(rel_path).parts[:1] != ("rpc",) or ".." in Path(rel_path).parts:
        raise ValueError(f"{label} escapes rpc/")
    candidate = root / rel_path
    # Walk every path component under root to refuse symlinks anywhere along the path.
    cur = root
    for part in Path(rel_path).parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"{label} refuses symlink component: {rel_path}")
    resolved = candidate.resolve()
    if not resolved.is_relative_to(rpc_dir) or not resolved.is_file():
        raise ValueError(f"{label} escapes rpc/ or is missing: {rel_path}")
    return resolved


def _verify_raw_receipt_matches_panel(
    receipt: ReceiptRecord, raw_receipt: Mapping[str, Any], burns: Sequence[BurnRecord]
) -> None:
    tx_hash = _hash32(raw_receipt.get("transactionHash"), "raw_receipt.transactionHash")
    if tx_hash != receipt.tx_hash:
        raise ValueError(f"retained receipt tx_hash mismatch: {tx_hash} != {receipt.tx_hash}")
    block_num = _qty(raw_receipt.get("blockNumber"), "raw_receipt.blockNumber")
    if block_num != receipt.block_number:
        raise ValueError(
            f"retained receipt {tx_hash} blockNumber {block_num} != {receipt.block_number}"
        )
    status = _qty(raw_receipt.get("status"), "raw_receipt.status")
    if status != receipt.status:
        raise ValueError(f"retained receipt {tx_hash} status {status} != {receipt.status}")
    from_addr = _address(raw_receipt.get("from"), "raw_receipt.from")
    if from_addr != receipt.from_address:
        raise ValueError(f"retained receipt {tx_hash} from {from_addr} != {receipt.from_address}")
    raw_to = raw_receipt.get("to")
    to_addr = None if raw_to is None else _address(raw_to, "raw_receipt.to")
    if to_addr != receipt.to_address:
        raise ValueError(f"retained receipt {tx_hash} to {to_addr} != {receipt.to_address}")
    gas_used = _qty(raw_receipt.get("gasUsed"), "raw_receipt.gasUsed")
    if gas_used != receipt.gas_used:
        raise ValueError(f"retained receipt {tx_hash} gasUsed {gas_used} != {receipt.gas_used}")
    eff_price = _qty(raw_receipt.get("effectiveGasPrice"), "raw_receipt.effectiveGasPrice")
    if eff_price != receipt.effective_gas_price_wei:
        raise ValueError(
            f"retained receipt {tx_hash} effectiveGasPrice {eff_price} != "
            f"{receipt.effective_gas_price_wei}"
        )
    if receipt.base_fee_wei is None or receipt.priority_fee_wei != eff_price - receipt.base_fee_wei:
        raise ValueError("receipt priority fee disagrees with effective gas price and base fee")
    raw_logs = raw_receipt.get("logs")
    if not isinstance(raw_logs, list) or len(raw_logs) != len(receipt.logs):
        raise ValueError(f"retained receipt {tx_hash} log count disagrees with panel")
    block_hash = _hash32(raw_receipt.get("blockHash"), "raw_receipt.blockHash")
    tx_index = _qty(raw_receipt.get("transactionIndex"), "raw_receipt.transactionIndex")
    if any(b.tx_index != tx_index for b in burns):
        raise ValueError(f"retained receipt {tx_hash} transactionIndex disagrees with panel")
    pending = {b.log_index: b for b in burns}
    last_index = -1
    for idx, (raw_log, panel_log) in enumerate(zip(raw_logs, receipt.logs, strict=True)):
        if not isinstance(raw_log, dict):
            raise ValueError(f"retained receipt {tx_hash} logs[{idx}] is not an object")
        addr, topics, data, log_index = _raw_log_fields(raw_log, idx)
        if (
            raw_log.get("logIndex") is None
            or log_index <= last_index
            or _hash32(raw_log.get("transactionHash"), "log.transactionHash") != tx_hash
            or _qty(raw_log.get("transactionIndex"), "log.transactionIndex") != tx_index
            or _qty(raw_log.get("blockNumber"), "log.blockNumber") != block_num
            or _hash32(raw_log.get("blockHash"), "log.blockHash") != block_hash
        ):
            raise ValueError(f"retained receipt {tx_hash} logs[{idx}] has inconsistent identity")
        last_index = log_index
        topic0 = topics[0] if topics else None
        if addr != panel_log.address or topic0 != panel_log.topic0:
            raise ValueError(f"retained receipt {tx_hash} logs[{idx}] disagrees with panel")
        if addr == RETH_TOKEN and topic0 == TOKENS_BURNED_TOPIC0:
            burn = pending.pop(log_index, None)
            if (
                burn is None
                or len(topics) != 2
                or len(data) != 96
                or _topic_address(topics[1], "TokensBurned.burner") != burn.burner
                or _word_uint(data[:32], "TokensBurned.reth") != burn.reth_wei
                or _word_uint(data[32:64], "TokensBurned.eth") != burn.eth_wei
            ):
                raise ValueError(f"retained receipt {tx_hash} TokensBurned disagrees with panel")
    if pending:
        raise ValueError(f"retained receipt {tx_hash} missing panel TokensBurned logs")


def _replay_logs(
    params: list[Any],
    result: object,
    cursor: int,
    last_block: int,
    events: dict[tuple[int, int], dict[str, Any]],
) -> int:
    """Require the collector's unfiltered burn query for each adjacent inclusive range."""
    if len(params) != 1 or not isinstance(params[0], dict) or not isinstance(result, list):
        raise ValueError("invalid retained eth_getLogs request or response")
    end = _qty(params[0].get("toBlock"), "eth_getLogs.toBlock")
    if not cursor <= end <= last_block or params[0] != {
        "fromBlock": hex(cursor),
        "toBlock": hex(end),
        "address": RETH_TOKEN,
        "topics": [TOKENS_BURNED_TOPIC0],
    }:
        raise ValueError("eth_getLogs range or burn filter differs from panel")
    for raw in result:
        event = panel_codec.decode_tokens_burned_log(raw)
        key = event["block_number"], event["log_index"]
        if not cursor <= key[0] <= end or key in events:
            raise ValueError("duplicate or out-of-window TokensBurned position")
        events[key] = event
    return end + 1


def _replay_fees(
    params: list[Any], result: object, panel: BurnPanel, base_fees: dict[int, int]
) -> None:
    if len(params) != 3 or params[2] != [] or not isinstance(result, dict):
        raise ValueError("invalid retained eth_feeHistory request or response")
    count = _qty(params[0], "feeHistory.count")
    newest = _qty(params[1], "feeHistory.newest")
    oldest = newest - count + 1
    if (
        not 1 <= count <= panel_codec.FEE_HISTORY_MAX_BLOCKS
        or not panel.from_block <= oldest <= newest <= panel.to_block
    ):
        raise ValueError("invalid feeHistory range")
    # Ignore the trailing projection and the non-financial gasUsedRatio field.
    fees = panel_codec.map_fee_history(result, oldest, count)
    if base_fees.keys() & fees.keys():
        raise ValueError("overlapping feeHistory ranges")
    base_fees.update(fees)


def _verify_block_positions(
    panel: BurnPanel,
    events: Mapping[tuple[int, int], Mapping[str, Any]],
    base_fees: Mapping[int, int],
    block_hashes: dict[int, str],
    receipts: Mapping[str, Mapping[str, Any]],
) -> None:
    """Reconcile sampled and unsampled events at block-global transaction and log slots."""
    if len(events) != len(panel.burns):
        raise ValueError("retained TokensBurned count disagrees with panel")
    tx_slots: dict[tuple[int, int], str] = {}
    log_slots: dict[tuple[int, int], int] = {}
    timestamps: dict[int, int] = {}
    for burn in panel.burns:
        block = burn.block_number
        key = block, burn.log_index
        item = events.get(key)
        if item is None or any(
            item[field] != getattr(burn, field)
            for field in ("tx_hash", "tx_index", "burner", "reth_wei", "eth_wei")
        ):
            raise ValueError("retained TokensBurned disagrees with panel")
        if block not in base_fees or base_fees[block] != burn.base_fee_wei:
            raise ValueError("burn base_fee_wei disagrees with retained feeHistory")
        if (
            block_hashes.setdefault(block, item["block_hash"]) != item["block_hash"]
            or timestamps.setdefault(block, item["time"]) != item["time"]
            or tx_slots.setdefault((block, burn.tx_index), burn.tx_hash) != burn.tx_hash
        ):
            raise ValueError("inconsistent block hash, event time or transaction position")
        log_slots[key] = burn.tx_index
    if len(set(block_hashes.values())) != len(block_hashes):
        raise ValueError("one block hash used at multiple heights")

    for receipt in panel.receipts:
        raw = receipts[receipt.tx_hash]["raw_receipt"]
        block = receipt.block_number
        if _hash32(raw["blockHash"], "receipt.blockHash") != block_hashes[block]:
            raise ValueError("receipt block hash differs from retained eth_getLogs")
        index = _qty(raw["transactionIndex"], "receipt.transactionIndex")
        for log in raw["logs"]:
            key = block, _qty(log["logIndex"], "receipt.logIndex")
            if log_slots.setdefault(key, index) != index:
                raise ValueError("conflicting log position across transactions")
            if key in events and panel_codec.decode_tokens_burned_log(log) != events[key]:
                raise ValueError("receipt TokensBurned differs from retained eth_getLogs")
    # Filtering out unsampled transactions may leave holes but never reverse log order.
    previous: dict[int, int] = {}
    for (block, _), index in sorted(log_slots.items()):
        if index < previous.get(block, 0):
            raise ValueError("log order disagrees with transaction order")
        previous[block] = index


def _verify_retained_costs(
    panel: BurnPanel,
    base_fees: Mapping[int, int],
    headers: Mapping[int, Mapping[str, Any]],
    traces: Mapping[str, Any],
    receipts: Mapping[str, Mapping[str, Any]],
) -> None:
    for block, header in headers.items():
        if (
            block in base_fees
            and "baseFeePerGas" in header
            and _qty(header["baseFeePerGas"], "header.baseFeePerGas") != base_fees[block]
        ):
            raise ValueError("retained block base fee conflicts with feeHistory")
    probe = panel.trace_probe
    if probe.coinbase_transfer_wei is None:
        return
    tx = probe.tx_hash
    if probe.status != "supported" or tx is None or tx not in receipts:
        raise ValueError("traced payment lacks a matching receipt")
    raw = receipts[tx]["raw_receipt"]
    trace_header = headers.get(_qty(raw["blockNumber"], "trace.blockNumber"))
    frame = traces.get(tx)
    if (
        trace_header is None
        or not isinstance(frame, dict)
        or frame.get("type") != "CALL"
        or frame.get("error")
        or frame.get("revertReason")
        or _address(frame.get("from"), "trace.from") != raw["from"].lower()
        or _address(frame.get("to"), "trace.to") != (raw.get("to") or "").lower()
    ):
        raise ValueError("missing, reverted or unrelated retained payment trace")
    miner = _address(trace_header.get("miner"), "header.miner")
    if panel_codec.coinbase_transfer_wei(frame, miner) != probe.coinbase_transfer_wei:
        raise ValueError("retained payment trace disagrees with panel")


def load_verified_panel_receipts(
    panel_path: Path, *, retained_headers: dict[int, dict[str, Any]] | None = None
) -> tuple[BurnPanel, dict[str, dict[str, Any]], dict[str, Any]]:
    """Load panel and verify EVERY evidence file's SHA-256 + every receipt's retained raw bytes.

    Returns ``(panel, verified_receipts_by_tx, evidence_summary)``. Fails closed on any
    missing file, symlink, path escape, SHA-256 mismatch, malformed receipt JSON, conflicting
    duplicate receipt, or panel-vs-retained-receipt disagreement. On success, optionally
    accumulate returned block headers by height, with a hash-only fallback for the head.
    """
    # macOS exposes /var and /tmp as system aliases for the corresponding /private paths.
    for part in (panel_path, *panel_path.absolute().parents):
        if part.is_symlink() and not (
            sys.platform == "darwin"
            and part.parent == Path("/")
            and part.name in {"var", "tmp"}
            and part.resolve() == Path("/private") / part.name
        ):
            raise ValueError("refusing symlink panel path")
    if not panel_path.is_file():
        raise ValueError(f"panel file not found: {panel_path}")
    if panel_path.stat().st_size > MAX_PANEL_BYTES:
        raise ValueError("panel exceeds bounded byte limit")
    raw_panel_bytes = panel_path.read_bytes()
    if len(raw_panel_bytes) > MAX_PANEL_BYTES:
        raise ValueError("panel exceeds bounded byte limit")
    raw_panel = _strict_json(raw_panel_bytes)
    if not isinstance(raw_panel, dict):
        raise ValueError("panel root must be an object")
    # Validate exactly the bytes used to resolve the evidence manifest.
    panel = load_burn_panel(raw_panel)
    if panel.fault is not None:
        raise ValueError("panel carries a collector fault; refusing a partial panel")
    if not panel.burns:
        raise ValueError("panel has no burns")
    evidence = raw_panel.get("evidence")
    if not isinstance(evidence, list):
        raise ValueError("panel evidence must be a list")

    panel_dir = panel_path.parent
    panel_root = panel_dir.resolve()
    rpc_dir = panel_root / "rpc"
    if rpc_dir.is_symlink():
        raise ValueError("refusing symlink rpc/ directory")
    events: dict[tuple[int, int], dict[str, Any]] = {}
    base_fees: dict[int, int] = {}
    block_hashes = {panel.head_block: panel.head_block_hash}
    if retained_headers is not None:
        for height, prior in retained_headers.items():
            prior_hash = _hash32(prior.get("hash"), "retained header hash")
            if block_hashes.setdefault(height, prior_hash) != prior_hash:
                raise ValueError("conflicting retained head hash")
    headers: dict[int, dict[str, Any]] = {}
    traces: dict[str, Any] = {}
    cursor = panel.from_block

    retained_receipts: dict[str, dict[str, Any]] = {}
    verified_entries = 0
    receipt_entries_verified = 0

    for entry in evidence:
        if not isinstance(entry, dict):
            raise ValueError("malformed panel evidence entry")
        call_id = entry.get("id")
        method = entry.get("method")
        status_code = entry.get("status_code")
        req_path = _safe_child_file(
            panel_root, rpc_dir, str(entry.get("request_path")), f"evidence[{call_id}].request_path"
        )
        resp_path = _safe_child_file(
            panel_root,
            rpc_dir,
            str(entry.get("response_path")),
            f"evidence[{call_id}].response_path",
        )
        if max(req_path.stat().st_size, resp_path.stat().st_size) > MAX_PANEL_BYTES:
            raise ValueError(f"evidence[{call_id}] exceeds bounded byte limit")
        req_bytes = req_path.read_bytes()
        resp_bytes = resp_path.read_bytes()
        if len(req_bytes) > MAX_PANEL_BYTES or len(resp_bytes) > MAX_PANEL_BYTES:
            raise ValueError(f"evidence[{call_id}] exceeds bounded byte limit")
        if sha256_hex(req_bytes) != entry.get("request_sha256"):
            raise ValueError(f"panel evidence[{call_id}] request_sha256 mismatch")
        if sha256_hex(resp_bytes) != entry.get("response_sha256"):
            raise ValueError(f"panel evidence[{call_id}] response_sha256 mismatch")
        verified_entries += 1

        req_env = _strict_json(req_bytes)
        if (
            not isinstance(req_env, dict)
            or req_env.get("jsonrpc") != "2.0"
            or type(req_env.get("id")) is not int
            or req_env["id"] != call_id
            or req_env.get("method") != method
            or method not in panel_codec.ALLOWED_METHODS
            or not isinstance(req_env.get("params"), list)
        ):
            raise ValueError(f"panel evidence[{call_id}] retained request does not match metadata")
        params = req_env["params"]
        if status_code != 200:
            continue  # Retain hashes of prior failed attempts, but never count them as coverage.
        resp_env = panel_codec._strict_json(resp_bytes, allow_float=method == "eth_feeHistory")
        if (
            not isinstance(resp_env, dict)
            or resp_env.get("jsonrpc") != "2.0"
            or type(resp_env.get("id")) is not int
            or resp_env["id"] != call_id
            or ("error" in resp_env) == ("result" in resp_env)
        ):
            raise ValueError(f"panel evidence[{call_id}] retained response envelope invalid")
        if "error" in resp_env:
            continue
        result = resp_env["result"]
        if method == "eth_getLogs":
            cursor = _replay_logs(params, result, cursor, panel.to_block, events)
            continue
        if method == "eth_feeHistory":
            _replay_fees(params, result, panel, base_fees)
            continue
        if method == "eth_getBlockByNumber":
            if len(params) != 2 or params[1] is not False or not isinstance(result, dict):
                raise ValueError("invalid retained header")
            block = _qty(result.get("number"), "header.number")
            digest = _hash32(result.get("hash"), "header.hash")
            expected = panel.head_block if params[0] == "latest" else _qty(params[0], "header.tag")
            if block != expected or block_hashes.setdefault(block, digest) != digest:
                raise ValueError("conflicting retained header identity")
            if block in headers and canonical_json(headers[block]) != canonical_json(result):
                raise ValueError("conflicting retained headers")
            headers[block] = result
            continue
        if method == "debug_traceTransaction":
            if len(params) != 2 or canonical_json(params[1]) != canonical_json(
                panel_codec.TRACE_CONFIG
            ):
                raise ValueError("unexpected trace probe configuration")
            tx = _hash32(params[0], "trace.txHash")
            if tx in traces:
                raise ValueError("duplicate retained trace probe")
            traces[tx] = result
            continue
        if method != "eth_getTransactionReceipt":
            raise ValueError("unexpected retained RPC method")
        if len(params) != 1:
            raise ValueError(f"panel evidence[{call_id}] receipt request params invalid")
        req_tx = _hash32(params[0], f"evidence[{call_id}].params[0]")
        raw_receipt = result
        if not isinstance(raw_receipt, dict):
            raise ValueError(f"panel evidence[{call_id}] receipt result is not an object")
        resp_tx = _hash32(raw_receipt.get("transactionHash"), f"evidence[{call_id}].txHash")
        if resp_tx != req_tx:
            raise ValueError(f"panel evidence[{call_id}] receipt txHash disagrees with request")
        resp_sha = str(entry["response_sha256"])
        prev = retained_receipts.get(req_tx)
        if prev is not None and prev["response_sha256"] != resp_sha:
            raise ValueError(f"conflicting retained receipts for tx {req_tx}")
        retained_receipts[req_tx] = {
            "evidence_id": call_id,
            "request_sha256": entry["request_sha256"],
            "response_sha256": resp_sha,
            "raw_receipt": raw_receipt,
        }
        receipt_entries_verified += 1

    burns_by_tx: dict[str, list[BurnRecord]] = defaultdict(list)
    for burn in panel.burns:
        burns_by_tx[burn.tx_hash].append(burn)
    verified_for_panel: dict[str, dict[str, Any]] = {}
    for receipt in panel.receipts:
        matched = retained_receipts.get(receipt.tx_hash)
        if matched is None:
            raise ValueError(
                f"panel receipt {receipt.tx_hash} missing verified retained rpc/ response file"
            )
        _verify_raw_receipt_matches_panel(
            receipt, matched["raw_receipt"], burns_by_tx[receipt.tx_hash]
        )
        verified_for_panel[receipt.tx_hash] = matched

    if len(verified_for_panel) != len(retained_receipts):
        raise ValueError("retained receipt omitted from panel")
    if verified_entries != panel.requests_used or cursor != panel.to_block + 1:
        raise ValueError("incomplete panel evidence count or eth_getLogs coverage")
    _verify_block_positions(panel, events, base_fees, block_hashes, verified_for_panel)
    _verify_retained_costs(panel, base_fees, headers, traces, verified_for_panel)

    if retained_headers is not None:
        # Block hashes were reconciled above, including against prior panels. Never replace
        # a complete header with a hash-only fallback or publish a partial merge on failure.
        headers.setdefault(panel.head_block, {"hash": panel.head_block_hash})
        for height in headers.keys() & retained_headers.keys():
            prior = retained_headers[height]
            if headers[height].keys() == {"hash"}:
                headers[height] = prior
            elif prior.keys() != {"hash"} and canonical_json(prior) != canonical_json(
                headers[height]
            ):
                raise ValueError("conflicting retained headers across panels")
        retained_headers.update(headers)

    summary = {
        "panel_evidence_entries_checked": verified_entries,
        "receipt_response_files_verified": receipt_entries_verified,
        "panel_receipts_matched": len(verified_for_panel),
        "sha256_all_verified": True,
    }
    return panel, verified_for_panel, summary


# --------------------------------------------------------------------------- log & fill decoders


def _raw_log_fields(log: Mapping[str, Any], position: int) -> tuple[str, list[str], bytes, int]:
    if not isinstance(log, Mapping):
        _malformed(f"logs[{position}] must be an object")
    if "removed" in log and log["removed"] is not False:
        _malformed(f"logs[{position}] is removed")
    address = _address(log.get("address"), f"logs[{position}].address")
    raw_topics = log.get("topics")
    if not isinstance(raw_topics, list):
        _malformed(f"logs[{position}].topics must be a list")
    topics = [_hash32(t, f"logs[{position}].topics[{i}]") for i, t in enumerate(raw_topics)]
    data = _hex_bytes(log.get("data", "0x"), f"logs[{position}].data")
    log_index = (
        _qty(log["logIndex"], f"logs[{position}].logIndex")
        if log.get("logIndex") is not None
        else position
    )
    return address, topics, data, log_index


def decode_ekubo_swap_log(
    log: Mapping[str, Any], receipt_log_position: int
) -> dict[str, Any] | None:
    """Decode the 116-byte anonymous Core swap, including its 32-byte post-state suffix."""
    address, topics, data, log_index = _raw_log_fields(log, receipt_log_position)
    if address != EKUBO_CORE or topics:
        return None
    if len(data) != EKUBO_SWAP_DATA_BYTES:
        _malformed(f"expected 116 bytes in Ekubo Core anonymous swap, got {len(data)}")
    sender = "0x" + data[0:20].hex()
    pool_id = "0x" + data[20:52].hex()
    delta0 = int.from_bytes(data[52:68], "big", signed=True)
    delta1 = int.from_bytes(data[68:84], "big", signed=True)
    return {
        "log_index": log_index,
        "receipt_log_position": receipt_log_position,
        "sender": sender,
        "pool_id": pool_id,
        "delta0": delta0,
        "delta1": delta1,
        "data_bytes": len(data),
        "is_known_eth_reth_pool": pool_id == EKUBO_ETH_RETH_POOL_ID,
    }


def decode_univ4_swap_log(
    log: Mapping[str, Any], receipt_log_position: int
) -> dict[str, Any] | None:
    """Decode one Uniswap v4 ``PoolManager`` ``Swap`` log with strict canonical validation."""
    address, topics, data, log_index = _raw_log_fields(log, receipt_log_position)
    if address != UNIV4_POOL_MANAGER or not topics or topics[0] != UNIV4_SWAP_TOPIC0:
        return None
    if len(topics) != 3:
        _malformed("UniV4 Swap log must have 3 topics")
    if len(data) != 6 * 32:
        _malformed(f"UniV4 Swap log data must be 192 bytes, got {len(data)}")
    pool_id = topics[1]
    sender = _topic_address(topics[2], "univ4.swap.sender")
    amount0 = _abi_signed_word(data[0:32], 128, "univ4.swap.amount0")
    amount1 = _abi_signed_word(data[32:64], 128, "univ4.swap.amount1")
    sqrt_price = _word_uint(data[64:96], "univ4.swap.sqrtPriceX96", 160)
    liquidity = _word_uint(data[96:128], "univ4.swap.liquidity", 128)
    tick = _abi_signed_word(data[128:160], 24, "univ4.swap.tick")
    fee_pips = _word_uint(data[160:192], "univ4.swap.fee", 24)
    return {
        "log_index": log_index,
        "receipt_log_position": receipt_log_position,
        "pool_id": pool_id,
        "sender": sender,
        "amount0": amount0,
        "amount1": amount1,
        "sqrt_price_x96": sqrt_price,
        "liquidity": liquidity,
        "tick": tick,
        "fee_pips": fee_pips,
        "is_known_eth_reth_pool": pool_id in DEFAULT_UNIV4_POOL_IDS,
    }


def decode_univ3_swap_log(
    log: Mapping[str, Any], receipt_log_position: int
) -> dict[str, Any] | None:
    """Decode one Uniswap v3 ``Swap`` log with strict canonical validation."""
    address, topics, data, log_index = _raw_log_fields(log, receipt_log_position)
    if not topics or topics[0] != UNIV3_SWAP_TOPIC0:
        return None
    if len(topics) != 3:
        _malformed("UniV3 Swap log must have 3 topics")
    if len(data) != 5 * 32:
        _malformed(f"UniV3 Swap log data must be 160 bytes, got {len(data)}")
    sender = _topic_address(topics[1], "univ3.swap.sender")
    recipient = _topic_address(topics[2], "univ3.swap.recipient")
    amount0 = _abi_signed_word(data[0:32], 256, "univ3.swap.amount0")
    amount1 = _abi_signed_word(data[32:64], 256, "univ3.swap.amount1")
    sqrt_price = _word_uint(data[64:96], "univ3.swap.sqrtPriceX96", 160)
    liquidity = _word_uint(data[96:128], "univ3.swap.liquidity", 128)
    tick = _abi_signed_word(data[128:160], 24, "univ3.swap.tick")
    return {
        "log_index": log_index,
        "receipt_log_position": receipt_log_position,
        "pool_address": address,
        "sender": sender,
        "recipient": recipient,
        "amount0": amount0,
        "amount1": amount1,
        "sqrt_price_x96": sqrt_price,
        "liquidity": liquidity,
        "tick": tick,
        "known_reth_weth_fee_pips": KNOWN_UNIV3_POOL_FEES.get(address),
    }


def _foreign_erc20_transfers_touching(
    raw_logs: Sequence[Mapping[str, Any]], venue_address: str
) -> bool:
    """True if any non-rETH, non-WETH ERC-20 Transfer touches ``venue_address``."""
    for pos, raw_log in enumerate(raw_logs):
        address, topics, data, _ = _raw_log_fields(raw_log, pos)
        if (
            len(topics) == 3
            and topics[0] == ERC20_TRANSFER_TOPIC0
            and len(data) == 32
            and address not in (RETH_TOKEN, WETH)
        ):
            try:
                src = _topic_address(topics[1], "transfer.from")
                dst = _topic_address(topics[2], "transfer.to")
            except MalformedResponse:
                continue
            if src == venue_address or dst == venue_address:
                return True
    return False


def _match_ekubo_fill(
    swaps: Sequence[Mapping[str, Any]],
    tx_reth_burned_wei: int,
    *,
    foreign_erc20: bool,
) -> dict[str, Any]:
    if tx_reth_burned_wei <= 0:
        return {"fill_match": "zero_burn", "fill_venue": "ekubo"}
    if foreign_erc20:
        return {"fill_match": "foreign_token_unverified", "fill_venue": "ekubo"}
    if any(s["pool_id"] != EKUBO_ETH_RETH_POOL_ID for s in swaps):
        return {"fill_match": "unknown_ekubo_pool", "fill_venue": "ekubo"}
    if not swaps or not all(s["delta0"] > 0 and s["delta1"] < 0 for s in swaps):
        return {"fill_match": "direction_mismatch", "fill_venue": "ekubo"}
    return _direct_fill(
        swaps,
        tx_reth_burned_wei,
        venue="ekubo",
        convention="delta0_eth_in_delta1_reth_out",
        reth_bought=sum(-s["delta1"] for s in swaps),
        eth_paid=sum(s["delta0"] for s in swaps),
    )


def _match_univ4_fill(
    swaps: Sequence[Mapping[str, Any]],
    tx_reth_burned_wei: int,
    *,
    foreign_erc20: bool,
) -> dict[str, Any]:
    if tx_reth_burned_wei <= 0:
        return {"fill_match": "zero_burn", "fill_venue": "univ4"}
    if foreign_erc20:
        return {"fill_match": "foreign_token_unverified", "fill_venue": "univ4"}
    pool_ids = {s["pool_id"] for s in swaps}
    if not pool_ids.issubset(DEFAULT_UNIV4_POOL_IDS):
        return {"fill_match": "unknown_univ4_pool", "fill_venue": "univ4"}
    if len(pool_ids) != 1:
        return {"fill_match": "multiple_univ4_pools", "fill_venue": "univ4"}
    # v4-core PoolManager._swap emits BalanceDelta from the caller's perspective.
    # Only native ETH paid (negative) for rETH received (positive) funds this comparison.
    if not all(s["amount0"] < 0 and s["amount1"] > 0 for s in swaps):
        return {"fill_match": "direction_mismatch", "fill_venue": "univ4"}
    return _direct_fill(
        swaps,
        tx_reth_burned_wei,
        venue="univ4",
        convention="reth_positive_eth_negative",
        reth_bought=sum(s["amount1"] for s in swaps),
        eth_paid=sum(-s["amount0"] for s in swaps),
    )


def _direct_fill(
    swaps: Sequence[Mapping[str, Any]],
    tx_reth_burned_wei: int,
    *,
    venue: str,
    convention: str,
    reth_bought: int,
    eth_paid: int,
) -> dict[str, Any]:
    """Compare a verified single-pool ETH to rETH route against the receipt's burns."""
    diff = reth_bought - tx_reth_burned_wei
    result: dict[str, Any] = {
        "fill_venue": venue,
        "fill_pool_id_or_address": swaps[0]["pool_id"],
        "reth_bought_wei": reth_bought,
        "reth_diff_wei": diff,
    }
    if abs(diff) > DUST_TOLERANCE_WEI:
        return {**result, "fill_match": "partial"}
    kind = "exact" if diff == 0 else "dust_1wei"
    return {
        **result,
        "fill_match": kind if len(swaps) == 1 else f"{kind}_multi_swap",
        "observed_sign_convention": convention,
        "observed_pair_orientation": "token0_eth_token1_reth",
        "eth_paid_wei": eth_paid,
    }


def _match_univ3_fill(
    swaps: Sequence[Mapping[str, Any]],
    tx_reth_burned_wei: int,
) -> dict[str, Any]:
    if tx_reth_burned_wei <= 0:
        return {"fill_match": "zero_burn", "fill_venue": "univ3"}
    if not all(s["known_reth_weth_fee_pips"] is not None for s in swaps):
        return {"fill_match": "unknown_univ3_pool", "fill_venue": "univ3"}
    nonzero = [s for s in swaps if s["amount0"] != 0 or s["amount1"] != 0]
    if not nonzero or not all(s["amount0"] < 0 and s["amount1"] > 0 for s in nonzero):
        return {"fill_match": "direction_mismatch", "fill_venue": "univ3"}
    reth_bought = sum(-s["amount0"] for s in nonzero)
    eth_paid = sum(s["amount1"] for s in nonzero)
    diff = reth_bought - tx_reth_burned_wei
    pools = sorted({str(s["pool_address"]) for s in nonzero})
    pool_label = pools[0] if len(pools) == 1 else None
    if diff == 0:
        kind = "exact" if len(nonzero) == 1 else "exact_multi_swap"
    elif abs(diff) <= DUST_TOLERANCE_WEI:
        kind = "dust_1wei" if len(nonzero) == 1 else "dust_1wei_multi_swap"
    else:
        return {
            "fill_match": "partial",
            "fill_venue": "univ3",
            "fill_pool_id_or_address": pool_label,
            "reth_bought_wei": reth_bought,
            "reth_diff_wei": diff,
        }
    return {
        "fill_match": kind,
        "fill_venue": "univ3",
        "fill_pool_id_or_address": pool_label,
        "observed_sign_convention": "amount0_reth_out_amount1_weth_in",
        "observed_pair_orientation": "token0_reth_token1_weth",
        "reth_bought_wei": reth_bought,
        "reth_diff_wei": diff,
        "eth_paid_wei": eth_paid,
    }


def _serialize_ekubo_swap(swap: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "log_index": swap["log_index"],
        "receipt_log_position": swap["receipt_log_position"],
        "sender": swap["sender"],
        "pool_id": swap["pool_id"],
        "delta0": str(swap["delta0"]),
        "delta1": str(swap["delta1"]),
        "data_bytes": swap["data_bytes"],
        "is_known_eth_reth_pool": swap["is_known_eth_reth_pool"],
    }


def _serialize_univ4_swap(swap: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "log_index": swap["log_index"],
        "receipt_log_position": swap["receipt_log_position"],
        "pool_id": swap["pool_id"],
        "sender": swap["sender"],
        "amount0": str(swap["amount0"]),
        "amount1": str(swap["amount1"]),
        "sqrt_price_x96": str(swap["sqrt_price_x96"]),
        "liquidity": str(swap["liquidity"]),
        "tick": swap["tick"],
        "fee_pips": swap["fee_pips"],
        "is_known_eth_reth_pool": swap["is_known_eth_reth_pool"],
    }


def _serialize_univ3_swap(swap: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "log_index": swap["log_index"],
        "receipt_log_position": swap["receipt_log_position"],
        "pool_address": swap["pool_address"],
        "sender": swap["sender"],
        "recipient": swap["recipient"],
        "amount0": str(swap["amount0"]),
        "amount1": str(swap["amount1"]),
        "sqrt_price_x96": str(swap["sqrt_price_x96"]),
        "liquidity": str(swap["liquidity"]),
        "tick": swap["tick"],
        "known_reth_weth_fee_pips": swap["known_reth_weth_fee_pips"],
    }


def decode_receipt_fill(
    receipt: ReceiptRecord,
    raw_receipt: Mapping[str, Any],
    tx_burns: Sequence[BurnRecord],
    *,
    burner_class: BurnerClass,
    coinbase_transfer_wei: int | None,
    evidence_id: int,
    response_sha256: str,
) -> dict[str, Any]:
    """Decode all venue swap logs in one verified receipt and compute realized economics."""
    if not tx_burns:
        raise ValueError(f"receipt {receipt.tx_hash} has no associated burn records")
    raw_logs = raw_receipt.get("logs")
    if not isinstance(raw_logs, list):
        _malformed(f"receipt {receipt.tx_hash} logs must be a list")

    ekubo_swaps: list[dict[str, Any]] = []
    univ4_swaps: list[dict[str, Any]] = []
    univ3_swaps: list[dict[str, Any]] = []
    for pos, raw_log in enumerate(raw_logs):
        ekubo = decode_ekubo_swap_log(raw_log, pos)
        if ekubo is not None:
            ekubo_swaps.append(ekubo)
            continue
        univ4 = decode_univ4_swap_log(raw_log, pos)
        if univ4 is not None:
            univ4_swaps.append(univ4)
            continue
        univ3 = decode_univ3_swap_log(raw_log, pos)
        if univ3 is not None:
            univ3_swaps.append(univ3)

    venue_flags = (bool(ekubo_swaps), bool(univ4_swaps), bool(univ3_swaps))
    venue_count = sum(int(flag) for flag in venue_flags)
    if venue_count > 1:
        venue_class = "multi_venue"
    elif ekubo_swaps:
        venue_class = "ekubo_only"
    elif univ4_swaps:
        venue_class = "univ4_only"
    elif univ3_swaps:
        venue_class = "univ3_only"
    elif classify_receipt(receipt) is BurnerClass.INVENTORY_LIKE:
        venue_class = "inventory_only"
    else:
        venue_class = "other"

    tx_reth_burned_wei = sum(b.reth_wei for b in tx_burns)
    tx_eth_redeemed_wei = sum(b.eth_wei for b in tx_burns)
    gas_cost_wei = receipt.gas_used * receipt.effective_gas_price_wei

    if venue_class == "ekubo_only":
        foreign = _foreign_erc20_transfers_touching(raw_logs, EKUBO_CORE)
        match = _match_ekubo_fill(ekubo_swaps, tx_reth_burned_wei, foreign_erc20=foreign)
    elif venue_class == "univ4_only":
        foreign = _foreign_erc20_transfers_touching(raw_logs, UNIV4_POOL_MANAGER)
        match = _match_univ4_fill(univ4_swaps, tx_reth_burned_wei, foreign_erc20=foreign)
    elif venue_class == "univ3_only":
        match = _match_univ3_fill(univ3_swaps, tx_reth_burned_wei)
    elif venue_class == "multi_venue":
        match = {"fill_match": "multi_venue"}
    elif venue_class == "inventory_only":
        match = {"fill_match": "inventory_no_swap"}
    else:
        match = {"fill_match": "other_venue"}

    eth_paid_wei: int | None = match.get("eth_paid_wei")
    reth_bought_wei: int | None = match.get("reth_bought_wei")
    reth_diff_wei: int | None = match.get("reth_diff_wei")
    realized_gross_wei: int | None = None
    realized_net_before_bribe_wei: int | None = None
    realized_net_after_traced_bribe_wei: int | None = None
    realized_effective_cost_wad: int | None = None
    realized_spread_bps: int | None = None
    gas_share_of_gross_bps: int | None = None

    if eth_paid_wei is not None:
        realized_gross_wei = tx_eth_redeemed_wei - eth_paid_wei
        realized_net_before_bribe_wei = realized_gross_wei - gas_cost_wei
        if coinbase_transfer_wei is not None:
            realized_net_after_traced_bribe_wei = (
                realized_net_before_bribe_wei - coinbase_transfer_wei
            )
        if reth_bought_wei is not None and reth_bought_wei > 0:
            realized_effective_cost_wad = _ceil_div(eth_paid_wei * WAD, reth_bought_wei)
        if tx_eth_redeemed_wei > 0:
            realized_spread_bps = realized_gross_wei * BPS_SCALE // tx_eth_redeemed_wei
        if realized_gross_wei > 0:
            gas_share_of_gross_bps = gas_cost_wei * BPS_SCALE // realized_gross_wei

    base_fee_band = (
        None
        if receipt.base_fee_wei is None
        else BASE_FEE_BAND_LABELS[assign_base_fee_band(receipt.base_fee_wei)]
    )
    return {
        "block_number": receipt.block_number,
        "block_hash": _hash32(raw_receipt.get("blockHash"), "raw_receipt.blockHash"),
        "tx_hash": receipt.tx_hash,
        "tx_index": tx_burns[0].tx_index,
        "burners": sorted({b.burner for b in tx_burns}),
        "tx_burn_count": len(tx_burns),
        "burner_class": burner_class.value,
        "size_bucket": SIZE_BUCKET_LABELS[assign_size_bucket(tx_reth_burned_wei)],
        "base_fee_wei": None if receipt.base_fee_wei is None else str(receipt.base_fee_wei),
        "base_fee_band": base_fee_band,
        "tx_reth_burned_wei": str(tx_reth_burned_wei),
        "tx_eth_redeemed_wei": str(tx_eth_redeemed_wei),
        "gas_used": receipt.gas_used,
        "effective_gas_price_wei": str(receipt.effective_gas_price_wei),
        "gas_cost_wei": str(gas_cost_wei),
        "coinbase_transfer_wei": (
            None if coinbase_transfer_wei is None else str(coinbase_transfer_wei)
        ),
        "venue_class": venue_class,
        "ekubo_swaps": [_serialize_ekubo_swap(s) for s in ekubo_swaps],
        "univ4_swaps": [_serialize_univ4_swap(s) for s in univ4_swaps],
        "univ3_swaps": [_serialize_univ3_swap(s) for s in univ3_swaps],
        "fill_match": match["fill_match"],
        "fill_venue": match.get("fill_venue"),
        "fill_pool_id_or_address": match.get("fill_pool_id_or_address"),
        "observed_sign_convention": match.get("observed_sign_convention"),
        "observed_pair_orientation": match.get("observed_pair_orientation"),
        "reth_bought_wei": None if reth_bought_wei is None else str(reth_bought_wei),
        "reth_diff_wei": None if reth_diff_wei is None else str(reth_diff_wei),
        "eth_paid_wei": None if eth_paid_wei is None else str(eth_paid_wei),
        "realized_effective_cost_wad": (
            None if realized_effective_cost_wad is None else str(realized_effective_cost_wad)
        ),
        "realized_gross_wei": None if realized_gross_wei is None else str(realized_gross_wei),
        "realized_net_before_bribe_wei": (
            None if realized_net_before_bribe_wei is None else str(realized_net_before_bribe_wei)
        ),
        "realized_net_after_traced_bribe_wei": (
            None
            if realized_net_after_traced_bribe_wei is None
            else str(realized_net_after_traced_bribe_wei)
        ),
        "realized_spread_bps": realized_spread_bps,
        "gas_share_of_gross_bps": gas_share_of_gross_bps,
        "receipt_evidence_id": evidence_id,
        "receipt_response_sha256": response_sha256,
    }


def decode_all_receipt_fills(
    panel: BurnPanel,
    verified_receipts: Mapping[str, Mapping[str, Any]],
    classes: Mapping[str, BurnerClass],
) -> list[dict[str, Any]]:
    """Decode every receipt in ``panel.receipts`` in deterministic ``(block, tx_index, tx)``."""
    tx_burns: dict[str, list[BurnRecord]] = defaultdict(list)
    for burn in sorted(panel.burns, key=lambda b: (b.block_number, b.log_index)):
        tx_burns[burn.tx_hash].append(burn)
    trace = panel.trace_probe
    ordered_receipts = sorted(
        panel.receipts,
        key=lambda r: (r.block_number, tx_burns[r.tx_hash][0].tx_index, r.tx_hash),
    )
    rows: list[dict[str, Any]] = []
    for receipt in ordered_receipts:
        burns = tx_burns[receipt.tx_hash]
        burner_class = classes.get(burns[0].burner, BurnerClass.UNKNOWN)
        coinbase = (
            trace.coinbase_transfer_wei
            if trace.status == "supported" and trace.tx_hash == receipt.tx_hash
            else None
        )
        retained = verified_receipts[receipt.tx_hash]
        rows.append(
            decode_receipt_fill(
                receipt,
                retained["raw_receipt"],
                burns,
                burner_class=burner_class,
                coinbase_transfer_wei=coinbase,
                evidence_id=int(retained["evidence_id"]),
                response_sha256=str(retained["response_sha256"]),
            )
        )
    return rows


# --------------------------------------------------------------------------- offline aggregates


def _receipt_segment(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    items = list(rows)
    exact = sum(1 for r in items if r["fill_match"] in EXACT_MATCH_KINDS)
    dust = sum(1 for r in items if r["fill_match"] in DUST_MATCH_KINDS)
    matched = [r for r in items if r["eth_paid_wei"] is not None]
    gross = [int(r["realized_gross_wei"]) for r in matched]
    net = [int(r["realized_net_before_bribe_wei"]) for r in matched]
    spread_bps = [
        int(r["realized_spread_bps"]) for r in matched if r["realized_spread_bps"] is not None
    ]
    gas_share_bps = [
        int(r["gas_share_of_gross_bps"]) for r in matched if r["gas_share_of_gross_bps"] is not None
    ]
    gross_nonpos = sum(1 for v in gross if v <= 0)
    net_nonpos = sum(1 for v in net if v <= 0)
    return {
        "n_receipts": len(items),
        "n_exact_fill": exact,
        "n_dust_1wei_fill": dust,
        "n_realized_matched": len(matched),
        "n_unmatched_or_partial": len(items) - len(matched),
        "tx_reth_burned_sum_wei": str(sum(int(r["tx_reth_burned_wei"]) for r in items)),
        "tx_eth_redeemed_sum_wei": str(sum(int(r["tx_eth_redeemed_wei"]) for r in items)),
        "gas_used": integer_stats(int(r["gas_used"]) for r in items),
        "gas_cost_wei": integer_stats((int(r["gas_cost_wei"]) for r in items), as_decimal_str=True),
        "eth_paid_sum_wei": (
            str(sum(int(r["eth_paid_wei"]) for r in matched)) if matched else None
        ),
        "realized_gross_sum_wei": str(sum(gross)) if gross else None,
        "realized_gross_wei": integer_stats(gross, as_decimal_str=True),
        "realized_gross_nonpositive": _share(gross_nonpos, len(gross)),
        "realized_net_before_bribe_sum_wei": str(sum(net)) if net else None,
        "realized_net_before_bribe_wei": integer_stats(net, as_decimal_str=True),
        "realized_net_before_bribe_nonpositive": _share(net_nonpos, len(net)),
        "realized_spread_bps": integer_stats(spread_bps),
        "gas_share_of_gross_bps": integer_stats(gas_share_bps),
    }


def compute_receipt_aggregates(receipt_fills: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compute exact pure-integer receipt aggregates by venue, size bucket, and discovered pools."""
    by_venue = {
        venue: _receipt_segment(r for r in receipt_fills if r["venue_class"] == venue)
        for venue in VENUE_CLASSES
    }
    by_size = {
        label: _receipt_segment(r for r in receipt_fills if r["size_bucket"] == label)
        for label in SIZE_BUCKET_LABELS
    }
    by_venue_size = {
        venue: {
            label: _receipt_segment(
                r for r in receipt_fills if r["venue_class"] == venue and r["size_bucket"] == label
            )
            for label in SIZE_BUCKET_LABELS
        }
        for venue in VENUE_CLASSES
    }

    ekubo_swaps_by_pool: Counter[str] = Counter()
    ekubo_receipts_by_pool: dict[str, set[str]] = defaultdict(set)
    v4_swaps_by_pool: Counter[str] = Counter()
    v4_receipts_by_pool: dict[str, set[str]] = defaultdict(set)
    v4_orientations_by_pool: dict[str, set[str]] = defaultdict(set)
    v4_signs_by_pool: dict[str, set[str]] = defaultdict(set)
    v3_swaps_by_pool: Counter[str] = Counter()
    v3_receipts_by_pool: dict[str, set[str]] = defaultdict(set)
    v4_sign_counts: Counter[str] = Counter()

    for r in receipt_fills:
        tx = str(r["tx_hash"])
        for s in r["ekubo_swaps"]:
            pid = str(s["pool_id"])
            ekubo_swaps_by_pool[pid] += 1
            ekubo_receipts_by_pool[pid].add(tx)
        for s in r["univ4_swaps"]:
            pid = str(s["pool_id"])
            v4_swaps_by_pool[pid] += 1
            v4_receipts_by_pool[pid].add(tx)
        for s in r["univ3_swaps"]:
            addr = str(s["pool_address"])
            v3_swaps_by_pool[addr] += 1
            v3_receipts_by_pool[addr].add(tx)
        if r["fill_venue"] == "univ4" and r["observed_sign_convention"] is not None:
            conv = str(r["observed_sign_convention"])
            v4_sign_counts[conv] += 1
            if r["fill_pool_id_or_address"] is not None:
                pid = str(r["fill_pool_id_or_address"])
                v4_signs_by_pool[pid].add(conv)
                if r["observed_pair_orientation"] is not None:
                    v4_orientations_by_pool[pid].add(str(r["observed_pair_orientation"]))

    discovered_pools = {
        "ekubo": [
            {
                "pool_id": pid,
                "swap_count": count,
                "receipt_count": len(ekubo_receipts_by_pool[pid]),
                "is_known_eth_reth_pool": pid == EKUBO_ETH_RETH_POOL_ID,
            }
            for pid, count in sorted(ekubo_swaps_by_pool.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
        "univ4": [
            {
                "pool_id": pid,
                "swap_count": count,
                "receipt_count": len(v4_receipts_by_pool[pid]),
                "is_known_eth_reth_pool": pid in DEFAULT_UNIV4_POOL_IDS,
                "observed_orientations": sorted(v4_orientations_by_pool.get(pid, set())),
                "observed_sign_conventions": sorted(v4_signs_by_pool.get(pid, set())),
            }
            for pid, count in sorted(v4_swaps_by_pool.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
        "univ3": [
            {
                "pool_address": addr,
                "swap_count": count,
                "receipt_count": len(v3_receipts_by_pool[addr]),
                "known_reth_weth_fee_pips": KNOWN_UNIV3_POOL_FEES.get(addr),
            }
            for addr, count in sorted(v3_swaps_by_pool.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
    }

    return {
        "all": _receipt_segment(receipt_fills),
        "venue_counts": {venue: by_venue[venue]["n_receipts"] for venue in VENUE_CLASSES},
        "by_venue": by_venue,
        "by_size_bucket": by_size,
        "by_venue_and_size_bucket": by_venue_size,
        "discovered_pools": discovered_pools,
        "univ4_sign_convention": {
            "matched_receipts": sum(v4_sign_counts.values()),
            "counts_by_convention": dict(sorted(v4_sign_counts.items())),
            "consistent": len(v4_sign_counts) <= 1,
        },
    }


# --------------------------------------------------------------------------- block & v4 selection


def _spread(items: Sequence[int], k: int) -> list[int]:
    n = len(items)
    if k <= 0 or n == 0:
        return []
    if k >= n:
        return list(items)
    if k == 1:
        return [items[(n - 1) // 2]]
    return [items[i * (n - 1) // (k - 1)] for i in range(k)]


def select_blocks(panel: BurnPanel, max_blocks: int) -> list[int]:
    """Deterministic stratified sample of unique burn blocks, ascending (receipt blocks first)."""
    if type(max_blocks) is not int or max_blocks < 0:
        raise ValueError("max_blocks must be a non-negative integer")
    receipt_txs = {receipt.tx_hash for receipt in panel.receipts}
    all_blocks = {burn.block_number for burn in panel.burns}
    receipt_blocks = sorted({b.block_number for b in panel.burns if b.tx_hash in receipt_txs})
    if len(receipt_blocks) >= max_blocks:
        return sorted(_spread(receipt_blocks, max_blocks))
    chosen = set(receipt_blocks)
    remaining = max_blocks - len(chosen)
    tracked_all = {b.block_number for b in panel.burns if b.burner == panel.tracked_burner}
    tracked = sorted(tracked_all - chosen)
    rest = sorted(all_blocks - tracked_all - chosen)
    k_tracked = min(len(tracked), (remaining + 1) // 2)
    k_rest = min(len(rest), remaining - k_tracked)
    k_tracked = min(len(tracked), remaining - k_rest)
    chosen.update(_spread(tracked, k_tracked))
    chosen.update(_spread(rest, k_rest))
    return sorted(chosen)


def block_quote_amounts(panel: BurnPanel, burn_block: int) -> tuple[int, ...]:
    """Sorted unique positive rETH burn amounts (per-burn + multi-burn tx totals) in block."""
    burns = [b for b in panel.burns if b.block_number == burn_block]
    amounts: set[int] = {b.reth_wei for b in burns if b.reth_wei > 0}
    by_tx: dict[str, list[BurnRecord]] = defaultdict(list)
    for b in burns:
        by_tx[b.tx_hash].append(b)
    for tx_burns in by_tx.values():
        if len(tx_burns) > 1:
            total = sum(b.reth_wei for b in tx_burns)
            if total > 0:
                amounts.add(total)
    return tuple(sorted(amounts))


# --------------------------------------------------------------------------- Multicall3 & QuoterV2


def encode_quote_exact_output_single(
    token_in: str,
    token_out: str,
    amount_out: int,
    fee_pips: int,
    sqrt_price_limit_x96: int = 0,
) -> bytes:
    """Encode UniV3 ``QuoterV2.quoteExactOutputSingle`` calldata."""
    if type(amount_out) is not int or not 0 < amount_out < (1 << 256):
        raise ValueError("amount_out must be a positive uint256")
    if type(fee_pips) is not int or not 0 <= fee_pips <= 0xFFFFFF:
        raise ValueError("fee_pips must be a uint24")
    if type(sqrt_price_limit_x96) is not int or not 0 <= sqrt_price_limit_x96 < (1 << 160):
        raise ValueError("sqrt_price_limit_x96 must be a uint160")
    payload = abi_encode(
        ["(address,address,uint256,uint24,uint160)"],
        [(token_in, token_out, amount_out, fee_pips, sqrt_price_limit_x96)],
    )
    return SEL_QUOTE_EXACT_OUTPUT_SINGLE + payload


def block_subcalls(
    pre_block: int,
    v4_pool_ids: Sequence[str],
    quote_amounts: Sequence[int],
) -> list[tuple[str, bytes]]:
    """Ordered ``(target, calldata)`` subcalls read at ``pre_block`` (= burn block - 1)."""
    if type(pre_block) is not int or pre_block < 1:
        raise ValueError("pre_block must be a positive integer")
    calls: list[tuple[str, bytes]] = [
        (MULTICALL3, SEL_GET_BLOCK_NUMBER),
        (MULTICALL3, SEL_GET_BLOCK_HASH + (pre_block - 1).to_bytes(32, "big")),
        (RETH_TOKEN, SEL_GET_EXCHANGE_RATE),
    ]
    for address, _ in UNIV3_POOLS:
        calls.extend(
            (address, selector)
            for selector in (SEL_TOKEN0, SEL_TOKEN1, SEL_FEE, SEL_SLOT0, SEL_LIQUIDITY)
        )
    for pool_id in v4_pool_ids:
        pool_bytes = bytes.fromhex(_hash32(pool_id, "v4_pool_id")[2:])
        calls.append((UNIV4_STATE_VIEW, SEL_GET_SLOT0 + pool_bytes))
        calls.append((UNIV4_STATE_VIEW, SEL_GET_LIQUIDITY + pool_bytes))
    for amount in quote_amounts:
        for _, fee_pips in UNIV3_POOLS:
            calls.append(
                (
                    UNIV3_QUOTER_V2,
                    encode_quote_exact_output_single(WETH, RETH_TOKEN, amount, fee_pips, 0),
                )
            )
    return calls


def encode_aggregate3(calls: Sequence[tuple[str, bytes]]) -> str:
    """Encode ``Multicall3.aggregate3`` calldata with ``allowFailure = true`` on every subcall."""
    payload = abi_encode(
        ["(address,bool,bytes)[]"], [[(target, True, data) for target, data in calls]]
    )
    return "0x" + (SEL_AGGREGATE3 + payload).hex()


def decode_aggregate3_raw(result: object, expected: int) -> list[tuple[bool, bytes]]:
    """Strictly decode ``(bool success, bytes returnData)[]`` without dropping failures."""
    if not isinstance(result, str) or _HEX_DATA.fullmatch(result) is None:
        _malformed("eth_call result must be 0x-prefixed even-length hex")
    raw = bytes.fromhex(result[2:])
    try:
        (items,) = abi_decode(["(bool,bytes)[]"], raw)
    except (DecodingError, ValueError, OverflowError) as exc:
        raise MalformedResponse(f"aggregate3 return undecodable: {type(exc).__name__}") from exc
    if abi_encode(["(bool,bytes)[]"], [list(items)]) != raw:
        _malformed("aggregate3 return is not canonically encoded")
    if len(items) != expected:
        _malformed(f"aggregate3 returned {len(items)} results, expected {expected}")
    return [(bool(success), bytes(data)) for success, data in items]


def _parse_v4_state_pair(
    pool_id: str,
    slot0_res: tuple[bool, bytes],
    liq_res: tuple[bool, bytes],
    exchange_rate_wad: int,
) -> dict[str, Any]:
    slot0_ok, slot0_data = slot0_res
    liq_ok, liq_data = liq_res
    base: dict[str, Any] = {
        "pool_id": pool_id,
        "status": "call_reverted",
        "sqrt_price_x96": None,
        "tick": None,
        "protocol_fee": None,
        "lp_fee": None,
        "swap_fee_pips": None,
        "liquidity": None,
        "price_token1_per_token0_wad": None,
        "price_token0_per_token1_wad": None,
        "pair_orientation": None,
        "orientation_source": None,
        "eth_per_reth_spot_wad": None,
        "effective_cost_wad": None,
    }
    if not slot0_ok:
        return base
    if len(slot0_data) != 4 * 32:
        _malformed(f"StateView.getSlot0({pool_id}) must return 4 words, got {len(slot0_data)}")
    sqrt_price = _word_uint(slot0_data[0:32], "v4.slot0.sqrtPriceX96", 160)
    tick = _abi_signed_word(slot0_data[32:64], 24, "v4.slot0.tick")
    protocol_fee = _word_uint(slot0_data[64:96], "v4.slot0.protocolFee", 24)
    lp_fee = _word_uint(slot0_data[96:128], "v4.slot0.lpFee", 24)
    if sqrt_price == 0:
        return {**base, "status": "uninitialized", "sqrt_price_x96": 0, "tick": tick}

    liquidity: int | None = None
    if liq_ok:
        liquidity = _word_uint(liq_data, "v4.liquidity", 128)
    p10 = spot_rate_wad(sqrt_price)
    p01 = inverse_spot_rate_wad(sqrt_price)
    direct = pool_id in DEFAULT_UNIV4_POOL_IDS
    swap_fee = (
        v4_effective_swap_fee_pips(lp_fee, protocol_fee, zero_for_one=True) if direct else None
    )
    # Price proximity only rejects inconsistent data. It never establishes currency identity.
    if not direct:
        status = "unknown_univ4_pool"
    elif not liq_ok:
        status = "liquidity_call_reverted"
    elif not liquidity:
        status = "zero_liquidity"
    elif swap_fee is None:
        status = "invalid_swap_fee"
    elif not exchange_rate_wad * 85 <= p01 * 100 <= exchange_rate_wad * 115:
        status = "price_sanity_mismatch"
    else:
        status = "ok"
    eff_cost = (
        inverse_effective_cost_wad(sqrt_price, swap_fee)
        if status == "ok" and swap_fee is not None
        else None
    )
    return {
        "pool_id": pool_id,
        "status": status,
        "sqrt_price_x96": sqrt_price,
        "tick": tick,
        "protocol_fee": protocol_fee,
        "lp_fee": lp_fee,
        "swap_fee_pips": swap_fee,
        "liquidity": liquidity,
        "price_token1_per_token0_wad": p10,
        "price_token0_per_token1_wad": p01,
        "pair_orientation": "token0_eth_token1_reth" if direct else "non_reth_eth_or_unverified",
        "orientation_source": "mainnet_pool_allowlist" if direct else "unverified",
        "eth_per_reth_spot_wad": p01 if direct else None,
        "effective_cost_wad": eff_cost,
    }


def _parse_quoterv2_result(
    pool_address: str,
    fee_pips: int,
    amount_out: int,
    result: tuple[bool, bytes],
    pool_spot_effective_cost_wad: int,
) -> dict[str, Any]:
    spot_buy = buy_cost_wei(amount_out, pool_spot_effective_cost_wad)
    ok, data = result
    if not ok:
        return {
            "pool_address": pool_address,
            "fee_pips": fee_pips,
            "status": "insufficient_liquidity",
            "amount_in_wei": None,
            "sqrt_price_x96_after": None,
            "initialized_ticks_crossed": None,
            "gas_estimate": None,
            "executable_cost_wad": None,
            "spot_buy_cost_wei": spot_buy,
            "price_impact_wei": None,
            "price_impact_bps": None,
            "revert_selector": ("0x" + data[:4].hex()) if len(data) >= 4 else None,
            "revert_data_len": len(data),
        }
    if len(data) != 4 * 32:
        _malformed(f"QuoterV2 must return 4 words (128 bytes), got {len(data)}")
    amount_in = _word_uint(data[0:32], "quoter.amountIn", 256)
    if amount_in == 0:
        _malformed("QuoterV2 returned zero amountIn for positive amountOut")
    sqrt_after = _word_uint(data[32:64], "quoter.sqrtPriceX96After", 160)
    if sqrt_after == 0:
        _malformed("QuoterV2 returned zero sqrtPriceX96After")
    ticks_crossed = _word_uint(data[64:96], "quoter.initializedTicksCrossed", 32)
    gas_estimate = _word_uint(data[96:128], "quoter.gasEstimate", 256)
    exec_cost_wad = _ceil_div(amount_in * WAD, amount_out)
    impact_wei = amount_in - spot_buy
    impact_bps = (impact_wei * BPS_SCALE // spot_buy) if spot_buy > 0 else None
    return {
        "pool_address": pool_address,
        "fee_pips": fee_pips,
        "status": "quoted",
        "amount_in_wei": amount_in,
        "sqrt_price_x96_after": sqrt_after,
        "initialized_ticks_crossed": ticks_crossed,
        "gas_estimate": gas_estimate,
        "executable_cost_wad": exec_cost_wad,
        "spot_buy_cost_wei": spot_buy,
        "price_impact_wei": impact_wei,
        "price_impact_bps": impact_bps,
        "revert_selector": None,
        "revert_data_len": 0,
    }


def parse_block_state(
    burn_block: int,
    results: Sequence[tuple[bool, bytes]],
    *,
    v4_pool_ids: Sequence[str],
    quote_amounts: Sequence[int],
) -> dict[str, Any]:
    """Validate one block's Multicall3 subcall returns across UniV3, UniV4, and QuoterV2."""
    pre_block = burn_block - 1
    expected = MANDATORY_SUBCALLS + 2 * len(v4_pool_ids) + len(quote_amounts) * len(UNIV3_POOLS)
    if len(results) != expected:
        _malformed(f"unexpected subcall result count {len(results)} != {expected}")

    failed_mandatory = [idx for idx in range(MANDATORY_SUBCALLS) if results[idx][0] is not True]
    if failed_mandatory:
        raise ReconstructionFault(
            "pre_state", "SubcallFailed", f"mandatory subcall indexes {failed_mandatory}"
        )

    reported = _word_uint(results[0][1], "getBlockNumber")
    if reported != pre_block:
        raise ReconstructionFault(
            "pre_state", "BlockNumberMismatch", f"eth_call at {pre_block} reported {reported}"
        )
    parent_hash = _word_uint(results[1][1], "getBlockHash")
    if parent_hash == 0:
        _malformed("getBlockHash(pre_block - 1) returned zero")
    exchange_rate = _word_uint(results[2][1], "getExchangeRate")
    if exchange_rate == 0:
        _malformed("rETH exchange rate is zero")

    univ3_pools: list[dict[str, Any]] = []
    univ3_cost_by_addr: dict[str, int] = {}
    for idx, (address, fee_pips) in enumerate(UNIV3_POOLS):
        offset = HEADER_SUBCALLS + UNIV3_POOL_SUBCALLS * idx
        part = [results[offset + j][1] for j in range(UNIV3_POOL_SUBCALLS)]
        token0 = _word_address(part[0], "token0")
        token1 = _word_address(part[1], "token1")
        if token0 != RETH_TOKEN or token1 != WETH:
            raise ReconstructionFault(
                "pre_state", "PoolTokenMismatch", f"{address} token0={token0} token1={token1}"
            )
        fee_read = _word_uint(part[2], "fee", 24)
        if fee_read != fee_pips:
            raise ReconstructionFault(
                "pre_state", "PoolFeeMismatch", f"{address} fee {fee_read} != {fee_pips}"
            )
        slot0 = part[3]
        if len(slot0) != 7 * 32:
            _malformed("slot0 must return seven words")
        sqrt_price = _word_uint(slot0[:32], "slot0.sqrtPriceX96", 160)
        if sqrt_price == 0:
            _malformed("slot0.sqrtPriceX96 is zero (uninitialized pool)")
        tick = _abi_signed_word(slot0[32:64], 24, "slot0.tick")
        liquidity = _word_uint(part[4], "liquidity", 128)
        eff_cost = effective_cost_wad(sqrt_price, fee_pips)
        univ3_cost_by_addr[address] = eff_cost
        univ3_pools.append(
            {
                "address": address,
                "fee_pips": fee_pips,
                "token0": token0,
                "token1": token1,
                "sqrt_price_x96": sqrt_price,
                "tick": tick,
                "liquidity": liquidity,
                "spot_rate_wad": spot_rate_wad(sqrt_price),
                "effective_cost_wad": eff_cost,
            }
        )
    best_v3 = select_best_pool(univ3_pools)

    cursor = MANDATORY_SUBCALLS
    univ4_pools: list[dict[str, Any]] = []
    for pool_id in v4_pool_ids:
        univ4_pools.append(
            _parse_v4_state_pair(
                pool_id,
                results[cursor],
                results[cursor + 1],
                exchange_rate,
            )
        )
        cursor += 2
    best_v4 = select_best_pool(univ4_pools)

    quoterv2_quotes: dict[str, list[dict[str, Any]]] = {}
    for amount in quote_amounts:
        entries: list[dict[str, Any]] = []
        for address, fee_pips in UNIV3_POOLS:
            entries.append(
                _parse_quoterv2_result(
                    address, fee_pips, amount, results[cursor], univ3_cost_by_addr[address]
                )
            )
            cursor += 1
        quoterv2_quotes[str(amount)] = entries

    return {
        "block_number": burn_block,
        "pre_state_block": pre_block,
        "pre_state_parent_hash": "0x" + parent_hash.to_bytes(32, "big").hex(),
        "exchange_rate_wad": exchange_rate,
        "univ3_pools": univ3_pools,
        "best_univ3_spot_pool": None if best_v3 is None else best_v3["address"],
        "univ4_pools": univ4_pools,
        "best_univ4_spot_pool": None if best_v4 is None else best_v4["pool_id"],
        "univ3_quoterv2_quotes": quoterv2_quotes,
    }


def _opt_str(value: int | None) -> str | None:
    return None if value is None else str(value)


def _block_state_json(state: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "block_number": state["block_number"],
        "pre_state_block": state["pre_state_block"],
        "pre_state_parent_hash": state["pre_state_parent_hash"],
        "exchange_rate_wad": str(state["exchange_rate_wad"]),
        "best_univ3_spot_pool": state["best_univ3_spot_pool"],
        "best_univ4_spot_pool": state["best_univ4_spot_pool"],
        "univ3_pools": [
            {
                **p,
                "sqrt_price_x96": str(p["sqrt_price_x96"]),
                "liquidity": str(p["liquidity"]),
                "spot_rate_wad": str(p["spot_rate_wad"]),
                "effective_cost_wad": str(p["effective_cost_wad"]),
            }
            for p in state["univ3_pools"]
        ],
        "univ4_pools": [
            {
                **p,
                "sqrt_price_x96": _opt_str(p["sqrt_price_x96"]),
                "liquidity": _opt_str(p["liquidity"]),
                "price_token1_per_token0_wad": _opt_str(p["price_token1_per_token0_wad"]),
                "price_token0_per_token1_wad": _opt_str(p["price_token0_per_token1_wad"]),
                "eth_per_reth_spot_wad": _opt_str(p["eth_per_reth_spot_wad"]),
                "effective_cost_wad": _opt_str(p["effective_cost_wad"]),
            }
            for p in state["univ4_pools"]
        ],
        "univ3_quoterv2_quotes": {
            amount_key: [
                {
                    **q,
                    "amount_in_wei": _opt_str(q["amount_in_wei"]),
                    "sqrt_price_x96_after": _opt_str(q["sqrt_price_x96_after"]),
                    "gas_estimate": _opt_str(q["gas_estimate"]),
                    "executable_cost_wad": _opt_str(q["executable_cost_wad"]),
                    "spot_buy_cost_wei": _opt_str(q["spot_buy_cost_wei"]),
                    "price_impact_wei": _opt_str(q["price_impact_wei"]),
                }
                for q in entries
            ]
            for amount_key, entries in state["univ3_quoterv2_quotes"].items()
        },
    }


# --------------------------------------------------------------------------- per-burn & overlap


def _select_best_quoterv2(quotes: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    best: Mapping[str, Any] | None = None
    for q in quotes:
        if q["status"] != "quoted" or q["amount_in_wei"] is None:
            continue
        if best is None or q["amount_in_wei"] < best["amount_in_wei"]:
            best = q
    return best


def _quote_summary_for_amount(
    state: Mapping[str, Any], reth_wei: int
) -> tuple[str, Mapping[str, Any] | None, list[Mapping[str, Any]]]:
    if reth_wei == 0:
        return "zero_amount", None, []
    quotes = state["univ3_quoterv2_quotes"].get(str(reth_wei), [])
    best = _select_best_quoterv2(quotes)
    if best is not None:
        return "quoted", best, quotes
    return "insufficient_liquidity", None, quotes


def compute_burn_rows(
    panel: BurnPanel,
    states: Mapping[int, Mapping[str, Any]],
    classes: Mapping[str, BurnerClass],
) -> list[dict[str, Any]]:
    """One row per panel burn whose block pre-state was fetched, comparing spot vs QuoterV2."""
    receipts: dict[str, ReceiptRecord] = {r.tx_hash: r for r in panel.receipts}
    tx_burns: dict[str, list[BurnRecord]] = defaultdict(list)
    for burn in panel.burns:
        tx_burns[burn.tx_hash].append(burn)
    trace = panel.trace_probe
    rows: list[dict[str, Any]] = []

    for burn in sorted(panel.burns, key=lambda b: (b.block_number, b.log_index)):
        state = states.get(burn.block_number)
        if state is None:
            continue
        burner_class = classes.get(burn.burner, BurnerClass.UNKNOWN)
        siblings = tx_burns[burn.tx_hash]
        weight_sum = sum(b.reth_wei for b in siblings)
        receipt = receipts.get(burn.tx_hash)
        gas_cost = (
            None
            if receipt is None
            else _allocate_ceil(
                receipt.gas_used * receipt.effective_gas_price_wei,
                burn.reth_wei,
                weight_sum,
                len(siblings),
            )
        )
        coinbase = (
            _allocate_ceil(trace.coinbase_transfer_wei, burn.reth_wei, weight_sum, len(siblings))
            if (
                trace.status == "supported"
                and trace.tx_hash == burn.tx_hash
                and trace.coinbase_transfer_wei is not None
            )
            else None
        )

        # UniV3 spot upper bound
        best_v3 = next(
            (p for p in state["univ3_pools"] if p["address"] == state["best_univ3_spot_pool"]),
            None,
        )
        v3_spot_cost_wad = None if best_v3 is None else int(best_v3["effective_cost_wad"])
        v3_spot_buy = (
            None if v3_spot_cost_wad is None else buy_cost_wei(burn.reth_wei, v3_spot_cost_wad)
        )
        v3_spot_gross = None if v3_spot_buy is None else burn.eth_wei - v3_spot_buy
        v3_spot_net = (
            None
            if v3_spot_gross is None or gas_cost is None
            else v3_spot_gross - gas_cost - (coinbase or 0)
        )

        # UniV3 QuoterV2 executable quote (multi-tick price impact)
        qv2_status, best_qv2, qv2_list = _quote_summary_for_amount(state, burn.reth_wei)
        qv2_cost_wei: int | None = (
            0
            if qv2_status == "zero_amount"
            else (None if best_qv2 is None else int(best_qv2["amount_in_wei"]))
        )
        qv2_gross = None if qv2_cost_wei is None else burn.eth_wei - qv2_cost_wei
        qv2_net = (
            None
            if qv2_gross is None or gas_cost is None
            else qv2_gross - gas_cost - (coinbase or 0)
        )
        qv2_impact_wei = (
            None if qv2_cost_wei is None or v3_spot_buy is None else qv2_cost_wei - v3_spot_buy
        )
        qv2_impact_bps = (
            None
            if qv2_impact_wei is None or v3_spot_buy is None or v3_spot_buy <= 0
            else qv2_impact_wei * BPS_SCALE // v3_spot_buy
        )

        # UniV4 StateView spot upper bound
        best_v4 = next(
            (p for p in state["univ4_pools"] if p["pool_id"] == state["best_univ4_spot_pool"]),
            None,
        )
        v4_spot_cost_wad = (
            None
            if best_v4 is None or best_v4["effective_cost_wad"] is None
            else int(best_v4["effective_cost_wad"])
        )
        v4_spot_buy = (
            None if v4_spot_cost_wad is None else buy_cost_wei(burn.reth_wei, v4_spot_cost_wad)
        )
        v4_spot_gross = None if v4_spot_buy is None else burn.eth_wei - v4_spot_buy
        v4_spot_net = (
            None
            if v4_spot_gross is None or gas_cost is None
            else v4_spot_gross - gas_cost - (coinbase or 0)
        )

        # Best spot across UniV3 + UniV4 StateView
        best_spot_venue: str | None = None
        best_spot_wad: int | None = None
        best_spot_buy: int | None = None
        if v3_spot_cost_wad is not None and (
            v4_spot_cost_wad is None or v3_spot_cost_wad <= v4_spot_cost_wad
        ):
            best_spot_venue = "univ3"
            best_spot_wad = v3_spot_cost_wad
            best_spot_buy = v3_spot_buy
        elif v4_spot_cost_wad is not None:
            best_spot_venue = "univ4"
            best_spot_wad = v4_spot_cost_wad
            best_spot_buy = v4_spot_buy
        best_spot_gross = None if best_spot_buy is None else burn.eth_wei - best_spot_buy

        band = None if burn.base_fee_wei is None else assign_base_fee_band(burn.base_fee_wei)
        rows.append(
            {
                "block_number": burn.block_number,
                "tx_hash": burn.tx_hash,
                "log_index": burn.log_index,
                "burner": burn.burner,
                "class": burner_class.value,
                "size_bucket": SIZE_BUCKET_LABELS[assign_size_bucket(burn.reth_wei)],
                "base_fee_wei": _opt_str(burn.base_fee_wei),
                "base_fee_band": None if band is None else BASE_FEE_BAND_LABELS[band],
                "eth_wei": str(burn.eth_wei),
                "reth_wei": str(burn.reth_wei),
                "tx_burn_count": len(siblings),
                "gas_cost_wei": _opt_str(gas_cost),
                "coinbase_transfer_wei": _opt_str(coinbase),
                "univ3_spot_best_pool": state["best_univ3_spot_pool"],
                "univ3_spot_effective_cost_wad": _opt_str(v3_spot_cost_wad),
                "univ3_spot_buy_cost_wei": _opt_str(v3_spot_buy),
                "univ3_spot_gross_upper_wei": _opt_str(v3_spot_gross),
                "univ3_spot_net_before_bribe_upper_wei": _opt_str(v3_spot_net),
                "univ3_quoterv2_status": qv2_status,
                "univ3_quoterv2_best_pool": None if best_qv2 is None else best_qv2["pool_address"],
                "univ3_quoterv2_best_fee_pips": None if best_qv2 is None else best_qv2["fee_pips"],
                "univ3_quoterv2_executable_cost_wei": _opt_str(qv2_cost_wei),
                "univ3_quoterv2_executable_cost_wad": (
                    None if best_qv2 is None else _opt_str(best_qv2["executable_cost_wad"])
                ),
                "univ3_quoterv2_ticks_crossed": (
                    None if best_qv2 is None else best_qv2["initialized_ticks_crossed"]
                ),
                "univ3_quoterv2_gas_estimate": (
                    None if best_qv2 is None else _opt_str(best_qv2["gas_estimate"])
                ),
                "univ3_quoterv2_price_impact_vs_spot_wei": _opt_str(qv2_impact_wei),
                "univ3_quoterv2_price_impact_vs_spot_bps": qv2_impact_bps,
                "univ3_quoterv2_gross_wei": _opt_str(qv2_gross),
                "univ3_quoterv2_net_before_bribe_wei": _opt_str(qv2_net),
                "univ3_quoterv2_by_fee": {
                    str(q["fee_pips"]): {
                        "status": q["status"],
                        "amount_in_wei": _opt_str(q["amount_in_wei"]),
                        "ticks_crossed": q["initialized_ticks_crossed"],
                        "price_impact_wei": _opt_str(q["price_impact_wei"]),
                        "price_impact_bps": q["price_impact_bps"],
                    }
                    for q in qv2_list
                },
                "univ4_spot_best_pool_id": state["best_univ4_spot_pool"],
                "univ4_spot_effective_cost_wad": _opt_str(v4_spot_cost_wad),
                "univ4_spot_buy_cost_wei": _opt_str(v4_spot_buy),
                "univ4_spot_gross_upper_wei": _opt_str(v4_spot_gross),
                "univ4_spot_net_before_bribe_upper_wei": _opt_str(v4_spot_net),
                "best_spot_venue": best_spot_venue,
                "best_spot_effective_cost_wad": _opt_str(best_spot_wad),
                "best_spot_buy_cost_wei": _opt_str(best_spot_buy),
                "best_spot_gross_upper_wei": _opt_str(best_spot_gross),
            }
        )
    return rows


def compute_overlap_comparisons(
    receipt_fills: Sequence[Mapping[str, Any]],
    states: Mapping[int, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Compare realized fills vs pre-state UniV3 QuoterV2 vs UniV3/UniV4 spot on overlap blocks."""
    rows: list[dict[str, Any]] = []
    for fill in receipt_fills:
        state = states.get(int(fill["block_number"]))
        if state is None:
            continue
        reth_wei = int(fill["tx_reth_burned_wei"])
        eth_redeemed = int(fill["tx_eth_redeemed_wei"])
        realized_paid = None if fill["eth_paid_wei"] is None else int(fill["eth_paid_wei"])
        ekubo_paid = realized_paid if fill["fill_venue"] == "ekubo" else None

        best_v3 = next(
            (p for p in state["univ3_pools"] if p["address"] == state["best_univ3_spot_pool"]),
            None,
        )
        v3_spot_buy = (
            None if best_v3 is None else buy_cost_wei(reth_wei, int(best_v3["effective_cost_wad"]))
        )
        v3_spot_gross = None if v3_spot_buy is None else eth_redeemed - v3_spot_buy

        qv2_status, best_qv2, _ = _quote_summary_for_amount(state, reth_wei)
        qv2_cost = (
            0
            if qv2_status == "zero_amount"
            else (None if best_qv2 is None else int(best_qv2["amount_in_wei"]))
        )
        qv2_gross = None if qv2_cost is None else eth_redeemed - qv2_cost

        best_v4 = next(
            (p for p in state["univ4_pools"] if p["pool_id"] == state["best_univ4_spot_pool"]),
            None,
        )
        v4_spot_buy = (
            None
            if best_v4 is None or best_v4["effective_cost_wad"] is None
            else buy_cost_wei(reth_wei, int(best_v4["effective_cost_wad"]))
        )
        v4_spot_gross = None if v4_spot_buy is None else eth_redeemed - v4_spot_buy

        v3_impact_wei = None if qv2_cost is None or v3_spot_buy is None else qv2_cost - v3_spot_buy
        v3_impact_bps = (
            None
            if v3_impact_wei is None or v3_spot_buy is None or v3_spot_buy <= 0
            else v3_impact_wei * BPS_SCALE // v3_spot_buy
        )
        savings_vs_qv2_wei = (
            None if realized_paid is None or qv2_cost is None else qv2_cost - realized_paid
        )
        savings_vs_qv2_bps = (
            None
            if savings_vs_qv2_wei is None or qv2_cost is None or qv2_cost <= 0
            else savings_vs_qv2_wei * BPS_SCALE // qv2_cost
        )
        delta_vs_v3_spot_wei = (
            None if realized_paid is None or v3_spot_buy is None else realized_paid - v3_spot_buy
        )
        delta_vs_v3_spot_bps = (
            None
            if delta_vs_v3_spot_wei is None or v3_spot_buy is None or v3_spot_buy <= 0
            else delta_vs_v3_spot_wei * BPS_SCALE // v3_spot_buy
        )
        delta_vs_v4_spot_wei = (
            None if realized_paid is None or v4_spot_buy is None else realized_paid - v4_spot_buy
        )
        delta_vs_v4_spot_bps = (
            None
            if delta_vs_v4_spot_wei is None or v4_spot_buy is None or v4_spot_buy <= 0
            else delta_vs_v4_spot_wei * BPS_SCALE // v4_spot_buy
        )

        rows.append(
            {
                "block_number": fill["block_number"],
                "tx_hash": fill["tx_hash"],
                "venue_class": fill["venue_class"],
                "fill_venue": fill["fill_venue"],
                "fill_match": fill["fill_match"],
                "size_bucket": fill["size_bucket"],
                "tx_reth_burned_wei": fill["tx_reth_burned_wei"],
                "tx_eth_redeemed_wei": fill["tx_eth_redeemed_wei"],
                "gas_cost_wei": fill["gas_cost_wei"],
                "realized_eth_paid_wei": _opt_str(realized_paid),
                "ekubo_realized_eth_paid_wei": _opt_str(ekubo_paid),
                "realized_gross_wei": fill["realized_gross_wei"],
                "realized_net_before_bribe_wei": fill["realized_net_before_bribe_wei"],
                "univ3_spot_buy_cost_wei": _opt_str(v3_spot_buy),
                "univ3_spot_gross_upper_wei": _opt_str(v3_spot_gross),
                "univ3_quoterv2_status": qv2_status,
                "univ3_quoterv2_best_fee_pips": None if best_qv2 is None else best_qv2["fee_pips"],
                "univ3_quoterv2_executable_cost_wei": _opt_str(qv2_cost),
                "univ3_quoterv2_gross_wei": _opt_str(qv2_gross),
                "univ3_quoterv2_ticks_crossed": (
                    None if best_qv2 is None else best_qv2["initialized_ticks_crossed"]
                ),
                "univ4_spot_buy_cost_wei": _opt_str(v4_spot_buy),
                "univ4_spot_gross_upper_wei": _opt_str(v4_spot_gross),
                "univ3_price_impact_wei": _opt_str(v3_impact_wei),
                "univ3_price_impact_bps": v3_impact_bps,
                "realized_vs_univ3_quoterv2_savings_wei": _opt_str(savings_vs_qv2_wei),
                "realized_vs_univ3_quoterv2_savings_bps": savings_vs_qv2_bps,
                "realized_vs_univ3_spot_delta_wei": _opt_str(delta_vs_v3_spot_wei),
                "realized_vs_univ3_spot_delta_bps": delta_vs_v3_spot_bps,
                "realized_vs_univ4_spot_delta_wei": _opt_str(delta_vs_v4_spot_wei),
                "realized_vs_univ4_spot_delta_bps": delta_vs_v4_spot_bps,
            }
        )
    return rows


def _burn_quote_segment(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    items = list(rows)
    spot_gross = sorted(
        int(r["univ3_spot_gross_upper_wei"])
        for r in items
        if r["univ3_spot_gross_upper_wei"] is not None
    )
    qv2_gross = sorted(
        int(r["univ3_quoterv2_gross_wei"])
        for r in items
        if r["univ3_quoterv2_gross_wei"] is not None
    )
    v4_gross = sorted(
        int(r["univ4_spot_gross_upper_wei"])
        for r in items
        if r["univ4_spot_gross_upper_wei"] is not None
    )
    impact_wei = [
        int(r["univ3_quoterv2_price_impact_vs_spot_wei"])
        for r in items
        if r["univ3_quoterv2_price_impact_vs_spot_wei"] is not None
    ]
    impact_bps = [
        int(r["univ3_quoterv2_price_impact_vs_spot_bps"])
        for r in items
        if r["univ3_quoterv2_price_impact_vs_spot_bps"] is not None
    ]
    insuff = sum(1 for r in items if r["univ3_quoterv2_status"] == "insufficient_liquidity")
    return {
        "n": len(items),
        "univ3_spot_priced_n": len(spot_gross),
        "univ3_spot_gross_upper_sum_wei": str(sum(spot_gross)) if spot_gross else None,
        "univ3_spot_gross_upper_median_wei": (
            str(nearest_rank(spot_gross, 50)) if spot_gross else None
        ),
        "univ3_quoterv2_quoted_n": len(qv2_gross),
        "univ3_quoterv2_insufficient_liquidity": _share(insuff, len(items)),
        "univ3_quoterv2_gross_sum_wei": str(sum(qv2_gross)) if qv2_gross else None,
        "univ3_quoterv2_gross_median_wei": str(nearest_rank(qv2_gross, 50)) if qv2_gross else None,
        "univ3_quoterv2_gross_nonpositive": _share(
            sum(1 for v in qv2_gross if v <= 0), len(qv2_gross)
        ),
        "univ3_price_impact_wei": integer_stats(impact_wei, as_decimal_str=True),
        "univ3_price_impact_bps": integer_stats(impact_bps),
        "univ4_spot_priced_n": len(v4_gross),
        "univ4_spot_gross_upper_median_wei": (
            str(nearest_rank(v4_gross, 50)) if v4_gross else None
        ),
    }


def _venue_overlap_summary(
    rows: Sequence[Mapping[str, Any]], fill_venue: str | None
) -> dict[str, Any]:
    subset = [
        r
        for r in rows
        if (fill_venue is None or r["fill_venue"] == fill_venue)
        and r["realized_eth_paid_wei"] is not None
    ]
    with_qv2 = [r for r in subset if r["realized_vs_univ3_quoterv2_savings_wei"] is not None]
    with_v3_spot = [r for r in subset if r["realized_vs_univ3_spot_delta_wei"] is not None]
    savings_wei = [int(r["realized_vs_univ3_quoterv2_savings_wei"]) for r in with_qv2]
    savings_bps = [
        int(r["realized_vs_univ3_quoterv2_savings_bps"])
        for r in with_qv2
        if r["realized_vs_univ3_quoterv2_savings_bps"] is not None
    ]
    spot_deltas = [int(r["realized_vs_univ3_spot_delta_wei"]) for r in with_v3_spot]
    return {
        "n_realized_overlap": len(subset),
        "n_compared_vs_univ3_quoterv2": len(with_qv2),
        "n_univ3_quoterv2_insufficient_liquidity": sum(
            1 for r in subset if r["univ3_quoterv2_status"] == "insufficient_liquidity"
        ),
        "cheaper_than_univ3_quoterv2": _share(sum(1 for v in savings_wei if v > 0), len(with_qv2)),
        "savings_vs_univ3_quoterv2_sum_wei": str(sum(savings_wei)) if savings_wei else None,
        "savings_vs_univ3_quoterv2_wei": integer_stats(savings_wei, as_decimal_str=True),
        "savings_vs_univ3_quoterv2_bps": integer_stats(savings_bps),
        "cheaper_than_univ3_spot": _share(sum(1 for v in spot_deltas if v < 0), len(with_v3_spot)),
        "delta_vs_univ3_spot_wei": integer_stats(spot_deltas, as_decimal_str=True),
    }


def compute_comparison_aggregates(
    burns: Sequence[Mapping[str, Any]],
    overlap_comparisons: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Compute pre-state quote aggregates and realized-vs-QuoterV2-vs-spot overlap summaries."""

    def group(key: str, labels: Sequence[str]) -> dict[str, Any]:
        result = {
            label: _burn_quote_segment(r for r in burns if r[key] == label) for label in labels
        }
        unknown = [r for r in burns if r[key] is None]
        if unknown:
            result["unknown"] = _burn_quote_segment(unknown)
        return result

    all_impacts_wei = [
        int(r["univ3_price_impact_wei"])
        for r in overlap_comparisons
        if r["univ3_price_impact_wei"] is not None
    ]
    all_impacts_bps = [
        int(r["univ3_price_impact_bps"])
        for r in overlap_comparisons
        if r["univ3_price_impact_bps"] is not None
    ]
    return {
        "burns": {
            "all": _burn_quote_segment(burns),
            "by_class": group("class", [c.value for c in BurnerClass]),
            "by_base_fee_band": group("base_fee_band", BASE_FEE_BAND_LABELS),
            "by_size_bucket": group("size_bucket", SIZE_BUCKET_LABELS),
        },
        "overlap": {
            "n_receipts": len(overlap_comparisons),
            "univ3_quoterv2_quoted_n": sum(
                1 for r in overlap_comparisons if r["univ3_quoterv2_status"] == "quoted"
            ),
            "univ3_quoterv2_insufficient_liquidity_n": sum(
                1
                for r in overlap_comparisons
                if r["univ3_quoterv2_status"] == "insufficient_liquidity"
            ),
            "univ3_price_impact_wei": integer_stats(all_impacts_wei, as_decimal_str=True),
            "univ3_price_impact_bps": integer_stats(all_impacts_bps),
            "all_realized_vs_univ3": _venue_overlap_summary(overlap_comparisons, None),
            "ekubo_realized_vs_univ3": _venue_overlap_summary(overlap_comparisons, "ekubo"),
            "univ4_realized_vs_univ3": _venue_overlap_summary(overlap_comparisons, "univ4"),
            "univ3_realized_vs_univ3": _venue_overlap_summary(overlap_comparisons, "univ3"),
        },
    }


def build_report(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Return the document with ``report_sha256`` over the canonical JSON of all other fields."""
    report = {key: value for key, value in fields.items() if key != "report_sha256"}
    report["report_sha256"] = sha256_hex(canonical_json(report))
    return report


# --------------------------------------------------------------------------- transport & ledger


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
        self.replay: dict[tuple[str, bytes], tuple[int, bytes]] = {}
        self.replayed = 0

    def used(self) -> int:
        with RpcBudget(self.root / LEDGER_NAME, self.policies, read_only=True) as budget:
            return int(budget.counts()[SOURCE_ALIAS])

    def call(self, stage: str, method: str, params: list[object]) -> object:
        if method not in ALLOWED_METHODS or _METHOD_SAFE.fullmatch(method) is None:
            raise ReconstructionFault(stage, "MethodNotAllowed", method)
        cached = self.replay.pop((method, canonical_json(params)), None)
        if cached is not None:
            self.replayed += 1
            return self._decode(stage, cached[1], cached[0])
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
            raise ReconstructionFault(stage, "BudgetRefused", str(exc)) from exc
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
            raise ReconstructionFault(stage, "TransportError", type(transport_error).__name__)
        if status == 429:
            raise ReconstructionFault(stage, "RateLimited", "HTTP 429")
        if status != 200:
            raise ReconstructionFault(stage, "HttpStatus", f"HTTP {status}")
        return self._decode(stage, raw, call_id)

    def _decode(self, stage: str, raw: bytes, call_id: int) -> object:
        try:
            envelope = _strict_json(raw)
        except MalformedResponse as exc:
            raise ReconstructionFault(stage, "MalformedResponse", str(exc)) from exc
        if not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0":
            raise ReconstructionFault(stage, "MalformedResponse", "not a JSON-RPC 2.0 object")
        if envelope.get("id") != call_id:
            raise ReconstructionFault(stage, "MalformedResponse", "JSON-RPC id mismatch")
        if "error" in envelope:
            error = envelope["error"]
            code = error.get("code") if isinstance(error, dict) else None
            raise ReconstructionFault(stage, "JsonRpcError", f"code {code!r}")
        if "result" not in envelope:
            raise ReconstructionFault(stage, "MalformedResponse", "missing result")
        return envelope["result"]


def _prepare_resume(
    out_dir: Path,
    rpc_url: str,
    panel: BurnPanel,
    selected: Sequence[int],
    v4_pool_ids: Sequence[str],
    policy: BudgetPolicy,
    http_post: HttpPost,
    clock: Callable[[], int],
    sleep: Callable[[float], None],
    now: Callable[[], datetime],
) -> _Rpc:
    """Continue a faulted full run on its original ledger, replaying verified HTTP 200 bytes."""
    report_path = out_dir / REPORT_NAME
    ledger = out_dir / LEDGER_NAME
    if out_dir.is_symlink() or report_path.is_symlink() or ledger.is_symlink():
        raise ValueError("resume refuses symlinked run paths")
    if not report_path.is_file() or not ledger.is_file():
        raise FileNotFoundError(
            f"resume requires an existing {REPORT_NAME} and original ledger {LEDGER_NAME}"
        )
    raw_report = report_path.read_bytes()
    previous = _strict_json(raw_report)
    if not isinstance(previous, dict) or previous.get("schema") != SCHEMA:
        raise ValueError("resume: previous report schema mismatch")
    body = {k: v for k, v in previous.items() if k != "report_sha256"}
    if previous.get("report_sha256") != sha256_hex(canonical_json(body)):
        raise ValueError("resume: previous report_sha256 integrity check failed")
    if previous.get("mode") != "full":
        raise ValueError("resume: previous run was not a full RPC run")
    if previous.get("source") != rpc_url:
        raise ValueError("resume: --rpc-url differs from the original run")
    if previous.get("panel_sha256") != panel.panel_sha256:
        raise ValueError("resume: --panel differs from the original run")
    if previous.get("selected_blocks") != list(selected):
        raise ValueError("resume: selected_blocks differs from the original run")
    if previous.get("v4_pool_ids") != list(v4_pool_ids):
        raise ValueError("resume: v4_pool_ids differs from the original run")
    if previous.get("fault") is None:
        raise ValueError("resume: previous run completed without a fault; nothing to resume")
    evidence = previous.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        raise ValueError("resume: previous report has no evidence")
    with RpcBudget(ledger, (policy,), read_only=True):
        pass

    rpc = _Rpc(out_dir, rpc_url, policy, http_post, clock, sleep)
    root = out_dir.resolve()
    rpc_dir = (root / "rpc").resolve()
    last_id = 0
    for entry in evidence:
        if not isinstance(entry, dict):
            raise ValueError("resume: malformed evidence entry")
        call_id = entry.get("id")
        if type(call_id) is not int or call_id <= last_id:
            raise ValueError("resume: evidence ids must be strictly increasing integers")
        last_id = call_id
        req_path = _safe_child_file(
            root, rpc_dir, str(entry.get("request_path")), f"resume evidence[{call_id}].request"
        )
        resp_path = _safe_child_file(
            root, rpc_dir, str(entry.get("response_path")), f"resume evidence[{call_id}].response"
        )
        request, response = req_path.read_bytes(), resp_path.read_bytes()
        if sha256_hex(request) != entry.get("request_sha256") or sha256_hex(response) != entry.get(
            "response_sha256"
        ):
            raise ValueError(f"resume: retained bytes for evidence id {call_id} do not verify")
        if entry.get("status_code") != 200:
            continue
        decoded = _strict_json(request)
        if (
            not isinstance(decoded, dict)
            or decoded.get("id") != call_id
            or decoded.get("method") != entry.get("method")
        ):
            raise ValueError(f"resume: retained request {call_id} does not match evidence")
        try:
            envelope = _strict_json(response)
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
    while (out_dir / f"executable_quotes.attempt-{attempt}.json").exists():
        attempt += 1
    archived = out_dir / f"executable_quotes.attempt-{attempt}.json"
    archived.write_bytes(raw_report)
    (out_dir / f"resume-{attempt}.json").write_bytes(
        canonical_json(
            {
                "schema": RESUME_SCHEMA,
                "resumed_at": now().astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "previous_report": archived.name,
                "previous_report_sha256": previous["report_sha256"],
                "previous_fault": previous["fault"],
                "previous_requests_used": previous.get("requests_used"),
                "replayable_responses": len(rpc.replay),
                "ledger": LEDGER_NAME,
            }
        )
    )
    return rpc


# --------------------------------------------------------------------------- run


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


def _fetch_states(
    rpc: _Rpc,
    panel: BurnPanel,
    selected: Sequence[int],
    v4_pool_ids: Sequence[str],
    states: dict[int, dict[str, Any]],
) -> None:
    chain = rpc.call("chain_id", "eth_chainId", [])
    if not isinstance(chain, str) or re.fullmatch(r"0x[0-9a-fA-F]{1,16}", chain) is None:
        raise ReconstructionFault("chain_id", "MalformedResponse", "eth_chainId not a quantity")
    if int(chain, 16) != CHAIN_ID:
        raise ReconstructionFault("chain_id", "ChainIdMismatch", f"chain {int(chain, 16)}")
    for burn_block in selected:
        quote_amounts = block_quote_amounts(panel, burn_block)
        calls = block_subcalls(burn_block - 1, v4_pool_ids, quote_amounts)
        stage = f"pre_state:{burn_block}"
        result = rpc.call(
            stage,
            "eth_call",
            [{"to": MULTICALL3, "data": encode_aggregate3(calls)}, hex(burn_block - 1)],
        )
        try:
            raw_returns = decode_aggregate3_raw(result, len(calls))
            states[burn_block] = parse_block_state(
                burn_block,
                raw_returns,
                v4_pool_ids=v4_pool_ids,
                quote_amounts=quote_amounts,
            )
        except ReconstructionFault as exc:
            raise ReconstructionFault(stage, exc.error_type, exc.detail) from exc
        except (MalformedResponse, ValueError) as exc:
            raise ReconstructionFault(stage, "MalformedResponse", str(exc)) from exc


def reconstruct(
    panel_path: Path,
    out_dir: Path,
    *,
    offline_receipts_only: bool = False,
    direct_quote_shadow: Path | None = None,
    expected_direct_plan_sha256: str | None = None,
    rpc_url: str = DEFAULT_RPC_URL,
    max_requests: int = 300,
    min_interval_ms: int = 150,
    max_blocks: int = 280,
    v4_pool_ids: Sequence[str] = (),
    resume: bool = False,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], datetime] = _utc_now,
) -> dict[str, Any]:
    """Run offline receipt-fill decoding and (unless offline-only) pre-state multi-venue quotes."""
    if expected_direct_plan_sha256 is not None and (
        direct_quote_shadow is None
        or not isinstance(expected_direct_plan_sha256, str)
        or not re.fullmatch("[0-9a-f]{64}", expected_direct_plan_sha256)
    ):
        raise ValueError(
            "--expected-direct-plan-sha256 requires --direct-quote-shadow and a lowercase SHA-256"
        )
    if direct_quote_shadow is not None and offline_receipts_only is not True:
        raise ValueError("--direct-quote-shadow requires --offline-receipts-only")
    if offline_receipts_only and resume:
        raise ValueError("--resume cannot be combined with --offline-receipts-only")
    extra_v4_ids = tuple(_hash32(pid, "v4_pool_id") for pid in v4_pool_ids)

    if not offline_receipts_only:
        validate_rpc_url(rpc_url)
        if type(max_blocks) is not int or not 1 <= max_blocks <= 10_000:
            raise ValueError("max_blocks must be an integer in 1..10000")
        policy = BudgetPolicy(SOURCE_ALIAS, max_requests, min_interval_ms)
        if max_blocks + 1 > max_requests:
            raise ValueError("max_blocks + 1 (eth_chainId) exceeds max_requests")
    else:
        policy = None

    # Always verify panel + retained rpc/ receipt evidence fail-closed before any directory/RPC I/O.
    retained_headers: dict[int, dict[str, Any]] = {}
    panel, verified_receipts, panel_evidence_summary = load_verified_panel_receipts(
        panel_path, retained_headers=retained_headers
    )
    classes = classify_burners(panel)
    receipt_fills = decode_all_receipt_fills(panel, verified_receipts, classes)
    receipt_aggregates = compute_receipt_aggregates(receipt_fills)
    direct_validation = validate_direct_quotes(
        direct_quote_shadow,
        panel,
        receipt_fills,
        verified_receipts,
        retained_headers,
        expected_direct_plan_sha256,
    )
    resolved_v4_ids = tuple(dict.fromkeys((*DEFAULT_UNIV4_POOL_IDS, *extra_v4_ids)))

    retrieved_at = now()
    states: dict[int, dict[str, Any]] = {}
    fault: dict[str, str] | None = None
    selected: list[int] = []
    rpc: _Rpc | None = None

    if offline_receipts_only:
        if out_dir.is_symlink():
            raise ValueError(f"refusing symlink output directory: {out_dir}")
        if out_dir.exists() and (not out_dir.is_dir() or any(out_dir.iterdir())):
            raise FileExistsError(f"output directory must be new or empty: {out_dir}")
        out_dir.mkdir(parents=True, exist_ok=True)
    else:
        if policy is None:
            raise ValueError("missing budget policy for full mode")
        selected = select_blocks(panel, max_blocks)
        if resume:
            rpc = _prepare_resume(
                out_dir,
                rpc_url,
                panel,
                selected,
                resolved_v4_ids,
                policy,
                http_post or make_http_post(),
                clock,
                sleep,
                now,
            )
        else:
            if out_dir.is_symlink():
                raise ValueError(f"refusing symlink output directory: {out_dir}")
            if out_dir.exists() and (not out_dir.is_dir() or any(out_dir.iterdir())):
                raise FileExistsError(f"output directory must be new or empty: {out_dir}")
            (out_dir / "rpc").mkdir(parents=True, exist_ok=True)
            ledger = out_dir / LEDGER_NAME
            if ledger.exists():
                raise FileExistsError("refusing to reuse an existing RPC ledger")
            with RpcBudget(ledger, (policy,)):
                pass
            rpc = _Rpc(out_dir, rpc_url, policy, http_post or make_http_post(), clock, sleep)

        try:
            _fetch_states(rpc, panel, selected, resolved_v4_ids, states)
        except ReconstructionFault as exc:
            fault = exc.as_dict()

    burn_rows = compute_burn_rows(panel, states, classes) if states else []
    overlap_comparisons = compute_overlap_comparisons(receipt_fills, states) if states else []
    comparison_aggregates = compute_comparison_aggregates(burn_rows, overlap_comparisons)

    report = build_report(
        {
            "schema": SCHEMA,
            "mode": "offline_receipts_only" if offline_receipts_only else "full",
            "chain_id": CHAIN_ID,
            "source": None if offline_receipts_only else rpc_url,
            "source_alias": None if offline_receipts_only else SOURCE_ALIAS,
            "panel_sha256": panel.panel_sha256,
            "panel_evidence_verified": panel_evidence_summary,
            "window": {
                "from_block": panel.from_block,
                "to_block": panel.to_block,
                "panel_burns": len(panel.burns),
                "panel_receipts": len(panel.receipts),
                "unique_burn_blocks": len({b.block_number for b in panel.burns}),
                "max_blocks": 0 if offline_receipts_only else max_blocks,
                "selected_blocks": len(selected),
                "fetched_blocks": len(states),
            },
            "retrieved_at": retrieved_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "requests_used": 0 if rpc is None else rpc.used(),
            "request_cap": 0 if offline_receipts_only else max_requests,
            "replayed_responses": 0 if rpc is None else rpc.replayed,
            "rpc_cost_usd": "0",
            "fault": fault,
            "method": {
                "offline_receipt_decoder": (
                    "re-hashes every panel evidence file against panel.json SHA-256 fail-closed; "
                    "checks TokensBurned and decodes Ekubo swaps (116B), UniV4 and UniV3 Swap"
                ),
                "dust_tolerance_wei": DUST_TOLERANCE_WEI,
                "pre_state": (
                    None
                    if offline_receipts_only
                    else "eth_call at burn block - 1 via Multicall3 aggregate3"
                ),
                "contracts": {
                    "multicall3": MULTICALL3,
                    "reth": RETH_TOKEN,
                    "weth": WETH,
                    "ekubo_core": EKUBO_CORE,
                    "univ4_pool_manager": UNIV4_POOL_MANAGER,
                    "univ4_state_view": UNIV4_STATE_VIEW,
                    "univ3_quoter_v2": UNIV3_QUOTER_V2,
                    "univ3_pools": [{"address": a, "fee_pips": f} for a, f in UNIV3_POOLS],
                    "default_ekubo_eth_reth_pool_id": EKUBO_ETH_RETH_POOL_ID,
                    "default_univ4_pool_ids": list(DEFAULT_UNIV4_POOL_IDS),
                },
                "quoterv2_revert_policy": (
                    "allowFailure=true: thin-pool reverts recorded as insufficient_liquidity"
                ),
                "rounding": "pure integers (wei/bps/wad); costs ceiled, profits/shares floored",
            },
            "v4_pool_ids": list(resolved_v4_ids),
            "selected_blocks": selected,
            "receipt_fills": receipt_fills,
            "receipt_aggregates": receipt_aggregates,
            "shadow_only": True,
            "direct_quote_validation": direct_validation,
            "block_states": [_block_state_json(states[n]) for n in sorted(states)],
            "burns": burn_rows,
            "overlap_comparisons": overlap_comparisons,
            "comparison_aggregates": comparison_aggregates,
            "evidence": [] if rpc is None else rpc.evidence,
            "execution_eligible": False,
            "release_permitted": False,
        }
    )
    tmp = out_dir / (REPORT_NAME + ".tmp")
    tmp.write_bytes(canonical_json(report))
    tmp.replace(out_dir / REPORT_NAME)
    return report


# --------------------------------------------------------------------------- CLI


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--panel", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--offline-receipts-only",
        action="store_true",
        help="decode verified retained panel receipts only with zero RPC calls",
    )
    parser.add_argument(
        "--direct-quote-shadow",
        type=Path,
        help="retained hash-pinned shadow_report.json (requires --offline-receipts-only)",
    )
    parser.add_argument(
        "--expected-direct-plan-sha256",
        help="require the independently retained plan_sha256 of a multi-level capture",
    )
    parser.add_argument("--rpc-url", default=DEFAULT_RPC_URL)
    parser.add_argument("--max-requests", type=int, default=300)
    parser.add_argument("--min-interval-ms", type=int, default=150)
    parser.add_argument("--max-blocks", type=int, default=280)
    parser.add_argument(
        "--v4-pool-id",
        action="append",
        default=[],
        help="additional 32-byte UniV4 poolId for StateView diagnostics only (repeatable)",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="continue a faulted full run in --out on its original ledger, replaying bytes",
    )
    return parser


def main(argv: Sequence[str] | None = None, *, http_post: HttpPost | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        report = reconstruct(
            args.panel,
            args.out,
            offline_receipts_only=args.offline_receipts_only,
            direct_quote_shadow=args.direct_quote_shadow,
            expected_direct_plan_sha256=args.expected_direct_plan_sha256,
            rpc_url=args.rpc_url,
            max_requests=args.max_requests,
            min_interval_ms=args.min_interval_ms,
            max_blocks=args.max_blocks,
            v4_pool_ids=args.v4_pool_id,
            resume=args.resume,
            http_post=http_post,
        )
    except (FileExistsError, FileNotFoundError, ValueError, TypeError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    summary = {
        "report": str(args.out / REPORT_NAME),
        "report_sha256": report["report_sha256"],
        "mode": report["mode"],
        "decoded_receipts": len(report["receipt_fills"]),
        "venue_counts": report["receipt_aggregates"]["venue_counts"],
        "direct_quote_validation": {
            k: v for k, v in report["direct_quote_validation"].items() if k != "comparisons"
        },
        "selected_blocks": report["window"]["selected_blocks"],
        "fetched_blocks": report["window"]["fetched_blocks"],
        "burn_rows": len(report["burns"]),
        "overlap_rows": len(report["overlap_comparisons"]),
        "requests_used": report["requests_used"],
        "fault": report["fault"],
    }
    print(json.dumps(summary, sort_keys=True))
    return 1 if report["fault"] is not None else 0


if __name__ == "__main__":
    raise SystemExit(main())
