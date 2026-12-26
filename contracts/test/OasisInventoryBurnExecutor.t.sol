// SPDX-License-Identifier: BUSL-1.1
pragma solidity 0.8.26;

import { Test, console2 } from "forge-std/Test.sol";
import { Vm } from "forge-std/Vm.sol";

import {
    IRebalanceAdapter,
    IRocketMinipool,
    IRocketTokenRETH,
    OasisInventoryBurnExecutor
} from "../src/OasisInventoryBurnExecutor.sol";

// The vendored forge-std still exposes the deprecated lastCallGas name.
interface IFrameGasVm {
    function lastFrameGas() external view returns (Vm.Gas memory);
}

/// @notice Minimal ERC-20 Rocket Pool rETH mock for unit and gas comparison tests.
contract MockRocketTokenRETH is IRocketTokenRETH {
    string public constant name = "Rocket Pool ETH";
    string public constant symbol = "rETH";
    uint8 public constant decimals = 18;

    uint256 public exchangeRateWad;
    uint256 public totalSupply;

    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;

    event Transfer(address indexed from, address indexed to, uint256 value);
    event Approval(address indexed owner, address indexed spender, uint256 value);

    constructor(uint256 initialRateWad) {
        exchangeRateWad = initialRateWad;
    }

    receive() external payable { }

    function setExchangeRateWad(uint256 newRateWad) external {
        exchangeRateWad = newRateWad;
    }

    function mint(address to, uint256 amount) external {
        totalSupply += amount;
        balanceOf[to] += amount;
        emit Transfer(address(0), to, amount);
    }

    function approve(address spender, uint256 amount) external returns (bool) {
        allowance[msg.sender][spender] = amount;
        emit Approval(msg.sender, spender, amount);
        return true;
    }

    function transfer(address to, uint256 amount) external returns (bool) {
        _transfer(msg.sender, to, amount);
        return true;
    }

    function transferFrom(address from, address to, uint256 amount) external returns (bool) {
        uint256 allowed = allowance[from][msg.sender];
        require(allowed >= amount, "ALLOWANCE");
        if (allowed != type(uint256).max) {
            allowance[from][msg.sender] = allowed - amount;
        }
        _transfer(from, to, amount);
        return true;
    }

    function getTotalCollateral() external view returns (uint256) {
        return address(this).balance;
    }

    function getEthValue(uint256 _rethAmount) public view returns (uint256) {
        return (_rethAmount * exchangeRateWad) / 1e18;
    }

    function burn(uint256 _rethAmount) external {
        uint256 bal = balanceOf[msg.sender];
        require(bal >= _rethAmount, "BALANCE");
        uint256 ethAmount = getEthValue(_rethAmount);
        require(address(this).balance >= ethAmount, "COLLATERAL");

        balanceOf[msg.sender] = bal - _rethAmount;
        totalSupply -= _rethAmount;
        emit Transfer(msg.sender, address(0), _rethAmount);

        (bool ok,) = msg.sender.call{ value: ethAmount }("");
        require(ok, "ETH_SEND");
    }

    function _transfer(address from, address to, uint256 amount) private {
        uint256 bal = balanceOf[from];
        require(bal >= amount, "BALANCE");
        balanceOf[from] = bal - amount;
        balanceOf[to] += amount;
        emit Transfer(from, to, amount);
    }
}

/// @notice Minimal Rocket Pool minipool mock that forwards reward ETH into rETH collateral.
contract MockRocketMinipool is IRocketMinipool {
    address payable public immutable RETH_TOKEN;
    uint256 public rewardBalance;

    constructor(address payable rethToken_) {
        RETH_TOKEN = rethToken_;
    }

    receive() external payable { }

    function setRewardBalance(uint256 amount) external payable {
        rewardBalance = amount;
    }

    function distributeBalance(
        bool /*_rewardsOnly*/
    )
        external
    {
        uint256 amount = rewardBalance;
        if (amount > address(this).balance) {
            amount = address(this).balance;
        }
        rewardBalance = 0;
        if (amount > 0) {
            (bool ok,) = RETH_TOKEN.call{ value: amount }("");
            require(ok, "DISTRIBUTE_SEND");
        }
    }
}

/// @notice Mock ETH -> rETH rebalance adapter simulating a DEX swap back into rETH inventory.
contract MockRebalanceAdapter is IRebalanceAdapter {
    MockRocketTokenRETH public immutable RETH_TOKEN;
    uint256 public rethPriceWad;

    constructor(MockRocketTokenRETH rethToken_, uint256 rethPriceWad_) {
        RETH_TOKEN = rethToken_;
        rethPriceWad = rethPriceWad_;
    }

    function setRethPriceWad(uint256 newPriceWad) external {
        rethPriceWad = newPriceWad;
    }

    function swapEthForReth(uint256 minRethOut, uint64 deadline)
        external
        payable
        returns (uint256 rethOut)
    {
        require(block.timestamp <= deadline, "DEADLINE");
        rethOut = (msg.value * 1e18) / rethPriceWad;
        require(rethOut >= minRethOut, "SLIPPAGE");
        RETH_TOKEN.mint(msg.sender, rethOut);
    }
}

/// @notice Ignores slippage and can report an amount unrelated to what it delivers.
contract UnreliableRebalanceAdapter is IRebalanceAdapter {
    MockRocketTokenRETH private immutable _reth;
    uint256 private immutable _delivered;
    uint256 private immutable _reported;

    constructor(MockRocketTokenRETH reth, uint256 delivered, uint256 reported) {
        _reth = reth;
        _delivered = delivered;
        _reported = reported;
    }

    function swapEthForReth(uint256, uint64) external payable returns (uint256) {
        _reth.mint(msg.sender, _delivered);
        return _reported;
    }
}

/// @notice Minimal WETH mock used by `MockPureAtomicBurnComparator`.
contract MockWETH {
    mapping(address => uint256) public balanceOf;
    uint256 public totalSupply;

    receive() external payable {
        deposit();
    }

    function deposit() public payable {
        balanceOf[msg.sender] += msg.value;
        totalSupply += msg.value;
    }

    function withdraw(uint256 amount) external {
        require(balanceOf[msg.sender] >= amount, "WETH_BAL");
        balanceOf[msg.sender] -= amount;
        totalSupply -= amount;
        (bool ok,) = msg.sender.call{ value: amount }("");
        require(ok, "WETH_SEND");
    }

    function transfer(address to, uint256 amount) external returns (bool) {
        require(balanceOf[msg.sender] >= amount, "WETH_BAL");
        balanceOf[msg.sender] -= amount;
        balanceOf[to] += amount;
        return true;
    }
}

/// @notice Minimal WETH/rETH swap pool mock used by `MockPureAtomicBurnComparator`.
contract MockAtomicSwapPool {
    MockWETH public immutable WETH;
    MockRocketTokenRETH public immutable RETH;
    uint256 public rethPriceWad;

    constructor(MockWETH weth_, MockRocketTokenRETH reth_, uint256 rethPriceWad_) {
        WETH = weth_;
        RETH = reth_;
        rethPriceWad = rethPriceWad_;
    }

    function swapWethForReth(uint256 wethIn, address recipient) external returns (uint256 rethOut) {
        rethOut = (wethIn * 1e18) / rethPriceWad;
        require(RETH.transfer(recipient, rethOut), "RETH_XFER");
    }
}

/// @notice Minimal flash-loan provider mock used by `MockPureAtomicBurnComparator`.
contract MockFlashLender {
    MockWETH public immutable WETH;

    constructor(MockWETH weth_) {
        WETH = weth_;
    }

    function flashLoan(address borrower, uint256 amount, bytes calldata data) external {
        uint256 balBefore = WETH.balanceOf(address(this));
        require(WETH.transfer(borrower, amount), "FLASH_SEND");
        MockPureAtomicBurnComparator(payable(borrower)).onFlashLoan(amount, data);
        uint256 balAfter = WETH.balanceOf(address(this));
        require(balAfter >= balBefore, "FLASH_REPAY");
    }
}

/// @notice Lean pure-atomic burn comparator:
///         flash borrow WETH -> DEX swap WETH/rETH -> unwrap WETH -> rETH.burn() ->
///         wrap/repay WETH -> coinbase bribe.
contract MockPureAtomicBurnComparator {
    MockRocketTokenRETH public immutable RETH_TOKEN;
    MockWETH public immutable WETH;
    MockAtomicSwapPool public immutable SWAP_POOL;
    MockFlashLender public immutable FLASH_LENDER;

    constructor(
        MockRocketTokenRETH rethToken_,
        MockWETH weth_,
        MockAtomicSwapPool swapPool_,
        MockFlashLender flashLender_
    ) {
        RETH_TOKEN = rethToken_;
        WETH = weth_;
        SWAP_POOL = swapPool_;
        FLASH_LENDER = flashLender_;
    }

    receive() external payable { }

    function executeAtomicBurn(
        uint256 flashAmountWeth,
        uint256 minEthOut,
        uint256 bribeWei,
        address[] calldata minipools
    ) external {
        bytes memory data = abi.encode(minEthOut, bribeWei, minipools);
        FLASH_LENDER.flashLoan(address(this), flashAmountWeth, data);
    }

    function onFlashLoan(uint256 amountWeth, bytes calldata data) external {
        require(msg.sender == address(FLASH_LENDER), "BAD_LENDER");
        (uint256 minEthOut, uint256 bribeWei, address[] memory minipools) =
            abi.decode(data, (uint256, uint256, address[]));

        for (uint256 i = 0; i < minipools.length; i++) {
            IRocketMinipool(minipools[i]).distributeBalance(true);
        }

        require(WETH.transfer(address(SWAP_POOL), amountWeth), "POOL_WETH");
        uint256 rethOut = SWAP_POOL.swapWethForReth(amountWeth, address(this));

        uint256 ethBefore = address(this).balance;
        RETH_TOKEN.burn(rethOut);
        uint256 ethReceived = address(this).balance - ethBefore;
        require(ethReceived >= minEthOut, "MIN_ETH");

        // Wrap repayment back into WETH and return to flash lender.
        WETH.deposit{ value: amountWeth }();
        require(WETH.transfer(address(FLASH_LENDER), amountWeth), "REPAY_WETH");

        if (bribeWei > 0) {
            (bool ok,) = block.coinbase.call{ value: bribeWei }("");
            require(ok, "BRIBE");
        }
    }
}

/// @notice Malicious minipool mock that attempts reentrancy into `executeInventoryBurnExact`.
contract ReentrantMinipoolMock is IRocketMinipool {
    OasisInventoryBurnExecutor public immutable TARGET;

    constructor(OasisInventoryBurnExecutor target_) {
        TARGET = target_;
    }

    function distributeBalance(
        bool /*_rewardsOnly*/
    )
        external
    {
        address[] memory none = new address[](0);
        OasisInventoryBurnExecutor.ExactBurnParams memory nested =
            OasisInventoryBurnExecutor.ExactBurnParams({
                deadline: uint64(block.timestamp + 60),
                rethBurnAmount: 1 ether,
                minEthOut: 0,
                bribeWei: 0,
                minNetEthAfterBribe: 0,
                minipools: none
            });
        TARGET.executeInventoryBurnExact(nested);
    }
}

/// @notice Coinbase receiver mock that unconditionally rejects ETH bribes.
contract RevertingCoinbaseMock {
    receive() external payable {
        revert("NO_BRIBE");
    }
}

contract OasisInventoryBurnExecutorTest is Test {
    uint256 private constant _INITIAL_RATE_WAD = 1.12 ether;
    uint256 private constant _SWAP_DISCOUNT_PRICE_WAD = 1.1 ether;
    uint256 private constant _BRIBE_WEI = 0.005 ether;

    address private owner = makeAddr("owner");
    address private operator = makeAddr("operator");
    address private guardian = makeAddr("guardian");
    address private treasury = makeAddr("treasury");
    address private revenueSink = makeAddr("revenueSink");
    address private attacker = makeAddr("attacker");
    address private coinbase = makeAddr("coinbase");

    MockRocketTokenRETH private reth;
    MockRocketMinipool private mp1;
    MockRocketMinipool private mp2;
    MockRebalanceAdapter private adapter;
    OasisInventoryBurnExecutor private executor;

    MockWETH private weth;
    MockAtomicSwapPool private swapPool;
    MockFlashLender private flashLender;
    MockPureAtomicBurnComparator private atomicComparator;

    function setUp() public {
        vm.coinbase(coinbase);

        reth = new MockRocketTokenRETH(_INITIAL_RATE_WAD);
        mp1 = new MockRocketMinipool(payable(address(reth)));
        mp2 = new MockRocketMinipool(payable(address(reth)));
        adapter = new MockRebalanceAdapter(reth, _SWAP_DISCOUNT_PRICE_WAD);

        executor =
            new OasisInventoryBurnExecutor(address(reth), owner, guardian, treasury, revenueSink);

        vm.startPrank(owner);
        executor.setOperator(operator, true);
        executor.setApprovedMinipool(address(mp1), true);
        executor.setApprovedMinipool(address(mp2), true);
        executor.setApprovedRebalanceAdapter(address(adapter), true);
        vm.stopPrank();

        // Comparator stack for honest pure-atomic gas benchmark.
        weth = new MockWETH();
        swapPool = new MockAtomicSwapPool(weth, reth, _SWAP_DISCOUNT_PRICE_WAD);
        flashLender = new MockFlashLender(weth);
        atomicComparator = new MockPureAtomicBurnComparator(reth, weth, swapPool, flashLender);

        // Seed steady-state liquidity.
        vm.deal(address(reth), 100 ether);
        vm.deal(address(mp1), 5 ether);
        vm.deal(address(mp2), 5 ether);
        mp1.setRewardBalance(1 ether);
        mp2.setRewardBalance(1 ether);

        reth.mint(address(executor), 20 ether + 1);
        vm.deal(address(executor), 10 ether);

        vm.deal(address(flashLender), 50 ether);
        vm.prank(address(flashLender));
        weth.deposit{ value: 50 ether }();
        reth.mint(address(swapPool), 50 ether);
    }

    function _defaultParams(uint64 nonce, uint256 burnAmount, address[] memory minipools)
        private
        view
        returns (OasisInventoryBurnExecutor.BurnParams memory)
    {
        uint256 expectedEth = reth.getEthValue(burnAmount);
        return OasisInventoryBurnExecutor.BurnParams({
            nonce: nonce,
            deadline: uint64(vm.getBlockTimestamp() + 60),
            maxRethBurn: burnAmount,
            minRethBurn: burnAmount,
            minEthOut: expectedEth,
            bribeWei: _BRIBE_WEI,
            minNetEthAfterBribe: expectedEth - _BRIBE_WEI,
            minipools: minipools
        });
    }

    function _defaultExactParams(uint256 burnAmount, address[] memory minipools)
        private
        view
        returns (OasisInventoryBurnExecutor.ExactBurnParams memory)
    {
        uint256 expectedEth = reth.getEthValue(burnAmount);
        return OasisInventoryBurnExecutor.ExactBurnParams({
            deadline: uint64(vm.getBlockTimestamp() + 60),
            rethBurnAmount: burnAmount,
            minEthOut: expectedEth,
            bribeWei: _BRIBE_WEI,
            minNetEthAfterBribe: expectedEth - _BRIBE_WEI,
            minipools: minipools
        });
    }

    function test_constructorDefaultsAndPackedState() public view {
        assertEq(address(executor.RETH_TOKEN()), address(reth));
        assertEq(executor.owner(), owner);
        assertEq(executor.guardian(), guardian);
        assertEq(executor.TREASURY(), treasury);
        assertEq(executor.REVENUE_SINK(), revenueSink);
        assertFalse(executor.paused());
        assertTrue(executor.enforceMinipoolAllowlist());
        assertEq(executor.lastNonce(), 0);
        assertEq(executor.maxBribeWei(), 0.05 ether);
        assertEq(executor.minDustSentinelWei(), 1);
    }

    function test_gasComparison_0d_1d_2d() public {
        uint256 burnAmount = 5 ether;
        uint256 flashWeth = (burnAmount * _SWAP_DISCOUNT_PRICE_WAD) / 1e18;

        // Prime steady-state warm dust sentinel & nonzero nonce (matches live inventory executor).
        address[] memory none = new address[](0);
        OasisInventoryBurnExecutor.BurnParams memory primeParams = _defaultParams(1, 1 ether, none);
        vm.prank(operator);
        executor.executeInventoryBurn(primeParams);

        uint256 baseSnapshot = vm.snapshotState();

        for (uint256 d = 0; d <= 2; d++) {
            vm.revertToState(baseSnapshot);
            address[] memory minipools = new address[](d);
            if (d >= 1) minipools[0] = address(mp1);
            if (d >= 2) minipools[1] = address(mp2);

            OasisInventoryBurnExecutor.BurnParams memory params =
                _defaultParams(2, burnAmount, minipools);
            uint256 expectedEth = reth.getEthValue(burnAmount);

            vm.prank(operator);
            uint256 g0 = gasleft();
            (bool executed,,) = executor.executeInventoryBurn(params);
            uint256 inventoryGas = g0 - gasleft();
            assertTrue(executed);

            vm.revertToState(baseSnapshot);
            uint256 a0 = gasleft();
            atomicComparator.executeAtomicBurn(flashWeth, expectedEth, _BRIBE_WEI, minipools);
            uint256 atomicGas = a0 - gasleft();

            assertGe(atomicGas, inventoryGas + 25_000, "inventory must save >= 25k gas");
            console2.log(
                string.concat(
                    vm.toString(d),
                    "d inventoryGas=",
                    vm.toString(inventoryGas),
                    " atomicGas=",
                    vm.toString(atomicGas),
                    " delta=",
                    vm.toString(atomicGas - inventoryGas)
                )
            );
        }
    }

    function test_preservesOneWeiDustSentinel() public {
        uint256 initialBal = reth.balanceOf(address(executor));
        address[] memory none = new address[](0);

        OasisInventoryBurnExecutor.BurnParams memory params = OasisInventoryBurnExecutor.BurnParams({
            nonce: 1,
            deadline: uint64(block.timestamp + 60),
            maxRethBurn: initialBal,
            minRethBurn: initialBal - 1,
            minEthOut: reth.getEthValue(initialBal - 1),
            bribeWei: 0,
            minNetEthAfterBribe: reth.getEthValue(initialBal - 1),
            minipools: none
        });

        vm.prank(operator);
        (bool executed, uint256 burned,) = executor.executeInventoryBurn(params);

        assertTrue(executed);
        assertEq(burned, initialBal - 1);
        assertEq(reth.balanceOf(address(executor)), 1);
    }

    function test_earlyAbortWhenCollateralInsufficient_cheapExit() public {
        // Leave only 0.5 ETH collateral in rETH while requiring >= 5 rETH burn.
        vm.deal(address(reth), 0.5 ether);
        address[] memory none = new address[](0);

        OasisInventoryBurnExecutor.BurnParams memory params = OasisInventoryBurnExecutor.BurnParams({
            nonce: 1,
            deadline: uint64(block.timestamp + 60),
            maxRethBurn: 10 ether,
            minRethBurn: 5 ether,
            minEthOut: 0,
            bribeWei: 0,
            minNetEthAfterBribe: 0,
            minipools: none
        });

        vm.expectEmit(true, false, false, true, address(executor));
        emit OasisInventoryBurnExecutor.EarlyAborted(1, 0.5 ether, 5 ether);

        vm.prank(operator);
        (bool executed, uint256 burned, uint256 ethReceived) = executor.executeInventoryBurn(params);
        uint256 callGas = IFrameGasVm(address(vm)).lastFrameGas().gasTotalUsed;

        assertFalse(executed);
        assertEq(burned, 0);
        assertEq(ethReceived, 0);
        assertEq(executor.lastNonce(), 1);
        // Call gas + 21k intrinsic tx base must stay under 70k.
        assertLt(callGas + 21_000, 70_000);
        console2.log("EarlyAborted callGas=", callGas, "txGasEstimate=", callGas + 21_000);
    }

    function test_bribeCapAndPrincipalProtection() public {
        address[] memory none = new address[](0);
        OasisInventoryBurnExecutor.BurnParams memory params = _defaultParams(1, 2 ether, none);
        params.bribeWei = 0.05 ether + 1;

        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.BribeExceedsCap.selector, 0.05 ether + 1, 0.05 ether
            )
        );
        vm.prank(operator);
        executor.executeInventoryBurn(params);

        // Principal protection: net ETH after bribe below floor reverts.
        params.bribeWei = 0.01 ether;
        uint256 ethValue = reth.getEthValue(2 ether);
        params.minNetEthAfterBribe = ethValue - 0.01 ether + 1;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.InsufficientNetEthAfterBribe.selector,
                ethValue,
                0.01 ether,
                params.minNetEthAfterBribe
            )
        );
        vm.prank(operator);
        executor.executeInventoryBurn(params);
    }

    function test_twoZoneCustodyIsolation() public {
        uint256 sinkEthBefore = revenueSink.balance;
        uint256 treasuryEthBefore = treasury.balance;

        vm.prank(operator);
        executor.sweepEthToRevenueSink(1 ether);
        assertEq(revenueSink.balance - sinkEthBefore, 1 ether);

        vm.prank(operator);
        executor.sweepProfitToRevenueSink(address(reth), 2 ether);
        assertEq(reth.balanceOf(revenueSink), 2 ether);

        // Operator cannot invoke emergency rescue to treasury.
        vm.expectRevert();
        vm.prank(operator);
        executor.emergencyRescueEth(1 ether);

        // Guardian halts executor; owner can still emergency rescue to TREASURY.
        vm.prank(guardian);
        executor.setPaused(true);

        vm.expectRevert(OasisInventoryBurnExecutor.ExecutorPaused.selector);
        vm.prank(operator);
        executor.sweepEthToRevenueSink(1 ether);

        vm.prank(owner);
        executor.emergencyRescueEth(1.5 ether);
        assertEq(treasury.balance - treasuryEthBefore, 1.5 ether);

        vm.prank(owner);
        executor.emergencyRescueToken(address(reth), 3 ether);
        assertEq(reth.balanceOf(treasury), 3 ether);
    }

    function test_pauseGuardianAndAllowlistEnforcement() public {
        vm.prank(guardian);
        executor.setPaused(true);
        assertTrue(executor.paused());

        // Guardian cannot unpause.
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.UnauthorizedPauseCaller.selector, guardian
            )
        );
        vm.prank(guardian);
        executor.setPaused(false);

        vm.prank(owner);
        executor.setPaused(false);

        // Unapproved minipool rejected while allowlist enforced.
        address fakeMinipool = makeAddr("fakeMinipool");
        address[] memory bad = new address[](1);
        bad[0] = fakeMinipool;
        OasisInventoryBurnExecutor.BurnParams memory params = _defaultParams(1, 1 ether, bad);

        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.UnapprovedMinipool.selector, fakeMinipool
            )
        );
        vm.prank(operator);
        executor.executeInventoryBurn(params);

        // Unauthorized caller rejected.
        address[] memory none = new address[](0);
        OasisInventoryBurnExecutor.BurnParams memory unauthorizedParams =
            _defaultParams(1, 1 ether, none);
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.UnauthorizedOperator.selector, attacker
            )
        );
        vm.prank(attacker);
        executor.executeInventoryBurn(unauthorizedParams);
    }

    function test_rebalanceEthToReth_respectsAllowlistAndSentinel() public {
        address unapproved = makeAddr("unapprovedAdapter");
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.UnapprovedAdapter.selector, unapproved
            )
        );
        vm.prank(operator);
        executor.rebalanceEthToReth(unapproved, 1 ether, 0, uint64(block.timestamp + 60));

        // Cannot drain contract ETH below minDustSentinelWei.
        uint256 ethBal = address(executor).balance;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.InsufficientEthForSentinel.selector, ethBal, ethBal, 1
            )
        );
        vm.prank(operator);
        executor.rebalanceEthToReth(address(adapter), ethBal, 0, uint64(block.timestamp + 60));

        uint256 rethBefore = reth.balanceOf(address(executor));
        uint256 expectedMinOut = (2 ether * 1e18) / _SWAP_DISCOUNT_PRICE_WAD;

        vm.prank(operator);
        uint256 received = executor.rebalanceEthToReth(
            address(adapter), 2 ether, expectedMinOut, uint64(block.timestamp + 60)
        );

        assertEq(received, expectedMinOut);
        assertEq(reth.balanceOf(address(executor)) - rethBefore, expectedMinOut);
    }

    function test_rebalanceRejectsZeroMinimumBeforeExternalCalls() public {
        uint64 deadline = uint64(block.timestamp + 60);
        vm.expectCall(
            address(reth), abi.encodeCall(IRocketTokenRETH.balanceOf, (address(executor))), 0
        );
        vm.expectCall(
            address(adapter), abi.encodeCall(IRebalanceAdapter.swapEthForReth, (0, deadline)), 0
        );
        vm.expectRevert(OasisInventoryBurnExecutor.ZeroAmount.selector);
        vm.prank(operator);
        executor.rebalanceEthToReth(address(adapter), 1 ether, 0, deadline);
    }

    function test_rebalanceRevertsMissingAndShortDeliveryDespiteReportedMinimum() public {
        _expectRebalanceRollback(
            0,
            1 ether,
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.InsufficientRethReceived.selector, 0, 1 ether
            )
        );
        _expectRebalanceRollback(
            1 ether - 1,
            1 ether,
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.InsufficientRethReceived.selector, 1 ether - 1, 1 ether
            )
        );
    }

    function test_rebalanceRevertsOverreportedDelivery() public {
        _expectRebalanceRollback(
            1 ether,
            1 ether + 1,
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.RethOutputMismatch.selector, 1 ether + 1, 1 ether
            )
        );
    }

    function test_rebalanceRevertsUnderreportedDeliveryAboveMinimum() public {
        _expectRebalanceRollback(
            1 ether + 1,
            1 ether,
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.RethOutputMismatch.selector, 1 ether, 1 ether + 1
            )
        );
    }

    function _expectRebalanceRollback(uint256 delivered, uint256 reported, bytes memory reason)
        private
    {
        address unreliable = address(new UnreliableRebalanceAdapter(reth, delivered, reported));
        vm.prank(owner);
        executor.setApprovedRebalanceAdapter(unreliable, true);
        uint256 ethBefore = address(executor).balance;
        uint256 rethBefore = reth.balanceOf(address(executor));
        uint256 supplyBefore = reth.totalSupply();
        vm.expectRevert(reason);
        vm.prank(operator);
        executor.rebalanceEthToReth(unreliable, 2 ether, 1 ether, uint64(block.timestamp + 60));
        assertEq(address(executor).balance, ethBefore);
        assertEq(unreliable.balance, 0);
        assertEq(reth.balanceOf(address(executor)), rethBefore);
        assertEq(reth.totalSupply(), supplyBefore);
    }

    function test_adminSetters() public {
        address newGuardian = makeAddr("newGuardian");
        vm.startPrank(owner);
        executor.setGuardian(newGuardian);
        executor.setMaxBribeWei(0.1 ether);
        executor.setMinDustSentinelWei(10);
        executor.setEnforceMinipoolAllowlist(false);
        executor.setApprovedMinipool(address(mp1), false);
        executor.setApprovedRebalanceAdapter(address(adapter), false);
        executor.setOperator(operator, false);
        vm.stopPrank();

        assertEq(executor.guardian(), newGuardian);
        assertEq(executor.maxBribeWei(), 0.1 ether);
        assertEq(executor.minDustSentinelWei(), 10);
        assertFalse(executor.enforceMinipoolAllowlist());
        assertFalse(executor.approvedMinipools(address(mp1)));
        assertFalse(executor.approvedRebalanceAdapters(address(adapter)));
        assertFalse(executor.isOperator(operator));
    }

    function test_configValueOutOfBounds_reverts() public {
        uint256 badBribe = uint256(type(uint64).max) + 1;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.ConfigValueOutOfBounds.selector,
                badBribe,
                uint256(type(uint64).max)
            )
        );
        vm.prank(owner);
        executor.setMaxBribeWei(badBribe);

        uint256 maxSentinel = (uint256(1) << 30) - 1;
        uint256 badSentinel = maxSentinel + 1;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.ConfigValueOutOfBounds.selector, badSentinel, maxSentinel
            )
        );
        vm.prank(owner);
        executor.setMinDustSentinelWei(badSentinel);
    }

    function test_exactBurn_multiOperatorAndRevocation() public {
        address operator2 = makeAddr("operator2");
        vm.prank(owner);
        executor.setOperator(operator2, true);

        address[] memory none = new address[](0);
        OasisInventoryBurnExecutor.ExactBurnParams memory params =
            _defaultExactParams(1 ether, none);

        // First operator still succeeds via fallback to `isOperator` mapping.
        vm.prank(operator);
        uint256 out1 = executor.executeInventoryBurnExact(params);
        assertEq(out1, reth.getEthValue(1 ether));

        // Second (fast-path) operator succeeds.
        vm.prank(operator2);
        uint256 out2 = executor.executeInventoryBurnExact(params);
        assertEq(out2, reth.getEthValue(1 ether));

        // Owner also succeeds via fallback.
        vm.prank(owner);
        uint256 out3 = executor.executeInventoryBurnExact(params);
        assertEq(out3, reth.getEthValue(1 ether));

        // Revoking fast-path operator clears `_hotConfig` fast slot and blocks immediately.
        vm.prank(owner);
        executor.setOperator(operator2, false);
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.UnauthorizedOperator.selector, operator2
            )
        );
        vm.prank(operator2);
        executor.executeInventoryBurnExact(params);
    }

    function _runExactBurnAndVerify(uint256 burnAmount, address[] memory minipools)
        private
        returns (uint256 exactGas)
    {
        OasisInventoryBurnExecutor.ExactBurnParams memory exactParams =
            _defaultExactParams(burnAmount, minipools);
        uint256 expectedEth = reth.getEthValue(burnAmount);
        uint256 cbBefore = coinbase.balance;
        uint256 execEthBefore = address(executor).balance;
        uint256 execRethBefore = reth.balanceOf(address(executor));
        uint64 nonceBefore = executor.lastNonce();

        vm.prank(operator);
        uint256 e0 = gasleft();
        uint256 exactEthOut = executor.executeInventoryBurnExact(exactParams);
        exactGas = e0 - gasleft();

        assertEq(exactEthOut, expectedEth);
        assertEq(coinbase.balance - cbBefore, _BRIBE_WEI);
        assertEq(address(executor).balance - execEthBefore, expectedEth - _BRIBE_WEI);
        assertEq(execRethBefore - reth.balanceOf(address(executor)), burnAmount);
        assertEq(executor.lastNonce(), nonceBefore, "exact path must not write lastNonce");
    }

    function test_exactBurn_0d_1d_2d_gasSavingsVsGuardedAndAtomic() public {
        uint256 burnAmount = 5 ether;
        uint256 flashWeth = (burnAmount * _SWAP_DISCOUNT_PRICE_WAD) / 1e18;

        // Prime steady-state warm dust sentinel & nonzero nonce (matches live steady state).
        address[] memory none = new address[](0);
        OasisInventoryBurnExecutor.BurnParams memory primeParams = _defaultParams(1, 1 ether, none);
        vm.prank(operator);
        executor.executeInventoryBurn(primeParams);

        uint256 baseSnapshot = vm.snapshotState();

        for (uint256 d = 0; d <= 2; d++) {
            vm.revertToState(baseSnapshot);
            address[] memory minipools = new address[](d);
            if (d >= 1) minipools[0] = address(mp1);
            if (d >= 2) minipools[1] = address(mp2);

            OasisInventoryBurnExecutor.BurnParams memory guardedParams =
                _defaultParams(2, burnAmount, minipools);
            uint256 expectedEth = reth.getEthValue(burnAmount);

            vm.prank(operator);
            uint256 g0 = gasleft();
            (bool executed,, uint256 guardedEthOut) = executor.executeInventoryBurn(guardedParams);
            uint256 guardedGas = g0 - gasleft();
            assertTrue(executed);
            assertEq(guardedEthOut, expectedEth);

            vm.revertToState(baseSnapshot);
            uint256 exactGas = _runExactBurnAndVerify(burnAmount, minipools);

            vm.revertToState(baseSnapshot);
            uint256 a0 = gasleft();
            atomicComparator.executeAtomicBurn(flashWeth, expectedEth, _BRIBE_WEI, minipools);
            uint256 atomicGas = a0 - gasleft();

            assertGt(guardedGas, exactGas + 8_000, "exact path must save > 8k gas on mocks");
            assertGt(atomicGas, exactGas + 110_000, "exact path must crush pure atomic");
            console2.log(
                string.concat(
                    vm.toString(d),
                    "d guardedGas=",
                    vm.toString(guardedGas),
                    " exactGas=",
                    vm.toString(exactGas),
                    " savedVsGuarded=",
                    vm.toString(guardedGas - exactGas),
                    " atomicGas=",
                    vm.toString(atomicGas)
                )
            );
        }
    }

    function test_exactBurn_preservesOneWeiDustSentinel() public {
        uint256 initialBal = reth.balanceOf(address(executor));
        address[] memory none = new address[](0);

        // Attempting to burn full balance (breaching 1 wei sentinel) must revert.
        OasisInventoryBurnExecutor.ExactBurnParams memory fullParams =
            OasisInventoryBurnExecutor.ExactBurnParams({
                deadline: uint64(block.timestamp + 60),
                rethBurnAmount: initialBal,
                minEthOut: reth.getEthValue(initialBal),
                bribeWei: 0,
                minNetEthAfterBribe: reth.getEthValue(initialBal),
                minipools: none
            });
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.InsufficientRethForSentinel.selector,
                initialBal,
                initialBal,
                1
            )
        );
        vm.prank(operator);
        executor.executeInventoryBurnExact(fullParams);

        // Burning `initialBal - 1` succeeds and leaves exact 1 wei sentinel.
        uint256 maxSafeBurn = initialBal - 1;
        uint256 expectedEth = reth.getEthValue(maxSafeBurn);
        OasisInventoryBurnExecutor.ExactBurnParams memory safeParams =
            OasisInventoryBurnExecutor.ExactBurnParams({
                deadline: uint64(block.timestamp + 60),
                rethBurnAmount: maxSafeBurn,
                minEthOut: expectedEth,
                bribeWei: 0,
                minNetEthAfterBribe: expectedEth,
                minipools: none
            });
        vm.prank(operator);
        uint256 ethOut = executor.executeInventoryBurnExact(safeParams);
        assertEq(ethOut, expectedEth);
        assertEq(reth.balanceOf(address(executor)), 1);

        // Subsequent 1 wei burn must revert because balance == sentinel.
        OasisInventoryBurnExecutor.ExactBurnParams memory drainParams =
            OasisInventoryBurnExecutor.ExactBurnParams({
                deadline: uint64(block.timestamp + 60),
                rethBurnAmount: 1,
                minEthOut: 0,
                bribeWei: 0,
                minNetEthAfterBribe: 0,
                minipools: none
            });
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.InsufficientRethForSentinel.selector, 1, 1, 1
            )
        );
        vm.prank(operator);
        executor.executeInventoryBurnExact(drainParams);
    }

    function test_exactBurn_enforcesAllGuardsAndReentrancy() public {
        address[] memory none = new address[](0);
        OasisInventoryBurnExecutor.ExactBurnParams memory params =
            _defaultExactParams(2 ether, none);

        // Unauthorized caller rejected.
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.UnauthorizedOperator.selector, attacker
            )
        );
        vm.prank(attacker);
        executor.executeInventoryBurnExact(params);

        // Guardian pause blocks exact burn.
        vm.prank(guardian);
        executor.setPaused(true);
        vm.expectRevert(OasisInventoryBurnExecutor.ExecutorPaused.selector);
        vm.prank(operator);
        executor.executeInventoryBurnExact(params);
        vm.prank(owner);
        executor.setPaused(false);

        // Expired deadline rejected.
        OasisInventoryBurnExecutor.ExactBurnParams memory expired =
            _defaultExactParams(2 ether, none);
        expired.deadline = uint64(block.timestamp - 1);
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.DeadlinePassed.selector, expired.deadline
            )
        );
        vm.prank(operator);
        executor.executeInventoryBurnExact(expired);

        // Zero amount rejected.
        OasisInventoryBurnExecutor.ExactBurnParams memory zeroAmt =
            _defaultExactParams(2 ether, none);
        zeroAmt.rethBurnAmount = 0;
        vm.expectRevert(OasisInventoryBurnExecutor.ZeroAmount.selector);
        vm.prank(operator);
        executor.executeInventoryBurnExact(zeroAmt);

        // Bribe cap enforced.
        OasisInventoryBurnExecutor.ExactBurnParams memory bigBribe =
            _defaultExactParams(2 ether, none);
        bigBribe.bribeWei = 0.05 ether + 1;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.BribeExceedsCap.selector, 0.05 ether + 1, 0.05 ether
            )
        );
        vm.prank(operator);
        executor.executeInventoryBurnExact(bigBribe);

        // Slippage floor enforced.
        OasisInventoryBurnExecutor.ExactBurnParams memory badMinEth =
            _defaultExactParams(2 ether, none);
        badMinEth.minEthOut = reth.getEthValue(2 ether) + 1;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.InsufficientEthOut.selector,
                reth.getEthValue(2 ether),
                badMinEth.minEthOut
            )
        );
        vm.prank(operator);
        executor.executeInventoryBurnExact(badMinEth);

        // Principal protection enforced.
        OasisInventoryBurnExecutor.ExactBurnParams memory badNet =
            _defaultExactParams(2 ether, none);
        badNet.minNetEthAfterBribe = reth.getEthValue(2 ether) - _BRIBE_WEI + 1;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.InsufficientNetEthAfterBribe.selector,
                reth.getEthValue(2 ether),
                _BRIBE_WEI,
                badNet.minNetEthAfterBribe
            )
        );
        vm.prank(operator);
        executor.executeInventoryBurnExact(badNet);

        // Too many minipools (> 8) rejected.
        address[] memory tooMany = new address[](9);
        for (uint256 i = 0; i < 9; i++) {
            tooMany[i] = address(mp1);
        }
        OasisInventoryBurnExecutor.ExactBurnParams memory manyParams =
            _defaultExactParams(1 ether, tooMany);
        vm.expectRevert(
            abi.encodeWithSelector(OasisInventoryBurnExecutor.TooManyMinipools.selector, 9)
        );
        vm.prank(operator);
        executor.executeInventoryBurnExact(manyParams);

        // Unapproved minipool rejected while allowlist enabled.
        address fakeMp = makeAddr("fakeMpExact");
        address[] memory badMp = new address[](1);
        badMp[0] = fakeMp;
        OasisInventoryBurnExecutor.ExactBurnParams memory badMpParams =
            _defaultExactParams(1 ether, badMp);
        vm.expectRevert(
            abi.encodeWithSelector(OasisInventoryBurnExecutor.UnapprovedMinipool.selector, fakeMp)
        );
        vm.prank(operator);
        executor.executeInventoryBurnExact(badMpParams);

        // Reverting coinbase triggers BribeTransferFailed.
        RevertingCoinbaseMock badCoinbase = new RevertingCoinbaseMock();
        vm.coinbase(address(badCoinbase));
        vm.expectRevert(OasisInventoryBurnExecutor.BribeTransferFailed.selector);
        vm.prank(operator);
        executor.executeInventoryBurnExact(params);
        vm.coinbase(coinbase);

        // EIP-1153 transient lock blocks reentrancy from minipool callback.
        ReentrantMinipoolMock evilMp = new ReentrantMinipoolMock(executor);
        vm.startPrank(owner);
        executor.setApprovedMinipool(address(evilMp), true);
        executor.setOperator(address(evilMp), true);
        vm.stopPrank();
        address[] memory evilList = new address[](1);
        evilList[0] = address(evilMp);
        OasisInventoryBurnExecutor.ExactBurnParams memory evilParams =
            _defaultExactParams(1 ether, evilList);
        vm.expectRevert(OasisInventoryBurnExecutor.ReentrantCall.selector);
        vm.prank(operator);
        executor.executeInventoryBurnExact(evilParams);
    }
}
