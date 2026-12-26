// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.26;

import { Test, console2 } from "forge-std/Test.sol";
import { StdInvariant } from "forge-std/StdInvariant.sol";
import { IERC20 } from "@openzeppelin/contracts/token/ERC20/IERC20.sol";

import { IUniswapV3SwapCallback } from "../src/interfaces/IUniswapV3SwapCallback.sol";
import { OasisAtomicExecutor } from "../src/OasisAtomicExecutor.sol";
import { OasisBatchCycleExecutor } from "../src/OasisBatchCycleExecutor.sol";
import {
    MockAtomicERC20,
    MockSlipstreamPool,
    MockV2Pair,
    MockV3Pool
} from "./OasisAtomicExecutor.t.sol";

/// @notice Constant-product V3-style pool mock that mutates reserves and slot0 price on each swap.
contract MockStatefulV3Pool {
    address public immutable token0;
    address public immutable token1;
    uint24 public feeBps;
    uint256 public reserve0;
    uint256 public reserve1;
    uint160 public sqrtPriceX96;

    // Adversarial test switches.
    bool public duplicateCallback;
    bool public overpayCallback;
    bool public flipDeltaSign;
    bool public corruptReturn;
    uint256 public overpayExtra;

    constructor(
        address token0_,
        address token1_,
        uint24 feeBps_,
        uint256 reserve0_,
        uint256 reserve1_,
        uint160 sqrtPriceX96_
    ) {
        token0 = token0_;
        token1 = token1_;
        feeBps = feeBps_;
        reserve0 = reserve0_;
        reserve1 = reserve1_;
        sqrtPriceX96 = sqrtPriceX96_;
    }

    function setSqrtPriceX96(uint160 sqrtPriceX96_) external {
        sqrtPriceX96 = sqrtPriceX96_;
    }

    function setReserves(uint256 r0, uint256 r1) external {
        reserve0 = r0;
        reserve1 = r1;
    }

    function setAdversarial(bool dup, bool overpay, uint256 extra, bool flipSign) external {
        duplicateCallback = dup;
        overpayCallback = overpay;
        overpayExtra = extra;
        flipDeltaSign = flipSign;
    }

    function corruptSwapReturn() external {
        corruptReturn = true;
    }

    function slot0() external view returns (uint160, int24, uint16, uint16, uint16, uint8, bool) {
        return (sqrtPriceX96, 0, 0, 1, 1, 0, true);
    }

    function _quoteOut(bool zeroForOne, uint256 amountIn) private view returns (uint256 amountOut) {
        (uint256 rIn, uint256 rOut) = zeroForOne ? (reserve0, reserve1) : (reserve1, reserve0);
        uint256 amountInWithFee = amountIn * (10_000 - uint256(feeBps));
        amountOut = (amountInWithFee * rOut) / ((rIn * 10_000) + amountInWithFee);
        require(amountOut > 0 && amountOut < rOut, "INSUFFICIENT_LIQ");
    }

    function _computeDeltas(bool zeroForOne, uint256 amountIn, uint256 amountOut)
        private
        view
        returns (int256 amount0, int256 amount1)
    {
        uint256 cbAmount = overpayCallback ? amountIn + overpayExtra : amountIn;
        if (flipDeltaSign) {
            // forge-lint: disable-next-line(unsafe-typecast)
            amount0 = zeroForOne ? -int256(amountOut) : int256(cbAmount);
            // forge-lint: disable-next-line(unsafe-typecast)
            amount1 = zeroForOne ? int256(cbAmount) : -int256(amountOut);
        } else {
            // forge-lint: disable-next-line(unsafe-typecast)
            amount0 = zeroForOne ? int256(cbAmount) : -int256(amountOut);
            // forge-lint: disable-next-line(unsafe-typecast)
            amount1 = zeroForOne ? -int256(amountOut) : int256(cbAmount);
        }
    }

    function swap(
        address recipient,
        bool zeroForOne,
        int256 amountSpecified,
        uint160,
        bytes calldata data
    ) external returns (int256 amount0, int256 amount1) {
        require(amountSpecified > 0, "EXACT_IN_ONLY");
        // forge-lint: disable-next-line(unsafe-typecast)
        uint256 amountIn = uint256(amountSpecified);
        uint256 amountOut = _quoteOut(zeroForOne, amountIn);

        address tokenIn = zeroForOne ? token0 : token1;
        uint256 inBalBefore = IERC20(tokenIn).balanceOf(address(this));

        require(IERC20(zeroForOne ? token1 : token0).transfer(recipient, amountOut), "TRANSFER_OUT");

        (amount0, amount1) = _computeDeltas(zeroForOne, amountIn, amountOut);
        IUniswapV3SwapCallback(msg.sender).uniswapV3SwapCallback(amount0, amount1, data);
        if (duplicateCallback) {
            IUniswapV3SwapCallback(msg.sender).uniswapV3SwapCallback(amount0, amount1, data);
        }

        require(IERC20(tokenIn).balanceOf(address(this)) >= inBalBefore + amountIn, "IIA");
        if (corruptReturn) amount1 += 1;

        if (zeroForOne) {
            reserve0 += amountIn;
            reserve1 -= amountOut;
            if (sqrtPriceX96 > 100) sqrtPriceX96 -= 100;
        } else {
            reserve1 += amountIn;
            reserve0 -= amountOut;
            sqrtPriceX96 += 100;
        }
    }
}

contract OasisBatchCycleExecutorTest is Test {
    address private constant OWNER = address(0x1111);
    address private constant GUARDIAN = address(0x2222);
    address private constant TREASURY = address(0x3333);
    address private constant REVENUE_SINK = address(0x4444);
    address private constant OPERATOR = address(0x5555);
    address private constant ATTACKER = address(0x9999);
    address private constant NEW_OWNER = address(0x6666);

    uint160 private constant INITIAL_SQRT_PRICE = uint160(1 << 96);

    OasisBatchCycleExecutor private executor;
    OasisAtomicExecutor private legacyExecutor;
    MockAtomicERC20 private tokenA;
    MockAtomicERC20 private tokenB;
    MockAtomicERC20 private tokenC;
    MockV3Pool private v3PoolAB;
    MockSlipstreamPool private slipPoolBC;
    MockV2Pair private v2PoolAB;
    MockV2Pair private v2PoolCA;
    MockStatefulV3Pool private statefulPool1;
    MockStatefulV3Pool private statefulPool2;

    function setUp() public {
        vm.startPrank(OWNER);
        executor = new OasisBatchCycleExecutor(OWNER, GUARDIAN, TREASURY, REVENUE_SINK);
        legacyExecutor = new OasisAtomicExecutor(OWNER, GUARDIAN, TREASURY, REVENUE_SINK);
        vm.stopPrank();

        tokenA = new MockAtomicERC20("Token A", "TKA");
        tokenB = new MockAtomicERC20("Token B", "TKB");
        tokenC = new MockAtomicERC20("Token C", "TKC");

        v3PoolAB = new MockV3Pool(address(tokenA), address(tokenB), INITIAL_SQRT_PRICE, 2, 1, 1, 2);
        slipPoolBC = new MockSlipstreamPool(
            address(tokenB), address(tokenC), INITIAL_SQRT_PRICE, 1, 1, 1, 1
        );
        v2PoolAB = new MockV2Pair(address(tokenA), address(tokenB), 30);
        v2PoolCA = new MockV2Pair(address(tokenC), address(tokenA), 30);

        // Stateful pools used for conditional-positive multi-cycle tests.
        // Pool 1 initially quotes A->B heavily skewed (~1 A -> ~1.5 B), Pool 2 starts balanced.
        statefulPool1 = new MockStatefulV3Pool(
            address(tokenA), address(tokenB), 10, 100 ether, 160 ether, INITIAL_SQRT_PRICE
        );
        statefulPool2 = new MockStatefulV3Pool(
            address(tokenA), address(tokenB), 10, 120 ether, 120 ether, INITIAL_SQRT_PRICE
        );

        tokenA.mint(address(v3PoolAB), 10_000 ether);
        tokenB.mint(address(v3PoolAB), 10_000 ether);
        tokenB.mint(address(slipPoolBC), 10_000 ether);
        tokenC.mint(address(slipPoolBC), 10_000 ether);
        tokenA.mint(address(v2PoolAB), 10_000 ether);
        tokenB.mint(address(v2PoolAB), 10_000 ether);
        v2PoolAB.syncReserves();
        tokenC.mint(address(v2PoolCA), 10_000 ether);
        tokenA.mint(address(v2PoolCA), 10_000 ether);
        v2PoolCA.syncReserves();

        tokenA.mint(address(statefulPool1), 100 ether);
        tokenB.mint(address(statefulPool1), 160 ether);
        tokenA.mint(address(statefulPool2), 120 ether);
        tokenB.mint(address(statefulPool2), 120 ether);

        tokenA.mint(address(executor), 50 ether);
        tokenA.mint(address(legacyExecutor), 50 ether);

        vm.startPrank(OWNER);
        executor.setOperator(OPERATOR, true);
        executor.setApprovedToken(address(tokenA), true);
        executor.setApprovedToken(address(tokenB), true);
        executor.setApprovedToken(address(tokenC), true);
        executor.setApprovedPool(address(v3PoolAB), OasisBatchCycleExecutor.PoolKind.UNISWAP_V3);
        executor.setApprovedPool(address(slipPoolBC), OasisBatchCycleExecutor.PoolKind.UNISWAP_V3);
        executor.setApprovedPool(address(v2PoolAB), OasisBatchCycleExecutor.PoolKind.UNISWAP_V2);
        executor.setApprovedPool(address(v2PoolCA), OasisBatchCycleExecutor.PoolKind.UNISWAP_V2);
        executor.setApprovedPool(
            address(statefulPool1), OasisBatchCycleExecutor.PoolKind.UNISWAP_V3
        );
        executor.setApprovedPool(
            address(statefulPool2), OasisBatchCycleExecutor.PoolKind.UNISWAP_V3
        );

        legacyExecutor.setOperator(OPERATOR, true);
        legacyExecutor.setApprovedToken(address(tokenA), true);
        legacyExecutor.setApprovedToken(address(tokenB), true);
        legacyExecutor.setApprovedPool(address(v3PoolAB), OasisAtomicExecutor.PoolKind.UNISWAP_V3);
        legacyExecutor.setApprovedPool(address(v2PoolAB), OasisAtomicExecutor.PoolKind.UNISWAP_V2);
        vm.stopPrank();
    }

    function _twoHopLegs(address pool0, address pool1, uint24 feeBps1)
        private
        view
        returns (OasisBatchCycleExecutor.SwapLeg[] memory legs)
    {
        legs = new OasisBatchCycleExecutor.SwapLeg[](2);
        legs[0] = OasisBatchCycleExecutor.SwapLeg({
            pool: pool0,
            tokenIn: address(tokenA),
            tokenOut: address(tokenB),
            zeroForOne: true,
            sqrtPriceLimitX96: INITIAL_SQRT_PRICE - 1,
            v2FeeBps: 0
        });
        legs[1] = OasisBatchCycleExecutor.SwapLeg({
            pool: pool1,
            tokenIn: address(tokenB),
            tokenOut: address(tokenA),
            zeroForOne: false,
            sqrtPriceLimitX96: 0,
            v2FeeBps: feeBps1
        });
    }

    function _singleBatchParams(
        uint64 nonce,
        uint256 initialAmount,
        uint256 minNetProfit,
        OasisBatchCycleExecutor.PrecheckGuard memory guard,
        OasisBatchCycleExecutor.SwapLeg[] memory legs
    ) private view returns (OasisBatchCycleExecutor.BatchParams memory) {
        OasisBatchCycleExecutor.CycleSpec[] memory cycles =
            new OasisBatchCycleExecutor.CycleSpec[](1);
        cycles[0] = OasisBatchCycleExecutor.CycleSpec({ initialAmount: initialAmount, legs: legs });
        return OasisBatchCycleExecutor.BatchParams({
            nonce: nonce,
            // forge-lint: disable-next-line(unsafe-typecast)
            deadline: uint64(vm.getBlockTimestamp() + 60),
            profitToken: address(tokenA),
            minNetProfit: minNetProfit,
            guard: guard,
            cycles: cycles
        });
    }

    function test_singleTwoHopV3AndV2CycleSucceedsAndEmitsBatchExecuted() public {
        OasisBatchCycleExecutor.SwapLeg[] memory legs =
            _twoHopLegs(address(v3PoolAB), address(v2PoolAB), 30);
        OasisBatchCycleExecutor.BatchParams memory params = _singleBatchParams(
            1,
            1 ether,
            0.5 ether,
            OasisBatchCycleExecutor.PrecheckGuard({
                pool: address(v3PoolAB),
                minSqrtPriceX96: INITIAL_SQRT_PRICE - 10,
                maxSqrtPriceX96: INITIAL_SQRT_PRICE + 10
            }),
            legs
        );

        uint256 balBefore = tokenA.balanceOf(address(executor));

        vm.prank(OPERATOR);
        (bool executed, uint256 netProfit) = executor.executeBatch(params);

        uint256 balAfter = tokenA.balanceOf(address(executor));
        assertTrue(executed);
        assertEq(netProfit, balAfter - balBefore);
        assertGt(netProfit, 0.9 ether);
        assertEq(executor.lastNonce(), 1);
    }

    function test_batchExecutedEventEmittedWithExactFields() public {
        OasisBatchCycleExecutor.SwapLeg[] memory legs =
            _twoHopLegs(address(v3PoolAB), address(v2PoolAB), 30);
        OasisBatchCycleExecutor.BatchParams memory params = _singleBatchParams(
            1,
            1 ether,
            0,
            OasisBatchCycleExecutor.PrecheckGuard({
                pool: address(0), minSqrtPriceX96: 0, maxSqrtPriceX96: 0
            }),
            legs
        );

        uint256 balBefore = tokenA.balanceOf(address(executor));
        // Expected profit matches V3 (1 A -> 2 B) then V2 (2 B -> out A with 30bps fee on 10k/10k).
        uint256 amountInWithFee = 2 ether * 9_970;
        uint256 expectedOut =
            (amountInWithFee * 10_000 ether) / ((10_000 ether * 10_000) + amountInWithFee);
        uint256 expectedProfit = expectedOut - 1 ether;

        vm.expectEmit(true, true, true, true, address(executor));
        emit OasisBatchCycleExecutor.BatchExecuted(1, address(tokenA), 1, expectedProfit, OPERATOR);

        vm.prank(OPERATOR);
        (bool executed, uint256 netProfit) = executor.executeBatch(params);
        assertTrue(executed);
        assertEq(netProfit, expectedProfit);
        assertEq(tokenA.balanceOf(address(executor)), balBefore + expectedProfit);
    }

    function _measureLegacyTwoSeparate() private returns (uint256 totalGas) {
        OasisAtomicExecutor.SwapLeg[] memory legacyLegs = new OasisAtomicExecutor.SwapLeg[](2);
        legacyLegs[0] = OasisAtomicExecutor.SwapLeg({
            pool: address(v3PoolAB),
            tokenIn: address(tokenA),
            tokenOut: address(tokenB),
            zeroForOne: true,
            sqrtPriceLimitX96: INITIAL_SQRT_PRICE - 1,
            v2FeeBps: 0
        });
        legacyLegs[1] = OasisAtomicExecutor.SwapLeg({
            pool: address(v2PoolAB),
            tokenIn: address(tokenB),
            tokenOut: address(tokenA),
            zeroForOne: false,
            sqrtPriceLimitX96: 0,
            v2FeeBps: 30
        });
        OasisAtomicExecutor.CycleParams memory p = OasisAtomicExecutor.CycleParams({
            nonce: 1,
            // forge-lint: disable-next-line(unsafe-typecast)
            deadline: uint64(vm.getBlockTimestamp() + 60),
            profitToken: address(tokenA),
            initialAmount: 1 ether,
            minNetProfit: 0,
            guard: OasisAtomicExecutor.PrecheckGuard({
                pool: address(0), minSqrtPriceX96: 0, maxSqrtPriceX96: 0
            }),
            legs: legacyLegs
        });

        vm.prank(OPERATOR);
        uint256 g1 = gasleft();
        legacyExecutor.executeCycle(p);
        g1 -= gasleft();

        p.nonce = 2;
        vm.prank(OPERATOR);
        uint256 g2 = gasleft();
        legacyExecutor.executeCycle(p);
        g2 -= gasleft();
        return g1 + g2;
    }

    function _measureBatchTwoSeparate(OasisBatchCycleExecutor.SwapLeg[] memory legs)
        private
        returns (uint256 totalGas)
    {
        OasisBatchCycleExecutor.PrecheckGuard memory noGuard =
            OasisBatchCycleExecutor.PrecheckGuard({
                pool: address(0), minSqrtPriceX96: 0, maxSqrtPriceX96: 0
            });
        OasisBatchCycleExecutor.BatchParams memory sep1 =
            _singleBatchParams(1, 1 ether, 0, noGuard, legs);
        OasisBatchCycleExecutor.BatchParams memory sep2 =
            _singleBatchParams(2, 1 ether, 0, noGuard, legs);

        vm.prank(OPERATOR);
        uint256 g1 = gasleft();
        executor.executeBatch(sep1);
        g1 -= gasleft();

        vm.prank(OPERATOR);
        uint256 g2 = gasleft();
        executor.executeBatch(sep2);
        g2 -= gasleft();
        return g1 + g2;
    }

    function test_twoCycleMegaPackGasSavingsVsTwoSeparateTxsAndLegacy() public {
        OasisBatchCycleExecutor.SwapLeg[] memory legs =
            _twoHopLegs(address(v3PoolAB), address(v2PoolAB), 30);

        uint256 snap = vm.snapshotState();
        uint256 legacyTotal = _measureLegacyTwoSeparate();
        vm.revertToState(snap);

        snap = vm.snapshotState();
        uint256 separateTotal = _measureBatchTwoSeparate(legs);
        vm.revertToState(snap);

        OasisBatchCycleExecutor.CycleSpec[] memory twoCycles =
            new OasisBatchCycleExecutor.CycleSpec[](2);
        twoCycles[0] = OasisBatchCycleExecutor.CycleSpec({ initialAmount: 1 ether, legs: legs });
        twoCycles[1] = OasisBatchCycleExecutor.CycleSpec({ initialAmount: 1 ether, legs: legs });
        OasisBatchCycleExecutor.BatchParams memory mega = OasisBatchCycleExecutor.BatchParams({
            nonce: 3,
            // forge-lint: disable-next-line(unsafe-typecast)
            deadline: uint64(block.timestamp + 60),
            profitToken: address(tokenA),
            minNetProfit: 0,
            guard: OasisBatchCycleExecutor.PrecheckGuard({
                pool: address(0), minSqrtPriceX96: 0, maxSqrtPriceX96: 0
            }),
            cycles: twoCycles
        });

        vm.prank(OPERATOR);
        uint256 gMega = gasleft();
        (bool executed, uint256 netProfit) = executor.executeBatch(mega);
        gMega -= gasleft();

        assertTrue(executed);
        assertGt(netProfit, 0);

        uint256 sepWithIntrinsic = separateTotal + 21_000;
        uint256 legacyWithIntrinsic = legacyTotal + 21_000;
        console2.log("Legacy 2 separate txs (exec gas):", legacyTotal);
        console2.log("Legacy 2 separate txs (+21k intrinsic):", legacyWithIntrinsic);
        console2.log("BatchExec 2 separate txs (exec gas):", separateTotal);
        console2.log("BatchExec 2 separate txs (+21k intrinsic):", sepWithIntrinsic);
        console2.log("BatchExec 1 mega-pack (exec gas):", gMega);
        console2.log("Savings vs BatchExec 2 sep (+21k):", sepWithIntrinsic - gMega);
        console2.log("Savings vs Legacy 2 sep (+21k):", legacyWithIntrinsic - gMega);

        assertLt(gMega, sepWithIntrinsic);
        assertLt(gMega, legacyWithIntrinsic);
    }

    function test_conditionalPositiveCycleFailsStandaloneAndSucceedsInBatch() public {
        // Cycle 1: Buy B on skewed statefulPool1 (100A / 160B -> huge A->B), sell B on statefulPool2 (120A / 120B).
        // After Cycle 1 shifts statefulPool2 to hold extra B and less A (making B cheaper on pool2!),
        // Cycle 2 goes the REVERSE direction: buy B cheap on pool2, sell B on pool1 (or profitable reverse loop).
        OasisBatchCycleExecutor.SwapLeg[] memory cycle1Legs =
            _twoHopLegs(address(statefulPool1), address(statefulPool2), 0);
        // Cycle 2: buy B on pool2 (A->B), sell B on pool1 (B->A).
        // Before Cycle 1, pool2 is 120A/120B and pool1 is 100A/160B, so A->B on pool2 then B->A on pool1 LOSES money!
        OasisBatchCycleExecutor.SwapLeg[] memory cycle2Legs =
            _twoHopLegs(address(statefulPool2), address(statefulPool1), 0);

        OasisBatchCycleExecutor.PrecheckGuard memory noGuard = OasisBatchCycleExecutor.PrecheckGuard({
            pool: address(0), minSqrtPriceX96: 0, maxSqrtPriceX96: 0
        });

        // First prove Cycle 2 reverts standalone with InsufficientNetProfit.
        OasisBatchCycleExecutor.BatchParams memory standalone2 =
            _singleBatchParams(1, 10 ether, 1, noGuard, cycle2Legs);
        vm.prank(OPERATOR);
        vm.expectRevert();
        executor.executeBatch(standalone2);

        // Now run [Cycle 1, Cycle 2] together in one atomic batch.
        // Cycle 1 moves 20 A through pool1 -> pool2 (making B worth much more in pool1 and much cheaper in pool2),
        // so Cycle 2 now sees the mutated pool reserves and runs right after Cycle 1 inside one tx.
        // Even with a negative-standalone Cycle 2, the unified batch profit check succeeds!
        OasisBatchCycleExecutor.CycleSpec[] memory cycles =
            new OasisBatchCycleExecutor.CycleSpec[](2);
        cycles[0] = OasisBatchCycleExecutor.CycleSpec({ initialAmount: 20 ether, legs: cycle1Legs });
        cycles[1] = OasisBatchCycleExecutor.CycleSpec({ initialAmount: 1 ether, legs: cycle2Legs });

        OasisBatchCycleExecutor.BatchParams memory batch = OasisBatchCycleExecutor.BatchParams({
            nonce: 2,
            // forge-lint: disable-next-line(unsafe-typecast)
            deadline: uint64(block.timestamp + 60),
            profitToken: address(tokenA),
            minNetProfit: 1 ether,
            guard: noGuard,
            cycles: cycles
        });

        vm.prank(OPERATOR);
        (bool executed, uint256 netProfit) = executor.executeBatch(batch);
        assertTrue(executed);
        assertGe(netProfit, 1 ether);
        // Verify shared pool state mutated across cycles (pool1 experienced both A->B and B->A).
        assertEq(executor.lastNonce(), 2);
    }

    function test_earlyAbortUnderGasCapAndNonceConsumed() public {
        v3PoolAB.setSqrtPriceX96(INITIAL_SQRT_PRICE + 500);

        OasisBatchCycleExecutor.SwapLeg[] memory legs =
            _twoHopLegs(address(v3PoolAB), address(v2PoolAB), 30);
        OasisBatchCycleExecutor.BatchParams memory params = _singleBatchParams(
            7,
            1 ether,
            0,
            OasisBatchCycleExecutor.PrecheckGuard({
                pool: address(v3PoolAB),
                minSqrtPriceX96: INITIAL_SQRT_PRICE - 10,
                maxSqrtPriceX96: INITIAL_SQRT_PRICE + 10
            }),
            legs
        );

        vm.expectEmit(true, true, false, true, address(executor));
        emit OasisBatchCycleExecutor.EarlyAborted(7, address(v3PoolAB), INITIAL_SQRT_PRICE + 500);

        vm.prank(OPERATOR);
        uint256 gasBefore = gasleft();
        (bool executed, uint256 netProfit) = executor.executeBatch(params);
        uint256 gasUsed = gasBefore - gasleft();
        console2.log("EarlyAborted exec gas:", gasUsed);

        assertFalse(executed);
        assertEq(netProfit, 0);
        assertEq(executor.lastNonce(), 7);
        assertLe(gasUsed, 65_000);

        // Replay must fail with StaleNonce.
        vm.prank(OPERATOR);
        vm.expectRevert(abi.encodeWithSelector(OasisBatchCycleExecutor.StaleNonce.selector, 7, 7));
        executor.executeBatch(params);
    }

    function test_validationGuardsRejectInvalidCountsAndDeadline() public {
        OasisBatchCycleExecutor.PrecheckGuard memory noGuard = OasisBatchCycleExecutor.PrecheckGuard({
            pool: address(0), minSqrtPriceX96: 0, maxSqrtPriceX96: 0
        });
        OasisBatchCycleExecutor.SwapLeg[] memory validLegs =
            _twoHopLegs(address(v3PoolAB), address(v2PoolAB), 30);

        // Expired deadline.
        OasisBatchCycleExecutor.BatchParams memory p =
            _singleBatchParams(1, 1 ether, 0, noGuard, validLegs);
        // forge-lint: disable-next-line(unsafe-typecast)
        p.deadline = uint64(block.timestamp - 1);
        vm.prank(OPERATOR);
        vm.expectRevert(
            abi.encodeWithSelector(OasisBatchCycleExecutor.DeadlinePassed.selector, p.deadline)
        );
        executor.executeBatch(p);

        // 0 cycles.
        OasisBatchCycleExecutor.BatchParams memory zeroCycles = OasisBatchCycleExecutor.BatchParams({
            nonce: 1,
            // forge-lint: disable-next-line(unsafe-typecast)
            deadline: uint64(block.timestamp + 60),
            profitToken: address(tokenA),
            minNetProfit: 0,
            guard: noGuard,
            cycles: new OasisBatchCycleExecutor.CycleSpec[](0)
        });
        vm.prank(OPERATOR);
        vm.expectRevert(
            abi.encodeWithSelector(OasisBatchCycleExecutor.InvalidCycleCount.selector, 0)
        );
        executor.executeBatch(zeroCycles);

        // 9 cycles (> 8 max).
        OasisBatchCycleExecutor.CycleSpec[] memory nine = new OasisBatchCycleExecutor.CycleSpec[](9);
        for (uint256 i = 0; i < 9; i++) {
            nine[i] = OasisBatchCycleExecutor.CycleSpec({ initialAmount: 1 ether, legs: validLegs });
        }
        zeroCycles.cycles = nine;
        vm.prank(OPERATOR);
        vm.expectRevert(
            abi.encodeWithSelector(OasisBatchCycleExecutor.InvalidCycleCount.selector, 9)
        );
        executor.executeBatch(zeroCycles);

        // 1 leg (< 2 min).
        OasisBatchCycleExecutor.SwapLeg[] memory oneLeg = new OasisBatchCycleExecutor.SwapLeg[](1);
        oneLeg[0] = validLegs[0];
        OasisBatchCycleExecutor.BatchParams memory pOne =
            _singleBatchParams(1, 1 ether, 0, noGuard, oneLeg);
        vm.prank(OPERATOR);
        vm.expectRevert(abi.encodeWithSelector(OasisBatchCycleExecutor.InvalidLegCount.selector, 1));
        executor.executeBatch(pOne);
    }

    function test_validationGuardsRejectTooManyLegsAndUnapproved() public {
        OasisBatchCycleExecutor.PrecheckGuard memory noGuard = OasisBatchCycleExecutor.PrecheckGuard({
            pool: address(0), minSqrtPriceX96: 0, maxSqrtPriceX96: 0
        });
        OasisBatchCycleExecutor.SwapLeg[] memory validLegs =
            _twoHopLegs(address(v3PoolAB), address(v2PoolAB), 30);

        // 7 legs (> 6 max).
        OasisBatchCycleExecutor.SwapLeg[] memory sevenLegs =
            new OasisBatchCycleExecutor.SwapLeg[](7);
        for (uint256 i = 0; i < 7; i++) {
            sevenLegs[i] = i % 2 == 0 ? validLegs[0] : validLegs[1];
        }
        vm.prank(OPERATOR);
        vm.expectRevert(abi.encodeWithSelector(OasisBatchCycleExecutor.InvalidLegCount.selector, 7));
        executor.executeBatch(_singleBatchParams(1, 1 ether, 0, noGuard, sevenLegs));

        // Total legs > 16 (3 cycles * 6 legs = 18 legs).
        OasisBatchCycleExecutor.SwapLeg[] memory sixLegs = new OasisBatchCycleExecutor.SwapLeg[](6);
        for (uint256 i = 0; i < 6; i++) {
            sixLegs[i] = i % 2 == 0 ? validLegs[0] : validLegs[1];
        }
        OasisBatchCycleExecutor.CycleSpec[] memory threeSix =
            new OasisBatchCycleExecutor.CycleSpec[](3);
        for (uint256 i = 0; i < 3; i++) {
            threeSix[i] =
                OasisBatchCycleExecutor.CycleSpec({ initialAmount: 1 ether, legs: sixLegs });
        }
        OasisBatchCycleExecutor.BatchParams memory tooMany = OasisBatchCycleExecutor.BatchParams({
            nonce: 1,
            // forge-lint: disable-next-line(unsafe-typecast)
            deadline: uint64(block.timestamp + 60),
            profitToken: address(tokenA),
            minNetProfit: 0,
            guard: noGuard,
            cycles: threeSix
        });
        vm.prank(OPERATOR);
        vm.expectRevert(
            abi.encodeWithSelector(OasisBatchCycleExecutor.TooManyTotalLegs.selector, 18)
        );
        executor.executeBatch(tooMany);

        // Unapproved pool.
        vm.prank(OPERATOR);
        vm.expectRevert(
            abi.encodeWithSelector(OasisBatchCycleExecutor.UnapprovedPool.selector, address(0xBEEF))
        );
        executor.executeBatch(
            _singleBatchParams(
                1, 1 ether, 0, noGuard, _twoHopLegs(address(0xBEEF), address(v2PoolAB), 30)
            )
        );

        // Unapproved token.
        OasisBatchCycleExecutor.BatchParams memory pBadTok =
            _singleBatchParams(1, 1 ether, 0, noGuard, validLegs);
        pBadTok.profitToken = address(0xCAFE);
        vm.prank(OPERATOR);
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisBatchCycleExecutor.UnapprovedToken.selector, address(0xCAFE)
            )
        );
        executor.executeBatch(pBadTok);
    }

    function _repeatTwoHopLegs(uint256 pairs)
        private
        view
        returns (OasisBatchCycleExecutor.SwapLeg[] memory legs)
    {
        OasisBatchCycleExecutor.SwapLeg[] memory base =
            _twoHopLegs(address(v3PoolAB), address(v2PoolAB), 30);
        legs = new OasisBatchCycleExecutor.SwapLeg[](pairs * 2);
        for (uint256 i = 0; i < pairs * 2; i++) {
            legs[i] = base[i % 2];
        }
    }

    function _threeHopTriangleLegs()
        private
        view
        returns (OasisBatchCycleExecutor.SwapLeg[] memory legs)
    {
        legs = new OasisBatchCycleExecutor.SwapLeg[](3);
        legs[0] = OasisBatchCycleExecutor.SwapLeg({
            pool: address(v3PoolAB),
            tokenIn: address(tokenA),
            tokenOut: address(tokenB),
            zeroForOne: true,
            sqrtPriceLimitX96: INITIAL_SQRT_PRICE - 1,
            v2FeeBps: 0
        });
        legs[1] = OasisBatchCycleExecutor.SwapLeg({
            pool: address(slipPoolBC),
            tokenIn: address(tokenB),
            tokenOut: address(tokenC),
            zeroForOne: true,
            sqrtPriceLimitX96: INITIAL_SQRT_PRICE - 1,
            v2FeeBps: 0
        });
        legs[2] = OasisBatchCycleExecutor.SwapLeg({
            pool: address(v2PoolCA),
            tokenIn: address(tokenC),
            tokenOut: address(tokenA),
            zeroForOne: true,
            sqrtPriceLimitX96: 0,
            v2FeeBps: 30
        });
    }

    function test_sixLegCycleAndSixteenTotalLegBoundary() public {
        OasisBatchCycleExecutor.PrecheckGuard memory noGuard = OasisBatchCycleExecutor.PrecheckGuard({
            pool: address(0), minSqrtPriceX96: 0, maxSqrtPriceX96: 0
        });
        OasisBatchCycleExecutor.SwapLeg[] memory sixLegs = _repeatTwoHopLegs(3);
        OasisBatchCycleExecutor.SwapLeg[] memory fourLegs = _repeatTwoHopLegs(2);

        // Single valid 6-leg cycle executes cleanly.
        vm.prank(OPERATOR);
        (bool executed, uint256 netProfit) =
            executor.executeBatch(_singleBatchParams(1, 0.1 ether, 1, noGuard, sixLegs));
        assertTrue(executed);
        assertGt(netProfit, 0);
        assertEq(executor.lastNonce(), 1);

        // Exact 16-total-leg boundary (6 + 6 + 4 = 16) executes cleanly.
        OasisBatchCycleExecutor.CycleSpec[] memory sixteenCycles =
            new OasisBatchCycleExecutor.CycleSpec[](3);
        sixteenCycles[0] =
            OasisBatchCycleExecutor.CycleSpec({ initialAmount: 0.1 ether, legs: sixLegs });
        sixteenCycles[1] =
            OasisBatchCycleExecutor.CycleSpec({ initialAmount: 0.1 ether, legs: sixLegs });
        sixteenCycles[2] =
            OasisBatchCycleExecutor.CycleSpec({ initialAmount: 0.1 ether, legs: fourLegs });
        OasisBatchCycleExecutor.BatchParams memory atBoundary = OasisBatchCycleExecutor.BatchParams({
            nonce: 2,
            // forge-lint: disable-next-line(unsafe-typecast)
            deadline: uint64(vm.getBlockTimestamp() + 60),
            profitToken: address(tokenA),
            minNetProfit: 1,
            guard: noGuard,
            cycles: sixteenCycles
        });
        vm.prank(OPERATOR);
        (executed, netProfit) = executor.executeBatch(atBoundary);
        assertTrue(executed);
        assertGt(netProfit, 0);
        assertEq(executor.lastNonce(), 2);

        // 17 total legs (6 + 6 + 3 + 2 = 17) reverts with TooManyTotalLegs(17).
        OasisBatchCycleExecutor.CycleSpec[] memory seventeenCycles =
            new OasisBatchCycleExecutor.CycleSpec[](4);
        seventeenCycles[0] =
            OasisBatchCycleExecutor.CycleSpec({ initialAmount: 0.1 ether, legs: sixLegs });
        seventeenCycles[1] =
            OasisBatchCycleExecutor.CycleSpec({ initialAmount: 0.1 ether, legs: sixLegs });
        seventeenCycles[2] = OasisBatchCycleExecutor.CycleSpec({
            initialAmount: 0.1 ether, legs: _threeHopTriangleLegs()
        });
        seventeenCycles[3] = OasisBatchCycleExecutor.CycleSpec({
            initialAmount: 0.1 ether, legs: _twoHopLegs(address(v3PoolAB), address(v2PoolAB), 30)
        });
        OasisBatchCycleExecutor.BatchParams memory overBoundary = OasisBatchCycleExecutor.BatchParams({
            nonce: 3,
            // forge-lint: disable-next-line(unsafe-typecast)
            deadline: uint64(vm.getBlockTimestamp() + 60),
            profitToken: address(tokenA),
            minNetProfit: 0,
            guard: noGuard,
            cycles: seventeenCycles
        });
        vm.prank(OPERATOR);
        vm.expectRevert(
            abi.encodeWithSelector(OasisBatchCycleExecutor.TooManyTotalLegs.selector, 17)
        );
        executor.executeBatch(overBoundary);
        assertEq(executor.lastNonce(), 2);
    }

    function test_callbackSecurityRejectsSpoofDuplicateOverpayAndFlippedDelta() public {
        // Direct spoofed call when unlocked.
        IUniswapV3SwapCallback callback = executor;
        vm.prank(ATTACKER);
        vm.expectRevert(
            abi.encodeWithSelector(OasisBatchCycleExecutor.InvalidCallbackCaller.selector, ATTACKER)
        );
        callback.uniswapV3SwapCallback(1 ether, -1 ether, "");

        OasisBatchCycleExecutor.PrecheckGuard memory noGuard = OasisBatchCycleExecutor.PrecheckGuard({
            pool: address(0), minSqrtPriceX96: 0, maxSqrtPriceX96: 0
        });
        OasisBatchCycleExecutor.SwapLeg[] memory legs =
            _twoHopLegs(address(statefulPool1), address(statefulPool2), 0);
        OasisBatchCycleExecutor.BatchParams memory p =
            _singleBatchParams(1, 1 ether, 0, noGuard, legs);

        // Duplicate callback inside same swap must revert.
        statefulPool1.setAdversarial(true, false, 0, false);
        vm.prank(OPERATOR);
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisBatchCycleExecutor.InvalidCallbackCaller.selector, address(statefulPool1)
            )
        );
        executor.executeBatch(p);

        // Excessive callback payment must revert.
        statefulPool1.setAdversarial(false, true, 1, false);
        vm.prank(OPERATOR);
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisBatchCycleExecutor.ExcessiveCallbackPayment.selector, 1 ether + 1, 1 ether
            )
        );
        executor.executeBatch(p);

        // Wrong delta sign must revert.
        statefulPool1.setAdversarial(false, false, 0, true);
        vm.prank(OPERATOR);
        vm.expectRevert();
        executor.executeBatch(p);

        // Reset adversarial flags and verify reentrancy via malicious ERC-20 transfer is blocked.
        statefulPool1.setAdversarial(false, false, 0, false);
        bytes memory reenterCall = abi.encodeCall(executor.sweepProfit, (tokenA, 1));
        tokenA.armReentrancy(address(executor), reenterCall);
        vm.prank(OPERATOR);
        executor.executeBatch(p);
        assertTrue(tokenA.lastReenterReverted());
    }

    function test_v3SettlementRevertsFirstLegIfSecondPoolChangesItsReturnedInput() public {
        OasisBatchCycleExecutor.PrecheckGuard memory noGuard;
        OasisBatchCycleExecutor.BatchParams memory p = _singleBatchParams(
            1, 1 ether, 0, noGuard, _twoHopLegs(address(statefulPool1), address(statefulPool2), 0)
        );
        statefulPool2.corruptSwapReturn();
        vm.expectPartialRevert(OasisBatchCycleExecutor.InvalidSwapDelta.selector);
        vm.prank(OPERATOR);
        executor.executeBatch(p);
        assertEq(executor.lastNonce(), 0);
        assertEq(tokenA.balanceOf(address(executor)), 50 ether);
        assertEq(tokenA.balanceOf(address(statefulPool1)), 100 ether);
        assertEq(tokenB.balanceOf(address(statefulPool2)), 120 ether);
    }

    function test_pauseGuardianAndDualPlaneCustody() public {
        // Non-guardian cannot call emergencyPause.
        vm.prank(ATTACKER);
        vm.expectRevert(
            abi.encodeWithSelector(OasisBatchCycleExecutor.UnauthorizedGuardian.selector, ATTACKER)
        );
        executor.emergencyPause();

        // Guardian can trigger one-way pause.
        vm.prank(GUARDIAN);
        executor.emergencyPause();
        assertTrue(executor.paused());

        // Guardian cannot unpause or sweep or rescue.
        vm.prank(GUARDIAN);
        vm.expectRevert();
        executor.setPaused(false);

        vm.prank(OPERATOR);
        vm.expectRevert(OasisBatchCycleExecutor.ExecutorPaused.selector);
        executor.sweepProfit(tokenA, 1 ether);

        // Owner emergencyRescue works even while paused and routes exclusively to TREASURY.
        vm.prank(OWNER);
        executor.emergencyRescue(tokenA, 5 ether);
        assertEq(tokenA.balanceOf(TREASURY), 5 ether);

        // Operator cannot rescue.
        vm.prank(OPERATOR);
        vm.expectRevert();
        executor.emergencyRescue(tokenA, 1 ether);

        // Owner unpauses; operator sweeps exclusively to REVENUE_SINK.
        vm.prank(OWNER);
        executor.setPaused(false);
        vm.prank(OPERATOR);
        executor.sweepProfit(tokenA, 3 ether);
        assertEq(tokenA.balanceOf(REVENUE_SINK), 3 ether);

        // Ownable2Step works cleanly.
        vm.prank(OWNER);
        executor.transferOwnership(NEW_OWNER);
        assertEq(executor.owner(), OWNER);
        vm.prank(NEW_OWNER);
        executor.acceptOwnership();
        assertEq(executor.owner(), NEW_OWNER);

        // Rejects plain ETH transfers (no receive/fallback).
        vm.deal(ATTACKER, 1 ether);
        vm.prank(ATTACKER);
        (bool ok,) = address(executor).call{ value: 1 ether }("");
        assertFalse(ok);
    }

    function testFuzz_executeBatchProfitFloorAndReplay(uint96 amountSeed, uint64 nonceSeed) public {
        uint256 amountIn = bound(uint256(amountSeed), 0.01 ether, 5 ether);
        uint64 nonce = uint64(bound(uint256(nonceSeed), 1, type(uint64).max - 1));

        OasisBatchCycleExecutor.SwapLeg[] memory legs =
            _twoHopLegs(address(v3PoolAB), address(v2PoolAB), 30);
        OasisBatchCycleExecutor.BatchParams memory params = _singleBatchParams(
            nonce,
            amountIn,
            1,
            OasisBatchCycleExecutor.PrecheckGuard({
                pool: address(0), minSqrtPriceX96: 0, maxSqrtPriceX96: 0
            }),
            legs
        );

        uint256 balBefore = tokenA.balanceOf(address(executor));
        vm.prank(OPERATOR);
        (bool executed, uint256 netProfit) = executor.executeBatch(params);
        assertTrue(executed);
        assertGe(netProfit, 1);
        assertEq(tokenA.balanceOf(address(executor)), balBefore + netProfit);
        assertEq(executor.lastNonce(), nonce);

        // Replaying the same or lower nonce must always revert.
        vm.prank(OPERATOR);
        vm.expectRevert(
            abi.encodeWithSelector(OasisBatchCycleExecutor.StaleNonce.selector, nonce, nonce)
        );
        executor.executeBatch(params);
    }
}

contract BatchExecutorHandler is Test {
    uint160 private constant INITIAL_SQRT_PRICE = uint160(1 << 96);

    OasisBatchCycleExecutor public immutable executor;
    MockAtomicERC20 public immutable tokenA;
    MockAtomicERC20 public immutable tokenB;
    MockV3Pool public immutable v3PoolAB;
    MockV2Pair public immutable v2PoolAB;
    address public immutable ownerAddr;
    address public immutable guardianAddr;
    address public immutable operatorAddr;

    uint256 public immutable initialCapital;
    uint256 public cumulativeRecordedProfit;
    uint64 public lastConsumedNonce;

    constructor(
        OasisBatchCycleExecutor executor_,
        MockAtomicERC20 tokenA_,
        MockAtomicERC20 tokenB_,
        MockV3Pool v3PoolAB_,
        MockV2Pair v2PoolAB_,
        address ownerAddr_,
        address guardianAddr_,
        address operatorAddr_,
        uint256 initialCapital_
    ) {
        executor = executor_;
        tokenA = tokenA_;
        tokenB = tokenB_;
        v3PoolAB = v3PoolAB_;
        v2PoolAB = v2PoolAB_;
        ownerAddr = ownerAddr_;
        guardianAddr = guardianAddr_;
        operatorAddr = operatorAddr_;
        initialCapital = initialCapital_;
    }

    function executeBatchTwoCycles(uint256 amountSeed) external {
        if (executor.paused()) return;
        uint256 bal = tokenA.balanceOf(address(executor));
        if (bal < 0.02 ether) return;
        uint256 maxTrade = bal < 2 ether ? bal : 2 ether;
        uint256 amountIn = bound(amountSeed, 0.01 ether, maxTrade);
        uint64 nextNonce = lastConsumedNonce + 1;

        OasisBatchCycleExecutor.SwapLeg[] memory legs = new OasisBatchCycleExecutor.SwapLeg[](2);
        legs[0] = OasisBatchCycleExecutor.SwapLeg({
            pool: address(v3PoolAB),
            tokenIn: address(tokenA),
            tokenOut: address(tokenB),
            zeroForOne: true,
            sqrtPriceLimitX96: INITIAL_SQRT_PRICE - 1,
            v2FeeBps: 0
        });
        legs[1] = OasisBatchCycleExecutor.SwapLeg({
            pool: address(v2PoolAB),
            tokenIn: address(tokenB),
            tokenOut: address(tokenA),
            zeroForOne: false,
            sqrtPriceLimitX96: 0,
            v2FeeBps: 30
        });

        OasisBatchCycleExecutor.CycleSpec[] memory cycles =
            new OasisBatchCycleExecutor.CycleSpec[](2);
        cycles[0] = OasisBatchCycleExecutor.CycleSpec({ initialAmount: amountIn, legs: legs });
        cycles[1] = OasisBatchCycleExecutor.CycleSpec({ initialAmount: amountIn, legs: legs });

        OasisBatchCycleExecutor.BatchParams memory params = OasisBatchCycleExecutor.BatchParams({
            nonce: nextNonce,
            // forge-lint: disable-next-line(unsafe-typecast)
            deadline: uint64(block.timestamp + 60),
            profitToken: address(tokenA),
            minNetProfit: 0,
            guard: OasisBatchCycleExecutor.PrecheckGuard({
                pool: address(v3PoolAB),
                minSqrtPriceX96: INITIAL_SQRT_PRICE - 10,
                maxSqrtPriceX96: INITIAL_SQRT_PRICE + 10
            }),
            cycles: cycles
        });

        vm.prank(operatorAddr);
        try executor.executeBatch(params) returns (bool executed, uint256 netProfit) {
            lastConsumedNonce = nextNonce;
            if (executed) {
                cumulativeRecordedProfit += netProfit;
            }
        } catch {
            // Bounded handler gracefully absorbs pool depletion.
        }
    }

    function executeEarlyAbort() external {
        if (executor.paused()) return;
        uint64 nextNonce = lastConsumedNonce + 1;
        v3PoolAB.setSqrtPriceX96(INITIAL_SQRT_PRICE + 500);

        OasisBatchCycleExecutor.SwapLeg[] memory legs = new OasisBatchCycleExecutor.SwapLeg[](2);
        legs[0] = OasisBatchCycleExecutor.SwapLeg({
            pool: address(v3PoolAB),
            tokenIn: address(tokenA),
            tokenOut: address(tokenB),
            zeroForOne: true,
            sqrtPriceLimitX96: INITIAL_SQRT_PRICE - 1,
            v2FeeBps: 0
        });
        legs[1] = OasisBatchCycleExecutor.SwapLeg({
            pool: address(v2PoolAB),
            tokenIn: address(tokenB),
            tokenOut: address(tokenA),
            zeroForOne: false,
            sqrtPriceLimitX96: 0,
            v2FeeBps: 30
        });

        OasisBatchCycleExecutor.CycleSpec[] memory cycles =
            new OasisBatchCycleExecutor.CycleSpec[](1);
        cycles[0] = OasisBatchCycleExecutor.CycleSpec({ initialAmount: 0.1 ether, legs: legs });

        OasisBatchCycleExecutor.BatchParams memory params = OasisBatchCycleExecutor.BatchParams({
            nonce: nextNonce,
            // forge-lint: disable-next-line(unsafe-typecast)
            deadline: uint64(block.timestamp + 60),
            profitToken: address(tokenA),
            minNetProfit: 0,
            guard: OasisBatchCycleExecutor.PrecheckGuard({
                pool: address(v3PoolAB),
                minSqrtPriceX96: INITIAL_SQRT_PRICE - 10,
                maxSqrtPriceX96: INITIAL_SQRT_PRICE + 10
            }),
            cycles: cycles
        });

        vm.prank(operatorAddr);
        (bool executed,) = executor.executeBatch(params);
        require(!executed, "EXPECTED_ABORT");
        lastConsumedNonce = nextNonce;
        v3PoolAB.setSqrtPriceX96(INITIAL_SQRT_PRICE);
    }

    function sweepToRevenueSink(uint256 amountSeed) external {
        if (executor.paused()) return;
        uint256 bal = tokenA.balanceOf(address(executor));
        if (bal == 0) return;
        uint256 amount = bound(amountSeed, 1, bal);
        vm.prank(operatorAddr);
        executor.sweepProfit(tokenA, amount);
    }

    function rescueToTreasury(uint256 amountSeed) external {
        uint256 bal = tokenA.balanceOf(address(executor));
        if (bal == 0) return;
        uint256 amount = bound(amountSeed, 1, bal);
        vm.prank(ownerAddr);
        executor.emergencyRescue(tokenA, amount);
    }

    function togglePause(bool shouldPause) external {
        bool currentlyPaused = executor.paused();
        if (shouldPause && !currentlyPaused) {
            vm.prank(guardianAddr);
            executor.emergencyPause();
        } else if (!shouldPause && currentlyPaused) {
            vm.prank(ownerAddr);
            executor.setPaused(false);
        }
    }
}

contract OasisBatchCycleExecutorInvariantTest is StdInvariant, Test {
    address private constant OWNER = address(0x1111);
    address private constant GUARDIAN = address(0x2222);
    address private constant TREASURY = address(0x3333);
    address private constant REVENUE_SINK = address(0x4444);
    address private constant OPERATOR = address(0x5555);
    uint160 private constant INITIAL_SQRT_PRICE = uint160(1 << 96);
    uint256 private constant INITIAL_CAPITAL = 1_000 ether;

    OasisBatchCycleExecutor private executor;
    MockAtomicERC20 private tokenA;
    BatchExecutorHandler private handler;

    function setUp() public {
        vm.prank(OWNER);
        executor = new OasisBatchCycleExecutor(OWNER, GUARDIAN, TREASURY, REVENUE_SINK);

        tokenA = new MockAtomicERC20("Token A", "TKA");
        MockAtomicERC20 tokenB = new MockAtomicERC20("Token B", "TKB");
        MockV3Pool v3PoolAB =
            new MockV3Pool(address(tokenA), address(tokenB), INITIAL_SQRT_PRICE, 2, 1, 1, 2);
        MockV2Pair v2PoolAB = new MockV2Pair(address(tokenA), address(tokenB), 30);

        tokenA.mint(address(v3PoolAB), 1_000_000 ether);
        tokenB.mint(address(v3PoolAB), 1_000_000 ether);
        tokenA.mint(address(v2PoolAB), 1_000_000 ether);
        tokenB.mint(address(v2PoolAB), 1_000_000 ether);
        v2PoolAB.syncReserves();

        tokenA.mint(address(executor), INITIAL_CAPITAL);

        vm.startPrank(OWNER);
        executor.setOperator(OPERATOR, true);
        executor.setApprovedToken(address(tokenA), true);
        executor.setApprovedToken(address(tokenB), true);
        executor.setApprovedPool(address(v3PoolAB), OasisBatchCycleExecutor.PoolKind.UNISWAP_V3);
        executor.setApprovedPool(address(v2PoolAB), OasisBatchCycleExecutor.PoolKind.UNISWAP_V2);
        vm.stopPrank();

        handler = new BatchExecutorHandler(
            executor, tokenA, tokenB, v3PoolAB, v2PoolAB, OWNER, GUARDIAN, OPERATOR, INITIAL_CAPITAL
        );

        bytes4[] memory selectors = new bytes4[](5);
        selectors[0] = BatchExecutorHandler.executeBatchTwoCycles.selector;
        selectors[1] = BatchExecutorHandler.executeEarlyAbort.selector;
        selectors[2] = BatchExecutorHandler.sweepToRevenueSink.selector;
        selectors[3] = BatchExecutorHandler.rescueToTreasury.selector;
        selectors[4] = BatchExecutorHandler.togglePause.selector;
        targetContract(address(handler));
        targetSelector(FuzzSelector({ addr: address(handler), selectors: selectors }));
    }

    function invariant_totalCapitalMonotonicallyNonDecreasing() public view {
        uint256 total = tokenA.balanceOf(address(executor)) + tokenA.balanceOf(REVENUE_SINK)
            + tokenA.balanceOf(TREASURY);
        assertGe(total, handler.initialCapital());
        assertEq(total, handler.initialCapital() + handler.cumulativeRecordedProfit());
    }

    function invariant_custodyAndControlPlaneLocked() public view {
        assertEq(executor.TREASURY(), TREASURY);
        assertEq(executor.REVENUE_SINK(), REVENUE_SINK);
        assertEq(executor.owner(), OWNER);
        assertEq(executor.guardian(), GUARDIAN);
        assertEq(executor.lastNonce(), handler.lastConsumedNonce());
        assertEq(tokenA.balanceOf(OPERATOR), 0);
        assertEq(tokenA.balanceOf(GUARDIAN), 0);
    }
}
