// SPDX-License-Identifier: BUSL-1.1
pragma solidity 0.8.26;

import { Ownable } from "@openzeppelin/contracts/access/Ownable.sol";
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

/// @notice Malicious minipool mock that attempts reentrancy into packed burn entrypoints.
contract ReentrantPackedMinipoolMock is IRocketMinipool {
    OasisInventoryBurnExecutor public immutable TARGET;
    bool public callPacked1;

    constructor(OasisInventoryBurnExecutor target_, bool callPacked1_) {
        TARGET = target_;
        callPacked1 = callPacked1_;
    }

    function distributeBalance(
        bool /*_rewardsOnly*/
    )
        external
    {
        uint256 word0 = uint256(1 ether);
        uint256 word1 = uint256(uint64(block.timestamp + 60)) << 96;
        if (callPacked1) {
            TARGET.executeInventoryBurnPacked1(word0, word1, address(this));
        } else {
            TARGET.executeInventoryBurnPacked(word0, word1);
        }
    }
}

/// @notice Malicious minipool mock that attempts reentrancy into Packed / Packed1 / Packed2.
contract ReentrantPacked2MinipoolMock is IRocketMinipool {
    OasisInventoryBurnExecutor public immutable TARGET;
    uint8 public immutable MODE; // 0 = Packed, 1 = Packed1, 2 = Packed2
    address public immutable PARTNER;

    constructor(OasisInventoryBurnExecutor target_, uint8 mode_, address partner_) {
        TARGET = target_;
        MODE = mode_;
        PARTNER = partner_;
    }

    function distributeBalance(
        bool /*_rewardsOnly*/
    )
        external
    {
        uint256 word0 = uint256(1 ether);
        uint256 word1 = uint256(uint64(block.timestamp + 60)) << 96;
        if (MODE == 0) {
            TARGET.executeInventoryBurnPacked(word0, word1);
        } else if (MODE == 1) {
            TARGET.executeInventoryBurnPacked1(word0, word1, address(this));
        } else {
            TARGET.executeInventoryBurnPacked2(word0, word1, address(this), PARTNER);
        }
    }
}

/// @notice Minipool mock that reverts with a custom error to verify revert-data bubbling.
contract RevertingMinipoolMock is IRocketMinipool {
    error CustomMinipoolFailure(uint256 code);

    function distributeBalance(bool) external pure {
        revert CustomMinipoolFailure(777);
    }
}

/// @notice Malicious token returning truncated (< 32B) data on `balanceOf`.
contract ShortBalanceRethMock {
    fallback() external payable {
        assembly {
            mstore(0x00, 0x01)
            return(0x00, 0x10)
        }
    }
}

/// @notice Distinct-bytecode legacy Rocket Pool minipool mock (differs from `MockRocketMinipool`).
contract MockLegacyRocketMinipool is IRocketMinipool {
    uint256 public constant LEGACY_MARKER = 1;
    address payable public immutable RETH_TOKEN;
    uint256 public rewardBalance;

    constructor(address payable rethToken_) {
        RETH_TOKEN = rethToken_;
    }

    receive() external payable { }

    function setRewardBalance(uint256 amount) external payable {
        rewardBalance = amount;
    }

    function distributeBalance(bool) external {
        uint256 amount = rewardBalance;
        if (amount > address(this).balance) {
            amount = address(this).balance;
        }
        rewardBalance = 0;
        if (amount > 0) {
            (bool ok,) = RETH_TOKEN.call{ value: amount }("");
            require(ok, "LEGACY_DISTRIBUTE_SEND");
        }
    }
}

/// @notice Delegate implementation etched at Mainnet `RocketMegapoolProxy` target
///         (`0x1b389d76a04d01026c5f5b0a125d4ccf26f9cd51`) for 45B EIP-1167 Megapool tests.
/// @dev Mirrors Saturn-1 Megapool semantics: `distribute()` forwards rewards to rETH, while
///      `distributeBalance(bool)` unconditionally reverts.
contract MockRocketMegapoolImpl {
    error MegapoolRejectsDistributeBalance();
    error CustomMegapoolDistributeFailure(uint256 code);

    address payable public immutable RETH_TOKEN;
    uint256 public rewardBalance;
    uint256 public distributeCallCount;
    bool public revertOnDistribute;

    constructor(address payable rethToken_) {
        RETH_TOKEN = rethToken_;
    }

    receive() external payable { }

    function setRewardBalance(uint256 amount) external payable {
        rewardBalance = amount;
    }

    function setRevertOnDistribute(bool shouldRevert) external {
        revertOnDistribute = shouldRevert;
    }

    function distribute() external {
        if (revertOnDistribute) revert CustomMegapoolDistributeFailure(4242);
        ++distributeCallCount;
        uint256 amount = rewardBalance;
        if (amount > address(this).balance) {
            amount = address(this).balance;
        }
        rewardBalance = 0;
        if (amount > 0) {
            (bool ok,) = RETH_TOKEN.call{ value: amount }("");
            require(ok, "MEGAPOOL_DISTRIBUTE_SEND");
        }
    }

    function distributeBalance(bool) external pure {
        revert MegapoolRejectsDistributeBalance();
    }
}

/// @notice Distinct-bytecode Rocket Pool Node Distributor mock (`distribute()` only).
contract MockRocketNodeDistributor {
    uint256 public constant NODE_DISTRIBUTOR_MARKER = 2;

    error NodeDistributorRejectsDistributeBalance();
    error CustomNodeDistributorFailure(uint256 code);

    address payable public immutable RETH_TOKEN;
    uint256 public rewardBalance;
    uint256 public distributeCallCount;
    bool public revertOnDistribute;

    constructor(address payable rethToken_) {
        RETH_TOKEN = rethToken_;
    }

    receive() external payable { }

    function setRewardBalance(uint256 amount) external payable {
        rewardBalance = amount;
    }

    function setRevertOnDistribute(bool shouldRevert) external {
        revertOnDistribute = shouldRevert;
    }

    function distribute() external {
        if (revertOnDistribute) revert CustomNodeDistributorFailure(5353);
        ++distributeCallCount;
        uint256 amount = rewardBalance;
        if (amount > address(this).balance) {
            amount = address(this).balance;
        }
        rewardBalance = 0;
        if (amount > 0) {
            (bool ok,) = RETH_TOKEN.call{ value: amount }("");
            require(ok, "DISTRIBUTOR_SEND");
        }
    }

    function distributeBalance(bool) external pure {
        revert NodeDistributorRejectsDistributeBalance();
    }
}

/// @notice Malicious minipool mock that attempts reentrancy into raw-bytes `fallback()` modes.
contract ReentrantFallbackMinipoolMock is IRocketMinipool {
    address public immutable TARGET;
    uint8 public immutable MODE;
    address public immutable PARTNER;

    constructor(address target_, uint8 mode_, address partner_) {
        TARGET = target_;
        MODE = mode_;
        PARTNER = partner_;
    }

    function distributeBalance(bool) external {
        uint80 burnAmt = uint80(1 ether);
        uint80 minOut = 0;
        uint64 bribe = 0;
        uint32 dl = uint32(block.timestamp + 60);
        bytes memory data;
        if (MODE == 0) {
            data = abi.encodePacked(uint8(0), burnAmt, minOut, bribe, dl);
        } else if (MODE == 1) {
            data = abi.encodePacked(uint8(1), burnAmt, minOut, bribe, dl, address(this));
        } else {
            data = abi.encodePacked(uint8(2), burnAmt, minOut, bribe, dl, address(this), PARTNER);
        }
        (bool ok, bytes memory ret) = TARGET.call(data);
        if (!ok) {
            assembly {
                revert(add(ret, 0x20), mload(ret))
            }
        }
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
        assertFalse(executor.allowCanonicalMinipoolCodehash());
        assertEq(
            executor.ROCKET_MINIPOOL_V3_CODEHASH(),
            bytes32(0x26d864293ab640d5742c797a7a66b01cfea8120ebc91dcb773099e5c7dfbb543)
        );
        assertEq(
            executor.ROCKET_MINIPOOL_LEGACY_CODEHASH(),
            bytes32(0x1d30a769f76826622a936e725cb5d8eb20fa652d4253065a04e652b80656bea1)
        );
        assertEq(
            executor.ROCKET_MEGAPOOL_CODEHASH(),
            bytes32(0xe8d97189e33a5a6c83d266e9d6c44cdaa1d95c32db285f27291e091f1f5c74e9)
        );
        assertEq(
            executor.ROCKET_NODE_DISTRIBUTOR_CODEHASH(),
            bytes32(0x3b1aaa01cac7fbe54249b003e6e10ec7ba7c6c7247e8fd18220e455b62a20ea3)
        );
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

        uint256 maxSentinel = (uint256(1) << 29) - 1;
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

    function _packWords(
        uint256 rethBurnAmount,
        uint256 minEthOut,
        uint256 bribeWei,
        uint256 minNetEthAfterBribe,
        uint64 deadline
    ) private pure returns (uint256 word0, uint256 word1) {
        assertLe(rethBurnAmount, type(uint96).max);
        assertLe(minEthOut, type(uint96).max);
        assertLe(bribeWei, type(uint64).max);
        assertLe(minNetEthAfterBribe, type(uint96).max);
        word0 = rethBurnAmount | (minEthOut << 96) | (bribeWei << 192);
        word1 = minNetEthAfterBribe | (uint256(deadline) << 96);
    }

    function _defaultPackedWords(uint256 burnAmount, uint256 bribeWei)
        private
        view
        returns (uint256 word0, uint256 word1)
    {
        uint256 expectedEth = reth.getEthValue(burnAmount);
        return _packWords(
            burnAmount,
            expectedEth,
            bribeWei,
            expectedEth - bribeWei,
            uint64(vm.getBlockTimestamp() + 60)
        );
    }

    function test_packedAbiSelectorsAndCalldataLengths() public view {
        // Canonical Solidity selectors match inline assembly constants.
        assertEq(IRocketTokenRETH.balanceOf.selector, bytes4(0x70a08231));
        assertEq(IRocketTokenRETH.burn.selector, bytes4(0x42966c68));
        assertEq(IRocketMinipool.distributeBalance.selector, bytes4(0x54efc6e5));
        assertEq(OasisInventoryBurnExecutor.ReentrantCall.selector, bytes4(0x37ed32e8));
        assertEq(OasisInventoryBurnExecutor.BribeTransferFailed.selector, bytes4(0x35001860));

        assertEq(
            OasisInventoryBurnExecutor.executeInventoryBurnPacked.selector,
            bytes4(keccak256("executeInventoryBurnPacked(uint256,uint256)"))
        );
        assertEq(
            OasisInventoryBurnExecutor.executeInventoryBurnPacked1.selector,
            bytes4(keccak256("executeInventoryBurnPacked1(uint256,uint256,address)"))
        );
        assertEq(
            OasisInventoryBurnExecutor.executeInventoryBurnPacked2.selector,
            bytes4(keccak256("executeInventoryBurnPacked2(uint256,uint256,address,address)"))
        );
        assertEq(
            OasisInventoryBurnExecutor.executeInventoryBurnPacked2.selector, bytes4(0xab51cbcb)
        );

        (uint256 word0, uint256 word1) = _defaultPackedWords(1 ether, _BRIBE_WEI);
        bytes memory cd0 =
            abi.encodeCall(OasisInventoryBurnExecutor.executeInventoryBurnPacked, (word0, word1));
        bytes memory cd1 = abi.encodeCall(
            OasisInventoryBurnExecutor.executeInventoryBurnPacked1, (word0, word1, address(mp1))
        );
        bytes memory cd2 = abi.encodeCall(
            OasisInventoryBurnExecutor.executeInventoryBurnPacked2,
            (word0, word1, address(mp1), address(mp2))
        );
        assertEq(cd0.length, 68, "0d packed calldata must be exactly 68 bytes");
        assertEq(cd1.length, 100, "1d packed calldata must be exactly 100 bytes");
        assertEq(cd2.length, 132, "2d packed calldata must be exactly 132 bytes");
    }

    function test_packedBurn_0d_happyPath_sentinelOne() public {
        uint256 burnAmount = 4 ether;
        uint256 expectedEth = reth.getEthValue(burnAmount);
        (uint256 word0, uint256 word1) = _defaultPackedWords(burnAmount, _BRIBE_WEI);

        uint256 cbBefore = coinbase.balance;
        uint256 execEthBefore = address(executor).balance;
        uint256 execRethBefore = reth.balanceOf(address(executor));
        uint64 nonceBefore = executor.lastNonce();

        // Expect 2 total calls: 1 inside executor (sentinel > 0 guard) + 1 in post-assertion below.
        vm.expectCall(
            address(reth), abi.encodeCall(IRocketTokenRETH.balanceOf, (address(executor))), 2
        );
        vm.prank(operator);
        uint256 ethOut = executor.executeInventoryBurnPacked(word0, word1);

        assertEq(ethOut, expectedEth);
        assertEq(coinbase.balance - cbBefore, _BRIBE_WEI);
        assertEq(address(executor).balance - execEthBefore, expectedEth - _BRIBE_WEI);
        assertEq(execRethBefore - reth.balanceOf(address(executor)), burnAmount);
        assertEq(executor.lastNonce(), nonceBefore, "packed path must not write lastNonce");
    }

    function test_packedBurn_0d_happyPath_sentinelZeroSkipsBalanceOf() public {
        // With sentinel == 0, redundant balanceOf staticcall is skipped and full balance can burn.
        vm.prank(owner);
        executor.setMinDustSentinelWei(0);

        uint256 remainingReth = reth.balanceOf(address(executor));
        uint256 expectedFullEth = reth.getEthValue(remainingReth);
        (uint256 fullW0, uint256 fullW1) = _packWords(
            remainingReth, expectedFullEth, 0, expectedFullEth, uint64(block.timestamp + 60)
        );

        // Expect 0 calls to `balanceOf(address(executor))` during packed execution with sentinel 0.
        vm.expectCall(
            address(reth), abi.encodeCall(IRocketTokenRETH.balanceOf, (address(executor))), 0
        );
        vm.prank(operator);
        uint256 fullEthOut = executor.executeInventoryBurnPacked(fullW0, fullW1);

        assertEq(fullEthOut, expectedFullEth);

        // Over-burning with sentinel == 0 still reverts inside RETH_TOKEN.burn and bubbles reason.
        (uint256 overW0, uint256 overW1) = _packWords(1, 0, 0, 0, uint64(block.timestamp + 60));
        vm.expectRevert(bytes("BALANCE"));
        vm.prank(operator);
        executor.executeInventoryBurnPacked(overW0, overW1);
    }

    function test_packedBurn1_happyPath_distributesMinipoolBeforeBurn() public {
        // Leave rETH with insufficient collateral until mp1 distributes its 1 ETH reward.
        uint256 burnAmount = 2 ether;
        uint256 expectedEth = reth.getEthValue(burnAmount); // 2.24 ETH
        vm.deal(address(reth), expectedEth - 0.5 ether);
        mp1.setRewardBalance(1 ether);

        (uint256 word0, uint256 word1) = _defaultPackedWords(burnAmount, _BRIBE_WEI);
        uint256 cbBefore = coinbase.balance;
        uint256 execEthBefore = address(executor).balance;
        uint256 execRethBefore = reth.balanceOf(address(executor));

        vm.prank(operator);
        uint256 ethOut = executor.executeInventoryBurnPacked1(word0, word1, address(mp1));

        assertEq(ethOut, expectedEth);
        assertEq(mp1.rewardBalance(), 0, "minipool reward must be distributed before burn");
        assertEq(coinbase.balance - cbBefore, _BRIBE_WEI);
        assertEq(address(executor).balance - execEthBefore, expectedEth - _BRIBE_WEI);
        assertEq(execRethBefore - reth.balanceOf(address(executor)), burnAmount);

        // When allowlist enforcement is disabled, a non-allowlisted contract minipool succeeds.
        MockRocketMinipool mp3 = new MockRocketMinipool(payable(address(reth)));
        vm.deal(address(mp3), 2 ether);
        mp3.setRewardBalance(0.5 ether);
        vm.deal(address(reth), 50 ether);

        vm.prank(owner);
        executor.setEnforceMinipoolAllowlist(false);

        (uint256 w0b, uint256 w1b) = _defaultPackedWords(1 ether, 0);
        vm.prank(operator);
        uint256 ethOut2 = executor.executeInventoryBurnPacked1(w0b, w1b, address(mp3));
        assertEq(ethOut2, reth.getEthValue(1 ether));
        assertEq(mp3.rewardBalance(), 0);

        // EOA minipool (no code) still reverts even with allowlist disabled.
        address eoaMinipool = makeAddr("eoaMinipool");
        vm.expectRevert();
        vm.prank(operator);
        executor.executeInventoryBurnPacked1(w0b, w1b, eoaMinipool);
    }

    function test_packedBurn_multiOperatorOwnerAndRevocation() public {
        address operator2 = makeAddr("packedOp2");
        vm.prank(owner);
        executor.setOperator(operator2, true);

        (uint256 w0, uint256 w1) = _defaultPackedWords(1 ether, _BRIBE_WEI);

        // Secondary operator via `isOperator` fallback.
        vm.prank(operator);
        assertEq(executor.executeInventoryBurnPacked(w0, w1), reth.getEthValue(1 ether));

        // Fast-path operator via `_hotConfig`.
        vm.prank(operator2);
        assertEq(
            executor.executeInventoryBurnPacked1(w0, w1, address(mp1)), reth.getEthValue(1 ether)
        );

        // Owner fallback.
        vm.prank(owner);
        assertEq(executor.executeInventoryBurnPacked(w0, w1), reth.getEthValue(1 ether));

        // Revoking fast-path operator blocks both packed entrypoints immediately.
        vm.prank(owner);
        executor.setOperator(operator2, false);
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.UnauthorizedOperator.selector, operator2
            )
        );
        vm.prank(operator2);
        executor.executeInventoryBurnPacked(w0, w1);

        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.UnauthorizedOperator.selector, operator2
            )
        );
        vm.prank(operator2);
        executor.executeInventoryBurnPacked1(w0, w1, address(mp1));

        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.UnauthorizedOperator.selector, operator2
            )
        );
        vm.prank(operator2);
        executor.executeInventoryBurnPacked2(w0, w1, address(mp1), address(mp2));
    }

    function test_packedBurn_preservesOneWeiDustSentinel() public {
        uint256 initialBal = reth.balanceOf(address(executor));

        // Attempting to burn full balance (breaching 1 wei sentinel) reverts.
        (uint256 fullW0, uint256 fullW1) = _packWords(
            initialBal,
            reth.getEthValue(initialBal),
            0,
            reth.getEthValue(initialBal),
            uint64(block.timestamp + 60)
        );
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.InsufficientRethForSentinel.selector,
                initialBal,
                initialBal,
                1
            )
        );
        vm.prank(operator);
        executor.executeInventoryBurnPacked(fullW0, fullW1);

        // Same breach on 1d packed entrypoint also reverts before touching minipool.
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.InsufficientRethForSentinel.selector,
                initialBal,
                initialBal,
                1
            )
        );
        vm.prank(operator);
        executor.executeInventoryBurnPacked1(fullW0, fullW1, address(mp1));

        // Burning `initialBal - 1` succeeds and retains exact 1 wei sentinel.
        uint256 maxSafeBurn = initialBal - 1;
        uint256 expectedEth = reth.getEthValue(maxSafeBurn);
        (uint256 safeW0, uint256 safeW1) =
            _packWords(maxSafeBurn, expectedEth, 0, expectedEth, uint64(block.timestamp + 60));
        vm.prank(operator);
        uint256 ethOut = executor.executeInventoryBurnPacked(safeW0, safeW1);
        assertEq(ethOut, expectedEth);
        assertEq(reth.balanceOf(address(executor)), 1);

        // Subsequent 1 wei burn reverts because balance == sentinel.
        (uint256 drainW0, uint256 drainW1) = _packWords(1, 0, 0, 0, uint64(block.timestamp + 60));
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.InsufficientRethForSentinel.selector, 1, 1, 1
            )
        );
        vm.prank(operator);
        executor.executeInventoryBurnPacked(drainW0, drainW1);
    }

    function test_packedBurn_enforcesAuthPauseDeadlineAmountBribe() public {
        (uint256 w0, uint256 w1) = _defaultPackedWords(2 ether, _BRIBE_WEI);

        // Unauthorized caller rejected on 0d and 1d.
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.UnauthorizedOperator.selector, attacker
            )
        );
        vm.prank(attacker);
        executor.executeInventoryBurnPacked(w0, w1);

        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.UnauthorizedOperator.selector, attacker
            )
        );
        vm.prank(attacker);
        executor.executeInventoryBurnPacked1(w0, w1, address(mp1));

        // Guardian pause blocks 0d and 1d.
        vm.prank(guardian);
        executor.setPaused(true);
        vm.expectRevert(OasisInventoryBurnExecutor.ExecutorPaused.selector);
        vm.prank(operator);
        executor.executeInventoryBurnPacked(w0, w1);
        vm.expectRevert(OasisInventoryBurnExecutor.ExecutorPaused.selector);
        vm.prank(operator);
        executor.executeInventoryBurnPacked1(w0, w1, address(mp1));
        vm.prank(owner);
        executor.setPaused(false);

        // Non-zero reserved upper bits [160..255] in word1 rejected on 0d and 1d.
        vm.expectRevert(OasisInventoryBurnExecutor.InvalidPackedParams.selector);
        vm.prank(operator);
        executor.executeInventoryBurnPacked(w0, w1 | (uint256(1) << 160));

        vm.expectRevert(OasisInventoryBurnExecutor.InvalidPackedParams.selector);
        vm.prank(operator);
        executor.executeInventoryBurnPacked1(w0, w1 | (uint256(1) << 255), address(mp1));

        // Expired deadline rejected on 0d and 1d.
        uint64 expiredDeadline = uint64(block.timestamp - 1);
        (uint256 expW0, uint256 expW1) = _packWords(2 ether, 0, 0, 0, expiredDeadline);
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.DeadlinePassed.selector, expiredDeadline
            )
        );
        vm.prank(operator);
        executor.executeInventoryBurnPacked(expW0, expW1);

        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.DeadlinePassed.selector, expiredDeadline
            )
        );
        vm.prank(operator);
        executor.executeInventoryBurnPacked1(expW0, expW1, address(mp1));

        // Zero burn amount rejected on 0d and 1d.
        (uint256 zeroW0, uint256 zeroW1) = _packWords(0, 0, 0, 0, uint64(block.timestamp + 60));
        vm.expectRevert(OasisInventoryBurnExecutor.ZeroAmount.selector);
        vm.prank(operator);
        executor.executeInventoryBurnPacked(zeroW0, zeroW1);
        vm.expectRevert(OasisInventoryBurnExecutor.ZeroAmount.selector);
        vm.prank(operator);
        executor.executeInventoryBurnPacked1(zeroW0, zeroW1, address(mp1));

        // Bribe cap enforced on 0d and 1d.
        uint256 tooBigBribe = 0.05 ether + 1;
        (uint256 bribeW0, uint256 bribeW1) =
            _packWords(2 ether, 0, tooBigBribe, 0, uint64(block.timestamp + 60));
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.BribeExceedsCap.selector, tooBigBribe, 0.05 ether
            )
        );
        vm.prank(operator);
        executor.executeInventoryBurnPacked(bribeW0, bribeW1);

        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.BribeExceedsCap.selector, tooBigBribe, 0.05 ether
            )
        );
        vm.prank(operator);
        executor.executeInventoryBurnPacked1(bribeW0, bribeW1, address(mp1));
    }

    function test_packedBurn_enforcesSlippagePrincipalAndMinipoolGuards() public {
        (uint256 w0, uint256 w1) = _defaultPackedWords(2 ether, _BRIBE_WEI);

        // Zero-address minipool rejected on 1d.
        vm.expectRevert(OasisInventoryBurnExecutor.ZeroAddress.selector);
        vm.prank(operator);
        executor.executeInventoryBurnPacked1(w0, w1, address(0));

        // Unapproved minipool rejected when allowlist enforced.
        address fakeMp = makeAddr("fakeMpPacked");
        vm.expectRevert(
            abi.encodeWithSelector(OasisInventoryBurnExecutor.UnapprovedMinipool.selector, fakeMp)
        );
        vm.prank(operator);
        executor.executeInventoryBurnPacked1(w0, w1, fakeMp);

        // minEthOut slippage floor enforced.
        uint256 expectedEth = reth.getEthValue(2 ether);
        (uint256 slipW0, uint256 slipW1) =
            _packWords(2 ether, expectedEth + 1, 0, 0, uint64(block.timestamp + 60));
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.InsufficientEthOut.selector, expectedEth, expectedEth + 1
            )
        );
        vm.prank(operator);
        executor.executeInventoryBurnPacked(slipW0, slipW1);

        // minNetEthAfterBribe principal protection enforced (both net shortfall & bribe > eth).
        uint256 badMinNet = expectedEth - _BRIBE_WEI + 1;
        (uint256 netW0, uint256 netW1) =
            _packWords(2 ether, expectedEth, _BRIBE_WEI, badMinNet, uint64(block.timestamp + 60));
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.InsufficientNetEthAfterBribe.selector,
                expectedEth,
                _BRIBE_WEI,
                badMinNet
            )
        );
        vm.prank(operator);
        executor.executeInventoryBurnPacked(netW0, netW1);

        uint256 tinyBurn = 0.001 ether;
        uint256 tinyEth = reth.getEthValue(tinyBurn); // 0.00112 ETH < 0.005 ETH bribe
        (uint256 tinyW0, uint256 tinyW1) =
            _packWords(tinyBurn, tinyEth, _BRIBE_WEI, 0, uint64(block.timestamp + 60));
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.InsufficientNetEthAfterBribe.selector,
                tinyEth,
                _BRIBE_WEI,
                0
            )
        );
        vm.prank(operator);
        executor.executeInventoryBurnPacked(tinyW0, tinyW1);
    }

    function test_packedBurn_reentrancyBribeFailureAndMalformedReturn() public {
        (uint256 w0, uint256 w1) = _defaultPackedWords(2 ether, _BRIBE_WEI);

        // Reverting coinbase triggers BribeTransferFailed on 0d and 1d.
        RevertingCoinbaseMock badCoinbase = new RevertingCoinbaseMock();
        vm.coinbase(address(badCoinbase));
        vm.expectRevert(OasisInventoryBurnExecutor.BribeTransferFailed.selector);
        vm.prank(operator);
        executor.executeInventoryBurnPacked(w0, w1);
        vm.expectRevert(OasisInventoryBurnExecutor.BribeTransferFailed.selector);
        vm.prank(operator);
        executor.executeInventoryBurnPacked1(w0, w1, address(mp1));
        vm.coinbase(coinbase);

        // Reverting minipool bubbles exact custom error data.
        RevertingMinipoolMock revMp = new RevertingMinipoolMock();
        vm.prank(owner);
        executor.setApprovedMinipool(address(revMp), true);
        vm.expectRevert(
            abi.encodeWithSelector(RevertingMinipoolMock.CustomMinipoolFailure.selector, 777)
        );
        vm.prank(operator);
        executor.executeInventoryBurnPacked1(w0, w1, address(revMp));

        // EIP-1153 transient mutex blocks reentrancy into both Packed (0d) and Packed1 (1d).
        ReentrantPackedMinipoolMock evilPacked0 = new ReentrantPackedMinipoolMock(executor, false);
        ReentrantPackedMinipoolMock evilPacked1 = new ReentrantPackedMinipoolMock(executor, true);
        vm.startPrank(owner);
        executor.setApprovedMinipool(address(evilPacked0), true);
        executor.setApprovedMinipool(address(evilPacked1), true);
        executor.setOperator(address(evilPacked0), true);
        executor.setOperator(address(evilPacked1), true);
        vm.stopPrank();

        vm.expectRevert(OasisInventoryBurnExecutor.ReentrantCall.selector);
        vm.prank(operator);
        executor.executeInventoryBurnPacked1(w0, w1, address(evilPacked0));

        vm.expectRevert(OasisInventoryBurnExecutor.ReentrantCall.selector);
        vm.prank(operator);
        executor.executeInventoryBurnPacked1(w0, w1, address(evilPacked1));

        // Short returndata (< 32B) from balanceOf fails closed when sentinel > 0.
        ShortBalanceRethMock shortReth = new ShortBalanceRethMock();
        OasisInventoryBurnExecutor shortExec = new OasisInventoryBurnExecutor(
            address(shortReth), owner, guardian, treasury, revenueSink
        );
        vm.prank(owner);
        shortExec.setOperator(operator, true);
        vm.expectRevert();
        vm.prank(operator);
        shortExec.executeInventoryBurnPacked(w0, w1);
    }

    function test_packedBurn_maxBitWidthBoundariesZeroTruncation() public {
        // Test simultaneous max-width values across all 5 packed fields with zero crosstalk:
        // word0 == all 256 bits 1 (rethBurnAmount = uint96.max, minEthOut = uint96.max,
        // bribeWei = uint64.max) and deadline == uint64.max with upper 96 bits of word1 == 0.
        vm.startPrank(owner);
        executor.setMinDustSentinelWei(0);
        executor.setMaxBribeWei(type(uint64).max);
        vm.stopPrank();

        reth.setExchangeRateWad(1e18); // 1:1 so uint96.max rETH -> exact uint96.max ETH
        uint256 maxBurn = type(uint96).max;
        uint256 maxBribe = type(uint64).max;
        uint256 expectedNet = maxBurn - maxBribe;

        uint256 currentReth = reth.balanceOf(address(executor));
        reth.mint(address(executor), maxBurn - currentReth);
        vm.deal(address(reth), maxBurn);

        (uint256 word0, uint256 word1) =
            _packWords(maxBurn, maxBurn, maxBribe, expectedNet, type(uint64).max);
        assertEq(word0, type(uint256).max, "all 256 bits of word0 must be populated");
        assertEq(word1 >> 160, 0, "reserved upper bits of word1 must stay zero");

        uint256 cbBefore = coinbase.balance;
        uint256 execEthBefore = address(executor).balance;

        vm.prank(operator);
        uint256 ethOut = executor.executeInventoryBurnPacked(word0, word1);

        assertEq(ethOut, maxBurn);
        assertEq(coinbase.balance - cbBefore, maxBribe);
        assertEq(address(executor).balance - execEthBefore, expectedNet);
        assertEq(reth.balanceOf(address(executor)), 0);
    }

    function testFuzz_packedBitLayoutAndExecution_0d(
        uint96 burnRaw,
        uint64 bribeRaw,
        uint64 deadlineDelta,
        bool zeroSentinel
    ) public {
        if (zeroSentinel) {
            vm.prank(owner);
            executor.setMinDustSentinelWei(0);
        }
        uint256 maxBurn = zeroSentinel ? 20 ether + 1 : 20 ether;
        uint256 burnAmount = bound(uint256(burnRaw), 1, maxBurn);
        uint256 expectedEth = reth.getEthValue(burnAmount);
        uint256 maxBribe = expectedEth < 0.05 ether ? expectedEth : 0.05 ether;
        uint256 bribeWei = bound(uint256(bribeRaw), 0, maxBribe);
        uint64 deadline = uint64(bound(uint256(deadlineDelta), block.timestamp, type(uint64).max));

        (uint256 word0, uint256 word1) =
            _packWords(burnAmount, expectedEth, bribeWei, expectedEth - bribeWei, deadline);

        uint256 cbBefore = coinbase.balance;
        uint256 execEthBefore = address(executor).balance;
        uint256 execRethBefore = reth.balanceOf(address(executor));

        vm.prank(operator);
        uint256 ethOut = executor.executeInventoryBurnPacked(word0, word1);

        assertEq(ethOut, expectedEth);
        assertEq(coinbase.balance - cbBefore, bribeWei);
        assertEq(address(executor).balance - execEthBefore, expectedEth - bribeWei);
        assertEq(execRethBefore - reth.balanceOf(address(executor)), burnAmount);
        if (!zeroSentinel) {
            assertGe(reth.balanceOf(address(executor)), 1);
        }
    }

    function testFuzz_packedReservedBitsAlwaysRevert(uint96 highBits) public {
        vm.assume(highBits != 0);
        (uint256 w0, uint256 w1) = _defaultPackedWords(1 ether, _BRIBE_WEI);
        uint256 taintedW1 = w1 | (uint256(highBits) << 160);

        vm.expectRevert(OasisInventoryBurnExecutor.InvalidPackedParams.selector);
        vm.prank(operator);
        executor.executeInventoryBurnPacked(w0, taintedW1);

        vm.expectRevert(OasisInventoryBurnExecutor.InvalidPackedParams.selector);
        vm.prank(operator);
        executor.executeInventoryBurnPacked1(w0, taintedW1, address(mp1));
    }

    function testFuzz_packed1ExecutionAndMinipoolDistribution(
        uint96 burnRaw,
        uint64 bribeRaw,
        uint96 rewardRaw
    ) public {
        uint256 burnAmount = bound(uint256(burnRaw), 1, 15 ether);
        uint256 expectedEth = reth.getEthValue(burnAmount);
        uint256 maxBribe = expectedEth < 0.05 ether ? expectedEth : 0.05 ether;
        uint256 bribeWei = bound(uint256(bribeRaw), 0, maxBribe);
        uint256 rewardEth = bound(uint256(rewardRaw), 0, 5 ether);

        mp1.setRewardBalance(rewardEth);
        (uint256 word0, uint256 word1) = _packWords(
            burnAmount, expectedEth, bribeWei, expectedEth - bribeWei, uint64(block.timestamp + 60)
        );

        uint256 cbBefore = coinbase.balance;
        uint256 execEthBefore = address(executor).balance;
        uint256 execRethBefore = reth.balanceOf(address(executor));

        vm.prank(operator);
        uint256 ethOut = executor.executeInventoryBurnPacked1(word0, word1, address(mp1));

        assertEq(ethOut, expectedEth);
        assertEq(mp1.rewardBalance(), 0);
        assertEq(coinbase.balance - cbBefore, bribeWei);
        assertEq(address(executor).balance - execEthBefore, expectedEth - bribeWei);
        assertEq(execRethBefore - reth.balanceOf(address(executor)), burnAmount);
        assertGe(reth.balanceOf(address(executor)), 1);
    }

    function _benchmarkPackedVsExact(uint256 baseSnapshot, uint256 burnAmount, bool withMinipool)
        private
    {
        address[] memory minipools = new address[](withMinipool ? 1 : 0);
        if (withMinipool) minipools[0] = address(mp1);

        vm.revertToState(baseSnapshot);
        OasisInventoryBurnExecutor.ExactBurnParams memory exactParams =
            _defaultExactParams(burnAmount, minipools);
        vm.prank(operator);
        executor.executeInventoryBurnExact(exactParams);
        uint256 exactTxGas = IFrameGasVm(address(vm)).lastFrameGas().gasTotalUsed;

        vm.revertToState(baseSnapshot);
        (uint256 w0, uint256 w1) = _defaultPackedWords(burnAmount, _BRIBE_WEI);
        vm.prank(operator);
        if (withMinipool) {
            executor.executeInventoryBurnPacked1(w0, w1, address(mp1));
        } else {
            executor.executeInventoryBurnPacked(w0, w1);
        }
        uint256 packedS1TxGas = IFrameGasVm(address(vm)).lastFrameGas().gasTotalUsed;

        vm.revertToState(baseSnapshot);
        vm.prank(owner);
        executor.setMinDustSentinelWei(0);
        vm.prank(operator);
        if (withMinipool) {
            executor.executeInventoryBurnPacked1(w0, w1, address(mp1));
        } else {
            executor.executeInventoryBurnPacked(w0, w1);
        }
        uint256 packedS0TxGas = IFrameGasVm(address(vm)).lastFrameGas().gasTotalUsed;

        assertLt(packedS1TxGas, exactTxGas, "packed(s=1) must beat exact");
        assertGt(exactTxGas, packedS1TxGas + 1_500, "packed(s=1) must save > 1.5k gas vs exact");
        assertLt(packedS0TxGas, packedS1TxGas, "packed(s=0) must beat packed(s=1)");
        assertGt(packedS1TxGas, packedS0TxGas + 500, "packed(s=0) must save > 500 gas vs s=1");

        console2.log(
            string.concat(
                withMinipool ? "1d" : "0d",
                " exactTxGas=",
                vm.toString(exactTxGas),
                " packedTxGas(s=1)=",
                vm.toString(packedS1TxGas),
                " saved(s=1)=",
                vm.toString(exactTxGas - packedS1TxGas),
                " packedTxGas(s=0)=",
                vm.toString(packedS0TxGas),
                " saved(s=0)=",
                vm.toString(exactTxGas - packedS0TxGas)
            )
        );
    }

    function test_packedBurn_0d_1d_gasSavingsVsExact() public {
        uint256 burnAmount = 5 ether;

        // Prime steady-state warm dust sentinel & nonzero coinbase (matches live steady state).
        address[] memory none = new address[](0);
        OasisInventoryBurnExecutor.BurnParams memory primeParams = _defaultParams(1, 1 ether, none);
        vm.prank(operator);
        executor.executeInventoryBurn(primeParams);

        uint256 baseSnapshot = vm.snapshotState();
        _benchmarkPackedVsExact(baseSnapshot, burnAmount, false);
        _benchmarkPackedVsExact(baseSnapshot, burnAmount, true);
    }

    // -------------------------------------------------------------------------
    // Wave 43: Fixed-width 132B 2-minipool packed inventory burn tests
    // -------------------------------------------------------------------------

    function test_packedBurn2_happyPath_distributesBothMinipoolsAndParityWithExact() public {
        // Leave rETH short of burn proceeds until BOTH mp1 (0.6 ETH) AND mp2 (0.7 ETH) distribute.
        uint256 burnAmount = 3 ether;
        uint256 expectedEth = reth.getEthValue(burnAmount); // 3.36 ETH
        vm.deal(address(reth), expectedEth - 1 ether);
        mp1.setRewardBalance(0.6 ether);
        mp2.setRewardBalance(0.7 ether);

        uint256 snap = vm.snapshotState();

        // Exact 2d baseline.
        uint256 exactEthOut;
        uint256 exactCbGain;
        uint256 exactExecEthGain;
        uint256 exactRethAfter;
        {
            address[] memory twoMps = new address[](2);
            twoMps[0] = address(mp1);
            twoMps[1] = address(mp2);
            OasisInventoryBurnExecutor.ExactBurnParams memory exactParams =
                _defaultExactParams(burnAmount, twoMps);
            uint256 cbBeforeExact = coinbase.balance;
            uint256 execEthBeforeExact = address(executor).balance;
            vm.prank(operator);
            exactEthOut = executor.executeInventoryBurnExact(exactParams);
            exactCbGain = coinbase.balance - cbBeforeExact;
            exactExecEthGain = address(executor).balance - execEthBeforeExact;
            exactRethAfter = reth.balanceOf(address(executor));
        }

        // Packed2 2d on identical snapshot.
        {
            vm.revertToState(snap);
            (uint256 word0, uint256 word1) = _defaultPackedWords(burnAmount, _BRIBE_WEI);
            uint256 cbBeforePacked = coinbase.balance;
            uint256 execEthBeforePacked = address(executor).balance;
            uint64 nonceBefore = executor.lastNonce();

            vm.prank(operator);
            uint256 packedEthOut =
                executor.executeInventoryBurnPacked2(word0, word1, address(mp1), address(mp2));

            assertEq(packedEthOut, exactEthOut);
            assertEq(packedEthOut, expectedEth);
            assertEq(mp1.rewardBalance(), 0, "minipool0 must be distributed before burn");
            assertEq(mp2.rewardBalance(), 0, "minipool1 must be distributed before burn");
            assertEq(coinbase.balance - cbBeforePacked, exactCbGain);
            assertEq(address(executor).balance - execEthBeforePacked, exactExecEthGain);
            assertEq(reth.balanceOf(address(executor)), exactRethAfter);
            assertEq(executor.lastNonce(), nonceBefore, "packed2 path must not write lastNonce");
        }

        // Owner fallback & allowlist OFF with two non-allowlisted contract minipools.
        {
            MockRocketMinipool mp3 = new MockRocketMinipool(payable(address(reth)));
            MockRocketMinipool mp4 = new MockRocketMinipool(payable(address(reth)));
            vm.deal(address(mp3), 2 ether);
            vm.deal(address(mp4), 2 ether);
            mp3.setRewardBalance(0.4 ether);
            mp4.setRewardBalance(0.5 ether);
            vm.deal(address(reth), 50 ether);

            vm.prank(owner);
            executor.setEnforceMinipoolAllowlist(false);

            (uint256 w0b, uint256 w1b) = _defaultPackedWords(1 ether, 0);
            vm.prank(owner);
            uint256 ethOutOpen =
                executor.executeInventoryBurnPacked2(w0b, w1b, address(mp3), address(mp4));
            assertEq(ethOutOpen, reth.getEthValue(1 ether));
            assertEq(mp3.rewardBalance(), 0);
            assertEq(mp4.rewardBalance(), 0);

            // Duplicate non-allowlisted minipools STILL revert InvalidPackedParams() with allowlist OFF.
            vm.expectRevert(OasisInventoryBurnExecutor.InvalidPackedParams.selector);
            vm.prank(operator);
            executor.executeInventoryBurnPacked2(w0b, w1b, address(mp3), address(mp3));
        }

        // Sentinel == 0 skips balanceOf and allows burning remaining rETH down to 0 wei.
        {
            vm.prank(owner);
            executor.setMinDustSentinelWei(0);
            uint256 remainingReth = reth.balanceOf(address(executor));
            uint256 expectedFullEth = reth.getEthValue(remainingReth);
            (uint256 fullW0, uint256 fullW1) = _packWords(
                remainingReth, expectedFullEth, 0, expectedFullEth, uint64(block.timestamp + 60)
            );
            vm.expectCall(
                address(reth), abi.encodeCall(IRocketTokenRETH.balanceOf, (address(executor))), 0
            );
            vm.prank(operator);
            uint256 fullEthOut =
                executor.executeInventoryBurnPacked2(fullW0, fullW1, address(mp1), address(mp2));
            assertEq(fullEthOut, expectedFullEth);
        }
    }

    function _assertPacked2HotPathAndMinipoolValidation(uint256 w0, uint256 w1) private {
        // Unauthorized caller.
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.UnauthorizedOperator.selector, attacker
            )
        );
        vm.prank(attacker);
        executor.executeInventoryBurnPacked2(w0, w1, address(mp1), address(mp2));

        // Paused executor.
        vm.prank(guardian);
        executor.setPaused(true);
        vm.expectRevert(OasisInventoryBurnExecutor.ExecutorPaused.selector);
        vm.prank(operator);
        executor.executeInventoryBurnPacked2(w0, w1, address(mp1), address(mp2));
        vm.prank(owner);
        executor.setPaused(false);

        // Non-zero reserved upper bits [160..255] -> InvalidPackedParams().
        vm.expectRevert(OasisInventoryBurnExecutor.InvalidPackedParams.selector);
        vm.prank(operator);
        executor.executeInventoryBurnPacked2(
            w0, w1 | (uint256(1) << 160), address(mp1), address(mp2)
        );

        // Expired deadline.
        uint64 expired = uint64(block.timestamp - 1);
        (uint256 expW0, uint256 expW1) = _packWords(2 ether, 0, 0, 0, expired);
        vm.expectRevert(
            abi.encodeWithSelector(OasisInventoryBurnExecutor.DeadlinePassed.selector, expired)
        );
        vm.prank(operator);
        executor.executeInventoryBurnPacked2(expW0, expW1, address(mp1), address(mp2));

        // Zero burn amount.
        (uint256 zeroW0, uint256 zeroW1) = _packWords(0, 0, 0, 0, uint64(block.timestamp + 60));
        vm.expectRevert(OasisInventoryBurnExecutor.ZeroAmount.selector);
        vm.prank(operator);
        executor.executeInventoryBurnPacked2(zeroW0, zeroW1, address(mp1), address(mp2));

        // Bribe cap exceeded.
        uint256 overCap = 0.05 ether + 1;
        (uint256 capW0, uint256 capW1) =
            _packWords(2 ether, 0, overCap, 0, uint64(block.timestamp + 60));
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.BribeExceedsCap.selector, overCap, 0.05 ether
            )
        );
        vm.prank(operator);
        executor.executeInventoryBurnPacked2(capW0, capW1, address(mp1), address(mp2));

        // ZeroAddress in slot 0, slot 1, or both.
        vm.expectRevert(OasisInventoryBurnExecutor.ZeroAddress.selector);
        vm.prank(operator);
        executor.executeInventoryBurnPacked2(w0, w1, address(0), address(mp2));

        vm.expectRevert(OasisInventoryBurnExecutor.ZeroAddress.selector);
        vm.prank(operator);
        executor.executeInventoryBurnPacked2(w0, w1, address(mp1), address(0));

        vm.expectRevert(OasisInventoryBurnExecutor.ZeroAddress.selector);
        vm.prank(operator);
        executor.executeInventoryBurnPacked2(w0, w1, address(0), address(0));

        // Duplicate minipool -> InvalidPackedParams().
        vm.expectRevert(OasisInventoryBurnExecutor.InvalidPackedParams.selector);
        vm.prank(operator);
        executor.executeInventoryBurnPacked2(w0, w1, address(mp1), address(mp1));

        // Unapproved minipool in slot 0 or slot 1 when allowlist is enforced.
        address fakeMp = makeAddr("unapprovedMpPacked2");
        vm.expectRevert(
            abi.encodeWithSelector(OasisInventoryBurnExecutor.UnapprovedMinipool.selector, fakeMp)
        );
        vm.prank(operator);
        executor.executeInventoryBurnPacked2(w0, w1, fakeMp, address(mp2));

        vm.expectRevert(
            abi.encodeWithSelector(OasisInventoryBurnExecutor.UnapprovedMinipool.selector, fakeMp)
        );
        vm.prank(operator);
        executor.executeInventoryBurnPacked2(w0, w1, address(mp1), fakeMp);
    }

    function test_packedBurn2_enforcesAllGuardsDuplicatesRollbackAndReentrancy() public {
        (uint256 w0, uint256 w1) = _defaultPackedWords(2 ether, _BRIBE_WEI);
        _assertPacked2HotPathAndMinipoolValidation(w0, w1);

        // Dust sentinel breach reverts BEFORE touching either minipool.
        {
            uint256 initialBal = reth.balanceOf(address(executor));
            (uint256 fullW0, uint256 fullW1) = _packWords(
                initialBal,
                reth.getEthValue(initialBal),
                0,
                reth.getEthValue(initialBal),
                uint64(block.timestamp + 60)
            );
            vm.expectRevert(
                abi.encodeWithSelector(
                    OasisInventoryBurnExecutor.InsufficientRethForSentinel.selector,
                    initialBal,
                    initialBal,
                    1
                )
            );
            vm.prank(operator);
            executor.executeInventoryBurnPacked2(fullW0, fullW1, address(mp1), address(mp2));
            assertEq(mp1.rewardBalance(), 1 ether);
            assertEq(mp2.rewardBalance(), 1 ether);
        }

        // EOA/empty-code minipool in slot 0 or slot 1 reverts (and rolls back slot 0 distribution).
        address eoaMp = makeAddr("eoaPacked2");
        vm.prank(owner);
        executor.setApprovedMinipool(eoaMp, true);
        uint256 rethBalBefore = address(reth).balance;
        vm.expectRevert();
        vm.prank(operator);
        executor.executeInventoryBurnPacked2(w0, w1, eoaMp, address(mp2));
        vm.expectRevert();
        vm.prank(operator);
        executor.executeInventoryBurnPacked2(w0, w1, address(mp1), eoaMp);
        assertEq(mp1.rewardBalance(), 1 ether, "slot 0 must roll back when slot 1 is EOA");
        assertEq(address(reth).balance, rethBalBefore);

        // Reverting minipool in slot 0 or slot 1 bubbles exact custom error and rolls back slot 0.
        RevertingMinipoolMock revMp = new RevertingMinipoolMock();
        vm.prank(owner);
        executor.setApprovedMinipool(address(revMp), true);
        vm.expectRevert(
            abi.encodeWithSelector(RevertingMinipoolMock.CustomMinipoolFailure.selector, 777)
        );
        vm.prank(operator);
        executor.executeInventoryBurnPacked2(w0, w1, address(revMp), address(mp2));
        vm.expectRevert(
            abi.encodeWithSelector(RevertingMinipoolMock.CustomMinipoolFailure.selector, 777)
        );
        vm.prank(operator);
        executor.executeInventoryBurnPacked2(w0, w1, address(mp1), address(revMp));
        assertEq(mp1.rewardBalance(), 1 ether, "slot 0 must roll back when slot 1 reverts");
        assertEq(address(reth).balance, rethBalBefore);

        // Reverting coinbase, InsufficientEthOut, and InsufficientNetEthAfterBribe roll back BOTH.
        RevertingCoinbaseMock badCoinbase = new RevertingCoinbaseMock();
        vm.coinbase(address(badCoinbase));
        vm.expectRevert(OasisInventoryBurnExecutor.BribeTransferFailed.selector);
        vm.prank(operator);
        executor.executeInventoryBurnPacked2(w0, w1, address(mp1), address(mp2));
        vm.coinbase(coinbase);
        assertEq(mp1.rewardBalance(), 1 ether);
        assertEq(mp2.rewardBalance(), 1 ether);
        assertEq(address(reth).balance, rethBalBefore);

        {
            uint256 expectedEth = reth.getEthValue(2 ether);
            (uint256 slipW0, uint256 slipW1) =
                _packWords(2 ether, expectedEth + 1, 0, 0, uint64(block.timestamp + 60));
            vm.expectRevert(
                abi.encodeWithSelector(
                    OasisInventoryBurnExecutor.InsufficientEthOut.selector,
                    expectedEth,
                    expectedEth + 1
                )
            );
            vm.prank(operator);
            executor.executeInventoryBurnPacked2(slipW0, slipW1, address(mp1), address(mp2));
            assertEq(mp1.rewardBalance(), 1 ether);
            assertEq(mp2.rewardBalance(), 1 ether);
            assertEq(address(reth).balance, rethBalBefore);

            uint256 badMinNet = expectedEth - _BRIBE_WEI + 1;
            (uint256 netW0, uint256 netW1) = _packWords(
                2 ether, expectedEth, _BRIBE_WEI, badMinNet, uint64(block.timestamp + 60)
            );
            vm.expectRevert(
                abi.encodeWithSelector(
                    OasisInventoryBurnExecutor.InsufficientNetEthAfterBribe.selector,
                    expectedEth,
                    _BRIBE_WEI,
                    badMinNet
                )
            );
            vm.prank(operator);
            executor.executeInventoryBurnPacked2(netW0, netW1, address(mp1), address(mp2));
            assertEq(mp1.rewardBalance(), 1 ether);
            assertEq(mp2.rewardBalance(), 1 ether);
            assertEq(address(reth).balance, rethBalBefore);
        }

        // Malicious minipool in slot 0 or slot 1 reentering Packed / Packed1 / Packed2.
        for (uint8 mode = 0; mode < 3; ++mode) {
            ReentrantPacked2MinipoolMock evilMp =
                new ReentrantPacked2MinipoolMock(executor, mode, address(mp2));
            vm.startPrank(owner);
            executor.setApprovedMinipool(address(evilMp), true);
            executor.setOperator(address(evilMp), true);
            vm.stopPrank();

            vm.expectRevert(OasisInventoryBurnExecutor.ReentrantCall.selector);
            vm.prank(operator);
            executor.executeInventoryBurnPacked2(w0, w1, address(evilMp), address(mp2));

            vm.expectRevert(OasisInventoryBurnExecutor.ReentrantCall.selector);
            vm.prank(operator);
            executor.executeInventoryBurnPacked2(w0, w1, address(mp1), address(evilMp));
        }
    }

    function testFuzz_packed2ExecutionAndProfitConservation(
        uint96 burnRaw,
        uint64 bribeRaw,
        uint96 reward0Raw,
        uint96 reward1Raw,
        bool zeroSentinel
    ) public {
        if (zeroSentinel) {
            vm.prank(owner);
            executor.setMinDustSentinelWei(0);
        }
        uint256 maxBurn = zeroSentinel ? 20 ether + 1 : 20 ether;
        uint256 burnAmount = bound(uint256(burnRaw), 1, maxBurn);
        uint256 expectedEth = reth.getEthValue(burnAmount);
        uint256 maxBribe = expectedEth < 0.05 ether ? expectedEth : 0.05 ether;
        uint256 bribeWei = bound(uint256(bribeRaw), 0, maxBribe);
        uint256 reward0Eth = bound(uint256(reward0Raw), 0, 5 ether);
        uint256 reward1Eth = bound(uint256(reward1Raw), 0, 5 ether);

        mp1.setRewardBalance(reward0Eth);
        mp2.setRewardBalance(reward1Eth);

        (uint256 word0, uint256 word1) = _packWords(
            burnAmount, expectedEth, bribeWei, expectedEth - bribeWei, uint64(block.timestamp + 60)
        );

        uint256 cbBefore = coinbase.balance;
        uint256 execEthBefore = address(executor).balance;
        uint256 execRethBefore = reth.balanceOf(address(executor));

        vm.prank(operator);
        uint256 ethOut =
            executor.executeInventoryBurnPacked2(word0, word1, address(mp1), address(mp2));

        assertEq(ethOut, expectedEth);
        assertEq(mp1.rewardBalance(), 0);
        assertEq(mp2.rewardBalance(), 0);
        assertEq(coinbase.balance - cbBefore, bribeWei);
        assertEq(address(executor).balance - execEthBefore, expectedEth - bribeWei);
        assertEq(execRethBefore - reth.balanceOf(address(executor)), burnAmount);
        if (!zeroSentinel) {
            assertGe(reth.balanceOf(address(executor)), 1);
        }
    }

    function testFuzz_packed2ReservedBitsAlwaysRevert(uint96 highBits, address mp0, address mp1_)
        public
    {
        vm.assume(highBits != 0);
        (uint256 w0, uint256 w1) = _defaultPackedWords(1 ether, _BRIBE_WEI);
        uint256 taintedW1 = w1 | (uint256(highBits) << 160);

        vm.expectRevert(OasisInventoryBurnExecutor.InvalidPackedParams.selector);
        vm.prank(operator);
        executor.executeInventoryBurnPacked2(w0, taintedW1, mp0, mp1_);
    }

    struct Packed2GasResult {
        uint256 ethOut;
        uint256 callGas;
        uint256 txGas;
    }

    function test_packedBurn2_gasSavingsVsExact() public {
        uint256 burnAmount = 5 ether;

        // Prime steady-state warm dust sentinel & nonzero coinbase (matches live steady state).
        {
            address[] memory none = new address[](0);
            OasisInventoryBurnExecutor.BurnParams memory primeParams =
                _defaultParams(1, 1 ether, none);
            vm.prank(operator);
            executor.executeInventoryBurn(primeParams);
        }

        uint256 baseSnapshot = vm.snapshotState();

        Packed2GasResult memory exactRes;
        {
            vm.revertToState(baseSnapshot);
            address[] memory twoMps = new address[](2);
            twoMps[0] = address(mp1);
            twoMps[1] = address(mp2);
            OasisInventoryBurnExecutor.ExactBurnParams memory exactParams =
                _defaultExactParams(burnAmount, twoMps);
            vm.prank(operator);
            uint256 g0 = gasleft();
            exactRes.ethOut = executor.executeInventoryBurnExact(exactParams);
            exactRes.callGas = g0 - gasleft();
            exactRes.txGas = IFrameGasVm(address(vm)).lastFrameGas().gasTotalUsed;
        }

        (uint256 w0, uint256 w1) = _defaultPackedWords(burnAmount, _BRIBE_WEI);

        Packed2GasResult memory s1Res;
        {
            vm.revertToState(baseSnapshot);
            vm.prank(operator);
            uint256 g0 = gasleft();
            s1Res.ethOut = executor.executeInventoryBurnPacked2(w0, w1, address(mp1), address(mp2));
            s1Res.callGas = g0 - gasleft();
            s1Res.txGas = IFrameGasVm(address(vm)).lastFrameGas().gasTotalUsed;
        }

        Packed2GasResult memory s0Res;
        {
            vm.revertToState(baseSnapshot);
            vm.prank(owner);
            executor.setMinDustSentinelWei(0);
            vm.prank(operator);
            uint256 g0 = gasleft();
            s0Res.ethOut = executor.executeInventoryBurnPacked2(w0, w1, address(mp1), address(mp2));
            s0Res.callGas = g0 - gasleft();
            s0Res.txGas = IFrameGasVm(address(vm)).lastFrameGas().gasTotalUsed;
        }

        assertEq(s1Res.ethOut, exactRes.ethOut);
        assertEq(s0Res.ethOut, exactRes.ethOut);
        assertLt(s1Res.txGas, exactRes.txGas, "2d packed2(s=1) txGas must beat 2d exact");
        assertGt(exactRes.txGas, s1Res.txGas + 2_000, "2d packed2(s=1) must save > 2k txGas");
        assertLt(s0Res.txGas, s1Res.txGas, "2d packed2(s=0) txGas must beat s=1");
        assertGt(s1Res.txGas, s0Res.txGas + 500, "2d packed2(s=0) must save > 500 txGas vs s=1");
        assertLt(s1Res.callGas, exactRes.callGas, "2d packed2(s=1) callGas must beat 2d exact");
        assertLt(s0Res.callGas, s1Res.callGas, "2d packed2(s=0) callGas must beat s=1");

        console2.log(
            string.concat(
                "2d exactTxGas=",
                vm.toString(exactRes.txGas),
                " packed2TxGas(s=1)=",
                vm.toString(s1Res.txGas),
                " txSaved(s=1)=",
                vm.toString(exactRes.txGas - s1Res.txGas),
                " packed2TxGas(s=0)=",
                vm.toString(s0Res.txGas),
                " txSaved(s=0)=",
                vm.toString(exactRes.txGas - s0Res.txGas)
            )
        );
        console2.log(
            string.concat(
                "2d exactCallGas=",
                vm.toString(exactRes.callGas),
                " packed2CallGas(s=1)=",
                vm.toString(s1Res.callGas),
                " callSaved(s=1)=",
                vm.toString(exactRes.callGas - s1Res.callGas),
                " packed2CallGas(s=0)=",
                vm.toString(s0Res.callGas),
                " callSaved(s=0)=",
                vm.toString(exactRes.callGas - s0Res.callGas)
            )
        );
    }

    // -------------------------------------------------------------------------
    // Wave 46: Canonical EXTCODEHASH zero-SLOAD minipool verification & raw fallback()
    // -------------------------------------------------------------------------

    uint256 private constant _HOT_CONFIG_SLOT = 2;
    uint256 private constant _APPROVED_MINIPOOLS_SLOT = 5;

    function _encodeRawFallback0d(
        uint80 rethBurnAmount,
        uint80 minEthOut,
        uint64 bribeWei,
        uint32 deadline
    ) private pure returns (bytes memory data) {
        data = abi.encodePacked(uint8(0), rethBurnAmount, minEthOut, bribeWei, deadline);
        assertEq(data.length, 33, "0d raw fallback calldata must be 33 bytes");
    }

    function _encodeRawFallback1d(
        uint80 rethBurnAmount,
        uint80 minEthOut,
        uint64 bribeWei,
        uint32 deadline,
        address minipool0
    ) private pure returns (bytes memory data) {
        data = abi.encodePacked(uint8(1), rethBurnAmount, minEthOut, bribeWei, deadline, minipool0);
        assertEq(data.length, 53, "1d raw fallback calldata must be 53 bytes");
    }

    function _encodeRawFallback2d(
        uint80 rethBurnAmount,
        uint80 minEthOut,
        uint64 bribeWei,
        uint32 deadline,
        address minipool0,
        address minipool1
    ) private pure returns (bytes memory data) {
        data = abi.encodePacked(
            uint8(2), rethBurnAmount, minEthOut, bribeWei, deadline, minipool0, minipool1
        );
        assertEq(data.length, 73, "2d raw fallback calldata must be 73 bytes");
    }

    function _defaultRawFallback0d(uint256 burnAmount, uint256 bribeWei)
        private
        view
        returns (bytes memory)
    {
        uint256 expectedEth = reth.getEthValue(burnAmount);
        return _encodeRawFallback0d(
            uint80(burnAmount),
            uint80(expectedEth),
            uint64(bribeWei),
            uint32(vm.getBlockTimestamp() + 60)
        );
    }

    function _defaultRawFallback1d(uint256 burnAmount, uint256 bribeWei, address mp0)
        private
        view
        returns (bytes memory)
    {
        uint256 expectedEth = reth.getEthValue(burnAmount);
        return _encodeRawFallback1d(
            uint80(burnAmount),
            uint80(expectedEth),
            uint64(bribeWei),
            uint32(vm.getBlockTimestamp() + 60),
            mp0
        );
    }

    function _defaultRawFallback2d(uint256 burnAmount, uint256 bribeWei, address mp0, address mp1_)
        private
        view
        returns (bytes memory)
    {
        uint256 expectedEth = reth.getEthValue(burnAmount);
        return _encodeRawFallback2d(
            uint80(burnAmount),
            uint80(expectedEth),
            uint64(bribeWei),
            uint32(vm.getBlockTimestamp() + 60),
            mp0,
            mp1_
        );
    }

    function _calldataGas(bytes memory data) private pure returns (uint256 gasCost) {
        uint256 len = data.length;
        for (uint256 i = 0; i < len; ++i) {
            gasCost += data[i] == 0 ? 4 : 16;
        }
    }

    function _replaceBytes32InBytecode(bytes memory code, bytes32 needle, bytes32 replacement)
        private
        pure
        returns (bytes memory patched, uint256 replacedCount)
    {
        patched = new bytes(code.length);
        for (uint256 i = 0; i < code.length; ++i) {
            patched[i] = code[i];
        }
        if (code.length < 32) return (patched, 0);
        uint256 limit = code.length - 32;
        for (uint256 i = 0; i <= limit; ++i) {
            bytes32 chunk;
            assembly {
                chunk := mload(add(add(patched, 0x20), i))
            }
            if (chunk == needle) {
                assembly {
                    mstore(add(add(patched, 0x20), i), replacement)
                }
                ++replacedCount;
                i += 31;
            }
        }
    }

    function _execFallback(address target, address caller, bytes memory data)
        private
        returns (bool ok, bytes memory ret)
    {
        vm.prank(caller);
        (ok, ret) = target.call(data);
    }

    function _assertFallbackRevert(
        address target,
        address caller,
        bytes memory data,
        bytes memory expectedErr
    ) private {
        (bool ok, bytes memory ret) = _execFallback(target, caller, data);
        assertFalse(ok, "fallback call must revert");
        assertEq(ret, expectedErr, "unexpected fallback revert reason");
    }

    function _deployCanonicalCodehashPatchedExecutor(bytes32 v3Hash, bytes32 legacyHash)
        private
        returns (OasisInventoryBurnExecutor patchedExec)
    {
        patchedExec = new OasisInventoryBurnExecutor(
            address(reth), owner, guardian, treasury, revenueSink
        );
        vm.prank(owner);
        patchedExec.setOperator(operator, true);
        reth.mint(address(patchedExec), 20 ether + 1);
        vm.deal(address(patchedExec), 10 ether);

        bytes memory runtime = address(patchedExec).code;
        (bytes memory step1, uint256 v3Hits) =
            _replaceBytes32InBytecode(runtime, patchedExec.ROCKET_MINIPOOL_V3_CODEHASH(), v3Hash);
        (bytes memory step2, uint256 legacyHits) = _replaceBytes32InBytecode(
            step1, patchedExec.ROCKET_MINIPOOL_LEGACY_CODEHASH(), legacyHash
        );
        assertGe(v3Hits, 1, "ROCKET_MINIPOOL_V3_CODEHASH must be present in runtime bytecode");
        assertGe(
            legacyHits, 1, "ROCKET_MINIPOOL_LEGACY_CODEHASH must be present in runtime bytecode"
        );
        vm.etch(address(patchedExec), step2);
    }

    function _containsSlot(bytes32[] memory slots, bytes32 target) private pure returns (bool) {
        for (uint256 i = 0; i < slots.length; ++i) {
            if (slots[i] == target) return true;
        }
        return false;
    }

    function test_setAllowCanonicalMinipoolCodehash_ownerOnlyEventNoStateChangeAndNoCrosstalk()
        public
    {
        assertFalse(executor.allowCanonicalMinipoolCodehash());

        // Non-owner callers (attacker, operator, guardian) revert OwnableUnauthorizedAccount.
        address[3] memory nonOwners = [attacker, operator, guardian];
        for (uint256 i = 0; i < nonOwners.length; ++i) {
            vm.expectRevert(
                abi.encodeWithSelector(Ownable.OwnableUnauthorizedAccount.selector, nonOwners[i])
            );
            vm.prank(nonOwners[i]);
            executor.setAllowCanonicalMinipoolCodehash(true);
        }

        // Setting false when already false reverts NoStateChange().
        vm.expectRevert(OasisInventoryBurnExecutor.NoStateChange.selector);
        vm.prank(owner);
        executor.setAllowCanonicalMinipoolCodehash(false);

        // Enabling emits CanonicalMinipoolCodehashAllowedSet(true, owner).
        vm.expectEmit(true, false, false, true, address(executor));
        emit OasisInventoryBurnExecutor.CanonicalMinipoolCodehashAllowedSet(true, owner);
        vm.prank(owner);
        executor.setAllowCanonicalMinipoolCodehash(true);
        assertTrue(executor.allowCanonicalMinipoolCodehash());

        // Setting true when already true reverts NoStateChange().
        vm.expectRevert(OasisInventoryBurnExecutor.NoStateChange.selector);
        vm.prank(owner);
        executor.setAllowCanonicalMinipoolCodehash(true);

        // Pack ALL `_hotConfig` fields to max bit boundaries simultaneously -> zero crosstalk.
        uint256 maxSentinel = (uint256(1) << 29) - 1;
        assertEq(maxSentinel, 536_870_911);
        vm.startPrank(owner);
        executor.setMaxBribeWei(type(uint64).max);
        executor.setMinDustSentinelWei(maxSentinel);
        executor.setPaused(true);
        vm.stopPrank();

        assertTrue(executor.paused());
        assertTrue(executor.enforceMinipoolAllowlist());
        assertTrue(executor.allowCanonicalMinipoolCodehash());
        assertEq(executor.maxBribeWei(), type(uint64).max);
        assertEq(executor.minDustSentinelWei(), maxSentinel);

        // Disabling canonical bit preserves maxBribeWei, maxSentinel, paused, allowlist, operator.
        vm.expectEmit(true, false, false, true, address(executor));
        emit OasisInventoryBurnExecutor.CanonicalMinipoolCodehashAllowedSet(false, owner);
        vm.prank(owner);
        executor.setAllowCanonicalMinipoolCodehash(false);

        assertFalse(executor.allowCanonicalMinipoolCodehash());
        assertTrue(executor.paused());
        assertTrue(executor.enforceMinipoolAllowlist());
        assertEq(executor.maxBribeWei(), type(uint64).max);
        assertEq(executor.minDustSentinelWei(), maxSentinel);

        // Toggling sentinel back to 0 and bribe back to 0 does not touch canonical bit.
        vm.startPrank(owner);
        executor.setAllowCanonicalMinipoolCodehash(true);
        executor.setMinDustSentinelWei(0);
        executor.setMaxBribeWei(0);
        executor.setEnforceMinipoolAllowlist(false);
        executor.setPaused(false);
        vm.stopPrank();

        assertTrue(executor.allowCanonicalMinipoolCodehash());
        assertFalse(executor.paused());
        assertFalse(executor.enforceMinipoolAllowlist());
        assertEq(executor.maxBribeWei(), 0);
        assertEq(executor.minDustSentinelWei(), 0);
    }

    function test_canonicalMinipoolCodehash_vmEtchV3AndLegacyBypassSloadAndRejectTampered() public {
        // Unmodified production executor rejects non-canonical unapproved contracts even when enabled.
        MockRocketMinipool unapprovedMock = new MockRocketMinipool(payable(address(reth)));
        vm.prank(owner);
        executor.setAllowCanonicalMinipoolCodehash(true);
        _assertFallbackRevert(
            address(executor),
            operator,
            _defaultRawFallback1d(1 ether, _BRIBE_WEI, address(unapprovedMock)),
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.UnapprovedMinipool.selector, address(unapprovedMock)
            )
        );
        vm.prank(owner);
        executor.setAllowCanonicalMinipoolCodehash(false);

        // Build distinct V3 and Legacy minipool bytecodes + 1-byte tampered bytecode.
        bytes memory v3Code = address(mp1).code;
        MockLegacyRocketMinipool legacyProto = new MockLegacyRocketMinipool(payable(address(reth)));
        bytes memory legacyCode = address(legacyProto).code;
        bytes memory tamperedCode = bytes.concat(v3Code, hex"00");
        assertTrue(keccak256(v3Code) != keccak256(legacyCode), "V3 and legacy hashes must differ");
        assertTrue(
            keccak256(tamperedCode) != keccak256(v3Code), "tampered hash must differ from V3"
        );

        address mpV3 = makeAddr("canonicalV3Mp");
        address mpLegacy = makeAddr("canonicalLegacyMp");
        address mpTampered = makeAddr("tamperedMp");
        vm.etch(mpV3, v3Code);
        vm.etch(mpLegacy, legacyCode);
        vm.etch(mpTampered, tamperedCode);
        vm.deal(mpV3, 5 ether);
        vm.deal(mpLegacy, 5 ether);
        vm.deal(mpTampered, 5 ether);
        MockRocketMinipool(payable(mpV3)).setRewardBalance(0.5 ether);
        MockLegacyRocketMinipool(payable(mpLegacy)).setRewardBalance(0.5 ether);
        MockRocketMinipool(payable(mpTampered)).setRewardBalance(0.5 ether);

        OasisInventoryBurnExecutor patchedExec =
            _deployCanonicalCodehashPatchedExecutor(keccak256(v3Code), keccak256(legacyCode));

        assertTrue(patchedExec.enforceMinipoolAllowlist());
        assertFalse(patchedExec.allowCanonicalMinipoolCodehash());
        assertFalse(patchedExec.approvedMinipools(mpV3));
        assertFalse(patchedExec.approvedMinipools(mpLegacy));

        // While canonical mode is OFF (default), unapproved V3/Legacy revert across all 5 paths.
        {
            (uint256 w0, uint256 w1) = _defaultPackedWords(1 ether, _BRIBE_WEI);
            vm.expectRevert(
                abi.encodeWithSelector(OasisInventoryBurnExecutor.UnapprovedMinipool.selector, mpV3)
            );
            vm.prank(operator);
            patchedExec.executeInventoryBurnPacked1(w0, w1, mpV3);

            _assertFallbackRevert(
                address(patchedExec),
                operator,
                _defaultRawFallback1d(1 ether, _BRIBE_WEI, mpLegacy),
                abi.encodeWithSelector(
                    OasisInventoryBurnExecutor.UnapprovedMinipool.selector, mpLegacy
                )
            );
        }

        // Enable canonical codehash verification while keeping `enforceMinipoolAllowlist == true`.
        vm.prank(owner);
        patchedExec.setAllowCanonicalMinipoolCodehash(true);
        uint256 canonicalSnap = vm.snapshotState();

        _assertCanonicalAllFivePaths(patchedExec, canonicalSnap, mpV3, mpLegacy);
        _assertCanonicalZeroSloadAccesses(patchedExec, canonicalSnap, mpV3, mpLegacy);
        _assertTamperedMinipoolRejected(patchedExec, canonicalSnap, mpV3, mpTampered);
    }

    function _assertCanonicalAllFivePaths(
        OasisInventoryBurnExecutor patchedExec,
        uint256 canonicalSnap,
        address mpV3,
        address mpLegacy
    ) private {
        address[] memory pair = new address[](2);
        pair[0] = mpV3;
        pair[1] = mpLegacy;

        // executeInventoryBurn (guarded)
        vm.revertToState(canonicalSnap);
        OasisInventoryBurnExecutor.BurnParams memory burnParams = _defaultParams(1, 1 ether, pair);
        vm.prank(operator);
        (bool executed,,) = patchedExec.executeInventoryBurn(burnParams);
        assertTrue(executed);
        assertEq(MockRocketMinipool(payable(mpV3)).rewardBalance(), 0);
        assertEq(MockLegacyRocketMinipool(payable(mpLegacy)).rewardBalance(), 0);

        // executeInventoryBurnExact
        vm.revertToState(canonicalSnap);
        OasisInventoryBurnExecutor.ExactBurnParams memory exactParams =
            _defaultExactParams(1 ether, pair);
        vm.prank(operator);
        uint256 exactOut = patchedExec.executeInventoryBurnExact(exactParams);
        assertEq(exactOut, reth.getEthValue(1 ether));
        assertEq(MockRocketMinipool(payable(mpV3)).rewardBalance(), 0);
        assertEq(MockLegacyRocketMinipool(payable(mpLegacy)).rewardBalance(), 0);

        // executeInventoryBurnPacked1 (V3 and Legacy)
        vm.revertToState(canonicalSnap);
        (uint256 w0, uint256 w1) = _defaultPackedWords(1 ether, _BRIBE_WEI);
        vm.prank(operator);
        assertEq(patchedExec.executeInventoryBurnPacked1(w0, w1, mpV3), reth.getEthValue(1 ether));
        vm.prank(operator);
        assertEq(
            patchedExec.executeInventoryBurnPacked1(w0, w1, mpLegacy), reth.getEthValue(1 ether)
        );

        // executeInventoryBurnPacked2 (V3 + Legacy)
        vm.revertToState(canonicalSnap);
        vm.prank(operator);
        assertEq(
            patchedExec.executeInventoryBurnPacked2(w0, w1, mpV3, mpLegacy),
            reth.getEthValue(1 ether)
        );
    }

    function _assertCanonicalZeroSloadAccesses(
        OasisInventoryBurnExecutor patchedExec,
        uint256 canonicalSnap,
        address mpV3,
        address mpLegacy
    ) private {
        bytes32 slotV3 = keccak256(abi.encode(mpV3, _APPROVED_MINIPOOLS_SLOT));
        bytes32 slotLegacy = keccak256(abi.encode(mpLegacy, _APPROVED_MINIPOOLS_SLOT));

        // Canonical 1d fallback: reads ONLY `_hotConfig` (slot 2), 0 writes, 0 allowlist SLOAD!
        {
            vm.revertToState(canonicalSnap);
            vm.record();
            (bool ok1, bytes memory ret1) = _execFallback(
                address(patchedExec), operator, _defaultRawFallback1d(1 ether, _BRIBE_WEI, mpV3)
            );
            (bytes32[] memory reads1, bytes32[] memory writes1) = vm.accesses(address(patchedExec));
            assertTrue(ok1);
            assertEq(ret1.length, 0);
            assertEq(reads1.length, 1, "canonical 1d must read ONLY _hotConfig slot");
            assertEq(reads1[0], bytes32(_HOT_CONFIG_SLOT));
            assertFalse(_containsSlot(reads1, slotV3), "canonical 1d must skip approvedMinipools");
            assertEq(writes1.length, 0, "canonical 1d must perform zero persistent writes");
        }

        // Canonical 2d fallback: reads ONLY `_hotConfig` (slot 2), skips BOTH allowlist SLOADs!
        {
            vm.revertToState(canonicalSnap);
            vm.record();
            (bool ok2, bytes memory ret2) = _execFallback(
                address(patchedExec),
                operator,
                _defaultRawFallback2d(1 ether, _BRIBE_WEI, mpV3, mpLegacy)
            );
            (bytes32[] memory reads2, bytes32[] memory writes2) = vm.accesses(address(patchedExec));
            assertTrue(ok2);
            assertEq(ret2.length, 0);
            assertEq(reads2.length, 1, "canonical 2d must read ONLY _hotConfig slot");
            assertEq(reads2[0], bytes32(_HOT_CONFIG_SLOT));
            assertFalse(_containsSlot(reads2, slotV3), "canonical 2d must skip mpV3 SLOAD");
            assertFalse(_containsSlot(reads2, slotLegacy), "canonical 2d must skip mpLegacy SLOAD");
            assertEq(writes2.length, 0, "canonical 2d must perform zero persistent writes");
        }

        // Contrast: allowlist path (canonical OFF, vm.store cold allowlist slots) reads slots!
        {
            vm.revertToState(canonicalSnap);
            vm.prank(owner);
            patchedExec.setAllowCanonicalMinipoolCodehash(false);
            vm.store(address(patchedExec), slotV3, bytes32(uint256(1)));
            vm.store(address(patchedExec), slotLegacy, bytes32(uint256(1)));
            vm.record();
            (bool okAllow2,) = _execFallback(
                address(patchedExec),
                operator,
                _defaultRawFallback2d(1 ether, _BRIBE_WEI, mpV3, mpLegacy)
            );
            (bytes32[] memory allowReads2,) = vm.accesses(address(patchedExec));
            assertTrue(okAllow2);
            assertTrue(_containsSlot(allowReads2, slotV3), "allowlist path must read mpV3 slot");
            assertTrue(
                _containsSlot(allowReads2, slotLegacy), "allowlist path must read mpLegacy slot"
            );
        }
    }

    function _assertTamperedMinipoolRejected(
        OasisInventoryBurnExecutor patchedExec,
        uint256 canonicalSnap,
        address mpV3,
        address mpTampered
    ) private {
        vm.revertToState(canonicalSnap);
        bytes memory expectedTamperErr = abi.encodeWithSelector(
            OasisInventoryBurnExecutor.UnapprovedMinipool.selector, mpTampered
        );
        address[] memory badArr = new address[](1);
        badArr[0] = mpTampered;
        (uint256 w0, uint256 w1) = _defaultPackedWords(1 ether, _BRIBE_WEI);

        OasisInventoryBurnExecutor.BurnParams memory badBurnParams =
            _defaultParams(1, 1 ether, badArr);
        vm.expectRevert(expectedTamperErr);
        vm.prank(operator);
        patchedExec.executeInventoryBurn(badBurnParams);

        OasisInventoryBurnExecutor.ExactBurnParams memory badExactParams =
            _defaultExactParams(1 ether, badArr);
        vm.expectRevert(expectedTamperErr);
        vm.prank(operator);
        patchedExec.executeInventoryBurnExact(badExactParams);

        vm.expectRevert(expectedTamperErr);
        vm.prank(operator);
        patchedExec.executeInventoryBurnPacked1(w0, w1, mpTampered);

        vm.expectRevert(expectedTamperErr);
        vm.prank(operator);
        patchedExec.executeInventoryBurnPacked2(w0, w1, mpV3, mpTampered);

        _assertFallbackRevert(
            address(patchedExec),
            operator,
            _defaultRawFallback1d(1 ether, _BRIBE_WEI, mpTampered),
            expectedTamperErr
        );
        _assertFallbackRevert(
            address(patchedExec),
            operator,
            _defaultRawFallback2d(1 ether, _BRIBE_WEI, mpV3, mpTampered),
            expectedTamperErr
        );

        // Explicit allowlist fallback still authorizes non-canonical contracts.
        vm.prank(owner);
        patchedExec.setApprovedMinipool(mpTampered, true);
        (bool okApproved, bytes memory retApproved) = _execFallback(
            address(patchedExec), operator, _defaultRawFallback1d(1 ether, _BRIBE_WEI, mpTampered)
        );
        assertTrue(okApproved);
        assertEq(retApproved.length, 0);
        assertEq(MockRocketMinipool(payable(mpTampered)).rewardBalance(), 0);
    }

    function test_fallback_0d_1d_2d_happyPathsAndParityWithPacked() public {
        // Leave rETH short of burn proceeds until both minipools distribute on 2d.
        uint256 burnAmount = 3 ether;
        uint256 expectedEth = reth.getEthValue(burnAmount);
        vm.deal(address(reth), expectedEth - 1 ether);
        mp1.setRewardBalance(0.6 ether);
        mp2.setRewardBalance(0.7 ether);
        uint256 snap = vm.snapshotState();

        // 0d (33 B) happy path with sentinel == 1.
        {
            vm.revertToState(snap);
            vm.deal(address(reth), 50 ether);
            uint256 cbBefore = coinbase.balance;
            uint256 execEthBefore = address(executor).balance;
            uint256 execRethBefore = reth.balanceOf(address(executor));
            uint64 nonceBefore = executor.lastNonce();

            bytes memory cd0 = _defaultRawFallback0d(burnAmount, _BRIBE_WEI);
            assertEq(cd0.length, 33);
            (bool ok, bytes memory ret) = _execFallback(address(executor), operator, cd0);
            assertTrue(ok);
            assertEq(ret.length, 0, "fallback must return empty bytes");
            assertEq(coinbase.balance - cbBefore, _BRIBE_WEI);
            assertEq(address(executor).balance - execEthBefore, expectedEth - _BRIBE_WEI);
            assertEq(execRethBefore - reth.balanceOf(address(executor)), burnAmount);
            assertEq(executor.lastNonce(), nonceBefore);
        }

        // 1d (53 B) happy path distributing mp1 before burn.
        {
            vm.revertToState(snap);
            vm.deal(address(reth), expectedEth - 0.5 ether);
            mp1.setRewardBalance(1 ether);
            uint256 cbBefore = coinbase.balance;
            uint256 execEthBefore = address(executor).balance;
            uint256 execRethBefore = reth.balanceOf(address(executor));

            bytes memory cd1 = _defaultRawFallback1d(burnAmount, _BRIBE_WEI, address(mp1));
            assertEq(cd1.length, 53);
            (bool ok, bytes memory ret) = _execFallback(address(executor), operator, cd1);
            assertTrue(ok);
            assertEq(ret.length, 0);
            assertEq(mp1.rewardBalance(), 0, "mp1 must be distributed before burn");
            assertEq(coinbase.balance - cbBefore, _BRIBE_WEI);
            assertEq(address(executor).balance - execEthBefore, expectedEth - _BRIBE_WEI);
            assertEq(execRethBefore - reth.balanceOf(address(executor)), burnAmount);
        }

        // 2d (73 B) happy path distributing both mp1 & mp2 before burn + parity with Packed2.
        {
            vm.revertToState(snap);
            (uint256 w0, uint256 w1) = _defaultPackedWords(burnAmount, _BRIBE_WEI);
            uint256 cbPackedBefore = coinbase.balance;
            uint256 execPackedBefore = address(executor).balance;
            vm.prank(operator);
            executor.executeInventoryBurnPacked2(w0, w1, address(mp1), address(mp2));
            uint256 cbPackedGain = coinbase.balance - cbPackedBefore;
            uint256 execPackedGain = address(executor).balance - execPackedBefore;
            uint256 rethPackedAfter = reth.balanceOf(address(executor));

            vm.revertToState(snap);
            uint256 cbFbBefore = coinbase.balance;
            uint256 execFbBefore = address(executor).balance;
            bytes memory cd2 =
                _defaultRawFallback2d(burnAmount, _BRIBE_WEI, address(mp1), address(mp2));
            assertEq(cd2.length, 73);
            (bool ok, bytes memory ret) = _execFallback(address(executor), operator, cd2);
            assertTrue(ok);
            assertEq(ret.length, 0);
            assertEq(mp1.rewardBalance(), 0);
            assertEq(mp2.rewardBalance(), 0);
            assertEq(coinbase.balance - cbFbBefore, cbPackedGain);
            assertEq(address(executor).balance - execFbBefore, execPackedGain);
            assertEq(reth.balanceOf(address(executor)), rethPackedAfter);
        }

        // Secondary operator, owner fallback, operator revocation, and plain ETH receive().
        {
            vm.revertToState(snap);
            vm.deal(address(reth), 50 ether);
            address op2 = makeAddr("fallbackOp2");
            vm.prank(owner);
            executor.setOperator(op2, true);

            bytes memory cd0 = _defaultRawFallback0d(1 ether, _BRIBE_WEI);
            (bool okOp1,) = _execFallback(address(executor), operator, cd0);
            assertTrue(okOp1, "secondary operator via isOperator must succeed");
            (bool okOp2,) = _execFallback(address(executor), op2, cd0);
            assertTrue(okOp2, "fast-path operator must succeed");
            (bool okOwner,) = _execFallback(address(executor), owner, cd0);
            assertTrue(okOwner, "owner fallback must succeed");

            vm.prank(owner);
            executor.setOperator(op2, false);
            _assertFallbackRevert(
                address(executor),
                op2,
                cd0,
                abi.encodeWithSelector(
                    OasisInventoryBurnExecutor.UnauthorizedOperator.selector, op2
                )
            );

            // Plain ETH transfer (`calldatasize == 0`) still works via `receive()`.
            uint256 balBefore = address(executor).balance;
            vm.deal(attacker, 1 ether);
            vm.prank(attacker);
            (bool sent,) = address(executor).call{ value: 0.25 ether }("");
            assertTrue(sent, "receive() must still accept plain ETH transfers");
            assertEq(address(executor).balance - balBefore, 0.25 ether);
        }
    }

    function test_fallback_0d_sentinelOneChecksBalanceOf() public {
        uint256 burnAmount = 4 ether;
        bytes memory cd0 = _defaultRawFallback0d(burnAmount, _BRIBE_WEI);
        // 1 call inside fallback (sentinel > 0 guard) + 1 call in the post-assertion below.
        vm.expectCall(
            address(reth), abi.encodeCall(IRocketTokenRETH.balanceOf, (address(executor))), 2
        );
        (bool ok, bytes memory ret) = _execFallback(address(executor), operator, cd0);
        assertTrue(ok);
        assertEq(ret.length, 0);
        assertEq(reth.balanceOf(address(executor)), 16 ether + 1);
    }

    function test_fallback_0d_sentinelZeroSkipsBalanceOf() public {
        vm.prank(owner);
        executor.setMinDustSentinelWei(0);
        uint256 fullBal = reth.balanceOf(address(executor));
        bytes memory cdFull = _defaultRawFallback0d(fullBal, 0);
        // Expect 0 calls to `balanceOf(address(executor))` during fallback execution with sentinel 0.
        vm.expectCall(
            address(reth), abi.encodeCall(IRocketTokenRETH.balanceOf, (address(executor))), 0
        );
        (bool ok, bytes memory ret) = _execFallback(address(executor), operator, cdFull);
        assertTrue(ok);
        assertEq(ret.length, 0);

        // Over-burning 1 wei confirms full balance was burned and bubbles `RETH_TOKEN.burn` revert.
        _assertFallbackRevert(
            address(executor),
            operator,
            _encodeRawFallback0d(1, 0, 0, uint32(block.timestamp + 60)),
            abi.encodeWithSignature("Error(string)", "BALANCE")
        );
    }

    function test_fallback_maxBitWidthBoundariesZeroTruncation() public {
        vm.startPrank(owner);
        executor.setMinDustSentinelWei(0);
        executor.setMaxBribeWei(type(uint64).max);
        vm.stopPrank();

        // Warp to max uint32 timestamp so `deadline == type(uint32).max` passes exact boundary.
        vm.warp(type(uint32).max);
        reth.setExchangeRateWad(1e18);

        uint80 maxBurn = type(uint80).max;
        uint64 maxBribe = type(uint64).max;
        uint256 currentReth = reth.balanceOf(address(executor));
        reth.mint(address(executor), uint256(maxBurn) - currentReth);
        vm.deal(address(reth), uint256(maxBurn));

        bytes memory cd2 = _encodeRawFallback2d(
            maxBurn, maxBurn, maxBribe, type(uint32).max, address(mp1), address(mp2)
        );
        assertEq(cd2.length, 73);

        uint256 cbBefore = coinbase.balance;
        uint256 execEthBefore = address(executor).balance;

        (bool ok, bytes memory ret) = _execFallback(address(executor), operator, cd2);
        assertTrue(ok);
        assertEq(ret.length, 0);
        assertEq(coinbase.balance - cbBefore, uint256(maxBribe));
        assertEq(address(executor).balance - execEthBefore, uint256(maxBurn) - uint256(maxBribe));
        assertEq(reth.balanceOf(address(executor)), 0);
        assertEq(mp1.rewardBalance(), 0);
        assertEq(mp2.rewardBalance(), 0);
    }

    function _assertFallbackBadLengthsModesAndValue() private {
        bytes memory invalidErr =
            abi.encodeWithSelector(OasisInventoryBurnExecutor.InvalidPackedParams.selector);

        // Wrong lengths across all modes.
        {
            uint256[10] memory badLens = [uint256(1), 4, 32, 34, 52, 54, 72, 74, 93, 100];
            for (uint256 i = 0; i < badLens.length; ++i) {
                bytes memory bad = new bytes(badLens[i]);
                // Use byte[0] = 0x00 so first 4 bytes cannot match any contract selector.
                _assertFallbackRevert(address(executor), operator, bad, invalidErr);
            }
        }

        // Bad mode bytes (0x03, 0xff) with 33B, 53B, 73B, 93B lengths.
        {
            uint8[2] memory badModes = [uint8(3), uint8(0xff)];
            uint256[4] memory lens = [uint256(33), 53, 73, 93];
            for (uint256 m = 0; m < badModes.length; ++m) {
                for (uint256 l = 0; l < lens.length; ++l) {
                    bytes memory payload = new bytes(lens[l]);
                    payload[0] = bytes1(badModes[m]);
                    _assertFallbackRevert(address(executor), operator, payload, invalidErr);
                }
            }
        }

        // Mode/length mismatches (0x00 w/ 53B/73B, 0x01 w/ 33B/73B, 0x02 w/ 33B/53B).
        {
            bytes memory cd0 = _defaultRawFallback0d(1 ether, _BRIBE_WEI);
            _assertFallbackRevert(
                address(executor), operator, bytes.concat(cd0, bytes20(address(mp1))), invalidErr
            );
            _assertFallbackRevert(
                address(executor),
                operator,
                bytes.concat(cd0, bytes20(address(mp1)), bytes20(address(mp2))),
                invalidErr
            );
        }
        {
            bytes memory cd1 = _defaultRawFallback1d(1 ether, _BRIBE_WEI, address(mp1));
            _assertFallbackRevert(
                address(executor),
                operator,
                abi.encodePacked(
                    uint8(1),
                    uint80(1 ether),
                    uint80(1 ether),
                    uint64(0),
                    uint32(block.timestamp + 60)
                ),
                invalidErr
            );
            _assertFallbackRevert(
                address(executor), operator, bytes.concat(cd1, bytes20(address(mp2))), invalidErr
            );
        }
        {
            _assertFallbackRevert(
                address(executor),
                operator,
                abi.encodePacked(
                    uint8(2),
                    uint80(1 ether),
                    uint80(1 ether),
                    uint64(0),
                    uint32(block.timestamp + 60)
                ),
                invalidErr
            );
            _assertFallbackRevert(
                address(executor),
                operator,
                abi.encodePacked(
                    uint8(2),
                    uint80(1 ether),
                    uint80(1 ether),
                    uint64(0),
                    uint32(block.timestamp + 60),
                    address(mp1)
                ),
                invalidErr
            );
        }

        // Non-zero msg.value on non-payable fallback reverts for 33B, 53B, 73B.
        {
            vm.deal(operator, 1 ether);
            vm.prank(operator);
            (bool okVal0,) =
                address(executor).call{ value: 1 }(_defaultRawFallback0d(1 ether, _BRIBE_WEI));
            assertFalse(okVal0, "non-payable fallback must reject msg.value > 0 on 33B");
            vm.prank(operator);
            (bool okVal1,) = address(executor).call{ value: 1 }(
                _defaultRawFallback1d(1 ether, _BRIBE_WEI, address(mp1))
            );
            assertFalse(okVal1, "non-payable fallback must reject msg.value > 0 on 53B");
            vm.prank(operator);
            (bool okVal2,) = address(executor).call{ value: 1 }(
                _defaultRawFallback2d(1 ether, _BRIBE_WEI, address(mp1), address(mp2))
            );
            assertFalse(okVal2, "non-payable fallback must reject msg.value > 0 on 73B");
        }
    }

    function _assertFallbackAuthPauseParamsAndMinipools() private {
        // Unauthorized caller and paused executor on 0d, 1d, 2d.
        {
            bytes memory cd0 = _defaultRawFallback0d(2 ether, _BRIBE_WEI);
            bytes memory cd1 = _defaultRawFallback1d(2 ether, _BRIBE_WEI, address(mp1));
            bytes memory cd2 =
                _defaultRawFallback2d(2 ether, _BRIBE_WEI, address(mp1), address(mp2));

            bytes memory unauthErr = abi.encodeWithSelector(
                OasisInventoryBurnExecutor.UnauthorizedOperator.selector, attacker
            );
            _assertFallbackRevert(address(executor), attacker, cd0, unauthErr);
            _assertFallbackRevert(address(executor), attacker, cd1, unauthErr);
            _assertFallbackRevert(address(executor), attacker, cd2, unauthErr);

            vm.prank(guardian);
            executor.setPaused(true);
            bytes memory pauseErr =
                abi.encodeWithSelector(OasisInventoryBurnExecutor.ExecutorPaused.selector);
            _assertFallbackRevert(address(executor), operator, cd0, pauseErr);
            _assertFallbackRevert(address(executor), operator, cd1, pauseErr);
            _assertFallbackRevert(address(executor), operator, cd2, pauseErr);
            vm.prank(owner);
            executor.setPaused(false);
        }

        // Expired deadline, zero burn amount, bribe cap, and minEthOut < bribeWei.
        {
            uint32 expired = uint32(block.timestamp - 1);
            bytes memory expErr = abi.encodeWithSelector(
                OasisInventoryBurnExecutor.DeadlinePassed.selector, uint64(expired)
            );
            _assertFallbackRevert(
                address(executor),
                operator,
                _encodeRawFallback0d(uint80(1 ether), uint80(1 ether), 0, expired),
                expErr
            );
            _assertFallbackRevert(
                address(executor),
                operator,
                _encodeRawFallback1d(uint80(1 ether), uint80(1 ether), 0, expired, address(mp1)),
                expErr
            );

            uint32 dl = uint32(block.timestamp + 60);
            bytes memory zeroAmtErr =
                abi.encodeWithSelector(OasisInventoryBurnExecutor.ZeroAmount.selector);
            _assertFallbackRevert(
                address(executor), operator, _encodeRawFallback0d(0, 0, 0, dl), zeroAmtErr
            );
            _assertFallbackRevert(
                address(executor),
                operator,
                _encodeRawFallback1d(0, 0, 0, dl, address(mp1)),
                zeroAmtErr
            );

            uint64 overCap = uint64(0.05 ether + 1);
            bytes memory bribeCapErr = abi.encodeWithSelector(
                OasisInventoryBurnExecutor.BribeExceedsCap.selector, uint256(overCap), 0.05 ether
            );
            _assertFallbackRevert(
                address(executor),
                operator,
                _encodeRawFallback0d(uint80(2 ether), 0, overCap, dl),
                bribeCapErr
            );
            _assertFallbackRevert(
                address(executor),
                operator,
                _encodeRawFallback1d(uint80(2 ether), uint80(overCap), overCap, dl, address(mp1)),
                bribeCapErr
            );

            bytes memory invalidErr =
                abi.encodeWithSelector(OasisInventoryBurnExecutor.InvalidPackedParams.selector);
            _assertFallbackRevert(
                address(executor),
                operator,
                _encodeRawFallback0d(
                    uint80(2 ether), uint80(_BRIBE_WEI - 1), uint64(_BRIBE_WEI), dl
                ),
                invalidErr
            );
            _assertFallbackRevert(
                address(executor),
                operator,
                _encodeRawFallback2d(
                    uint80(2 ether),
                    uint80(_BRIBE_WEI - 1),
                    uint64(_BRIBE_WEI),
                    dl,
                    address(mp1),
                    address(mp2)
                ),
                invalidErr
            );
        }

        // Zero minipool, duplicate minipool, and unapproved contract minipool.
        {
            bytes memory zeroAddrErr =
                abi.encodeWithSelector(OasisInventoryBurnExecutor.ZeroAddress.selector);
            _assertFallbackRevert(
                address(executor),
                operator,
                _defaultRawFallback1d(1 ether, _BRIBE_WEI, address(0)),
                zeroAddrErr
            );
            _assertFallbackRevert(
                address(executor),
                operator,
                _defaultRawFallback2d(1 ether, _BRIBE_WEI, address(0), address(mp2)),
                zeroAddrErr
            );
            _assertFallbackRevert(
                address(executor),
                operator,
                _defaultRawFallback2d(1 ether, _BRIBE_WEI, address(mp1), address(0)),
                zeroAddrErr
            );
            _assertFallbackRevert(
                address(executor),
                operator,
                _defaultRawFallback2d(1 ether, _BRIBE_WEI, address(0), address(0)),
                zeroAddrErr
            );

            _assertFallbackRevert(
                address(executor),
                operator,
                _defaultRawFallback2d(1 ether, _BRIBE_WEI, address(mp1), address(mp1)),
                abi.encodeWithSelector(OasisInventoryBurnExecutor.InvalidPackedParams.selector)
            );

            MockRocketMinipool unapproved = new MockRocketMinipool(payable(address(reth)));
            bytes memory unapprovedErr = abi.encodeWithSelector(
                OasisInventoryBurnExecutor.UnapprovedMinipool.selector, address(unapproved)
            );
            _assertFallbackRevert(
                address(executor),
                operator,
                _defaultRawFallback1d(1 ether, _BRIBE_WEI, address(unapproved)),
                unapprovedErr
            );
            _assertFallbackRevert(
                address(executor),
                operator,
                _defaultRawFallback2d(1 ether, _BRIBE_WEI, address(mp1), address(unapproved)),
                unapprovedErr
            );
        }
    }

    function test_fallback_enforcesAllNegativeGuards() public {
        _assertFallbackBadLengthsModesAndValue();
        _assertFallbackAuthPauseParamsAndMinipools();

        uint32 dl = uint32(block.timestamp + 60);
        uint256 rethBalBefore = address(reth).balance;

        // Sentinel violation reverts BEFORE touching any minipool.
        {
            uint256 initialBal = reth.balanceOf(address(executor));
            bytes memory cdFull = _encodeRawFallback2d(
                uint80(initialBal),
                uint80(reth.getEthValue(initialBal)),
                0,
                dl,
                address(mp1),
                address(mp2)
            );
            _assertFallbackRevert(
                address(executor),
                operator,
                cdFull,
                abi.encodeWithSelector(
                    OasisInventoryBurnExecutor.InsufficientRethForSentinel.selector,
                    initialBal,
                    initialBal,
                    1
                )
            );
            assertEq(mp1.rewardBalance(), 1 ether);
            assertEq(mp2.rewardBalance(), 1 ether);
        }

        // Empty EOA (`extcodehash == 0`) AND funded EOA (`extcodehash == _EMPTY_CODEHASH`) revert
        // even when explicitly allowlisted OR when allowlist is disabled.
        {
            address emptyEoa = makeAddr("fallbackEmptyEoa");
            address fundedEoa = makeAddr("fallbackFundedEoa");
            vm.deal(fundedEoa, 1 ether);
            assertEq(emptyEoa.codehash, bytes32(0));
            assertEq(
                fundedEoa.codehash,
                bytes32(0xc5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470)
            );

            vm.startPrank(owner);
            executor.setApprovedMinipool(emptyEoa, true);
            executor.setApprovedMinipool(fundedEoa, true);
            vm.stopPrank();

            _assertFallbackRevert(
                address(executor),
                operator,
                _defaultRawFallback1d(1 ether, _BRIBE_WEI, emptyEoa),
                abi.encodeWithSelector(
                    OasisInventoryBurnExecutor.UnapprovedMinipool.selector, emptyEoa
                )
            );
            _assertFallbackRevert(
                address(executor),
                operator,
                _defaultRawFallback2d(1 ether, _BRIBE_WEI, address(mp1), fundedEoa),
                abi.encodeWithSelector(
                    OasisInventoryBurnExecutor.UnapprovedMinipool.selector, fundedEoa
                )
            );
            assertEq(mp1.rewardBalance(), 1 ether, "mp1 must stay untouched when mp2 is EOA");

            // Even with allowlist OFF and canonical ON, funded EOA still reverts!
            vm.startPrank(owner);
            executor.setEnforceMinipoolAllowlist(false);
            executor.setAllowCanonicalMinipoolCodehash(true);
            vm.stopPrank();
            _assertFallbackRevert(
                address(executor),
                operator,
                _defaultRawFallback1d(1 ether, _BRIBE_WEI, fundedEoa),
                abi.encodeWithSelector(
                    OasisInventoryBurnExecutor.UnapprovedMinipool.selector, fundedEoa
                )
            );
            vm.startPrank(owner);
            executor.setAllowCanonicalMinipoolCodehash(false);
            executor.setEnforceMinipoolAllowlist(true);
            vm.stopPrank();
        }

        // InsufficientEthOut reverts and rolls back both minipool distributions.
        {
            uint256 expectedEth = reth.getEthValue(2 ether);
            bytes memory cdSlip = _encodeRawFallback2d(
                uint80(2 ether),
                uint80(expectedEth + 1),
                uint64(_BRIBE_WEI),
                dl,
                address(mp1),
                address(mp2)
            );
            _assertFallbackRevert(
                address(executor),
                operator,
                cdSlip,
                abi.encodeWithSelector(
                    OasisInventoryBurnExecutor.InsufficientEthOut.selector,
                    expectedEth,
                    expectedEth + 1
                )
            );
            assertEq(mp1.rewardBalance(), 1 ether);
            assertEq(mp2.rewardBalance(), 1 ether);
            assertEq(address(reth).balance, rethBalBefore);
        }

        // Reverting minipool bubbles exact custom error and rolls back slot 0.
        {
            RevertingMinipoolMock revMp = new RevertingMinipoolMock();
            vm.prank(owner);
            executor.setApprovedMinipool(address(revMp), true);
            bytes memory customErr =
                abi.encodeWithSelector(RevertingMinipoolMock.CustomMinipoolFailure.selector, 777);
            _assertFallbackRevert(
                address(executor),
                operator,
                _defaultRawFallback1d(1 ether, _BRIBE_WEI, address(revMp)),
                customErr
            );
            _assertFallbackRevert(
                address(executor),
                operator,
                _defaultRawFallback2d(1 ether, _BRIBE_WEI, address(mp1), address(revMp)),
                customErr
            );
            assertEq(mp1.rewardBalance(), 1 ether);
            assertEq(address(reth).balance, rethBalBefore);
        }

        // Reverting coinbase triggers BribeTransferFailed and rolls back minipools & burn.
        {
            RevertingCoinbaseMock badCoinbase = new RevertingCoinbaseMock();
            vm.coinbase(address(badCoinbase));
            bytes memory bribeErr =
                abi.encodeWithSelector(OasisInventoryBurnExecutor.BribeTransferFailed.selector);
            _assertFallbackRevert(
                address(executor), operator, _defaultRawFallback0d(1 ether, _BRIBE_WEI), bribeErr
            );
            _assertFallbackRevert(
                address(executor),
                operator,
                _defaultRawFallback2d(1 ether, _BRIBE_WEI, address(mp1), address(mp2)),
                bribeErr
            );
            vm.coinbase(coinbase);
            assertEq(mp1.rewardBalance(), 1 ether);
            assertEq(mp2.rewardBalance(), 1 ether);
            assertEq(address(reth).balance, rethBalBefore);
        }

        // Reentrancy from minipool callback into fallback modes 0x00, 0x01, 0x02 reverts ReentrantCall.
        {
            bytes memory reentErr =
                abi.encodeWithSelector(OasisInventoryBurnExecutor.ReentrantCall.selector);
            for (uint8 mode = 0; mode < 3; ++mode) {
                ReentrantFallbackMinipoolMock evilMp =
                    new ReentrantFallbackMinipoolMock(address(executor), mode, address(mp2));
                vm.startPrank(owner);
                executor.setApprovedMinipool(address(evilMp), true);
                executor.setOperator(address(evilMp), true);
                vm.stopPrank();

                _assertFallbackRevert(
                    address(executor),
                    operator,
                    _defaultRawFallback1d(1 ether, _BRIBE_WEI, address(evilMp)),
                    reentErr
                );
                _assertFallbackRevert(
                    address(executor),
                    operator,
                    _defaultRawFallback2d(1 ether, _BRIBE_WEI, address(mp1), address(evilMp)),
                    reentErr
                );
            }
        }
    }

    function testFuzz_fallback_0d_1d_2d_executionAndProfitConservation(
        uint8 modeRaw,
        uint80 burnRaw,
        uint64 bribeRaw,
        uint32 deadlineDelta,
        uint96 reward0Raw,
        uint96 reward1Raw,
        bool zeroSentinel
    ) public {
        if (zeroSentinel) {
            vm.prank(owner);
            executor.setMinDustSentinelWei(0);
        }
        uint8 mode = uint8(bound(uint256(modeRaw), 0, 2));
        uint80 burnAmount =
            uint80(bound(uint256(burnRaw), 1, zeroSentinel ? 20 ether + 1 : 20 ether));
        uint256 expectedEth = reth.getEthValue(burnAmount);
        uint64 bribeWei = uint64(
            bound(uint256(bribeRaw), 0, expectedEth < 0.05 ether ? expectedEth : 0.05 ether)
        );

        bytes memory data;
        {
            uint32 deadline =
                uint32(bound(uint256(deadlineDelta), block.timestamp, type(uint32).max));
            if (mode == 0) {
                data = _encodeRawFallback0d(burnAmount, uint80(expectedEth), bribeWei, deadline);
            } else if (mode == 1) {
                mp1.setRewardBalance(bound(uint256(reward0Raw), 0, 5 ether));
                data = _encodeRawFallback1d(
                    burnAmount, uint80(expectedEth), bribeWei, deadline, address(mp1)
                );
            } else {
                mp1.setRewardBalance(bound(uint256(reward0Raw), 0, 5 ether));
                mp2.setRewardBalance(bound(uint256(reward1Raw), 0, 5 ether));
                data = _encodeRawFallback2d(
                    burnAmount, uint80(expectedEth), bribeWei, deadline, address(mp1), address(mp2)
                );
            }
        }

        uint256 cbBefore = coinbase.balance;
        uint256 execEthBefore = address(executor).balance;
        uint256 execRethBefore = reth.balanceOf(address(executor));

        (bool ok, bytes memory ret) = _execFallback(address(executor), operator, data);

        assertTrue(ok, "valid fallback call must succeed");
        assertEq(ret.length, 0, "fallback must return empty bytes");
        assertEq(coinbase.balance - cbBefore, uint256(bribeWei));
        assertEq(address(executor).balance - execEthBefore, expectedEth - uint256(bribeWei));
        assertEq(execRethBefore - reth.balanceOf(address(executor)), uint256(burnAmount));
        if (mode >= 1) assertEq(mp1.rewardBalance(), 0);
        if (mode == 2) assertEq(mp2.rewardBalance(), 0);
        if (!zeroSentinel) assertGe(reth.balanceOf(address(executor)), 1);
    }

    function testFuzz_fallback_invalidLengthOrModeAlwaysReverts(uint8 modeByte, uint8 lenRaw)
        public
    {
        uint256 len = bound(uint256(lenRaw), 1, 120);
        vm.assume(
            !(modeByte == 0 && len == 33) && !(modeByte == 1 && len == 53)
                && !(modeByte == 2 && len == 73)
        );
        // Zero bytes[1..3] guarantees bytes[0..3] never collide with any 4B ABI selector.
        bytes memory data = new bytes(len);
        data[0] = bytes1(modeByte);
        _assertFallbackRevert(
            address(executor),
            operator,
            data,
            abi.encodeWithSelector(OasisInventoryBurnExecutor.InvalidPackedParams.selector)
        );
    }

    struct FallbackGasRow {
        uint256 packedExecGas;
        uint256 packedTxGas;
        uint256 fbAllowExecGas;
        uint256 fbAllowTxGas;
        uint256 fbCanonExecGas;
        uint256 fbCanonTxGas;
    }

    function _measureFallbackVsPacked(
        OasisInventoryBurnExecutor targetExec,
        uint256 baseSnap,
        uint8 mode,
        uint256 burnAmount,
        address mpA,
        address mpB,
        bool zeroSentinel
    ) private returns (FallbackGasRow memory row) {
        (uint256 w0, uint256 w1) = _defaultPackedWords(burnAmount, _BRIBE_WEI);
        bytes memory packedCd;
        bytes memory fbCd;
        if (mode == 0) {
            packedCd =
                abi.encodeCall(OasisInventoryBurnExecutor.executeInventoryBurnPacked, (w0, w1));
            fbCd = _defaultRawFallback0d(burnAmount, _BRIBE_WEI);
        } else if (mode == 1) {
            packedCd = abi.encodeCall(
                OasisInventoryBurnExecutor.executeInventoryBurnPacked1, (w0, w1, mpA)
            );
            fbCd = _defaultRawFallback1d(burnAmount, _BRIBE_WEI, mpA);
        } else {
            packedCd = abi.encodeCall(
                OasisInventoryBurnExecutor.executeInventoryBurnPacked2, (w0, w1, mpA, mpB)
            );
            fbCd = _defaultRawFallback2d(burnAmount, _BRIBE_WEI, mpA, mpB);
        }

        // 1. Packed baseline (allowlist mode with cold vm.store approval slots).
        {
            vm.revertToState(baseSnap);
            if (zeroSentinel) {
                vm.prank(owner);
                targetExec.setMinDustSentinelWei(0);
            }
            if (mode >= 1) {
                vm.store(
                    address(targetExec),
                    keccak256(abi.encode(mpA, _APPROVED_MINIPOOLS_SLOT)),
                    bytes32(uint256(1))
                );
            }
            if (mode == 2) {
                vm.store(
                    address(targetExec),
                    keccak256(abi.encode(mpB, _APPROVED_MINIPOOLS_SLOT)),
                    bytes32(uint256(1))
                );
            }
            vm.prank(operator);
            (bool ok,) = address(targetExec).call(packedCd);
            assertTrue(ok);
            row.packedExecGas = IFrameGasVm(address(vm)).lastFrameGas().gasTotalUsed;
            row.packedTxGas = 21_000 + _calldataGas(packedCd) + row.packedExecGas;
        }

        // 2. Fallback allowlist mode (same cold vm.store approval slots).
        {
            vm.revertToState(baseSnap);
            if (zeroSentinel) {
                vm.prank(owner);
                targetExec.setMinDustSentinelWei(0);
            }
            if (mode >= 1) {
                vm.store(
                    address(targetExec),
                    keccak256(abi.encode(mpA, _APPROVED_MINIPOOLS_SLOT)),
                    bytes32(uint256(1))
                );
            }
            if (mode == 2) {
                vm.store(
                    address(targetExec),
                    keccak256(abi.encode(mpB, _APPROVED_MINIPOOLS_SLOT)),
                    bytes32(uint256(1))
                );
            }
            (bool ok, bytes memory ret) = _execFallback(address(targetExec), operator, fbCd);
            assertTrue(ok);
            assertEq(ret.length, 0);
            row.fbAllowExecGas = IFrameGasVm(address(vm)).lastFrameGas().gasTotalUsed;
            row.fbAllowTxGas = 21_000 + _calldataGas(fbCd) + row.fbAllowExecGas;
        }

        // 3. Fallback canonical EXTCODEHASH zero-SLOAD mode (allowlist still ON, 0 approvals).
        {
            vm.revertToState(baseSnap);
            vm.startPrank(owner);
            if (zeroSentinel) {
                targetExec.setMinDustSentinelWei(0);
            }
            targetExec.setAllowCanonicalMinipoolCodehash(true);
            vm.stopPrank();
            (bool ok, bytes memory ret) = _execFallback(address(targetExec), operator, fbCd);
            assertTrue(ok);
            assertEq(ret.length, 0);
            row.fbCanonExecGas = IFrameGasVm(address(vm)).lastFrameGas().gasTotalUsed;
            row.fbCanonTxGas = 21_000 + _calldataGas(fbCd) + row.fbCanonExecGas;
        }
    }

    function test_fallback_gasSavingsVsPacked_0d_1d_2d() public {
        uint256 burnAmount = 5 ether;

        // Deploy patched canonical-codehash executor with fresh cold V3 + Legacy minipools.
        bytes memory v3Code = address(mp1).code;
        MockLegacyRocketMinipool legacyProto = new MockLegacyRocketMinipool(payable(address(reth)));
        bytes memory legacyCode = address(legacyProto).code;
        OasisInventoryBurnExecutor benchExec =
            _deployCanonicalCodehashPatchedExecutor(keccak256(v3Code), keccak256(legacyCode));

        address mpA = makeAddr("benchCanonicalV3");
        address mpB = makeAddr("benchCanonicalLegacy");
        vm.etch(mpA, v3Code);
        vm.etch(mpB, legacyCode);
        vm.deal(mpA, 5 ether);
        vm.deal(mpB, 5 ether);
        MockRocketMinipool(payable(mpA)).setRewardBalance(1 ether);
        MockLegacyRocketMinipool(payable(mpB)).setRewardBalance(1 ether);

        // Prime steady-state warm dust sentinel & nonzero coinbase.
        {
            address[] memory none = new address[](0);
            OasisInventoryBurnExecutor.BurnParams memory primeParams =
                _defaultParams(1, 1 ether, none);
            vm.prank(operator);
            benchExec.executeInventoryBurn(primeParams);
        }

        uint256 baseSnap = vm.snapshotState();

        for (uint8 mode = 0; mode <= 2; ++mode) {
            FallbackGasRow memory s1 =
                _measureFallbackVsPacked(benchExec, baseSnap, mode, burnAmount, mpA, mpB, false);
            FallbackGasRow memory s0 =
                _measureFallbackVsPacked(benchExec, baseSnap, mode, burnAmount, mpA, mpB, true);

            // Fallback strictly saves BOTH execGas and total txGas over Packed / Packed1 / Packed2.
            assertLt(s1.fbAllowExecGas, s1.packedExecGas, "fallback(s=1) execGas must beat packed");
            assertLt(s0.fbAllowExecGas, s0.packedExecGas, "fallback(s=0) execGas must beat packed");
            assertLt(s1.fbAllowTxGas, s1.packedTxGas, "fallback(s=1) txGas must beat packed");
            assertLt(s0.fbAllowTxGas, s0.packedTxGas, "fallback(s=0) txGas must beat packed");
            assertLt(s1.fbCanonTxGas, s1.packedTxGas, "canonical fallback(s=1) must beat packed");
            assertLt(s0.fbCanonTxGas, s0.packedTxGas, "canonical fallback(s=0) must beat packed");

            if (mode == 1) {
                assertGt(
                    s1.packedExecGas,
                    s1.fbCanonExecGas + 2_000,
                    "1d canonical fallback must save > 2k execGas vs Packed1"
                );
                assertGt(
                    s1.packedTxGas,
                    s1.fbCanonTxGas + 2_500,
                    "1d canonical fallback must save > 2.5k txGas vs Packed1"
                );
                assertGt(
                    s0.packedTxGas,
                    s0.fbCanonTxGas + 2_500,
                    "1d canonical fallback(s=0) must save > 2.5k txGas vs Packed1(s=0)"
                );
            } else if (mode == 2) {
                assertGt(
                    s1.packedExecGas,
                    s1.fbCanonExecGas + 4_500,
                    "2d canonical fallback must save > 4.5k execGas vs Packed2"
                );
                assertGt(
                    s1.packedTxGas,
                    s1.fbCanonTxGas + 5_000,
                    "2d canonical fallback must save > 5k txGas vs Packed2"
                );
                assertGt(
                    s0.packedTxGas,
                    s0.fbCanonTxGas + 5_000,
                    "2d canonical fallback(s=0) must save > 5k txGas vs Packed2(s=0)"
                );
            }

            console2.log(
                string.concat(
                    vm.toString(mode),
                    "d(s=1) packedTx=",
                    vm.toString(s1.packedTxGas),
                    " fbAllowTx=",
                    vm.toString(s1.fbAllowTxGas),
                    " fbCanonTx=",
                    vm.toString(s1.fbCanonTxGas),
                    " canonSavedTx=",
                    vm.toString(s1.packedTxGas - s1.fbCanonTxGas),
                    " packedExec=",
                    vm.toString(s1.packedExecGas),
                    " fbCanonExec=",
                    vm.toString(s1.fbCanonExecGas)
                )
            );
            console2.log(
                string.concat(
                    vm.toString(mode),
                    "d(s=0) packedTx=",
                    vm.toString(s0.packedTxGas),
                    " fbAllowTx=",
                    vm.toString(s0.fbAllowTxGas),
                    " fbCanonTx=",
                    vm.toString(s0.fbCanonTxGas),
                    " canonSavedTx=",
                    vm.toString(s0.packedTxGas - s0.fbCanonTxGas),
                    " packedExec=",
                    vm.toString(s0.packedExecGas),
                    " fbCanonExec=",
                    vm.toString(s0.fbCanonExecGas)
                )
            );
        }
    }

    address private constant _ROCKET_MEGAPOOL_IMPL = 0x1B389D76a04d01026c5f5B0a125D4CCF26F9cd51;

    function _megapoolProxyCode() private pure returns (bytes memory) {
        return abi.encodePacked(
            bytes10(0x363d3d373d3d3d363d73),
            _ROCKET_MEGAPOOL_IMPL,
            bytes15(0x5af43d82803e903d91602b57fd5bf3)
        );
    }

    function _installRealMegapoolProxy(string memory label, uint256 rewardWei)
        private
        returns (address proxy)
    {
        if (_ROCKET_MEGAPOOL_IMPL.code.length == 0) {
            MockRocketMegapoolImpl impl = new MockRocketMegapoolImpl(payable(address(reth)));
            vm.etch(_ROCKET_MEGAPOOL_IMPL, address(impl).code);
        }
        proxy = makeAddr(label);
        vm.etch(proxy, _megapoolProxyCode());
        vm.deal(proxy, rewardWei + 1 ether);
        vm.store(proxy, bytes32(uint256(0)), bytes32(rewardWei));
    }

    function _deployFourWayCanonicalPatchedExecutor(
        bytes32 v3Hash,
        bytes32 legacyHash,
        bytes32 nodeDistributorHash
    ) private returns (OasisInventoryBurnExecutor patchedExec) {
        patchedExec = _deployCanonicalCodehashPatchedExecutor(v3Hash, legacyHash);
        bytes memory runtime = address(patchedExec).code;
        (bytes memory patched, uint256 distHits) = _replaceBytes32InBytecode(
            runtime, patchedExec.ROCKET_NODE_DISTRIBUTOR_CODEHASH(), nodeDistributorHash
        );
        assertGe(
            distHits, 1, "ROCKET_NODE_DISTRIBUTOR_CODEHASH must be present in runtime bytecode"
        );
        vm.etch(address(patchedExec), patched);
    }

    function test_saturnMegapool_realEip1167Codehash_unmodifiedExecutorAllFivePathsAndZeroSload()
        public
    {
        // Etch REAL Mainnet 45-byte EIP-1167 Megapool proxies without patching executor bytecode!
        address megaA = _installRealMegapoolProxy("mainnetMegapoolA", 0.6 ether);
        address megaB = _installRealMegapoolProxy("mainnetMegapoolB", 0.7 ether);
        assertEq(megaA.code.length, 45);
        assertEq(megaA.codehash, executor.ROCKET_MEGAPOOL_CODEHASH());
        assertEq(megaB.codehash, executor.ROCKET_MEGAPOOL_CODEHASH());

        // Prove distributeBalance(bool) reverts on Saturn-1 Megapools (only distribute() works).
        vm.expectRevert(MockRocketMegapoolImpl.MegapoolRejectsDistributeBalance.selector);
        IRocketMinipool(megaA).distributeBalance(true);

        uint256 initSnap = vm.snapshotState();

        // 1. Canonical OFF + allowlist ON: unapproved Megapool reverts; explicitly allowlisted
        //    Megapool STILL auto-dispatches distribute() (not distributeBalance(true))!
        {
            vm.revertToState(initSnap);
            (uint256 w0, uint256 w1) = _defaultPackedWords(1 ether, _BRIBE_WEI);
            vm.expectRevert(
                abi.encodeWithSelector(
                    OasisInventoryBurnExecutor.UnapprovedMinipool.selector, megaA
                )
            );
            vm.prank(operator);
            executor.executeInventoryBurnPacked1(w0, w1, megaA);

            vm.prank(owner);
            executor.setApprovedMinipool(megaA, true);
            vm.prank(operator);
            uint256 outAllow = executor.executeInventoryBurnPacked1(w0, w1, megaA);
            assertEq(outAllow, reth.getEthValue(1 ether));
            assertEq(MockRocketMegapoolImpl(payable(megaA)).rewardBalance(), 0);
            assertEq(MockRocketMegapoolImpl(payable(megaA)).distributeCallCount(), 1);

            // Allowlist OFF + canonical OFF: unapproved megaB still auto-dispatches distribute().
            vm.prank(owner);
            executor.setEnforceMinipoolAllowlist(false);
            (bool okOpen, bytes memory retOpen) = _execFallback(
                address(executor), operator, _defaultRawFallback1d(1 ether, _BRIBE_WEI, megaB)
            );
            assertTrue(okOpen);
            assertEq(retOpen.length, 0);
            assertEq(MockRocketMegapoolImpl(payable(megaB)).rewardBalance(), 0);
            assertEq(MockRocketMegapoolImpl(payable(megaB)).distributeCallCount(), 1);
        }

        // 2. Canonical ON + allowlist ON + ZERO approvals on UNMODIFIED production executor.
        vm.revertToState(initSnap);
        vm.prank(owner);
        executor.setAllowCanonicalMinipoolCodehash(true);
        assertFalse(executor.approvedMinipools(megaA));
        assertFalse(executor.approvedMinipools(megaB));
        uint256 canonSnap = vm.snapshotState();

        _assertMegapoolAllFivePathsAndZeroSload(canonSnap, megaA, megaB);
        _assertMegapoolRevertBubblingAndTamperRejected(canonSnap, megaA, megaB);
    }

    function _assertMegapoolAllFivePathsAndZeroSload(
        uint256 canonSnap,
        address megaA,
        address megaB
    ) private {
        bytes32 slotA = keccak256(abi.encode(megaA, _APPROVED_MINIPOOLS_SLOT));
        bytes32 slotB = keccak256(abi.encode(megaB, _APPROVED_MINIPOOLS_SLOT));
        address[] memory pair = new address[](2);
        pair[0] = megaA;
        pair[1] = megaB;

        // Path 1: executeInventoryBurn (guarded)
        {
            vm.revertToState(canonSnap);
            uint256 rethBalBefore = address(reth).balance;
            OasisInventoryBurnExecutor.BurnParams memory burnParams =
                _defaultParams(1, 1 ether, pair);
            vm.prank(operator);
            (bool executed,, uint256 ethOut) = executor.executeInventoryBurn(burnParams);
            assertTrue(executed);
            assertEq(ethOut, reth.getEthValue(1 ether));
            assertEq(MockRocketMegapoolImpl(payable(megaA)).distributeCallCount(), 1);
            assertEq(MockRocketMegapoolImpl(payable(megaB)).distributeCallCount(), 1);
            assertEq(address(reth).balance, rethBalBefore + 1.3 ether - ethOut);
        }

        // Path 2: executeInventoryBurnExact
        {
            vm.revertToState(canonSnap);
            OasisInventoryBurnExecutor.ExactBurnParams memory exactParams =
                _defaultExactParams(1 ether, pair);
            vm.prank(operator);
            assertEq(executor.executeInventoryBurnExact(exactParams), reth.getEthValue(1 ether));
            assertEq(MockRocketMegapoolImpl(payable(megaA)).distributeCallCount(), 1);
            assertEq(MockRocketMegapoolImpl(payable(megaB)).distributeCallCount(), 1);
        }

        // Path 3: executeInventoryBurnPacked1 (1 SLOAD total: _hotConfig only)
        {
            vm.revertToState(canonSnap);
            (uint256 w0, uint256 w1) = _defaultPackedWords(1 ether, _BRIBE_WEI);
            vm.record();
            vm.prank(operator);
            assertEq(executor.executeInventoryBurnPacked1(w0, w1, megaA), reth.getEthValue(1 ether));
            (bytes32[] memory rP1, bytes32[] memory wP1) = vm.accesses(address(executor));
            assertEq(rP1.length, 1, "Megapool Packed1 must read ONLY _hotConfig");
            assertEq(rP1[0], bytes32(_HOT_CONFIG_SLOT));
            assertFalse(_containsSlot(rP1, slotA));
            assertEq(wP1.length, 0);
            assertEq(MockRocketMegapoolImpl(payable(megaA)).distributeCallCount(), 1);
        }

        // Path 4: executeInventoryBurnPacked2 (1 SLOAD total: _hotConfig only)
        {
            vm.revertToState(canonSnap);
            (uint256 w0, uint256 w1) = _defaultPackedWords(1 ether, _BRIBE_WEI);
            vm.record();
            vm.prank(operator);
            assertEq(
                executor.executeInventoryBurnPacked2(w0, w1, megaA, megaB),
                reth.getEthValue(1 ether)
            );
            (bytes32[] memory rP2, bytes32[] memory wP2) = vm.accesses(address(executor));
            assertEq(rP2.length, 1, "Megapool Packed2 must read ONLY _hotConfig");
            assertEq(rP2[0], bytes32(_HOT_CONFIG_SLOT));
            assertFalse(_containsSlot(rP2, slotA));
            assertFalse(_containsSlot(rP2, slotB));
            assertEq(wP2.length, 0);
            assertEq(MockRocketMegapoolImpl(payable(megaA)).distributeCallCount(), 1);
            assertEq(MockRocketMegapoolImpl(payable(megaB)).distributeCallCount(), 1);
        }

        // Path 5a & 5b: fallback() 53B (1d) and 73B (2d) — 1 SLOAD total, 0 writes
        {
            vm.revertToState(canonSnap);
            vm.record();
            (bool okFb1, bytes memory retFb1) = _execFallback(
                address(executor), operator, _defaultRawFallback1d(1 ether, _BRIBE_WEI, megaA)
            );
            (bytes32[] memory rFb1, bytes32[] memory wFb1) = vm.accesses(address(executor));
            assertTrue(okFb1);
            assertEq(retFb1.length, 0);
            assertEq(rFb1.length, 1, "Megapool fallback 53B must read ONLY _hotConfig");
            assertEq(rFb1[0], bytes32(_HOT_CONFIG_SLOT));
            assertEq(wFb1.length, 0);
            assertEq(MockRocketMegapoolImpl(payable(megaA)).distributeCallCount(), 1);
        }

        {
            vm.revertToState(canonSnap);
            vm.record();
            (bool okFb2, bytes memory retFb2) = _execFallback(
                address(executor),
                operator,
                _defaultRawFallback2d(1 ether, _BRIBE_WEI, megaA, megaB)
            );
            (bytes32[] memory rFb2, bytes32[] memory wFb2) = vm.accesses(address(executor));
            assertTrue(okFb2);
            assertEq(retFb2.length, 0);
            assertEq(rFb2.length, 1, "Megapool fallback 73B must read ONLY _hotConfig");
            assertEq(rFb2[0], bytes32(_HOT_CONFIG_SLOT));
            assertEq(wFb2.length, 0);
            assertEq(MockRocketMegapoolImpl(payable(megaA)).distributeCallCount(), 1);
            assertEq(MockRocketMegapoolImpl(payable(megaB)).distributeCallCount(), 1);
        }
    }

    function _assertMegapoolRevertBubblingAndTamperRejected(
        uint256 canonSnap,
        address megaA,
        address megaB
    ) private {
        // Reverting Megapool bubbles CustomMegapoolDistributeFailure(4242) and rolls back megaA.
        vm.revertToState(canonSnap);
        MockRocketMegapoolImpl(payable(megaB)).setRevertOnDistribute(true);
        bytes memory expectedMegaErr = abi.encodeWithSelector(
            MockRocketMegapoolImpl.CustomMegapoolDistributeFailure.selector, 4242
        );
        (uint256 w0, uint256 w1) = _defaultPackedWords(1 ether, _BRIBE_WEI);

        vm.expectRevert(expectedMegaErr);
        vm.prank(operator);
        executor.executeInventoryBurnPacked2(w0, w1, megaA, megaB);
        assertEq(MockRocketMegapoolImpl(payable(megaA)).rewardBalance(), 0.6 ether);

        _assertFallbackRevert(
            address(executor),
            operator,
            _defaultRawFallback2d(1 ether, _BRIBE_WEI, megaA, megaB),
            expectedMegaErr
        );
        assertEq(MockRocketMegapoolImpl(payable(megaA)).rewardBalance(), 0.6 ether);

        // 1-byte tampered Megapool proxy reverts UnapprovedMinipool even with canonical ON.
        vm.revertToState(canonSnap);
        address tamperedMega = makeAddr("tamperedMegapool");
        vm.etch(tamperedMega, bytes.concat(_megapoolProxyCode(), hex"00"));
        assertTrue(tamperedMega.codehash != executor.ROCKET_MEGAPOOL_CODEHASH());
        _assertFallbackRevert(
            address(executor),
            operator,
            _defaultRawFallback1d(1 ether, _BRIBE_WEI, tamperedMega),
            abi.encodeWithSelector(
                OasisInventoryBurnExecutor.UnapprovedMinipool.selector, tamperedMega
            )
        );
    }

    function test_unifiedFourWayCanonicalDispatch_megapoolNodeDistributorV3AndLegacy() public {
        address mega = _installRealMegapoolProxy("fourWayMegapool", 0.4 ether);
        address mpV3 = makeAddr("fourWayV3");
        address mpLegacy = makeAddr("fourWayLegacy");
        address nodeDist = makeAddr("fourWayNodeDist");
        OasisInventoryBurnExecutor fourWayExec;
        {
            bytes memory v3Code = address(mp1).code;
            MockLegacyRocketMinipool legacyProto =
                new MockLegacyRocketMinipool(payable(address(reth)));
            bytes memory legacyCode = address(legacyProto).code;
            MockRocketNodeDistributor distProto =
                new MockRocketNodeDistributor(payable(address(reth)));
            bytes memory distCode = address(distProto).code;

            vm.etch(mpV3, v3Code);
            vm.etch(mpLegacy, legacyCode);
            vm.etch(nodeDist, distCode);
            vm.deal(mpV3, 2 ether);
            vm.deal(mpLegacy, 2 ether);
            vm.deal(nodeDist, 2 ether);
            MockRocketMinipool(payable(mpV3)).setRewardBalance(0.3 ether);
            MockLegacyRocketMinipool(payable(mpLegacy)).setRewardBalance(0.2 ether);
            MockRocketNodeDistributor(payable(nodeDist)).setRewardBalance(0.5 ether);

            // Prove Node Distributor rejects distributeBalance(bool) (only distribute() succeeds).
            vm.expectRevert(
                MockRocketNodeDistributor.NodeDistributorRejectsDistributeBalance.selector
            );
            IRocketMinipool(nodeDist).distributeBalance(true);

            fourWayExec = _deployFourWayCanonicalPatchedExecutor(
                keccak256(v3Code), keccak256(legacyCode), keccak256(distCode)
            );
        }
        // ROCKET_MEGAPOOL_CODEHASH remains the exact unmodified Ethereum Mainnet constant!
        assertEq(fourWayExec.ROCKET_MEGAPOOL_CODEHASH(), mega.codehash);

        // Canonical OFF: unapproved Node Distributor reverts UnapprovedMinipool.
        _assertFallbackRevert(
            address(fourWayExec),
            operator,
            _defaultRawFallback1d(1 ether, _BRIBE_WEI, nodeDist),
            abi.encodeWithSelector(OasisInventoryBurnExecutor.UnapprovedMinipool.selector, nodeDist)
        );

        vm.prank(owner);
        fourWayExec.setAllowCanonicalMinipoolCodehash(true);
        uint256 snap = vm.snapshotState();

        // Mixed 4-target array `[mega, mpV3, nodeDist, mpLegacy]` exercises noArgMask = 0b0101
        // in executeInventoryBurn AND single-pass mixed dispatch in executeInventoryBurnExact!
        address[] memory allFour = new address[](4);
        allFour[0] = mega;
        allFour[1] = mpV3;
        allFour[2] = nodeDist;
        allFour[3] = mpLegacy;

        {
            vm.revertToState(snap);
            OasisInventoryBurnExecutor.BurnParams memory bp = _defaultParams(1, 1 ether, allFour);
            vm.prank(operator);
            (bool executed,,) = fourWayExec.executeInventoryBurn(bp);
            assertTrue(executed);
            assertEq(MockRocketMegapoolImpl(payable(mega)).distributeCallCount(), 1);
            assertEq(MockRocketMinipool(payable(mpV3)).rewardBalance(), 0);
            assertEq(MockRocketNodeDistributor(payable(nodeDist)).distributeCallCount(), 1);
            assertEq(MockLegacyRocketMinipool(payable(mpLegacy)).rewardBalance(), 0);
        }

        {
            vm.revertToState(snap);
            OasisInventoryBurnExecutor.ExactBurnParams memory ep =
                _defaultExactParams(1 ether, allFour);
            vm.prank(operator);
            assertEq(fourWayExec.executeInventoryBurnExact(ep), reth.getEthValue(1 ether));
            assertEq(MockRocketMegapoolImpl(payable(mega)).distributeCallCount(), 1);
            assertEq(MockRocketMinipool(payable(mpV3)).rewardBalance(), 0);
            assertEq(MockRocketNodeDistributor(payable(nodeDist)).distributeCallCount(), 1);
            assertEq(MockLegacyRocketMinipool(payable(mpLegacy)).rewardBalance(), 0);
        }

        // Mixed 2-target fallback 73B: `[mpV3, nodeDist]` (noArgMask = 0b10) and `[mega, mpLegacy]`
        // (noArgMask = 0b01) — BOTH read ONLY `_hotConfig` (0 allowlist SLOADs, 0 writes)!
        {
            vm.revertToState(snap);
            vm.record();
            (bool okMix1, bytes memory retMix1) = _execFallback(
                address(fourWayExec),
                operator,
                _defaultRawFallback2d(1 ether, _BRIBE_WEI, mpV3, nodeDist)
            );
            (bytes32[] memory rMix1, bytes32[] memory wMix1) = vm.accesses(address(fourWayExec));
            assertTrue(okMix1);
            assertEq(retMix1.length, 0);
            assertEq(rMix1.length, 1);
            assertEq(rMix1[0], bytes32(_HOT_CONFIG_SLOT));
            assertEq(wMix1.length, 0);
            assertEq(MockRocketMinipool(payable(mpV3)).rewardBalance(), 0);
            assertEq(MockRocketNodeDistributor(payable(nodeDist)).distributeCallCount(), 1);
        }

        {
            vm.revertToState(snap);
            (uint256 w0, uint256 w1) = _defaultPackedWords(1 ether, _BRIBE_WEI);
            vm.record();
            vm.prank(operator);
            assertEq(
                fourWayExec.executeInventoryBurnPacked2(w0, w1, mega, mpLegacy),
                reth.getEthValue(1 ether)
            );
            (bytes32[] memory rMix2, bytes32[] memory wMix2) = vm.accesses(address(fourWayExec));
            assertEq(rMix2.length, 1);
            assertEq(rMix2[0], bytes32(_HOT_CONFIG_SLOT));
            assertEq(wMix2.length, 0);
            assertEq(MockRocketMegapoolImpl(payable(mega)).distributeCallCount(), 1);
            assertEq(MockLegacyRocketMinipool(payable(mpLegacy)).rewardBalance(), 0);
        }

        // Reverting Node Distributor bubbles exact custom error.
        {
            vm.revertToState(snap);
            MockRocketNodeDistributor(payable(nodeDist)).setRevertOnDistribute(true);
            _assertFallbackRevert(
                address(fourWayExec),
                operator,
                _defaultRawFallback1d(1 ether, _BRIBE_WEI, nodeDist),
                abi.encodeWithSelector(
                    MockRocketNodeDistributor.CustomNodeDistributorFailure.selector, 5353
                )
            );
        }
    }
}
