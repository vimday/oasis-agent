"""Shared operation limits for the two read-only provider CLIs."""

import re

BASE_USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
READ_ONLY = frozenset(
    {
        ("token", "hot-tokens"),
        ("token", "price-info"),
        ("token", "advanced-info"),
        ("token", "liquidity"),
        ("signal", "list"),
        ("security", "token-scan"),
        ("swap", "quote"),
        ("market", "prices"),
    }
)
_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")


def _gmgn_query(args: tuple[str, ...]) -> bool:
    match args:
        case ("--version",) | ("config", "--check"):
            return True
        # Spot queries put the chain before the query options.
        case ("token", "info", "--chain", "base", "--address", address, "--raw"):
            return _ADDRESS.fullmatch(address) is not None
        case ("market", "trending", "--chain", "base", "--raw"):
            return True
        # The bounded research collector appends the chain and raw format last.
        case (*query, "--chain", "base" | "robinhood", "--raw"):
            match query:
                case ("market", "trending", "--interval", "5m", "--limit", count):
                    return re.fullmatch(r"[1-9]|1[0-9]|2[0-5]", count) is not None
                case ("token", "info" | "security" | "pool", "--address", address):
                    return _ADDRESS.fullmatch(address) is not None
                case ("token", "holders", "--address", address, "--limit", "20"):
                    return _ADDRESS.fullmatch(address) is not None
    return False


def permits_read_only(tool: str, args: tuple[str, ...]) -> bool:
    """Keep wallet diagnostics separate from the market-data command builder."""
    if tool == "gmgn-cli":
        return _gmgn_query(args)
    if tool != "onchainos":
        return False
    if len(args) >= 2 and (args[0], args[1]) in READ_ONLY:
        return True
    return args in (
        ("wallet", "addresses", "--chain", "base"),
        ("wallet", "balance", "--chain", "base", "--force"),
        ("wallet", "balance", "--chain", "base", "--token-address", BASE_USDC, "--force"),
    )
