// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.26;

import { Test } from "forge-std/Test.sol";
import {
    IReactor,
    InputToken,
    OasisIntentVault,
    OutputToken,
    ResolvedOrder,
    SignedOrder
} from "../src/OasisIntentVault.sol";
import { MockUniswapXReactor, MockVaultERC20 } from "./OasisIntentVault.t.sol";

contract OasisIntentVaultDispatchTest is Test {
    address private constant OPERATOR = address(0x5555);
    address private constant SWAPPER = address(0x6666);

    OasisIntentVault private vault;
    MockUniswapXReactor private reactor;
    MockVaultERC20 private input;
    bool private rejectPayout;
    bytes private reentryError;

    function setUp() public {
        vault = new OasisIntentVault(address(this), address(1), address(this), address(2));
        reactor = new MockUniswapXReactor();
        input = new MockVaultERC20("Input", "IN", 18);
        input.mint(address(reactor), 1 ether);
        vault.setFillerOperator(OPERATOR);
        vault.setReactorAllowed(address(reactor), true);
    }

    // The treasury is also the owner, so only the lock prevents a nested sweep.
    receive() external payable {
        require(!rejectPayout, "REJECT_PAYOUT");
        try vault.sweepNative(address(this), 1) { }
        catch (bytes memory reason) {
            reentryError = reason;
        }
    }

    function test_nativeSweepPreservesFailureAndBlocksTreasuryReentry() public {
        vm.deal(address(vault), 2 ether);
        uint256 initialBalance = address(this).balance;
        rejectPayout = true;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisIntentVault.NativeTransferFailed.selector, address(this), 1 ether
            )
        );
        vm.prank(OPERATOR);
        vault.sweepNative(address(this), 1 ether);
        assertEq(address(vault).balance, 2 ether);

        rejectPayout = false;
        vm.prank(OPERATOR);
        vault.sweepNative(address(this), 1 ether);
        assertEq(reentryError, abi.encodeWithSelector(OasisIntentVault.ReentrantCall.selector));
        assertEq(address(this).balance, initialBalance + 1 ether);
        assertEq(address(vault).balance, 1 ether);
    }

    function test_singleAndBatchRejectNonCanonicalCalldata() public {
        (bytes memory single, bytes memory batch) = _canonicalCalls();

        vm.startPrank(OPERATOR);
        vm.expectRevert(OasisIntentVault.InvalidReactorCalldata.selector);
        vault.executeReactorFill(_plan(), bytes.concat(single, hex"01"));
        vm.expectRevert(OasisIntentVault.InvalidReactorCalldata.selector);
        vault.executeReactorFill(_plan(), bytes.concat(batch, bytes32(0)));
        // The signature ends in ABI padding just before the dynamic callback length word.
        single[single.length - abi.encode(_plan().steps).length - 33] = 0x01;
        vm.expectRevert(OasisIntentVault.InvalidReactorCalldata.selector);
        vault.executeReactorFill(_plan(), single);
        vm.stopPrank();
        assertEq(input.balanceOf(address(reactor)), 1 ether);
    }

    function test_reactorReceivesExactSignedOrdersAndBubblesFailures() public {
        (bytes memory single, bytes memory batch) = _canonicalCalls();
        bytes memory reason = hex"deadbeef010203";

        vm.mockCallRevert(address(reactor), 0, single, "");
        vm.mockCallRevert(address(reactor), 0, batch, reason);
        vm.startPrank(OPERATOR);
        vm.expectCall(address(reactor), 0, single, 1);
        vm.expectRevert(OasisIntentVault.ReactorCallFailed.selector);
        vault.executeReactorFill(_plan(), single);
        vm.expectCall(address(reactor), 0, batch, 1);
        vm.expectRevert(reason);
        vault.executeReactorFill(_plan(), batch);
        vm.stopPrank();
    }

    function test_emptyBatchRejectedBeforeCallingReactor() public {
        OasisIntentVault.ReactorFillPlan memory plan = _plan();
        bytes memory data = abi.encodeCall(
            IReactor.executeBatchWithCallback, (new SignedOrder[](0), abi.encode(plan.steps))
        );
        vm.expectCall(address(reactor), data, 0);
        vm.expectRevert(OasisIntentVault.InvalidReactorCalldata.selector);
        vm.prank(OPERATOR);
        vault.executeReactorFill(plan, data);
    }

    function test_invalidCallbackRejectedBeforeReactorAndNoCodeCannotSettle() public {
        OasisIntentVault.ReactorFillPlan memory plan = _plan();
        SignedOrder memory order = _order(new OutputToken[](0));
        bytes memory data = abi.encodeCall(IReactor.executeWithCallback, (order, hex"00"));
        vm.expectCall(address(reactor), data, 0);
        vm.expectRevert(OasisIntentVault.InvalidCallbackData.selector);
        vm.prank(OPERATOR);
        vault.executeReactorFill(plan, data);

        plan.reactor = address(0x1234);
        vault.setReactorAllowed(plan.reactor, true);
        vm.expectRevert(OasisIntentVault.ReactorCallbackNotInvoked.selector);
        vm.prank(OPERATOR);
        vault.executeReactorFill(
            plan, abi.encodeCall(IReactor.executeWithCallback, (order, abi.encode(plan.steps)))
        );
    }

    function test_outputTokenBoundCountsOnlyDistinctNonZeroAmounts() public {
        OutputToken[] memory outputs = new OutputToken[](6);
        for (uint256 i; i < 5; ++i) {
            MockVaultERC20 token = new MockVaultERC20("Output", "OUT", 6);
            token.mint(address(vault), 3);
            outputs[i] = OutputToken({ token: address(token), amount: 1, recipient: SWAPPER });
        }
        outputs[5] = OutputToken({ token: outputs[3].token, amount: 2, recipient: SWAPPER });
        vm.expectRevert(abi.encodeWithSelector(OasisIntentVault.TooManyOutputTokens.selector, 5));
        _fill(outputs);
        assertEq(input.balanceOf(address(reactor)), 1 ether);

        outputs[4].amount = 0;
        outputs[4].recipient = address(0);
        vm.expectRevert(OasisIntentVault.ZeroAddress.selector);
        _fill(outputs);
        outputs[4].recipient = SWAPPER;
        _fill(outputs);
        for (uint256 i; i < 5; ++i) {
            MockVaultERC20 token = MockVaultERC20(outputs[i].token);
            assertEq(token.allowance(address(vault), address(reactor)), 0);
            assertEq(token.balanceOf(SWAPPER), i == 3 ? 3 : outputs[i].amount);
        }
        assertEq(input.balanceOf(address(vault)), 1 ether);
    }

    function _fill(OutputToken[] memory outputs) private {
        OasisIntentVault.ReactorFillPlan memory plan = _plan();
        bytes memory data =
            abi.encodeCall(IReactor.executeWithCallback, (_order(outputs), abi.encode(plan.steps)));
        vm.prank(OPERATOR);
        vault.executeReactorFill(plan, data);
    }

    function _canonicalCalls() private view returns (bytes memory single, bytes memory batch) {
        SignedOrder[] memory orders = new SignedOrder[](1);
        orders[0] = _order(new OutputToken[](0));
        bytes memory callback = abi.encode(_plan().steps);
        single = abi.encodeCall(IReactor.executeWithCallback, (orders[0], callback));
        batch = abi.encodeCall(IReactor.executeBatchWithCallback, (orders, callback));
    }

    function _order(OutputToken[] memory outputs) private view returns (SignedOrder memory) {
        ResolvedOrder memory order;
        order.info.reactor = address(reactor);
        order.info.swapper = SWAPPER;
        order.input = InputToken({ token: input, amount: 1 ether, maxAmount: 1 ether });
        order.outputs = outputs;
        return SignedOrder({ order: abi.encode(order), sig: hex"010203" });
    }

    function _plan() private view returns (OasisIntentVault.ReactorFillPlan memory plan) {
        plan.reactor = address(reactor);
        plan.profitToken = address(input);
        plan.minNetProfit = 1 ether;
        plan.steps = new OasisIntentVault.SwapStep[](0);
    }
}
