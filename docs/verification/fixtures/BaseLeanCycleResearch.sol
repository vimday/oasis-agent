// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

/// Research-only lean CL cycle executor, measured with eth_simulateV1 state overrides.
/// It is never deployed: the owner is a fixed burn address and it has no withdrawal path.
///
/// Calldata, packed with no selector:
///   [0:16)  uint128 amountIn of the anchor token
///   [16:32) uint128 minimum profit in anchor units
///   then per hop 41 bytes: pool (20), tokenIn (20), flags (1, bit 0 = zeroForOne)
/// Each hop pays its pool from this contract's balance in the callback. The cycle reverts
/// unless the final output is at least amountIn + minProfit. Returns the final output.
interface ILeanClPool {
    function swap(address recipient, bool zeroForOne, int256 amount, uint160 limit, bytes calldata data)
        external
        returns (int256, int256);
}

contract BaseLeanCycleResearch {
    address private constant OWNER = address(0xdEaD);
    uint160 private constant MIN = 4295128740;
    uint160 private constant MAX = 1461446703485210103287273052203988822378723970341;

    error Lean(uint256 code);

    fallback(bytes calldata data) external returns (bytes memory) {
        if (msg.sender != OWNER || data.length < 73 || (data.length - 32) % 41 != 0) revert Lean(1);
        uint256 amountIn = uint128(bytes16(data[0:16]));
        uint256 minProfit = uint128(bytes16(data[16:32]));
        uint256 amount = amountIn;
        for (uint256 o = 32; o < data.length; o += 41) {
            address pool = address(bytes20(data[o:o + 20]));
            address tokenIn = address(bytes20(data[o + 20:o + 40]));
            bool zeroForOne = uint8(data[o + 40]) & 1 == 1;
            assembly ("memory-safe") {
                tstore(0, pool)
                tstore(1, tokenIn)
            }
            (int256 d0, int256 d1) =
                ILeanClPool(pool).swap(address(this), zeroForOne, int256(amount), zeroForOne ? MIN : MAX, "");
            (int256 input, int256 output) = zeroForOne ? (d0, d1) : (d1, d0);
            if (input != int256(amount) || output >= 0) revert Lean(2);
            amount = uint256(-output);
        }
        assembly ("memory-safe") {
            tstore(0, 0)
            tstore(1, 0)
        }
        if (amount < amountIn + minProfit) revert Lean(3);
        return abi.encode(amount);
    }

    function uniswapV3SwapCallback(int256 delta0, int256 delta1, bytes calldata) external {
        address pool;
        address token;
        assembly ("memory-safe") {
            pool := tload(0)
            token := tload(1)
        }
        if (msg.sender != pool || pool == address(0)) revert Lean(4);
        uint256 owed = uint256(delta0 > 0 ? delta0 : delta1);
        (bool ok, bytes memory ret) = token.call(abi.encodeWithSelector(0xa9059cbb, pool, owed));
        if (!ok || (ret.length != 0 && !abi.decode(ret, (bool)))) revert Lean(5);
    }
}
