// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {PoolManager} from "../src/PoolManager.sol";
import {IUnlockCallback} from "../src/interfaces/callback/IUnlockCallback.sol";
import {IHooks} from "../src/interfaces/IHooks.sol";
import {PoolKey} from "../src/types/PoolKey.sol";
import {PoolId, PoolIdLibrary} from "../src/types/PoolId.sol";
import {Currency} from "../src/types/Currency.sol";
import {BalanceDelta} from "../src/types/BalanceDelta.sol";
import {ModifyLiquidityParams, SwapParams} from "../src/types/PoolOperation.sol";
import {TickMath} from "../src/libraries/TickMath.sol";
import {StateLibrary} from "../src/libraries/StateLibrary.sol";

interface FileReader {
    function readFileBinary(string calldata) external view returns (bytes memory);
}

/// @dev Minimal ERC20 used solely for offline PoolManager wstETH/rETH settlement tests.
contract MockErc20Token {
    mapping(address => uint256) public balanceOf;

    function mint(address to, uint256 amount) external {
        balanceOf[to] += amount;
    }

    function transfer(address to, uint256 amount) external returns (bool) {
        balanceOf[msg.sender] -= amount;
        balanceOf[to] += amount;
        return true;
    }
}

/// @dev Runs in a temporary, offline Forge project against the locked @uniswap/v4-core 1.0.2
///      PoolManager to prove 0-wei exactness of Python wstETH -> rETH exact-output quotes.
contract RethWstethTwoHopQuoteTest is IUnlockCallback {
    using PoolIdLibrary for PoolKey;

    struct PositionSpec {
        int24 tickLower;
        int24 tickUpper;
        int256 liquidityDelta;
    }

    struct TickCheck {
        int24 tick;
        int128 expectedLiquidityNet;
    }

    struct SwapVector {
        uint256 rethOutWei;
        uint256 expectedWstethInWei;
        uint160 expectedFinalSqrtPrice;
        int24 expectedFinalTick;
        bool expectPartial;
    }

    struct Scenario {
        uint24 lpFee;
        int24 tickSpacing;
        uint24 protocolFee;
        uint160 initialSqrtPriceX96;
        int24 expectedInitialTick;
        uint128 expectedInitialLiquidity;
        PositionSpec[] positions;
        TickCheck[] tickChecks;
        SwapVector[] vectors;
    }

    error SwapProbeResult(int128 amount0, int128 amount1, uint160 postSqrtPriceX96, int24 postTick, uint128 postLiq);
    error InitialStateMismatch(uint256 scenarioIdx);
    error TickLiquidityMismatch(uint256 scenarioIdx, uint256 tickIdx);
    error UnexpectedSwapCompletion(uint256 scenarioIdx, uint256 vectorIdx);
    error SwapVectorMismatch(uint256 scenarioIdx, uint256 vectorIdx, uint256 code);

    PoolManager internal manager;
    MockErc20Token internal wsteth;
    MockErc20Token internal reth;

    function unlockCallback(bytes calldata data) external override returns (bytes memory) {
        require(msg.sender == address(manager));
        uint8 action = abi.decode(data, (uint8));
        if (action == 0) {
            (, PoolKey memory key, int24 tickLower, int24 tickUpper, int256 liqDelta, bytes32 salt) =
                abi.decode(data, (uint8, PoolKey, int24, int24, int256, bytes32));
            (BalanceDelta callerDelta,) = manager.modifyLiquidity(
                key,
                ModifyLiquidityParams({
                    tickLower: tickLower, tickUpper: tickUpper, liquidityDelta: liqDelta, salt: salt
                }),
                ""
            );
            _settleBalanceDelta(key, callerDelta);
            return "";
        }
        (, PoolKey memory swapKey, uint256 rethOutWei) = abi.decode(data, (uint8, PoolKey, uint256));
        BalanceDelta swapDelta = manager.swap(
            swapKey,
            SwapParams({
                zeroForOne: true, amountSpecified: int256(rethOutWei), sqrtPriceLimitX96: TickMath.MIN_SQRT_PRICE + 1
            }),
            ""
        );
        _settleBalanceDelta(swapKey, swapDelta);
        return abi.encode(swapDelta);
    }

    function _settleBalanceDelta(PoolKey memory key, BalanceDelta delta) internal {
        int128 d0 = delta.amount0();
        int128 d1 = delta.amount1();
        if (d0 < 0) {
            uint256 owed0 = uint256(int256(-d0));
            manager.sync(key.currency0);
            require(wsteth.transfer(address(manager), owed0));
            manager.settle();
        } else if (d0 > 0) {
            manager.take(key.currency0, address(this), uint256(int256(d0)));
        }
        if (d1 < 0) {
            uint256 owed1 = uint256(int256(-d1));
            manager.sync(key.currency1);
            require(reth.transfer(address(manager), owed1));
            manager.settle();
        } else if (d1 > 0) {
            manager.take(key.currency1, address(this), uint256(int256(d1)));
        }
    }

    function probeExactOutSwap(PoolKey memory key, uint256 rethOutWei) external {
        bytes memory ret = manager.unlock(abi.encode(uint8(1), key, rethOutWei));
        BalanceDelta swapDelta = abi.decode(ret, (BalanceDelta));
        PoolId id = key.toId();
        (uint160 postSqrt, int24 postTick,,) = StateLibrary.getSlot0(manager, id);
        uint128 postLiq = StateLibrary.getLiquidity(manager, id);
        revert SwapProbeResult(swapDelta.amount0(), swapDelta.amount1(), postSqrt, postTick, postLiq);
    }

    function _setupScenario(uint256 scenarioIdx, Scenario memory sc) internal returns (PoolKey memory key) {
        manager = new PoolManager(address(this));
        manager.setProtocolFeeController(address(this));
        MockErc20Token tokenA = new MockErc20Token();
        MockErc20Token tokenB = new MockErc20Token();
        if (address(tokenA) < address(tokenB)) {
            wsteth = tokenA;
            reth = tokenB;
        } else {
            wsteth = tokenB;
            reth = tokenA;
        }
        wsteth.mint(address(this), 1e36);
        reth.mint(address(this), 1e36);

        key = PoolKey({
            currency0: Currency.wrap(address(wsteth)),
            currency1: Currency.wrap(address(reth)),
            fee: sc.lpFee,
            tickSpacing: sc.tickSpacing,
            hooks: IHooks(address(0))
        });
        manager.initialize(key, sc.initialSqrtPriceX96);
        if (sc.protocolFee != 0) {
            manager.setProtocolFee(key, sc.protocolFee);
        }

        for (uint256 p; p < sc.positions.length; p++) {
            PositionSpec memory pos = sc.positions[p];
            manager.unlock(abi.encode(uint8(0), key, pos.tickLower, pos.tickUpper, pos.liquidityDelta, bytes32(p)));
        }

        PoolId id = key.toId();
        (uint160 initSqrt, int24 initTick, uint24 initProto, uint24 initLp) = StateLibrary.getSlot0(manager, id);
        uint128 initLiq = StateLibrary.getLiquidity(manager, id);
        if (
            initSqrt != sc.initialSqrtPriceX96 || initTick != sc.expectedInitialTick || initProto != sc.protocolFee
                || initLp != sc.lpFee || initLiq != sc.expectedInitialLiquidity
        ) {
            revert InitialStateMismatch(scenarioIdx);
        }

        for (uint256 t; t < sc.tickChecks.length; t++) {
            (, int128 net) = StateLibrary.getTickLiquidity(manager, id, sc.tickChecks[t].tick);
            if (net != sc.tickChecks[t].expectedLiquidityNet) {
                revert TickLiquidityMismatch(scenarioIdx, t);
            }
        }
    }

    function _decodeProbeRevert(uint256 scenarioIdx, uint256 vectorIdx, bytes memory reason)
        internal
        pure
        returns (int128 amount0, int128 amount1, uint160 postSqrt, int24 postTick)
    {
        if (reason.length < 4) revert SwapVectorMismatch(scenarioIdx, vectorIdx, 1);
        bytes4 selector;
        assembly {
            selector := mload(add(reason, 32))
        }
        if (selector != SwapProbeResult.selector) {
            revert SwapVectorMismatch(scenarioIdx, vectorIdx, 2);
        }
        bytes memory payload = new bytes(reason.length - 4);
        for (uint256 i; i < payload.length; i++) {
            payload[i] = reason[i + 4];
        }
        (amount0, amount1, postSqrt, postTick,) = abi.decode(payload, (int128, int128, uint160, int24, uint128));
    }

    function test_WstethTwoHopLeg2QuotesMatchPoolManager() external {
        FileReader reader = FileReader(address(uint160(uint256(keccak256("hevm cheat code")))));
        Scenario[] memory scenarios = abi.decode(reader.readFileBinary("cases.bin"), (Scenario[]));
        require(scenarios.length >= 5);

        for (uint256 s; s < scenarios.length; s++) {
            Scenario memory sc = scenarios[s];
            PoolKey memory key = _setupScenario(s, sc);

            for (uint256 v; v < sc.vectors.length; v++) {
                SwapVector memory vec = sc.vectors[v];
                try this.probeExactOutSwap(key, vec.rethOutWei) {
                    revert UnexpectedSwapCompletion(s, v);
                } catch (bytes memory reason) {
                    (int128 amount0, int128 amount1, uint160 postSqrt, int24 postTick) =
                        _decodeProbeRevert(s, v, reason);
                    if (vec.expectPartial) {
                        if (amount1 <= 0 || uint256(int256(amount1)) >= vec.rethOutWei) {
                            revert SwapVectorMismatch(s, v, 10);
                        }
                    } else {
                        if (amount1 <= 0 || uint256(int256(amount1)) != vec.rethOutWei) {
                            revert SwapVectorMismatch(s, v, 20);
                        }
                        if (amount0 >= 0 || uint256(int256(-amount0)) != vec.expectedWstethInWei) {
                            revert SwapVectorMismatch(s, v, 21);
                        }
                        if (postSqrt != vec.expectedFinalSqrtPrice) {
                            revert SwapVectorMismatch(s, v, 22);
                        }
                        if (postTick != vec.expectedFinalTick) {
                            revert SwapVectorMismatch(s, v, 23);
                        }
                    }
                }
            }
        }
    }
}
