"""Synthetic orders for the Solidity MockUniswapXReactor, with no signing material."""

from collections.abc import Sequence

from eth_abi.abi import encode
from eth_hash.auto import keccak

from oasis_agent.live.atomic_authority import EXECUTE_BATCH_WITH_CALLBACK_SELECTOR
from oasis_agent.models.common import ZERO_ADDRESS

_RESOLVED_ORDER = (
    "((address,address,uint256,uint256,address,bytes),"
    "(address,uint256,uint256),(address,uint256,address)[],bytes,bytes32)"
)
_STEPS = "(address,address,address,address,uint256,uint256,bytes)[]"


def mock_reactor_call(
    selector: bytes,
    reactor: str,
    profit_token: str,
    deadline: int,
    steps: Sequence[tuple[str, str, str, str, int, int, bytes]],
    *,
    callback: bytes | None = None,
) -> bytes:
    """Fund the fixture swaps and leave the simulated 2,000,000 profit units at the vault."""
    swapper = "0x" + "ab" * 20
    amount = 2_000_000 + sum(step[4] for step in steps)
    resolved = (
        (reactor, swapper, 1, deadline, ZERO_ADDRESS, b""),
        (profit_token, amount, amount),
        [(step[3], step[5], swapper) for step in steps],
        b"",
        keccak(b"vault-admission-fixture"),
    )
    order = (encode([_RESOLVED_ORDER], [resolved]), b"")
    data = encode([_STEPS], [steps]) if callback is None else callback
    if selector == EXECUTE_BATCH_WITH_CALLBACK_SELECTOR:
        return selector + encode(["(bytes,bytes)[]", "bytes"], [[order], data])
    return selector + encode(["(bytes,bytes)", "bytes"], [order, data])
