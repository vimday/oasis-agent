// SPDX-License-Identifier: BUSL-1.1
pragma solidity 0.8.26;

/// @notice Canonical Uniswap v3 swap callback (`0xfa461e33`).
interface IUniswapV3SwapCallback {
    function uniswapV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data)
        external;
}
