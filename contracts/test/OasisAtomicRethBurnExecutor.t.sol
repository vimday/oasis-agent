// SPDX-License-Identifier: BUSL-1.1
pragma solidity 0.8.26;

import { Test, console2 } from "forge-std/Test.sol";
import { PoolManager } from "@uniswap/v4-core/src/PoolManager.sol";
import { IHooks } from "@uniswap/v4-core/src/interfaces/IHooks.sol";
import { IPoolManager } from "@uniswap/v4-core/src/interfaces/IPoolManager.sol";
import { IUnlockCallback } from "@uniswap/v4-core/src/interfaces/callback/IUnlockCallback.sol";
import { TickMath } from "@uniswap/v4-core/src/libraries/TickMath.sol";
import { BalanceDelta } from "@uniswap/v4-core/src/types/BalanceDelta.sol";
import { Currency } from "@uniswap/v4-core/src/types/Currency.sol";
import { PoolKey } from "@uniswap/v4-core/src/types/PoolKey.sol";
import { ModifyLiquidityParams } from "@uniswap/v4-core/src/types/PoolOperation.sol";

import { IEkuboCore, OasisAtomicRethBurnExecutor } from "../src/OasisAtomicRethBurnExecutor.sol";
import { IRocketMinipool, IRocketTokenRETH } from "../src/OasisInventoryBurnExecutor.sol";

/// @notice Minimal Rocket Pool rETH mock emitting canonical `TokensBurned` logs.
contract MockAtomicRocketTokenRETH is IRocketTokenRETH {
    string public constant name = "Rocket Pool ETH";
    string public constant symbol = "rETH";
    uint8 public constant decimals = 18;

    uint256 public exchangeRateWad;
    uint256 public totalSupply;

    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;

    event Transfer(address indexed from, address indexed to, uint256 value);
    event Approval(address indexed owner, address indexed spender, uint256 value);
    event TokensBurned(address indexed from, uint256 amount, uint256 ethAmount, uint256 time);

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
        emit TokensBurned(msg.sender, _rethAmount, ethAmount, block.timestamp);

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

/// @notice Minimal Rocket Pool minipool mock forwarding reward ETH into rETH collateral.
contract MockAtomicRocketMinipool is IRocketMinipool {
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
            require(ok, "DISTRIBUTE_SEND");
        }
    }
}

/// @notice Wire-accurate Ekubo Core mock verifying exact 132-byte swap, 60-byte withdraw,
///         0-byte native ETH pay, `0x00000000` `locked_6416899205` callback, anonymous `log0`
///         swap emission, and strict flash-accounting debt settlement.
contract MockEkuboCore is IEkuboCore {
    MockAtomicRocketTokenRETH public immutable RETH_TOKEN;
    uint256 public rethPriceWad;

    bool private _locked;
    address private _locker;
    uint256 private _ethDebt;
    uint256 private _rethCredit;

    // Inspection hooks for unit tests.
    bytes public lastSwapCalldata;
    bytes public lastWithdrawCalldata;
    uint256 public lockCallCount;

    // Adversarial test modes.
    bool public skipCallback;
    bool public doubleCallback;
    bool public shortReturnData;
    bool public flipDeltaSigns;

    constructor(MockAtomicRocketTokenRETH rethToken_, uint256 rethPriceWad_) {
        RETH_TOKEN = rethToken_;
        rethPriceWad = rethPriceWad_;
    }

    function setRethPriceWad(uint256 newPriceWad) external {
        rethPriceWad = newPriceWad;
    }

    function setAdversarialFlags(
        bool skipCallback_,
        bool doubleCallback_,
        bool shortReturnData_,
        bool flipDeltaSigns_
    ) external {
        skipCallback = skipCallback_;
        doubleCallback = doubleCallback_;
        shortReturnData = shortReturnData_;
        flipDeltaSigns = flipDeltaSigns_;
    }

    /// @notice Canonical 0-byte calldata native ETH settlement (`pay`).
    receive() external payable {
        require(_locked && msg.sender == _locker, "NOT_LOCKED");
        require(msg.value <= _ethDebt, "OVERPAY");
        _ethDebt -= msg.value;
    }

    function lock() external {
        require(!_locked, "ALREADY_LOCKED");
        _locked = true;
        _locker = msg.sender;
        _ethDebt = 0;
        _rethCredit = 0;
        uint256 id = ++lockCallCount;

        if (!skipCallback) {
            (bool ok, bytes memory ret) =
                msg.sender.call(abi.encodeWithSelector(bytes4(0x00000000), id));
            if (!ok) {
                assembly ("memory-safe") {
                    revert(add(ret, 32), mload(ret))
                }
            }
            if (doubleCallback) {
                (bool ok2, bytes memory ret2) =
                    msg.sender.call(abi.encodeWithSelector(bytes4(0x00000000), id));
                if (!ok2) {
                    assembly ("memory-safe") {
                        revert(add(ret2, 32), mload(ret2))
                    }
                }
            }
        }

        require(_ethDebt == 0 && _rethCredit == 0, "UNSETTLED_DELTA");
        _locked = false;
        _locker = address(0);
    }

    fallback() external payable {
        require(_locked && msg.sender == _locker, "NOT_LOCKED");
        require(msg.data.length >= 4, "BAD_LEN");
        bytes4 sel = bytes4(msg.data[:4]);

        if (sel == bytes4(0x00000000)) {
            // Exact 132-byte Ekubo swap wire payload.
            require(msg.data.length == 132, "BAD_SWAP_LEN");
            lastSwapCalldata = msg.data;

            address token0 = abi.decode(msg.data[4:36], (address));
            address token1 = abi.decode(msg.data[36:68], (address));
            bytes32 poolConfig = bytes32(msg.data[68:100]);
            require(token0 == address(0) && token1 == address(RETH_TOKEN), "BAD_TOKENS");

            uint96 sqrtRatioLimit = uint96(bytes12(msg.data[100:112]));
            int128 swapAmount = int128(uint128(bytes16(msg.data[112:128])));
            require(sqrtRatioLimit > 0 && swapAmount != 0, "BAD_SWAP_ARGS");

            uint128 ethOwed;
            uint128 rethOut;
            if (swapAmount > 0) {
                ethOwed = uint128(swapAmount);
                rethOut = uint128((uint256(ethOwed) * 1e18) / rethPriceWad);
            } else {
                rethOut = uint128(uint256(-int256(swapAmount)));
                ethOwed = uint128((uint256(rethOut) * rethPriceWad) / 1e18);
            }

            _ethDebt += ethOwed;
            _rethCredit += rethOut;

            int128 delta0 = int128(ethOwed);
            int128 delta1 = -int128(rethOut);
            if (flipDeltaSigns) {
                delta0 = -delta0;
                delta1 = -delta1;
            }

            // Emit canonical Ekubo Core 116-byte anonymous `log0` swap event.
            bytes32 poolId = keccak256(abi.encode(token0, token1, poolConfig));
            bytes memory logData = abi.encodePacked(
                msg.sender,
                poolId,
                delta0,
                delta1,
                uint96(0x00000000400065a8177fae27),
                int32(0),
                uint128(1e18)
            );
            assembly ("memory-safe") {
                log0(add(logData, 32), mload(logData))
            }

            if (shortReturnData) {
                bytes memory shortRet = abi.encodePacked(delta0, delta1);
                assembly ("memory-safe") {
                    return(add(shortRet, 32), mload(shortRet))
                }
            }

            bytes memory retData = abi.encodePacked(
                delta0, delta1, sqrtRatioLimit, int32(0), uint128(1_000_000 ether)
            );
            assembly ("memory-safe") {
                return(add(retData, 32), mload(retData))
            }
        }

        if (sel == bytes4(0x3ccfd60b)) {
            // Exact 60-byte Ekubo withdraw wire payload.
            require(msg.data.length == 60, "BAD_WITHDRAW_LEN");
            lastWithdrawCalldata = msg.data;

            address token = address(bytes20(msg.data[4:24]));
            address recipient = address(bytes20(msg.data[24:44]));
            uint128 amount = uint128(bytes16(msg.data[44:60]));
            require(token == address(RETH_TOKEN), "BAD_WITHDRAW_TOKEN");
            require(amount <= _rethCredit, "EXCEEDS_CREDIT");
            _rethCredit -= amount;
            require(RETH_TOKEN.transfer(recipient, amount), "WITHDRAW_XFER");
            return;
        }

        revert("UNKNOWN_SELECTOR");
    }
}

/// @notice Minimal liquidity provision helper for canonical Uniswap v4 `PoolManager`.
contract TestV4LiquidityHelper is IUnlockCallback {
    IPoolManager public immutable MANAGER;
    MockAtomicRocketTokenRETH public immutable RETH;

    constructor(IPoolManager manager_, MockAtomicRocketTokenRETH reth_) {
        MANAGER = manager_;
        RETH = reth_;
    }

    receive() external payable { }

    function addLiquidity(PoolKey memory key, ModifyLiquidityParams memory params)
        external
        payable
    {
        MANAGER.unlock(abi.encode(key, params));
    }

    function unlockCallback(bytes calldata data) external override returns (bytes memory) {
        require(msg.sender == address(MANAGER), "BAD_MANAGER");
        (PoolKey memory key, ModifyLiquidityParams memory params) =
            abi.decode(data, (PoolKey, ModifyLiquidityParams));
        (BalanceDelta delta,) = MANAGER.modifyLiquidity(key, params, "");

        int128 d0 = delta.amount0();
        int128 d1 = delta.amount1();
        if (d0 < 0) {
            uint256 ethNeed = uint256(-int256(d0));
            MANAGER.sync(Currency.wrap(address(0)));
            MANAGER.settle{ value: ethNeed }();
        }
        if (d1 < 0) {
            uint256 rethNeed = uint256(-int256(d1));
            MANAGER.sync(Currency.wrap(address(RETH)));
            require(RETH.transfer(address(MANAGER), rethNeed), "RETH_SETTLE");
            MANAGER.settle();
        }
        return "";
    }
}

/// @notice Adversarial Uniswap v4 PoolManager mock for testing double-callback / non-empty data.
contract AdversarialPoolManagerMock {
    bool public skipCallback;
    bool public doubleCallback;
    bool public nonEmptyCallbackData;
    bool public nonEmptyReturn;

    function setFlags(
        bool skipCallback_,
        bool doubleCallback_,
        bool nonEmptyCallbackData_,
        bool nonEmptyReturn_
    ) external {
        skipCallback = skipCallback_;
        doubleCallback = doubleCallback_;
        nonEmptyCallbackData = nonEmptyCallbackData_;
        nonEmptyReturn = nonEmptyReturn_;
    }

    function unlock(bytes calldata) external returns (bytes memory) {
        if (!skipCallback) {
            bytes memory payload = nonEmptyCallbackData ? bytes(hex"01") : bytes("");
            IUnlockCallback(msg.sender).unlockCallback(payload);
            if (doubleCallback) {
                IUnlockCallback(msg.sender).unlockCallback("");
            }
        }
        return nonEmptyReturn ? bytes(hex"dead") : bytes("");
    }
}

/// @notice Malicious minipool attempting reentrancy into `executeAtomicBurnEkubo`.
contract ReentrantAtomicMinipoolMock is IRocketMinipool {
    OasisAtomicRethBurnExecutor public immutable TARGET;
    bytes32 public immutable POOL_CONFIG;

    constructor(OasisAtomicRethBurnExecutor target_, bytes32 poolConfig_) {
        TARGET = target_;
        POOL_CONFIG = poolConfig_;
    }

    function distributeBalance(bool) external {
        address[] memory none = new address[](0);
        OasisAtomicRethBurnExecutor.EkuboBurnParams memory nested =
            OasisAtomicRethBurnExecutor.EkuboBurnParams({
                deadline: uint64(block.timestamp + 60),
                poolConfig: POOL_CONFIG,
                sqrtRatioLimit: 0x00000000400065a8177fae27,
                swapAmount: int128(1 ether),
                skipAhead: 0,
                minRethOut: 0,
                bribeWei: 0,
                minNetEthAfterBribe: 0,
                minipools: none
            });
        TARGET.executeAtomicBurnEkubo(nested);
    }
}

/// @notice Minipool mock simulating a node withdrawal callback calling `PoolManager.sync(erc20)`.
contract SyncGriefingMinipoolMock is IRocketMinipool {
    IPoolManager public immutable MANAGER;
    address public immutable STALE_ERC20;

    constructor(IPoolManager manager_, address staleErc20_) {
        MANAGER = manager_;
        STALE_ERC20 = staleErc20_;
    }

    function distributeBalance(bool) external {
        MANAGER.sync(Currency.wrap(STALE_ERC20));
    }
}

/// @notice Coinbase receiver mock rejecting native ETH bribes.
contract RevertingAtomicCoinbaseMock {
    receive() external payable {
        revert("NO_BRIBE");
    }
}

contract OasisAtomicRethBurnExecutorTest is Test {
    // Verified mainnet constants.
    bytes32 private constant _EKUBO_ETH_RETH_CONFIG =
        0x00000000000000000000000000000000000000000020c49ba5e353f7800003e8;
    uint96 private constant _EKUBO_SQRT_RATIO_LIMIT = 0x00000000400065a8177fae27;
    uint24 private constant _UNIV4_FEE = 20_500;
    int24 private constant _UNIV4_TICK_SPACING = 205;

    // Rocket Pool burn rate (1.178 ETH/rETH) vs discounted DEX price (1.160 ETH/rETH ~155 bps).
    uint256 private constant _RETH_BURN_RATE_WAD = 1.178 ether;
    uint256 private constant _DEX_PRICE_WAD = 1.16 ether;
    uint256 private constant _DEFAULT_BRIBE_WEI = 0.0001 ether;

    address private owner = makeAddr("owner");
    address private operator = makeAddr("operator");
    address private guardian = makeAddr("guardian");
    address private treasury = makeAddr("treasury");
    address private revenueSink = makeAddr("revenueSink");
    address private attacker = makeAddr("attacker");
    address private coinbase = makeAddr("coinbase");

    MockAtomicRocketTokenRETH private reth;
    MockAtomicRocketMinipool private mp1;
    MockAtomicRocketMinipool private mp2;
    MockAtomicRocketMinipool private mp3;
    MockEkuboCore private ekuboCore;
    PoolManager private v4Manager;
    TestV4LiquidityHelper private v4LiqHelper;
    PoolKey private v4PoolKey;
    OasisAtomicRethBurnExecutor private executor;

    function setUp() public {
        vm.coinbase(coinbase);

        reth = new MockAtomicRocketTokenRETH(_RETH_BURN_RATE_WAD);
        mp1 = new MockAtomicRocketMinipool(payable(address(reth)));
        mp2 = new MockAtomicRocketMinipool(payable(address(reth)));
        mp3 = new MockAtomicRocketMinipool(payable(address(reth)));

        ekuboCore = new MockEkuboCore(reth, _DEX_PRICE_WAD);
        v4Manager = new PoolManager(owner);
        v4LiqHelper = new TestV4LiquidityHelper(v4Manager, reth);

        executor = new OasisAtomicRethBurnExecutor(
            address(reth),
            address(ekuboCore),
            address(v4Manager),
            owner,
            guardian,
            treasury,
            revenueSink
        );

        vm.startPrank(owner);
        executor.setOperator(operator, true);
        executor.setApprovedMinipool(address(mp1), true);
        executor.setApprovedMinipool(address(mp2), true);
        executor.setApprovedMinipool(address(mp3), true);
        vm.stopPrank();

        // Seed Rocket Pool collateral, minipools, Ekubo liquidity, and real Uniswap v4 liquidity.
        // CRITICAL: `executor` starts with ZERO ETH (0 wei) and ZERO rETH (0 wei)!
        vm.deal(address(reth), 100 ether);
        vm.deal(address(mp1), 5 ether);
        vm.deal(address(mp2), 5 ether);
        vm.deal(address(mp3), 5 ether);
        mp1.setRewardBalance(0.01 ether);
        mp2.setRewardBalance(0.01 ether);
        mp3.setRewardBalance(0.01 ether);

        reth.mint(address(ekuboCore), 100 ether);

        // Initialize real Uniswap v4 ETH/rETH pool at price ~0.885 rETH/ETH (1.13 ETH/rETH).
        // sqrt(0.885) * 2^96 ~= 74_538_537_141_627_642_670_272_000_000
        v4PoolKey = PoolKey({
            currency0: Currency.wrap(address(0)),
            currency1: Currency.wrap(address(reth)),
            fee: _UNIV4_FEE,
            tickSpacing: _UNIV4_TICK_SPACING,
            hooks: IHooks(address(0))
        });
        uint160 initSqrtPriceX96 = 74_538_537_141_627_642_670_272_000_000;
        v4Manager.initialize(v4PoolKey, initSqrtPriceX96);

        // Provide deep liquidity around current tick (-1230..1230, multiples of 205).
        vm.deal(address(v4LiqHelper), 200 ether);
        reth.mint(address(v4LiqHelper), 200 ether);
        v4LiqHelper.addLiquidity(
            v4PoolKey,
            ModifyLiquidityParams({
                tickLower: -2050,
                tickUpper: 2050,
                liquidityDelta: int256(500 ether),
                salt: bytes32(0)
            })
        );

        assertEq(address(executor).balance, 0);
        assertEq(reth.balanceOf(address(executor)), 0);
    }

    function _ekuboParams(int128 swapAmount, uint256 bribeWei, address[] memory minipools)
        private
        view
        returns (OasisAtomicRethBurnExecutor.EkuboBurnParams memory)
    {
        return OasisAtomicRethBurnExecutor.EkuboBurnParams({
            deadline: uint64(vm.getBlockTimestamp() + 60),
            poolConfig: _EKUBO_ETH_RETH_CONFIG,
            sqrtRatioLimit: _EKUBO_SQRT_RATIO_LIMIT,
            swapAmount: swapAmount,
            skipAhead: 0,
            minRethOut: 1,
            bribeWei: bribeWei,
            minNetEthAfterBribe: 1,
            minipools: minipools
        });
    }

    function _uniV4Params(int256 amountSpecified, uint256 bribeWei, address[] memory minipools)
        private
        view
        returns (OasisAtomicRethBurnExecutor.UniV4BurnParams memory)
    {
        return OasisAtomicRethBurnExecutor.UniV4BurnParams({
            deadline: uint64(vm.getBlockTimestamp() + 60),
            poolKey: v4PoolKey,
            amountSpecified: amountSpecified,
            sqrtPriceLimitX96: TickMath.MIN_SQRT_PRICE + 1,
            minRethOut: 1,
            bribeWei: bribeWei,
            minNetEthAfterBribe: 1,
            minipools: minipools
        });
    }

    function test_constructorDefaultsAndZeroAddressReverts() public {
        assertEq(address(executor.RETH_TOKEN()), address(reth));
        assertEq(executor.EKUBO_CORE(), address(ekuboCore));
        assertEq(address(executor.UNIV4_POOL_MANAGER()), address(v4Manager));
        assertEq(executor.owner(), owner);
        assertEq(executor.guardian(), guardian);
        assertEq(executor.TREASURY(), treasury);
        assertEq(executor.REVENUE_SINK(), revenueSink);
        assertFalse(executor.paused());
        assertTrue(executor.enforceMinipoolAllowlist());
        assertEq(executor.maxBribeWei(), 0.05 ether);

        vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAddress.selector);
        new OasisAtomicRethBurnExecutor(
            address(0),
            address(ekuboCore),
            address(v4Manager),
            owner,
            guardian,
            treasury,
            revenueSink
        );
        vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAddress.selector);
        new OasisAtomicRethBurnExecutor(
            address(reth), address(0), address(v4Manager), owner, guardian, treasury, revenueSink
        );
        vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAddress.selector);
        new OasisAtomicRethBurnExecutor(
            address(reth), address(ekuboCore), address(0), owner, guardian, treasury, revenueSink
        );
        vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAddress.selector);
        new OasisAtomicRethBurnExecutor(
            address(reth),
            address(ekuboCore),
            address(v4Manager),
            owner,
            address(0),
            treasury,
            revenueSink
        );
        vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAddress.selector);
        new OasisAtomicRethBurnExecutor(
            address(reth),
            address(ekuboCore),
            address(v4Manager),
            owner,
            guardian,
            address(0),
            revenueSink
        );
        vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAddress.selector);
        new OasisAtomicRethBurnExecutor(
            address(reth),
            address(ekuboCore),
            address(v4Manager),
            owner,
            guardian,
            treasury,
            address(0)
        );
    }

    function test_wireSelectorsAndExactCalldataEncoding() public {
        assertEq(IEkuboCore.lock.selector, bytes4(0xf83d08ba));
        assertEq(OasisAtomicRethBurnExecutor.locked_6416899205.selector, bytes4(0x00000000));
        assertEq(IPoolManager.unlock.selector, bytes4(0x48c89491));
        assertEq(IUnlockCallback.unlockCallback.selector, bytes4(0x91dd7346));
        assertEq(IPoolManager.swap.selector, bytes4(0xf3cd914c));
        assertEq(IPoolManager.take.selector, bytes4(0x0b0d9c09));
        assertEq(IPoolManager.settle.selector, bytes4(0x11da60b4));

        address[] memory none = new address[](0);
        int128 swapIn = 20_970_089_299_116_378;
        OasisAtomicRethBurnExecutor.EkuboBurnParams memory params =
            _ekuboParams(swapIn, _DEFAULT_BRIBE_WEI, none);
        params.skipAhead = 7;

        vm.prank(operator);
        (uint256 rethBurned,,,) = executor.executeAtomicBurnEkubo(params);

        bytes memory expectedSwap = abi.encodePacked(
            bytes4(0x00000000),
            abi.encode(address(0)),
            abi.encode(address(reth)),
            _EKUBO_ETH_RETH_CONFIG,
            _EKUBO_SQRT_RATIO_LIMIT,
            swapIn,
            uint32(7)
        );
        assertEq(expectedSwap.length, 132);
        assertEq(ekuboCore.lastSwapCalldata(), expectedSwap);

        bytes memory expectedWithdraw = abi.encodePacked(
            bytes4(0x3ccfd60b), address(reth), address(executor), uint128(rethBurned)
        );
        assertEq(expectedWithdraw.length, 60);
        assertEq(ekuboCore.lastWithdrawCalldata(), expectedWithdraw);
    }

    function test_executeAtomicBurnEkubo_zeroInventory_0d_1d_3d() public {
        int128 swapIn = 1 ether;
        uint256 snap = vm.snapshotState();

        for (uint256 d = 0; d <= 3; d++) {
            if (d == 2) continue;
            vm.revertToState(snap);
            assertEq(address(executor).balance, 0);
            assertEq(reth.balanceOf(address(executor)), 0);

            address[] memory mps = new address[](d);
            if (d >= 1) mps[0] = address(mp1);
            if (d >= 2) mps[1] = address(mp2);
            if (d >= 3) mps[2] = address(mp3);

            uint256 cbBefore = coinbase.balance;
            OasisAtomicRethBurnExecutor.EkuboBurnParams memory params =
                _ekuboParams(swapIn, _DEFAULT_BRIBE_WEI, mps);

            vm.prank(operator);
            uint256 g0 = gasleft();
            (uint256 rethBurned, uint256 ethOwed, uint256 ethRedeemed, uint256 netEthProfit) =
                executor.executeAtomicBurnEkubo(params);
            uint256 gasUsed = g0 - gasleft();

            assertEq(ethOwed, uint256(int256(swapIn)));
            assertGt(rethBurned, 0);
            assertEq(ethRedeemed, reth.getEthValue(rethBurned));
            assertEq(netEthProfit, ethRedeemed - ethOwed - _DEFAULT_BRIBE_WEI);
            assertGt(netEthProfit, 0);
            assertEq(address(executor).balance, netEthProfit);
            assertEq(reth.balanceOf(address(executor)), 0);
            assertEq(coinbase.balance - cbBefore, _DEFAULT_BRIBE_WEI);

            console2.log(
                string.concat(
                    "Ekubo ",
                    vm.toString(d),
                    "d callGas=",
                    vm.toString(gasUsed),
                    " netEthProfit=",
                    vm.toString(netEthProfit)
                )
            );
        }
    }

    function test_executeAtomicBurnEkubo_exactOut_negativeSwapAmount() public {
        address[] memory none = new address[](0);
        int128 exactRethOut = -int128(0.5 ether);
        OasisAtomicRethBurnExecutor.EkuboBurnParams memory params =
            _ekuboParams(exactRethOut, _DEFAULT_BRIBE_WEI, none);

        vm.prank(operator);
        (uint256 rethBurned, uint256 ethOwed, uint256 ethRedeemed, uint256 netEthProfit) =
            executor.executeAtomicBurnEkubo(params);

        assertEq(rethBurned, 0.5 ether);
        assertEq(ethOwed, (0.5 ether * _DEX_PRICE_WAD) / 1e18);
        assertEq(ethRedeemed, reth.getEthValue(0.5 ether));
        assertEq(netEthProfit, ethRedeemed - ethOwed - _DEFAULT_BRIBE_WEI);
        assertEq(address(executor).balance, netEthProfit);
        assertEq(reth.balanceOf(address(executor)), 0);
    }

    function test_executeAtomicBurnUniV4_realPoolManager_zeroInventory_exactIn() public {
        assertEq(address(executor).balance, 0);
        assertEq(reth.balanceOf(address(executor)), 0);

        address[] memory mps = new address[](1);
        mps[0] = address(mp1);
        uint256 cbBefore = coinbase.balance;

        // Negative amountSpecified = exact ETH input on Uniswap v4.
        OasisAtomicRethBurnExecutor.UniV4BurnParams memory params =
            _uniV4Params(-int256(1 ether), _DEFAULT_BRIBE_WEI, mps);

        vm.prank(operator);
        uint256 g0 = gasleft();
        (uint256 rethBurned, uint256 ethOwed, uint256 ethRedeemed, uint256 netEthProfit) =
            executor.executeAtomicBurnUniV4(params);
        uint256 gasUsed = g0 - gasleft();

        assertEq(ethOwed, 1 ether);
        assertGt(rethBurned, 0);
        assertEq(ethRedeemed, reth.getEthValue(rethBurned));
        assertEq(netEthProfit, ethRedeemed - ethOwed - _DEFAULT_BRIBE_WEI);
        assertGt(netEthProfit, 0);
        assertEq(address(executor).balance, netEthProfit);
        assertEq(reth.balanceOf(address(executor)), 0);
        assertEq(coinbase.balance - cbBefore, _DEFAULT_BRIBE_WEI);
        console2.log("UniV4 real PoolManager exactIn 1d callGas=", gasUsed);
    }

    function test_executeAtomicBurnUniV4_realPoolManager_zeroInventory_exactOut() public {
        address[] memory none = new address[](0);
        uint256 exactRethOut = 0.5 ether;

        // Positive amountSpecified = exact rETH output on Uniswap v4.
        OasisAtomicRethBurnExecutor.UniV4BurnParams memory params =
            _uniV4Params(int256(exactRethOut), _DEFAULT_BRIBE_WEI, none);

        vm.prank(operator);
        (uint256 rethBurned, uint256 ethOwed, uint256 ethRedeemed, uint256 netEthProfit) =
            executor.executeAtomicBurnUniV4(params);

        assertEq(rethBurned, exactRethOut);
        assertGt(ethOwed, 0);
        assertLt(ethOwed, ethRedeemed);
        assertEq(ethRedeemed, reth.getEthValue(exactRethOut));
        assertEq(netEthProfit, ethRedeemed - ethOwed - _DEFAULT_BRIBE_WEI);
        assertEq(address(executor).balance, netEthProfit);
        assertEq(reth.balanceOf(address(executor)), 0);
    }

    function test_executeAtomicBurnUniV4_survivesStaleErc20Sync() public {
        // Simulate a prior call in the same transaction leaving CurrencyReserves synced to rETH.
        v4Manager.sync(Currency.wrap(address(reth)));

        address[] memory none = new address[](0);
        OasisAtomicRethBurnExecutor.UniV4BurnParams memory params =
            _uniV4Params(-int256(0.5 ether), 0, none);

        vm.prank(operator);
        (uint256 rethBurned,,, uint256 netEthProfit) = executor.executeAtomicBurnUniV4(params);
        assertGt(rethBurned, 0);
        assertGt(netEthProfit, 0);

        // Also survive a minipool withdrawal callback calling permissionless `PoolManager.sync(rETH)`
        // mid-transaction before `unlock("")` — proving `sync(address(0))` blocks this DoS vector.
        SyncGriefingMinipoolMock griefMp = new SyncGriefingMinipoolMock(v4Manager, address(reth));
        vm.prank(owner);
        executor.setApprovedMinipool(address(griefMp), true);
        address[] memory griefArr = new address[](1);
        griefArr[0] = address(griefMp);

        vm.prank(operator);
        (uint256 rethBurned2,,, uint256 netEthProfit2) =
            executor.executeAtomicBurnUniV4(_uniV4Params(-int256(0.5 ether), 0, griefArr));
        assertGt(rethBurned2, 0);
        assertGt(netEthProfit2, 0);
    }

    function test_consecutiveMultiVenueCallsInSameTxHaveNoTransientLeakage() public {
        address[] memory none = new address[](0);
        uint256 totalProfit;
        vm.startPrank(operator);

        {
            (uint256 r1, uint256 o1, uint256 e1, uint256 p1) =
                executor.executeAtomicBurnEkubo(_ekuboParams(0.5 ether, _DEFAULT_BRIBE_WEI, none));
            assertEq(o1, 0.5 ether);
            assertEq(e1, reth.getEthValue(r1));
            assertEq(p1, e1 - o1 - _DEFAULT_BRIBE_WEI);
            totalProfit += p1;
        }
        {
            (uint256 r2, uint256 o2, uint256 e2, uint256 p2) =
                executor.executeAtomicBurnUniV4(_uniV4Params(-int256(0.8 ether), 0, none));
            assertEq(o2, 0.8 ether);
            assertEq(e2, reth.getEthValue(r2));
            assertEq(p2, e2 - o2);
            totalProfit += p2;
        }
        {
            (uint256 r3, uint256 o3, uint256 e3, uint256 p3) =
                executor.executeAtomicBurnEkubo(_ekuboParams(-int128(0.3 ether), 0, none));
            assertEq(r3, 0.3 ether);
            assertEq(e3, reth.getEthValue(r3));
            assertEq(p3, e3 - o3);
            totalProfit += p3;
        }
        {
            (uint256 r4, uint256 o4, uint256 e4, uint256 p4) = executor.executeAtomicBurnUniV4(
                _uniV4Params(int256(0.25 ether), _DEFAULT_BRIBE_WEI, none)
            );
            assertEq(r4, 0.25 ether);
            assertEq(e4, reth.getEthValue(r4));
            assertEq(p4, e4 - o4 - _DEFAULT_BRIBE_WEI);
            totalProfit += p4;
        }
        vm.stopPrank();

        assertEq(address(executor).balance, totalProfit);
        assertEq(reth.balanceOf(address(executor)), 0);
    }

    function test_ekuboValidationAndEconomicGuards() public {
        address[] memory none = new address[](0);
        OasisAtomicRethBurnExecutor.EkuboBurnParams memory params =
            _ekuboParams(1 ether, _DEFAULT_BRIBE_WEI, none);

        // Unauthorized caller.
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnauthorizedOperator.selector, attacker
            )
        );
        vm.prank(attacker);
        executor.executeAtomicBurnEkubo(params);

        // Paused executor.
        vm.prank(guardian);
        executor.setPaused(true);
        vm.expectRevert(OasisAtomicRethBurnExecutor.ExecutorPaused.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkubo(params);
        vm.prank(owner);
        executor.setPaused(false);

        // Expired deadline.
        params.deadline = uint64(block.timestamp - 1);
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.DeadlinePassed.selector, params.deadline
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnEkubo(params);
        params.deadline = uint64(block.timestamp + 60);

        // Bribe exceeds cap.
        params.bribeWei = 0.05 ether + 1;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.BribeExceedsCap.selector, 0.05 ether + 1, 0.05 ether
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnEkubo(params);
        params.bribeWei = _DEFAULT_BRIBE_WEI;

        // Zero pool config.
        params.poolConfig = bytes32(0);
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidPoolConfig.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkubo(params);

        // Non-zero Ekubo extension blocked.
        address badExt = address(0x1234567890AbcdEF1234567890aBcdef12345678);
        params.poolConfig = bytes32(uint256(uint160(badExt)) << 96) | _EKUBO_ETH_RETH_CONFIG;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.DisallowedEkuboExtension.selector, badExt
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnEkubo(params);
        params.poolConfig = _EKUBO_ETH_RETH_CONFIG;

        // Zero sqrtRatioLimit.
        params.sqrtRatioLimit = 0;
        vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroSqrtRatioLimit.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkubo(params);
        params.sqrtRatioLimit = _EKUBO_SQRT_RATIO_LIMIT;

        // Zero & int128.min swapAmount.
        params.swapAmount = 0;
        vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAmount.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkubo(params);

        params.swapAmount = type(int128).min;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidSwapAmount.selector, type(int128).min
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnEkubo(params);
        params.swapAmount = 1 ether;

        // MinRethOut slippage guard (exact custom error).
        uint256 expectedOut = (1 ether * 1e18) / _DEX_PRICE_WAD;
        params.minRethOut = 10 ether;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InsufficientRethOut.selector, expectedOut, 10 ether
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnEkubo(params);
        params.minRethOut = 1;

        // Unprofitable burn reverts even if executor holds pre-existing ETH balance!
        vm.deal(address(executor), 5 ether);
        ekuboCore.setRethPriceWad(_RETH_BURN_RATE_WAD + 0.05 ether);
        vm.expectRevert();
        vm.prank(operator);
        executor.executeAtomicBurnEkubo(params);
        ekuboCore.setRethPriceWad(_DEX_PRICE_WAD);

        // Net ETH after bribe below requested floor reverts.
        params.minNetEthAfterBribe = 1 ether;
        vm.expectRevert();
        vm.prank(operator);
        executor.executeAtomicBurnEkubo(params);
        params.minNetEthAfterBribe = 1;

        // Reverting coinbase reverts BribeTransferFailed.
        RevertingAtomicCoinbaseMock badCoinbase = new RevertingAtomicCoinbaseMock();
        vm.coinbase(address(badCoinbase));
        vm.expectRevert(OasisAtomicRethBurnExecutor.BribeTransferFailed.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkubo(params);
        vm.coinbase(coinbase);
    }

    function test_minipoolAllowlistZeroAndMaxCount() public {
        // Too many minipools (> 8).
        address[] memory nine = new address[](9);
        for (uint256 i = 0; i < 9; i++) {
            nine[i] = address(mp1);
        }
        OasisAtomicRethBurnExecutor.EkuboBurnParams memory params = _ekuboParams(1 ether, 0, nine);
        vm.expectRevert(
            abi.encodeWithSelector(OasisAtomicRethBurnExecutor.TooManyMinipools.selector, 9)
        );
        vm.prank(operator);
        executor.executeAtomicBurnEkubo(params);

        // Zero minipool.
        address[] memory zeroArr = new address[](1);
        zeroArr[0] = address(0);
        params = _ekuboParams(1 ether, 0, zeroArr);
        vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAddress.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkubo(params);

        // Unapproved minipool rejected while enforced, allowed after disabling allowlist.
        MockAtomicRocketMinipool mp4 = new MockAtomicRocketMinipool(payable(address(reth)));
        address[] memory unapproved = new address[](1);
        unapproved[0] = address(mp4);
        params = _ekuboParams(1 ether, 0, unapproved);
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnapprovedMinipool.selector, address(mp4)
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnEkubo(params);

        vm.prank(owner);
        executor.setEnforceMinipoolAllowlist(false);
        vm.prank(operator);
        (uint256 burned,,,) = executor.executeAtomicBurnEkubo(params);
        assertGt(burned, 0);
    }

    function test_uniV4ValidationAndCallbackAuthentication() public {
        address[] memory none = new address[](0);
        OasisAtomicRethBurnExecutor.UniV4BurnParams memory params =
            _uniV4Params(-int256(1 ether), 0, none);

        // Non-zero hooks rejected.
        params.poolKey.hooks = IHooks(address(0x1111));
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
        vm.prank(operator);
        executor.executeAtomicBurnUniV4(params);
        params.poolKey.hooks = IHooks(address(0));

        // Non-zero currency0 rejected.
        params.poolKey.currency0 = Currency.wrap(address(0x2222));
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
        vm.prank(operator);
        executor.executeAtomicBurnUniV4(params);
        params.poolKey.currency0 = Currency.wrap(address(0));

        // Wrong currency1 rejected.
        params.poolKey.currency1 = Currency.wrap(address(0x3333));
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
        vm.prank(operator);
        executor.executeAtomicBurnUniV4(params);
        params.poolKey.currency1 = Currency.wrap(address(reth));

        // Non-positive tickSpacing or fee > 1_000_000 rejected.
        params.poolKey.tickSpacing = 0;
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
        vm.prank(operator);
        executor.executeAtomicBurnUniV4(params);
        params.poolKey.tickSpacing = _UNIV4_TICK_SPACING;

        params.poolKey.fee = 1_000_001;
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
        vm.prank(operator);
        executor.executeAtomicBurnUniV4(params);
        params.poolKey.fee = _UNIV4_FEE;

        // Invalid amountSpecified & sqrtPriceLimitX96.
        params.amountSpecified = 0;
        vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAmount.selector);
        vm.prank(operator);
        executor.executeAtomicBurnUniV4(params);

        params.amountSpecified = type(int256).min;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidUniV4AmountSpecified.selector, type(int256).min
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnUniV4(params);
        params.amountSpecified = -int256(1 ether);

        params.sqrtPriceLimitX96 = TickMath.MIN_SQRT_PRICE;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidSqrtPriceLimit.selector, TickMath.MIN_SQRT_PRICE
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnUniV4(params);
        params.sqrtPriceLimitX96 = TickMath.MIN_SQRT_PRICE + 1;

        // UniV4 MinRethOut slippage guard reverts with InsufficientRethOut (no bribe paid).
        params.minRethOut = 10 ether;
        params.bribeWei = _DEFAULT_BRIBE_WEI;
        uint256 cbBeforeRevert = coinbase.balance;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InsufficientRethOut.selector,
                865_380_921_126_353_054,
                10 ether
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnUniV4(params);
        assertEq(coinbase.balance, cbBeforeRevert);
        params.minRethOut = 1;
        params.bribeWei = 0;

        // Direct spoofed callbacks rejected.
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnauthorizedCallbackCaller.selector, attacker
            )
        );
        vm.prank(attacker);
        executor.locked_6416899205(1);

        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnauthorizedCallbackCaller.selector, attacker
            )
        );
        vm.prank(attacker);
        executor.unlockCallback("");

        // Unsolicited callbacks from real singleton outside active lock/unlock rejected.
        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallback.selector);
        vm.prank(address(ekuboCore));
        executor.locked_6416899205(1);

        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallback.selector);
        vm.prank(address(v4Manager));
        executor.unlockCallback("");
    }

    function test_adversarialCallbacksAndReentrancyBlocked() public {
        address[] memory none = new address[](0);
        OasisAtomicRethBurnExecutor.EkuboBurnParams memory params = _ekuboParams(1 ether, 0, none);

        // 1. Noop lock that skips callback -> CallbackNotInvoked.
        ekuboCore.setAdversarialFlags(true, false, false, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.CallbackNotInvoked.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkubo(params);

        // 2. Double callback inside one lock -> UnexpectedCallback (single-use EIP-1153 gate).
        ekuboCore.setAdversarialFlags(false, true, false, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallback.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkubo(params);

        // 3. Truncated swap return data (< 64 bytes) -> InvalidSwapReturnData.
        ekuboCore.setAdversarialFlags(false, false, true, false);
        vm.expectRevert(
            abi.encodeWithSelector(OasisAtomicRethBurnExecutor.InvalidSwapReturnData.selector, 32)
        );
        vm.prank(operator);
        executor.executeAtomicBurnEkubo(params);

        // 4. Flipped swap delta signs -> UnexpectedSwapDeltas.
        ekuboCore.setAdversarialFlags(false, false, false, true);
        vm.expectRevert();
        vm.prank(operator);
        executor.executeAtomicBurnEkubo(params);
        ekuboCore.setAdversarialFlags(false, false, false, false);

        // 5. Reentrant minipool blocked by EIP-1153 `nonReentrant`.
        ReentrantAtomicMinipoolMock evilMp =
            new ReentrantAtomicMinipoolMock(executor, _EKUBO_ETH_RETH_CONFIG);
        vm.prank(owner);
        executor.setApprovedMinipool(address(evilMp), true);
        address[] memory evilArr = new address[](1);
        evilArr[0] = address(evilMp);
        OasisAtomicRethBurnExecutor.EkuboBurnParams memory reentParams =
            _ekuboParams(1 ether, 0, evilArr);
        vm.expectRevert(OasisAtomicRethBurnExecutor.ReentrantCall.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkubo(reentParams);

        // 6. Adversarial UniV4 PoolManager: non-empty callback data & skipped callback.
        AdversarialPoolManagerMock badMgr = new AdversarialPoolManagerMock();
        OasisAtomicRethBurnExecutor exec2 = new OasisAtomicRethBurnExecutor(
            address(reth),
            address(ekuboCore),
            address(badMgr),
            owner,
            guardian,
            treasury,
            revenueSink
        );
        vm.prank(owner);
        exec2.setOperator(operator, true);

        OasisAtomicRethBurnExecutor.UniV4BurnParams memory v4p =
            _uniV4Params(-int256(1 ether), 0, none);

        badMgr.setFlags(false, false, true, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallbackData.selector);
        vm.prank(operator);
        exec2.executeAtomicBurnUniV4(v4p);

        badMgr.setFlags(true, false, false, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.CallbackNotInvoked.selector);
        vm.prank(operator);
        exec2.executeAtomicBurnUniV4(v4p);
    }

    function test_twoZoneCustodyAdminAndMultiOperator() public {
        // Generate real profit via zero-inventory Ekubo burn first.
        address[] memory none = new address[](0);
        vm.prank(operator);
        (,,, uint256 profit) =
            executor.executeAtomicBurnEkubo(_ekuboParams(2 ether, _DEFAULT_BRIBE_WEI, none));
        assertEq(address(executor).balance, profit);
        reth.mint(address(executor), 1 ether);

        // Sweep profit exclusively to REVENUE_SINK.
        uint256 sinkBefore = revenueSink.balance;
        vm.prank(operator);
        executor.sweepEthToRevenueSink(profit / 2);
        assertEq(revenueSink.balance - sinkBefore, profit / 2);

        vm.prank(operator);
        executor.sweepProfitToRevenueSink(address(reth), 0.4 ether);
        assertEq(reth.balanceOf(revenueSink), 0.4 ether);

        // Operator cannot call emergency rescue.
        vm.expectRevert();
        vm.prank(operator);
        executor.emergencyRescueEth(1);

        // Guardian can pause, cannot unpause; paused blocks sweeps but NOT owner emergency rescue.
        vm.prank(guardian);
        executor.setPaused(true);
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnauthorizedPauseCaller.selector, guardian
            )
        );
        vm.prank(guardian);
        executor.setPaused(false);

        vm.expectRevert(OasisAtomicRethBurnExecutor.ExecutorPaused.selector);
        vm.prank(operator);
        executor.sweepEthToRevenueSink(1);

        uint256 treasBefore = treasury.balance;
        uint256 remEth = address(executor).balance;
        vm.prank(owner);
        executor.emergencyRescueEth(remEth);
        assertEq(treasury.balance - treasBefore, remEth);

        vm.prank(owner);
        executor.emergencyRescueToken(address(reth), 0.6 ether);
        assertEq(reth.balanceOf(treasury), 0.6 ether);

        // Multi-operator fallback, revocation, and admin setters.
        address operator2 = makeAddr("operator2");
        address newGuardian = makeAddr("newGuardian");
        vm.startPrank(owner);
        executor.setPaused(false);
        executor.setOperator(operator2, true);
        executor.setGuardian(newGuardian);
        executor.setMaxBribeWei(0.2 ether);
        vm.stopPrank();

        assertEq(executor.guardian(), newGuardian);
        assertEq(executor.maxBribeWei(), 0.2 ether);

        // Original operator (mapping fallback), operator2 (fast slot), and owner all work.
        vm.prank(operator);
        executor.executeAtomicBurnEkubo(_ekuboParams(0.5 ether, 0, none));
        vm.prank(operator2);
        executor.executeAtomicBurnEkubo(_ekuboParams(0.5 ether, 0, none));
        vm.prank(owner);
        executor.executeAtomicBurnEkubo(_ekuboParams(0.5 ether, 0, none));

        // Revoking operator2 immediately clears fast slot.
        vm.prank(owner);
        executor.setOperator(operator2, false);
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnauthorizedOperator.selector, operator2
            )
        );
        vm.prank(operator2);
        executor.executeAtomicBurnEkubo(_ekuboParams(0.5 ether, 0, none));

        // Config bounds & NoStateChange.
        uint256 badBribe = uint256(type(uint64).max) + 1;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.ConfigValueOutOfBounds.selector,
                badBribe,
                uint256(type(uint64).max)
            )
        );
        vm.prank(owner);
        executor.setMaxBribeWei(badBribe);

        vm.expectRevert(OasisAtomicRethBurnExecutor.NoStateChange.selector);
        vm.prank(owner);
        executor.setMaxBribeWei(0.2 ether);
    }

    function testFuzz_ekuboProfitConservationAndPrincipalProtection(
        uint96 rawSwapIn,
        uint64 rawPreBalance,
        uint48 rawBribe
    ) public {
        uint256 swapIn = bound(uint256(rawSwapIn), 0.01 ether, 20 ether);
        uint256 preBalance = uint256(rawPreBalance);
        uint256 expectedRethOut = (swapIn * 1e18) / _DEX_PRICE_WAD;
        uint256 expectedEthRedeemed = reth.getEthValue(expectedRethOut);
        vm.assume(expectedEthRedeemed > swapIn);
        uint256 grossProfit = expectedEthRedeemed - swapIn;
        uint256 maxAllowedBribe = grossProfit < 0.05 ether ? grossProfit : 0.05 ether;
        uint256 bribeWei = bound(uint256(rawBribe), 0, maxAllowedBribe);

        if (preBalance > 0) {
            vm.deal(address(executor), preBalance);
        }
        uint256 cbBefore = coinbase.balance;
        address[] memory none = new address[](0);
        OasisAtomicRethBurnExecutor.EkuboBurnParams memory params =
            OasisAtomicRethBurnExecutor.EkuboBurnParams({
                deadline: uint64(block.timestamp + 60),
                poolConfig: _EKUBO_ETH_RETH_CONFIG,
                sqrtRatioLimit: _EKUBO_SQRT_RATIO_LIMIT,
                // Bounded to [0.01 ether, 20 ether] << type(int128).max.
                // forge-lint: disable-next-line(unsafe-typecast)
                swapAmount: int128(int256(swapIn)),
                skipAhead: 0,
                minRethOut: expectedRethOut,
                bribeWei: bribeWei,
                minNetEthAfterBribe: grossProfit - bribeWei,
                minipools: none
            });

        vm.prank(operator);
        (uint256 rethBurned, uint256 ethOwed, uint256 ethRedeemed, uint256 netEthProfit) =
            executor.executeAtomicBurnEkubo(params);

        assertEq(rethBurned, expectedRethOut);
        assertEq(ethOwed, swapIn);
        assertEq(ethRedeemed, expectedEthRedeemed);
        assertEq(netEthProfit, grossProfit - bribeWei);
        assertEq(address(executor).balance, preBalance + netEthProfit);
        assertEq(reth.balanceOf(address(executor)), 0);
        assertEq(coinbase.balance - cbBefore, bribeWei);
    }
}
