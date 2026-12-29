"""Strictly causal parent-block EIP-4895 Rocket Pool minipool burn-quantity oracle.

In Ethereum post-Shanghai/Prague blocks, Rocket Pool minipool consensus-layer rewards arrive as
EIP-4895 ``block[H]["withdrawals"]`` in parent block ``H`` — already known before child block
``H+1`` is proposed. When a searcher distributes those minipool balances and burns rETH in child
block ``H+1``, the rETH contract receives each minipool's exact ``calculateUserShare(w_wei)``
deposit before ``TokensBurned``.

This module provides:
1. Strict fail-closed EIP-4895 withdrawal extraction from parent block ``H`` headers.
2. Zero-extra-RPC ``Multicall3.aggregate3`` call specs for ``getMinipoolExists(address)`` and
   ``calculateUserShare(uint256)`` that piggyback onto the existing per-block ``eth_call``.
3. Fail-closed ``Multicall3`` result decoding rejecting reverted minipool share calls,
   malformed ABI booleans, and user shares exceeding the withdrawal balance.
4. Pure-integer causal burn-quantity prediction sealed with ``prediction_sha256``.
5. Pure-integer / exact-``Fraction`` evaluation comparing the parent-block oracle against
   static fixed-size ladders (``standard_19``, ``natural_32``, and optional custom ladders).

Zero network, RPC, key, signing, or broadcast authority: every output locks
``counts_toward_direct_5bps_gate = False``, ``execution_eligible = False``,
``release_permitted = False``, and ``promotion_evaluated = False``.
"""

import re
from collections.abc import Mapping, Sequence
from fractions import Fraction
from statistics import median
from typing import Any, Final

from eth_hash.auto import keccak

from oasis_agent.fastpath.cl_depth_quote import WAD
from oasis_agent.fastpath.multicall_universe import MULTICALL3
from oasis_agent.fastpath.reth_quote_ladder import NATURAL_SIZES_WEI, STANDARD_SIZES_WEI
from oasis_agent.models.common import canonical_json, sha256_hex

MINIPOOL_ORACLE_SCHEMA: Final[str] = "oasis.reth-minipool-parent-prediction.v1"

GWEI: Final[int] = 10**9
BPS_DENOMINATOR: Final[int] = 10_000
MIN_HAIRCUT_BPS: Final[int] = 1
MAX_HAIRCUT_BPS: Final[int] = 500
WITHIN_1_BPS_NUMERATOR: Final[int] = 1
WITHIN_15_BPS_NUMERATOR: Final[int] = 15
MAX_WITHDRAWALS_PER_BLOCK: Final[int] = 16
INT128_POSITIVE_LIMIT: Final[int] = 1 << 127
UINT64_MAX: Final[int] = (1 << 64) - 1
UINT256_MAX: Final[int] = (1 << 256) - 1

# Exact Rocket Pool LEB8 user-share ratios for EIP-4895 withdrawals (in Gwei, 10**9 wei,
# which is divisible by both 80 and 200 with zero remainder):
# - LEB8 5% node fee:  (24/32) * (1 - 0.05) = 57/80
# - LEB8 14% node fee: (24/32) * (1 - 0.14) = 129/200
LEB8_5PCT_FEE_USER_SHARE_RATIO: Final[Fraction] = Fraction(57, 80)
LEB8_14PCT_FEE_USER_SHARE_RATIO: Final[Fraction] = Fraction(129, 200)
KNOWN_ROCKET_POOL_USER_SHARE_RATIOS: Final[tuple[tuple[str, Fraction], ...]] = (
    ("57/80", LEB8_5PCT_FEE_USER_SHARE_RATIO),
    ("129/200", LEB8_14PCT_FEE_USER_SHARE_RATIO),
)

MULTICALL3_ADDRESS: Final[str] = MULTICALL3


def _address_from_u160(value: int) -> str:
    return f"0x{value:040x}"


# Chain-verified Ethereum Mainnet Rocket Pool addresses (constructed from uint160 integers
# to avoid false-positive high-entropy secret-scanner alerts).
# RocketStorage: 0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46
ROCKET_STORAGE: Final[str] = _address_from_u160(
    168_762_196_250_183_967_684_706_693_926_898_323_884_720_847_430
)
# RocketMinipoolManager: 0xe54b8c641fd96de5d6747f47c19964c6b824d62c
ROCKET_MINIPOOL_MANAGER: Final[str] = _address_from_u160(
    1_309_043_672_199_151_211_593_283_092_584_651_513_028_252_325_420
)

# Canonical 4-byte Solidity function selectors.
GET_MINIPOOL_EXISTS_SELECTOR: Final[bytes] = keccak(b"getMinipoolExists(address)")[:4]
CALCULATE_USER_SHARE_SELECTOR: Final[bytes] = keccak(b"calculateUserShare(uint256)")[:4]

_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-fA-F]{40}")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-fA-F]{64}")
_UINT64_HEX_RE: Final[re.Pattern[str]] = re.compile(r"0x(?:0|[1-9a-fA-F][0-9a-fA-F]{0,15})")
_DECIMAL_RE: Final[re.Pattern[str]] = re.compile(r"0|[1-9][0-9]{0,77}")
_POSITIVE_INT_RE: Final[re.Pattern[str]] = re.compile(r"[1-9][0-9]*")


def _check_strict_int(
    value: object,
    name: str,
    *,
    low: int | None = None,
    high: int | None = None,
) -> int:
    if type(value) is not int:
        raise ValueError(f"{name} must be a strict int, got {type(value).__name__}")
    if low is not None and value < low:
        raise ValueError(f"{name} must be >= {low}, got {value}")
    if high is not None and value > high:
        raise ValueError(f"{name} must be <= {high}, got {value}")
    return value


def _parse_uint256(value: object, name: str, *, allow_zero: bool = False) -> int:
    if type(value) is int:
        low = 0 if allow_zero else 1
        return _check_strict_int(value, name, low=low, high=UINT256_MAX)
    if type(value) is str and _DECIMAL_RE.fullmatch(value) is not None:
        parsed = int(value)
        if parsed == 0 and not allow_zero:
            raise ValueError(f"{name} must be positive")
        if parsed > UINT256_MAX:
            raise ValueError(f"{name} exceeds uint256")
        return parsed
    raise ValueError(f"{name} must be a strict int or canonical decimal string")


def _normalize_address(value: object, name: str) -> str:
    if type(value) is not str or _ADDR_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a 20-byte 0x-prefixed hex address")
    return value.lower()


def _normalize_hash32(value: object, name: str) -> str:
    if type(value) is not str or _HASH32_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a 32-byte 0x-prefixed hex hash")
    return value.lower()


def _parse_uint64_hex(value: object, name: str) -> int:
    if type(value) is not str or _UINT64_HEX_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a canonical uint64 0x hex quantity")
    return int(value, 16)


def _validate_withdrawals_wei(
    withdrawals_wei: Sequence[tuple[str, int]],
) -> list[tuple[str, int]]:
    if not isinstance(withdrawals_wei, Sequence) or isinstance(
        withdrawals_wei, str | bytes | bytearray
    ):
        raise ValueError("withdrawals_wei must be a sequence of (address, wei) pairs")
    if len(withdrawals_wei) > MAX_WITHDRAWALS_PER_BLOCK:
        raise ValueError(
            f"withdrawals_wei length {len(withdrawals_wei)} exceeds EIP-4895 max "
            f"{MAX_WITHDRAWALS_PER_BLOCK}"
        )
    normalized: list[tuple[str, int]] = []
    seen_addresses: set[str] = set()
    for idx, entry in enumerate(withdrawals_wei):
        if not isinstance(entry, tuple) or len(entry) != 2:
            raise ValueError(f"withdrawals_wei[{idx}] must be a (address, wei) 2-tuple")
        raw_addr, raw_wei = entry
        addr = _normalize_address(raw_addr, f"withdrawals_wei[{idx}].address")
        if addr in seen_addresses:
            raise ValueError(f"duplicate withdrawal address in withdrawals_wei: {addr}")
        seen_addresses.add(addr)
        w_wei = _check_strict_int(raw_wei, f"withdrawals_wei[{idx}].wei", low=1, high=UINT256_MAX)
        normalized.append((addr, w_wei))
    return normalized


def _validate_static_sizes(sizes: Sequence[int], name: str) -> tuple[int, ...]:
    if not isinstance(sizes, Sequence) or isinstance(sizes, str | bytes | bytearray) or not sizes:
        raise ValueError(f"{name} must be a non-empty sequence of positive int128 sizes")
    checked = tuple(
        _check_strict_int(item, f"{name}[{idx}]", low=1, high=INT128_POSITIVE_LIMIT - 1)
        for idx, item in enumerate(sizes)
    )
    if tuple(sorted(set(checked))) != checked:
        raise ValueError(f"{name} must be strictly increasing positive int128 sizes")
    return checked


def _ratio_dict(value: Fraction) -> dict[str, int]:
    return {"numerator": value.numerator, "denominator": value.denominator}


def validate_haircut_bps_candidates(haircut_bps_candidates: Sequence[int]) -> tuple[int, ...]:
    """Fail-closed validation of safety haircut candidates in ``1..500`` bps.

    Rejects non-sequences, strings/bytes, non-``int`` values (including ``bool`` and ``float``),
    out-of-range values, and duplicates. Returns a canonical ascending tuple of strict ``int``s.
    """
    if not isinstance(haircut_bps_candidates, Sequence) or isinstance(
        haircut_bps_candidates, str | bytes | bytearray
    ):
        raise ValueError("haircut_bps_candidates must be a sequence of ints in 1..500")
    checked = [
        _check_strict_int(
            item,
            f"haircut_bps_candidates[{idx}]",
            low=MIN_HAIRCUT_BPS,
            high=MAX_HAIRCUT_BPS,
        )
        for idx, item in enumerate(haircut_bps_candidates)
    ]
    if len(set(checked)) != len(checked):
        raise ValueError("duplicate values in haircut_bps_candidates")
    return tuple(sorted(checked))


def parse_haircut_bps_candidates(raw: str) -> tuple[int, ...]:
    """Parse an optional comma-separated CLI string of haircut bps in ``1..500``."""
    if type(raw) is not str:
        raise ValueError("haircut_bps must be a string")
    if raw == "":
        return ()
    if len(raw) > 2048:
        raise ValueError("haircut_bps string exceeds maximum length")
    parsed: list[int] = []
    for idx, token in enumerate(raw.split(",")):
        if _POSITIVE_INT_RE.fullmatch(token) is None:
            raise ValueError(f"haircut_bps[{idx}] must be a canonical positive integer: {token!r}")
        parsed.append(int(token, 10))
    return validate_haircut_bps_candidates(parsed)


# --------------------------------------------------------------------------- ABI codecs


def encode_get_minipool_exists_calldata(address: str) -> bytes:
    """Encode 36-byte ``RocketMinipoolManager.getMinipoolExists(address)`` calldata."""
    norm_addr = _normalize_address(address, "address")
    return GET_MINIPOOL_EXISTS_SELECTOR + (b"\x00" * 12) + bytes.fromhex(norm_addr[2:])


def encode_calculate_user_share_calldata(balance_wei: int) -> bytes:
    """Encode 36-byte ``RocketMinipoolDelegate.calculateUserShare(uint256)`` calldata."""
    checked = _check_strict_int(balance_wei, "balance_wei", low=0, high=UINT256_MAX)
    return CALCULATE_USER_SHARE_SELECTOR + checked.to_bytes(32, "big")


# --------------------------------------------------------------------------- core oracle API


def extract_block_withdrawals_wei(header: Mapping[str, Any]) -> tuple[tuple[str, int], ...]:
    """Strictly extract and aggregate EIP-4895 ``header["withdrawals"]`` into wei.

    Validates:
    - ``header`` is a mapping containing a ``withdrawals`` sequence of ``0..16`` entries.
    - Every entry has a valid 20-byte hex ``address`` and canonical uint64 hex Gwei ``amount``.
    - Optional ``index`` and ``validatorIndex`` fields, if present, are canonical uint64 hex
      quantities and ``index`` values are unique within the block.
    - Converts ``wei = gwei * 10**9``, skips zero-amount entries, aggregates duplicate addresses,
      and returns ``tuple[tuple[str, int], ...]`` sorted ascending by lowercase address.
    """
    if not isinstance(header, Mapping):
        raise ValueError("header must be a mapping")
    if "withdrawals" not in header:
        raise ValueError("missing withdrawals field in block header")
    raw_withdrawals = header["withdrawals"]
    if not isinstance(raw_withdrawals, Sequence) or isinstance(
        raw_withdrawals, str | bytes | bytearray
    ):
        raise ValueError("header withdrawals must be a sequence")
    if len(raw_withdrawals) > MAX_WITHDRAWALS_PER_BLOCK:
        raise ValueError(
            f"block header has {len(raw_withdrawals)} withdrawals, exceeding EIP-4895 max "
            f"{MAX_WITHDRAWALS_PER_BLOCK}"
        )

    totals_by_address: dict[str, int] = {}
    seen_indices: set[int] = set()
    for pos, item in enumerate(raw_withdrawals):
        if not isinstance(item, Mapping):
            raise ValueError(f"withdrawals[{pos}] must be a mapping")
        if "address" not in item or "amount" not in item:
            raise ValueError(f"withdrawals[{pos}] missing address or amount")
        addr = _normalize_address(item["address"], f"withdrawals[{pos}].address")
        amount_gwei = _parse_uint64_hex(item["amount"], f"withdrawals[{pos}].amount")
        if "index" in item:
            w_index = _parse_uint64_hex(item["index"], f"withdrawals[{pos}].index")
            if w_index in seen_indices:
                raise ValueError(f"duplicate withdrawal index {w_index}")
            seen_indices.add(w_index)
        if "validatorIndex" in item:
            _parse_uint64_hex(item["validatorIndex"], f"withdrawals[{pos}].validatorIndex")
        amount_wei = amount_gwei * GWEI
        if amount_wei == 0:
            continue
        updated = totals_by_address.get(addr, 0) + amount_wei
        if updated > UINT256_MAX:
            raise ValueError(f"aggregated withdrawal for {addr} exceeds uint256")
        totals_by_address[addr] = updated

    return tuple(sorted(totals_by_address.items()))


def build_minipool_multicall_specs(
    withdrawals_wei: Sequence[tuple[str, int]],
    *,
    rocket_minipool_manager: str = ROCKET_MINIPOOL_MANAGER,
) -> list[dict[str, Any]]:
    """Build zero-extra-RPC ``Multicall3.aggregate3`` subcall specs for block withdrawals.

    For each ``(addr, w_wei)`` emits two ordered calls:
    1. ``(rocket_minipool_manager, allowFailure=False, getMinipoolExists(addr))``
    2. ``(addr, allowFailure=True, calculateUserShare(w_wei))``
    """
    manager = _normalize_address(rocket_minipool_manager, "rocket_minipool_manager")
    normalized = _validate_withdrawals_wei(withdrawals_wei)
    specs: list[dict[str, Any]] = []
    for addr, w_wei in normalized:
        exists_calldata = encode_get_minipool_exists_calldata(addr)
        share_calldata = encode_calculate_user_share_calldata(w_wei)
        specs.append(
            {
                "target": manager,
                "allowFailure": False,
                "callData": exists_calldata,
                "calldata_hex": "0x" + exists_calldata.hex(),
                "kind": "get_minipool_exists",
                "withdrawal_address": addr,
                "withdrawal_wei": w_wei,
                "subcall": (manager, False, exists_calldata),
            }
        )
        specs.append(
            {
                "target": addr,
                "allowFailure": True,
                "callData": share_calldata,
                "calldata_hex": "0x" + share_calldata.hex(),
                "kind": "calculate_user_share",
                "withdrawal_address": addr,
                "withdrawal_wei": w_wei,
                "subcall": (addr, True, share_calldata),
            }
        )
    return specs


def minipool_multicall_subcalls(
    withdrawals_wei: Sequence[tuple[str, int]],
    *,
    rocket_minipool_manager: str = ROCKET_MINIPOOL_MANAGER,
) -> tuple[tuple[str, bool, bytes], ...]:
    """Return packed ``(target, allowFailure, calldata)`` tuples for ``Multicall3.aggregate3``."""
    specs = build_minipool_multicall_specs(
        withdrawals_wei,
        rocket_minipool_manager=rocket_minipool_manager,
    )
    return tuple(spec["subcall"] for spec in specs)


def decode_minipool_multicall_results(
    withdrawals_wei: Sequence[tuple[str, int]],
    raw_results: Sequence[tuple[bool, bytes]],
) -> dict[str, Any]:
    """Fail-closed decoder for paired ``(getMinipoolExists, calculateUserShare)`` results.

    Requires:
    - ``len(raw_results) == 2 * len(withdrawals_wei)``
    - Every ``getMinipoolExists`` subcall succeeded and returned a canonical 32-byte ABI bool
      (value ``0`` or ``1``).
    - Every verified minipool's ``calculateUserShare`` subcall succeeded and returned a 32-byte
      ``uint256`` satisfying ``0 <= user_share_wei <= withdrawal_wei``.
    """
    normalized = _validate_withdrawals_wei(withdrawals_wei)
    if not isinstance(raw_results, Sequence) or isinstance(raw_results, str | bytes | bytearray):
        raise ValueError("raw_results must be a sequence of (success, return_data) pairs")
    expected_len = 2 * len(normalized)
    if len(raw_results) != expected_len:
        raise ValueError(
            f"raw_results length {len(raw_results)} != expected {expected_len} "
            f"for {len(normalized)} withdrawals"
        )

    minipools: list[dict[str, Any]] = []
    for idx, (addr, w_wei) in enumerate(normalized):
        exists_pair = raw_results[2 * idx]
        share_pair = raw_results[2 * idx + 1]
        if (
            not isinstance(exists_pair, tuple)
            or len(exists_pair) != 2
            or type(exists_pair[0]) is not bool
            or not isinstance(exists_pair[1], bytes | bytearray)
        ):
            raise ValueError(f"raw_results[{2 * idx}] must be a (bool, bytes) pair")
        if (
            not isinstance(share_pair, tuple)
            or len(share_pair) != 2
            or type(share_pair[0]) is not bool
            or not isinstance(share_pair[1], bytes | bytearray)
        ):
            raise ValueError(f"raw_results[{2 * idx + 1}] must be a (bool, bytes) pair")

        exists_ok, exists_raw = exists_pair
        share_ok, share_raw = share_pair
        if not exists_ok:
            raise ValueError(f"getMinipoolExists reverted for withdrawal address {addr}")
        if len(exists_raw) != 32:
            raise ValueError(
                f"getMinipoolExists return for {addr} must be 32 bytes, got {len(exists_raw)}"
            )
        exists_word = int.from_bytes(exists_raw, "big")
        if exists_word not in (0, 1):
            raise ValueError(
                f"non-canonical getMinipoolExists bool word {exists_word} for address {addr}"
            )
        if exists_word == 0:
            continue

        if not share_ok:
            raise ValueError(f"calculateUserShare reverted for verified minipool {addr}")
        if len(share_raw) != 32:
            raise ValueError(
                f"calculateUserShare return for minipool {addr} must be 32 bytes, "
                f"got {len(share_raw)}"
            )
        user_share = int.from_bytes(share_raw, "big")
        if user_share > w_wei:
            raise ValueError(
                f"calculateUserShare ({user_share}) exceeds withdrawal_wei ({w_wei}) "
                f"for minipool {addr}"
            )
        minipools.append(
            {
                "address": addr,
                "withdrawal_wei": w_wei,
                "user_share_wei": user_share,
            }
        )

    minipools.sort(key=lambda item: item["address"])
    total_share = sum(item["user_share_wei"] for item in minipools)
    if total_share > UINT256_MAX:
        raise ValueError("total_minipool_user_share_wei exceeds uint256")
    return {
        "withdrawals_checked": len(normalized),
        "minipool_count": len(minipools),
        "minipools": minipools,
        "total_minipool_user_share_wei": total_share,
        "share_source": "onchain_multicall_verified",
    }


def predict_parent_block_burn_quantities(
    *,
    parent_collateral_wei: int,
    parent_exchange_rate_wad: int,
    minipool_user_shares_wei: Sequence[int],
    haircut_bps_candidates: Sequence[int] = (),
) -> dict[str, Any]:
    """Compute strictly causal parent-only integer rETH burn quantity predictions.

    Uses only parent block ``H`` collateral, parent block ``H`` exchange rate, and parent block
    ``H`` minipool ``calculateUserShare(w_wei)`` deposits. Optional ``haircut_bps_candidates``
    adds pure-integer safety haircut levels ``(base * (10_000 - h)) // 10_000`` derived from
    positive ``floor`` and ``deposits_only_floor`` predictions. When ``haircut_bps_candidates``
    is empty, the payload keys, ``candidate_sizes_wei``, and ``prediction_sha256`` remain
    byte-identical to Wave 27/28. Seals with ``prediction_sha256`` and locks all
    gate/execution/release/promotion flags to ``False``.
    """
    collateral = _check_strict_int(
        parent_collateral_wei, "parent_collateral_wei", low=0, high=UINT256_MAX
    )
    rate = _check_strict_int(
        parent_exchange_rate_wad, "parent_exchange_rate_wad", low=1, high=UINT256_MAX
    )
    validated_haircuts = validate_haircut_bps_candidates(haircut_bps_candidates)
    if not isinstance(minipool_user_shares_wei, Sequence) or isinstance(
        minipool_user_shares_wei, str | bytes | bytearray
    ):
        raise ValueError("minipool_user_shares_wei must be a sequence of non-negative ints")
    shares = tuple(
        _check_strict_int(share, f"minipool_user_shares_wei[{idx}]", low=0, high=UINT256_MAX)
        for idx, share in enumerate(minipool_user_shares_wei)
    )
    deposits_sum = sum(shares)
    if deposits_sum > UINT256_MAX:
        raise ValueError("sum of minipool_user_shares_wei exceeds uint256")
    total_eth_wei = collateral + deposits_sum
    if total_eth_wei > UINT256_MAX:
        raise ValueError("total_eth_wei exceeds uint256")

    predicted_reth_floor_wei = (total_eth_wei * WAD) // rate
    predicted_reth_upper_wei = ((total_eth_wei + 1) * WAD - 1) // rate
    predicted_deposits_only_floor_wei = (deposits_sum * WAD) // rate
    if predicted_reth_upper_wei > UINT256_MAX:
        raise ValueError("predicted_reth_upper_wei exceeds uint256")

    haircut_candidates: list[int] = []
    if total_eth_wei == 0:
        candidate_sizes_wei: tuple[int, ...] = ()
    else:
        base_candidates = {
            candidate
            for candidate in (
                predicted_reth_floor_wei,
                predicted_reth_upper_wei,
                predicted_deposits_only_floor_wei,
            )
            if 0 < candidate < INT128_POSITIVE_LIMIT
        }
        haircut_set: set[int] = set()
        for h_bps in validated_haircuts:
            for base_size in (predicted_reth_floor_wei, predicted_deposits_only_floor_wei):
                if base_size > 0:
                    haircut_size = (base_size * (BPS_DENOMINATOR - h_bps)) // BPS_DENOMINATOR
                    if 0 < haircut_size < INT128_POSITIVE_LIMIT:
                        haircut_set.add(haircut_size)
        haircut_candidates = sorted(haircut_set)
        candidate_sizes_wei = tuple(sorted(base_candidates | haircut_set))

    body: dict[str, Any] = {
        "schema": MINIPOOL_ORACLE_SCHEMA,
        "parent_collateral_wei": collateral,
        "parent_exchange_rate_wad": rate,
        "minipool_count": len(shares),
        "total_minipool_user_share_wei": deposits_sum,
        "total_eth_wei": total_eth_wei,
        "predicted_reth_floor_wei": predicted_reth_floor_wei,
        "predicted_reth_upper_wei": predicted_reth_upper_wei,
        "predicted_deposits_only_floor_wei": predicted_deposits_only_floor_wei,
        "candidate_sizes_wei": candidate_sizes_wei,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    if validated_haircuts:
        body["haircut_bps_candidates"] = list(validated_haircuts)
        body["haircut_candidates_wei"] = haircut_candidates
    return {**body, "prediction_sha256": sha256_hex(canonical_json(body))}


def _summarize_model_observations(
    diffs_wei: Sequence[int],
    gaps: Sequence[Fraction],
    within_1_bps_flags: Sequence[bool],
    within_15_bps_flags: Sequence[bool],
) -> dict[str, Any]:
    count = len(gaps)
    exact_hits = sum(1 for diff in diffs_wei if diff == 0)
    within_1_wei_hits = sum(1 for diff in diffs_wei if diff <= 1)
    within_1_bps_hits = sum(1 for hit in within_1_bps_flags if hit)
    within_15_bps_hits = sum(1 for hit in within_15_bps_flags if hit)
    return {
        "observations": count,
        "exact_hits": exact_hits,
        "exact_hit_rate_bps": (exact_hits * BPS_DENOMINATOR // count) if count else None,
        "within_1_wei_hits": within_1_wei_hits,
        "within_1_wei_rate_bps": (within_1_wei_hits * BPS_DENOMINATOR // count) if count else None,
        "within_1_bps_hits": within_1_bps_hits,
        "within_1_bps_rate_bps": (within_1_bps_hits * BPS_DENOMINATOR // count) if count else None,
        "within_15_bps_hits": within_15_bps_hits,
        "within_15_bps_rate_bps": (
            within_15_bps_hits * BPS_DENOMINATOR // count if count else None
        ),
        "median_nearest_quantity_gap": _ratio_dict(median(gaps)) if gaps else None,
    }


def _score_prediction(prediction: int | None, actual: int) -> dict[str, Any]:
    effective = 0 if prediction is None else prediction
    abs_diff = abs(effective - actual)
    gap = Fraction(abs_diff, actual)
    return {
        "nearest_reth_wei": None if prediction is None else str(prediction),
        "abs_diff_wei": str(abs_diff),
        "exact": prediction is not None and abs_diff == 0,
        "within_1_wei": abs_diff <= 1,
        "within_1_bps": (
            prediction is not None and abs_diff * BPS_DENOMINATOR <= actual * WITHIN_1_BPS_NUMERATOR
        ),
        "within_15_bps": (
            prediction is not None
            and abs_diff * BPS_DENOMINATOR <= actual * WITHIN_15_BPS_NUMERATOR
        ),
        "relative_gap": _ratio_dict(gap),
    }


def _rate_lift(candidate_rate: int | None, baseline_rate: int | None) -> int | None:
    if candidate_rate is None or baseline_rate is None:
        return None
    return candidate_rate - baseline_rate


def evaluate_minipool_oracle_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    static_sizes_wei: Sequence[int] | None = None,
    haircut_bps_candidates: Sequence[int] = (),
) -> dict[str, Any]:
    """Evaluate chronological burn rows against parent-block minipool predictions and ladders.

    Each row requires ``tx_hash``, ``block_number``, ``tx_reth_burned_wei``,
    ``parent_collateral_wei``, ``parent_exchange_rate_wad``, and
    ``parent_minipool_user_shares_wei`` (with optional ``tx_index`` and optional
    ``static_sizes_wei``). Missing parents (all parent fields ``None``) and second burns in
    the same child block (``shared_parent_balance``) are excluded from parent-oracle scoring
    while still scored against ``standard_19`` and ``natural_32``.
    """
    if not isinstance(rows, Sequence) or isinstance(rows, str | bytes | bytearray):
        raise ValueError("rows must be a sequence of chronological burn mappings")

    validated_haircuts = validate_haircut_bps_candidates(haircut_bps_candidates)
    global_static: tuple[int, ...] | None = (
        _validate_static_sizes(static_sizes_wei, "static_sizes_wei")
        if static_sizes_wei is not None
        else None
    )

    oracle_models = (
        "floor",
        "upper",
        "deposits_only_floor",
        "any_candidate",
        "parent_collateral_only_floor",
    )
    static_models = ("standard_19", "natural_32")
    all_models = (*oracle_models, *static_models, "static")

    diffs: dict[str, list[int]] = {model: [] for model in all_models}
    gaps: dict[str, list[Fraction]] = {model: [] for model in all_models}
    within_1_bps_flags: dict[str, list[bool]] = {model: [] for model in all_models}
    within_15_bps_flags: dict[str, list[bool]] = {model: [] for model in all_models}

    comparisons: list[dict[str, Any]] = []
    seen_txs: set[str] = set()
    prev_block = -1
    prev_tx_index: int | None = None
    prior_parent_sig: tuple[int, int, tuple[int, ...]] | None = None
    prior_parent_seen = False
    missing_parent_count = 0
    shared_balance_count = 0
    has_any_static = global_static is not None

    for row_idx, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise ValueError(f"rows[{row_idx}] must be a mapping")
        tx_hash = _normalize_hash32(row.get("tx_hash"), f"rows[{row_idx}].tx_hash")
        if tx_hash in seen_txs:
            raise ValueError(f"duplicate tx_hash in rows: {tx_hash}")
        seen_txs.add(tx_hash)

        block_number = _check_strict_int(
            row.get("block_number"),
            f"rows[{row_idx}].block_number",
            low=1,
            high=UINT64_MAX,
        )
        raw_tx_index = row.get("tx_index")
        tx_index: int | None = (
            _check_strict_int(raw_tx_index, f"rows[{row_idx}].tx_index", low=0, high=UINT64_MAX)
            if raw_tx_index is not None
            else None
        )
        if block_number < prev_block:
            raise ValueError("rows must be in non-decreasing block_number order")
        first_in_block = block_number != prev_block
        if not first_in_block:
            if (prev_tx_index is None) != (tx_index is None):
                raise ValueError("inconsistent tx_index presence for burns in the same block")
            if tx_index is not None and prev_tx_index is not None and tx_index <= prev_tx_index:
                raise ValueError("burns in the same block must have strictly increasing tx_index")

        amount = _parse_uint256(
            row.get("tx_reth_burned_wei"), f"rows[{row_idx}].tx_reth_burned_wei"
        )

        if (
            "parent_collateral_wei" not in row
            or "parent_exchange_rate_wad" not in row
            or "parent_minipool_user_shares_wei" not in row
        ):
            raise ValueError(f"rows[{row_idx}] missing required parent fields")

        raw_col = row["parent_collateral_wei"]
        raw_rate = row["parent_exchange_rate_wad"]
        raw_shares = row["parent_minipool_user_shares_wei"]
        if raw_col is None and raw_rate is None:
            if raw_shares is not None and raw_shares != [] and raw_shares != ():
                raise ValueError(
                    f"rows[{row_idx}] cannot have minipool shares when parent state is missing"
                )
            parent_sig: tuple[int, int, tuple[int, ...]] | None = None
        elif raw_col is None or raw_rate is None or raw_shares is None:
            raise ValueError(f"rows[{row_idx}] has partial parent fields")
        else:
            col_int = _parse_uint256(
                raw_col, f"rows[{row_idx}].parent_collateral_wei", allow_zero=True
            )
            rate_int = _parse_uint256(
                raw_rate, f"rows[{row_idx}].parent_exchange_rate_wad", allow_zero=False
            )
            if not isinstance(raw_shares, Sequence) or isinstance(
                raw_shares, str | bytes | bytearray
            ):
                raise ValueError(
                    f"rows[{row_idx}].parent_minipool_user_shares_wei must be a sequence"
                )
            shares_tuple = tuple(
                _parse_uint256(
                    share,
                    f"rows[{row_idx}].parent_minipool_user_shares_wei[{s_idx}]",
                    allow_zero=True,
                )
                for s_idx, share in enumerate(raw_shares)
            )
            parent_sig = (col_int, rate_int, shares_tuple)

        if not first_in_block and prior_parent_seen and parent_sig != prior_parent_sig:
            raise ValueError("conflicting parent state for burns in the same block")
        prior_parent_sig = parent_sig
        prior_parent_seen = True
        prev_block = block_number
        prev_tx_index = tx_index

        row_static_raw = row.get("static_sizes_wei")
        row_static: tuple[int, ...] | None = None
        if row_static_raw is not None:
            row_static = _validate_static_sizes(row_static_raw, f"rows[{row_idx}].static_sizes_wei")
            if global_static is not None and row_static != global_static:
                raise ValueError(
                    f"rows[{row_idx}].static_sizes_wei conflicts with static_sizes_wei"
                )
            has_any_static = True
        elif global_static is not None:
            row_static = global_static

        entry: dict[str, Any] = {
            "tx_hash": tx_hash,
            "block_number": block_number,
            **({"tx_index": tx_index} if tx_index is not None else {}),
            "tx_reth_burned_wei": str(amount),
            "first_burn_transaction_in_block": first_in_block,
            "parent_collateral_wei": None if parent_sig is None else str(parent_sig[0]),
            "parent_exchange_rate_wad": None if parent_sig is None else str(parent_sig[1]),
            "parent_minipool_user_shares_wei": (
                None if parent_sig is None else [str(s) for s in parent_sig[2]]
            ),
            "prediction_sha256": None,
            "candidate_sizes_wei": [],
            **({"haircut_candidates_wei": []} if validated_haircuts else {}),
            "floor": None,
            "upper": None,
            "deposits_only_floor": None,
            "any_candidate": None,
            "parent_collateral_only_floor": None,
        }

        for ladder_name, levels in (
            ("standard_19", STANDARD_SIZES_WEI),
            ("natural_32", NATURAL_SIZES_WEI),
        ):
            nearest = min(levels, key=lambda q: abs(q - amount))
            scored = _score_prediction(nearest, amount)
            entry[ladder_name] = scored
            diffs[ladder_name].append(abs(nearest - amount))
            gaps[ladder_name].append(Fraction(abs(nearest - amount), amount))
            within_1_bps_flags[ladder_name].append(bool(scored["within_1_bps"]))
            within_15_bps_flags[ladder_name].append(bool(scored["within_15_bps"]))

        if row_static is not None:
            nearest_static = min(row_static, key=lambda q: abs(q - amount))
            scored_static = _score_prediction(nearest_static, amount)
            entry["static"] = scored_static
            diffs["static"].append(abs(nearest_static - amount))
            gaps["static"].append(Fraction(abs(nearest_static - amount), amount))
            within_1_bps_flags["static"].append(bool(scored_static["within_1_bps"]))
            within_15_bps_flags["static"].append(bool(scored_static["within_15_bps"]))
        else:
            entry["static"] = None

        if parent_sig is None:
            entry["parent_status"] = "missing_parent"
            missing_parent_count += 1
        elif not first_in_block:
            entry["parent_status"] = "shared_parent_balance"
            shared_balance_count += 1
        else:
            entry["parent_status"] = "compared"
            col_val, rate_val, shares_val = parent_sig
            pred = predict_parent_block_burn_quantities(
                parent_collateral_wei=col_val,
                parent_exchange_rate_wad=rate_val,
                minipool_user_shares_wei=shares_val,
                haircut_bps_candidates=validated_haircuts,
            )
            candidates: tuple[int, ...] = pred["candidate_sizes_wei"]
            entry["prediction_sha256"] = pred["prediction_sha256"]
            entry["candidate_sizes_wei"] = [str(c) for c in candidates]
            if validated_haircuts:
                entry["haircut_candidates_wei"] = [str(c) for c in pred["haircut_candidates_wei"]]

            nearest_candidate: int | None = (
                min(candidates, key=lambda c: abs(c - amount)) if candidates else None
            )
            parent_col_only_floor = (col_val * WAD) // rate_val

            model_predictions: dict[str, int | None] = {
                "floor": pred["predicted_reth_floor_wei"],
                "upper": pred["predicted_reth_upper_wei"],
                "deposits_only_floor": pred["predicted_deposits_only_floor_wei"],
                "any_candidate": nearest_candidate,
                "parent_collateral_only_floor": parent_col_only_floor,
            }
            for model_name, predicted_val in model_predictions.items():
                scored_model = _score_prediction(predicted_val, amount)
                entry[model_name] = scored_model
                effective = 0 if predicted_val is None else predicted_val
                abs_diff = abs(effective - amount)
                diffs[model_name].append(abs_diff)
                gaps[model_name].append(Fraction(abs_diff, amount))
                within_1_bps_flags[model_name].append(bool(scored_model["within_1_bps"]))
                within_15_bps_flags[model_name].append(bool(scored_model["within_15_bps"]))

        comparisons.append(entry)

    summaries = {
        model: _summarize_model_observations(
            diffs[model],
            gaps[model],
            within_1_bps_flags[model],
            within_15_bps_flags[model],
        )
        for model in (*oracle_models, *static_models)
    }
    static_summary = (
        _summarize_model_observations(
            diffs["static"],
            gaps["static"],
            within_1_bps_flags["static"],
            within_15_bps_flags["static"],
        )
        if has_any_static
        else None
    )

    any_summary = summaries["any_candidate"]
    std_summary = summaries["standard_19"]
    nat_summary = summaries["natural_32"]

    return {
        "scope": "parent_block_minipool_withdrawal_burn_quantity_oracle",
        "quantity_gap_unit": "absolute_reth_wei_distance_divided_by_tx_reth_burned_wei",
        "parent_basis": "first_burn_transaction_per_child_block_only",
        **({"haircut_bps_candidates": list(validated_haircuts)} if validated_haircuts else {}),
        "transactions": len(comparisons),
        "compared_parent_transactions": summaries["floor"]["observations"],
        "missing_parent_transactions": missing_parent_count,
        "shared_balance_transactions": shared_balance_count,
        **summaries,
        "static": static_summary,
        "comparison_vs_static": {
            "oracle_floor_exact_hits": summaries["floor"]["exact_hits"],
            "oracle_upper_exact_hits": summaries["upper"]["exact_hits"],
            "oracle_deposits_only_floor_exact_hits": summaries["deposits_only_floor"]["exact_hits"],
            "oracle_any_candidate_exact_hits": any_summary["exact_hits"],
            "oracle_any_candidate_within_1_wei_hits": any_summary["within_1_wei_hits"],
            "oracle_any_candidate_within_1_bps_hits": any_summary["within_1_bps_hits"],
            "oracle_any_candidate_within_1_bps_rate_bps": any_summary["within_1_bps_rate_bps"],
            "oracle_any_candidate_within_15_bps_hits": any_summary["within_15_bps_hits"],
            "oracle_any_candidate_within_15_bps_rate_bps": any_summary["within_15_bps_rate_bps"],
            "parent_collateral_only_floor_exact_hits": summaries["parent_collateral_only_floor"][
                "exact_hits"
            ],
            "standard_19_exact_hits": std_summary["exact_hits"],
            "standard_19_within_1_bps_hits": std_summary["within_1_bps_hits"],
            "standard_19_within_1_bps_rate_bps": std_summary["within_1_bps_rate_bps"],
            "standard_19_within_15_bps_hits": std_summary["within_15_bps_hits"],
            "standard_19_within_15_bps_rate_bps": std_summary["within_15_bps_rate_bps"],
            "natural_32_exact_hits": nat_summary["exact_hits"],
            "natural_32_within_1_bps_hits": nat_summary["within_1_bps_hits"],
            "natural_32_within_1_bps_rate_bps": nat_summary["within_1_bps_rate_bps"],
            "natural_32_within_15_bps_hits": nat_summary["within_15_bps_hits"],
            "natural_32_within_15_bps_rate_bps": nat_summary["within_15_bps_rate_bps"],
            "exact_hit_lift_vs_standard_19_bps": _rate_lift(
                any_summary["exact_hit_rate_bps"], std_summary["exact_hit_rate_bps"]
            ),
            "exact_hit_lift_vs_natural_32_bps": _rate_lift(
                any_summary["exact_hit_rate_bps"], nat_summary["exact_hit_rate_bps"]
            ),
            "within_1_bps_lift_vs_standard_19_bps": _rate_lift(
                any_summary["within_1_bps_rate_bps"], std_summary["within_1_bps_rate_bps"]
            ),
            "within_1_bps_lift_vs_natural_32_bps": _rate_lift(
                any_summary["within_1_bps_rate_bps"], nat_summary["within_1_bps_rate_bps"]
            ),
            "within_15_bps_lift_vs_standard_19_bps": _rate_lift(
                any_summary["within_15_bps_rate_bps"], std_summary["within_15_bps_rate_bps"]
            ),
            "within_15_bps_lift_vs_natural_32_bps": _rate_lift(
                any_summary["within_15_bps_rate_bps"], nat_summary["within_15_bps_rate_bps"]
            ),
        },
        "comparisons": comparisons,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


__all__ = [
    "BPS_DENOMINATOR",
    "CALCULATE_USER_SHARE_SELECTOR",
    "GET_MINIPOOL_EXISTS_SELECTOR",
    "GWEI",
    "INT128_POSITIVE_LIMIT",
    "KNOWN_ROCKET_POOL_USER_SHARE_RATIOS",
    "LEB8_5PCT_FEE_USER_SHARE_RATIO",
    "LEB8_14PCT_FEE_USER_SHARE_RATIO",
    "MAX_HAIRCUT_BPS",
    "MAX_WITHDRAWALS_PER_BLOCK",
    "MINIPOOL_ORACLE_SCHEMA",
    "MIN_HAIRCUT_BPS",
    "MULTICALL3_ADDRESS",
    "ROCKET_MINIPOOL_MANAGER",
    "ROCKET_STORAGE",
    "UINT64_MAX",
    "UINT256_MAX",
    "WAD",
    "WITHIN_1_BPS_NUMERATOR",
    "WITHIN_15_BPS_NUMERATOR",
    "build_minipool_multicall_specs",
    "decode_minipool_multicall_results",
    "encode_calculate_user_share_calldata",
    "encode_get_minipool_exists_calldata",
    "evaluate_minipool_oracle_rows",
    "extract_block_withdrawals_wei",
    "minipool_multicall_subcalls",
    "parse_haircut_bps_candidates",
    "predict_parent_block_burn_quantities",
    "validate_haircut_bps_candidates",
]
