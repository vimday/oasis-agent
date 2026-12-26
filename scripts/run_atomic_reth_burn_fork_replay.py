#!/usr/bin/env python3
"""Head-to-head Cancun/Osaka Anvil Mainnet-Fork replay harness for OasisAtomicRethBurnExecutor.

Deploys compiled `OasisAtomicRethBurnExecutor` onto a loopback Anvil Ethereum Mainnet fork pinned
to a real mainnet block, leaves the executor with **ZERO ETH (`0 wei`) AND ZERO rETH (`0 wei`)
INVENTORY**, and executes either:

- `--venue ekubo` (`executeAtomicBurnEkubo`, default): pinned to block `26676074` (parent of real
  mainnet `ekubo_only` tx `0x582d7584...`, 3 minipools, `309,660` gas benchmark) against REAL
  Ethereum Mainnet Ekubo Core + REAL Rocket Pool `rETH` + REAL minipools.
- `--venue univ4` (`executeAtomicBurnUniV4`): e.g. pinned to block `26688871` (parent of real
  mainnet pure-Uniswap-v4 tx `0x87fdeb79...`, `245,244` gas benchmark) against REAL Ethereum
  Mainnet Uniswap v4 `PoolManager` + REAL Rocket Pool `rETH`, with optional loopback-only
  `--fund-reth-collateral-wei` to model an exact same-block backrun deposit arrival (honestly
  recorded as `real_state_only: false` and `synthetic_backrun_collateral_wei: "<wei>"`).
- `--venue split_ekubo_univ4` (`executeAtomicBurnEkuboUniV4Split`): nested flash accounting
  (`Ekubo.lock() -> UniV4.unlock() -> single rETH.burn(ekubo + univ4) -> settle BOTH`) in ONE
  zero-inventory transaction, verifying ALL THREE on-chain events in one receipt (Ekubo anonymous
  `log0` swap, Uniswap v4 canonical `PoolManager.Swap`, and ONE SINGLE `TokensBurned` equal to
  `ekubo_reth_swapped + univ4_reth_swapped`) with `0 wei` start and `0 wei` residuals.
- `--venue split_univ4_univ3` (`executeAtomicBurnUniV4UniV3Split`): 2-venue nested flash accounting
  (`UniV4.unlock() -> UniV3.swap() -> single rETH.burn(univ4 + univ3) -> pay UniV3 WETH -> settle
  UniV4 ETH`) with zero Ekubo Core interaction, verifying UniV4 `Swap`, UniV3 `Swap`, and ONE
  SINGLE `TokensBurned` equal to `univ4_reth_swapped + univ3_reth_swapped`.
- `--venue tri_split_ekubo_univ4_univ3` (`executeAtomicBurnTriSplit`): 3-venue nested flash
  accounting (`Ekubo.lock() -> UniV4.unlock() -> UniV3.swap() -> single rETH.burn(ekubo + univ4 +
  univ3) -> pay UniV3 WETH -> settle UniV4 -> settle Ekubo`) in ONE zero-inventory transaction,
  verifying Ekubo `log0`, UniV4 `Swap`, UniV3 `Swap`, and ONE SINGLE `TokensBurned`.
- `--venue wsteth_two_hop` (`executeAtomicBurnWstethTwoHop`): sequential 2-hop nested flash
  accounting (`Ekubo.lock() -> UniV4.unlock() -> UniV4.swap(wstETH->rETH exactOut) ->
  UniV4.sync(wstETH) -> Ekubo.swap(ETH->wstETH exactOut) -> Ekubo.withdraw(wstETH->PoolManager) ->
  UniV4.settle() -> UniV4.take(rETH) -> rETH.burn() -> Ekubo.pay(ETH)`) in ONE zero-inventory
  transaction, verifying Ekubo `log0` (`0xb89fdd4f...31a1`), direct `wstETH`
  `Transfer(EKUBO_CORE -> UNIV4_POOL_MANAGER)` with 0-wei intermediate conservation, UniV4 `Swap`
  (`0xf24af07c...4f4d`), ONE SINGLE `TokensBurned`, and `0 wei` ETH/rETH/wstETH residuals.

Uses ONLY ephemeral runtime-generated local test keys (`Account.create()`), never reads `.env`,
binds Anvil strictly to `127.0.0.1`, never broadcasts on any external network, verifies
`TokensBurned` + venue swap logs (`log0` for Ekubo, `Swap(bytes32 indexed id, ...)` for UniV4,
or both + single `TokensBurned` for `split_ekubo_univ4`), `0 wei` residual, and strictly positive
net ETH profit starting from `0 wei` balance, and writes a deterministic JSON report
(`schema: "oasis.atomic-reth-burn-fork-replay.v1"`) with `report_sha256`,
`execution_eligible: false`, and `release_permitted: false`.
"""

import argparse
import json
import shutil
import socket
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from eth_abi.abi import decode, encode
from eth_account import Account
from eth_hash.auto import keccak
from web3 import Web3
from web3.types import RPCEndpoint, TxReceipt

from oasis_agent import commands
from oasis_agent.fastpath.burn_competition import RETH_TOKEN as ROCKET_TOKEN_RETH_ADDRESS
from oasis_agent.fastpath.burn_competition import WETH as _CANONICAL_WETH_ADDRESS
from oasis_agent.fastpath.cl_tick_probe import UNIV3_100_ADDRESS as _CANONICAL_UNIV3_100_ADDRESS
from oasis_agent.fastpath.reth_wsteth_hop import (
    ERC20_TRANSFER_TOPIC0,
    WSTETH_AMOUNT_UNIT,
)
from oasis_agent.fastpath.reth_wsteth_hop import (
    UNIV4_WSTETH_RETH_POOL_ID as _CANONICAL_UNIV4_WSTETH_RETH_POOL_ID,
)
from oasis_agent.fastpath.reth_wsteth_hop import (
    WSTETH_TOKEN as _CANONICAL_WSTETH_ADDRESS,
)
from oasis_agent.models.common import canonical_json, normalize_address, sha256_hex

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCHEMA = "oasis.atomic-reth-burn-fork-replay.v1"
_ETHEREUM_CHAIN_ID = 1
_MAX_MINIPOOLS = 8
_MAX_UINT96 = (1 << 96) - 1
_MAX_UINT128 = (1 << 128) - 1
_MAX_INT128 = (1 << 127) - 1
_MIN_INT128 = -(1 << 127)
_MAX_UINT32 = (1 << 32) - 1
_EKUBO_MAX_SKIP_AHEAD = 0x7FFF_FFFF
_MIN_INT256 = -(1 << 255)
_MAX_INT256 = (1 << 255) - 1
_ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"

_SUPPORTED_VENUES: tuple[str, ...] = (
    "ekubo",
    "univ4",
    "split_ekubo_univ4",
    "split_univ4_univ3",
    "tri_split_ekubo_univ4_univ3",
    "wsteth_two_hop",
)
type VenueName = Literal[
    "ekubo",
    "univ4",
    "split_ekubo_univ4",
    "split_univ4_univ3",
    "tri_split_ekubo_univ4_univ3",
    "wsteth_two_hop",
]
_DIRECT_EKUBO_VENUES: tuple[str, ...] = (
    "ekubo",
    "split_ekubo_univ4",
    "tri_split_ekubo_univ4_univ3",
)
_EKUBO_VENUES: tuple[str, ...] = (
    "ekubo",
    "split_ekubo_univ4",
    "tri_split_ekubo_univ4_univ3",
    "wsteth_two_hop",
)
_DIRECT_UNIV4_VENUES: tuple[str, ...] = (
    "univ4",
    "split_ekubo_univ4",
    "split_univ4_univ3",
    "tri_split_ekubo_univ4_univ3",
)
_UNIV4_VENUES: tuple[str, ...] = (
    "univ4",
    "split_ekubo_univ4",
    "split_univ4_univ3",
    "tri_split_ekubo_univ4_univ3",
    "wsteth_two_hop",
)
_UNIV3_VENUES: tuple[str, ...] = ("split_univ4_univ3", "tri_split_ekubo_univ4_univ3")
_MULTI_LEG_VENUES: tuple[str, ...] = (
    "split_ekubo_univ4",
    "split_univ4_univ3",
    "tri_split_ekubo_univ4_univ3",
)
_DEFAULT_VENUE: VenueName = "ekubo"
_UNIV4_MAX_LP_FEE = 1_000_000
_UNIV4_MAX_TICK_SPACING = 32_767
_UNIV4_MIN_SQRT_PRICE = 4_295_128_739
_UNIV4_MAX_SQRT_PRICE = 1_461_446_703_485_210_103_287_273_052_203_988_822_378_723_970_342

_DEFAULT_DOCKER_IMAGE = "ghcr.io/foundry-rs/foundry:latest"
_DEFAULT_HARDFORK = "osaka"
_SUPPORTED_HARDFORKS: tuple[str, ...] = ("osaka", "prague", "cancun")
_DEFAULT_ARTIFACTS_DIR = Path("contracts/out")
_EXECUTOR_ARTIFACT_REL = "OasisAtomicRethBurnExecutor.sol/OasisAtomicRethBurnExecutor.json"
_DEFAULT_FORK_URL = "https://eth.drpc.org"
_DEFAULT_FORK_BLOCK = 26_676_074
_DEFAULT_MINIPOOLS = (
    "0xda672d8cdfca3a7ade09cf5aa525376def265b24,"
    "0x58f281001012fbfaacff977ad4f950d50c97eea2,"
    "0x7ceabf13281b1bb6a35b2b4f01c80a40c801e18f"
)
_DEFAULT_ETH_SWAP_IN_WEI = 20_970_089_299_116_378
_DEFAULT_SQRT_RATIO_LIMIT = "0x00000000400065a8177fae27"
_DEFAULT_EKUBO_POOL_CONFIG = "0x00000000000000000000000000000000000000000020c49ba5e353f7800003e8"
_DEFAULT_UNIV4_FEE = 20_500
_DEFAULT_UNIV4_TICK_SPACING = 205
_DEFAULT_UNIV4_AMOUNT_SPECIFIED = -871_200_000_000_000_000
_DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96 = "4295128740"
_DEFAULT_UNIV3_RETH_OUT_WEI = 1_000_000_000_000_000_000
_DEFAULT_UNIV3_SQRT_PRICE_LIMIT_X96 = str(_UNIV4_MAX_SQRT_PRICE - 1)
_DEFAULT_MAX_UNIV3_WETH_IN_WEI = 2_000_000_000_000_000_000
_DEFAULT_TWOHOP_EKUBO_POOL_CONFIG = (
    "0x0000000000000000000000000000000000000000000346dc5d63886680000064"
)
_DEFAULT_TWOHOP_UNIV4_FEE = 100
_DEFAULT_TWOHOP_UNIV4_TICK_SPACING = 1
_DEFAULT_TWOHOP_RETH_OUT_WEI = 1_000_000_000_000_000_000
_DEFAULT_TWOHOP_MAX_ETH_OWED_WEI = 2_000_000_000_000_000_000
_DEFAULT_BRIBE_WEI = 100_000_000_000_000
_DEFAULT_COMPETITOR_GAS = 309_660
_DEFAULT_STARTUP_TIMEOUT_S = 45

# Canonical Ethereum Mainnet addresses and event signatures.
EKUBO_CORE_ADDRESS = "0x00000000000014aa86c5d3c41765bb24e11bd701"
UNIV4_POOL_MANAGER_ADDRESS = "0x000000000004444c5dc75cb358380d2e3de08a90"
UNIV3_100_POOL_ADDRESS = _CANONICAL_UNIV3_100_ADDRESS
WETH_ADDRESS = _CANONICAL_WETH_ADDRESS
WSTETH_ADDRESS = _CANONICAL_WSTETH_ADDRESS
EKUBO_ETH_RETH_POOL_ID = "0x964a1828ae0e55c939c302b3647a65d77f93f950f14723c0ddbc9e7479758116"
EKUBO_ETH_WSTETH_POOL_ID = (
    "0x"
    + keccak(
        encode(
            ["address", "address", "bytes32"],
            [
                _ZERO_ADDRESS,
                Web3.to_checksum_address(WSTETH_ADDRESS),
                bytes.fromhex(_DEFAULT_TWOHOP_EKUBO_POOL_CONFIG[2:]),
            ],
        )
    ).hex()
)
UNIV4_ETH_RETH_POOL_ID = "0xc1acf514a3d683d0ea55067995c26db8a8f1b87cb110bb24c1e30d3cd8387741"
UNIV4_WSTETH_RETH_POOL_ID = _CANONICAL_UNIV4_WSTETH_RETH_POOL_ID
EKUBO_MIN_SWAP_LOG_BYTES = 84
TOKENS_BURNED_TOPIC0 = "0x" + keccak(b"TokensBurned(address,uint256,uint256,uint256)").hex()
UNIV4_SWAP_TOPIC0 = (
    "0x" + keccak(b"Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24)").hex()
)
UNIV3_SWAP_TOPIC0 = (
    "0x" + keccak(b"Swap(address,address,int256,int256,uint160,uint128,int24)").hex()
)

# Minimal rETH ABI for balance verification on the local fork.
_RETH_MINIMAL_ABI: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "balanceOf",
        "stateMutability": "view",
        "inputs": [{"name": "account", "type": "address"}],
        "outputs": [{"name": "", "type": "uint256"}],
    },
]


def _require_int(
    value: Any,
    name: str,
    *,
    min_value: int = 0,
    max_value: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < min_value:
        raise ValueError(f"{name} must be an integer >= {min_value}")
    if max_value is not None and value > max_value:
        raise ValueError(f"{name} must be <= {max_value}")
    return value


def validate_fork_url(url: str) -> str:
    """Validate fork RPC URL, rejecting credentials, query strings, fragments, and non-HTTPS."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("fork URL must be a non-empty string")
    cleaned = url.strip()
    is_https = cleaned.startswith("https://")
    is_loopback_http = cleaned.startswith("http://127.0.0.1:") or cleaned.startswith(
        "http://localhost:"
    )
    if not (is_https or is_loopback_http):
        raise ValueError("fork URL must use https:// (or loopback http://127.0.0.1/localhost)")
    if "@" in cleaned or "?" in cleaned or "#" in cleaned:
        raise ValueError("fork URL must not contain userinfo, query string, or fragment")
    return cleaned


def redact_url_for_log(url: str) -> str:
    """Return scheme + host (+ port) with userinfo, path, query, and fragment redacted."""
    if not isinstance(url, str) or not url.strip():
        return "<empty-url>"
    parsed = urlsplit(url.strip())
    if not parsed.scheme or not parsed.hostname:
        return "<redacted-url>"
    host = parsed.hostname
    if ":" in host:
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port is not None else ""
    redacted = f"{parsed.scheme}://{host}{port}"
    if parsed.path and parsed.path != "/":
        redacted += "/<redacted>"
    return redacted


def parse_minipools_arg(raw: str) -> tuple[str, ...]:
    """Parse and validate a comma-separated list of Rocket Pool minipool addresses."""
    if not isinstance(raw, str):
        raise ValueError("minipools must be a string")
    stripped = raw.strip()
    if not stripped:
        return ()
    parts = [item.strip() for item in stripped.split(",")]
    if any(not item for item in parts):
        raise ValueError("minipools list contains an empty address entry")
    if len(parts) > _MAX_MINIPOOLS:
        raise ValueError(f"minipools count {len(parts)} exceeds maximum {_MAX_MINIPOOLS}")
    normalized: list[str] = []
    for item in parts:
        addr = normalize_address(item)
        if addr == _ZERO_ADDRESS:
            raise ValueError("minipools list must not contain the zero address")
        normalized.append(addr)
    return tuple(normalized)


def parse_sqrt_ratio_limit(raw: str | int) -> int:
    """Parse Ekubo `uint96 sqrtRatioLimit` from hex (`0x...`) or decimal integer (> 0)."""
    if isinstance(raw, bool):
        raise ValueError("sqrt_ratio_limit must be an integer or hex string, not bool")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            raise ValueError("sqrt_ratio_limit must be non-empty")
        try:
            value = int(cleaned, 16) if cleaned.lower().startswith("0x") else int(cleaned, 10)
        except ValueError as exc:
            raise ValueError(f"invalid sqrt_ratio_limit: {raw!r}") from exc
    else:
        raise ValueError("sqrt_ratio_limit must be an integer or hex string")
    return _require_int(value, "sqrt_ratio_limit", min_value=1, max_value=_MAX_UINT96)


def parse_pool_config(raw: str) -> bytes:
    """Parse and validate a 32-byte Ekubo `PoolConfig` enforcing zero extension address."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("pool_config must be a non-empty 32-byte hex string")
    cleaned = raw.strip()
    if not cleaned.lower().startswith("0x"):
        raise ValueError("pool_config must be 0x-prefixed hex")
    hex_body = cleaned[2:]
    if len(hex_body) != 64:
        raise ValueError(
            f"pool_config must be exactly 32 bytes (64 hex chars), got {len(hex_body)}"
        )
    try:
        config_bytes = bytes.fromhex(hex_body)
    except ValueError as exc:
        raise ValueError("pool_config contains invalid hex characters") from exc
    if config_bytes == b"\x00" * 32:
        raise ValueError("pool_config must not be all-zero")
    if config_bytes[:20] != b"\x00" * 20:
        raise ValueError("pool_config top 20 bytes (extension address) must be zero")
    return config_bytes


def parse_sqrt_price_limit_x96(raw: str | int, *, name: str = "univ4_sqrt_price_limit_x96") -> int:
    """Parse Uniswap v3/v4 `uint160 sqrtPriceLimitX96` strictly within (MIN, MAX) bounds."""
    if isinstance(raw, bool):
        raise ValueError(f"{name} must be an integer or hex string, not bool")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            raise ValueError(f"{name} must be non-empty")
        try:
            value = int(cleaned, 16) if cleaned.lower().startswith("0x") else int(cleaned, 10)
        except ValueError as exc:
            raise ValueError(f"invalid {name}: {raw!r}") from exc
    else:
        raise ValueError(f"{name} must be an integer or hex string")
    return _require_int(
        value,
        name,
        min_value=_UNIV4_MIN_SQRT_PRICE + 1,
        max_value=_UNIV4_MAX_SQRT_PRICE - 1,
    )


def derive_ekubo_pool_id(
    *,
    token1: str,
    pool_config: bytes | str,
    token0: str = _ZERO_ADDRESS,
) -> str:
    """Derive canonical Ekubo Core `PoolId` = keccak256(abi.encode(token0, token1, poolConfig))."""
    token0_norm = normalize_address(token0)
    token1_norm = normalize_address(token1)
    if token1_norm == _ZERO_ADDRESS:
        raise ValueError("token1 must not be the zero address")
    if int(token0_norm, 16) >= int(token1_norm, 16):
        raise ValueError("Ekubo pool tokens must satisfy token0 < token1")
    cfg_bytes = (
        parse_pool_config(pool_config)
        if isinstance(pool_config, str)
        else parse_pool_config("0x" + pool_config.hex())
    )
    encoded = encode(
        ["address", "address", "bytes32"],
        [
            Web3.to_checksum_address(token0_norm),
            Web3.to_checksum_address(token1_norm),
            cfg_bytes,
        ],
    )
    return "0x" + keccak(encoded).hex()


def derive_univ4_pool_id(
    *,
    reth_address: str,
    fee: int,
    tick_spacing: int,
    currency0: str = _ZERO_ADDRESS,
) -> str:
    """Derive canonical v4-core `PoolId` = keccak256(abi.encode(c0, rETH, fee, tickSpacing, 0))."""
    c0_norm = normalize_address(currency0)
    reth_norm = normalize_address(reth_address)
    if reth_norm == _ZERO_ADDRESS:
        raise ValueError("reth_address must not be the zero address")
    if c0_norm != _ZERO_ADDRESS and int(c0_norm, 16) >= int(reth_norm, 16):
        raise ValueError("UniV4 PoolKey currencies must satisfy currency0 < currency1")
    _require_int(fee, "univ4_fee", min_value=0, max_value=_UNIV4_MAX_LP_FEE)
    _require_int(tick_spacing, "univ4_tick_spacing", min_value=1, max_value=_UNIV4_MAX_TICK_SPACING)
    encoded = encode(
        ["address", "address", "uint24", "int24", "address"],
        [
            Web3.to_checksum_address(c0_norm),
            Web3.to_checksum_address(reth_norm),
            fee,
            tick_spacing,
            _ZERO_ADDRESS,
        ],
    )
    return "0x" + keccak(encoded).hex()


def validate_replay_params(
    *,
    venue: str = _DEFAULT_VENUE,
    anvil_backend: str,
    hardfork: str = _DEFAULT_HARDFORK,
    fork_url: str,
    fork_block: int,
    minipools: tuple[str, ...],
    eth_swap_in_wei: int = _DEFAULT_ETH_SWAP_IN_WEI,
    sqrt_ratio_limit: str | int = _DEFAULT_SQRT_RATIO_LIMIT,
    pool_config: str = _DEFAULT_EKUBO_POOL_CONFIG,
    skip_ahead: int = 0,
    univ4_fee: int = _DEFAULT_UNIV4_FEE,
    univ4_tick_spacing: int = _DEFAULT_UNIV4_TICK_SPACING,
    univ4_amount_specified: int = _DEFAULT_UNIV4_AMOUNT_SPECIFIED,
    univ4_sqrt_price_limit_x96: str | int = _DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96,
    univ3_pool: str = UNIV3_100_POOL_ADDRESS,
    weth_address: str = WETH_ADDRESS,
    univ3_reth_out_wei: int = _DEFAULT_UNIV3_RETH_OUT_WEI,
    univ3_sqrt_price_limit_x96: str | int = _DEFAULT_UNIV3_SQRT_PRICE_LIMIT_X96,
    max_univ3_weth_in_wei: int = _DEFAULT_MAX_UNIV3_WETH_IN_WEI,
    wsteth_address: str = WSTETH_ADDRESS,
    twohop_ekubo_pool_config: str = _DEFAULT_TWOHOP_EKUBO_POOL_CONFIG,
    twohop_univ4_fee: int = _DEFAULT_TWOHOP_UNIV4_FEE,
    twohop_univ4_tick_spacing: int = _DEFAULT_TWOHOP_UNIV4_TICK_SPACING,
    twohop_reth_out_wei: int = _DEFAULT_TWOHOP_RETH_OUT_WEI,
    twohop_max_eth_owed_wei: int = _DEFAULT_TWOHOP_MAX_ETH_OWED_WEI,
    fund_reth_collateral_wei: int = 0,
    min_reth_out_wei: int,
    bribe_wei: int,
    min_net_eth_wei: int,
    competitor_gas: int,
    startup_timeout_s: int,
) -> dict[str, Any]:
    """Validate every CLI / replay parameter strictly BEFORE checking local binaries."""
    if venue not in _SUPPORTED_VENUES:
        raise ValueError(f"unsupported venue: {venue!r}; expected one of {_SUPPORTED_VENUES}")
    if anvil_backend not in ("local", "docker"):
        raise ValueError(
            f"unsupported anvil backend: {anvil_backend!r}; expected 'local' or 'docker'"
        )
    if hardfork not in _SUPPORTED_HARDFORKS:
        raise ValueError(
            f"unsupported hardfork: {hardfork!r}; expected one of {_SUPPORTED_HARDFORKS}"
        )
    safe_fork_url = validate_fork_url(fork_url)
    _require_int(fork_block, "fork_block", min_value=1)
    if len(minipools) > _MAX_MINIPOOLS:
        raise ValueError(f"minipools count {len(minipools)} exceeds maximum {_MAX_MINIPOOLS}")
    normalized_minipools: list[str] = []
    for mp in minipools:
        addr = normalize_address(mp)
        if addr == _ZERO_ADDRESS:
            raise ValueError("minipools list must not contain the zero address")
        normalized_minipools.append(addr)

    _require_int(fund_reth_collateral_wei, "fund_reth_collateral_wei", min_value=0)
    _require_int(min_reth_out_wei, "min_reth_out_wei", min_value=0)
    _require_int(bribe_wei, "bribe_wei", min_value=0)
    _require_int(min_net_eth_wei, "min_net_eth_wei", min_value=1)
    _require_int(competitor_gas, "competitor_gas", min_value=1)
    _require_int(startup_timeout_s, "startup_timeout_s", min_value=1)

    parsed_sqrt_limit = 0
    parsed_pool_config = b""
    parsed_univ4_sqrt_limit = 0
    parsed_univ3_pool = UNIV3_100_POOL_ADDRESS
    parsed_weth_address = WETH_ADDRESS
    parsed_univ3_sqrt_limit = 0
    parsed_wsteth_address = WSTETH_ADDRESS
    parsed_twohop_ekubo_pool_config = b""
    if venue in _DIRECT_EKUBO_VENUES:
        _require_int(eth_swap_in_wei, "eth_swap_in_wei", min_value=1, max_value=_MAX_INT128)
        parsed_sqrt_limit = parse_sqrt_ratio_limit(sqrt_ratio_limit)
        parsed_pool_config = parse_pool_config(pool_config)
        _require_int(skip_ahead, "skip_ahead", min_value=0, max_value=_MAX_UINT32)
    if venue in _DIRECT_UNIV4_VENUES:
        _require_int(univ4_fee, "univ4_fee", min_value=0, max_value=_UNIV4_MAX_LP_FEE)
        _require_int(
            univ4_tick_spacing,
            "univ4_tick_spacing",
            min_value=1,
            max_value=_UNIV4_MAX_TICK_SPACING,
        )
        if isinstance(univ4_amount_specified, bool) or not isinstance(univ4_amount_specified, int):
            raise ValueError("univ4_amount_specified must be a signed integer")
        if (
            univ4_amount_specified == 0
            or univ4_amount_specified <= _MIN_INT256
            or univ4_amount_specified > _MAX_INT256
        ):
            raise ValueError(
                "univ4_amount_specified must be a non-zero int256 strictly greater than int256.min"
            )
        parsed_univ4_sqrt_limit = parse_sqrt_price_limit_x96(univ4_sqrt_price_limit_x96)
    if venue in _UNIV3_VENUES:
        parsed_univ3_pool = normalize_address(univ3_pool)
        if parsed_univ3_pool == _ZERO_ADDRESS:
            raise ValueError("univ3_pool must not be the zero address")
        parsed_weth_address = normalize_address(weth_address)
        if parsed_weth_address == _ZERO_ADDRESS:
            raise ValueError("weth_address must not be the zero address")
        _require_int(
            univ3_reth_out_wei,
            "univ3_reth_out_wei",
            min_value=1,
            max_value=_MAX_UINT128,
        )
        parsed_univ3_sqrt_limit = parse_sqrt_price_limit_x96(
            univ3_sqrt_price_limit_x96,
            name="univ3_sqrt_price_limit_x96",
        )
        _require_int(
            max_univ3_weth_in_wei,
            "max_univ3_weth_in_wei",
            min_value=1,
            max_value=_MAX_UINT128,
        )
    if venue == "wsteth_two_hop":
        parsed_wsteth_address = normalize_address(wsteth_address)
        if parsed_wsteth_address == _ZERO_ADDRESS:
            raise ValueError("wsteth_address must not be the zero address")
        parsed_twohop_ekubo_pool_config = parse_pool_config(twohop_ekubo_pool_config)
        parsed_sqrt_limit = parse_sqrt_ratio_limit(sqrt_ratio_limit)
        _require_int(skip_ahead, "skip_ahead", min_value=0, max_value=_EKUBO_MAX_SKIP_AHEAD)
        _require_int(twohop_univ4_fee, "twohop_univ4_fee", min_value=0, max_value=_UNIV4_MAX_LP_FEE)
        _require_int(
            twohop_univ4_tick_spacing,
            "twohop_univ4_tick_spacing",
            min_value=1,
            max_value=_UNIV4_MAX_TICK_SPACING,
        )
        _require_int(
            twohop_reth_out_wei,
            "twohop_reth_out_wei",
            min_value=1,
            max_value=_MAX_INT128,
        )
        parsed_univ4_sqrt_limit = parse_sqrt_price_limit_x96(univ4_sqrt_price_limit_x96)
        _require_int(
            twohop_max_eth_owed_wei,
            "twohop_max_eth_owed_wei",
            min_value=1,
            max_value=_MAX_UINT128,
        )

    return {
        "venue": venue,
        "anvil_backend": anvil_backend,
        "hardfork": hardfork,
        "fork_url": safe_fork_url,
        "fork_block": fork_block,
        "minipools": tuple(normalized_minipools),
        "eth_swap_in_wei": eth_swap_in_wei,
        "sqrt_ratio_limit": parsed_sqrt_limit,
        "pool_config": parsed_pool_config,
        "skip_ahead": skip_ahead,
        "univ4_fee": univ4_fee,
        "univ4_tick_spacing": univ4_tick_spacing,
        "univ4_amount_specified": univ4_amount_specified,
        "univ4_sqrt_price_limit_x96": parsed_univ4_sqrt_limit,
        "univ3_pool": parsed_univ3_pool,
        "weth_address": parsed_weth_address,
        "univ3_reth_out_wei": univ3_reth_out_wei,
        "univ3_sqrt_price_limit_x96": parsed_univ3_sqrt_limit,
        "max_univ3_weth_in_wei": max_univ3_weth_in_wei,
        "wsteth_address": parsed_wsteth_address,
        "twohop_ekubo_pool_config": parsed_twohop_ekubo_pool_config,
        "twohop_univ4_fee": twohop_univ4_fee,
        "twohop_univ4_tick_spacing": twohop_univ4_tick_spacing,
        "twohop_reth_out_wei": twohop_reth_out_wei,
        "twohop_max_eth_owed_wei": twohop_max_eth_owed_wei,
        "fund_reth_collateral_wei": fund_reth_collateral_wei,
        "min_reth_out_wei": min_reth_out_wei,
        "bribe_wei": bribe_wei,
        "min_net_eth_wei": min_net_eth_wei,
        "competitor_gas": competitor_gas,
        "startup_timeout_s": startup_timeout_s,
    }


def resolve_anvil_backend(
    requested: str,
    *,
    which_fn: Callable[[str], str | None] | None = None,
) -> Literal["local", "docker"]:
    """Resolve `local|docker` backend against installed executables."""
    if requested not in ("local", "docker"):
        raise ValueError(f"unsupported anvil backend: {requested!r}; expected 'local' or 'docker'")
    lookup = shutil.which if which_fn is None else which_fn
    if requested == "local":
        if lookup("anvil") is None:
            raise RuntimeError("requested --anvil-backend local, but `anvil` is not on PATH")
        return "local"
    if lookup("docker") is None:
        raise RuntimeError("requested --anvil-backend docker, but `docker` is not on PATH")
    return "docker"


def build_anvil_command(
    *,
    backend: Literal["local", "docker"],
    port: int,
    fork_url: str,
    fork_block: int,
    hardfork: str = _DEFAULT_HARDFORK,
    docker_image: str = _DEFAULT_DOCKER_IMAGE,
    container_name: str | None = None,
) -> tuple[list[str], str | None]:
    """Construct loopback-bound Anvil mainnet-fork command for local or docker backend.

    Defaults to `osaka` (strict superset of Cancun EIP-1153/EIP-2930/EIP-3651 plus EIP-7939 `CLZ`,
    which real Ethereum mainnet Ekubo Core bytecode at block `26,676,074` executes).
    """
    _require_int(port, "port", min_value=1, max_value=65535)
    _require_int(fork_block, "fork_block", min_value=1)
    if hardfork not in _SUPPORTED_HARDFORKS:
        raise ValueError(
            f"unsupported hardfork: {hardfork!r}; expected one of {_SUPPORTED_HARDFORKS}"
        )
    safe_url = validate_fork_url(fork_url)
    if backend == "local":
        cmd = [
            "anvil",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--hardfork",
            hardfork,
            "--chain-id",
            str(_ETHEREUM_CHAIN_ID),
            "--fork-url",
            safe_url,
            "--fork-block-number",
            str(fork_block),
            "--silent",
        ]
        return cmd, None
    name = container_name or f"oasis-atomic-reth-fork-{uuid.uuid4().hex[:12]}"
    cmd = commands.docker_anvil(
        name=name,
        image=docker_image,
        port=port,
        chain_id=_ETHEREUM_CHAIN_ID,
        hardfork=hardfork,
        fork_url=safe_url,
        block=fork_block,
    )
    return cmd, name


def load_atomic_executor_artifact(artifacts_dir: Path) -> tuple[list[dict[str, Any]], str]:
    """Load ABI and 0x-prefixed deployment bytecode for `OasisAtomicRethBurnExecutor`."""
    artifact_path = artifacts_dir / _EXECUTOR_ARTIFACT_REL
    if not artifact_path.is_file():
        raise FileNotFoundError(
            f"Foundry artifact missing at {artifact_path}; "
            "run `cd contracts && forge build` before replaying"
        )
    data = json.loads(artifact_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"malformed artifact root at {artifact_path}")
    abi = data.get("abi")
    bytecode_obj = data.get("bytecode")
    bytecode = bytecode_obj.get("object") if isinstance(bytecode_obj, dict) else None
    if not isinstance(abi, list) or not isinstance(bytecode, str) or not bytecode.startswith("0x"):
        raise ValueError(f"malformed artifact ABI or bytecode at {artifact_path}")
    fn_names = {item.get("name") for item in abi if item.get("type") == "function"}
    required_fns = {
        "executeAtomicBurnEkubo",
        "executeAtomicBurnUniV4",
        "executeAtomicBurnEkuboUniV4Split",
        "executeAtomicBurnUniV4UniV3Split",
        "executeAtomicBurnTriSplit",
        "executeAtomicBurnWstethTwoHop",
        "setApprovedUniV3Pool",
        "setApprovedEkuboTwoHopPool",
        "setApprovedUniV4Pool",
        "locked_6416899205",
        "unlockCallback",
        "uniswapV3SwapCallback",
    }
    missing_fns = sorted(required_fns - fn_names)
    if missing_fns:
        raise ValueError(f"artifact missing required functions {missing_fns}; rebuild contracts")
    return abi, bytecode


def filter_optimal_access_list(
    raw_access_list: list[dict[str, Any]],
    *,
    warm_addresses: set[str],
) -> list[dict[str, Any]]:
    """Strip already-warm EIP-2930 addresses unless their storageKeys break even (> 24 keys)."""
    warm_norm = {normalize_address(addr) for addr in warm_addresses}
    filtered: list[dict[str, Any]] = []
    for entry in raw_access_list:
        addr_norm = normalize_address(str(entry["address"]))
        keys = list(entry.get("storageKeys") or [])
        if addr_norm in warm_norm and len(keys) <= 24:
            continue
        filtered.append(
            {
                "address": Web3.to_checksum_address(addr_norm),
                "storageKeys": keys,
            }
        )
    return filtered


def extract_all_tokens_burned_events(
    logs: list[Any],
    *,
    expected_reth_address: str,
    expected_burner: str,
) -> list[dict[str, int]]:
    """Decode all matching Rocket Pool `TokensBurned(from, amount, ethAmount, time)` logs."""
    target_reth = normalize_address(expected_reth_address)
    target_burner = normalize_address(expected_burner)
    events: list[dict[str, int]] = []
    for entry in logs:
        addr = normalize_address(str(entry["address"]))
        topics = entry.get("topics") or []
        if addr != target_reth or len(topics) < 2:
            continue
        topic0 = topics[0]
        topic0_hex = topic0.lower() if isinstance(topic0, str) else ("0x" + bytes(topic0).hex())
        if topic0_hex != TOKENS_BURNED_TOPIC0:
            continue
        topic1 = topics[1]
        burner_bytes = (
            bytes.fromhex(topic1.removeprefix("0x")) if isinstance(topic1, str) else bytes(topic1)
        )
        if len(burner_bytes) != 32 or burner_bytes[:12] != b"\x00" * 12:
            raise ValueError("malformed indexed burner topic in TokensBurned log")
        burner = "0x" + burner_bytes[12:].hex()
        if burner != target_burner:
            continue
        raw_data = entry.get("data", b"")
        data_bytes = (
            bytes.fromhex(raw_data.removeprefix("0x"))
            if isinstance(raw_data, str)
            else bytes(raw_data)
        )
        if len(data_bytes) != 96:
            raise ValueError(f"unexpected TokensBurned data length: {len(data_bytes)}")
        reth_amount, eth_amount, burn_time = decode(["uint256", "uint256", "uint256"], data_bytes)
        events.append(
            {
                "reth_amount_wei": int(reth_amount),
                "eth_amount_wei": int(eth_amount),
                "burn_timestamp": int(burn_time),
            }
        )
    return events


def extract_tokens_burned_event(
    logs: list[Any],
    *,
    expected_reth_address: str,
    expected_burner: str,
) -> dict[str, int] | None:
    """Decode canonical Rocket Pool `TokensBurned(from, amount, ethAmount, time)` log if present."""
    events = extract_all_tokens_burned_events(
        logs,
        expected_reth_address=expected_reth_address,
        expected_burner=expected_burner,
    )
    if not events:
        return None
    if len(events) > 1:
        raise ValueError(f"expected at most 1 TokensBurned event, found {len(events)}")
    return events[0]


def extract_ekubo_swap_event(
    logs: list[Any],
    *,
    expected_ekubo_address: str,
    expected_sender: str,
    expected_pool_id: str | None = None,
) -> dict[str, Any] | None:
    """Decode Ekubo Core anonymous `log0` swap event (`topics == []`, `len(data) >= 84` bytes)."""
    target_ekubo = normalize_address(expected_ekubo_address)
    target_sender = normalize_address(expected_sender)
    target_pool_id = expected_pool_id.lower() if expected_pool_id is not None else None
    for entry in logs:
        addr = normalize_address(str(entry["address"]))
        topics = entry.get("topics") or []
        if addr != target_ekubo or len(topics) != 0:
            continue
        raw_data = entry.get("data", b"")
        data_bytes = (
            bytes.fromhex(raw_data.removeprefix("0x"))
            if isinstance(raw_data, str)
            else bytes(raw_data)
        )
        if len(data_bytes) < EKUBO_MIN_SWAP_LOG_BYTES:
            continue
        sender = "0x" + data_bytes[0:20].hex()
        if sender != target_sender:
            continue
        pool_id = "0x" + data_bytes[20:52].hex()
        if target_pool_id is not None and pool_id != target_pool_id:
            continue
        delta0 = int.from_bytes(data_bytes[52:68], "big", signed=True)
        delta1 = int.from_bytes(data_bytes[68:84], "big", signed=True)
        result: dict[str, Any] = {
            "sender": sender,
            "pool_id": pool_id,
            "delta0": delta0,
            "delta1": delta1,
            "data_bytes": len(data_bytes),
            "is_known_eth_reth_pool": pool_id == EKUBO_ETH_RETH_POOL_ID,
        }
        if target_pool_id is not None:
            result["pool_id_matches"] = True
            result["is_known_eth_wsteth_pool"] = pool_id == EKUBO_ETH_WSTETH_POOL_ID
        return result
    return None


def extract_erc20_transfer_event(
    logs: list[Any],
    *,
    expected_token_address: str,
    expected_from: str,
    expected_to: str,
) -> dict[str, Any] | None:
    """Decode canonical ERC-20 `Transfer(from, to, value)` matching exact token and endpoints."""
    target_token = normalize_address(expected_token_address)
    target_from = normalize_address(expected_from)
    target_to = normalize_address(expected_to)
    for entry in logs:
        addr = normalize_address(str(entry["address"]))
        topics = entry.get("topics") or []
        if addr != target_token or len(topics) != 3:
            continue
        topic0 = topics[0]
        topic0_hex = topic0.lower() if isinstance(topic0, str) else ("0x" + bytes(topic0).hex())
        if topic0_hex != ERC20_TRANSFER_TOPIC0:
            continue
        topic1 = topics[1]
        from_bytes = (
            bytes.fromhex(topic1.removeprefix("0x")) if isinstance(topic1, str) else bytes(topic1)
        )
        if len(from_bytes) != 32 or from_bytes[:12] != b"\x00" * 12:
            raise ValueError("malformed indexed from topic in ERC-20 Transfer log")
        from_addr = "0x" + from_bytes[12:].hex()
        topic2 = topics[2]
        to_bytes = (
            bytes.fromhex(topic2.removeprefix("0x")) if isinstance(topic2, str) else bytes(topic2)
        )
        if len(to_bytes) != 32 or to_bytes[:12] != b"\x00" * 12:
            raise ValueError("malformed indexed to topic in ERC-20 Transfer log")
        to_addr = "0x" + to_bytes[12:].hex()
        if from_addr != target_from or to_addr != target_to:
            continue
        raw_data = entry.get("data", b"")
        data_bytes = (
            bytes.fromhex(raw_data.removeprefix("0x"))
            if isinstance(raw_data, str)
            else bytes(raw_data)
        )
        if len(data_bytes) != 32:
            raise ValueError(f"unexpected ERC-20 Transfer data length: {len(data_bytes)}")
        (amount_wei,) = decode(["uint256"], data_bytes)
        return {
            "token": target_token,
            "from": from_addr,
            "to": to_addr,
            "amount_wei": int(amount_wei),
        }
    return None


def _check_signed_abi_word(word: bytes, *, byte_width: int, name: str) -> None:
    """Verify canonical two's-complement sign extension in a 32-byte ABI word."""
    pad_len = 32 - byte_width
    sign_bit = word[pad_len] & 0x80
    expected_pad = (b"\xff" if sign_bit else b"\x00") * pad_len
    if word[:pad_len] != expected_pad:
        raise ValueError(f"non-canonical signed ABI padding in {name}")


def _check_unsigned_abi_word(word: bytes, *, byte_width: int, name: str) -> None:
    """Verify canonical zero padding in a 32-byte unsigned ABI word."""
    pad_len = 32 - byte_width
    if word[:pad_len] != b"\x00" * pad_len:
        raise ValueError(f"non-canonical unsigned ABI padding in {name}")


def extract_univ4_swap_event(
    logs: list[Any],
    *,
    expected_pool_manager_address: str,
    expected_pool_id: str,
    expected_sender: str,
) -> dict[str, Any] | None:
    """Decode canonical Uniswap v4 `PoolManager.Swap` log with strict topic and word validation."""
    target_mgr = normalize_address(expected_pool_manager_address)
    target_pool_id = expected_pool_id.lower()
    target_sender = normalize_address(expected_sender)
    for entry in logs:
        addr = normalize_address(str(entry["address"]))
        topics = entry.get("topics") or []
        if addr != target_mgr or len(topics) != 3:
            continue
        topic0 = topics[0]
        topic0_hex = topic0.lower() if isinstance(topic0, str) else ("0x" + bytes(topic0).hex())
        if topic0_hex != UNIV4_SWAP_TOPIC0:
            continue
        topic1 = topics[1]
        pool_id_bytes = (
            bytes.fromhex(topic1.removeprefix("0x")) if isinstance(topic1, str) else bytes(topic1)
        )
        if len(pool_id_bytes) != 32:
            raise ValueError("malformed indexed poolId topic in UniV4 Swap log")
        pool_id = "0x" + pool_id_bytes.hex()
        if pool_id != target_pool_id:
            continue
        topic2 = topics[2]
        sender_bytes = (
            bytes.fromhex(topic2.removeprefix("0x")) if isinstance(topic2, str) else bytes(topic2)
        )
        if len(sender_bytes) != 32 or sender_bytes[:12] != b"\x00" * 12:
            raise ValueError("malformed indexed sender topic in UniV4 Swap log")
        sender = "0x" + sender_bytes[12:].hex()
        if sender != target_sender:
            continue
        raw_data = entry.get("data", b"")
        data_bytes = (
            bytes.fromhex(raw_data.removeprefix("0x"))
            if isinstance(raw_data, str)
            else bytes(raw_data)
        )
        if len(data_bytes) != 192:
            raise ValueError(f"unexpected UniV4 Swap data length: {len(data_bytes)}")

        _check_signed_abi_word(data_bytes[0:32], byte_width=16, name="amount0")
        _check_signed_abi_word(data_bytes[32:64], byte_width=16, name="amount1")
        _check_unsigned_abi_word(data_bytes[64:96], byte_width=20, name="sqrtPriceX96")
        _check_unsigned_abi_word(data_bytes[96:128], byte_width=16, name="liquidity")
        _check_signed_abi_word(data_bytes[128:160], byte_width=3, name="tick")
        _check_unsigned_abi_word(data_bytes[160:192], byte_width=3, name="fee")

        amount0, amount1, sqrt_price_x96, liquidity, tick, fee = decode(
            ["int128", "int128", "uint160", "uint128", "int24", "uint24"],
            data_bytes,
        )
        amount0_i = int(amount0)
        amount1_i = int(amount1)
        sqrt_price_i = int(sqrt_price_x96)
        liquidity_i = int(liquidity)
        tick_i = int(tick)
        fee_i = int(fee)
        if not (
            _MIN_INT128 <= amount0_i <= _MAX_INT128 and _MIN_INT128 <= amount1_i <= _MAX_INT128
        ):
            raise ValueError("UniV4 Swap deltas out of int128 bounds")
        if not (_UNIV4_MIN_SQRT_PRICE <= sqrt_price_i <= _UNIV4_MAX_SQRT_PRICE):
            raise ValueError(f"UniV4 Swap sqrtPriceX96 out of bounds: {sqrt_price_i}")
        if fee_i > _UNIV4_MAX_LP_FEE:
            raise ValueError(f"UniV4 Swap fee exceeds MAX_LP_FEE: {fee_i}")
        return {
            "pool_id": pool_id,
            "sender": sender,
            "amount0": amount0_i,
            "amount1": amount1_i,
            "sqrt_price_x96": sqrt_price_i,
            "liquidity": liquidity_i,
            "tick": tick_i,
            "fee": fee_i,
            "pool_id_matches": True,
        }
    return None


def extract_univ3_swap_event(
    logs: list[Any],
    *,
    expected_pool_address: str,
    expected_sender: str,
    expected_recipient: str | None = None,
) -> dict[str, Any] | None:
    """Decode canonical Uniswap v3 `Swap(sender, recipient, amount0, amount1, ...)` log."""
    target_pool = normalize_address(expected_pool_address)
    target_sender = normalize_address(expected_sender)
    target_recipient = (
        target_sender if expected_recipient is None else normalize_address(expected_recipient)
    )
    for entry in logs:
        addr = normalize_address(str(entry["address"]))
        topics = entry.get("topics") or []
        if addr != target_pool or len(topics) != 3:
            continue
        topic0 = topics[0]
        topic0_hex = topic0.lower() if isinstance(topic0, str) else ("0x" + bytes(topic0).hex())
        if topic0_hex != UNIV3_SWAP_TOPIC0:
            continue
        topic1 = topics[1]
        sender_bytes = (
            bytes.fromhex(topic1.removeprefix("0x")) if isinstance(topic1, str) else bytes(topic1)
        )
        if len(sender_bytes) != 32 or sender_bytes[:12] != b"\x00" * 12:
            raise ValueError("malformed indexed sender topic in UniV3 Swap log")
        sender = "0x" + sender_bytes[12:].hex()
        if sender != target_sender:
            continue
        topic2 = topics[2]
        recip_bytes = (
            bytes.fromhex(topic2.removeprefix("0x")) if isinstance(topic2, str) else bytes(topic2)
        )
        if len(recip_bytes) != 32 or recip_bytes[:12] != b"\x00" * 12:
            raise ValueError("malformed indexed recipient topic in UniV3 Swap log")
        recipient = "0x" + recip_bytes[12:].hex()
        if recipient != target_recipient:
            continue
        raw_data = entry.get("data", b"")
        data_bytes = (
            bytes.fromhex(raw_data.removeprefix("0x"))
            if isinstance(raw_data, str)
            else bytes(raw_data)
        )
        if len(data_bytes) != 160:
            raise ValueError(f"unexpected UniV3 Swap data length: {len(data_bytes)}")

        _check_unsigned_abi_word(data_bytes[64:96], byte_width=20, name="sqrtPriceX96")
        _check_unsigned_abi_word(data_bytes[96:128], byte_width=16, name="liquidity")
        _check_signed_abi_word(data_bytes[128:160], byte_width=3, name="tick")

        amount0, amount1, sqrt_price_x96, liquidity, tick = decode(
            ["int256", "int256", "uint160", "uint128", "int24"],
            data_bytes,
        )
        sqrt_price_i = int(sqrt_price_x96)
        if not (_UNIV4_MIN_SQRT_PRICE <= sqrt_price_i <= _UNIV4_MAX_SQRT_PRICE):
            raise ValueError(f"UniV3 Swap sqrtPriceX96 out of bounds: {sqrt_price_i}")
        return {
            "pool": target_pool,
            "sender": sender,
            "recipient": recipient,
            "amount0": int(amount0),
            "amount1": int(amount1),
            "sqrt_price_x96": sqrt_price_i,
            "liquidity": int(liquidity),
            "tick": int(tick),
        }
    return None


def compute_atomic_execution_accounting(
    *,
    venue: VenueName = _DEFAULT_VENUE,
    tx_hash: str,
    status: int,
    gas_used: int,
    effective_gas_price_wei: int,
    block_base_fee_wei: int,
    competitor_gas: int,
    bribe_wei: int,
    executor_reth_before_wei: int,
    executor_reth_after_wei: int,
    executor_eth_before_wei: int,
    executor_eth_after_wei: int,
    operator_eth_before_wei: int,
    operator_eth_after_wei: int,
    coinbase_eth_before_wei: int,
    coinbase_eth_after_wei: int,
    tokens_burned_event: dict[str, int] | None,
    tokens_burned_event_count: int | None = None,
    ekubo_swap_event: dict[str, Any] | None = None,
    univ4_swap_event: dict[str, Any] | None = None,
    univ3_swap_event: dict[str, Any] | None = None,
    wsteth_transfer_event: dict[str, Any] | None = None,
    executor_wsteth_before_wei: int = 0,
    executor_wsteth_after_wei: int = 0,
    access_list_entries: int = 0,
    access_list_storage_keys: int = 0,
) -> dict[str, Any]:
    """Compute strict integer accounting and zero-inventory invariants for atomic burn."""
    if venue not in _SUPPORTED_VENUES:
        raise ValueError(f"unsupported venue: {venue!r}")
    _require_int(status, "status", min_value=0)
    _require_int(gas_used, "gas_used", min_value=1)
    _require_int(effective_gas_price_wei, "effective_gas_price_wei", min_value=0)
    _require_int(block_base_fee_wei, "block_base_fee_wei", min_value=0)
    _require_int(competitor_gas, "competitor_gas", min_value=1)
    _require_int(bribe_wei, "bribe_wei", min_value=0)
    _require_int(executor_reth_before_wei, "executor_reth_before_wei", min_value=0)
    _require_int(executor_reth_after_wei, "executor_reth_after_wei", min_value=0)
    _require_int(executor_eth_before_wei, "executor_eth_before_wei", min_value=0)
    _require_int(executor_eth_after_wei, "executor_eth_after_wei", min_value=0)
    _require_int(executor_wsteth_before_wei, "executor_wsteth_before_wei", min_value=0)
    _require_int(executor_wsteth_after_wei, "executor_wsteth_after_wei", min_value=0)

    resolved_burn_count = (
        (1 if tokens_burned_event is not None else 0)
        if tokens_burned_event_count is None
        else _require_int(tokens_burned_event_count, "tokens_burned_event_count", min_value=0)
    )
    single_burn_verified = tokens_burned_event is not None and resolved_burn_count == 1

    eth_profit_wei = executor_eth_after_wei - executor_eth_before_wei
    gross_profit_wei = eth_profit_wei + bribe_wei

    tx_gas_fee_wei = gas_used * effective_gas_price_wei
    operator_residual_wei = (operator_eth_before_wei - operator_eth_after_wei) - tx_gas_fee_wei

    priority_tip_per_gas_wei = max(0, effective_gas_price_wei - block_base_fee_wei)
    expected_coinbase_delta_wei = bribe_wei + gas_used * priority_tip_per_gas_wei
    coinbase_delta_wei = coinbase_eth_after_wei - coinbase_eth_before_wei
    coinbase_residual_wei = coinbase_delta_wei - expected_coinbase_delta_wei

    reth_burned_wei = (
        tokens_burned_event["reth_amount_wei"]
        if single_burn_verified and tokens_burned_event
        else 0
    )
    eth_redeemed_wei = (
        tokens_burned_event["eth_amount_wei"] if single_burn_verified and tokens_burned_event else 0
    )

    ekubo_eth_owed_wei = 0
    ekubo_reth_swapped_wei = 0
    ekubo_wsteth_out_wei = 0
    ekubo_swap_valid = False
    if ekubo_swap_event is not None:
        delta0 = int(ekubo_swap_event["delta0"])
        delta1 = int(ekubo_swap_event["delta1"])
        pool_ok = bool(ekubo_swap_event.get("pool_id_matches", True))
        if delta0 > 0 and delta1 < 0 and pool_ok:
            ekubo_eth_owed_wei = delta0
            if venue == "wsteth_two_hop":
                ekubo_wsteth_out_wei = -delta1
            else:
                ekubo_reth_swapped_wei = -delta1
            ekubo_swap_valid = True

    univ4_eth_owed_wei = 0
    univ4_wsteth_in_wei = 0
    univ4_reth_swapped_wei = 0
    univ4_swap_valid = False
    if univ4_swap_event is not None and bool(univ4_swap_event.get("pool_id_matches")):
        amount0 = int(univ4_swap_event["amount0"])
        amount1 = int(univ4_swap_event["amount1"])
        if amount0 < 0 and amount1 > 0:
            if venue == "wsteth_two_hop":
                univ4_wsteth_in_wei = -amount0
            else:
                univ4_eth_owed_wei = -amount0
            univ4_reth_swapped_wei = amount1
            univ4_swap_valid = True

    univ3_weth_owed_wei = 0
    univ3_reth_swapped_wei = 0
    univ3_swap_valid = False
    if univ3_swap_event is not None:
        v3_amount0 = int(univ3_swap_event["amount0"])
        v3_amount1 = int(univ3_swap_event["amount1"])
        if v3_amount0 < 0 and v3_amount1 > 0:
            univ3_reth_swapped_wei = -v3_amount0
            univ3_weth_owed_wei = v3_amount1
            univ3_swap_valid = True

    wsteth_transfer_wei = 0
    wsteth_transfer_valid = False
    if wsteth_transfer_event is not None:
        amt = int(wsteth_transfer_event["amount_wei"])
        if amt > 0:
            wsteth_transfer_wei = amt
            wsteth_transfer_valid = True

    wsteth_conservation_verified = False
    eth_owed_wei = 0
    reth_swapped_wei = 0
    swap_deltas_valid = False
    if venue == "ekubo":
        if ekubo_swap_valid:
            eth_owed_wei = ekubo_eth_owed_wei
            reth_swapped_wei = ekubo_reth_swapped_wei
            swap_deltas_valid = True
        path_name = "executeAtomicBurnEkubo"
    elif venue == "univ4":
        if univ4_swap_valid:
            eth_owed_wei = univ4_eth_owed_wei
            reth_swapped_wei = univ4_reth_swapped_wei
            swap_deltas_valid = True
        path_name = "executeAtomicBurnUniV4"
    elif venue == "split_ekubo_univ4":
        if ekubo_swap_valid and univ4_swap_valid:
            eth_owed_wei = ekubo_eth_owed_wei + univ4_eth_owed_wei
            reth_swapped_wei = ekubo_reth_swapped_wei + univ4_reth_swapped_wei
            swap_deltas_valid = True
        path_name = "executeAtomicBurnEkuboUniV4Split"
    elif venue == "split_univ4_univ3":
        if univ4_swap_valid and univ3_swap_valid:
            eth_owed_wei = univ4_eth_owed_wei + univ3_weth_owed_wei
            reth_swapped_wei = univ4_reth_swapped_wei + univ3_reth_swapped_wei
            swap_deltas_valid = True
        path_name = "executeAtomicBurnUniV4UniV3Split"
    elif venue == "wsteth_two_hop":
        wsteth_conservation_verified = (
            ekubo_swap_valid
            and univ4_swap_valid
            and wsteth_transfer_valid
            and (ekubo_wsteth_out_wei == wsteth_transfer_wei == univ4_wsteth_in_wei)
        )
        if wsteth_conservation_verified:
            # Strict asset-unit isolation: eth_owed_wei is strictly ETH_wei from Ekubo leg 1.
            eth_owed_wei = ekubo_eth_owed_wei
            reth_swapped_wei = univ4_reth_swapped_wei
            swap_deltas_valid = True
        path_name = "executeAtomicBurnWstethTwoHop"
    else:
        if ekubo_swap_valid and univ4_swap_valid and univ3_swap_valid:
            eth_owed_wei = ekubo_eth_owed_wei + univ4_eth_owed_wei + univ3_weth_owed_wei
            reth_swapped_wei = (
                ekubo_reth_swapped_wei + univ4_reth_swapped_wei + univ3_reth_swapped_wei
            )
            swap_deltas_valid = True
        path_name = "executeAtomicBurnTriSplit"

    log_eth_residual_wei = 0
    log_reth_residual_wei = 0
    if single_burn_verified and swap_deltas_valid:
        log_eth_residual_wei = (eth_redeemed_wei - eth_owed_wei - bribe_wei) - eth_profit_wei
        log_reth_residual_wei = reth_burned_wei - reth_swapped_wei

    native_residual_wei = (
        abs(operator_residual_wei) + abs(coinbase_residual_wei) + abs(log_eth_residual_wei)
    )
    zero_inventory_start = (
        executor_eth_before_wei == 0
        and executor_reth_before_wei == 0
        and (venue != "wsteth_two_hop" or executor_wsteth_before_wei == 0)
    )
    zero_reth_residual = executor_reth_after_wei == 0
    zero_wsteth_residual = executor_wsteth_after_wei == 0
    zero_wei_residual = (
        status == 1
        and native_residual_wei == 0
        and log_reth_residual_wei == 0
        and zero_reth_residual
        and (venue != "wsteth_two_hop" or (zero_wsteth_residual and wsteth_conservation_verified))
        and single_burn_verified
        and swap_deltas_valid
    )

    result: dict[str, Any] = {
        "venue": venue,
        "path": path_name,
        "tx_hash": tx_hash.lower(),
        "status": status,
        "gas_used": gas_used,
        "competitor_gas": competitor_gas,
        "delta_vs_competitor_gas": gas_used - competitor_gas,
        "effective_gas_price_wei": str(effective_gas_price_wei),
        "block_base_fee_wei": str(block_base_fee_wei),
        "tx_gas_fee_wei": str(tx_gas_fee_wei),
        "eth_owed_wei": str(eth_owed_wei),
        "reth_swapped_wei": str(reth_swapped_wei),
        "reth_burned_wei": str(reth_burned_wei),
        "eth_redeemed_wei": str(eth_redeemed_wei),
        "gross_profit_wei": str(gross_profit_wei),
        "bribe_paid_wei": str(bribe_wei),
        "eth_profit_wei": str(eth_profit_wei),
        "executor_reth_before_wei": str(executor_reth_before_wei),
        "executor_reth_after_wei": str(executor_reth_after_wei),
        "executor_eth_before_wei": str(executor_eth_before_wei),
        "executor_eth_after_wei": str(executor_eth_after_wei),
        "coinbase_delta_wei": str(coinbase_delta_wei),
        "operator_residual_wei": str(operator_residual_wei),
        "coinbase_residual_wei": str(coinbase_residual_wei),
        "log_eth_residual_wei": str(log_eth_residual_wei),
        "log_reth_residual_wei": str(log_reth_residual_wei),
        "native_residual_wei": str(native_residual_wei),
        "zero_inventory_start": zero_inventory_start,
        "zero_reth_residual": zero_reth_residual,
        "positive_net_eth_profit": eth_profit_wei > 0,
        "zero_wei_residual": zero_wei_residual,
        "tokens_burned_event_count": resolved_burn_count,
        "tokens_burned_event_verified": single_burn_verified,
        "swap_event_verified": swap_deltas_valid,
        "access_list_entries": access_list_entries,
        "access_list_storage_keys": access_list_storage_keys,
    }
    if venue in _EKUBO_VENUES:
        result["ekubo_swap_event_verified"] = ekubo_swap_valid
        result["ekubo_pool_id"] = (
            ekubo_swap_event["pool_id"] if ekubo_swap_event is not None else None
        )
    if venue in _UNIV4_VENUES:
        result["univ4_swap_event_verified"] = univ4_swap_valid
        result["univ4_pool_id"] = (
            univ4_swap_event["pool_id"] if univ4_swap_event is not None else None
        )
        result["univ4_post_sqrt_price_x96"] = (
            str(univ4_swap_event["sqrt_price_x96"]) if univ4_swap_event is not None else None
        )
        result["univ4_post_tick"] = (
            int(univ4_swap_event["tick"]) if univ4_swap_event is not None else None
        )
        result["univ4_swap_fee"] = (
            int(univ4_swap_event["fee"]) if univ4_swap_event is not None else None
        )
    if venue in _MULTI_LEG_VENUES:
        if venue in _EKUBO_VENUES:
            result["ekubo_eth_owed_wei"] = str(ekubo_eth_owed_wei)
            result["ekubo_reth_swapped_wei"] = str(ekubo_reth_swapped_wei)
        result["univ4_eth_owed_wei"] = str(univ4_eth_owed_wei)
        result["univ4_reth_swapped_wei"] = str(univ4_reth_swapped_wei)
        result["single_burn_verified"] = single_burn_verified
    if venue in _UNIV3_VENUES:
        result["univ3_swap_event_verified"] = univ3_swap_valid
        result["univ3_pool"] = univ3_swap_event["pool"] if univ3_swap_event is not None else None
        result["univ3_weth_owed_wei"] = str(univ3_weth_owed_wei)
        result["univ3_reth_swapped_wei"] = str(univ3_reth_swapped_wei)
        result["univ3_post_sqrt_price_x96"] = (
            str(univ3_swap_event["sqrt_price_x96"]) if univ3_swap_event is not None else None
        )
        result["univ3_post_tick"] = (
            int(univ3_swap_event["tick"]) if univ3_swap_event is not None else None
        )
    if venue == "split_univ4_univ3":
        result["dual_venue_swap_events_verified"] = univ4_swap_valid and univ3_swap_valid
    if venue == "tri_split_ekubo_univ4_univ3":
        result["tri_venue_swap_events_verified"] = (
            ekubo_swap_valid and univ4_swap_valid and univ3_swap_valid
        )
    if venue == "wsteth_two_hop":
        result["single_burn_verified"] = single_burn_verified
        result["wsteth_amount_unit"] = WSTETH_AMOUNT_UNIT
        result["ekubo_eth_owed_wei"] = str(ekubo_eth_owed_wei)
        result["ekubo_wsteth_out_wei"] = str(ekubo_wsteth_out_wei)
        result["univ4_wsteth_in_wei"] = str(univ4_wsteth_in_wei)
        result["univ4_reth_swapped_wei"] = str(univ4_reth_swapped_wei)
        result["wsteth_transfer_event_verified"] = wsteth_transfer_valid
        result["wsteth_transfer_from"] = (
            wsteth_transfer_event["from"] if wsteth_transfer_event is not None else None
        )
        result["wsteth_transfer_to"] = (
            wsteth_transfer_event["to"] if wsteth_transfer_event is not None else None
        )
        result["wsteth_transfer_wei"] = str(wsteth_transfer_wei)
        result["wsteth_conservation_verified"] = wsteth_conservation_verified
        result["executor_wsteth_before_wei"] = str(executor_wsteth_before_wei)
        result["executor_wsteth_after_wei"] = str(executor_wsteth_after_wei)
        result["zero_wsteth_residual"] = zero_wsteth_residual
    return result


def assemble_atomic_replay_report(
    *,
    venue: VenueName = _DEFAULT_VENUE,
    anvil_backend: Literal["local", "docker"],
    hardfork: str = _DEFAULT_HARDFORK,
    fork_url: str,
    fork_block_number: int,
    fork_block_hash: str,
    fork_block_timestamp: int,
    fork_base_fee_wei: int,
    ekubo_core_address: str,
    ekubo_code_sha256: str,
    reth_address: str,
    reth_code_sha256: str,
    univ4_pool_manager_address: str,
    univ4_code_sha256: str = "",
    univ3_pool_address: str = UNIV3_100_POOL_ADDRESS,
    univ3_pool_code_sha256: str = "",
    weth_address: str = WETH_ADDRESS,
    weth_code_sha256: str = "",
    wsteth_address: str = WSTETH_ADDRESS,
    wsteth_code_sha256: str = "",
    executor_address: str,
    minipools: tuple[str, ...],
    pool_config_hex: str = _DEFAULT_EKUBO_POOL_CONFIG,
    ekubo_pool_id: str | None = None,
    sqrt_ratio_limit: int = 0,
    eth_swap_in_wei: int = 0,
    skip_ahead: int = 0,
    univ4_fee: int = _DEFAULT_UNIV4_FEE,
    univ4_tick_spacing: int = _DEFAULT_UNIV4_TICK_SPACING,
    univ4_amount_specified: int = _DEFAULT_UNIV4_AMOUNT_SPECIFIED,
    univ4_sqrt_price_limit_x96: int = int(_DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96),
    univ4_pool_id: str | None = None,
    univ3_reth_out_wei: int = _DEFAULT_UNIV3_RETH_OUT_WEI,
    univ3_sqrt_price_limit_x96: int = int(_DEFAULT_UNIV3_SQRT_PRICE_LIMIT_X96),
    max_univ3_weth_in_wei: int = _DEFAULT_MAX_UNIV3_WETH_IN_WEI,
    twohop_reth_out_wei: int = _DEFAULT_TWOHOP_RETH_OUT_WEI,
    twohop_max_eth_owed_wei: int = _DEFAULT_TWOHOP_MAX_ETH_OWED_WEI,
    synthetic_backrun_collateral_wei: int = 0,
    min_reth_out_wei: int,
    bribe_wei: int,
    min_net_eth_wei: int,
    competitor_gas: int,
    execution: dict[str, Any],
    retrieved_at: str | None = None,
) -> dict[str, Any]:
    """Assemble deterministic `oasis.atomic-reth-burn-fork-replay.v1` report with SHA-256 hash."""
    if venue not in _SUPPORTED_VENUES:
        raise ValueError(f"unsupported venue: {venue!r}")
    _require_int(
        synthetic_backrun_collateral_wei,
        "synthetic_backrun_collateral_wei",
        min_value=0,
    )
    real_state_only = synthetic_backrun_collateral_wei == 0
    gas_used = int(execution["gas_used"])
    delta_vs_competitor_gas = int(execution["delta_vs_competitor_gas"])
    if venue == "ekubo":
        swap_ok = bool(execution.get("ekubo_swap_event_verified"))
    elif venue == "univ4":
        swap_ok = bool(execution.get("univ4_swap_event_verified"))
    elif venue == "split_ekubo_univ4":
        swap_ok = bool(
            execution.get("ekubo_swap_event_verified")
            and execution.get("univ4_swap_event_verified")
        )
    elif venue == "split_univ4_univ3":
        swap_ok = bool(
            execution.get("univ4_swap_event_verified")
            and execution.get("univ3_swap_event_verified")
        )
    elif venue == "wsteth_two_hop":
        swap_ok = bool(
            execution.get("ekubo_swap_event_verified")
            and execution.get("univ4_swap_event_verified")
            and execution.get("wsteth_transfer_event_verified")
            and execution.get("wsteth_conservation_verified")
            and execution.get("zero_wsteth_residual")
        )
    else:
        swap_ok = bool(execution.get("tri_venue_swap_events_verified"))
    invariants_ok = bool(
        execution["status"] == 1
        and execution["zero_inventory_start"]
        and execution["zero_reth_residual"]
        and execution["positive_net_eth_profit"]
        and execution["zero_wei_residual"]
        and execution["tokens_burned_event_verified"]
        and swap_ok
    )
    replay_inputs: dict[str, Any]
    if venue == "ekubo":
        replay_inputs = {
            "venue": "ekubo",
            "minipools": list(minipools),
            "minipool_count": len(minipools),
            "pool_config": pool_config_hex.lower(),
            "sqrt_ratio_limit": f"0x{sqrt_ratio_limit:024x}",
            "eth_swap_in_wei": str(eth_swap_in_wei),
            "skip_ahead": skip_ahead,
            "min_reth_out_wei": str(min_reth_out_wei),
            "bribe_wei": str(bribe_wei),
            "min_net_eth_wei": str(min_net_eth_wei),
            "competitor_gas": competitor_gas,
            "fund_reth_collateral_wei": str(synthetic_backrun_collateral_wei),
        }
    elif venue == "univ4":
        replay_inputs = {
            "venue": "univ4",
            "minipools": list(minipools),
            "minipool_count": len(minipools),
            "univ4_fee": univ4_fee,
            "univ4_tick_spacing": univ4_tick_spacing,
            "univ4_amount_specified": str(univ4_amount_specified),
            "univ4_sqrt_price_limit_x96": str(univ4_sqrt_price_limit_x96),
            "univ4_pool_id": univ4_pool_id.lower() if univ4_pool_id is not None else None,
            "min_reth_out_wei": str(min_reth_out_wei),
            "bribe_wei": str(bribe_wei),
            "min_net_eth_wei": str(min_net_eth_wei),
            "competitor_gas": competitor_gas,
            "fund_reth_collateral_wei": str(synthetic_backrun_collateral_wei),
        }
    elif venue == "split_ekubo_univ4":
        replay_inputs = {
            "venue": "split_ekubo_univ4",
            "minipools": list(minipools),
            "minipool_count": len(minipools),
            "pool_config": pool_config_hex.lower(),
            "sqrt_ratio_limit": f"0x{sqrt_ratio_limit:024x}",
            "eth_swap_in_wei": str(eth_swap_in_wei),
            "skip_ahead": skip_ahead,
            "univ4_fee": univ4_fee,
            "univ4_tick_spacing": univ4_tick_spacing,
            "univ4_amount_specified": str(univ4_amount_specified),
            "univ4_sqrt_price_limit_x96": str(univ4_sqrt_price_limit_x96),
            "univ4_pool_id": univ4_pool_id.lower() if univ4_pool_id is not None else None,
            "min_reth_out_wei": str(min_reth_out_wei),
            "bribe_wei": str(bribe_wei),
            "min_net_eth_wei": str(min_net_eth_wei),
            "competitor_gas": competitor_gas,
            "fund_reth_collateral_wei": str(synthetic_backrun_collateral_wei),
        }
    elif venue == "split_univ4_univ3":
        replay_inputs = {
            "venue": "split_univ4_univ3",
            "minipools": list(minipools),
            "minipool_count": len(minipools),
            "univ4_fee": univ4_fee,
            "univ4_tick_spacing": univ4_tick_spacing,
            "univ4_amount_specified": str(univ4_amount_specified),
            "univ4_sqrt_price_limit_x96": str(univ4_sqrt_price_limit_x96),
            "univ4_pool_id": univ4_pool_id.lower() if univ4_pool_id is not None else None,
            "univ3_pool": normalize_address(univ3_pool_address),
            "weth_address": normalize_address(weth_address),
            "univ3_reth_out_wei": str(univ3_reth_out_wei),
            "univ3_sqrt_price_limit_x96": str(univ3_sqrt_price_limit_x96),
            "max_univ3_weth_in_wei": str(max_univ3_weth_in_wei),
            "min_reth_out_wei": str(min_reth_out_wei),
            "bribe_wei": str(bribe_wei),
            "min_net_eth_wei": str(min_net_eth_wei),
            "competitor_gas": competitor_gas,
            "fund_reth_collateral_wei": str(synthetic_backrun_collateral_wei),
        }
    elif venue == "wsteth_two_hop":
        replay_inputs = {
            "venue": "wsteth_two_hop",
            "minipools": list(minipools),
            "minipool_count": len(minipools),
            "wsteth_address": normalize_address(wsteth_address),
            "ekubo_pool_config": pool_config_hex.lower(),
            "ekubo_pool_id": ekubo_pool_id.lower() if ekubo_pool_id is not None else None,
            "sqrt_ratio_limit": f"0x{sqrt_ratio_limit:024x}",
            "skip_ahead": skip_ahead,
            "univ4_fee": univ4_fee,
            "univ4_tick_spacing": univ4_tick_spacing,
            "univ4_pool_id": univ4_pool_id.lower() if univ4_pool_id is not None else None,
            "twohop_reth_out_wei": str(twohop_reth_out_wei),
            "univ4_sqrt_price_limit_x96": str(univ4_sqrt_price_limit_x96),
            "twohop_max_eth_owed_wei": str(twohop_max_eth_owed_wei),
            "min_reth_out_wei": str(min_reth_out_wei),
            "bribe_wei": str(bribe_wei),
            "min_net_eth_wei": str(min_net_eth_wei),
            "competitor_gas": competitor_gas,
            "fund_reth_collateral_wei": str(synthetic_backrun_collateral_wei),
        }
    else:
        replay_inputs = {
            "venue": "tri_split_ekubo_univ4_univ3",
            "minipools": list(minipools),
            "minipool_count": len(minipools),
            "pool_config": pool_config_hex.lower(),
            "sqrt_ratio_limit": f"0x{sqrt_ratio_limit:024x}",
            "eth_swap_in_wei": str(eth_swap_in_wei),
            "skip_ahead": skip_ahead,
            "univ4_fee": univ4_fee,
            "univ4_tick_spacing": univ4_tick_spacing,
            "univ4_amount_specified": str(univ4_amount_specified),
            "univ4_sqrt_price_limit_x96": str(univ4_sqrt_price_limit_x96),
            "univ4_pool_id": univ4_pool_id.lower() if univ4_pool_id is not None else None,
            "univ3_pool": normalize_address(univ3_pool_address),
            "weth_address": normalize_address(weth_address),
            "univ3_reth_out_wei": str(univ3_reth_out_wei),
            "univ3_sqrt_price_limit_x96": str(univ3_sqrt_price_limit_x96),
            "max_univ3_weth_in_wei": str(max_univ3_weth_in_wei),
            "min_reth_out_wei": str(min_reth_out_wei),
            "bribe_wei": str(bribe_wei),
            "min_net_eth_wei": str(min_net_eth_wei),
            "competitor_gas": competitor_gas,
            "fund_reth_collateral_wei": str(synthetic_backrun_collateral_wei),
        }

    fork_provenance: dict[str, Any] = {
        "fork_url": redact_url_for_log(fork_url),
        "fork_block_number": fork_block_number,
        "fork_block_hash": fork_block_hash.lower(),
        "fork_block_timestamp": fork_block_timestamp,
        "fork_base_fee_wei": str(fork_base_fee_wei),
        "real_state_only": real_state_only,
        "synthetic_backrun_collateral_wei": str(synthetic_backrun_collateral_wei),
        "ekubo_core_address": normalize_address(ekubo_core_address),
        "ekubo_code_sha256": ekubo_code_sha256,
        "reth_address": normalize_address(reth_address),
        "reth_code_sha256": reth_code_sha256,
        "univ4_pool_manager_address": normalize_address(univ4_pool_manager_address),
        "univ4_code_sha256": univ4_code_sha256,
        "executor_address": normalize_address(executor_address),
    }
    if venue in _UNIV3_VENUES:
        fork_provenance["univ3_pool_address"] = normalize_address(univ3_pool_address)
        fork_provenance["univ3_pool_code_sha256"] = univ3_pool_code_sha256
        fork_provenance["weth_address"] = normalize_address(weth_address)
        fork_provenance["weth_code_sha256"] = weth_code_sha256
    if venue == "wsteth_two_hop":
        fork_provenance["wsteth_address"] = normalize_address(wsteth_address)
        fork_provenance["wsteth_code_sha256"] = wsteth_code_sha256

    report: dict[str, Any] = {
        "schema": _SCHEMA,
        "venue": venue,
        "execution_eligible": False,
        "release_permitted": False,
        "real_state_only": real_state_only,
        "synthetic_backrun_collateral_wei": str(synthetic_backrun_collateral_wei),
        "retrieved_at": retrieved_at or datetime.now(UTC).isoformat(),
        "chain_id": _ETHEREUM_CHAIN_ID,
        "hardfork": hardfork,
        "anvil_backend": anvil_backend,
        "fork_provenance": fork_provenance,
        "replay_inputs": replay_inputs,
        "execution": execution,
        "comparison": {
            "competitor_gas": competitor_gas,
            "atomic_gas_used": gas_used,
            "delta_vs_competitor_gas": delta_vs_competitor_gas,
            "matches_or_beats_competitor": gas_used <= competitor_gas,
            "eth_profit_wei": execution["eth_profit_wei"],
            "bribe_paid_wei": execution["bribe_paid_wei"],
            "invariants_passed": invariants_ok,
        },
    }
    report["report_sha256"] = sha256_hex(canonical_json(report))
    return report


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _rpc_request(w3: Web3, method: str, params: list[Any]) -> Any:
    resp = w3.provider.make_request(RPCEndpoint(method), params)
    if isinstance(resp, dict) and resp.get("error") is not None:
        raise RuntimeError(f"Anvil JSON-RPC {method} failed: {resp['error']!r}")
    if not isinstance(resp, dict) or "result" not in resp:
        raise RuntimeError(f"malformed Anvil JSON-RPC response for {method}: {resp!r}")
    return resp["result"]


def _send_signed_tx(
    w3: Web3,
    account: Any,
    chain_id: int,
    tx_dict: dict[str, Any],
    *,
    access_list: list[dict[str, Any]] | None = None,
) -> TxReceipt:
    latest_block = w3.eth.get_block("latest")
    base_fee = int(latest_block.get("baseFeePerGas", 0))
    max_fee = max(base_fee * 2 + 1_000_000_000, 2_000_000_000)
    excluded = ("gas", "gasPrice", "maxFeePerGas", "maxPriorityFeePerGas", "accessList")
    tx: dict[str, Any] = {
        "type": 2,
        "chainId": chain_id,
        "nonce": w3.eth.get_transaction_count(account.address),
        "maxFeePerGas": max_fee,
        "maxPriorityFeePerGas": 0,
        "gas": tx_dict.get("gas", 5_000_000),
        **{k: v for k, v in tx_dict.items() if k not in excluded},
    }
    if access_list:
        tx["accessList"] = access_list
    signed = account.sign_transaction(tx)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    return w3.eth.wait_for_transaction_receipt(tx_hash, timeout=30)


def _deploy_atomic_executor(
    w3: Web3,
    owner: Any,
    abi: list[dict[str, Any]],
    bytecode: str,
    *,
    reth_address: str,
    ekubo_core_address: str,
    univ4_pool_manager_address: str,
    guardian_address: str,
    treasury_address: str,
    revenue_sink_address: str,
) -> Any:
    factory = w3.eth.contract(abi=abi, bytecode=bytecode)
    tx_data = factory.constructor(
        Web3.to_checksum_address(reth_address),
        Web3.to_checksum_address(ekubo_core_address),
        Web3.to_checksum_address(univ4_pool_manager_address),
        Web3.to_checksum_address(owner.address),
        Web3.to_checksum_address(guardian_address),
        Web3.to_checksum_address(treasury_address),
        Web3.to_checksum_address(revenue_sink_address),
    ).build_transaction(
        {
            "chainId": _ETHEREUM_CHAIN_ID,
            "nonce": w3.eth.get_transaction_count(owner.address),
            "gas": 5_000_000,
        }
    )
    receipt = _send_signed_tx(w3, owner, _ETHEREUM_CHAIN_ID, tx_data)
    if receipt["status"] != 1 or not receipt.get("contractAddress"):
        raise RuntimeError(f"OasisAtomicRethBurnExecutor deployment failed: {receipt['status']}")
    return w3.eth.contract(address=receipt["contractAddress"], abi=abi)


def _call_executor_fn(
    w3: Web3,
    account: Any,
    contract_fn: Any,
    *,
    gas: int = 2_000_000,
    access_list: list[dict[str, Any]] | None = None,
) -> TxReceipt:
    tx_data = contract_fn.build_transaction(
        {
            "chainId": _ETHEREUM_CHAIN_ID,
            "nonce": w3.eth.get_transaction_count(account.address),
            "gas": gas,
        }
    )
    receipt = _send_signed_tx(w3, account, _ETHEREUM_CHAIN_ID, tx_data, access_list=access_list)
    if receipt["status"] != 1:
        tx_hash_raw = receipt["transactionHash"]
        tx_hex = tx_hash_raw if isinstance(tx_hash_raw, str) else bytes(tx_hash_raw).hex()
        raise RuntimeError(f"executor transaction reverted: tx={tx_hex}")
    return receipt


def _build_optimal_access_list(
    w3: Web3,
    *,
    sender_cs: str,
    target_cs: str,
    contract_fn: Any,
    coinbase_cs: str,
) -> list[dict[str, Any]]:
    sender_addr = Web3.to_checksum_address(sender_cs)
    tx_preview = contract_fn.build_transaction(
        {
            "from": sender_addr,
            "chainId": _ETHEREUM_CHAIN_ID,
            "nonce": w3.eth.get_transaction_count(sender_addr),
            "gas": 2_000_000,
        }
    )
    res = _rpc_request(
        w3,
        "eth_createAccessList",
        [{"from": sender_cs, "to": target_cs, "data": tx_preview["data"]}],
    )
    raw_list = res.get("accessList") if isinstance(res, dict) else []
    if not isinstance(raw_list, list):
        return []
    return filter_optimal_access_list(
        raw_list,
        warm_addresses={sender_cs, target_cs, coinbase_cs},
    )


def _assert_loopback_w3_provider(w3: Web3) -> None:
    """Fail closed unless `w3` connects strictly to a local loopback Anvil RPC."""
    endpoint = str(getattr(w3.provider, "endpoint_uri", "") or "").strip()
    if not (endpoint.startswith("http://127.0.0.1:") or endpoint.startswith("http://localhost:")):
        raise ValueError(
            "synthetic collateral funding via anvil_setBalance is permitted ONLY on a local "
            "loopback Anvil RPC (127.0.0.1 / localhost)"
        )


def run_atomic_fork_replay_on_w3(
    w3: Web3,
    *,
    venue: VenueName = _DEFAULT_VENUE,
    anvil_backend: Literal["local", "docker"],
    hardfork: str = _DEFAULT_HARDFORK,
    fork_url: str,
    artifacts_dir: Path = _DEFAULT_ARTIFACTS_DIR,
    reth_address: str = ROCKET_TOKEN_RETH_ADDRESS,
    ekubo_core_address: str = EKUBO_CORE_ADDRESS,
    univ4_pool_manager_address: str = UNIV4_POOL_MANAGER_ADDRESS,
    minipools: tuple[str, ...] | None = None,
    pool_config: str = _DEFAULT_EKUBO_POOL_CONFIG,
    sqrt_ratio_limit: str | int = _DEFAULT_SQRT_RATIO_LIMIT,
    eth_swap_in_wei: int = _DEFAULT_ETH_SWAP_IN_WEI,
    skip_ahead: int = 0,
    univ4_fee: int = _DEFAULT_UNIV4_FEE,
    univ4_tick_spacing: int = _DEFAULT_UNIV4_TICK_SPACING,
    univ4_amount_specified: int = _DEFAULT_UNIV4_AMOUNT_SPECIFIED,
    univ4_sqrt_price_limit_x96: str | int = _DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96,
    univ3_pool: str = UNIV3_100_POOL_ADDRESS,
    weth_address: str = WETH_ADDRESS,
    univ3_reth_out_wei: int = _DEFAULT_UNIV3_RETH_OUT_WEI,
    univ3_sqrt_price_limit_x96: str | int = _DEFAULT_UNIV3_SQRT_PRICE_LIMIT_X96,
    max_univ3_weth_in_wei: int = _DEFAULT_MAX_UNIV3_WETH_IN_WEI,
    wsteth_address: str = WSTETH_ADDRESS,
    twohop_ekubo_pool_config: str = _DEFAULT_TWOHOP_EKUBO_POOL_CONFIG,
    twohop_univ4_fee: int = _DEFAULT_TWOHOP_UNIV4_FEE,
    twohop_univ4_tick_spacing: int = _DEFAULT_TWOHOP_UNIV4_TICK_SPACING,
    twohop_reth_out_wei: int = _DEFAULT_TWOHOP_RETH_OUT_WEI,
    twohop_max_eth_owed_wei: int = _DEFAULT_TWOHOP_MAX_ETH_OWED_WEI,
    fund_reth_collateral_wei: int = 0,
    min_reth_out_wei: int = 1,
    bribe_wei: int = _DEFAULT_BRIBE_WEI,
    min_net_eth_wei: int = 1,
    competitor_gas: int = _DEFAULT_COMPETITOR_GAS,
    use_access_list: bool = True,
) -> dict[str, Any]:
    """Run zero-inventory pure-atomic Ekubo, UniV4, split, tri-split, or two-hop replay."""
    resolved_minipools = (
        parse_minipools_arg(_DEFAULT_MINIPOOLS) if minipools is None else tuple(minipools)
    )
    validated = validate_replay_params(
        venue=venue,
        anvil_backend=anvil_backend,
        hardfork=hardfork,
        fork_url=fork_url,
        fork_block=1,
        minipools=resolved_minipools,
        eth_swap_in_wei=eth_swap_in_wei,
        sqrt_ratio_limit=sqrt_ratio_limit,
        pool_config=pool_config,
        skip_ahead=skip_ahead,
        univ4_fee=univ4_fee,
        univ4_tick_spacing=univ4_tick_spacing,
        univ4_amount_specified=univ4_amount_specified,
        univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
        univ3_pool=univ3_pool,
        weth_address=weth_address,
        univ3_reth_out_wei=univ3_reth_out_wei,
        univ3_sqrt_price_limit_x96=univ3_sqrt_price_limit_x96,
        max_univ3_weth_in_wei=max_univ3_weth_in_wei,
        wsteth_address=wsteth_address,
        twohop_ekubo_pool_config=twohop_ekubo_pool_config,
        twohop_univ4_fee=twohop_univ4_fee,
        twohop_univ4_tick_spacing=twohop_univ4_tick_spacing,
        twohop_reth_out_wei=twohop_reth_out_wei,
        twohop_max_eth_owed_wei=twohop_max_eth_owed_wei,
        fund_reth_collateral_wei=fund_reth_collateral_wei,
        min_reth_out_wei=min_reth_out_wei,
        bribe_wei=bribe_wei,
        min_net_eth_wei=min_net_eth_wei,
        competitor_gas=competitor_gas,
        startup_timeout_s=1,
    )
    resolved_venue: VenueName = validated["venue"]

    chain_id = int(w3.eth.chain_id)
    if chain_id != _ETHEREUM_CHAIN_ID:
        raise RuntimeError(f"expected Ethereum mainnet chain_id=1 on fork, got {chain_id}")

    fork_block = w3.eth.get_block("latest")
    fork_block_number = int(fork_block["number"])
    fork_block_hash_raw = fork_block["hash"]
    fork_block_hash = (
        fork_block_hash_raw
        if isinstance(fork_block_hash_raw, str)
        else ("0x" + bytes(fork_block_hash_raw).hex())
    )
    fork_block_timestamp = int(fork_block["timestamp"])
    fork_base_fee_wei = int(fork_block.get("baseFeePerGas", 0))

    reth_cs = Web3.to_checksum_address(normalize_address(reth_address))
    ekubo_cs = Web3.to_checksum_address(normalize_address(ekubo_core_address))
    univ4_cs = Web3.to_checksum_address(normalize_address(univ4_pool_manager_address))

    reth_code = bytes(w3.eth.get_code(reth_cs))
    if not reth_code:
        raise RuntimeError(f"rETH target {reth_cs} has empty runtime bytecode on fork")
    reth_code_sha256 = sha256_hex(reth_code)

    ekubo_code = bytes(w3.eth.get_code(ekubo_cs))
    if resolved_venue in _EKUBO_VENUES and not ekubo_code:
        raise RuntimeError(f"Ekubo Core target {ekubo_cs} has empty runtime bytecode on fork")
    ekubo_code_sha256 = sha256_hex(ekubo_code) if ekubo_code else ""

    univ4_code = bytes(w3.eth.get_code(univ4_cs))
    if resolved_venue in _UNIV4_VENUES and not univ4_code:
        raise RuntimeError(
            f"Uniswap v4 PoolManager target {univ4_cs} has empty runtime bytecode on fork"
        )
    univ4_code_sha256 = sha256_hex(univ4_code) if univ4_code else ""

    univ3_pool_cs = Web3.to_checksum_address(validated["univ3_pool"])
    weth_cs = Web3.to_checksum_address(validated["weth_address"])
    univ3_pool_code_sha256 = ""
    weth_code_sha256 = ""
    if resolved_venue in _UNIV3_VENUES:
        univ3_pool_code = bytes(w3.eth.get_code(univ3_pool_cs))
        if not univ3_pool_code:
            raise RuntimeError(
                f"Uniswap v3 pool target {univ3_pool_cs} has empty runtime bytecode on fork"
            )
        univ3_pool_code_sha256 = sha256_hex(univ3_pool_code)
        weth_code = bytes(w3.eth.get_code(weth_cs))
        if not weth_code:
            raise RuntimeError(f"WETH target {weth_cs} has empty runtime bytecode on fork")
        weth_code_sha256 = sha256_hex(weth_code)

    wsteth_cs = Web3.to_checksum_address(validated["wsteth_address"])
    wsteth_code_sha256 = ""
    if resolved_venue == "wsteth_two_hop":
        if int(normalize_address(wsteth_cs), 16) >= int(normalize_address(reth_cs), 16):
            raise ValueError("wsteth_address must be strictly less than reth_address for UniV4")
        wsteth_code = bytes(w3.eth.get_code(wsteth_cs))
        if not wsteth_code:
            raise RuntimeError(f"wstETH target {wsteth_cs} has empty runtime bytecode on fork")
        wsteth_code_sha256 = sha256_hex(wsteth_code)

    resolved_artifacts = (
        artifacts_dir if artifacts_dir.is_absolute() else _REPO_ROOT / artifacts_dir
    )
    exec_abi, exec_bin = load_atomic_executor_artifact(resolved_artifacts)

    owner = Account.create()
    operator = Account.create()
    guardian = Account.create()
    treasury = Account.create()
    revenue_sink = Account.create()
    coinbase_acct = Account.create()
    distinct = len(
        {
            normalize_address(a.address)
            for a in (owner, operator, guardian, treasury, revenue_sink, coinbase_acct)
        }
    )
    if distinct != 6:
        raise RuntimeError("ephemeral fork replay accounts must be strictly distinct")

    _rpc_request(w3, "anvil_setBalance", [owner.address, hex(100 * 10**18)])
    _rpc_request(w3, "anvil_setBalance", [operator.address, hex(100 * 10**18)])
    coinbase_cs = Web3.to_checksum_address(coinbase_acct.address)
    _rpc_request(w3, "anvil_setCoinbase", [coinbase_cs])
    _rpc_request(w3, "anvil_setBalance", [coinbase_cs, hex(10 * 10**18)])

    synthetic_collateral_wei = int(validated["fund_reth_collateral_wei"])
    if synthetic_collateral_wei > 0:
        _assert_loopback_w3_provider(w3)
        reth_eth_before = int(w3.eth.get_balance(reth_cs))
        target_reth_eth = reth_eth_before + synthetic_collateral_wei
        _rpc_request(w3, "anvil_setBalance", [reth_cs, hex(target_reth_eth)])
        if int(w3.eth.get_balance(reth_cs)) != target_reth_eth:
            raise RuntimeError("anvil_setBalance failed to seed synthetic rETH collateral")

    executor = _deploy_atomic_executor(
        w3,
        owner,
        exec_abi,
        exec_bin,
        reth_address=reth_cs,
        ekubo_core_address=ekubo_cs,
        univ4_pool_manager_address=univ4_cs,
        guardian_address=guardian.address,
        treasury_address=treasury.address,
        revenue_sink_address=revenue_sink.address,
    )
    _call_executor_fn(w3, owner, executor.functions.setOperator(operator.address, True))
    checksum_minipools = [Web3.to_checksum_address(mp) for mp in validated["minipools"]]
    for mp in checksum_minipools:
        _call_executor_fn(w3, owner, executor.functions.setApprovedMinipool(mp, True))
    if resolved_venue in _UNIV3_VENUES:
        _call_executor_fn(
            w3,
            owner,
            executor.functions.setApprovedUniV3Pool(univ3_pool_cs, weth_cs),
        )
    twohop_pool_key: tuple[str, str, int, int, str] | None = None
    if resolved_venue == "wsteth_two_hop":
        twohop_pool_key = (
            wsteth_cs,
            reth_cs,
            validated["twohop_univ4_fee"],
            validated["twohop_univ4_tick_spacing"],
            Web3.to_checksum_address(_ZERO_ADDRESS),
        )
        _call_executor_fn(
            w3,
            owner,
            executor.functions.setApprovedEkuboTwoHopPool(
                wsteth_cs,
                validated["twohop_ekubo_pool_config"],
                True,
            ),
        )
        _call_executor_fn(
            w3,
            owner,
            executor.functions.setApprovedUniV4Pool(twohop_pool_key, True),
        )

    default_max_bribe = int(executor.functions.maxBribeWei().call())
    if validated["bribe_wei"] > default_max_bribe:
        _call_executor_fn(w3, owner, executor.functions.setMaxBribeWei(validated["bribe_wei"]))

    reth_contract = w3.eth.contract(address=reth_cs, abi=_RETH_MINIMAL_ABI)
    wsteth_contract = (
        w3.eth.contract(address=wsteth_cs, abi=_RETH_MINIMAL_ABI)
        if resolved_venue == "wsteth_two_hop"
        else None
    )

    # ZERO-INVENTORY invariant: never seed ETH, rETH, or wstETH into `executor`.
    exec_eth_before = int(w3.eth.get_balance(executor.address))
    exec_reth_before = int(reth_contract.functions.balanceOf(executor.address).call())
    exec_wsteth_before = (
        int(wsteth_contract.functions.balanceOf(executor.address).call())
        if wsteth_contract is not None
        else 0
    )
    if exec_eth_before != 0 or exec_reth_before != 0 or exec_wsteth_before != 0:
        raise RuntimeError(
            f"atomic executor must start with 0 wei ETH, rETH, and wstETH; "
            f"got eth={exec_eth_before}, reth={exec_reth_before}, wsteth={exec_wsteth_before}"
        )

    latest_ts = int(w3.eth.get_block("latest")["timestamp"])
    deadline = latest_ts + 600
    expected_ekubo_pool_id: str | None = None
    expected_univ4_pool_id: str | None = None
    if resolved_venue == "ekubo":
        ekubo_params = (
            deadline,
            validated["pool_config"],
            validated["sqrt_ratio_limit"],
            validated["eth_swap_in_wei"],
            validated["skip_ahead"],
            validated["min_reth_out_wei"],
            validated["bribe_wei"],
            validated["min_net_eth_wei"],
            checksum_minipools,
        )
        contract_fn = executor.functions.executeAtomicBurnEkubo(ekubo_params)
    elif resolved_venue == "univ4":
        expected_univ4_pool_id = derive_univ4_pool_id(
            reth_address=reth_cs,
            fee=validated["univ4_fee"],
            tick_spacing=validated["univ4_tick_spacing"],
        )
        pool_key = (
            Web3.to_checksum_address(_ZERO_ADDRESS),
            reth_cs,
            validated["univ4_fee"],
            validated["univ4_tick_spacing"],
            Web3.to_checksum_address(_ZERO_ADDRESS),
        )
        univ4_params = (
            deadline,
            pool_key,
            validated["univ4_amount_specified"],
            validated["univ4_sqrt_price_limit_x96"],
            validated["min_reth_out_wei"],
            validated["bribe_wei"],
            validated["min_net_eth_wei"],
            checksum_minipools,
        )
        contract_fn = executor.functions.executeAtomicBurnUniV4(univ4_params)
    elif resolved_venue == "split_ekubo_univ4":
        expected_univ4_pool_id = derive_univ4_pool_id(
            reth_address=reth_cs,
            fee=validated["univ4_fee"],
            tick_spacing=validated["univ4_tick_spacing"],
        )
        pool_key = (
            Web3.to_checksum_address(_ZERO_ADDRESS),
            reth_cs,
            validated["univ4_fee"],
            validated["univ4_tick_spacing"],
            Web3.to_checksum_address(_ZERO_ADDRESS),
        )
        split_params = (
            deadline,
            validated["pool_config"],
            validated["sqrt_ratio_limit"],
            validated["eth_swap_in_wei"],
            validated["skip_ahead"],
            pool_key,
            validated["univ4_amount_specified"],
            validated["univ4_sqrt_price_limit_x96"],
            validated["min_reth_out_wei"],
            validated["bribe_wei"],
            validated["min_net_eth_wei"],
            checksum_minipools,
        )
        contract_fn = executor.functions.executeAtomicBurnEkuboUniV4Split(split_params)
    elif resolved_venue == "split_univ4_univ3":
        expected_univ4_pool_id = derive_univ4_pool_id(
            reth_address=reth_cs,
            fee=validated["univ4_fee"],
            tick_spacing=validated["univ4_tick_spacing"],
        )
        pool_key = (
            Web3.to_checksum_address(_ZERO_ADDRESS),
            reth_cs,
            validated["univ4_fee"],
            validated["univ4_tick_spacing"],
            Web3.to_checksum_address(_ZERO_ADDRESS),
        )
        v4v3_split_params = (
            deadline,
            pool_key,
            validated["univ4_amount_specified"],
            validated["univ4_sqrt_price_limit_x96"],
            univ3_pool_cs,
            validated["univ3_reth_out_wei"],
            validated["univ3_sqrt_price_limit_x96"],
            validated["max_univ3_weth_in_wei"],
            validated["min_reth_out_wei"],
            validated["bribe_wei"],
            validated["min_net_eth_wei"],
            checksum_minipools,
        )
        contract_fn = executor.functions.executeAtomicBurnUniV4UniV3Split(v4v3_split_params)
    elif resolved_venue == "wsteth_two_hop":
        if twohop_pool_key is None:
            raise ValueError("two-hop UniV4 PoolKey missing")
        expected_ekubo_pool_id = derive_ekubo_pool_id(
            token0=_ZERO_ADDRESS,
            token1=wsteth_cs,
            pool_config=validated["twohop_ekubo_pool_config"],
        )
        expected_univ4_pool_id = derive_univ4_pool_id(
            currency0=wsteth_cs,
            reth_address=reth_cs,
            fee=validated["twohop_univ4_fee"],
            tick_spacing=validated["twohop_univ4_tick_spacing"],
        )
        twohop_params = (
            deadline,
            validated["twohop_ekubo_pool_config"],
            validated["sqrt_ratio_limit"],
            validated["skip_ahead"],
            twohop_pool_key,
            validated["twohop_reth_out_wei"],
            validated["univ4_sqrt_price_limit_x96"],
            validated["twohop_max_eth_owed_wei"],
            validated["min_reth_out_wei"],
            validated["bribe_wei"],
            validated["min_net_eth_wei"],
            checksum_minipools,
        )
        contract_fn = executor.functions.executeAtomicBurnWstethTwoHop(twohop_params)
    else:
        expected_univ4_pool_id = derive_univ4_pool_id(
            reth_address=reth_cs,
            fee=validated["univ4_fee"],
            tick_spacing=validated["univ4_tick_spacing"],
        )
        pool_key = (
            Web3.to_checksum_address(_ZERO_ADDRESS),
            reth_cs,
            validated["univ4_fee"],
            validated["univ4_tick_spacing"],
            Web3.to_checksum_address(_ZERO_ADDRESS),
        )
        tri_split_params = (
            deadline,
            validated["pool_config"],
            validated["sqrt_ratio_limit"],
            validated["eth_swap_in_wei"],
            validated["skip_ahead"],
            pool_key,
            validated["univ4_amount_specified"],
            validated["univ4_sqrt_price_limit_x96"],
            univ3_pool_cs,
            validated["univ3_reth_out_wei"],
            validated["univ3_sqrt_price_limit_x96"],
            validated["max_univ3_weth_in_wei"],
            validated["min_reth_out_wei"],
            validated["bribe_wei"],
            validated["min_net_eth_wei"],
            checksum_minipools,
        )
        contract_fn = executor.functions.executeAtomicBurnTriSplit(tri_split_params)

    access_list: list[dict[str, Any]] = []
    if use_access_list:
        access_list = _build_optimal_access_list(
            w3,
            sender_cs=Web3.to_checksum_address(operator.address),
            target_cs=Web3.to_checksum_address(executor.address),
            contract_fn=contract_fn,
            coinbase_cs=coinbase_cs,
        )

    op_eth_before = int(w3.eth.get_balance(operator.address))
    cb_eth_before = int(w3.eth.get_balance(coinbase_cs))

    receipt = _call_executor_fn(
        w3,
        operator,
        contract_fn,
        access_list=access_list or None,
    )
    tx_block = w3.eth.get_block(receipt["blockNumber"])
    tx_base_fee = int(tx_block.get("baseFeePerGas", 0))

    exec_eth_after = int(w3.eth.get_balance(executor.address))
    exec_reth_after = int(reth_contract.functions.balanceOf(executor.address).call())
    exec_wsteth_after = (
        int(wsteth_contract.functions.balanceOf(executor.address).call())
        if wsteth_contract is not None
        else 0
    )
    op_eth_after = int(w3.eth.get_balance(operator.address))
    cb_eth_after = int(w3.eth.get_balance(coinbase_cs))

    logs = list(receipt["logs"])
    tokens_burned_events = extract_all_tokens_burned_events(
        logs,
        expected_reth_address=reth_cs,
        expected_burner=executor.address,
    )
    tokens_burned_evt = tokens_burned_events[0] if len(tokens_burned_events) == 1 else None
    ekubo_swap_evt: dict[str, Any] | None = None
    univ4_swap_evt: dict[str, Any] | None = None
    univ3_swap_evt: dict[str, Any] | None = None
    wsteth_transfer_evt: dict[str, Any] | None = None
    if resolved_venue in _EKUBO_VENUES:
        ekubo_swap_evt = extract_ekubo_swap_event(
            logs,
            expected_ekubo_address=ekubo_cs,
            expected_sender=executor.address,
            expected_pool_id=expected_ekubo_pool_id,
        )
    if resolved_venue in _UNIV4_VENUES:
        if expected_univ4_pool_id is None:
            raise ValueError("expected v4 pool identity missing")
        univ4_swap_evt = extract_univ4_swap_event(
            logs,
            expected_pool_manager_address=univ4_cs,
            expected_pool_id=expected_univ4_pool_id,
            expected_sender=executor.address,
        )
    if resolved_venue in _UNIV3_VENUES:
        univ3_swap_evt = extract_univ3_swap_event(
            logs,
            expected_pool_address=univ3_pool_cs,
            expected_sender=executor.address,
            expected_recipient=executor.address,
        )
    if resolved_venue == "wsteth_two_hop":
        wsteth_transfer_evt = extract_erc20_transfer_event(
            logs,
            expected_token_address=wsteth_cs,
            expected_from=ekubo_cs,
            expected_to=univ4_cs,
        )
    tx_hash_raw = receipt["transactionHash"]
    tx_hash_hex = tx_hash_raw if isinstance(tx_hash_raw, str) else ("0x" + bytes(tx_hash_raw).hex())

    execution = compute_atomic_execution_accounting(
        venue=resolved_venue,
        tx_hash=tx_hash_hex,
        status=int(receipt["status"]),
        gas_used=int(receipt["gasUsed"]),
        effective_gas_price_wei=int(receipt.get("effectiveGasPrice", 0)),
        block_base_fee_wei=tx_base_fee,
        competitor_gas=validated["competitor_gas"],
        bribe_wei=validated["bribe_wei"],
        executor_reth_before_wei=exec_reth_before,
        executor_reth_after_wei=exec_reth_after,
        executor_eth_before_wei=exec_eth_before,
        executor_eth_after_wei=exec_eth_after,
        operator_eth_before_wei=op_eth_before,
        operator_eth_after_wei=op_eth_after,
        coinbase_eth_before_wei=cb_eth_before,
        coinbase_eth_after_wei=cb_eth_after,
        tokens_burned_event=tokens_burned_evt,
        tokens_burned_event_count=len(tokens_burned_events),
        ekubo_swap_event=ekubo_swap_evt,
        univ4_swap_event=univ4_swap_evt,
        univ3_swap_event=univ3_swap_evt,
        wsteth_transfer_event=wsteth_transfer_evt,
        executor_wsteth_before_wei=exec_wsteth_before,
        executor_wsteth_after_wei=exec_wsteth_after,
        access_list_entries=len(access_list),
        access_list_storage_keys=sum(len(e["storageKeys"]) for e in access_list),
    )

    resolved_pool_config_hex = _DEFAULT_EKUBO_POOL_CONFIG
    if resolved_venue in _DIRECT_EKUBO_VENUES:
        resolved_pool_config_hex = "0x" + validated["pool_config"].hex()
    elif resolved_venue == "wsteth_two_hop":
        resolved_pool_config_hex = "0x" + validated["twohop_ekubo_pool_config"].hex()

    return assemble_atomic_replay_report(
        venue=resolved_venue,
        anvil_backend=anvil_backend,
        hardfork=validated["hardfork"],
        fork_url=validated["fork_url"],
        fork_block_number=fork_block_number,
        fork_block_hash=fork_block_hash,
        fork_block_timestamp=fork_block_timestamp,
        fork_base_fee_wei=fork_base_fee_wei,
        ekubo_core_address=ekubo_cs,
        ekubo_code_sha256=ekubo_code_sha256,
        reth_address=reth_cs,
        reth_code_sha256=reth_code_sha256,
        univ4_pool_manager_address=univ4_cs,
        univ4_code_sha256=univ4_code_sha256,
        univ3_pool_address=univ3_pool_cs,
        univ3_pool_code_sha256=univ3_pool_code_sha256,
        weth_address=weth_cs,
        weth_code_sha256=weth_code_sha256,
        wsteth_address=wsteth_cs,
        wsteth_code_sha256=wsteth_code_sha256,
        executor_address=executor.address,
        minipools=validated["minipools"],
        pool_config_hex=resolved_pool_config_hex,
        ekubo_pool_id=expected_ekubo_pool_id,
        sqrt_ratio_limit=validated["sqrt_ratio_limit"],
        eth_swap_in_wei=validated["eth_swap_in_wei"],
        skip_ahead=validated["skip_ahead"],
        univ4_fee=(
            validated["twohop_univ4_fee"]
            if resolved_venue == "wsteth_two_hop"
            else validated["univ4_fee"]
        ),
        univ4_tick_spacing=(
            validated["twohop_univ4_tick_spacing"]
            if resolved_venue == "wsteth_two_hop"
            else validated["univ4_tick_spacing"]
        ),
        univ4_amount_specified=validated["univ4_amount_specified"],
        univ4_sqrt_price_limit_x96=validated["univ4_sqrt_price_limit_x96"],
        univ4_pool_id=expected_univ4_pool_id,
        univ3_reth_out_wei=validated["univ3_reth_out_wei"],
        univ3_sqrt_price_limit_x96=validated["univ3_sqrt_price_limit_x96"],
        max_univ3_weth_in_wei=validated["max_univ3_weth_in_wei"],
        twohop_reth_out_wei=validated["twohop_reth_out_wei"],
        twohop_max_eth_owed_wei=validated["twohop_max_eth_owed_wei"],
        synthetic_backrun_collateral_wei=synthetic_collateral_wei,
        min_reth_out_wei=validated["min_reth_out_wei"],
        bribe_wei=validated["bribe_wei"],
        min_net_eth_wei=validated["min_net_eth_wei"],
        competitor_gas=validated["competitor_gas"],
        execution=execution,
    )


def run_atomic_fork_replay(
    *,
    out_path: Path,
    venue: str = _DEFAULT_VENUE,
    anvil_backend: str = "local",
    hardfork: str = _DEFAULT_HARDFORK,
    docker_image: str = _DEFAULT_DOCKER_IMAGE,
    fork_url: str = _DEFAULT_FORK_URL,
    fork_block: int = _DEFAULT_FORK_BLOCK,
    minipools: tuple[str, ...] | None = None,
    eth_swap_in_wei: int = _DEFAULT_ETH_SWAP_IN_WEI,
    sqrt_ratio_limit: str | int = _DEFAULT_SQRT_RATIO_LIMIT,
    pool_config: str = _DEFAULT_EKUBO_POOL_CONFIG,
    skip_ahead: int = 0,
    univ4_fee: int = _DEFAULT_UNIV4_FEE,
    univ4_tick_spacing: int = _DEFAULT_UNIV4_TICK_SPACING,
    univ4_amount_specified: int = _DEFAULT_UNIV4_AMOUNT_SPECIFIED,
    univ4_sqrt_price_limit_x96: str | int = _DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96,
    univ3_pool: str = UNIV3_100_POOL_ADDRESS,
    weth_address: str = WETH_ADDRESS,
    univ3_reth_out_wei: int = _DEFAULT_UNIV3_RETH_OUT_WEI,
    univ3_sqrt_price_limit_x96: str | int = _DEFAULT_UNIV3_SQRT_PRICE_LIMIT_X96,
    max_univ3_weth_in_wei: int = _DEFAULT_MAX_UNIV3_WETH_IN_WEI,
    wsteth_address: str = WSTETH_ADDRESS,
    twohop_ekubo_pool_config: str = _DEFAULT_TWOHOP_EKUBO_POOL_CONFIG,
    twohop_univ4_fee: int = _DEFAULT_TWOHOP_UNIV4_FEE,
    twohop_univ4_tick_spacing: int = _DEFAULT_TWOHOP_UNIV4_TICK_SPACING,
    twohop_reth_out_wei: int = _DEFAULT_TWOHOP_RETH_OUT_WEI,
    twohop_max_eth_owed_wei: int = _DEFAULT_TWOHOP_MAX_ETH_OWED_WEI,
    fund_reth_collateral_wei: int = 0,
    min_reth_out_wei: int = 1,
    bribe_wei: int = _DEFAULT_BRIBE_WEI,
    min_net_eth_wei: int = 1,
    competitor_gas: int = _DEFAULT_COMPETITOR_GAS,
    artifacts_dir: Path = _DEFAULT_ARTIFACTS_DIR,
    startup_timeout_s: int = _DEFAULT_STARTUP_TIMEOUT_S,
    use_access_list: bool = True,
) -> dict[str, Any]:
    """Validate parameters first, launch loopback Anvil fork, replay, and write JSON."""
    resolved_minipools = (
        parse_minipools_arg(_DEFAULT_MINIPOOLS) if minipools is None else tuple(minipools)
    )
    # CRITICAL: Validate ALL arguments BEFORE checking local `anvil` / `docker` binaries.
    validated = validate_replay_params(
        venue=venue,
        anvil_backend=anvil_backend,
        hardfork=hardfork,
        fork_url=fork_url,
        fork_block=fork_block,
        minipools=resolved_minipools,
        eth_swap_in_wei=eth_swap_in_wei,
        sqrt_ratio_limit=sqrt_ratio_limit,
        pool_config=pool_config,
        skip_ahead=skip_ahead,
        univ4_fee=univ4_fee,
        univ4_tick_spacing=univ4_tick_spacing,
        univ4_amount_specified=univ4_amount_specified,
        univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
        univ3_pool=univ3_pool,
        weth_address=weth_address,
        univ3_reth_out_wei=univ3_reth_out_wei,
        univ3_sqrt_price_limit_x96=univ3_sqrt_price_limit_x96,
        max_univ3_weth_in_wei=max_univ3_weth_in_wei,
        wsteth_address=wsteth_address,
        twohop_ekubo_pool_config=twohop_ekubo_pool_config,
        twohop_univ4_fee=twohop_univ4_fee,
        twohop_univ4_tick_spacing=twohop_univ4_tick_spacing,
        twohop_reth_out_wei=twohop_reth_out_wei,
        twohop_max_eth_owed_wei=twohop_max_eth_owed_wei,
        fund_reth_collateral_wei=fund_reth_collateral_wei,
        min_reth_out_wei=min_reth_out_wei,
        bribe_wei=bribe_wei,
        min_net_eth_wei=min_net_eth_wei,
        competitor_gas=competitor_gas,
        startup_timeout_s=startup_timeout_s,
    )
    backend = resolve_anvil_backend(validated["anvil_backend"])
    resolved_venue: VenueName = validated["venue"]

    port = _find_free_port()
    rpc_url = f"http://127.0.0.1:{port}"
    cmd, container_name = build_anvil_command(
        backend=backend,
        port=port,
        fork_url=validated["fork_url"],
        fork_block=validated["fork_block"],
        hardfork=validated["hardfork"],
        docker_image=docker_image,
    )
    proc = commands.Child(cmd)
    try:
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 15}))
        deadline = time.monotonic() + validated["startup_timeout_s"]
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"anvil exited early ({proc.returncode})")
            if w3.is_connected():
                break
            time.sleep(0.1)
        if not w3.is_connected():
            raise RuntimeError(
                f"timed out waiting {validated['startup_timeout_s']}s for Anvil fork RPC"
            )

        report = run_atomic_fork_replay_on_w3(
            w3,
            venue=resolved_venue,
            anvil_backend=backend,
            hardfork=validated["hardfork"],
            fork_url=validated["fork_url"],
            artifacts_dir=artifacts_dir,
            minipools=validated["minipools"],
            pool_config=("0x" + validated["pool_config"].hex())
            if resolved_venue in _DIRECT_EKUBO_VENUES
            else _DEFAULT_EKUBO_POOL_CONFIG,
            sqrt_ratio_limit=validated["sqrt_ratio_limit"]
            if resolved_venue in _EKUBO_VENUES
            else _DEFAULT_SQRT_RATIO_LIMIT,
            eth_swap_in_wei=validated["eth_swap_in_wei"],
            skip_ahead=validated["skip_ahead"],
            univ4_fee=validated["univ4_fee"],
            univ4_tick_spacing=validated["univ4_tick_spacing"],
            univ4_amount_specified=validated["univ4_amount_specified"],
            univ4_sqrt_price_limit_x96=validated["univ4_sqrt_price_limit_x96"]
            if resolved_venue in _UNIV4_VENUES
            else _DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96,
            univ3_pool=validated["univ3_pool"],
            weth_address=validated["weth_address"],
            univ3_reth_out_wei=validated["univ3_reth_out_wei"],
            univ3_sqrt_price_limit_x96=validated["univ3_sqrt_price_limit_x96"]
            if resolved_venue in _UNIV3_VENUES
            else _DEFAULT_UNIV3_SQRT_PRICE_LIMIT_X96,
            max_univ3_weth_in_wei=validated["max_univ3_weth_in_wei"],
            wsteth_address=validated["wsteth_address"],
            twohop_ekubo_pool_config=("0x" + validated["twohop_ekubo_pool_config"].hex())
            if resolved_venue == "wsteth_two_hop"
            else _DEFAULT_TWOHOP_EKUBO_POOL_CONFIG,
            twohop_univ4_fee=validated["twohop_univ4_fee"],
            twohop_univ4_tick_spacing=validated["twohop_univ4_tick_spacing"],
            twohop_reth_out_wei=validated["twohop_reth_out_wei"],
            twohop_max_eth_owed_wei=validated["twohop_max_eth_owed_wei"],
            fund_reth_collateral_wei=validated["fund_reth_collateral_wei"],
            min_reth_out_wei=validated["min_reth_out_wei"],
            bribe_wei=validated["bribe_wei"],
            min_net_eth_wei=validated["min_net_eth_wei"],
            competitor_gas=validated["competitor_gas"],
            use_access_list=use_access_list,
        )
    finally:
        commands.stop_anvil(proc, container_name)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(canonical_json(report))
    return report


def build_arg_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for the atomic Ekubo / UniV4 rETH burn fork replay harness."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--venue",
        choices=_SUPPORTED_VENUES,
        default=_DEFAULT_VENUE,
    )
    parser.add_argument(
        "--anvil-backend",
        choices=("local", "docker"),
        default="local",
    )
    parser.add_argument(
        "--hardfork",
        choices=_SUPPORTED_HARDFORKS,
        default=_DEFAULT_HARDFORK,
    )
    parser.add_argument("--docker-image", type=str, default=_DEFAULT_DOCKER_IMAGE)
    parser.add_argument("--fork-url", type=str, default=_DEFAULT_FORK_URL)
    parser.add_argument("--fork-block", type=int, default=_DEFAULT_FORK_BLOCK)
    parser.add_argument("--minipools", type=str, default=_DEFAULT_MINIPOOLS)
    parser.add_argument("--eth-swap-in-wei", type=int, default=_DEFAULT_ETH_SWAP_IN_WEI)
    parser.add_argument("--sqrt-ratio-limit", type=str, default=_DEFAULT_SQRT_RATIO_LIMIT)
    parser.add_argument("--pool-config", type=str, default=_DEFAULT_EKUBO_POOL_CONFIG)
    parser.add_argument("--skip-ahead", type=int, default=0)
    parser.add_argument("--univ4-fee", type=int, default=_DEFAULT_UNIV4_FEE)
    parser.add_argument("--univ4-tick-spacing", type=int, default=_DEFAULT_UNIV4_TICK_SPACING)
    parser.add_argument(
        "--univ4-amount-specified",
        type=int,
        default=_DEFAULT_UNIV4_AMOUNT_SPECIFIED,
    )
    parser.add_argument(
        "--univ4-sqrt-price-limit-x96",
        type=str,
        default=_DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96,
    )
    parser.add_argument("--univ3-pool", type=str, default=UNIV3_100_POOL_ADDRESS)
    parser.add_argument("--weth-address", type=str, default=WETH_ADDRESS)
    parser.add_argument(
        "--univ3-reth-out-wei",
        type=int,
        default=_DEFAULT_UNIV3_RETH_OUT_WEI,
    )
    parser.add_argument(
        "--univ3-sqrt-price-limit-x96",
        type=str,
        default=_DEFAULT_UNIV3_SQRT_PRICE_LIMIT_X96,
    )
    parser.add_argument(
        "--max-univ3-weth-in-wei",
        type=int,
        default=_DEFAULT_MAX_UNIV3_WETH_IN_WEI,
    )
    parser.add_argument("--wsteth-address", type=str, default=WSTETH_ADDRESS)
    parser.add_argument(
        "--twohop-ekubo-pool-config",
        type=str,
        default=_DEFAULT_TWOHOP_EKUBO_POOL_CONFIG,
    )
    parser.add_argument("--twohop-univ4-fee", type=int, default=_DEFAULT_TWOHOP_UNIV4_FEE)
    parser.add_argument(
        "--twohop-univ4-tick-spacing",
        type=int,
        default=_DEFAULT_TWOHOP_UNIV4_TICK_SPACING,
    )
    parser.add_argument(
        "--twohop-reth-out-wei",
        type=int,
        default=_DEFAULT_TWOHOP_RETH_OUT_WEI,
    )
    parser.add_argument(
        "--twohop-max-eth-owed-wei",
        type=int,
        default=_DEFAULT_TWOHOP_MAX_ETH_OWED_WEI,
    )
    parser.add_argument("--fund-reth-collateral-wei", type=int, default=0)
    parser.add_argument("--min-reth-out-wei", type=int, default=1)
    parser.add_argument("--bribe-wei", type=int, default=_DEFAULT_BRIBE_WEI)
    parser.add_argument("--min-net-eth-wei", type=int, default=1)
    parser.add_argument("--competitor-gas", type=int, default=_DEFAULT_COMPETITOR_GAS)
    parser.add_argument("--artifacts-dir", type=Path, default=_DEFAULT_ARTIFACTS_DIR)
    parser.add_argument("--startup-timeout-s", type=int, default=_DEFAULT_STARTUP_TIMEOUT_S)
    parser.add_argument("--no-access-list", action="store_true", default=False)
    parser.add_argument("--out", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    minipools = parse_minipools_arg(args.minipools)
    out_path = args.out if args.out.is_absolute() else _REPO_ROOT / args.out
    report = run_atomic_fork_replay(
        out_path=out_path,
        venue=args.venue,
        anvil_backend=args.anvil_backend,
        hardfork=args.hardfork,
        docker_image=args.docker_image,
        fork_url=args.fork_url,
        fork_block=args.fork_block,
        minipools=minipools,
        eth_swap_in_wei=args.eth_swap_in_wei,
        sqrt_ratio_limit=args.sqrt_ratio_limit,
        pool_config=args.pool_config,
        skip_ahead=args.skip_ahead,
        univ4_fee=args.univ4_fee,
        univ4_tick_spacing=args.univ4_tick_spacing,
        univ4_amount_specified=args.univ4_amount_specified,
        univ4_sqrt_price_limit_x96=args.univ4_sqrt_price_limit_x96,
        univ3_pool=args.univ3_pool,
        weth_address=args.weth_address,
        univ3_reth_out_wei=args.univ3_reth_out_wei,
        univ3_sqrt_price_limit_x96=args.univ3_sqrt_price_limit_x96,
        max_univ3_weth_in_wei=args.max_univ3_weth_in_wei,
        wsteth_address=args.wsteth_address,
        twohop_ekubo_pool_config=args.twohop_ekubo_pool_config,
        twohop_univ4_fee=args.twohop_univ4_fee,
        twohop_univ4_tick_spacing=args.twohop_univ4_tick_spacing,
        twohop_reth_out_wei=args.twohop_reth_out_wei,
        twohop_max_eth_owed_wei=args.twohop_max_eth_owed_wei,
        fund_reth_collateral_wei=args.fund_reth_collateral_wei,
        min_reth_out_wei=args.min_reth_out_wei,
        bribe_wei=args.bribe_wei,
        min_net_eth_wei=args.min_net_eth_wei,
        competitor_gas=args.competitor_gas,
        artifacts_dir=args.artifacts_dir,
        startup_timeout_s=args.startup_timeout_s,
        use_access_list=not args.no_access_list,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
