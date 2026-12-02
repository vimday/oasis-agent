// SPDX-License-Identifier: MIT
// CycleSim.runtime.hex is this file's deployed bytecode: solc 0.8.26, evm paris, optimizer 200
// runs, via_ir, bytecode_hash none, cbor_metadata false (forge 1.10.0). Runtime SHA-256 starts
// 27006565e1e76296. Research fixture only: never deployed, never in a signed transaction.
pragma solidity 0.8.26;

interface IERC20Min {
    function balanceOf(address who) external view returns (uint256);
}

interface IPairV2 {
    function getReserves() external view returns (uint112, uint112, uint32);
    function token0() external view returns (address);
    function swap(uint256 amount0Out, uint256 amount1Out, address to, bytes calldata data) external;
}

interface IPoolV3 {
    function token0() external view returns (address);
    function swap(
        address recipient,
        bool zeroForOne,
        int256 amountSpecified,
        uint160 sqrtPriceLimitX96,
        bytes calldata data
    ) external returns (int256 amount0, int256 amount1);
}

/// Read-only cycle simulator. It exists only as runtime code injected through an eth_call state
/// override at a scratch address; it is never deployed and never sent in a transaction. Each hop is
/// executed against the real pool, and the amount carried to the next hop is the balance actually
/// received, so transfer taxes and blocked sells show up as a shortfall or as a revert.
contract CycleSim {
    uint160 private constant MIN_SQRT_RATIO_PLUS_ONE = 4295128740;
    uint160 private constant MAX_SQRT_RATIO_MINUS_ONE =
        1461446703485210103287273052203988822378723970341;

    address private expected;

    error HopFailed(uint256 hop, bytes data);
    error NoFunds(uint256 have, uint256 want);

    function bal(address token, address who) private view returns (uint256 v) {
        (bool ok, bytes memory d) = token.staticcall(abi.encodeWithSelector(0x70a08231, who));
        if (ok && d.length >= 32) v = abi.decode(d, (uint256));
    }

    function send(address token, address to, uint256 amount) private returns (bool) {
        (bool ok, bytes memory d) = token.call(abi.encodeWithSelector(0xa9059cbb, to, amount));
        return ok && (d.length == 0 || abi.decode(d, (bool)));
    }

    /// pools[i] is hop i; kinds[i] is 0 for a V2 pair and 1 for a V3 pool; feeBps[i] is the V2
    /// fee in basis points (25 for PancakeSwap V2) and ignored for V3. tokenIn[i] is the token the
    /// hop spends. Returns the amount actually received after each hop, then the gas the hops used.
    function run(
        uint256 amountIn,
        address[] calldata pools,
        uint8[] calldata kinds,
        uint256[] calldata feeBps,
        address[] calldata tokenIn
    ) external returns (uint256[] memory outs) {
        uint256 g0 = gasleft();
        uint256 n = pools.length;
        outs = new uint256[](n + 1);
        uint256 have = bal(tokenIn[0], address(this));
        if (have < amountIn) revert NoFunds(have, amountIn);
        uint256 amt = amountIn;
        for (uint256 i = 0; i < n; i++) {
            address tOut = i + 1 < n ? tokenIn[i + 1] : tokenIn[0];
            uint256 before = bal(tOut, address(this));
            if (kinds[i] == 0) {
                amt = _v2(i, pools[i], tokenIn[i], amt, feeBps[i]);
            } else {
                amt = _v3(i, pools[i], tokenIn[i], amt);
            }
            uint256 afterBal = bal(tOut, address(this));
            outs[i] = afterBal > before ? afterBal - before : 0;
            amt = outs[i];
        }
        outs[n] = g0 - gasleft();
    }

    function _v2(uint256 hop, address pair, address tIn, uint256 amt, uint256 feeBps)
        private
        returns (uint256)
    {
        (uint256 r0, uint256 r1,) = IPairV2(pair).getReserves();
        bool zeroIn = IPairV2(pair).token0() == tIn;
        (uint256 rin, uint256 rout) = zeroIn ? (r0, r1) : (r1, r0);
        if (!send(tIn, pair, amt)) revert HopFailed(hop, "transfer to pair failed");
        uint256 actualIn = bal(tIn, pair) - rin;
        uint256 withFee = actualIn * (10_000 - feeBps);
        uint256 out = (withFee * rout) / (rin * 10_000 + withFee);
        (uint256 a0, uint256 a1) = zeroIn ? (uint256(0), out) : (out, uint256(0));
        try IPairV2(pair).swap(a0, a1, address(this), "") {}
        catch (bytes memory why) {
            revert HopFailed(hop, why);
        }
        return out;
    }

    function _v3(uint256 hop, address pool, address tIn, uint256 amt) private returns (uint256) {
        bool zeroIn = IPoolV3(pool).token0() == tIn;
        expected = pool;
        try IPoolV3(pool).swap(
            address(this),
            zeroIn,
            int256(amt),
            zeroIn ? MIN_SQRT_RATIO_PLUS_ONE : MAX_SQRT_RATIO_MINUS_ONE,
            abi.encode(tIn)
        ) returns (int256 d0, int256 d1) {
            int256 d = zeroIn ? d1 : d0;
            return d < 0 ? uint256(-d) : 0;
        } catch (bytes memory why) {
            expected = address(0);
            revert HopFailed(hop, why);
        }
    }

    function _pay(int256 d0, int256 d1, bytes calldata data) private {
        if (msg.sender != expected) revert HopFailed(type(uint256).max, "unexpected callback");
        address tIn = abi.decode(data, (address));
        uint256 owed = uint256(d0 > 0 ? d0 : d1);
        if (!send(tIn, msg.sender, owed)) revert HopFailed(type(uint256).max, "pay failed");
    }

    function pancakeV3SwapCallback(int256 d0, int256 d1, bytes calldata data) external {
        _pay(d0, d1, data);
    }

    function uniswapV3SwapCallback(int256 d0, int256 d1, bytes calldata data) external {
        _pay(d0, d1, data);
    }
}
