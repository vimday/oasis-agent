// SPDX-License-Identifier: BUSL-1.1
pragma solidity 0.8.26;

import { Test, Vm, console2 } from "forge-std/Test.sol";
import { PoolManager } from "@uniswap/v4-core/src/PoolManager.sol";
import { IHooks } from "@uniswap/v4-core/src/interfaces/IHooks.sol";
import { IPoolManager } from "@uniswap/v4-core/src/interfaces/IPoolManager.sol";
import { IUnlockCallback } from "@uniswap/v4-core/src/interfaces/callback/IUnlockCallback.sol";
import { StateLibrary } from "@uniswap/v4-core/src/libraries/StateLibrary.sol";
import { TickMath } from "@uniswap/v4-core/src/libraries/TickMath.sol";
import { TransientStateLibrary } from "@uniswap/v4-core/src/libraries/TransientStateLibrary.sol";
import { BalanceDelta } from "@uniswap/v4-core/src/types/BalanceDelta.sol";
import { Currency } from "@uniswap/v4-core/src/types/Currency.sol";
import { PoolId } from "@uniswap/v4-core/src/types/PoolId.sol";
import { PoolKey } from "@uniswap/v4-core/src/types/PoolKey.sol";
import { ModifyLiquidityParams } from "@uniswap/v4-core/src/types/PoolOperation.sol";

import { IUniswapV3SwapCallback } from "../src/interfaces/IUniswapV3SwapCallback.sol";
import {
    ICurveCryptoSwap,
    IEkuboCore,
    IUniswapV3Pool,
    IWETH9,
    OasisAtomicRethBurnExecutor
} from "../src/OasisAtomicRethBurnExecutor.sol";
import { Ownable } from "@openzeppelin/contracts/access/Ownable.sol";
import { IERC20 } from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import { IRocketMinipool, IRocketTokenRETH } from "../src/OasisInventoryBurnExecutor.sol";

// The vendored forge-std still exposes the deprecated lastCallGas name.
interface IFrameGasVm {
    function lastFrameGas() external view returns (Vm.Gas memory);
}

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

/// @notice Distinct-bytecode legacy Rocket Pool minipool mock for atomic 4-way canonical tests.
contract MockAtomicLegacyRocketMinipool is IRocketMinipool {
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
///         (`0x1b389d76a04d01026c5f5b0a125d4ccf26f9cd51`) for atomic 45B EIP-1167 Megapool tests.
contract MockAtomicRocketMegapoolImpl {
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
contract MockAtomicRocketNodeDistributor {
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

/// @notice Minimal non-rebasing ERC-20 mock matching Lido `wstETH` transfer semantics.
contract MockWstETH is IERC20 {
    string public constant name = "Wrapped liquid staked Ether 2.0";
    string public constant symbol = "wstETH";
    uint8 public constant decimals = 18;

    uint256 public totalSupply;
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;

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

    function _transfer(address from, address to, uint256 amount) private {
        uint256 bal = balanceOf[from];
        require(bal >= amount, "BALANCE");
        balanceOf[from] = bal - amount;
        balanceOf[to] += amount;
        emit Transfer(from, to, amount);
    }
}

/// @notice Wire-accurate Ekubo Core mock verifying exact 132-byte swap, 60-byte withdraw,
///         0-byte native ETH pay, `0x00000000` `locked_6416899205` callback, anonymous `log0`
///         swap emission, and strict flash-accounting debt settlement.
contract MockEkuboCore is IEkuboCore {
    MockAtomicRocketTokenRETH public immutable RETH_TOKEN;
    uint256 public rethPriceWad;
    address public twoHopToken;
    uint256 public twoHopPriceWad;

    bool private _locked;
    address private _locker;
    uint256 private _ethDebt;
    uint256 private _rethCredit;
    uint256 private _twoHopCredit;

    // Inspection hooks for unit tests.
    bytes public lastSwapCalldata;
    bytes public lastWithdrawCalldata;
    uint256 public lockCallCount;

    // Adversarial test modes.
    bool public skipCallback;
    bool public doubleCallback;
    bool public shortReturnData;
    bool public flipDeltaSigns;
    uint128 public partialFillOut;
    uint128 public overchargeEthOwed;

    constructor(MockAtomicRocketTokenRETH rethToken_, uint256 rethPriceWad_) {
        RETH_TOKEN = rethToken_;
        rethPriceWad = rethPriceWad_;
    }

    function setRethPriceWad(uint256 newPriceWad) external {
        rethPriceWad = newPriceWad;
    }

    function setTwoHopToken(address token_, uint256 priceWad_) external {
        twoHopToken = token_;
        twoHopPriceWad = priceWad_;
    }

    function setPartialFillOut(uint128 partialOut_) external {
        partialFillOut = partialOut_;
    }

    function setOverchargeEthOwed(uint128 ethOwed_) external {
        overchargeEthOwed = ethOwed_;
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

    function spoofReenterLocked(address target) external {
        OasisAtomicRethBurnExecutor(payable(target)).locked_6416899205(99);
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
        _twoHopCredit = 0;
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

        require(_ethDebt == 0 && _rethCredit == 0 && _twoHopCredit == 0, "UNSETTLED_DELTA");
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
            require(token0 == address(0), "BAD_TOKEN0");

            uint96 sqrtRatioLimit = uint96(bytes12(msg.data[100:112]));
            int128 swapAmount = int128(uint128(bytes16(msg.data[112:128])));
            uint32 tail = uint32(bytes4(msg.data[128:132]));
            require(sqrtRatioLimit > 0 && swapAmount != 0, "BAD_SWAP_ARGS");

            uint128 ethOwed;
            uint128 tokenOut;
            if (token1 == address(RETH_TOKEN)) {
                if (swapAmount > 0) {
                    ethOwed = uint128(swapAmount);
                    tokenOut = uint128((uint256(ethOwed) * 1e18) / rethPriceWad);
                } else {
                    tokenOut = uint128(uint256(-int256(swapAmount)));
                    ethOwed = uint128((uint256(tokenOut) * rethPriceWad) / 1e18);
                }
                _ethDebt += ethOwed;
                _rethCredit += tokenOut;
            } else {
                require(token1 == twoHopToken && twoHopToken != address(0), "BAD_TOKENS");
                if (swapAmount < 0) {
                    // Canonical Ekubo `SwapParameters`: exact-output `ETH -> token1` MUST set
                    // bit 31 (`isToken1 = true`) alongside negative `swapAmount`.
                    require((tail >> 31) == 1, "BAD_TWOHOP_DIR");
                    tokenOut =
                        partialFillOut > 0 ? partialFillOut : uint128(uint256(-int256(swapAmount)));
                    ethOwed = uint128((uint256(tokenOut) * twoHopPriceWad + 1e18 - 1) / 1e18);
                } else {
                    // Canonical Ekubo `SwapParameters`: exact-input `ETH -> token1` MUST clear
                    // bit 31 (`isToken1 = false`) alongside positive `swapAmount`.
                    require((tail >> 31) == 0, "BAD_TWOHOP_DIR");
                    ethOwed = overchargeEthOwed > 0 ? overchargeEthOwed : uint128(swapAmount);
                    tokenOut = partialFillOut > 0
                        ? partialFillOut
                        : uint128((uint256(uint128(swapAmount)) * 1e18) / twoHopPriceWad);
                }
                _ethDebt += ethOwed;
                _twoHopCredit += tokenOut;
            }

            int128 delta0 = int128(ethOwed);
            int128 delta1 = -int128(tokenOut);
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
            if (token == address(RETH_TOKEN)) {
                require(amount <= _rethCredit, "EXCEEDS_CREDIT");
                _rethCredit -= amount;
                require(RETH_TOKEN.transfer(recipient, amount), "WITHDRAW_XFER");
            } else {
                require(token == twoHopToken && twoHopToken != address(0), "BAD_WITHDRAW_TOKEN");
                require(amount <= _twoHopCredit, "EXCEEDS_CREDIT");
                _twoHopCredit -= amount;
                require(IERC20(token).transfer(recipient, amount), "WITHDRAW_XFER");
            }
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
            uint256 need0 = uint256(-int256(d0));
            address token0 = Currency.unwrap(key.currency0);
            if (token0 == address(0)) {
                MANAGER.sync(Currency.wrap(address(0)));
                MANAGER.settle{ value: need0 }();
            } else {
                MANAGER.sync(key.currency0);
                require(IERC20(token0).transfer(address(MANAGER), need0), "TOKEN0_SETTLE");
                MANAGER.settle();
            }
        }
        if (d1 < 0) {
            uint256 rethNeed = uint256(-int256(d1));
            MANAGER.sync(key.currency1);
            require(
                IERC20(Currency.unwrap(key.currency1)).transfer(address(MANAGER), rethNeed),
                "RETH_SETTLE"
            );
            MANAGER.settle();
        }
        return "";
    }
}

/// @notice Adversarial Uniswap v4 PoolManager mock for testing double-callback / non-empty data
///         and out-of-order nested split callback spoofing.
contract AdversarialPoolManagerMock {
    bool public skipCallback;
    bool public doubleCallback;
    bool public nonEmptyCallbackData;
    bool public nonEmptyReturn;
    bool public reenterEkubo;
    MockEkuboCore public ekuboTarget;
    bool public spoofUniV3;
    MockUniswapV3Pool public uniV3Target;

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
        reenterEkubo = false;
        spoofUniV3 = false;
    }

    function setReenterEkubo(MockEkuboCore ekuboTarget_) external {
        ekuboTarget = ekuboTarget_;
        reenterEkubo = true;
    }

    function setSpoofUniV3(MockUniswapV3Pool uniV3Target_) external {
        uniV3Target = uniV3Target_;
        spoofUniV3 = true;
    }

    function spoofUnlockCallback(address target) external {
        IUnlockCallback(target).unlockCallback("");
    }

    function unlock(bytes calldata) external returns (bytes memory) {
        if (reenterEkubo) {
            ekuboTarget.spoofReenterLocked(msg.sender);
        }
        if (spoofUniV3) {
            uniV3Target.spoofCallback(msg.sender, -int256(0.5 ether), int256(0.58 ether), "");
        }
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

/// @notice Adversarial Ekubo mock invoking UniV4 `unlockCallback` while `_CB_SPLIT_EKUBO` is armed.
contract SpoofUnlockDuringEkuboLockMock is IEkuboCore {
    AdversarialPoolManagerMock public immutable BAD_MGR;

    constructor(AdversarialPoolManagerMock badMgr_) {
        BAD_MGR = badMgr_;
    }

    function lock() external {
        BAD_MGR.spoofUnlockCallback(msg.sender);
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

/// @notice Minipool mock reverting with a custom error to prove exact revert-data bubbling.
contract RevertingAtomicMinipoolMock is IRocketMinipool {
    error CustomAtomicMinipoolFailure(uint256 code);

    function distributeBalance(bool) external pure {
        revert CustomAtomicMinipoolFailure(777);
    }
}

/// @notice Malicious minipool attempting reentrancy into packed 0d/1d atomic entrypoints.
contract ReentrantPacked1AtomicMinipoolMock is IRocketMinipool {
    OasisAtomicRethBurnExecutor public immutable TARGET;
    bytes32 public immutable POOL_CONFIG;
    uint256 public immutable WORD0;
    uint256 public immutable WORD1;
    uint256 public immutable WORD2;
    uint256 public immutable WORD3;
    uint8 public immutable MODE;

    // MODE: 0 = EkuboPacked, 1 = EkuboPacked1, 2 = TwoHopPacked, 3 = TwoHopPacked1
    constructor(
        OasisAtomicRethBurnExecutor target_,
        bytes32 poolConfig_,
        uint256 word0_,
        uint256 word1_,
        uint256 word2_,
        uint256 word3_,
        uint8 mode_
    ) {
        TARGET = target_;
        POOL_CONFIG = poolConfig_;
        WORD0 = word0_;
        WORD1 = word1_;
        WORD2 = word2_;
        WORD3 = word3_;
        MODE = mode_;
    }

    function distributeBalance(bool) external {
        if (MODE == 0) {
            TARGET.executeAtomicBurnEkuboPacked(POOL_CONFIG, WORD0, WORD1);
        } else if (MODE == 1) {
            TARGET.executeAtomicBurnEkuboPacked1(POOL_CONFIG, address(this), WORD0, WORD1);
        } else if (MODE == 2) {
            TARGET.executeAtomicBurnWstethTwoHopPacked(POOL_CONFIG, WORD0, WORD1, WORD2, WORD3);
        } else {
            TARGET.executeAtomicBurnWstethTwoHopPacked1(
                POOL_CONFIG, address(this), WORD0, WORD1, WORD2, WORD3
            );
        }
    }
}

/// @notice Coinbase receiver mock rejecting native ETH bribes.
contract RevertingAtomicCoinbaseMock {
    receive() external payable {
        revert("NO_BRIBE");
    }
}

/// @notice Malicious Ekubo core attempting direct reentrancy into `executeAtomicBurnEkuboPacked`.
contract ReentrantPackedEkuboCoreMock is IEkuboCore {
    bytes32 public immutable POOL_CONFIG;
    uint256 public immutable WORD0;
    uint256 public immutable WORD1;

    constructor(bytes32 poolConfig_, uint256 word0_, uint256 word1_) {
        POOL_CONFIG = poolConfig_;
        WORD0 = word0_;
        WORD1 = word1_;
    }

    function lock() external {
        OasisAtomicRethBurnExecutor(payable(msg.sender))
            .executeAtomicBurnEkuboPacked(POOL_CONFIG, WORD0, WORD1);
    }
}

/// @notice Malicious coinbase receiver attempting reentrancy into `executeAtomicBurnEkuboPacked`.
contract ReentrantPackedCoinbaseMock {
    OasisAtomicRethBurnExecutor public immutable TARGET;
    bytes32 public immutable POOL_CONFIG;
    uint256 public immutable WORD0;
    uint256 public immutable WORD1;
    bool public reentrancyBlocked;

    constructor(
        OasisAtomicRethBurnExecutor target_,
        bytes32 poolConfig_,
        uint256 word0_,
        uint256 word1_
    ) {
        TARGET = target_;
        POOL_CONFIG = poolConfig_;
        WORD0 = word0_;
        WORD1 = word1_;
    }

    receive() external payable {
        try TARGET.executeAtomicBurnEkuboPacked(POOL_CONFIG, WORD0, WORD1) {
            revert("UNEXPECTED_REENTRY_SUCCESS");
        } catch (bytes memory reason) {
            reentrancyBlocked = bytes4(reason) == OasisAtomicRethBurnExecutor.ReentrantCall.selector;
            revert("REENTRY_BLOCKED");
        }
    }
}

/// @notice Malicious Ekubo core attempting direct reentrancy into `executeAtomicBurnWstethTwoHopPacked`.
contract ReentrantPackedTwoHopEkuboCoreMock is IEkuboCore {
    bytes32 public immutable POOL_CONFIG;
    uint256 public immutable WORD0;
    uint256 public immutable WORD1;
    uint256 public immutable WORD2;
    uint256 public immutable WORD3;

    constructor(
        bytes32 poolConfig_,
        uint256 word0_,
        uint256 word1_,
        uint256 word2_,
        uint256 word3_
    ) {
        POOL_CONFIG = poolConfig_;
        WORD0 = word0_;
        WORD1 = word1_;
        WORD2 = word2_;
        WORD3 = word3_;
    }

    function lock() external {
        OasisAtomicRethBurnExecutor(payable(msg.sender))
            .executeAtomicBurnWstethTwoHopPacked(POOL_CONFIG, WORD0, WORD1, WORD2, WORD3);
    }
}

/// @notice Malicious coinbase receiver attempting reentrancy into `executeAtomicBurnWstethTwoHopPacked`.
contract ReentrantPackedTwoHopCoinbaseMock {
    OasisAtomicRethBurnExecutor public immutable TARGET;
    bytes32 public immutable POOL_CONFIG;
    uint256 public immutable WORD0;
    uint256 public immutable WORD1;
    uint256 public immutable WORD2;
    uint256 public immutable WORD3;
    bool public reentrancyBlocked;

    constructor(
        OasisAtomicRethBurnExecutor target_,
        bytes32 poolConfig_,
        uint256 word0_,
        uint256 word1_,
        uint256 word2_,
        uint256 word3_
    ) {
        TARGET = target_;
        POOL_CONFIG = poolConfig_;
        WORD0 = word0_;
        WORD1 = word1_;
        WORD2 = word2_;
        WORD3 = word3_;
    }

    receive() external payable {
        try TARGET.executeAtomicBurnWstethTwoHopPacked(POOL_CONFIG, WORD0, WORD1, WORD2, WORD3) {
            revert("UNEXPECTED_REENTRY_SUCCESS");
        } catch (bytes memory reason) {
            reentrancyBlocked = bytes4(reason) == OasisAtomicRethBurnExecutor.ReentrantCall.selector;
            revert("REENTRY_BLOCKED");
        }
    }
}

/// @notice Minimal canonical WETH9 mock supporting native ETH `deposit()` and ERC-20 transfers.
contract MockWETH9 is IWETH9 {
    string public constant name = "Wrapped Ether";
    string public constant symbol = "WETH";
    uint8 public constant decimals = 18;

    uint256 public totalSupply;
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;

    event Deposit(address indexed dst, uint256 wad);

    receive() external payable {
        deposit();
    }

    function deposit() public payable {
        balanceOf[msg.sender] += msg.value;
        totalSupply += msg.value;
        emit Deposit(msg.sender, msg.value);
        emit Transfer(address(0), msg.sender, msg.value);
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

    function _transfer(address from, address to, uint256 amount) private {
        uint256 bal = balanceOf[from];
        require(bal >= amount, "BALANCE");
        balanceOf[from] = bal - amount;
        balanceOf[to] += amount;
        emit Transfer(from, to, amount);
    }
}

/// @notice Wire-accurate Uniswap v3 rETH/WETH pool mock performing exact-output flash swaps,
///         invoking `uniswapV3SwapCallback`, verifying WETH balance delta, and emitting canonical
///         Uniswap v3 `Swap` events.
contract MockUniswapV3Pool is IUniswapV3Pool {
    address public immutable override token0;
    address public immutable override token1;
    uint256 public rethPriceWad;

    // Adversarial modes for security tests.
    bool public skipCallback;
    bool public doubleCallback;
    bool public nonEmptyCallbackData;
    uint256 public partialFillRethOut;
    bool public tamperReturnAmount0;
    bool public reenterExecutor;
    bool public reenterV4V3;
    bool public spoofOtherCaller;
    address public spoofProxy;

    event Swap(
        address indexed sender,
        address indexed recipient,
        int256 amount0,
        int256 amount1,
        uint160 sqrtPriceX96,
        uint128 liquidity,
        int24 tick
    );

    constructor(address token0_, address token1_, uint256 rethPriceWad_) {
        token0 = token0_;
        token1 = token1_;
        rethPriceWad = rethPriceWad_;
    }

    function setRethPriceWad(uint256 newPriceWad) external {
        rethPriceWad = newPriceWad;
    }

    function setAdversarialFlags(
        bool skipCallback_,
        bool doubleCallback_,
        bool nonEmptyCallbackData_,
        uint256 partialFillRethOut_,
        bool tamperReturnAmount0_
    ) external {
        skipCallback = skipCallback_;
        doubleCallback = doubleCallback_;
        nonEmptyCallbackData = nonEmptyCallbackData_;
        partialFillRethOut = partialFillRethOut_;
        tamperReturnAmount0 = tamperReturnAmount0_;
        reenterExecutor = false;
        reenterV4V3 = false;
        spoofOtherCaller = false;
    }

    function setReenterExecutor(bool enabled) external {
        reenterExecutor = enabled;
    }

    function setReenterV4V3(bool enabled) external {
        reenterV4V3 = enabled;
    }

    function setSpoofOtherCaller(address proxy_) external {
        spoofOtherCaller = true;
        spoofProxy = proxy_;
    }

    function spoofCallback(address target, int256 a0, int256 a1, bytes calldata data) external {
        IUniswapV3SwapCallback(target).uniswapV3SwapCallback(a0, a1, data);
    }

    function swap(
        address recipient,
        bool zeroForOne,
        int256 amountSpecified,
        uint160 sqrtPriceLimitX96,
        bytes calldata
    ) external override returns (int256 amount0, int256 amount1) {
        require(!zeroForOne, "DIR");
        require(amountSpecified < 0, "EXACT_OUT");
        require(
            sqrtPriceLimitX96 > TickMath.MIN_SQRT_PRICE
                && sqrtPriceLimitX96 < TickMath.MAX_SQRT_PRICE,
            "SPL"
        );

        uint256 rethOut = partialFillRethOut > 0 ? partialFillRethOut : uint256(-amountSpecified);
        uint256 wethOwed = (rethOut * rethPriceWad) / 1e18;
        require(wethOwed > 0, "ZERO_WETH");

        amount0 = -int256(rethOut);
        amount1 = int256(wethOwed);

        // Flash-transfer rETH (`token0`) to recipient before callback.
        require(IERC20(token0).transfer(recipient, rethOut), "RETH_XFER");
        uint256 wethBefore = IERC20(token1).balanceOf(address(this));

        if (reenterExecutor) {
            address[] memory none = new address[](0);
            PoolKey memory dummyKey = PoolKey({
                currency0: Currency.wrap(address(0)),
                currency1: Currency.wrap(token0),
                fee: 20_500,
                tickSpacing: 205,
                hooks: IHooks(address(0))
            });
            OasisAtomicRethBurnExecutor.TriSplitParams memory nested =
                OasisAtomicRethBurnExecutor.TriSplitParams({
                    deadline: uint64(block.timestamp + 60),
                    ekuboPoolConfig: 0x00000000000000000000000000000000000000000020c49ba5e353f7800003e8,
                    ekuboSqrtRatioLimit: 0x00000000400065a8177fae27,
                    ekuboSwapAmount: int128(0.1 ether),
                    ekuboSkipAhead: 0,
                    uniV4PoolKey: dummyKey,
                    uniV4AmountSpecified: -int256(0.1 ether),
                    uniV4SqrtPriceLimitX96: TickMath.MIN_SQRT_PRICE + 1,
                    uniV3Pool: address(this),
                    uniV3RethOut: uint128(0.1 ether),
                    uniV3SqrtPriceLimitX96: TickMath.MAX_SQRT_PRICE - 1,
                    maxUniV3WethIn: 1 ether,
                    minTotalRethOut: 1,
                    bribeWei: 0,
                    minNetEthAfterBribe: 1,
                    minipools: none
                });
            OasisAtomicRethBurnExecutor(payable(msg.sender)).executeAtomicBurnTriSplit(nested);
        }

        if (reenterV4V3) {
            address[] memory none = new address[](0);
            PoolKey memory dummyKey = PoolKey({
                currency0: Currency.wrap(address(0)),
                currency1: Currency.wrap(token0),
                fee: 20_500,
                tickSpacing: 205,
                hooks: IHooks(address(0))
            });
            OasisAtomicRethBurnExecutor.UniV4UniV3SplitParams memory nestedV4V3 =
                OasisAtomicRethBurnExecutor.UniV4UniV3SplitParams({
                    deadline: uint64(block.timestamp + 60),
                    uniV4PoolKey: dummyKey,
                    uniV4AmountSpecified: -int256(0.1 ether),
                    uniV4SqrtPriceLimitX96: TickMath.MIN_SQRT_PRICE + 1,
                    uniV3Pool: address(this),
                    uniV3RethOut: uint128(0.1 ether),
                    uniV3SqrtPriceLimitX96: TickMath.MAX_SQRT_PRICE - 1,
                    maxUniV3WethIn: 1 ether,
                    minTotalRethOut: 1,
                    bribeWei: 0,
                    minNetEthAfterBribe: 1,
                    minipools: none
                });
            OasisAtomicRethBurnExecutor(payable(msg.sender))
                .executeAtomicBurnUniV4UniV3Split(nestedV4V3);
        }

        if (spoofOtherCaller) {
            MockUniswapV3Pool(spoofProxy).spoofCallback(msg.sender, amount0, amount1, "");
        }

        if (!skipCallback) {
            bytes memory cbData = nonEmptyCallbackData ? bytes(hex"01") : bytes("");
            IUniswapV3SwapCallback(msg.sender).uniswapV3SwapCallback(amount0, amount1, cbData);
            if (doubleCallback) {
                IUniswapV3SwapCallback(msg.sender).uniswapV3SwapCallback(amount0, amount1, "");
            }
            uint256 wethAfter = IERC20(token1).balanceOf(address(this));
            require(wethAfter >= wethBefore + wethOwed, "IIA");
        }

        emit Swap(
            msg.sender,
            recipient,
            amount0,
            amount1,
            uint160(86_000_000_000_000_000_000_000_000_000),
            uint128(500 ether),
            int24(1480)
        );

        if (tamperReturnAmount0) {
            amount0 = amount0 + 1;
        }
    }
}

/// @notice Adversarial Ekubo mock invoking `uniswapV3SwapCallback` during `_CB_TRI_EKUBO`.
contract SpoofUniV3CallbackDuringEkuboLockMock is IEkuboCore {
    MockUniswapV3Pool public immutable V3_POOL;

    constructor(MockUniswapV3Pool v3Pool_) {
        V3_POOL = v3Pool_;
    }

    function lock() external {
        V3_POOL.spoofCallback(msg.sender, -int256(0.5 ether), int256(0.58 ether), "");
    }
}

/// @notice Configurable Curve CryptoSwap `wstETH/rETH` mock supporting honest swaps, short
///         transfers with inflated return `dy`, partial input pulls, and reentrancy probes.
contract MockCurveCryptoSwap is ICurveCryptoSwap {
    address public immutable COIN0;
    address public immutable COIN1;
    uint256 public rateWad;

    uint256 public lastI;
    uint256 public lastJ;
    uint256 public lastDx;
    uint256 public lastMinDy;
    uint256 public exchangeCallCount;

    // Adversarial knobs.
    bool public revertCoins;
    uint256 public shortTransferDeltaWei;
    uint256 public forceTransferWei;
    bool public useForceTransfer;
    uint256 public partialPullBps; // 0 => full pull; 1..9999 => pull fraction of dx
    address public reenterTarget;
    bytes public reenterCalldata;
    bool public propagateReenterRevert;
    bool public lastReenterSucceeded;
    bytes4 public lastReenterErrorSelector;

    constructor(address coin0_, address coin1_, uint256 rateWad_) {
        COIN0 = coin0_;
        COIN1 = coin1_;
        rateWad = rateWad_;
    }

    function coins(uint256 i) external view override returns (address) {
        require(!revertCoins, "COINS_REVERT");
        if (i == 0) return COIN0;
        if (i == 1) return COIN1;
        revert("BAD_COIN_IDX");
    }

    function setRateWad(uint256 rateWad_) external {
        rateWad = rateWad_;
    }

    function setRevertCoins(bool shouldRevert) external {
        revertCoins = shouldRevert;
    }

    function setShortTransferDeltaWei(uint256 deltaWei) external {
        shortTransferDeltaWei = deltaWei;
    }

    function setForceTransfer(bool enabled, uint256 amountWei) external {
        useForceTransfer = enabled;
        forceTransferWei = amountWei;
    }

    function setPartialPullBps(uint256 bps) external {
        partialPullBps = bps;
    }

    function setReenterAttack(address target, bytes calldata data, bool propagateRevert) external {
        reenterTarget = target;
        reenterCalldata = data;
        propagateReenterRevert = propagateRevert;
    }

    function exchange(uint256 i, uint256 j, uint256 dx, uint256 minDy)
        external
        override
        returns (uint256 dy)
    {
        require(i == 0 && j == 1, "CURVE_BAD_IDX");
        lastI = i;
        lastJ = j;
        lastDx = dx;
        lastMinDy = minDy;
        ++exchangeCallCount;

        uint256 pullAmount = partialPullBps > 0 ? (dx * partialPullBps) / 10_000 : dx;
        require(IERC20(COIN0).transferFrom(msg.sender, address(this), pullAmount), "PULL_FAIL");

        if (reenterTarget != address(0)) {
            (bool ok, bytes memory ret) = reenterTarget.call(reenterCalldata);
            lastReenterSucceeded = ok;
            lastReenterErrorSelector = ret.length >= 4 ? bytes4(ret) : bytes4(0);
            if (!ok && propagateReenterRevert) {
                assembly ("memory-safe") {
                    revert(add(ret, 32), mload(ret))
                }
            }
        }

        dy = (dx * rateWad) / 1e18;
        require(dy >= minDy, "CURVE_SLIPPAGE");

        uint256 actualTransfer = dy;
        if (useForceTransfer) {
            actualTransfer = forceTransferWei;
        } else if (shortTransferDeltaWei > 0) {
            actualTransfer = dy > shortTransferDeltaWei ? dy - shortTransferDeltaWei : 0;
        }
        if (actualTransfer > 0) {
            require(IERC20(COIN1).transfer(msg.sender, actualTransfer), "PUSH_FAIL");
        }
    }
}

/// @notice Non-standard USDT-like ERC-20 requiring allowance reset to 0 before non-zero updates.
contract MockUsdtStyleIntermediateToken is IERC20 {
    string public constant name = "USDT-Style Intermediate";
    string public constant symbol = "uWST";
    uint8 public constant decimals = 18;
    uint256 public totalSupply;
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;

    function mint(address to, uint256 amount) external {
        totalSupply += amount;
        balanceOf[to] += amount;
    }

    function approve(address spender, uint256 amount) external returns (bool) {
        if (amount != 0 && allowance[msg.sender][spender] != 0) return false;
        allowance[msg.sender][spender] = amount;
        return true;
    }

    function transfer(address to, uint256 amount) external returns (bool) {
        balanceOf[msg.sender] -= amount;
        balanceOf[to] += amount;
        return true;
    }

    function transferFrom(address from, address to, uint256 amount) external returns (bool) {
        uint256 allowed = allowance[from][msg.sender];
        require(allowed >= amount, "ALLOWANCE");
        allowance[from][msg.sender] = allowed - amount;
        balanceOf[from] -= amount;
        balanceOf[to] += amount;
        return true;
    }
}

contract OasisAtomicRethBurnExecutorTest is Test {
    // Verified mainnet constants.
    bytes32 private constant _EKUBO_ETH_RETH_CONFIG =
        0x00000000000000000000000000000000000000000020c49ba5e353f7800003e8;
    bytes32 private constant _EKUBO_ETH_WSTETH_CONFIG =
        0x0000000000000000000000000000000000000000000346dc5d63886680000064;
    uint96 private constant _EKUBO_SQRT_RATIO_LIMIT = 0x00000000400065a8177fae27;
    uint24 private constant _UNIV4_FEE = 20_500;
    int24 private constant _UNIV4_TICK_SPACING = 205;
    uint24 private constant _UNIV4_TWOHOP_FEE = 100;
    int24 private constant _UNIV4_TWOHOP_TICK_SPACING = 1;
    // Low deterministic non-zero address strictly `< address(reth)` for real UniV4 PoolManager.
    address private constant _MOCK_WSTETH_ADDR =
        address(0x00000000000000000000000000000000007f39C5);

    // Rocket Pool burn rate (1.178 ETH/rETH) vs discounted DEX price (1.160 ETH/rETH ~155 bps).
    uint256 private constant _RETH_BURN_RATE_WAD = 1.178 ether;
    uint256 private constant _DEX_PRICE_WAD = 1.16 ether;
    // Two-hop pricing: 1 wstETH = 1.22 ETH on Ekubo, UniV4 wstETH/rETH ~= 1.051724 rETH/wstETH
    // => ~1.160 ETH per rETH (~155 bps discount vs 1.178 ETH/rETH Rocket Pool burn rate).
    uint256 private constant _WSTETH_ETH_PRICE_WAD = 1.22 ether;
    // Curve wstETH -> rETH rate matching ~1.160 ETH/rETH (~155 bps discount vs 1.178 ETH/rETH).
    uint256 private constant _CURVE_WSTETH_RETH_RATE_WAD = 1.051724137931034482 ether;
    bytes4 private constant _SEL_CURVE_TWO_HOP_PACKED = 0xbb890557;
    uint256 private constant _DEFAULT_BRIBE_WEI = 0.0001 ether;

    address private owner = makeAddr("owner");
    address private operator = makeAddr("operator");
    address private guardian = makeAddr("guardian");
    address private treasury = makeAddr("treasury");
    address private revenueSink = makeAddr("revenueSink");
    address private attacker = makeAddr("attacker");
    address private coinbase = makeAddr("coinbase");

    MockAtomicRocketTokenRETH private reth;
    MockWstETH private wsteth;
    MockAtomicRocketMinipool private mp1;
    MockAtomicRocketMinipool private mp2;
    MockAtomicRocketMinipool private mp3;
    MockEkuboCore private ekuboCore;
    PoolManager private v4Manager;
    TestV4LiquidityHelper private v4LiqHelper;
    PoolKey private v4PoolKey;
    PoolKey private v4TwoHopPoolKey;
    MockWETH9 private weth;
    MockUniswapV3Pool private v3Pool;
    MockCurveCryptoSwap private curvePool;
    OasisAtomicRethBurnExecutor private executor;

    function setUp() public {
        vm.coinbase(coinbase);

        reth = new MockAtomicRocketTokenRETH(_RETH_BURN_RATE_WAD);
        MockWstETH wstethImpl = new MockWstETH();
        vm.etch(_MOCK_WSTETH_ADDR, address(wstethImpl).code);
        wsteth = MockWstETH(_MOCK_WSTETH_ADDR);
        assertTrue(address(wsteth) < address(reth));
        mp1 = new MockAtomicRocketMinipool(payable(address(reth)));
        mp2 = new MockAtomicRocketMinipool(payable(address(reth)));
        mp3 = new MockAtomicRocketMinipool(payable(address(reth)));

        ekuboCore = new MockEkuboCore(reth, _DEX_PRICE_WAD);
        ekuboCore.setTwoHopToken(address(wsteth), _WSTETH_ETH_PRICE_WAD);
        v4Manager = new PoolManager(owner);
        v4LiqHelper = new TestV4LiquidityHelper(v4Manager, reth);
        weth = new MockWETH9();
        v3Pool = new MockUniswapV3Pool(address(reth), address(weth), _DEX_PRICE_WAD);
        curvePool =
            new MockCurveCryptoSwap(address(wsteth), address(reth), _CURVE_WSTETH_RETH_RATE_WAD);

        executor = new OasisAtomicRethBurnExecutor(
            address(reth),
            address(ekuboCore),
            address(v4Manager),
            owner,
            guardian,
            treasury,
            revenueSink
        );

        v4TwoHopPoolKey = PoolKey({
            currency0: Currency.wrap(address(wsteth)),
            currency1: Currency.wrap(address(reth)),
            fee: _UNIV4_TWOHOP_FEE,
            tickSpacing: _UNIV4_TWOHOP_TICK_SPACING,
            hooks: IHooks(address(0))
        });

        vm.startPrank(owner);
        executor.setOperator(operator, true);
        executor.setApprovedMinipool(address(mp1), true);
        executor.setApprovedMinipool(address(mp2), true);
        executor.setApprovedMinipool(address(mp3), true);
        executor.setApprovedUniV3Pool(address(v3Pool), address(weth));
        executor.setApprovedEkuboTwoHopPool(address(wsteth), _EKUBO_ETH_WSTETH_CONFIG, true);
        executor.setApprovedUniV4Pool(v4TwoHopPoolKey, true);
        executor.setApprovedCurvePool(address(curvePool), address(wsteth), 0, 1);
        vm.stopPrank();

        // Seed Rocket Pool collateral, minipools, Ekubo liquidity, UniV3 liquidity, and real UniV4.
        // CRITICAL: `executor` starts with ZERO ETH (0 wei), ZERO rETH (0 wei), ZERO wstETH!
        vm.deal(address(reth), 100 ether);
        vm.deal(address(mp1), 5 ether);
        vm.deal(address(mp2), 5 ether);
        vm.deal(address(mp3), 5 ether);
        mp1.setRewardBalance(0.01 ether);
        mp2.setRewardBalance(0.01 ether);
        mp3.setRewardBalance(0.01 ether);

        reth.mint(address(ekuboCore), 100 ether);
        wsteth.mint(address(ekuboCore), 200 ether);
        reth.mint(address(v3Pool), 100 ether);
        reth.mint(address(curvePool), 200 ether);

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
        reth.mint(address(v4LiqHelper), 400 ether);
        wsteth.mint(address(v4LiqHelper), 400 ether);
        v4LiqHelper.addLiquidity(
            v4PoolKey,
            ModifyLiquidityParams({
                tickLower: -2050,
                tickUpper: 2050,
                liquidityDelta: int256(500 ether),
                salt: bytes32(0)
            })
        );

        // Initialize real Uniswap v4 wstETH/rETH pool (fee=100, tickSpacing=1) at ~1.051724
        // rETH/wstETH (`sqrt(1.0517241379) * 2^96 ~= 81_251_299_587_635_446_393_474_000_000`,
        // tick ~504) with deep liquidity over [0, 1000].
        uint160 twoHopInitSqrtPriceX96 = 81_251_299_587_635_446_393_474_000_000;
        v4Manager.initialize(v4TwoHopPoolKey, twoHopInitSqrtPriceX96);
        v4LiqHelper.addLiquidity(
            v4TwoHopPoolKey,
            ModifyLiquidityParams({
                tickLower: 0, tickUpper: 1000, liquidityDelta: int256(5_000 ether), salt: bytes32(0)
            })
        );

        assertEq(address(executor).balance, 0);
        assertEq(reth.balanceOf(address(executor)), 0);
        assertEq(wsteth.balanceOf(address(executor)), 0);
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

    function _splitParams(
        int128 ekuboSwapAmount,
        int256 uniV4AmountSpecified,
        uint256 bribeWei,
        address[] memory minipools
    ) private view returns (OasisAtomicRethBurnExecutor.EkuboUniV4SplitParams memory) {
        return OasisAtomicRethBurnExecutor.EkuboUniV4SplitParams({
            deadline: uint64(vm.getBlockTimestamp() + 60),
            ekuboPoolConfig: _EKUBO_ETH_RETH_CONFIG,
            ekuboSqrtRatioLimit: _EKUBO_SQRT_RATIO_LIMIT,
            ekuboSwapAmount: ekuboSwapAmount,
            ekuboSkipAhead: 0,
            uniV4PoolKey: v4PoolKey,
            uniV4AmountSpecified: uniV4AmountSpecified,
            uniV4SqrtPriceLimitX96: TickMath.MIN_SQRT_PRICE + 1,
            minTotalRethOut: 1,
            bribeWei: bribeWei,
            minNetEthAfterBribe: 1,
            minipools: minipools
        });
    }

    function _triSplitParams(
        int128 ekuboSwapAmount,
        int256 uniV4AmountSpecified,
        uint128 uniV3RethOut,
        uint256 maxUniV3WethIn,
        uint256 bribeWei,
        address[] memory minipools
    ) private view returns (OasisAtomicRethBurnExecutor.TriSplitParams memory) {
        return OasisAtomicRethBurnExecutor.TriSplitParams({
            deadline: uint64(vm.getBlockTimestamp() + 60),
            ekuboPoolConfig: _EKUBO_ETH_RETH_CONFIG,
            ekuboSqrtRatioLimit: _EKUBO_SQRT_RATIO_LIMIT,
            ekuboSwapAmount: ekuboSwapAmount,
            ekuboSkipAhead: 0,
            uniV4PoolKey: v4PoolKey,
            uniV4AmountSpecified: uniV4AmountSpecified,
            uniV4SqrtPriceLimitX96: TickMath.MIN_SQRT_PRICE + 1,
            uniV3Pool: address(v3Pool),
            uniV3RethOut: uniV3RethOut,
            uniV3SqrtPriceLimitX96: TickMath.MAX_SQRT_PRICE - 1,
            maxUniV3WethIn: maxUniV3WethIn,
            minTotalRethOut: 1,
            bribeWei: bribeWei,
            minNetEthAfterBribe: 1,
            minipools: minipools
        });
    }

    function _uniV4UniV3SplitParams(
        int256 uniV4AmountSpecified,
        uint128 uniV3RethOut,
        uint256 maxUniV3WethIn,
        uint256 bribeWei,
        address[] memory minipools
    ) private view returns (OasisAtomicRethBurnExecutor.UniV4UniV3SplitParams memory) {
        return OasisAtomicRethBurnExecutor.UniV4UniV3SplitParams({
            deadline: uint64(vm.getBlockTimestamp() + 60),
            uniV4PoolKey: v4PoolKey,
            uniV4AmountSpecified: uniV4AmountSpecified,
            uniV4SqrtPriceLimitX96: TickMath.MIN_SQRT_PRICE + 1,
            uniV3Pool: address(v3Pool),
            uniV3RethOut: uniV3RethOut,
            uniV3SqrtPriceLimitX96: TickMath.MAX_SQRT_PRICE - 1,
            maxUniV3WethIn: maxUniV3WethIn,
            minTotalRethOut: 1,
            bribeWei: bribeWei,
            minNetEthAfterBribe: 1,
            minipools: minipools
        });
    }

    function _assertSingleBurnUniV4UniV3Logs(
        Vm.Log[] memory logs,
        uint256 expectedRethBurned,
        uint256 expectedEthOwed,
        uint256 expectedEthRedeemed
    ) private view returns (uint256 uniV3WethOwed) {
        bytes32 tokensBurnedTopic = keccak256("TokensBurned(address,uint256,uint256,uint256)");
        bytes32 uniV4SwapTopic =
            keccak256("Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24)");
        bytes32 uniV3SwapTopic =
            keccak256("Swap(address,address,int256,int256,uint160,uint128,int24)");
        TriLogSummary memory s;

        for (uint256 i = 0; i < logs.length; i++) {
            Vm.Log memory entry = logs[i];
            if (
                entry.emitter == address(reth) && entry.topics.length == 2
                    && entry.topics[0] == tokensBurnedTopic
                    && address(uint160(uint256(entry.topics[1]))) == address(executor)
            ) {
                ++s.burnCount;
                (s.burnedReth, s.burnedEth,) = abi.decode(entry.data, (uint256, uint256, uint256));
            } else if (entry.emitter == address(ekuboCore)) {
                ++s.ekuboCount;
            } else if (
                entry.emitter == address(v4Manager) && entry.topics.length == 3
                    && entry.topics[0] == uniV4SwapTopic
                    && address(uint160(uint256(entry.topics[2]))) == address(executor)
            ) {
                ++s.uniV4Count;
                (int128 a0, int128 a1,,,,) =
                    abi.decode(entry.data, (int128, int128, uint160, uint128, int24, uint24));
                assertLt(a0, 0);
                assertGt(a1, 0);
                s.uniV4EthOwed = uint256(-int256(a0));
                s.uniV4RethOut = uint256(int256(a1));
            } else if (
                entry.emitter == address(v3Pool) && entry.topics.length == 3
                    && entry.topics[0] == uniV3SwapTopic
                    && address(uint160(uint256(entry.topics[1]))) == address(executor)
                    && address(uint160(uint256(entry.topics[2]))) == address(executor)
            ) {
                ++s.uniV3Count;
                (int256 a0, int256 a1,,,) =
                    abi.decode(entry.data, (int256, int256, uint160, uint128, int24));
                assertLt(a0, 0);
                assertGt(a1, 0);
                s.uniV3RethOut = uint256(-a0);
                s.uniV3WethOwed = uint256(a1);
            }
        }

        assertEq(s.burnCount, 1, "expected exactly ONE TokensBurned event");
        assertEq(s.ekuboCount, 0, "expected ZERO Ekubo events in UniV4+UniV3 split");
        assertEq(s.uniV4Count, 1, "expected exactly ONE UniV4 Swap event");
        assertEq(s.uniV3Count, 1, "expected exactly ONE UniV3 Swap event");
        assertEq(s.burnedReth, s.uniV4RethOut + s.uniV3RethOut);
        assertEq(s.burnedReth, expectedRethBurned);
        assertEq(s.uniV4EthOwed + s.uniV3WethOwed, expectedEthOwed);
        assertEq(s.burnedEth, expectedEthRedeemed);
        uniV3WethOwed = s.uniV3WethOwed;
    }

    struct TriLogSummary {
        uint256 burnCount;
        uint256 ekuboCount;
        uint256 uniV4Count;
        uint256 uniV3Count;
        uint256 ekuboEthOwed;
        uint256 ekuboRethOut;
        uint256 uniV4EthOwed;
        uint256 uniV4RethOut;
        uint256 uniV3WethOwed;
        uint256 uniV3RethOut;
        uint256 burnedReth;
        uint256 burnedEth;
    }

    function _assertSingleBurnTriSplitLogs(
        Vm.Log[] memory logs,
        uint256 expectedRethBurned,
        uint256 expectedEthOwed,
        uint256 expectedEthRedeemed
    ) private view returns (uint256 uniV3WethOwed) {
        bytes32 tokensBurnedTopic = keccak256("TokensBurned(address,uint256,uint256,uint256)");
        bytes32 uniV4SwapTopic =
            keccak256("Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24)");
        bytes32 uniV3SwapTopic =
            keccak256("Swap(address,address,int256,int256,uint160,uint128,int24)");
        TriLogSummary memory s;

        for (uint256 i = 0; i < logs.length; i++) {
            Vm.Log memory entry = logs[i];
            if (
                entry.emitter == address(reth) && entry.topics.length == 2
                    && entry.topics[0] == tokensBurnedTopic
                    && address(uint160(uint256(entry.topics[1]))) == address(executor)
            ) {
                ++s.burnCount;
                (s.burnedReth, s.burnedEth,) = abi.decode(entry.data, (uint256, uint256, uint256));
            } else if (
                entry.emitter == address(ekuboCore) && entry.topics.length == 0
                    && entry.data.length >= 84
            ) {
                ++s.ekuboCount;
                bytes memory d = entry.data;
                int128 d0;
                int128 d1;
                assembly ("memory-safe") {
                    d0 := sar(128, mload(add(d, 84)))
                    d1 := sar(128, mload(add(d, 100)))
                }
                assertGt(d0, 0);
                assertLt(d1, 0);
                s.ekuboEthOwed = uint256(int256(d0));
                s.ekuboRethOut = uint256(-int256(d1));
            } else if (
                entry.emitter == address(v4Manager) && entry.topics.length == 3
                    && entry.topics[0] == uniV4SwapTopic
                    && address(uint160(uint256(entry.topics[2]))) == address(executor)
            ) {
                ++s.uniV4Count;
                (int128 a0, int128 a1,,,,) =
                    abi.decode(entry.data, (int128, int128, uint160, uint128, int24, uint24));
                assertLt(a0, 0);
                assertGt(a1, 0);
                s.uniV4EthOwed = uint256(-int256(a0));
                s.uniV4RethOut = uint256(int256(a1));
            } else if (
                entry.emitter == address(v3Pool) && entry.topics.length == 3
                    && entry.topics[0] == uniV3SwapTopic
                    && address(uint160(uint256(entry.topics[1]))) == address(executor)
                    && address(uint160(uint256(entry.topics[2]))) == address(executor)
            ) {
                ++s.uniV3Count;
                (int256 a0, int256 a1,,,) =
                    abi.decode(entry.data, (int256, int256, uint160, uint128, int24));
                assertLt(a0, 0);
                assertGt(a1, 0);
                s.uniV3RethOut = uint256(-a0);
                s.uniV3WethOwed = uint256(a1);
            }
        }

        assertEq(s.burnCount, 1, "expected exactly ONE TokensBurned event");
        assertEq(s.ekuboCount, 1, "expected exactly ONE Ekubo log0 swap event");
        assertEq(s.uniV4Count, 1, "expected exactly ONE UniV4 Swap event");
        assertEq(s.uniV3Count, 1, "expected exactly ONE UniV3 Swap event");
        assertEq(s.burnedReth, s.ekuboRethOut + s.uniV4RethOut + s.uniV3RethOut);
        assertEq(s.burnedReth, expectedRethBurned);
        assertEq(s.ekuboEthOwed + s.uniV4EthOwed + s.uniV3WethOwed, expectedEthOwed);
        assertEq(s.burnedEth, expectedEthRedeemed);
        uniV3WethOwed = s.uniV3WethOwed;
    }

    struct SplitLogSummary {
        uint256 burnCount;
        uint256 ekuboCount;
        uint256 uniV4Count;
        uint256 ekuboEthOwed;
        uint256 ekuboRethOut;
        uint256 uniV4EthOwed;
        uint256 uniV4RethOut;
        uint256 burnedReth;
        uint256 burnedEth;
    }

    function _assertSingleBurnSplitLogs(
        Vm.Log[] memory logs,
        uint256 expectedRethBurned,
        uint256 expectedEthOwed,
        uint256 expectedEthRedeemed
    ) private view {
        bytes32 tokensBurnedTopic = keccak256("TokensBurned(address,uint256,uint256,uint256)");
        bytes32 uniV4SwapTopic =
            keccak256("Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24)");
        SplitLogSummary memory s;

        for (uint256 i = 0; i < logs.length; i++) {
            Vm.Log memory entry = logs[i];
            if (
                entry.emitter == address(reth) && entry.topics.length == 2
                    && entry.topics[0] == tokensBurnedTopic
                    && address(uint160(uint256(entry.topics[1]))) == address(executor)
            ) {
                ++s.burnCount;
                (s.burnedReth, s.burnedEth,) = abi.decode(entry.data, (uint256, uint256, uint256));
            } else if (
                entry.emitter == address(ekuboCore) && entry.topics.length == 0
                    && entry.data.length >= 84
            ) {
                ++s.ekuboCount;
                bytes memory d = entry.data;
                int128 d0;
                int128 d1;
                assembly ("memory-safe") {
                    d0 := sar(128, mload(add(d, 84)))
                    d1 := sar(128, mload(add(d, 100)))
                }
                assertGt(d0, 0);
                assertLt(d1, 0);
                s.ekuboEthOwed = uint256(int256(d0));
                s.ekuboRethOut = uint256(-int256(d1));
            } else if (
                entry.emitter == address(v4Manager) && entry.topics.length == 3
                    && entry.topics[0] == uniV4SwapTopic
                    && address(uint160(uint256(entry.topics[2]))) == address(executor)
            ) {
                ++s.uniV4Count;
                (int128 a0, int128 a1,,,,) =
                    abi.decode(entry.data, (int128, int128, uint160, uint128, int24, uint24));
                assertLt(a0, 0);
                assertGt(a1, 0);
                s.uniV4EthOwed = uint256(-int256(a0));
                s.uniV4RethOut = uint256(int256(a1));
            }
        }

        assertEq(s.burnCount, 1, "expected exactly ONE TokensBurned event");
        assertEq(s.ekuboCount, 1, "expected exactly ONE Ekubo log0 swap event");
        assertEq(s.uniV4Count, 1, "expected exactly ONE UniV4 Swap event");
        assertEq(s.burnedReth, s.ekuboRethOut + s.uniV4RethOut);
        assertEq(s.burnedReth, expectedRethBurned);
        assertEq(s.ekuboEthOwed + s.uniV4EthOwed, expectedEthOwed);
        assertEq(s.burnedEth, expectedEthRedeemed);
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
        assertFalse(executor.allowCanonicalMinipoolCodehash());
        assertEq(executor.maxBribeWei(), 0.05 ether);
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

    function test_executeAtomicBurnEkuboUniV4Split_realPoolManager_zeroInventory_singleBurn()
        public
    {
        uint256 snap = vm.snapshotState();

        // Exact-in Ekubo (1.0 ETH) + exact-in UniV4 (-1.5 ETH) across 0d / 1d / 3d minipools.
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
            OasisAtomicRethBurnExecutor.EkuboUniV4SplitParams memory params =
                _splitParams(int128(1 ether), -int256(1.5 ether), _DEFAULT_BRIBE_WEI, mps);

            vm.recordLogs();
            vm.prank(operator);
            uint256 g0 = gasleft();
            (uint256 rethBurned, uint256 ethOwed, uint256 ethRedeemed, uint256 netEthProfit) =
                executor.executeAtomicBurnEkuboUniV4Split(params);
            uint256 gasUsed = g0 - gasleft();
            Vm.Log[] memory logs = vm.getRecordedLogs();

            assertEq(ethOwed, 2.5 ether);
            assertGt(rethBurned, 0);
            assertEq(ethRedeemed, reth.getEthValue(rethBurned));
            assertEq(netEthProfit, ethRedeemed - ethOwed - _DEFAULT_BRIBE_WEI);
            assertGt(netEthProfit, 0);
            assertEq(address(executor).balance, netEthProfit);
            assertEq(reth.balanceOf(address(executor)), 0);
            assertEq(coinbase.balance - cbBefore, _DEFAULT_BRIBE_WEI);
            _assertSingleBurnSplitLogs(logs, rethBurned, ethOwed, ethRedeemed);

            console2.log(
                string.concat(
                    "Split Ekubo+UniV4 ",
                    vm.toString(d),
                    "d callGas=",
                    vm.toString(gasUsed),
                    " netEthProfit=",
                    vm.toString(netEthProfit)
                )
            );
        }

        // Exact-out Ekubo (-0.4 rETH) + exact-out UniV4 (+0.6 rETH) = exact 1.0 rETH single burn.
        vm.revertToState(snap);
        address[] memory none = new address[](0);
        uint256 cbBefore2 = coinbase.balance;
        vm.recordLogs();
        vm.prank(operator);
        (uint256 burned2, uint256 owed2, uint256 redeemed2, uint256 profit2) = executor.executeAtomicBurnEkuboUniV4Split(
            _splitParams(-int128(0.4 ether), int256(0.6 ether), _DEFAULT_BRIBE_WEI, none)
        );
        Vm.Log[] memory logs2 = vm.getRecordedLogs();

        assertEq(burned2, 1 ether);
        assertEq(redeemed2, reth.getEthValue(1 ether));
        assertEq(profit2, redeemed2 - owed2 - _DEFAULT_BRIBE_WEI);
        assertGt(profit2, 0);
        assertEq(address(executor).balance, profit2);
        assertEq(reth.balanceOf(address(executor)), 0);
        assertEq(coinbase.balance - cbBefore2, _DEFAULT_BRIBE_WEI);
        _assertSingleBurnSplitLogs(logs2, burned2, owed2, redeemed2);
    }

    function test_executeAtomicBurnEkuboUniV4Split_survivesStaleErc20Sync() public {
        // Pre-tx stale ERC-20 sync on canonical PoolManager.
        v4Manager.sync(Currency.wrap(address(reth)));

        address[] memory none = new address[](0);
        vm.prank(operator);
        (uint256 burned1,,, uint256 profit1) = executor.executeAtomicBurnEkuboUniV4Split(
            _splitParams(int128(0.5 ether), -int256(0.5 ether), 0, none)
        );
        assertGt(burned1, 0);
        assertGt(profit1, 0);

        // Minipool withdrawal callback calling `PoolManager.sync(rETH)` mid-tx during split.
        SyncGriefingMinipoolMock griefMp = new SyncGriefingMinipoolMock(v4Manager, address(reth));
        vm.prank(owner);
        executor.setApprovedMinipool(address(griefMp), true);
        address[] memory griefArr = new address[](1);
        griefArr[0] = address(griefMp);

        vm.prank(operator);
        (uint256 burned2,,, uint256 profit2) = executor.executeAtomicBurnEkuboUniV4Split(
            _splitParams(int128(0.5 ether), -int256(0.5 ether), 0, griefArr)
        );
        assertGt(burned2, 0);
        assertGt(profit2, 0);
        assertEq(reth.balanceOf(address(executor)), 0);
    }

    function test_executeAtomicBurnEkuboUniV4Split_consecutiveMixedCallsNoTransientLeakage()
        public
    {
        address[] memory none = new address[](0);
        uint256 totalProfit;
        vm.startPrank(operator);

        {
            (,,, uint256 p1) = executor.executeAtomicBurnEkubo(_ekuboParams(0.4 ether, 0, none));
            totalProfit += p1;
        }
        {
            (uint256 r2, uint256 o2, uint256 e2, uint256 p2) = executor.executeAtomicBurnEkuboUniV4Split(
                _splitParams(int128(0.5 ether), -int256(0.5 ether), _DEFAULT_BRIBE_WEI, none)
            );
            assertEq(o2, 1 ether);
            assertEq(e2, reth.getEthValue(r2));
            assertEq(p2, e2 - o2 - _DEFAULT_BRIBE_WEI);
            totalProfit += p2;
        }
        {
            (,,, uint256 p3) =
                executor.executeAtomicBurnUniV4(_uniV4Params(-int256(0.4 ether), 0, none));
            totalProfit += p3;
        }
        {
            (uint256 r4, uint256 o4, uint256 e4, uint256 p4) = executor.executeAtomicBurnEkuboUniV4Split(
                _splitParams(-int128(0.2 ether), int256(0.3 ether), 0, none)
            );
            assertEq(r4, 0.5 ether);
            assertEq(e4, reth.getEthValue(r4));
            assertEq(p4, e4 - o4);
            totalProfit += p4;
        }

        vm.stopPrank();
        assertEq(address(executor).balance, totalProfit);
        assertEq(reth.balanceOf(address(executor)), 0);
    }

    function test_executeAtomicBurnEkuboUniV4Split_validationAndEconomicGuards() public {
        address[] memory none = new address[](0);
        OasisAtomicRethBurnExecutor.EkuboUniV4SplitParams memory params =
            _splitParams(int128(0.5 ether), -int256(0.5 ether), _DEFAULT_BRIBE_WEI, none);

        // Unauthorized caller.
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnauthorizedOperator.selector, attacker
            )
        );
        vm.prank(attacker);
        executor.executeAtomicBurnEkuboUniV4Split(params);

        // Paused executor.
        vm.prank(guardian);
        executor.setPaused(true);
        vm.expectRevert(OasisAtomicRethBurnExecutor.ExecutorPaused.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboUniV4Split(params);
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
        executor.executeAtomicBurnEkuboUniV4Split(params);
        params.deadline = uint64(block.timestamp + 60);

        // Bribe exceeds cap.
        params.bribeWei = 0.05 ether + 1;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.BribeExceedsCap.selector, 0.05 ether + 1, 0.05 ether
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnEkuboUniV4Split(params);
        params.bribeWei = _DEFAULT_BRIBE_WEI;

        // Disallowed Ekubo extension & invalid Ekubo params.
        params.ekuboPoolConfig = bytes32(0);
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidPoolConfig.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboUniV4Split(params);

        address badExt = address(0x1234567890AbcdEF1234567890aBcdef12345678);
        params.ekuboPoolConfig = bytes32(uint256(uint160(badExt)) << 96) | _EKUBO_ETH_RETH_CONFIG;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.DisallowedEkuboExtension.selector, badExt
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnEkuboUniV4Split(params);
        params.ekuboPoolConfig = _EKUBO_ETH_RETH_CONFIG;

        params.ekuboSqrtRatioLimit = 0;
        vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroSqrtRatioLimit.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboUniV4Split(params);
        params.ekuboSqrtRatioLimit = _EKUBO_SQRT_RATIO_LIMIT;

        params.ekuboSwapAmount = 0;
        vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAmount.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboUniV4Split(params);

        params.ekuboSwapAmount = type(int128).min;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidSwapAmount.selector, type(int128).min
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnEkuboUniV4Split(params);
        params.ekuboSwapAmount = int128(0.5 ether);

        // Non-zero UniV4 hook & invalid UniV4 params.
        params.uniV4PoolKey.hooks = IHooks(address(0x1111));
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboUniV4Split(params);
        params.uniV4PoolKey.hooks = IHooks(address(0));

        params.uniV4PoolKey.currency0 = Currency.wrap(address(0x2222));
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboUniV4Split(params);
        params.uniV4PoolKey.currency0 = Currency.wrap(address(0));

        params.uniV4PoolKey.currency1 = Currency.wrap(address(0x3333));
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboUniV4Split(params);
        params.uniV4PoolKey.currency1 = Currency.wrap(address(reth));

        params.uniV4PoolKey.tickSpacing = 0;
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboUniV4Split(params);
        params.uniV4PoolKey.tickSpacing = _UNIV4_TICK_SPACING;

        params.uniV4PoolKey.fee = 1_000_001;
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboUniV4Split(params);
        params.uniV4PoolKey.fee = _UNIV4_FEE;

        params.uniV4AmountSpecified = 0;
        vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAmount.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboUniV4Split(params);

        params.uniV4AmountSpecified = type(int256).min;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidUniV4AmountSpecified.selector, type(int256).min
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnEkuboUniV4Split(params);
        params.uniV4AmountSpecified = -int256(0.5 ether);

        params.uniV4SqrtPriceLimitX96 = TickMath.MIN_SQRT_PRICE;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidSqrtPriceLimit.selector, TickMath.MIN_SQRT_PRICE
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnEkuboUniV4Split(params);
        params.uniV4SqrtPriceLimitX96 = TickMath.MIN_SQRT_PRICE + 1;

        // Exact quote via snapshot for precise custom-error revert assertions.
        OasisAtomicRethBurnExecutor.EkuboUniV4SplitParams memory zeroBribeProbe =
            _splitParams(int128(0.5 ether), -int256(0.5 ether), 0, none);
        SplitQuote memory q = _probeSplitQuote(zeroBribeProbe);

        // `minTotalRethOut` shortfall reverts `InsufficientRethOut` with 0 bribe paid.
        uint256 cbBeforeRevert = coinbase.balance;
        params.minTotalRethOut = 10 ether;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InsufficientRethOut.selector, q.rethOut, 10 ether
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnEkuboUniV4Split(params);
        assertEq(coinbase.balance, cbBeforeRevert);
        params.minTotalRethOut = 1;

        // `InsufficientNetEthAfterBribe` when net profit floor exceeds achievable gain.
        params.minNetEthAfterBribe = 1 ether;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InsufficientNetEthAfterBribe.selector,
                q.grossProfit,
                _DEFAULT_BRIBE_WEI,
                1 ether
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnEkuboUniV4Split(params);
        params.minNetEthAfterBribe = 1;

        // Principal protection: unprofitable split reverts even with pre-existing ETH balance.
        vm.deal(address(executor), 5 ether);
        ekuboCore.setRethPriceWad(_RETH_BURN_RATE_WAD + 0.5 ether);
        vm.expectRevert();
        vm.prank(operator);
        executor.executeAtomicBurnEkuboUniV4Split(params);
        ekuboCore.setRethPriceWad(_DEX_PRICE_WAD);

        // Reverting coinbase reverts `BribeTransferFailed`.
        RevertingAtomicCoinbaseMock badCoinbase = new RevertingAtomicCoinbaseMock();
        vm.coinbase(address(badCoinbase));
        vm.expectRevert(OasisAtomicRethBurnExecutor.BribeTransferFailed.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboUniV4Split(params);
        vm.coinbase(coinbase);
    }

    function test_splitSettlement_ekuboPaymentFailedRollsBackBothLegs() public {
        // Reject only the native repayment after the inner v4 unlock has settled.
        vm.mockCallRevert(address(ekuboCore), 1 ether, "", "");
        _assertSplitSettlementRollback(
            abi.encodeWithSelector(OasisAtomicRethBurnExecutor.EkuboPaymentFailed.selector)
        );
    }

    function test_splitSettlement_unexpectedSettlementAmountRollsBackBothLegs() public {
        uint256 reported = 1.5 ether - 1 wei;
        vm.mockCall(
            address(v4Manager),
            1.5 ether,
            abi.encodeCall(IPoolManager.settle, ()),
            abi.encode(reported)
        );
        _assertSplitSettlementRollback(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnexpectedSettlementAmount.selector, reported, 1.5 ether
            )
        );
    }

    function _assertSplitSettlementRollback(bytes memory expectedError) private {
        address[] memory minipools = new address[](1);
        minipools[0] = address(mp1);
        OasisAtomicRethBurnExecutor.EkuboUniV4SplitParams memory params =
            _splitParams(1 ether, -1.5 ether, _DEFAULT_BRIBE_WEI, minipools);
        vm.deal(address(executor), 5 ether);
        uint256 supplyBefore = reth.totalSupply();
        uint256 coinbaseBefore = coinbase.balance;
        uint256 managerEthBefore = address(v4Manager).balance;
        uint256 managerRethBefore = reth.balanceOf(address(v4Manager));
        (uint160 priceBefore,,,) = StateLibrary.getSlot0(v4Manager, v4PoolKey.toId());

        vm.expectRevert(expectedError);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboUniV4Split(params);
        vm.clearMockedCalls();

        // A late settlement failure must unwind the reward distribution, swaps and burn.
        assertEq(address(executor).balance, 5 ether);
        assertEq(reth.balanceOf(address(executor)), 0);
        assertEq(coinbase.balance, coinbaseBefore);
        assertEq(address(mp1).balance, 5 ether);
        assertEq(mp1.rewardBalance(), 0.01 ether);
        assertEq(address(reth).balance, 100 ether);
        assertEq(reth.totalSupply(), supplyBefore);
        assertEq(address(ekuboCore).balance, 0);
        assertEq(reth.balanceOf(address(ekuboCore)), 100 ether);
        assertEq(ekuboCore.lockCallCount(), 0);
        assertEq(address(v4Manager).balance, managerEthBefore);
        assertEq(reth.balanceOf(address(v4Manager)), managerRethBefore);
        (uint160 priceAfter,,,) = StateLibrary.getSlot0(v4Manager, v4PoolKey.toId());
        assertEq(priceAfter, priceBefore);
        assertFalse(TransientStateLibrary.isUnlocked(v4Manager));
        assertEq(TransientStateLibrary.getNonzeroDeltaCount(v4Manager), 0);

        // Reuse the same contracts in this transaction to expose any stale callback or lock.
        vm.prank(operator);
        (, uint256 owed,, uint256 profit) = executor.executeAtomicBurnEkuboUniV4Split(params);
        assertEq(owed, 2.5 ether);
        assertEq(address(ekuboCore).balance, 1 ether);
        assertEq(address(v4Manager).balance, managerEthBefore + 1.5 ether);
        assertEq(address(executor).balance, 5 ether + profit);
        assertEq(coinbase.balance, coinbaseBefore + _DEFAULT_BRIBE_WEI);
    }

    function test_executeAtomicBurnEkuboUniV4Split_adversarialCallbacksAndOutOfOrderSpoofing()
        public
    {
        address[] memory none = new address[](0);
        OasisAtomicRethBurnExecutor.EkuboUniV4SplitParams memory params =
            _splitParams(int128(0.5 ether), -int256(0.5 ether), 0, none);

        // 1. Outer `EKUBO_CORE.lock()` skips `locked_6416899205` -> `CallbackNotInvoked`.
        ekuboCore.setAdversarialFlags(true, false, false, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.CallbackNotInvoked.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboUniV4Split(params);

        // 2. Outer `EKUBO_CORE.lock()` calls `locked_6416899205` twice -> `UnexpectedCallback`.
        ekuboCore.setAdversarialFlags(false, true, false, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallback.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboUniV4Split(params);
        ekuboCore.setAdversarialFlags(false, false, false, false);

        // 3. Out-of-order spoofing A: `unlockCallback` called while `_CB_SPLIT_EKUBO` is armed.
        AdversarialPoolManagerMock badMgr = new AdversarialPoolManagerMock();
        SpoofUnlockDuringEkuboLockMock spoofEkubo = new SpoofUnlockDuringEkuboLockMock(badMgr);
        OasisAtomicRethBurnExecutor execSpoof1 = new OasisAtomicRethBurnExecutor(
            address(reth),
            address(spoofEkubo),
            address(badMgr),
            owner,
            guardian,
            treasury,
            revenueSink
        );
        vm.prank(owner);
        execSpoof1.setOperator(operator, true);

        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallback.selector);
        vm.prank(operator);
        execSpoof1.executeAtomicBurnEkuboUniV4Split(params);

        // 4. Out-of-order spoofing B: `locked_6416899205` re-entered while `_CB_SPLIT_UNIV4` armed.
        OasisAtomicRethBurnExecutor execSpoof2 = new OasisAtomicRethBurnExecutor(
            address(reth),
            address(ekuboCore),
            address(badMgr),
            owner,
            guardian,
            treasury,
            revenueSink
        );
        vm.prank(owner);
        execSpoof2.setOperator(operator, true);

        badMgr.setFlags(true, false, false, false);
        badMgr.setReenterEkubo(ekuboCore);
        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallback.selector);
        vm.prank(operator);
        execSpoof2.executeAtomicBurnEkuboUniV4Split(params);

        // 5. Inner `UNIV4_POOL_MANAGER.unlock("")` skips `unlockCallback` -> `CallbackNotInvoked`.
        badMgr.setFlags(true, false, false, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.CallbackNotInvoked.selector);
        vm.prank(operator);
        execSpoof2.executeAtomicBurnEkuboUniV4Split(params);

        // 6. Inner `UNIV4_POOL_MANAGER.unlock("")` returns non-empty bytes -> `UnexpectedCallbackData`.
        badMgr.setFlags(true, false, false, true);
        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallbackData.selector);
        vm.prank(operator);
        execSpoof2.executeAtomicBurnEkuboUniV4Split(params);

        // 7. Inner `UNIV4_POOL_MANAGER.unlock("")` sends non-empty data -> `UnexpectedCallbackData`.
        badMgr.setFlags(false, false, true, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallbackData.selector);
        vm.prank(operator);
        execSpoof2.executeAtomicBurnEkuboUniV4Split(params);

        // 8. Reentrant minipool blocked during split execution.
        ReentrantAtomicMinipoolMock evilMp =
            new ReentrantAtomicMinipoolMock(executor, _EKUBO_ETH_RETH_CONFIG);
        vm.prank(owner);
        executor.setApprovedMinipool(address(evilMp), true);
        address[] memory evilArr = new address[](1);
        evilArr[0] = address(evilMp);
        vm.expectRevert(OasisAtomicRethBurnExecutor.ReentrantCall.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboUniV4Split(
            _splitParams(int128(0.5 ether), -int256(0.5 ether), 0, evilArr)
        );
    }

    struct SplitQuote {
        uint256 rethOut;
        uint256 ethOwed;
        uint256 ethRedeemed;
        uint256 grossProfit;
    }

    function _probeSplitQuote(OasisAtomicRethBurnExecutor.EkuboUniV4SplitParams memory params)
        private
        returns (SplitQuote memory q)
    {
        uint256 snap = vm.snapshotState();
        vm.prank(operator);
        (q.rethOut, q.ethOwed, q.ethRedeemed, q.grossProfit) =
            executor.executeAtomicBurnEkuboUniV4Split(params);
        vm.revertToState(snap);
    }

    function testFuzz_splitEkuboUniV4ProfitConservationAndPrincipalProtection(
        uint96 rawEkuboIn,
        uint96 rawUniV4In,
        uint64 rawPreBalance,
        uint48 rawBribe
    ) public {
        uint256 ekuboIn = bound(uint256(rawEkuboIn), 0.01 ether, 5 ether);
        uint256 uniV4In = bound(uint256(rawUniV4In), 0.01 ether, 5 ether);

        // Bounded to [0.01 ether, 5 ether] << type(int128).max.
        // forge-lint: disable-next-line(unsafe-typecast)
        OasisAtomicRethBurnExecutor.EkuboUniV4SplitParams memory params =
            _splitParams(int128(int256(ekuboIn)), -int256(uniV4In), 0, new address[](0));

        SplitQuote memory q = _probeSplitQuote(params);
        assertEq(q.ethOwed, ekuboIn + uniV4In);

        uint256 bribeWei =
            bound(uint256(rawBribe), 0, q.grossProfit < 0.05 ether ? q.grossProfit : 0.05 ether);
        params.minTotalRethOut = q.rethOut;
        params.bribeWei = bribeWei;
        params.minNetEthAfterBribe = q.grossProfit - bribeWei;

        if (rawPreBalance > 0) {
            vm.deal(address(executor), uint256(rawPreBalance));
        }
        uint256 cbBefore = coinbase.balance;

        vm.recordLogs();
        vm.prank(operator);
        (uint256 rethBurned, uint256 ethOwed, uint256 ethRedeemed, uint256 netEthProfit) =
            executor.executeAtomicBurnEkuboUniV4Split(params);

        assertEq(rethBurned, q.rethOut);
        assertEq(ethOwed, q.ethOwed);
        assertEq(ethRedeemed, q.ethRedeemed);
        assertEq(netEthProfit, q.grossProfit - bribeWei);
        assertEq(address(executor).balance, uint256(rawPreBalance) + netEthProfit);
        assertEq(reth.balanceOf(address(executor)), 0);
        assertEq(coinbase.balance - cbBefore, bribeWei);
        _assertSingleBurnSplitLogs(vm.getRecordedLogs(), rethBurned, ethOwed, ethRedeemed);
    }

    function test_setApprovedUniV3Pool_allowlistValidationAndRevoke() public {
        MockUniswapV3Pool altPool =
            new MockUniswapV3Pool(address(reth), address(weth), _DEX_PRICE_WAD);
        MockUniswapV3Pool badToken0 =
            new MockUniswapV3Pool(address(weth), address(weth), _DEX_PRICE_WAD);
        MockUniswapV3Pool badToken1 =
            new MockUniswapV3Pool(address(reth), address(0xBEEF), _DEX_PRICE_WAD);

        // Non-owner cannot approve or revoke.
        vm.expectRevert(
            abi.encodeWithSelector(Ownable.OwnableUnauthorizedAccount.selector, attacker)
        );
        vm.prank(attacker);
        executor.setApprovedUniV3Pool(address(altPool), address(weth));

        // Zero pool reverts ZeroAddress.
        vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAddress.selector);
        vm.prank(owner);
        executor.setApprovedUniV3Pool(address(0), address(weth));

        // Revoking an unapproved pool reverts NoStateChange.
        vm.expectRevert(OasisAtomicRethBurnExecutor.NoStateChange.selector);
        vm.prank(owner);
        executor.setApprovedUniV3Pool(address(altPool), address(0));

        // Re-approving with identical WETH reverts NoStateChange.
        vm.expectRevert(OasisAtomicRethBurnExecutor.NoStateChange.selector);
        vm.prank(owner);
        executor.setApprovedUniV3Pool(address(v3Pool), address(weth));

        // Pool with wrong token0 reverts InvalidUniV3PoolTokens.
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidUniV3PoolTokens.selector, address(badToken0)
            )
        );
        vm.prank(owner);
        executor.setApprovedUniV3Pool(address(badToken0), address(weth));

        // Pool with wrong token1 reverts InvalidUniV3PoolTokens.
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidUniV3PoolTokens.selector, address(badToken1)
            )
        );
        vm.prank(owner);
        executor.setApprovedUniV3Pool(address(badToken1), address(weth));

        // Approving valid pool stores WETH and emits ApprovedUniV3PoolSet.
        vm.expectEmit(true, true, true, true, address(executor));
        emit OasisAtomicRethBurnExecutor.ApprovedUniV3PoolSet(
            address(altPool), address(weth), owner
        );
        vm.prank(owner);
        executor.setApprovedUniV3Pool(address(altPool), address(weth));
        assertEq(executor.approvedUniV3Pools(address(altPool)), address(weth));

        // Revoking clears mapping and blocks execution.
        vm.expectEmit(true, true, true, true, address(executor));
        emit OasisAtomicRethBurnExecutor.ApprovedUniV3PoolSet(address(v3Pool), address(0), owner);
        vm.prank(owner);
        executor.setApprovedUniV3Pool(address(v3Pool), address(0));
        assertEq(executor.approvedUniV3Pools(address(v3Pool)), address(0));

        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnapprovedUniV3Pool.selector, address(v3Pool)
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnTriSplit(
            _triSplitParams(
                int128(0.5 ether),
                -int256(0.5 ether),
                uint128(0.5 ether),
                1 ether,
                0,
                new address[](0)
            )
        );
    }

    function test_executeAtomicBurnTriSplit_realPoolManager_zeroInventory_singleBurn() public {
        uint256 snap = vm.snapshotState();

        // 0d / 1d / 3d minipools starting from 0 wei ETH, 0 wei rETH, 0 wei WETH.
        for (uint256 d = 0; d <= 3; d++) {
            if (d == 2) continue;
            vm.revertToState(snap);
            assertEq(address(executor).balance, 0);
            assertEq(reth.balanceOf(address(executor)), 0);
            assertEq(weth.balanceOf(address(executor)), 0);

            address[] memory mps = new address[](d);
            if (d >= 1) mps[0] = address(mp1);
            if (d >= 2) mps[1] = address(mp2);
            if (d >= 3) mps[2] = address(mp3);

            uint256 cbBefore = coinbase.balance;
            uint256 v3WethBefore = weth.balanceOf(address(v3Pool));
            OasisAtomicRethBurnExecutor.TriSplitParams memory params = _triSplitParams(
                int128(1 ether),
                -int256(1.5 ether),
                uint128(2 ether),
                3 ether,
                _DEFAULT_BRIBE_WEI,
                mps
            );

            vm.recordLogs();
            vm.prank(operator);
            uint256 g0 = gasleft();
            (uint256 rethBurned, uint256 ethOwed, uint256 ethRedeemed, uint256 netEthProfit) =
                executor.executeAtomicBurnTriSplit(params);
            uint256 gasUsed = g0 - gasleft();
            Vm.Log[] memory logs = vm.getRecordedLogs();

            uint256 uniV3WethOwed =
                _assertSingleBurnTriSplitLogs(logs, rethBurned, ethOwed, ethRedeemed);
            assertEq(weth.balanceOf(address(v3Pool)) - v3WethBefore, uniV3WethOwed);
            assertEq(weth.balanceOf(address(executor)), 0);
            assertEq(reth.balanceOf(address(executor)), 0);
            assertEq(ethOwed, 2.5 ether + uniV3WethOwed);
            assertEq(ethRedeemed, reth.getEthValue(rethBurned));
            assertEq(netEthProfit, ethRedeemed - ethOwed - _DEFAULT_BRIBE_WEI);
            assertGt(netEthProfit, 0);
            assertEq(address(executor).balance, netEthProfit);
            assertEq(coinbase.balance - cbBefore, _DEFAULT_BRIBE_WEI);

            console2.log(
                string.concat(
                    "TriSplit Ekubo+UniV4+UniV3 ",
                    vm.toString(d),
                    "d callGas=",
                    vm.toString(gasUsed),
                    " netEthProfit=",
                    vm.toString(netEthProfit)
                )
            );
        }

        // Exact-out across ALL THREE venues: 0.3 + 0.4 + 0.5 = exact 1.2 rETH single burn.
        {
            vm.revertToState(snap);
            address[] memory none = new address[](0);
            uint256 cbBefore2 = coinbase.balance;
            vm.recordLogs();
            vm.prank(operator);
            (uint256 burned2, uint256 owed2, uint256 redeemed2, uint256 profit2) = executor.executeAtomicBurnTriSplit(
                _triSplitParams(
                    -int128(0.3 ether),
                    int256(0.4 ether),
                    uint128(0.5 ether),
                    1 ether,
                    _DEFAULT_BRIBE_WEI,
                    none
                )
            );
            assertEq(burned2, 1.2 ether);
            assertEq(redeemed2, reth.getEthValue(1.2 ether));
            assertEq(profit2, redeemed2 - owed2 - _DEFAULT_BRIBE_WEI);
            assertGt(profit2, 0);
            assertEq(address(executor).balance, profit2);
            assertEq(reth.balanceOf(address(executor)), 0);
            assertEq(weth.balanceOf(address(executor)), 0);
            assertEq(coinbase.balance - cbBefore2, _DEFAULT_BRIBE_WEI);
            _assertSingleBurnTriSplitLogs(vm.getRecordedLogs(), burned2, owed2, redeemed2);
        }

        // 30 rETH mega-burn from 0 wei start (5 Ekubo + 5 UniV4 + 20 UniV3).
        {
            vm.revertToState(snap);
            vm.deal(address(reth), 100 ether);
            vm.recordLogs();
            vm.prank(operator);
            (uint256 burned3, uint256 owed3, uint256 redeemed3, uint256 profit3) = executor.executeAtomicBurnTriSplit(
                _triSplitParams(
                    -int128(5 ether),
                    int256(5 ether),
                    uint128(20 ether),
                    25 ether,
                    _DEFAULT_BRIBE_WEI,
                    new address[](0)
                )
            );
            assertEq(burned3, 30 ether);
            assertGt(profit3, 0);
            assertEq(address(executor).balance, profit3);
            assertEq(reth.balanceOf(address(executor)), 0);
            assertEq(weth.balanceOf(address(executor)), 0);
            _assertSingleBurnTriSplitLogs(vm.getRecordedLogs(), burned3, owed3, redeemed3);
        }
    }

    function test_executeAtomicBurnTriSplit_survivesStaleErc20SyncAndConsecutiveCalls() public {
        address[] memory none = new address[](0);
        v4Manager.sync(Currency.wrap(address(reth)));

        uint256 totalProfit;
        vm.startPrank(operator);
        {
            (,,, uint256 p1) = executor.executeAtomicBurnEkubo(_ekuboParams(0.4 ether, 0, none));
            totalProfit += p1;
        }
        {
            (uint256 r2, uint256 o2, uint256 e2, uint256 p2) = executor.executeAtomicBurnTriSplit(
                _triSplitParams(
                    int128(0.4 ether),
                    -int256(0.4 ether),
                    uint128(0.5 ether),
                    1 ether,
                    _DEFAULT_BRIBE_WEI,
                    none
                )
            );
            assertEq(e2, reth.getEthValue(r2));
            assertEq(p2, e2 - o2 - _DEFAULT_BRIBE_WEI);
            totalProfit += p2;
        }
        {
            (,,, uint256 p3) =
                executor.executeAtomicBurnUniV4(_uniV4Params(-int256(0.4 ether), 0, none));
            totalProfit += p3;
        }
        {
            (,,, uint256 p4) = executor.executeAtomicBurnEkuboUniV4Split(
                _splitParams(int128(0.3 ether), -int256(0.3 ether), 0, none)
            );
            totalProfit += p4;
        }
        {
            (uint256 r5, uint256 o5, uint256 e5, uint256 p5) = executor.executeAtomicBurnTriSplit(
                _triSplitParams(
                    -int128(0.2 ether), int256(0.3 ether), uint128(0.5 ether), 1 ether, 0, none
                )
            );
            assertEq(r5, 1 ether);
            assertEq(e5, reth.getEthValue(r5));
            assertEq(p5, e5 - o5);
            totalProfit += p5;
        }
        vm.stopPrank();

        assertEq(address(executor).balance, totalProfit);
        assertEq(reth.balanceOf(address(executor)), 0);
        assertEq(weth.balanceOf(address(executor)), 0);
    }

    struct TriQuote {
        uint256 rethOut;
        uint256 ethOwed;
        uint256 ethRedeemed;
        uint256 grossProfit;
    }

    function _probeTriQuote(OasisAtomicRethBurnExecutor.TriSplitParams memory params)
        private
        returns (TriQuote memory q)
    {
        uint256 snap = vm.snapshotState();
        vm.prank(operator);
        (q.rethOut, q.ethOwed, q.ethRedeemed, q.grossProfit) =
            executor.executeAtomicBurnTriSplit(params);
        vm.revertToState(snap);
    }

    function test_executeAtomicBurnTriSplit_validationAndEconomicGuards() public {
        address[] memory none = new address[](0);
        OasisAtomicRethBurnExecutor.TriSplitParams memory params = _triSplitParams(
            int128(0.5 ether),
            -int256(0.5 ether),
            uint128(1 ether),
            2 ether,
            _DEFAULT_BRIBE_WEI,
            none
        );

        // Unauthorized caller.
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnauthorizedOperator.selector, attacker
            )
        );
        vm.prank(attacker);
        executor.executeAtomicBurnTriSplit(params);

        // Unapproved UniV3 pool.
        params.uniV3Pool = attacker;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnapprovedUniV3Pool.selector, attacker
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnTriSplit(params);
        params.uniV3Pool = address(v3Pool);

        // Zero uniV3RethOut.
        params.uniV3RethOut = 0;
        vm.expectRevert(
            abi.encodeWithSelector(OasisAtomicRethBurnExecutor.InvalidUniV3Amount.selector, 0)
        );
        vm.prank(operator);
        executor.executeAtomicBurnTriSplit(params);
        params.uniV3RethOut = uint128(1 ether);

        // Zero and >uint128.max maxUniV3WethIn.
        params.maxUniV3WethIn = 0;
        vm.expectRevert(
            abi.encodeWithSelector(OasisAtomicRethBurnExecutor.InvalidUniV3Amount.selector, 0)
        );
        vm.prank(operator);
        executor.executeAtomicBurnTriSplit(params);

        uint256 tooLargeMax = uint256(type(uint128).max) + 1;
        params.maxUniV3WethIn = tooLargeMax;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidUniV3Amount.selector, tooLargeMax
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnTriSplit(params);
        params.maxUniV3WethIn = 2 ether;

        // Invalid UniV3 sqrtPriceLimitX96 (at MIN / MAX boundaries).
        params.uniV3SqrtPriceLimitX96 = TickMath.MIN_SQRT_PRICE;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidSqrtPriceLimit.selector, TickMath.MIN_SQRT_PRICE
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnTriSplit(params);

        params.uniV3SqrtPriceLimitX96 = TickMath.MAX_SQRT_PRICE;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidSqrtPriceLimit.selector, TickMath.MAX_SQRT_PRICE
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnTriSplit(params);
        params.uniV3SqrtPriceLimitX96 = TickMath.MAX_SQRT_PRICE - 1;

        // UniV3 WETH owed exceeds maxUniV3WethIn -> UniV3WethExceedsMax.
        params.maxUniV3WethIn = 1.15 ether;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UniV3WethExceedsMax.selector, _DEX_PRICE_WAD, 1.15 ether
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnTriSplit(params);
        params.maxUniV3WethIn = 2 ether;

        // Exact quote via snapshot for precise custom-error revert assertions.
        OasisAtomicRethBurnExecutor.TriSplitParams memory zeroBribeProbe = _triSplitParams(
            int128(0.5 ether), -int256(0.5 ether), uint128(1 ether), 2 ether, 0, none
        );
        TriQuote memory q = _probeTriQuote(zeroBribeProbe);

        // minTotalRethOut shortfall -> InsufficientRethOut (0 bribe paid).
        uint256 cbBeforeRevert = coinbase.balance;
        params.minTotalRethOut = 10 ether;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InsufficientRethOut.selector, q.rethOut, 10 ether
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnTriSplit(params);
        assertEq(coinbase.balance, cbBeforeRevert);
        params.minTotalRethOut = 1;

        // minNetEthAfterBribe shortfall -> InsufficientNetEthAfterBribe.
        params.minNetEthAfterBribe = 1 ether;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InsufficientNetEthAfterBribe.selector,
                q.grossProfit,
                _DEFAULT_BRIBE_WEI,
                1 ether
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnTriSplit(params);
        params.minNetEthAfterBribe = 1;

        // InsufficientBurnProceeds (unprofitable UniV3 price, even with pre-existing ETH balance).
        vm.deal(address(executor), 5 ether);
        v3Pool.setRethPriceWad(_RETH_BURN_RATE_WAD + 0.5 ether);
        params.maxUniV3WethIn = 3 ether;
        vm.expectPartialRevert(OasisAtomicRethBurnExecutor.InsufficientBurnProceeds.selector);
        vm.prank(operator);
        executor.executeAtomicBurnTriSplit(params);
        v3Pool.setRethPriceWad(_DEX_PRICE_WAD);
        params.maxUniV3WethIn = 2 ether;
    }

    function test_executeAtomicBurnTriSplit_adversarialCallbacksAndReentrancyBlocked() public {
        address[] memory none = new address[](0);
        OasisAtomicRethBurnExecutor.TriSplitParams memory params = _triSplitParams(
            int128(0.5 ether), -int256(0.5 ether), uint128(0.5 ether), 1 ether, 0, none
        );

        // 1. Direct call to uniswapV3SwapCallback when idle -> UnexpectedCallback.
        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallback.selector);
        vm.prank(attacker);
        executor.uniswapV3SwapCallback(-int256(0.5 ether), int256(0.58 ether), "");

        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallback.selector);
        vm.prank(address(v3Pool));
        executor.uniswapV3SwapCallback(-int256(0.5 ether), int256(0.58 ether), "");

        // 2. Unauthorized caller invoking uniswapV3SwapCallback while _CB_TRI_UNIV3 is armed.
        MockUniswapV3Pool spoofPool =
            new MockUniswapV3Pool(address(reth), address(weth), _DEX_PRICE_WAD);
        v3Pool.setSpoofOtherCaller(address(spoofPool));
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnauthorizedCallbackCaller.selector, address(spoofPool)
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnTriSplit(params);
        v3Pool.setAdversarialFlags(false, false, false, 0, false);

        // 3. UniV3 skips callback -> CallbackNotInvoked.
        v3Pool.setAdversarialFlags(true, false, false, 0, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.CallbackNotInvoked.selector);
        vm.prank(operator);
        executor.executeAtomicBurnTriSplit(params);

        // 4. UniV3 double-callback -> UnexpectedCallback.
        v3Pool.setAdversarialFlags(false, true, false, 0, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallback.selector);
        vm.prank(operator);
        executor.executeAtomicBurnTriSplit(params);

        // 5. UniV3 non-empty callback data -> UnexpectedCallbackData.
        v3Pool.setAdversarialFlags(false, false, true, 0, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallbackData.selector);
        vm.prank(operator);
        executor.executeAtomicBurnTriSplit(params);

        // 6. UniV3 partial fill -> UnexpectedUniV3Deltas.
        v3Pool.setAdversarialFlags(false, false, false, 0.4 ether, false);
        vm.expectPartialRevert(OasisAtomicRethBurnExecutor.UnexpectedUniV3Deltas.selector);
        vm.prank(operator);
        executor.executeAtomicBurnTriSplit(params);

        // 7. UniV3 tampered return amount0 -> UnexpectedUniV3Deltas.
        v3Pool.setAdversarialFlags(false, false, false, 0, true);
        vm.expectPartialRevert(OasisAtomicRethBurnExecutor.UnexpectedUniV3Deltas.selector);
        vm.prank(operator);
        executor.executeAtomicBurnTriSplit(params);
        v3Pool.setAdversarialFlags(false, false, false, 0, false);

        // 8. Reentrancy from UniV3 callback -> ReentrantCall.
        v3Pool.setReenterExecutor(true);
        vm.expectRevert(OasisAtomicRethBurnExecutor.ReentrantCall.selector);
        vm.prank(operator);
        executor.executeAtomicBurnTriSplit(params);
        v3Pool.setReenterExecutor(false);

        // 9. Out-of-order spoofing: uniswapV3SwapCallback called while _CB_TRI_EKUBO is armed.
        SpoofUniV3CallbackDuringEkuboLockMock spoofEkubo =
            new SpoofUniV3CallbackDuringEkuboLockMock(v3Pool);
        OasisAtomicRethBurnExecutor execSpoof = new OasisAtomicRethBurnExecutor(
            address(reth),
            address(spoofEkubo),
            address(v4Manager),
            owner,
            guardian,
            treasury,
            revenueSink
        );
        vm.startPrank(owner);
        execSpoof.setOperator(operator, true);
        execSpoof.setApprovedUniV3Pool(address(v3Pool), address(weth));
        vm.stopPrank();

        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallback.selector);
        vm.prank(operator);
        execSpoof.executeAtomicBurnTriSplit(params);
    }

    function testFuzz_triSplitProfitConservationAndPrincipalProtection(
        uint96 rawEkuboIn,
        uint96 rawUniV4In,
        uint96 rawUniV3RethOut,
        uint64 rawPreBalance,
        uint48 rawBribe
    ) public {
        uint256 ekuboIn = bound(uint256(rawEkuboIn), 0.01 ether, 3 ether);
        uint256 uniV4In = bound(uint256(rawUniV4In), 0.01 ether, 3 ether);
        uint256 uniV3Out = bound(uint256(rawUniV3RethOut), 0.01 ether, 5 ether);

        // Bounded well within int128 / uint128.
        // forge-lint: disable-start(unsafe-typecast)
        OasisAtomicRethBurnExecutor.TriSplitParams memory params = _triSplitParams(
            int128(int256(ekuboIn)),
            -int256(uniV4In),
            uint128(uniV3Out),
            10 ether,
            0,
            new address[](0)
        );
        // forge-lint: disable-end(unsafe-typecast)

        TriQuote memory q = _probeTriQuote(params);
        uint256 bribeWei =
            bound(uint256(rawBribe), 0, q.grossProfit < 0.05 ether ? q.grossProfit : 0.05 ether);
        params.minTotalRethOut = q.rethOut;
        params.bribeWei = bribeWei;
        params.minNetEthAfterBribe = q.grossProfit - bribeWei;

        if (rawPreBalance > 0) {
            vm.deal(address(executor), uint256(rawPreBalance));
        }
        uint256 cbBefore = coinbase.balance;

        vm.recordLogs();
        vm.prank(operator);
        (uint256 rethBurned, uint256 ethOwed, uint256 ethRedeemed, uint256 netEthProfit) =
            executor.executeAtomicBurnTriSplit(params);

        assertEq(rethBurned, q.rethOut);
        assertEq(ethOwed, q.ethOwed);
        assertEq(ethRedeemed, q.ethRedeemed);
        assertEq(netEthProfit, q.grossProfit - bribeWei);
        assertEq(address(executor).balance, uint256(rawPreBalance) + netEthProfit);
        assertEq(reth.balanceOf(address(executor)), 0);
        assertEq(weth.balanceOf(address(executor)), 0);
        assertEq(coinbase.balance - cbBefore, bribeWei);
        _assertSingleBurnTriSplitLogs(vm.getRecordedLogs(), rethBurned, ethOwed, ethRedeemed);
    }

    function _probeUniV4UniV3Quote(OasisAtomicRethBurnExecutor.UniV4UniV3SplitParams memory params)
        private
        returns (TriQuote memory q)
    {
        uint256 snap = vm.snapshotState();
        vm.prank(operator);
        (q.rethOut, q.ethOwed, q.ethRedeemed, q.grossProfit) =
            executor.executeAtomicBurnUniV4UniV3Split(params);
        vm.revertToState(snap);
    }

    function test_executeAtomicBurnUniV4UniV3Split_realPoolManager_zeroInventory_singleBurn()
        public
    {
        uint256 snap = vm.snapshotState();

        // 0d / 1d / 3d minipools starting from 0 wei ETH, 0 wei rETH, 0 wei WETH.
        for (uint256 d = 0; d <= 3; d++) {
            if (d == 2) continue;
            vm.revertToState(snap);
            assertEq(address(executor).balance, 0);
            assertEq(reth.balanceOf(address(executor)), 0);
            assertEq(weth.balanceOf(address(executor)), 0);

            address[] memory mps = new address[](d);
            if (d >= 1) mps[0] = address(mp1);
            if (d >= 2) mps[1] = address(mp2);
            if (d >= 3) mps[2] = address(mp3);

            uint256 cbBefore = coinbase.balance;
            uint256 v3WethBefore = weth.balanceOf(address(v3Pool));
            OasisAtomicRethBurnExecutor.UniV4UniV3SplitParams memory params = _uniV4UniV3SplitParams(
                -int256(1.5 ether), uint128(2 ether), 3 ether, _DEFAULT_BRIBE_WEI, mps
            );

            vm.recordLogs();
            vm.prank(operator);
            uint256 g0 = gasleft();
            (uint256 rethBurned, uint256 ethOwed, uint256 ethRedeemed, uint256 netEthProfit) =
                executor.executeAtomicBurnUniV4UniV3Split(params);
            uint256 gasUsed = g0 - gasleft();
            Vm.Log[] memory logs = vm.getRecordedLogs();

            uint256 uniV3WethOwed =
                _assertSingleBurnUniV4UniV3Logs(logs, rethBurned, ethOwed, ethRedeemed);
            assertEq(ekuboCore.lockCallCount(), 0);
            assertEq(weth.balanceOf(address(v3Pool)) - v3WethBefore, uniV3WethOwed);
            assertEq(weth.balanceOf(address(executor)), 0);
            assertEq(reth.balanceOf(address(executor)), 0);
            assertEq(ethOwed, 1.5 ether + uniV3WethOwed);
            assertEq(ethRedeemed, reth.getEthValue(rethBurned));
            assertEq(netEthProfit, ethRedeemed - ethOwed - _DEFAULT_BRIBE_WEI);
            assertGt(netEthProfit, 0);
            assertEq(address(executor).balance, netEthProfit);
            assertEq(coinbase.balance - cbBefore, _DEFAULT_BRIBE_WEI);

            console2.log(
                string.concat(
                    "Split UniV4+UniV3 ",
                    vm.toString(d),
                    "d callGas=",
                    vm.toString(gasUsed),
                    " netEthProfit=",
                    vm.toString(netEthProfit)
                )
            );
        }

        // Exact-out across BOTH venues: 0.4 + 0.6 = exact 1.0 rETH single burn, zero Ekubo touch.
        {
            vm.revertToState(snap);
            address[] memory none = new address[](0);
            uint256 cbBefore2 = coinbase.balance;
            vm.recordLogs();
            vm.prank(operator);
            (uint256 burned2, uint256 owed2, uint256 redeemed2, uint256 profit2) = executor.executeAtomicBurnUniV4UniV3Split(
                _uniV4UniV3SplitParams(
                    int256(0.4 ether), uint128(0.6 ether), 1 ether, _DEFAULT_BRIBE_WEI, none
                )
            );
            assertEq(ekuboCore.lockCallCount(), 0);
            assertEq(burned2, 1 ether);
            assertEq(redeemed2, reth.getEthValue(1 ether));
            assertEq(profit2, redeemed2 - owed2 - _DEFAULT_BRIBE_WEI);
            assertGt(profit2, 0);
            assertEq(address(executor).balance, profit2);
            assertEq(reth.balanceOf(address(executor)), 0);
            assertEq(weth.balanceOf(address(executor)), 0);
            assertEq(coinbase.balance - cbBefore2, _DEFAULT_BRIBE_WEI);
            _assertSingleBurnUniV4UniV3Logs(vm.getRecordedLogs(), burned2, owed2, redeemed2);
        }

        // 25 rETH mega-burn from 0 wei start (5 UniV4 + 20 UniV3).
        {
            vm.revertToState(snap);
            vm.deal(address(reth), 100 ether);
            vm.recordLogs();
            vm.prank(operator);
            (uint256 burned3, uint256 owed3, uint256 redeemed3, uint256 profit3) = executor.executeAtomicBurnUniV4UniV3Split(
                _uniV4UniV3SplitParams(
                    int256(5 ether),
                    uint128(20 ether),
                    25 ether,
                    _DEFAULT_BRIBE_WEI,
                    new address[](0)
                )
            );
            assertEq(ekuboCore.lockCallCount(), 0);
            assertEq(burned3, 25 ether);
            assertGt(profit3, 0);
            assertEq(address(executor).balance, profit3);
            assertEq(reth.balanceOf(address(executor)), 0);
            assertEq(weth.balanceOf(address(executor)), 0);
            _assertSingleBurnUniV4UniV3Logs(vm.getRecordedLogs(), burned3, owed3, redeemed3);
        }
    }

    function test_executeAtomicBurnUniV4UniV3Split_survivesStaleErc20SyncAndConsecutiveCalls()
        public
    {
        address[] memory none = new address[](0);
        // Stale ERC-20 sync before execution AND from a griefing minipool during execution.
        v4Manager.sync(Currency.wrap(address(reth)));
        SyncGriefingMinipoolMock griefMp = new SyncGriefingMinipoolMock(v4Manager, address(reth));
        vm.prank(owner);
        executor.setApprovedMinipool(address(griefMp), true);
        address[] memory griefList = new address[](1);
        griefList[0] = address(griefMp);

        uint256 totalProfit;
        vm.startPrank(operator);
        // 1. Run TriSplit first to populate `_TSLOT_SPLIT_EKUBO_LEG`.
        {
            (,,, uint256 p1) = executor.executeAtomicBurnTriSplit(
                _triSplitParams(
                    int128(0.4 ether), -int256(0.4 ether), uint128(0.5 ether), 1 ether, 0, none
                )
            );
            totalProfit += p1;
        }
        // 2. Immediately run UniV4+UniV3 split in the same tx — must ignore stale Ekubo leg!
        {
            vm.recordLogs();
            (uint256 r2, uint256 o2, uint256 e2, uint256 p2) = executor.executeAtomicBurnUniV4UniV3Split(
                _uniV4UniV3SplitParams(
                    int256(0.3 ether), uint128(0.5 ether), 1 ether, _DEFAULT_BRIBE_WEI, griefList
                )
            );
            assertEq(r2, 0.8 ether);
            assertEq(e2, reth.getEthValue(r2));
            assertEq(p2, e2 - o2 - _DEFAULT_BRIBE_WEI);
            _assertSingleBurnUniV4UniV3Logs(vm.getRecordedLogs(), r2, o2, e2);
            totalProfit += p2;
        }
        // 3. Mix EkuboUniV4Split -> UniV4UniV3Split -> TriSplit in same tx.
        {
            (,,, uint256 p3) = executor.executeAtomicBurnEkuboUniV4Split(
                _splitParams(int128(0.3 ether), -int256(0.3 ether), 0, none)
            );
            totalProfit += p3;
        }
        {
            (uint256 r4, uint256 o4, uint256 e4, uint256 p4) = executor.executeAtomicBurnUniV4UniV3Split(
                _uniV4UniV3SplitParams(-int256(0.3 ether), uint128(0.4 ether), 1 ether, 0, none)
            );
            assertEq(e4, reth.getEthValue(r4));
            assertEq(p4, e4 - o4);
            totalProfit += p4;
        }
        {
            (uint256 r5, uint256 o5, uint256 e5, uint256 p5) = executor.executeAtomicBurnTriSplit(
                _triSplitParams(
                    -int128(0.2 ether), int256(0.3 ether), uint128(0.5 ether), 1 ether, 0, none
                )
            );
            assertEq(r5, 1 ether);
            assertEq(e5, reth.getEthValue(r5));
            assertEq(p5, e5 - o5);
            totalProfit += p5;
        }
        vm.stopPrank();

        assertEq(address(executor).balance, totalProfit);
        assertEq(reth.balanceOf(address(executor)), 0);
        assertEq(weth.balanceOf(address(executor)), 0);
    }

    function test_executeAtomicBurnUniV4UniV3Split_validationAndEconomicGuards() public {
        address[] memory none = new address[](0);
        OasisAtomicRethBurnExecutor.UniV4UniV3SplitParams memory params = _uniV4UniV3SplitParams(
            -int256(0.5 ether), uint128(1 ether), 2 ether, _DEFAULT_BRIBE_WEI, none
        );

        // Unauthorized caller.
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnauthorizedOperator.selector, attacker
            )
        );
        vm.prank(attacker);
        executor.executeAtomicBurnUniV4UniV3Split(params);

        // Paused executor blocks execution.
        vm.prank(guardian);
        executor.setPaused(true);
        vm.expectRevert(OasisAtomicRethBurnExecutor.ExecutorPaused.selector);
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);
        vm.prank(owner);
        executor.setPaused(false);

        // Expired deadline.
        uint64 expired = uint64(vm.getBlockTimestamp() - 1);
        params.deadline = expired;
        vm.expectRevert(
            abi.encodeWithSelector(OasisAtomicRethBurnExecutor.DeadlinePassed.selector, expired)
        );
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);
        params.deadline = uint64(vm.getBlockTimestamp() + 60);

        // Bribe exceeds cap.
        uint256 cap = executor.maxBribeWei();
        params.bribeWei = cap + 1;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.BribeExceedsCap.selector, cap + 1, cap
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);
        params.bribeWei = _DEFAULT_BRIBE_WEI;

        // Minipool allowlist, zero address, and max count.
        address[] memory unapprovedMp = new address[](1);
        unapprovedMp[0] = attacker;
        params.minipools = unapprovedMp;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnapprovedMinipool.selector, attacker
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);

        address[] memory zeroMp = new address[](1);
        zeroMp[0] = address(0);
        params.minipools = zeroMp;
        vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAddress.selector);
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);

        address[] memory tooMany = new address[](9);
        params.minipools = tooMany;
        vm.expectRevert(
            abi.encodeWithSelector(OasisAtomicRethBurnExecutor.TooManyMinipools.selector, 9)
        );
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);
        params.minipools = none;

        // Invalid UniV4 PoolKey / amount / sqrtPriceLimit.
        params.uniV4PoolKey.hooks = IHooks(attacker);
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);
        params.uniV4PoolKey = v4PoolKey;

        params.uniV4AmountSpecified = 0;
        vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAmount.selector);
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);

        params.uniV4AmountSpecified = type(int256).min;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidUniV4AmountSpecified.selector, type(int256).min
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);
        params.uniV4AmountSpecified = -int256(0.5 ether);

        params.uniV4SqrtPriceLimitX96 = TickMath.MIN_SQRT_PRICE;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidSqrtPriceLimit.selector, TickMath.MIN_SQRT_PRICE
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);
        params.uniV4SqrtPriceLimitX96 = TickMath.MIN_SQRT_PRICE + 1;

        // Unapproved UniV3 pool.
        params.uniV3Pool = attacker;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnapprovedUniV3Pool.selector, attacker
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);
        params.uniV3Pool = address(v3Pool);

        // Zero uniV3RethOut.
        params.uniV3RethOut = 0;
        vm.expectRevert(
            abi.encodeWithSelector(OasisAtomicRethBurnExecutor.InvalidUniV3Amount.selector, 0)
        );
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);
        params.uniV3RethOut = uint128(1 ether);

        // Zero and >uint128.max maxUniV3WethIn.
        params.maxUniV3WethIn = 0;
        vm.expectRevert(
            abi.encodeWithSelector(OasisAtomicRethBurnExecutor.InvalidUniV3Amount.selector, 0)
        );
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);

        uint256 tooLargeMax = uint256(type(uint128).max) + 1;
        params.maxUniV3WethIn = tooLargeMax;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidUniV3Amount.selector, tooLargeMax
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);
        params.maxUniV3WethIn = 2 ether;

        // Invalid UniV3 sqrtPriceLimitX96.
        params.uniV3SqrtPriceLimitX96 = TickMath.MAX_SQRT_PRICE;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidSqrtPriceLimit.selector, TickMath.MAX_SQRT_PRICE
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);
        params.uniV3SqrtPriceLimitX96 = TickMath.MAX_SQRT_PRICE - 1;

        // UniV3 WETH owed exceeds maxUniV3WethIn -> UniV3WethExceedsMax.
        params.maxUniV3WethIn = 1.15 ether;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UniV3WethExceedsMax.selector, _DEX_PRICE_WAD, 1.15 ether
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);
        params.maxUniV3WethIn = 2 ether;

        // Checked direct IWETH9.transfer returning false reverts WethTransferFailed on BOTH
        // UniV4+UniV3 split and TriSplit!
        vm.mockCall(
            address(weth),
            abi.encodeWithSelector(IERC20.transfer.selector, address(v3Pool), _DEX_PRICE_WAD),
            abi.encode(false)
        );
        vm.expectRevert(OasisAtomicRethBurnExecutor.WethTransferFailed.selector);
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);

        vm.expectRevert(OasisAtomicRethBurnExecutor.WethTransferFailed.selector);
        vm.prank(operator);
        executor.executeAtomicBurnTriSplit(
            _triSplitParams(
                int128(0.5 ether), -int256(0.5 ether), uint128(1 ether), 2 ether, 0, none
            )
        );
        vm.clearMockedCalls();

        // Exact quote via snapshot for precise custom-error revert assertions.
        OasisAtomicRethBurnExecutor.UniV4UniV3SplitParams memory zeroBribeProbe =
            _uniV4UniV3SplitParams(-int256(0.5 ether), uint128(1 ether), 2 ether, 0, none);
        TriQuote memory q = _probeUniV4UniV3Quote(zeroBribeProbe);

        // minTotalRethOut shortfall -> InsufficientRethOut (0 bribe paid).
        uint256 cbBeforeRevert = coinbase.balance;
        params.minTotalRethOut = 10 ether;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InsufficientRethOut.selector, q.rethOut, 10 ether
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);
        assertEq(coinbase.balance, cbBeforeRevert);
        params.minTotalRethOut = 1;

        // minNetEthAfterBribe shortfall -> InsufficientNetEthAfterBribe.
        params.minNetEthAfterBribe = 1 ether;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InsufficientNetEthAfterBribe.selector,
                q.grossProfit,
                _DEFAULT_BRIBE_WEI,
                1 ether
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);
        params.minNetEthAfterBribe = 1;

        // InsufficientBurnProceeds (unprofitable UniV3 price, even with pre-existing ETH balance).
        vm.deal(address(executor), 5 ether);
        v3Pool.setRethPriceWad(_RETH_BURN_RATE_WAD + 0.5 ether);
        params.maxUniV3WethIn = 3 ether;
        vm.expectPartialRevert(OasisAtomicRethBurnExecutor.InsufficientBurnProceeds.selector);
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);
        v3Pool.setRethPriceWad(_DEX_PRICE_WAD);
        params.maxUniV3WethIn = 2 ether;

        // Reverting coinbase reverts BribeTransferFailed.
        RevertingAtomicCoinbaseMock badCoinbase = new RevertingAtomicCoinbaseMock();
        vm.coinbase(address(badCoinbase));
        vm.expectRevert(OasisAtomicRethBurnExecutor.BribeTransferFailed.selector);
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);
        vm.coinbase(coinbase);
    }

    function test_uniV4UniV3SplitSettlement_unexpectedSettlementAmountRollsBackBothLegs() public {
        uint256 reported = 1.5 ether - 1 wei;
        vm.mockCall(
            address(v4Manager),
            1.5 ether,
            abi.encodeCall(IPoolManager.settle, ()),
            abi.encode(reported)
        );

        address[] memory minipools = new address[](1);
        minipools[0] = address(mp1);
        OasisAtomicRethBurnExecutor.UniV4UniV3SplitParams memory params = _uniV4UniV3SplitParams(
            -int256(1.5 ether), uint128(2 ether), 3 ether, _DEFAULT_BRIBE_WEI, minipools
        );
        vm.deal(address(executor), 5 ether);
        uint256 supplyBefore = reth.totalSupply();
        uint256 coinbaseBefore = coinbase.balance;
        uint256 managerEthBefore = address(v4Manager).balance;
        uint256 managerRethBefore = reth.balanceOf(address(v4Manager));
        uint256 v3PoolRethBefore = reth.balanceOf(address(v3Pool));
        uint256 v3PoolWethBefore = weth.balanceOf(address(v3Pool));
        (uint160 priceBefore,,,) = StateLibrary.getSlot0(v4Manager, v4PoolKey.toId());

        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnexpectedSettlementAmount.selector, reported, 1.5 ether
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);
        vm.clearMockedCalls();

        // Late UniV4 settlement failure must roll back minipool distribution, UniV3 swap, WETH
        // deposit/transfer, single rETH burn, and UniV4 swap completely.
        assertEq(address(executor).balance, 5 ether);
        assertEq(reth.balanceOf(address(executor)), 0);
        assertEq(weth.balanceOf(address(executor)), 0);
        assertEq(coinbase.balance, coinbaseBefore);
        assertEq(address(mp1).balance, 5 ether);
        assertEq(mp1.rewardBalance(), 0.01 ether);
        assertEq(address(reth).balance, 100 ether);
        assertEq(reth.totalSupply(), supplyBefore);
        assertEq(reth.balanceOf(address(v3Pool)), v3PoolRethBefore);
        assertEq(weth.balanceOf(address(v3Pool)), v3PoolWethBefore);
        assertEq(address(v4Manager).balance, managerEthBefore);
        assertEq(reth.balanceOf(address(v4Manager)), managerRethBefore);
        (uint160 priceAfter,,,) = StateLibrary.getSlot0(v4Manager, v4PoolKey.toId());
        assertEq(priceAfter, priceBefore);
        assertFalse(TransientStateLibrary.isUnlocked(v4Manager));
        assertEq(TransientStateLibrary.getNonzeroDeltaCount(v4Manager), 0);

        // Reuse the same contracts in this transaction to expose any stale callback or lock.
        vm.prank(operator);
        (, uint256 owed,, uint256 profit) = executor.executeAtomicBurnUniV4UniV3Split(params);
        assertEq(owed, 1.5 ether + 2.32 ether);
        assertEq(address(v4Manager).balance, managerEthBefore + 1.5 ether);
        assertEq(weth.balanceOf(address(v3Pool)), v3PoolWethBefore + 2.32 ether);
        assertEq(address(executor).balance, 5 ether + profit);
        assertEq(coinbase.balance, coinbaseBefore + _DEFAULT_BRIBE_WEI);
    }

    function test_executeAtomicBurnUniV4UniV3Split_adversarialCallbacksAndReentrancyBlocked()
        public
    {
        address[] memory none = new address[](0);
        OasisAtomicRethBurnExecutor.UniV4UniV3SplitParams memory params =
            _uniV4UniV3SplitParams(-int256(0.5 ether), uint128(0.5 ether), 1 ether, 0, none);

        // 1. Direct call to uniswapV3SwapCallback when idle -> UnexpectedCallback.
        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallback.selector);
        vm.prank(attacker);
        executor.uniswapV3SwapCallback(-int256(0.5 ether), int256(0.58 ether), "");

        // 2. Unauthorized caller invoking uniswapV3SwapCallback while _CB_V4V3_UNIV3 is armed.
        MockUniswapV3Pool spoofPool =
            new MockUniswapV3Pool(address(reth), address(weth), _DEX_PRICE_WAD);
        v3Pool.setSpoofOtherCaller(address(spoofPool));
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnauthorizedCallbackCaller.selector, address(spoofPool)
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);
        v3Pool.setAdversarialFlags(false, false, false, 0, false);

        // 3. UniV3 skips callback -> CallbackNotInvoked.
        v3Pool.setAdversarialFlags(true, false, false, 0, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.CallbackNotInvoked.selector);
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);

        // 4. UniV3 double-callback -> UnexpectedCallback.
        v3Pool.setAdversarialFlags(false, true, false, 0, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallback.selector);
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);

        // 5. UniV3 non-empty callback data -> UnexpectedCallbackData.
        v3Pool.setAdversarialFlags(false, false, true, 0, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallbackData.selector);
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);

        // 6. UniV3 partial fill -> UnexpectedUniV3Deltas.
        v3Pool.setAdversarialFlags(false, false, false, 0.4 ether, false);
        vm.expectPartialRevert(OasisAtomicRethBurnExecutor.UnexpectedUniV3Deltas.selector);
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);

        // 7. UniV3 tampered return amount0 -> UnexpectedUniV3Deltas.
        v3Pool.setAdversarialFlags(false, false, false, 0, true);
        vm.expectPartialRevert(OasisAtomicRethBurnExecutor.UnexpectedUniV3Deltas.selector);
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);
        v3Pool.setAdversarialFlags(false, false, false, 0, false);

        // 8. Reentrancy into executeAtomicBurnUniV4UniV3Split from UniV3 callback -> ReentrantCall.
        v3Pool.setReenterV4V3(true);
        vm.expectRevert(OasisAtomicRethBurnExecutor.ReentrantCall.selector);
        vm.prank(operator);
        executor.executeAtomicBurnUniV4UniV3Split(params);
        v3Pool.setReenterV4V3(false);

        // 9. Adversarial PoolManager scenarios on `_CB_V4V3_UNIV4`.
        AdversarialPoolManagerMock badMgr = new AdversarialPoolManagerMock();
        OasisAtomicRethBurnExecutor badExec = new OasisAtomicRethBurnExecutor(
            address(reth),
            address(ekuboCore),
            address(badMgr),
            owner,
            guardian,
            treasury,
            revenueSink
        );
        vm.startPrank(owner);
        badExec.setOperator(operator, true);
        badExec.setApprovedUniV3Pool(address(v3Pool), address(weth));
        vm.stopPrank();

        // 9a. PoolManager skips unlockCallback -> CallbackNotInvoked.
        badMgr.setFlags(true, false, false, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.CallbackNotInvoked.selector);
        vm.prank(operator);
        badExec.executeAtomicBurnUniV4UniV3Split(params);

        // 9b. PoolManager passes non-empty unlockCallback data -> UnexpectedCallbackData.
        badMgr.setFlags(false, false, true, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallbackData.selector);
        vm.prank(operator);
        badExec.executeAtomicBurnUniV4UniV3Split(params);

        // 9c. PoolManager returns non-empty unlock result -> UnexpectedCallbackData.
        badMgr.setFlags(true, false, false, true);
        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallbackData.selector);
        vm.prank(operator);
        badExec.executeAtomicBurnUniV4UniV3Split(params);

        // 9d. Out-of-order spoofing: uniswapV3SwapCallback called while _CB_V4V3_UNIV4 is armed.
        badMgr.setFlags(true, false, false, false);
        badMgr.setSpoofUniV3(v3Pool);
        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallback.selector);
        vm.prank(operator);
        badExec.executeAtomicBurnUniV4UniV3Split(params);

        // 9e. Out-of-order spoofing: Ekubo locked_6416899205 called while _CB_V4V3_UNIV4 is armed.
        badMgr.setFlags(true, false, false, false);
        badMgr.setReenterEkubo(ekuboCore);
        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallback.selector);
        vm.prank(operator);
        badExec.executeAtomicBurnUniV4UniV3Split(params);
    }

    function testFuzz_uniV4UniV3SplitProfitConservationAndPrincipalProtection(
        uint96 rawUniV4In,
        uint96 rawUniV3RethOut,
        uint64 rawPreBalance,
        uint48 rawBribe
    ) public {
        uint256 uniV4In = bound(uint256(rawUniV4In), 0.01 ether, 3 ether);
        uint256 uniV3Out = bound(uint256(rawUniV3RethOut), 0.01 ether, 5 ether);

        // Bounded well within int256 / uint128.
        // forge-lint: disable-start(unsafe-typecast)
        OasisAtomicRethBurnExecutor.UniV4UniV3SplitParams memory params = _uniV4UniV3SplitParams(
            -int256(uniV4In), uint128(uniV3Out), 10 ether, 0, new address[](0)
        );
        // forge-lint: disable-end(unsafe-typecast)

        TriQuote memory q = _probeUniV4UniV3Quote(params);
        uint256 bribeWei =
            bound(uint256(rawBribe), 0, q.grossProfit < 0.05 ether ? q.grossProfit : 0.05 ether);
        params.minTotalRethOut = q.rethOut;
        params.bribeWei = bribeWei;
        params.minNetEthAfterBribe = q.grossProfit - bribeWei;

        if (rawPreBalance > 0) {
            vm.deal(address(executor), uint256(rawPreBalance));
        }
        uint256 cbBefore = coinbase.balance;

        vm.recordLogs();
        vm.prank(operator);
        (uint256 rethBurned, uint256 ethOwed, uint256 ethRedeemed, uint256 netEthProfit) =
            executor.executeAtomicBurnUniV4UniV3Split(params);

        assertEq(ekuboCore.lockCallCount(), 0);
        assertEq(rethBurned, q.rethOut);
        assertEq(ethOwed, q.ethOwed);
        assertEq(ethRedeemed, q.ethRedeemed);
        assertEq(netEthProfit, q.grossProfit - bribeWei);
        assertEq(address(executor).balance, uint256(rawPreBalance) + netEthProfit);
        assertEq(reth.balanceOf(address(executor)), 0);
        assertEq(weth.balanceOf(address(executor)), 0);
        assertEq(coinbase.balance - cbBefore, bribeWei);
        _assertSingleBurnUniV4UniV3Logs(vm.getRecordedLogs(), rethBurned, ethOwed, ethRedeemed);
    }

    struct GasBench {
        uint256 triColdGas;
        uint256 triWarmGas;
        uint256 v4v3ColdGas;
        uint256 v4v3WarmGas;
        uint256 triColdProfit;
        uint256 v4v3ColdProfit;
    }

    function test_gasComparison_triSplit_vs_uniV4UniV3Split_and_wethWarmSentinel() public {
        address[] memory none = new address[](0);
        OasisAtomicRethBurnExecutor.TriSplitParams memory triParams = _triSplitParams(
            int128(1 ether), -int256(1.5 ether), uint128(2 ether), 3 ether, _DEFAULT_BRIBE_WEI, none
        );
        OasisAtomicRethBurnExecutor.UniV4UniV3SplitParams memory v4v3Params = _uniV4UniV3SplitParams(
            -int256(1.5 ether), uint128(2 ether), 3 ether, _DEFAULT_BRIBE_WEI, none
        );

        // Match Ethereum Mainnet WETH9 precondition: `totalSupply > 0` (nonzero-to-nonzero) and
        // `weth.balanceOf[v3Pool] > 0` in BOTH cold and warm baselines so ONLY `balanceOf[executor]`
        // (`0 wei` vs `1 wei` warm-sentinel) differs between measurements.
        vm.deal(owner, 2 ether);
        vm.startPrank(owner);
        weth.deposit{ value: 2 ether }();
        assertTrue(weth.transfer(address(v3Pool), 1 ether));
        vm.stopPrank();
        assertEq(weth.balanceOf(address(executor)), 0);

        GasBench memory b;
        uint256 snap = vm.snapshotState();

        // 1. Tri-split cold (`weth.balanceOf[executor] == 0`).
        {
            vm.prank(operator);
            uint256 g0 = gasleft();
            (,,, b.triColdProfit) = executor.executeAtomicBurnTriSplit(triParams);
            b.triColdGas = g0 - gasleft();
            assertEq(weth.balanceOf(address(executor)), 0);
        }

        // 2. UniV4+UniV3 2-leg split cold (`weth.balanceOf[executor] == 0`).
        {
            vm.revertToState(snap);
            vm.prank(operator);
            uint256 g0 = gasleft();
            (,,, b.v4v3ColdProfit) = executor.executeAtomicBurnUniV4UniV3Split(v4v3Params);
            b.v4v3ColdGas = g0 - gasleft();
            assertEq(weth.balanceOf(address(executor)), 0);
        }

        // 3. Seed optional 1 wei WETH warm-sentinel on executor (`balanceOf[executor] == 1 wei`).
        vm.revertToState(snap);
        vm.prank(owner);
        assertTrue(weth.transfer(address(executor), 1 wei));
        assertEq(weth.balanceOf(address(executor)), 1 wei);

        uint256 warmSnap = vm.snapshotState();
        {
            vm.prank(operator);
            uint256 g0 = gasleft();
            (,,, uint256 triWarmProfit) = executor.executeAtomicBurnTriSplit(triParams);
            b.triWarmGas = g0 - gasleft();
            assertEq(triWarmProfit, b.triColdProfit);
            assertEq(weth.balanceOf(address(executor)), 1 wei);
        }

        // 4. UniV4+UniV3 2-leg split with optional 1 wei WETH warm-sentinel on executor.
        {
            vm.revertToState(warmSnap);
            vm.prank(operator);
            uint256 g0 = gasleft();
            (,,, uint256 v4v3WarmProfit) = executor.executeAtomicBurnUniV4UniV3Split(v4v3Params);
            b.v4v3WarmGas = g0 - gasleft();
            assertEq(v4v3WarmProfit, b.v4v3ColdProfit);
            assertEq(weth.balanceOf(address(executor)), 1 wei);
        }

        // Assertions: 2-leg V4+V3 beats 3-leg TriSplit, and 1 wei WETH sentinel saves >10k gas.
        assertLt(b.v4v3ColdGas, b.triColdGas);
        assertLt(b.v4v3WarmGas, b.triWarmGas);
        assertLt(b.triWarmGas, b.triColdGas);
        assertLt(b.v4v3WarmGas, b.v4v3ColdGas);
        assertGt(b.triColdGas - b.triWarmGas, 10_000);
        assertGt(b.v4v3ColdGas - b.v4v3WarmGas, 10_000);

        console2.log(
            string.concat(
                "GasCompare triCold=",
                vm.toString(b.triColdGas),
                " triWarm1WeiWeth=",
                vm.toString(b.triWarmGas),
                " triWarmDelta=",
                vm.toString(b.triColdGas - b.triWarmGas)
            )
        );
        console2.log(
            string.concat(
                "GasCompare v4v3Cold=",
                vm.toString(b.v4v3ColdGas),
                " v4v3Warm1WeiWeth=",
                vm.toString(b.v4v3WarmGas),
                " v4v3WarmDelta=",
                vm.toString(b.v4v3ColdGas - b.v4v3WarmGas),
                " v4v3VsTriDelta=",
                vm.toString(b.triColdGas - b.v4v3ColdGas)
            )
        );
    }

    function _twoHopParams(
        uint128 rethOut,
        uint256 maxEthOwed,
        uint256 bribeWei,
        address[] memory minipools
    ) private view returns (OasisAtomicRethBurnExecutor.WstethTwoHopBurnParams memory) {
        return OasisAtomicRethBurnExecutor.WstethTwoHopBurnParams({
            deadline: uint64(vm.getBlockTimestamp() + 60),
            ekuboPoolConfig: _EKUBO_ETH_WSTETH_CONFIG,
            ekuboSqrtRatioLimit: _EKUBO_SQRT_RATIO_LIMIT,
            ekuboSkipAhead: 0,
            uniV4PoolKey: v4TwoHopPoolKey,
            rethOut: rethOut,
            uniV4SqrtPriceLimitX96: TickMath.MIN_SQRT_PRICE + 1,
            maxEthOwed: maxEthOwed,
            minRethOut: 1,
            bribeWei: bribeWei,
            minNetEthAfterBribe: 1,
            minipools: minipools
        });
    }

    struct TwoHopLogSummary {
        uint256 burnCount;
        uint256 ekuboCount;
        uint256 uniV4Count;
        uint256 wstethDirectTransferCount;
        uint256 wstethExecutorTouchCount;
        uint256 executedEventCount;
        uint256 ekuboEthOwed;
        uint256 ekuboWstethOut;
        uint256 transferWsteth;
        uint256 uniV4WstethIn;
        uint256 uniV4RethOut;
        uint256 burnedReth;
        uint256 burnedEth;
        uint256 evRethBurned;
        uint256 evWstethSettled;
        uint256 evEthOwed;
        uint256 evEthRedeemed;
        uint256 evBribeWei;
        uint256 evNetEthProfit;
    }

    function _assertTwoHopLogs(
        Vm.Log[] memory logs,
        uint256 expectedRethBurned,
        uint256 expectedEthOwed,
        uint256 expectedEthRedeemed,
        uint256 expectedBribeWei,
        uint256 expectedNetEthProfit
    ) private view returns (uint256 wstethSettled) {
        bytes32 tokensBurnedTopic = keccak256("TokensBurned(address,uint256,uint256,uint256)");
        bytes32 uniV4SwapTopic =
            keccak256("Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24)");
        bytes32 transferTopic = keccak256("Transfer(address,address,uint256)");
        bytes32 executedTopic = keccak256(
            "WstethTwoHopBurnExecuted(address,uint256,uint256,uint256,uint256,uint256,uint256)"
        );
        bytes32 expectedEkuboPoolId =
            keccak256(abi.encode(address(0), address(wsteth), _EKUBO_ETH_WSTETH_CONFIG));
        bytes32 expectedUniV4PoolId = PoolId.unwrap(v4TwoHopPoolKey.toId());

        TwoHopLogSummary memory s;
        for (uint256 i = 0; i < logs.length; i++) {
            Vm.Log memory entry = logs[i];
            if (
                entry.emitter == address(reth) && entry.topics.length == 2
                    && entry.topics[0] == tokensBurnedTopic
                    && address(uint160(uint256(entry.topics[1]))) == address(executor)
            ) {
                ++s.burnCount;
                (s.burnedReth, s.burnedEth,) = abi.decode(entry.data, (uint256, uint256, uint256));
            } else if (
                entry.emitter == address(ekuboCore) && entry.topics.length == 0
                    && entry.data.length >= 84
            ) {
                ++s.ekuboCount;
                bytes memory d = entry.data;
                bytes32 poolId;
                int128 d0;
                int128 d1;
                assembly ("memory-safe") {
                    poolId := mload(add(d, 52))
                    d0 := sar(128, mload(add(d, 84)))
                    d1 := sar(128, mload(add(d, 100)))
                }
                assertEq(poolId, expectedEkuboPoolId);
                assertGt(d0, 0);
                assertLt(d1, 0);
                s.ekuboEthOwed = uint256(int256(d0));
                s.ekuboWstethOut = uint256(-int256(d1));
            } else if (
                entry.emitter == address(wsteth) && entry.topics.length == 3
                    && entry.topics[0] == transferTopic
            ) {
                address fromAddr = address(uint160(uint256(entry.topics[1])));
                address toAddr = address(uint160(uint256(entry.topics[2])));
                uint256 amt = abi.decode(entry.data, (uint256));
                if (fromAddr == address(executor) || toAddr == address(executor)) {
                    ++s.wstethExecutorTouchCount;
                }
                if (fromAddr == address(ekuboCore) && toAddr == address(v4Manager)) {
                    ++s.wstethDirectTransferCount;
                    s.transferWsteth = amt;
                }
            } else if (
                entry.emitter == address(v4Manager) && entry.topics.length == 3
                    && entry.topics[0] == uniV4SwapTopic && entry.topics[1] == expectedUniV4PoolId
                    && address(uint160(uint256(entry.topics[2]))) == address(executor)
            ) {
                ++s.uniV4Count;
                (int128 a0, int128 a1,,,,) =
                    abi.decode(entry.data, (int128, int128, uint160, uint128, int24, uint24));
                assertLt(a0, 0);
                assertGt(a1, 0);
                s.uniV4WstethIn = uint256(-int256(a0));
                s.uniV4RethOut = uint256(int256(a1));
            } else if (
                entry.emitter == address(executor) && entry.topics.length == 2
                    && entry.topics[0] == executedTopic
                    && address(uint160(uint256(entry.topics[1]))) == address(wsteth)
            ) {
                ++s.executedEventCount;
                (
                    s.evRethBurned,
                    s.evWstethSettled,
                    s.evEthOwed,
                    s.evEthRedeemed,
                    s.evBribeWei,
                    s.evNetEthProfit
                ) = abi.decode(entry.data, (uint256, uint256, uint256, uint256, uint256, uint256));
            }
        }

        assertEq(s.burnCount, 1, "expected exactly ONE TokensBurned event");
        assertEq(s.ekuboCount, 1, "expected exactly ONE Ekubo log0 swap event");
        assertEq(s.uniV4Count, 1, "expected exactly ONE UniV4 Swap event");
        assertEq(
            s.wstethDirectTransferCount,
            1,
            "expected ONE direct EKUBO_CORE -> UNIV4_POOL_MANAGER wstETH transfer"
        );
        assertEq(s.wstethExecutorTouchCount, 0, "executor must never hold or transfer wstETH");
        assertEq(s.executedEventCount, 1, "expected ONE WstethTwoHopBurnExecuted event");

        // Exact 0-wei intermediate conservation across Ekubo -> wstETH Transfer -> UniV4.
        assertGt(s.transferWsteth, 0);
        assertEq(s.ekuboWstethOut, s.transferWsteth);
        assertEq(s.transferWsteth, s.uniV4WstethIn);
        assertEq(s.ekuboEthOwed, expectedEthOwed);
        assertEq(s.uniV4RethOut, expectedRethBurned);
        assertEq(s.burnedReth, expectedRethBurned);
        assertEq(s.burnedEth, expectedEthRedeemed);

        // Exact event fields.
        assertEq(s.evRethBurned, expectedRethBurned);
        assertEq(s.evWstethSettled, s.transferWsteth);
        assertEq(s.evEthOwed, expectedEthOwed);
        assertEq(s.evEthRedeemed, expectedEthRedeemed);
        assertEq(s.evBribeWei, expectedBribeWei);
        assertEq(s.evNetEthProfit, expectedNetEthProfit);

        wstethSettled = s.transferWsteth;
    }

    function test_twoHopAllowlistGovernance_ekuboAndUniV4() public {
        // Verify canonical Ethereum Mainnet two-hop pool IDs match keccak256 exactly.
        address mainnetWsteth = 0x7f39C581F595B53c5cb19bD0b3f8dA6c935E2Ca0;
        address mainnetReth = 0xae78736Cd615f374D3085123A210448E74Fc6393;
        bytes32 mainnetEkuboId =
            keccak256(abi.encode(address(0), mainnetWsteth, _EKUBO_ETH_WSTETH_CONFIG));
        assertEq(mainnetEkuboId, 0xb89fdd4fd0d3c76a4fd33d668df345c590e66a33a38d33d1a5fce19b441f31a1);
        PoolKey memory mainnetV4Key = PoolKey({
            currency0: Currency.wrap(mainnetWsteth),
            currency1: Currency.wrap(mainnetReth),
            fee: 100,
            tickSpacing: 1,
            hooks: IHooks(address(0))
        });
        assertEq(
            keccak256(abi.encode(mainnetV4Key)),
            0xf24af07c4397096fc200645ae2f8b2676428fdea5e52bdef7772827b095b4f4d
        );
        assertEq(keccak256(abi.encode(v4TwoHopPoolKey)), PoolId.unwrap(v4TwoHopPoolKey.toId()));

        // Non-owner cannot approve or revoke either allowlist.
        vm.expectRevert(
            abi.encodeWithSelector(Ownable.OwnableUnauthorizedAccount.selector, attacker)
        );
        vm.prank(attacker);
        executor.setApprovedEkuboTwoHopPool(address(wsteth), _EKUBO_ETH_WSTETH_CONFIG, false);

        vm.expectRevert(
            abi.encodeWithSelector(Ownable.OwnableUnauthorizedAccount.selector, attacker)
        );
        vm.prank(attacker);
        executor.setApprovedUniV4Pool(v4TwoHopPoolKey, false);

        // Invalid Ekubo two-hop allowlist inputs.
        vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAddress.selector);
        vm.prank(owner);
        executor.setApprovedEkuboTwoHopPool(address(0), _EKUBO_ETH_WSTETH_CONFIG, true);

        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidTwoHopIntermediateToken.selector, address(reth)
            )
        );
        vm.prank(owner);
        executor.setApprovedEkuboTwoHopPool(address(reth), _EKUBO_ETH_WSTETH_CONFIG, true);

        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidPoolConfig.selector);
        vm.prank(owner);
        executor.setApprovedEkuboTwoHopPool(address(wsteth), bytes32(0), true);

        address badExt = address(0x1234567890AbcdEF1234567890aBcdef12345678);
        bytes32 badCfg = bytes32(uint256(uint160(badExt)) << 96) | _EKUBO_ETH_WSTETH_CONFIG;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.DisallowedEkuboExtension.selector, badExt
            )
        );
        vm.prank(owner);
        executor.setApprovedEkuboTwoHopPool(address(wsteth), badCfg, true);

        // NoStateChange on duplicate Ekubo approval.
        vm.expectRevert(OasisAtomicRethBurnExecutor.NoStateChange.selector);
        vm.prank(owner);
        executor.setApprovedEkuboTwoHopPool(address(wsteth), _EKUBO_ETH_WSTETH_CONFIG, true);

        // Invalid UniV4 two-hop allowlist inputs.
        PoolKey memory badV4Key = v4TwoHopPoolKey;
        badV4Key.currency0 = Currency.wrap(address(0));
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
        vm.prank(owner);
        executor.setApprovedUniV4Pool(badV4Key, true);

        badV4Key = v4TwoHopPoolKey;
        badV4Key.currency0 = Currency.wrap(address(reth));
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
        vm.prank(owner);
        executor.setApprovedUniV4Pool(badV4Key, true);

        badV4Key = v4TwoHopPoolKey;
        badV4Key.currency0 = Currency.wrap(address(uint160(address(reth)) + 1));
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
        vm.prank(owner);
        executor.setApprovedUniV4Pool(badV4Key, true);

        badV4Key = v4TwoHopPoolKey;
        badV4Key.currency1 = Currency.wrap(address(wsteth));
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
        vm.prank(owner);
        executor.setApprovedUniV4Pool(badV4Key, true);

        badV4Key = v4TwoHopPoolKey;
        badV4Key.hooks = IHooks(attacker);
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
        vm.prank(owner);
        executor.setApprovedUniV4Pool(badV4Key, true);

        badV4Key = v4TwoHopPoolKey;
        badV4Key.tickSpacing = 0;
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
        vm.prank(owner);
        executor.setApprovedUniV4Pool(badV4Key, true);

        badV4Key = v4TwoHopPoolKey;
        badV4Key.fee = 1_000_001;
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
        vm.prank(owner);
        executor.setApprovedUniV4Pool(badV4Key, true);

        // NoStateChange on duplicate UniV4 approval.
        vm.expectRevert(OasisAtomicRethBurnExecutor.NoStateChange.selector);
        vm.prank(owner);
        executor.setApprovedUniV4Pool(v4TwoHopPoolKey, true);

        // Revoking Ekubo pool emits event and immediately blocks two-hop execution.
        bytes32 ekuboPoolId =
            keccak256(abi.encode(address(0), address(wsteth), _EKUBO_ETH_WSTETH_CONFIG));
        vm.expectEmit(true, true, true, true, address(executor));
        emit OasisAtomicRethBurnExecutor.ApprovedEkuboTwoHopPoolSet(
            ekuboPoolId, address(wsteth), _EKUBO_ETH_WSTETH_CONFIG, false, owner
        );
        vm.prank(owner);
        executor.setApprovedEkuboTwoHopPool(address(wsteth), _EKUBO_ETH_WSTETH_CONFIG, false);
        assertFalse(executor.approvedEkuboTwoHopPools(ekuboPoolId));

        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnapprovedEkuboTwoHopPool.selector, ekuboPoolId
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(
            _twoHopParams(uint128(1 ether), 2 ether, 0, new address[](0))
        );

        // Re-approve Ekubo, revoke UniV4 pool -> emits event and blocks execution.
        vm.prank(owner);
        executor.setApprovedEkuboTwoHopPool(address(wsteth), _EKUBO_ETH_WSTETH_CONFIG, true);

        bytes32 uniV4PoolId = PoolId.unwrap(v4TwoHopPoolKey.toId());
        vm.expectEmit(true, true, true, true, address(executor));
        emit OasisAtomicRethBurnExecutor.ApprovedUniV4PoolSet(
            uniV4PoolId,
            address(wsteth),
            _UNIV4_TWOHOP_FEE,
            _UNIV4_TWOHOP_TICK_SPACING,
            false,
            owner
        );
        vm.prank(owner);
        executor.setApprovedUniV4Pool(v4TwoHopPoolKey, false);
        assertFalse(executor.approvedUniV4Pools(uniV4PoolId));

        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnapprovedUniV4Pool.selector, uniV4PoolId
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(
            _twoHopParams(uint128(1 ether), 2 ether, 0, new address[](0))
        );
    }

    struct TwoHopRunSnapshot {
        uint256 cbBefore;
        uint256 ekuboWstethBefore;
        uint256 v4WstethBefore;
        uint256 ekuboEthBefore;
        uint256 gasUsed;
        uint256 rethBurned;
        uint256 ethOwed;
        uint256 ethRedeemed;
        uint256 netEthProfit;
        uint256 wstethSettled;
    }

    function test_executeAtomicBurnWstethTwoHop_realPoolManager_zeroInventory_and_events() public {
        uint256 snap = vm.snapshotState();

        for (uint256 d = 0; d <= 3; d++) {
            if (d == 2) continue;
            vm.revertToState(snap);
            assertEq(address(executor).balance, 0);
            assertEq(reth.balanceOf(address(executor)), 0);
            assertEq(wsteth.balanceOf(address(executor)), 0);

            address[] memory mps = new address[](d);
            if (d >= 1) mps[0] = address(mp1);
            if (d >= 2) mps[1] = address(mp2);
            if (d >= 3) mps[2] = address(mp3);

            TwoHopRunSnapshot memory r;
            r.cbBefore = coinbase.balance;
            r.ekuboWstethBefore = wsteth.balanceOf(address(ekuboCore));
            r.v4WstethBefore = wsteth.balanceOf(address(v4Manager));
            r.ekuboEthBefore = address(ekuboCore).balance;

            OasisAtomicRethBurnExecutor.WstethTwoHopBurnParams memory params =
                _twoHopParams(uint128(1 ether), 2 ether, _DEFAULT_BRIBE_WEI, mps);
            params.ekuboSkipAhead = 5;

            vm.recordLogs();
            vm.prank(operator);
            uint256 g0 = gasleft();
            (r.rethBurned, r.ethOwed, r.ethRedeemed, r.netEthProfit) =
                executor.executeAtomicBurnWstethTwoHop(params);
            r.gasUsed = g0 - gasleft();
            Vm.Log[] memory logs = vm.getRecordedLogs();

            r.wstethSettled = _assertTwoHopLogs(
                logs, r.rethBurned, r.ethOwed, r.ethRedeemed, _DEFAULT_BRIBE_WEI, r.netEthProfit
            );

            // Exact 132-byte Ekubo exact-out swap calldata with canonical bit-31 `isToken1 = 1`.
            {
                // forge-lint: disable-next-line(unsafe-typecast)
                int128 expectedExactOut = -int128(uint128(r.wstethSettled));
                bytes memory expectedSwap = abi.encodePacked(
                    bytes4(0x00000000),
                    abi.encode(address(0)),
                    abi.encode(address(wsteth)),
                    _EKUBO_ETH_WSTETH_CONFIG,
                    _EKUBO_SQRT_RATIO_LIMIT,
                    expectedExactOut,
                    uint32((uint32(1) << 31) | uint32(5))
                );
                assertEq(expectedSwap.length, 132);
                assertEq(ekuboCore.lastSwapCalldata(), expectedSwap);
            }

            // Exact 60-byte Ekubo direct withdraw `EKUBO_CORE -> UNIV4_POOL_MANAGER`.
            {
                bytes memory expectedWithdraw = abi.encodePacked(
                    bytes4(0x3ccfd60b),
                    address(wsteth),
                    address(v4Manager),
                    // forge-lint: disable-next-line(unsafe-typecast)
                    uint128(r.wstethSettled)
                );
                assertEq(expectedWithdraw.length, 60);
                assertEq(ekuboCore.lastWithdrawCalldata(), expectedWithdraw);
            }

            // Exact balances & 0-wei residuals across ETH, rETH, and wstETH.
            assertEq(r.rethBurned, 1 ether);
            assertEq(r.ethRedeemed, reth.getEthValue(1 ether));
            assertEq(r.netEthProfit, r.ethRedeemed - r.ethOwed - _DEFAULT_BRIBE_WEI);
            assertGt(r.netEthProfit, 0);
            assertEq(address(executor).balance, r.netEthProfit);
            assertEq(reth.balanceOf(address(executor)), 0);
            assertEq(wsteth.balanceOf(address(executor)), 0);
            assertEq(r.ekuboWstethBefore - wsteth.balanceOf(address(ekuboCore)), r.wstethSettled);
            assertEq(wsteth.balanceOf(address(v4Manager)) - r.v4WstethBefore, r.wstethSettled);
            assertEq(address(ekuboCore).balance - r.ekuboEthBefore, r.ethOwed);
            assertEq(coinbase.balance - r.cbBefore, _DEFAULT_BRIBE_WEI);

            console2.log(
                string.concat(
                    "WstethTwoHop ",
                    vm.toString(d),
                    "d callGas=",
                    vm.toString(r.gasUsed),
                    " wstethSettled=",
                    vm.toString(r.wstethSettled),
                    " netEthProfit=",
                    vm.toString(r.netEthProfit)
                )
            );
        }
    }

    function test_executeAtomicBurnWstethTwoHop_survivesStaleErc20SyncAndConsecutiveMixedCalls()
        public
    {
        address[] memory none = new address[](0);
        // Stale ERC-20 sync on real PoolManager + griefing minipool syncing rETH mid-tx.
        v4Manager.sync(Currency.wrap(address(reth)));
        SyncGriefingMinipoolMock griefMp = new SyncGriefingMinipoolMock(v4Manager, address(reth));
        vm.prank(owner);
        executor.setApprovedMinipool(address(griefMp), true);
        address[] memory griefList = new address[](1);
        griefList[0] = address(griefMp);

        uint256 totalProfit;
        vm.startPrank(operator);
        {
            (,,, uint256 p1) = executor.executeAtomicBurnEkubo(_ekuboParams(0.4 ether, 0, none));
            totalProfit += p1;
        }
        {
            (uint256 r2, uint256 o2, uint256 e2, uint256 p2) = executor.executeAtomicBurnWstethTwoHop(
                _twoHopParams(uint128(0.5 ether), 1 ether, _DEFAULT_BRIBE_WEI, griefList)
            );
            assertEq(r2, 0.5 ether);
            assertEq(e2, reth.getEthValue(r2));
            assertEq(p2, e2 - o2 - _DEFAULT_BRIBE_WEI);
            totalProfit += p2;
        }
        {
            (,,, uint256 p3) =
                executor.executeAtomicBurnUniV4(_uniV4Params(-int256(0.4 ether), 0, none));
            totalProfit += p3;
        }
        {
            (,,, uint256 p4) = executor.executeAtomicBurnTriSplit(
                _triSplitParams(
                    int128(0.2 ether), -int256(0.2 ether), uint128(0.3 ether), 1 ether, 0, none
                )
            );
            totalProfit += p4;
        }
        {
            (uint256 r5, uint256 o5, uint256 e5, uint256 p5) = executor.executeAtomicBurnWstethTwoHop(
                _twoHopParams(uint128(0.75 ether), 2 ether, 0, none)
            );
            assertEq(r5, 0.75 ether);
            assertEq(e5, reth.getEthValue(r5));
            assertEq(p5, e5 - o5);
            totalProfit += p5;
        }
        vm.stopPrank();

        assertEq(address(executor).balance, totalProfit);
        assertEq(reth.balanceOf(address(executor)), 0);
        assertEq(wsteth.balanceOf(address(executor)), 0);
        assertEq(weth.balanceOf(address(executor)), 0);
    }

    function _probeTwoHopQuote(OasisAtomicRethBurnExecutor.WstethTwoHopBurnParams memory params)
        private
        returns (TriQuote memory q)
    {
        uint256 snap = vm.snapshotState();
        vm.prank(operator);
        (q.rethOut, q.ethOwed, q.ethRedeemed, q.grossProfit) =
            executor.executeAtomicBurnWstethTwoHop(params);
        vm.revertToState(snap);
    }

    function test_executeAtomicBurnWstethTwoHop_validationAndEconomicGuards() public {
        address[] memory none = new address[](0);
        OasisAtomicRethBurnExecutor.WstethTwoHopBurnParams memory params =
            _twoHopParams(uint128(1 ether), 2 ether, _DEFAULT_BRIBE_WEI, none);

        // Unauthorized caller.
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnauthorizedOperator.selector, attacker
            )
        );
        vm.prank(attacker);
        executor.executeAtomicBurnWstethTwoHop(params);

        // Paused executor.
        vm.prank(guardian);
        executor.setPaused(true);
        vm.expectRevert(OasisAtomicRethBurnExecutor.ExecutorPaused.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);
        vm.prank(owner);
        executor.setPaused(false);

        // Expired deadline.
        uint64 expired = uint64(vm.getBlockTimestamp() - 1);
        params.deadline = expired;
        vm.expectRevert(
            abi.encodeWithSelector(OasisAtomicRethBurnExecutor.DeadlinePassed.selector, expired)
        );
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);
        params.deadline = uint64(vm.getBlockTimestamp() + 60);

        // Bribe exceeds cap.
        uint256 cap = executor.maxBribeWei();
        params.bribeWei = cap + 1;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.BribeExceedsCap.selector, cap + 1, cap
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);
        params.bribeWei = _DEFAULT_BRIBE_WEI;

        // Zero rethOut, rethOut > int128.max, zero maxEthOwed.
        params.rethOut = 0;
        vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAmount.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);

        uint128 tooLargeReth = (uint128(1) << 127);
        params.rethOut = tooLargeReth;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidTwoHopRethOut.selector, tooLargeReth
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);
        params.rethOut = uint128(1 ether);

        params.maxEthOwed = 0;
        vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAmount.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);
        params.maxEthOwed = 2 ether;

        // Invalid UniV4 PoolKey fields (currency0==0, currency0==rETH, currency1!=rETH, hooks!=0).
        params.uniV4PoolKey.currency0 = Currency.wrap(address(0));
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);

        params.uniV4PoolKey.currency0 = Currency.wrap(address(reth));
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);
        params.uniV4PoolKey.currency0 = Currency.wrap(address(wsteth));

        params.uniV4PoolKey.currency1 = Currency.wrap(address(0xBEEF));
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);
        params.uniV4PoolKey.currency1 = Currency.wrap(address(reth));

        params.uniV4PoolKey.hooks = IHooks(attacker);
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);
        params.uniV4PoolKey = v4TwoHopPoolKey;

        // Unapproved UniV4 pool (different fee tier).
        PoolKey memory altV4Key = v4TwoHopPoolKey;
        altV4Key.fee = 500;
        params.uniV4PoolKey = altV4Key;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnapprovedUniV4Pool.selector,
                keccak256(abi.encode(altV4Key))
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);
        params.uniV4PoolKey = v4TwoHopPoolKey;

        // Invalid UniV4 sqrtPriceLimitX96.
        params.uniV4SqrtPriceLimitX96 = TickMath.MIN_SQRT_PRICE;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidSqrtPriceLimit.selector, TickMath.MIN_SQRT_PRICE
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);
        params.uniV4SqrtPriceLimitX96 = TickMath.MIN_SQRT_PRICE + 1;

        // Invalid Ekubo config, extension, sqrtRatioLimit, skipAhead bit 31, and unapproved Ekubo.
        params.ekuboPoolConfig = bytes32(0);
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidPoolConfig.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);

        address badExt = address(0x1234567890AbcdEF1234567890aBcdef12345678);
        params.ekuboPoolConfig = bytes32(uint256(uint160(badExt)) << 96) | _EKUBO_ETH_WSTETH_CONFIG;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.DisallowedEkuboExtension.selector, badExt
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);

        params.ekuboPoolConfig = _EKUBO_ETH_RETH_CONFIG;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnapprovedEkuboTwoHopPool.selector,
                keccak256(abi.encode(address(0), address(wsteth), _EKUBO_ETH_RETH_CONFIG))
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);
        params.ekuboPoolConfig = _EKUBO_ETH_WSTETH_CONFIG;

        params.ekuboSqrtRatioLimit = 0;
        vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroSqrtRatioLimit.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);
        params.ekuboSqrtRatioLimit = _EKUBO_SQRT_RATIO_LIMIT;

        uint32 badSkip = uint32(1) << 31;
        params.ekuboSkipAhead = badSkip;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidEkuboSkipAhead.selector, badSkip
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);
        params.ekuboSkipAhead = 0;

        // Exact quote via snapshot for precise custom-error revert assertions.
        TriQuote memory q = _probeTwoHopQuote(_twoHopParams(uint128(1 ether), 2 ether, 0, none));

        // maxEthOwed slippage cap reverts TwoHopEthOwedExceedsMax.
        params.maxEthOwed = q.ethOwed - 1;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.TwoHopEthOwedExceedsMax.selector,
                q.ethOwed,
                q.ethOwed - 1
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);
        params.maxEthOwed = 2 ether;

        // minRethOut slippage guard reverts InsufficientRethOut (0 bribe paid).
        uint256 cbBeforeRevert = coinbase.balance;
        params.minRethOut = 2 ether;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InsufficientRethOut.selector, q.rethOut, 2 ether
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);
        assertEq(coinbase.balance, cbBeforeRevert);
        params.minRethOut = 1;

        // minNetEthAfterBribe shortfall reverts InsufficientNetEthAfterBribe.
        params.minNetEthAfterBribe = 1 ether;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InsufficientNetEthAfterBribe.selector,
                q.grossProfit,
                _DEFAULT_BRIBE_WEI,
                1 ether
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);
        params.minNetEthAfterBribe = 1;

        // Principal protection: unprofitable two-hop reverts InsufficientBurnProceeds even with
        // 5 ETH pre-existing balance on executor!
        vm.deal(address(executor), 5 ether);
        ekuboCore.setTwoHopToken(address(wsteth), 1.4 ether);
        params.maxEthOwed = 3 ether;
        vm.expectPartialRevert(OasisAtomicRethBurnExecutor.InsufficientBurnProceeds.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);
        ekuboCore.setTwoHopToken(address(wsteth), _WSTETH_ETH_PRICE_WAD);
        params.maxEthOwed = 2 ether;

        // Reverting coinbase reverts BribeTransferFailed.
        RevertingAtomicCoinbaseMock badCoinbase = new RevertingAtomicCoinbaseMock();
        vm.coinbase(address(badCoinbase));
        vm.expectRevert(OasisAtomicRethBurnExecutor.BribeTransferFailed.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);
        vm.coinbase(coinbase);
    }

    function test_executeAtomicBurnWstethTwoHop_adversarialCallbacksPartialFillAndRollback()
        public
    {
        address[] memory none = new address[](0);
        OasisAtomicRethBurnExecutor.WstethTwoHopBurnParams memory params =
            _twoHopParams(uint128(1 ether), 2 ether, 0, none);

        // 1. Ekubo partial fill (`-ekuboDelta1 != wstethRequired`) -> exact mismatch revert!
        ekuboCore.setPartialFillOut(uint128(0.5 ether));
        vm.expectPartialRevert(OasisAtomicRethBurnExecutor.IntermediateTokenAmountMismatch.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);
        ekuboCore.setPartialFillOut(0);

        // 2. Ekubo skips callback -> CallbackNotInvoked.
        ekuboCore.setAdversarialFlags(true, false, false, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.CallbackNotInvoked.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);

        // 3. Ekubo double callback -> UnexpectedCallback.
        ekuboCore.setAdversarialFlags(false, true, false, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallback.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);

        // 4. Ekubo short swap return data (< 64B) -> InvalidSwapReturnData.
        ekuboCore.setAdversarialFlags(false, false, true, false);
        vm.expectRevert(
            abi.encodeWithSelector(OasisAtomicRethBurnExecutor.InvalidSwapReturnData.selector, 32)
        );
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);

        // 5. Ekubo flipped delta signs -> UnexpectedSwapDeltas.
        ekuboCore.setAdversarialFlags(false, false, false, true);
        vm.expectPartialRevert(OasisAtomicRethBurnExecutor.UnexpectedSwapDeltas.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);
        ekuboCore.setAdversarialFlags(false, false, false, false);

        // 6. Late `PoolManager.settle()` shortfall rolls back entire two-hop atomically.
        vm.mockCall(
            address(v4Manager), abi.encodeCall(IPoolManager.settle, ()), abi.encode(uint256(1))
        );
        uint256 ekuboWstethBefore = wsteth.balanceOf(address(ekuboCore));
        uint256 v4WstethBefore = wsteth.balanceOf(address(v4Manager));
        uint256 supplyBefore = reth.totalSupply();
        vm.expectPartialRevert(OasisAtomicRethBurnExecutor.UnexpectedSettlementAmount.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);
        vm.clearMockedCalls();
        assertEq(wsteth.balanceOf(address(ekuboCore)), ekuboWstethBefore);
        assertEq(wsteth.balanceOf(address(v4Manager)), v4WstethBefore);
        assertEq(reth.totalSupply(), supplyBefore);
        assertFalse(TransientStateLibrary.isUnlocked(v4Manager));
        assertEq(TransientStateLibrary.getNonzeroDeltaCount(v4Manager), 0);

        // 7. Late `EkuboPaymentFailed` rolls back entire two-hop atomically and preserves recovery.
        TriQuote memory q = _probeTwoHopQuote(params);
        vm.mockCallRevert(address(ekuboCore), q.ethOwed, "", "");
        vm.expectRevert(OasisAtomicRethBurnExecutor.EkuboPaymentFailed.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(params);
        vm.clearMockedCalls();
        assertEq(wsteth.balanceOf(address(ekuboCore)), ekuboWstethBefore);
        assertEq(wsteth.balanceOf(address(v4Manager)), v4WstethBefore);
        assertEq(reth.totalSupply(), supplyBefore);
        // Immediate reuse succeeds cleanly in the same tx.
        vm.prank(operator);
        (uint256 rOk,,, uint256 pOk) = executor.executeAtomicBurnWstethTwoHop(params);
        assertEq(rOk, 1 ether);
        assertGt(pOk, 0);

        // 8. Out-of-order spoofing: `unlockCallback` while `_CB_TWOHOP_EKUBO` is armed.
        AdversarialPoolManagerMock badMgr = new AdversarialPoolManagerMock();
        SpoofUnlockDuringEkuboLockMock spoofEkubo = new SpoofUnlockDuringEkuboLockMock(badMgr);
        OasisAtomicRethBurnExecutor execSpoof1 = new OasisAtomicRethBurnExecutor(
            address(reth),
            address(spoofEkubo),
            address(badMgr),
            owner,
            guardian,
            treasury,
            revenueSink
        );
        vm.startPrank(owner);
        execSpoof1.setOperator(operator, true);
        execSpoof1.setApprovedEkuboTwoHopPool(address(wsteth), _EKUBO_ETH_WSTETH_CONFIG, true);
        execSpoof1.setApprovedUniV4Pool(v4TwoHopPoolKey, true);
        vm.stopPrank();

        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallback.selector);
        vm.prank(operator);
        execSpoof1.executeAtomicBurnWstethTwoHop(params);

        // 9. Out-of-order spoofing: `locked_6416899205` while `_CB_TWOHOP_UNIV4` is armed, plus
        //    adversarial PoolManager skip / non-empty data / non-empty return.
        OasisAtomicRethBurnExecutor execSpoof2 = new OasisAtomicRethBurnExecutor(
            address(reth),
            address(ekuboCore),
            address(badMgr),
            owner,
            guardian,
            treasury,
            revenueSink
        );
        vm.startPrank(owner);
        execSpoof2.setOperator(operator, true);
        execSpoof2.setApprovedEkuboTwoHopPool(address(wsteth), _EKUBO_ETH_WSTETH_CONFIG, true);
        execSpoof2.setApprovedUniV4Pool(v4TwoHopPoolKey, true);
        vm.stopPrank();

        badMgr.setFlags(true, false, false, false);
        badMgr.setReenterEkubo(ekuboCore);
        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallback.selector);
        vm.prank(operator);
        execSpoof2.executeAtomicBurnWstethTwoHop(params);

        badMgr.setFlags(true, false, false, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.CallbackNotInvoked.selector);
        vm.prank(operator);
        execSpoof2.executeAtomicBurnWstethTwoHop(params);

        badMgr.setFlags(false, false, true, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallbackData.selector);
        vm.prank(operator);
        execSpoof2.executeAtomicBurnWstethTwoHop(params);

        badMgr.setFlags(true, false, false, true);
        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallbackData.selector);
        vm.prank(operator);
        execSpoof2.executeAtomicBurnWstethTwoHop(params);

        // 10. Reentrant minipool blocked by EIP-1153 `nonReentrant`.
        ReentrantAtomicMinipoolMock evilMp =
            new ReentrantAtomicMinipoolMock(executor, _EKUBO_ETH_RETH_CONFIG);
        vm.prank(owner);
        executor.setApprovedMinipool(address(evilMp), true);
        address[] memory evilArr = new address[](1);
        evilArr[0] = address(evilMp);
        vm.expectRevert(OasisAtomicRethBurnExecutor.ReentrantCall.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(_twoHopParams(uint128(1 ether), 2 ether, 0, evilArr));
    }

    function test_runtimeBytecodeSizeWithinEip170Limit() public view {
        uint256 runtimeSize = address(executor).code.length;
        assertGt(runtimeSize, 0);
        assertLt(runtimeSize, 24_576, "runtime bytecode exceeds EIP-170 24,576 B limit");
        assertLe(
            runtimeSize,
            23_552,
            "runtime bytecode exceeds 23,552 B ceiling (< 1,024 B EIP-170 safety margin)"
        );
        console2.log(
            string.concat(
                "OasisAtomicRethBurnExecutor runtimeBytes=",
                vm.toString(runtimeSize),
                " eip170Margin=",
                vm.toString(24_576 - runtimeSize)
            )
        );
    }

    function testFuzz_wstethTwoHopProfitConservationAndPrincipalProtection(
        uint96 rawRethOut,
        uint64 rawPreBalance,
        uint48 rawBribe
    ) public {
        uint256 rethOut = bound(uint256(rawRethOut), 0.01 ether, 5 ether);
        // Bounded well within int128.max.
        // forge-lint: disable-next-line(unsafe-typecast)
        OasisAtomicRethBurnExecutor.WstethTwoHopBurnParams memory params =
            _twoHopParams(uint128(rethOut), 10 ether, 0, new address[](0));

        TriQuote memory q = _probeTwoHopQuote(params);
        assertEq(q.rethOut, rethOut);
        assertGt(q.grossProfit, 0);

        uint256 bribeWei =
            bound(uint256(rawBribe), 0, q.grossProfit < 0.05 ether ? q.grossProfit : 0.05 ether);
        params.maxEthOwed = q.ethOwed;
        params.minRethOut = q.rethOut;
        params.bribeWei = bribeWei;
        params.minNetEthAfterBribe = q.grossProfit - bribeWei;

        if (rawPreBalance > 0) {
            vm.deal(address(executor), uint256(rawPreBalance));
        }
        uint256 cbBefore = coinbase.balance;

        vm.recordLogs();
        vm.prank(operator);
        (uint256 rethBurned, uint256 ethOwed, uint256 ethRedeemed, uint256 netEthProfit) =
            executor.executeAtomicBurnWstethTwoHop(params);

        assertEq(rethBurned, q.rethOut);
        assertEq(ethOwed, q.ethOwed);
        assertEq(ethRedeemed, q.ethRedeemed);
        assertEq(netEthProfit, q.grossProfit - bribeWei);
        assertEq(address(executor).balance, uint256(rawPreBalance) + netEthProfit);
        assertEq(reth.balanceOf(address(executor)), 0);
        assertEq(wsteth.balanceOf(address(executor)), 0);
        assertEq(coinbase.balance - cbBefore, bribeWei);
        _assertTwoHopLogs(
            vm.getRecordedLogs(), rethBurned, ethOwed, ethRedeemed, bribeWei, netEthProfit
        );
    }

    // -------------------------------------------------------------------------
    // Wave 40: Fixed-width 100B packed Ekubo exact-out atomic burn tests
    // -------------------------------------------------------------------------

    function _packEkuboWords(
        uint96 absSwapAmount,
        uint96 sqrtRatioLimit,
        uint64 bribeWei,
        uint96 minRethOut,
        uint64 deadline,
        uint64 minNetEthAfterBribe,
        uint32 skipAhead
    ) private pure returns (uint256 word0, uint256 word1) {
        require(skipAhead <= 0x7fffffff, "SKIP_AHEAD_OVERFLOW");
        word0 =
            uint256(absSwapAmount) | (uint256(sqrtRatioLimit) << 96) | (uint256(bribeWei) << 192);
        word1 = uint256(minRethOut) | (uint256(deadline) << 96)
            | (uint256(minNetEthAfterBribe) << 160) | (uint256(skipAhead) << 224);
    }

    struct PackedParityBaseline {
        uint256 rethBurned;
        uint256 netProfit;
        uint256 execBalance;
        uint256 coinbaseGain;
        bytes32 swapHash;
        bytes32 withdrawHash;
    }

    function _runEkuboStructBaseline(OasisAtomicRethBurnExecutor.EkuboBurnParams memory params)
        private
        returns (PackedParityBaseline memory out)
    {
        uint256 cbBefore = coinbase.balance;
        vm.prank(operator);
        (uint256 r, uint256 owed, uint256 redeemed, uint256 profit) =
            executor.executeAtomicBurnEkubo(params);
        assertEq(profit, redeemed - owed - params.bribeWei);
        out = PackedParityBaseline({
            rethBurned: r,
            netProfit: profit,
            execBalance: address(executor).balance,
            coinbaseGain: coinbase.balance - cbBefore,
            swapHash: keccak256(ekuboCore.lastSwapCalldata()),
            withdrawHash: keccak256(ekuboCore.lastWithdrawCalldata())
        });
    }

    function _expectedEkuboExactOutSwapCalldata(uint96 exactRethOut, uint32 skipAhead)
        private
        view
        returns (bytes memory)
    {
        return abi.encodePacked(
            bytes4(0x00000000),
            abi.encode(address(0)),
            abi.encode(address(reth)),
            _EKUBO_ETH_RETH_CONFIG,
            _EKUBO_SQRT_RATIO_LIMIT,
            -int128(uint128(exactRethOut)),
            uint32((uint256(1) << 31) | uint256(skipAhead))
        );
    }

    function test_executeAtomicBurnEkuboPacked_wireCalldataAndParityWithStruct() public {
        assertEq(
            OasisAtomicRethBurnExecutor.executeAtomicBurnEkuboPacked.selector,
            bytes4(keccak256("executeAtomicBurnEkuboPacked(bytes32,uint256,uint256)"))
        );
        assertEq(OasisAtomicRethBurnExecutor.BribeTransferFailed.selector, bytes4(0x35001860));

        uint96 exactRethOut = uint96(0.5 ether);
        uint32 skipAhead = 7;
        uint64 deadline = uint64(vm.getBlockTimestamp() + 60);
        (uint256 word0, uint256 word1) = _packEkuboWords(
            exactRethOut,
            _EKUBO_SQRT_RATIO_LIMIT,
            uint64(_DEFAULT_BRIBE_WEI),
            exactRethOut,
            deadline,
            1,
            skipAhead
        );
        assertEq(
            abi.encodeCall(
                OasisAtomicRethBurnExecutor.executeAtomicBurnEkuboPacked,
                (_EKUBO_ETH_RETH_CONFIG, word0, word1)
            )
            .length,
            100
        );

        OasisAtomicRethBurnExecutor.EkuboBurnParams memory structParams =
            _ekuboParams(-int128(uint128(exactRethOut)), _DEFAULT_BRIBE_WEI, new address[](0));
        structParams.deadline = deadline;
        structParams.skipAhead = uint32((uint256(1) << 31) | uint256(skipAhead));
        structParams.minRethOut = exactRethOut;
        assertEq(
            abi.encodeCall(OasisAtomicRethBurnExecutor.executeAtomicBurnEkubo, (structParams))
            .length,
            356
        );

        uint256 snap = vm.snapshotState();
        PackedParityBaseline memory base = _runEkuboStructBaseline(structParams);

        // Revert to identical snapshot and execute 100B packed entrypoint.
        vm.revertToState(snap);
        uint256 cbBeforePacked = coinbase.balance;
        vm.prank(operator);
        (uint256 packedReth, uint256 packedNetProfit) =
            executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, word0, word1);

        assertEq(packedReth, base.rethBurned);
        assertEq(packedReth, exactRethOut);
        assertEq(packedNetProfit, base.netProfit);
        assertEq(address(executor).balance, base.execBalance);
        assertEq(reth.balanceOf(address(executor)), 0);
        assertEq(coinbase.balance - cbBeforePacked, base.coinbaseGain);
        assertEq(keccak256(ekuboCore.lastSwapCalldata()), base.swapHash);
        assertEq(keccak256(ekuboCore.lastWithdrawCalldata()), base.withdrawHash);

        // Verify exact 132B Ekubo wire payload with bit-31 `isToken1 = 1` + `skipAhead = 7`.
        bytes memory expectedSwap = _expectedEkuboExactOutSwapCalldata(exactRethOut, skipAhead);
        assertEq(expectedSwap.length, 132);
        assertEq(ekuboCore.lastSwapCalldata(), expectedSwap);
    }

    function test_executeAtomicBurnEkuboPacked_ownerFallbackZeroBribeAndConsecutiveCalls() public {
        uint64 deadline = uint64(vm.getBlockTimestamp() + 60);
        uint96 exactRethOut = uint96(0.25 ether);
        (uint256 zeroBribeW0, uint256 zeroBribeW1) = _packEkuboWords(
            exactRethOut, _EKUBO_SQRT_RATIO_LIMIT, 0, exactRethOut, deadline, 1, 0
        );
        uint256 cbBeforeOwner = coinbase.balance;
        vm.prank(owner);
        (uint256 ownerReth, uint256 ownerProfit) =
            executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, zeroBribeW0, zeroBribeW1);
        assertEq(ownerReth, exactRethOut);
        assertGt(ownerProfit, 0);
        assertEq(coinbase.balance, cbBeforeOwner);
        assertEq(reth.balanceOf(address(executor)), 0);

        // Follow immediately with struct call in same tx to verify zero transient leakage.
        OasisAtomicRethBurnExecutor.EkuboBurnParams memory structParams =
            _ekuboParams(-int128(uint128(exactRethOut)), _DEFAULT_BRIBE_WEI, new address[](0));
        structParams.deadline = deadline;
        structParams.skipAhead = uint32(uint256(1) << 31);
        structParams.minRethOut = exactRethOut;
        vm.prank(operator);
        (uint256 followReth,,, uint256 followProfit) = executor.executeAtomicBurnEkubo(structParams);
        assertEq(followReth, exactRethOut);
        assertGt(followProfit, 0);
    }

    function test_executeAtomicBurnEkuboPacked_validationAndAdversarialGuards() public {
        uint96 exactRethOut = uint96(0.5 ether);
        uint64 deadline = uint64(vm.getBlockTimestamp() + 60);
        (uint256 w0, uint256 w1) = _packEkuboWords(
            exactRethOut,
            _EKUBO_SQRT_RATIO_LIMIT,
            uint64(_DEFAULT_BRIBE_WEI),
            exactRethOut,
            deadline,
            1,
            0
        );

        // 1. Unauthorized caller.
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnauthorizedOperator.selector, attacker
            )
        );
        vm.prank(attacker);
        executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, w0, w1);

        // 2. Paused executor.
        vm.prank(guardian);
        executor.setPaused(true);
        vm.expectRevert(OasisAtomicRethBurnExecutor.ExecutorPaused.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, w0, w1);
        vm.prank(owner);
        executor.setPaused(false);

        // 3. Reserved bit 255 != 0 -> InvalidPackedParams().
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidPackedParams.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, w0, w1 | (uint256(1) << 255));

        // 4. Expired deadline.
        {
            uint64 expired = uint64(vm.getBlockTimestamp() - 1);
            (, uint256 expiredW1) = _packEkuboWords(
                exactRethOut,
                _EKUBO_SQRT_RATIO_LIMIT,
                uint64(_DEFAULT_BRIBE_WEI),
                exactRethOut,
                expired,
                1,
                0
            );
            vm.expectRevert(
                abi.encodeWithSelector(OasisAtomicRethBurnExecutor.DeadlinePassed.selector, expired)
            );
            vm.prank(operator);
            executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, w0, expiredW1);
        }

        // 5. Bribe exceeds cap.
        {
            uint64 overCapBribe = uint64(0.05 ether + 1);
            (uint256 overCapW0,) = _packEkuboWords(
                exactRethOut, _EKUBO_SQRT_RATIO_LIMIT, overCapBribe, exactRethOut, deadline, 1, 0
            );
            vm.expectRevert(
                abi.encodeWithSelector(
                    OasisAtomicRethBurnExecutor.BribeExceedsCap.selector, overCapBribe, 0.05 ether
                )
            );
            vm.prank(operator);
            executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, overCapW0, w1);
        }

        // 6. Zero poolConfig.
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidPoolConfig.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboPacked(bytes32(0), w0, w1);

        // 7. Non-zero Ekubo extension blocked.
        {
            address badExt = address(0x1234567890AbcdEF1234567890aBcdef12345678);
            bytes32 badPoolCfg = bytes32(uint256(uint160(badExt)) << 96) | _EKUBO_ETH_RETH_CONFIG;
            vm.expectRevert(
                abi.encodeWithSelector(
                    OasisAtomicRethBurnExecutor.DisallowedEkuboExtension.selector, badExt
                )
            );
            vm.prank(operator);
            executor.executeAtomicBurnEkuboPacked(badPoolCfg, w0, w1);
        }

        // 8. Zero sqrtRatioLimit.
        {
            (uint256 zeroSqrtW0,) = _packEkuboWords(
                exactRethOut, 0, uint64(_DEFAULT_BRIBE_WEI), exactRethOut, deadline, 1, 0
            );
            vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroSqrtRatioLimit.selector);
            vm.prank(operator);
            executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, zeroSqrtW0, w1);
        }

        // 9. Zero absSwapAmount and zero minRethOut.
        {
            (uint256 zeroAmtW0,) = _packEkuboWords(
                0, _EKUBO_SQRT_RATIO_LIMIT, uint64(_DEFAULT_BRIBE_WEI), exactRethOut, deadline, 1, 0
            );
            vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAmount.selector);
            vm.prank(operator);
            executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, zeroAmtW0, w1);

            (, uint256 zeroMinRethW1) = _packEkuboWords(
                exactRethOut, _EKUBO_SQRT_RATIO_LIMIT, uint64(_DEFAULT_BRIBE_WEI), 0, deadline, 1, 0
            );
            vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAmount.selector);
            vm.prank(operator);
            executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, w0, zeroMinRethW1);
        }

        // 10. InsufficientRethOut.
        {
            (, uint256 highMinRethW1) = _packEkuboWords(
                exactRethOut,
                _EKUBO_SQRT_RATIO_LIMIT,
                uint64(_DEFAULT_BRIBE_WEI),
                uint96(1 ether),
                deadline,
                1,
                0
            );
            vm.expectRevert(
                abi.encodeWithSelector(
                    OasisAtomicRethBurnExecutor.InsufficientRethOut.selector, exactRethOut, 1 ether
                )
            );
            vm.prank(operator);
            executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, w0, highMinRethW1);
        }

        // 11. Unprofitable burn reverts even when executor holds pre-existing ETH balance.
        vm.deal(address(executor), 5 ether);
        ekuboCore.setRethPriceWad(_RETH_BURN_RATE_WAD + 0.05 ether);
        vm.expectRevert();
        vm.prank(operator);
        executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, w0, w1);
        ekuboCore.setRethPriceWad(_DEX_PRICE_WAD);

        // 12. InsufficientNetEthAfterBribe (floor too high & bribe > grossProfit).
        {
            uint256 ethOwed = (uint256(exactRethOut) * _DEX_PRICE_WAD) / 1e18;
            uint256 grossProfit = reth.getEthValue(exactRethOut) - ethOwed;
            (, uint256 highFloorW1) = _packEkuboWords(
                exactRethOut,
                _EKUBO_SQRT_RATIO_LIMIT,
                uint64(_DEFAULT_BRIBE_WEI),
                exactRethOut,
                deadline,
                uint64(1 ether),
                0
            );
            vm.expectRevert(
                abi.encodeWithSelector(
                    OasisAtomicRethBurnExecutor.InsufficientNetEthAfterBribe.selector,
                    grossProfit,
                    _DEFAULT_BRIBE_WEI,
                    1 ether
                )
            );
            vm.prank(operator);
            executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, w0, highFloorW1);

            (uint256 hugeBribeW0, uint256 hugeBribeW1) = _packEkuboWords(
                uint96(0.01 ether),
                _EKUBO_SQRT_RATIO_LIMIT,
                uint64(0.05 ether),
                uint96(0.01 ether),
                deadline,
                0,
                0
            );
            vm.expectRevert();
            vm.prank(operator);
            executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, hugeBribeW0, hugeBribeW1);
        }

        // 13. Reverting coinbase -> BribeTransferFailed().
        {
            RevertingAtomicCoinbaseMock badCoinbase = new RevertingAtomicCoinbaseMock();
            vm.coinbase(address(badCoinbase));
            vm.expectRevert(OasisAtomicRethBurnExecutor.BribeTransferFailed.selector);
            vm.prank(operator);
            executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, w0, w1);
            vm.coinbase(coinbase);
        }

        // 14. Adversarial Ekubo callback failures: skipCallback, doubleCallback, shortReturn, flip.
        ekuboCore.setAdversarialFlags(true, false, false, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.CallbackNotInvoked.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, w0, w1);

        ekuboCore.setAdversarialFlags(false, true, false, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallback.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, w0, w1);

        ekuboCore.setAdversarialFlags(false, false, true, false);
        vm.expectRevert(
            abi.encodeWithSelector(OasisAtomicRethBurnExecutor.InvalidSwapReturnData.selector, 32)
        );
        vm.prank(operator);
        executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, w0, w1);

        ekuboCore.setAdversarialFlags(false, false, false, true);
        vm.expectRevert();
        vm.prank(operator);
        executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, w0, w1);
        ekuboCore.setAdversarialFlags(false, false, false, false);

        // 15. Reentrancy blocked via malicious Ekubo core (`ReentrantCall`) & malicious coinbase.
        {
            ReentrantPackedEkuboCoreMock evilEkubo =
                new ReentrantPackedEkuboCoreMock(_EKUBO_ETH_RETH_CONFIG, w0, w1);
            OasisAtomicRethBurnExecutor evilExec = new OasisAtomicRethBurnExecutor(
                address(reth),
                address(evilEkubo),
                address(v4Manager),
                owner,
                guardian,
                treasury,
                revenueSink
            );
            vm.prank(owner);
            evilExec.setOperator(operator, true);
            vm.expectRevert(OasisAtomicRethBurnExecutor.ReentrantCall.selector);
            vm.prank(operator);
            evilExec.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, w0, w1);
        }

        {
            ReentrantPackedCoinbaseMock evilCoinbase =
                new ReentrantPackedCoinbaseMock(executor, _EKUBO_ETH_RETH_CONFIG, w0, w1);
            vm.prank(owner);
            executor.setOperator(address(evilCoinbase), true);
            vm.coinbase(address(evilCoinbase));
            vm.expectRevert(OasisAtomicRethBurnExecutor.BribeTransferFailed.selector);
            vm.prank(operator);
            executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, w0, w1);
            vm.coinbase(coinbase);
        }
    }

    function testFuzz_executeAtomicBurnEkuboPacked_profitConservationAndParity(
        uint96 rawRethOut,
        uint64 rawPreBalance,
        uint48 rawBribe,
        uint32 rawSkipAhead
    ) public {
        uint96 rethOut = uint96(bound(uint256(rawRethOut), 0.001 ether, 25 ether));
        uint32 skipAhead = rawSkipAhead & 0x7fffffff;
        uint256 grossProfit;
        uint64 bribeWei;
        uint256 word0;
        uint256 word1;
        {
            uint256 ethOwed = (uint256(rethOut) * _DEX_PRICE_WAD) / 1e18;
            uint256 ethRedeemed = reth.getEthValue(rethOut);
            vm.assume(ethRedeemed > ethOwed);
            grossProfit = ethRedeemed - ethOwed;
            uint256 maxBribe = grossProfit < 0.05 ether ? grossProfit : 0.05 ether;
            bribeWei = uint64(bound(uint256(rawBribe), 0, maxBribe));
            uint64 minNet = uint64(
                grossProfit - bribeWei > type(uint64).max
                    ? type(uint64).max
                    : grossProfit - bribeWei
            );
            (word0, word1) = _packEkuboWords(
                rethOut,
                _EKUBO_SQRT_RATIO_LIMIT,
                bribeWei,
                rethOut,
                uint64(vm.getBlockTimestamp() + 60),
                minNet,
                skipAhead
            );
        }

        if (rawPreBalance > 0) {
            vm.deal(address(executor), uint256(rawPreBalance));
        }
        uint256 cbBefore = coinbase.balance;

        vm.prank(operator);
        (uint256 rethBurned, uint256 ethProfit) =
            executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, word0, word1);

        assertEq(rethBurned, rethOut);
        assertEq(ethProfit, grossProfit - bribeWei);
        assertEq(address(executor).balance, uint256(rawPreBalance) + ethProfit);
        assertEq(reth.balanceOf(address(executor)), 0);
        assertEq(coinbase.balance - cbBefore, bribeWei);

        bytes memory expectedSwap = abi.encodePacked(
            bytes4(0x00000000),
            abi.encode(address(0)),
            abi.encode(address(reth)),
            _EKUBO_ETH_RETH_CONFIG,
            _EKUBO_SQRT_RATIO_LIMIT,
            -int128(uint128(rethOut)),
            uint32((uint256(1) << 31) | uint256(skipAhead))
        );
        assertEq(ekuboCore.lastSwapCalldata(), expectedSwap);
    }

    function testFuzz_executeAtomicBurnEkuboPacked_reservedBitAlwaysReverts(
        uint256 rawWord0,
        uint256 rawWord1
    ) public {
        uint256 taintedWord1 = rawWord1 | (uint256(1) << 255);
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidPackedParams.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, rawWord0, taintedWord1);
    }

    function test_executeAtomicBurnEkuboPacked_gasSavingsVsStruct() public {
        uint96 exactRethOut = uint96(0.1 ether);
        uint64 deadline = uint64(vm.getBlockTimestamp() + 60);
        address[] memory none = new address[](0);

        // Prime steady-state nonzero executor & coinbase balances (matches mainnet steady state).
        OasisAtomicRethBurnExecutor.EkuboBurnParams memory primeParams =
            _ekuboParams(-int128(uint128(exactRethOut)), _DEFAULT_BRIBE_WEI, none);
        primeParams.deadline = deadline;
        primeParams.skipAhead = uint32(uint256(1) << 31);
        primeParams.minRethOut = exactRethOut;
        vm.prank(operator);
        executor.executeAtomicBurnEkubo(primeParams);

        uint256 snap = vm.snapshotState();

        // Measure 356B struct baseline.
        vm.revertToState(snap);
        vm.prank(operator);
        uint256 g0Struct = gasleft();
        (uint256 sReth,,, uint256 sProfit) = executor.executeAtomicBurnEkubo(primeParams);
        uint256 structCallGas = g0Struct - gasleft();
        uint256 structTxGas = IFrameGasVm(address(vm)).lastFrameGas().gasTotalUsed;

        // Measure 100B packed entrypoint on identical snapshot.
        vm.revertToState(snap);
        (uint256 w0, uint256 w1) = _packEkuboWords(
            exactRethOut,
            _EKUBO_SQRT_RATIO_LIMIT,
            uint64(_DEFAULT_BRIBE_WEI),
            exactRethOut,
            deadline,
            1,
            0
        );
        vm.prank(operator);
        uint256 g0Packed = gasleft();
        (uint256 pReth, uint256 pProfit) =
            executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, w0, w1);
        uint256 packedCallGas = g0Packed - gasleft();
        uint256 packedTxGas = IFrameGasVm(address(vm)).lastFrameGas().gasTotalUsed;

        assertEq(pReth, sReth);
        assertEq(pProfit, sProfit);
        assertLt(packedTxGas, structTxGas, "packed tx gas must beat struct tx gas");
        assertGt(structTxGas, packedTxGas + 2_000, "packed tx gas must save > 2k vs struct");
        assertLt(packedCallGas, structCallGas, "packed call gas must beat struct call gas");

        console2.log(
            string.concat(
                "Ekubo 0d structTxGas=",
                vm.toString(structTxGas),
                " packedTxGas=",
                vm.toString(packedTxGas),
                " txGasSaved=",
                vm.toString(structTxGas - packedTxGas)
            )
        );
        console2.log(
            string.concat(
                "Ekubo 0d structCallGas=",
                vm.toString(structCallGas),
                " packedCallGas=",
                vm.toString(packedCallGas),
                " callGasSaved=",
                vm.toString(structCallGas - packedCallGas)
            )
        );
    }

    // -------------------------------------------------------------------------
    // Wave 41: Fixed-width 164B packed hookless wstETH two-hop atomic burn tests
    // -------------------------------------------------------------------------

    struct TwoHopPackInput {
        address intermediateToken;
        uint24 uniV4Fee;
        uint24 uniV4TickSpacing;
        uint32 ekuboSkipAhead;
        uint96 rethOut;
        uint96 ekuboSqrtRatioLimit;
        uint64 bribeWei;
        uint96 maxEthOwed;
        uint96 minRethOut;
        uint64 deadline;
        uint160 uniV4SqrtPriceLimitX96;
        uint64 minNetEthAfterBribe;
    }

    function _packWstethTwoHopWords(TwoHopPackInput memory p)
        private
        pure
        returns (uint256 word0, uint256 word1, uint256 word2, uint256 word3)
    {
        require(p.ekuboSkipAhead <= 0x7fffffff, "SKIP_AHEAD_OVERFLOW");
        word0 = uint256(uint160(p.intermediateToken)) | (uint256(p.uniV4Fee) << 160)
            | (uint256(p.uniV4TickSpacing) << 184) | (uint256(p.ekuboSkipAhead) << 208);
        word1 = uint256(p.rethOut) | (uint256(p.ekuboSqrtRatioLimit) << 96)
            | (uint256(p.bribeWei) << 192);
        word2 = uint256(p.maxEthOwed) | (uint256(p.minRethOut) << 96) | (uint256(p.deadline) << 192);
        word3 = uint256(p.uniV4SqrtPriceLimitX96) | (uint256(p.minNetEthAfterBribe) << 160);
    }

    function _defaultTwoHopPackInput(uint96 rethOut, uint96 maxEthOwed, uint64 bribeWei)
        private
        view
        returns (TwoHopPackInput memory)
    {
        return TwoHopPackInput({
            intermediateToken: address(wsteth),
            uniV4Fee: _UNIV4_TWOHOP_FEE,
            // Positive tick spacing (`1`).
            // forge-lint: disable-next-line(unsafe-typecast)
            uniV4TickSpacing: uint24(_UNIV4_TWOHOP_TICK_SPACING),
            ekuboSkipAhead: 0,
            rethOut: rethOut,
            ekuboSqrtRatioLimit: _EKUBO_SQRT_RATIO_LIMIT,
            bribeWei: bribeWei,
            maxEthOwed: maxEthOwed,
            minRethOut: rethOut,
            deadline: uint64(vm.getBlockTimestamp() + 60),
            uniV4SqrtPriceLimitX96: TickMath.MIN_SQRT_PRICE + 1,
            minNetEthAfterBribe: 1
        });
    }

    function _runTwoHopStructBaseline(
        OasisAtomicRethBurnExecutor.WstethTwoHopBurnParams memory params
    ) private returns (PackedParityBaseline memory out) {
        uint256 cbBefore = coinbase.balance;
        vm.prank(operator);
        (uint256 r, uint256 owed, uint256 redeemed, uint256 profit) =
            executor.executeAtomicBurnWstethTwoHop(params);
        assertEq(profit, redeemed - owed - params.bribeWei);
        out = PackedParityBaseline({
            rethBurned: r,
            netProfit: profit,
            execBalance: address(executor).balance,
            coinbaseGain: coinbase.balance - cbBefore,
            swapHash: keccak256(ekuboCore.lastSwapCalldata()),
            withdrawHash: keccak256(ekuboCore.lastWithdrawCalldata())
        });
    }

    function test_executeAtomicBurnWstethTwoHopPacked_wireCalldataAndParityWithStruct() public {
        assertEq(
            OasisAtomicRethBurnExecutor.executeAtomicBurnWstethTwoHopPacked.selector,
            bytes4(
                keccak256(
                    "executeAtomicBurnWstethTwoHopPacked(bytes32,uint256,uint256,uint256,uint256)"
                )
            )
        );

        uint96 exactRethOut = uint96(0.5 ether);
        uint32 skipAhead = 7;
        uint64 deadline = uint64(vm.getBlockTimestamp() + 60);

        TwoHopPackInput memory pin =
            _defaultTwoHopPackInput(exactRethOut, uint96(2 ether), uint64(_DEFAULT_BRIBE_WEI));
        pin.ekuboSkipAhead = skipAhead;
        pin.deadline = deadline;
        uint256[4] memory w = _packWstethTwoHopWordsArray(pin);

        assertEq(
            abi.encodeCall(
                OasisAtomicRethBurnExecutor.executeAtomicBurnWstethTwoHopPacked,
                (_EKUBO_ETH_WSTETH_CONFIG, w[0], w[1], w[2], w[3])
            )
            .length,
            164,
            "packed two-hop calldata must be exactly 164 B"
        );

        OasisAtomicRethBurnExecutor.WstethTwoHopBurnParams memory structParams =
            _twoHopParams(exactRethOut, 2 ether, _DEFAULT_BRIBE_WEI, new address[](0));
        structParams.deadline = deadline;
        structParams.ekuboSkipAhead = skipAhead;
        structParams.minRethOut = exactRethOut;
        assertEq(
            abi.encodeCall(
                OasisAtomicRethBurnExecutor.executeAtomicBurnWstethTwoHop, (structParams)
            )
            .length,
            580
        );

        uint256 snap = vm.snapshotState();
        PackedParityBaseline memory base = _runTwoHopStructBaseline(structParams);

        vm.revertToState(snap);
        uint256 cbBeforePacked = coinbase.balance;
        vm.prank(operator);
        (uint256 packedReth, uint256 packedNetProfit) = executor.executeAtomicBurnWstethTwoHopPacked(
            _EKUBO_ETH_WSTETH_CONFIG, w[0], w[1], w[2], w[3]
        );

        assertEq(packedReth, base.rethBurned);
        assertEq(packedReth, exactRethOut);
        assertEq(packedNetProfit, base.netProfit);
        assertEq(address(executor).balance, base.execBalance);
        assertEq(reth.balanceOf(address(executor)), 0);
        assertEq(wsteth.balanceOf(address(executor)), 0);
        assertEq(coinbase.balance - cbBeforePacked, base.coinbaseGain);
        assertEq(keccak256(ekuboCore.lastSwapCalldata()), base.swapHash);
        assertEq(keccak256(ekuboCore.lastWithdrawCalldata()), base.withdrawHash);
    }

    function test_executeAtomicBurnWstethTwoHopPacked_ownerFallbackZeroBribeAndConsecutiveCalls()
        public
    {
        uint96 exactRethOut = uint96(0.25 ether);
        {
            uint256[4] memory w = _packWstethTwoHopWordsArray(
                _defaultTwoHopPackInput(exactRethOut, uint96(2 ether), 0)
            );
            uint256 cbBeforeOwner = coinbase.balance;
            vm.prank(owner);
            (uint256 ownerReth, uint256 ownerProfit) = executor.executeAtomicBurnWstethTwoHopPacked(
                _EKUBO_ETH_WSTETH_CONFIG, w[0], w[1], w[2], w[3]
            );
            assertEq(ownerReth, exactRethOut);
            assertGt(ownerProfit, 0);
            assertEq(coinbase.balance, cbBeforeOwner);
            assertEq(reth.balanceOf(address(executor)), 0);
            assertEq(wsteth.balanceOf(address(executor)), 0);
        }

        // Follow immediately with struct two-hop AND packed Ekubo in same tx: zero transient leak.
        {
            OasisAtomicRethBurnExecutor.WstethTwoHopBurnParams memory structParams =
                _twoHopParams(exactRethOut, 2 ether, _DEFAULT_BRIBE_WEI, new address[](0));
            vm.prank(operator);
            (uint256 structReth,,, uint256 structProfit) =
                executor.executeAtomicBurnWstethTwoHop(structParams);
            assertEq(structReth, exactRethOut);
            assertGt(structProfit, 0);
        }

        {
            (uint256 ekW0, uint256 ekW1) = _packEkuboWords(
                exactRethOut,
                _EKUBO_SQRT_RATIO_LIMIT,
                uint64(_DEFAULT_BRIBE_WEI),
                exactRethOut,
                uint64(vm.getBlockTimestamp() + 60),
                1,
                0
            );
            vm.prank(operator);
            (uint256 ekReth, uint256 ekProfit) =
                executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, ekW0, ekW1);
            assertEq(ekReth, exactRethOut);
            assertGt(ekProfit, 0);
            assertEq(reth.balanceOf(address(executor)), 0);
            assertEq(wsteth.balanceOf(address(executor)), 0);
        }
    }

    function _cloneTwoHopPackInput(TwoHopPackInput memory s)
        private
        pure
        returns (TwoHopPackInput memory)
    {
        return TwoHopPackInput({
            intermediateToken: s.intermediateToken,
            uniV4Fee: s.uniV4Fee,
            uniV4TickSpacing: s.uniV4TickSpacing,
            ekuboSkipAhead: s.ekuboSkipAhead,
            rethOut: s.rethOut,
            ekuboSqrtRatioLimit: s.ekuboSqrtRatioLimit,
            bribeWei: s.bribeWei,
            maxEthOwed: s.maxEthOwed,
            minRethOut: s.minRethOut,
            deadline: s.deadline,
            uniV4SqrtPriceLimitX96: s.uniV4SqrtPriceLimitX96,
            minNetEthAfterBribe: s.minNetEthAfterBribe
        });
    }

    function _assertTwoHopPackedReservedAndHotPathGuards(
        uint256[4] memory w,
        TwoHopPackInput memory baseIn
    ) private {
        // 1. Unauthorized caller.
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnauthorizedOperator.selector, attacker
            )
        );
        vm.prank(attacker);
        executor.executeAtomicBurnWstethTwoHopPacked(
            _EKUBO_ETH_WSTETH_CONFIG, w[0], w[1], w[2], w[3]
        );

        // 2. Paused executor.
        vm.prank(guardian);
        executor.setPaused(true);
        vm.expectRevert(OasisAtomicRethBurnExecutor.ExecutorPaused.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHopPacked(
            _EKUBO_ETH_WSTETH_CONFIG, w[0], w[1], w[2], w[3]
        );
        vm.prank(owner);
        executor.setPaused(false);

        // 3. Reserved bits in word0[239..255] and word3[224..255] -> InvalidPackedParams().
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidPackedParams.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHopPacked(
            _EKUBO_ETH_WSTETH_CONFIG, w[0] | (uint256(1) << 239), w[1], w[2], w[3]
        );
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidPackedParams.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHopPacked(
            _EKUBO_ETH_WSTETH_CONFIG, w[0] | (uint256(1) << 255), w[1], w[2], w[3]
        );
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidPackedParams.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHopPacked(
            _EKUBO_ETH_WSTETH_CONFIG, w[0], w[1], w[2], w[3] | (uint256(1) << 224)
        );
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidPackedParams.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHopPacked(
            _EKUBO_ETH_WSTETH_CONFIG, w[0], w[1], w[2], w[3] | (uint256(1) << 255)
        );

        // 4. Expired deadline.
        {
            TwoHopPackInput memory expIn = _cloneTwoHopPackInput(baseIn);
            expIn.deadline = uint64(vm.getBlockTimestamp() - 1);
            uint256[4] memory ew = _packWstethTwoHopWordsArray(expIn);
            vm.expectRevert(
                abi.encodeWithSelector(
                    OasisAtomicRethBurnExecutor.DeadlinePassed.selector, expIn.deadline
                )
            );
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked(
                _EKUBO_ETH_WSTETH_CONFIG, ew[0], ew[1], ew[2], ew[3]
            );
        }

        // 5. Bribe exceeds cap.
        {
            TwoHopPackInput memory capIn = _cloneTwoHopPackInput(baseIn);
            capIn.bribeWei = uint64(0.05 ether + 1);
            uint256[4] memory cw = _packWstethTwoHopWordsArray(capIn);
            vm.expectRevert(
                abi.encodeWithSelector(
                    OasisAtomicRethBurnExecutor.BribeExceedsCap.selector, capIn.bribeWei, 0.05 ether
                )
            );
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked(
                _EKUBO_ETH_WSTETH_CONFIG, cw[0], cw[1], cw[2], cw[3]
            );
        }

        // 6. Zero amounts: rethOut, maxEthOwed, minRethOut.
        {
            TwoHopPackInput memory zIn = _cloneTwoHopPackInput(baseIn);
            zIn.rethOut = 0;
            uint256[4] memory zw = _packWstethTwoHopWordsArray(zIn);
            vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAmount.selector);
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked(
                _EKUBO_ETH_WSTETH_CONFIG, zw[0], zw[1], zw[2], zw[3]
            );

            zIn = _cloneTwoHopPackInput(baseIn);
            zIn.maxEthOwed = 0;
            zw = _packWstethTwoHopWordsArray(zIn);
            vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAmount.selector);
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked(
                _EKUBO_ETH_WSTETH_CONFIG, zw[0], zw[1], zw[2], zw[3]
            );

            zIn = _cloneTwoHopPackInput(baseIn);
            zIn.minRethOut = 0;
            zw = _packWstethTwoHopWordsArray(zIn);
            vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAmount.selector);
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked(
                _EKUBO_ETH_WSTETH_CONFIG, zw[0], zw[1], zw[2], zw[3]
            );
        }
    }

    function _assertTwoHopPackedPoolAndLimitGuards(
        uint256[4] memory w,
        TwoHopPackInput memory baseIn
    ) private {
        // 7. Invalid intermediateToken (zero, == rETH, > rETH).
        address[3] memory badTokens =
            [address(0), address(reth), address(uint160(address(reth)) + 1)];
        for (uint256 i = 0; i < 3; ++i) {
            TwoHopPackInput memory badIn = _cloneTwoHopPackInput(baseIn);
            badIn.intermediateToken = badTokens[i];
            uint256[4] memory bw = _packWstethTwoHopWordsArray(badIn);
            vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked(
                _EKUBO_ETH_WSTETH_CONFIG, bw[0], bw[1], bw[2], bw[3]
            );
        }

        // 8. Invalid uniV4Fee (> 1_000_000) & invalid uniV4TickSpacing (0, 32768, 0x800000).
        {
            TwoHopPackInput memory badIn = _cloneTwoHopPackInput(baseIn);
            badIn.uniV4Fee = 1_000_001;
            uint256[4] memory bw = _packWstethTwoHopWordsArray(badIn);
            vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked(
                _EKUBO_ETH_WSTETH_CONFIG, bw[0], bw[1], bw[2], bw[3]
            );

            uint24[3] memory badSpacings = [uint24(0), uint24(32_768), uint24(0x800000)];
            for (uint256 i = 0; i < 3; ++i) {
                badIn = _cloneTwoHopPackInput(baseIn);
                badIn.uniV4TickSpacing = badSpacings[i];
                bw = _packWstethTwoHopWordsArray(badIn);
                vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
                vm.prank(operator);
                executor.executeAtomicBurnWstethTwoHopPacked(
                    _EKUBO_ETH_WSTETH_CONFIG, bw[0], bw[1], bw[2], bw[3]
                );
            }
        }

        // 9. Invalid UniV4 sqrtPriceLimitX96 (<= MIN or >= MAX).
        {
            TwoHopPackInput memory limIn = _cloneTwoHopPackInput(baseIn);
            limIn.uniV4SqrtPriceLimitX96 = TickMath.MIN_SQRT_PRICE;
            uint256[4] memory lw = _packWstethTwoHopWordsArray(limIn);
            vm.expectRevert(
                abi.encodeWithSelector(
                    OasisAtomicRethBurnExecutor.InvalidSqrtPriceLimit.selector,
                    TickMath.MIN_SQRT_PRICE
                )
            );
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked(
                _EKUBO_ETH_WSTETH_CONFIG, lw[0], lw[1], lw[2], lw[3]
            );

            limIn.uniV4SqrtPriceLimitX96 = TickMath.MAX_SQRT_PRICE;
            lw = _packWstethTwoHopWordsArray(limIn);
            vm.expectRevert(
                abi.encodeWithSelector(
                    OasisAtomicRethBurnExecutor.InvalidSqrtPriceLimit.selector,
                    TickMath.MAX_SQRT_PRICE
                )
            );
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked(
                _EKUBO_ETH_WSTETH_CONFIG, lw[0], lw[1], lw[2], lw[3]
            );
        }

        // 10. Unapproved UniV4 pool (different fee tier).
        {
            TwoHopPackInput memory altIn = _cloneTwoHopPackInput(baseIn);
            altIn.uniV4Fee = 500;
            PoolKey memory altKey = v4TwoHopPoolKey;
            altKey.fee = 500;
            uint256[4] memory aw = _packWstethTwoHopWordsArray(altIn);
            vm.expectRevert(
                abi.encodeWithSelector(
                    OasisAtomicRethBurnExecutor.UnapprovedUniV4Pool.selector,
                    keccak256(abi.encode(altKey))
                )
            );
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked(
                _EKUBO_ETH_WSTETH_CONFIG, aw[0], aw[1], aw[2], aw[3]
            );
        }

        // 11. Ekubo poolConfig checks (zero, non-zero extension, zero sqrtRatioLimit, unapproved).
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidPoolConfig.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHopPacked(bytes32(0), w[0], w[1], w[2], w[3]);

        {
            address badExt = address(0x1234567890AbcdEF1234567890aBcdef12345678);
            bytes32 badCfg = bytes32(uint256(uint160(badExt)) << 96) | _EKUBO_ETH_WSTETH_CONFIG;
            vm.expectRevert(
                abi.encodeWithSelector(
                    OasisAtomicRethBurnExecutor.DisallowedEkuboExtension.selector, badExt
                )
            );
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked(badCfg, w[0], w[1], w[2], w[3]);

            TwoHopPackInput memory zSqrtIn = _cloneTwoHopPackInput(baseIn);
            zSqrtIn.ekuboSqrtRatioLimit = 0;
            uint256[4] memory sw = _packWstethTwoHopWordsArray(zSqrtIn);
            vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroSqrtRatioLimit.selector);
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked(
                _EKUBO_ETH_WSTETH_CONFIG, sw[0], sw[1], sw[2], sw[3]
            );

            vm.expectRevert(
                abi.encodeWithSelector(
                    OasisAtomicRethBurnExecutor.UnapprovedEkuboTwoHopPool.selector,
                    keccak256(abi.encode(address(0), address(wsteth), _EKUBO_ETH_RETH_CONFIG))
                )
            );
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked(
                _EKUBO_ETH_RETH_CONFIG, w[0], w[1], w[2], w[3]
            );
        }
    }

    function test_executeAtomicBurnWstethTwoHopPacked_validationAndAdversarialGuards() public {
        uint96 exactRethOut = uint96(0.5 ether);
        TwoHopPackInput memory baseIn =
            _defaultTwoHopPackInput(exactRethOut, uint96(2 ether), uint64(_DEFAULT_BRIBE_WEI));
        uint256[4] memory w = _packWstethTwoHopWordsArray(baseIn);

        _assertTwoHopPackedReservedAndHotPathGuards(w, baseIn);
        _assertTwoHopPackedPoolAndLimitGuards(w, baseIn);

        // 12. Economic bounds: maxEthOwed, minRethOut, InsufficientNetEthAfterBribe, unprofitable.
        {
            TriQuote memory q =
                _probeTwoHopQuote(_twoHopParams(exactRethOut, 2 ether, 0, new address[](0)));
            TwoHopPackInput memory tightEth = _cloneTwoHopPackInput(baseIn);
            // q.ethOwed well within uint96.
            // forge-lint: disable-next-line(unsafe-typecast)
            tightEth.maxEthOwed = uint96(q.ethOwed - 1);
            uint256[4] memory tw = _packWstethTwoHopWordsArray(tightEth);
            vm.expectRevert(
                abi.encodeWithSelector(
                    OasisAtomicRethBurnExecutor.TwoHopEthOwedExceedsMax.selector,
                    q.ethOwed,
                    q.ethOwed - 1
                )
            );
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked(
                _EKUBO_ETH_WSTETH_CONFIG, tw[0], tw[1], tw[2], tw[3]
            );

            TwoHopPackInput memory highMin = _cloneTwoHopPackInput(baseIn);
            highMin.minRethOut = exactRethOut + 1;
            tw = _packWstethTwoHopWordsArray(highMin);
            vm.expectRevert(
                abi.encodeWithSelector(
                    OasisAtomicRethBurnExecutor.InsufficientRethOut.selector,
                    exactRethOut,
                    exactRethOut + 1
                )
            );
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked(
                _EKUBO_ETH_WSTETH_CONFIG, tw[0], tw[1], tw[2], tw[3]
            );

            TwoHopPackInput memory highFloor = _cloneTwoHopPackInput(baseIn);
            highFloor.minNetEthAfterBribe = uint64(1 ether);
            tw = _packWstethTwoHopWordsArray(highFloor);
            vm.expectRevert(
                abi.encodeWithSelector(
                    OasisAtomicRethBurnExecutor.InsufficientNetEthAfterBribe.selector,
                    q.grossProfit,
                    _DEFAULT_BRIBE_WEI,
                    1 ether
                )
            );
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked(
                _EKUBO_ETH_WSTETH_CONFIG, tw[0], tw[1], tw[2], tw[3]
            );
        }

        // Unprofitable burn reverts even with pre-existing ETH balance (principal protection).
        vm.deal(address(executor), 5 ether);
        ekuboCore.setTwoHopToken(address(wsteth), _WSTETH_ETH_PRICE_WAD + 0.15 ether);
        vm.expectRevert();
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHopPacked(
            _EKUBO_ETH_WSTETH_CONFIG, w[0], w[1], w[2], w[3]
        );
        ekuboCore.setTwoHopToken(address(wsteth), _WSTETH_ETH_PRICE_WAD);

        // 13. Reverting coinbase -> BribeTransferFailed().
        {
            RevertingAtomicCoinbaseMock badCoinbase = new RevertingAtomicCoinbaseMock();
            vm.coinbase(address(badCoinbase));
            vm.expectRevert(OasisAtomicRethBurnExecutor.BribeTransferFailed.selector);
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked(
                _EKUBO_ETH_WSTETH_CONFIG, w[0], w[1], w[2], w[3]
            );
            vm.coinbase(coinbase);
        }

        // 14. Adversarial Ekubo callbacks: skipCallback, doubleCallback, shortReturn, flipDeltas.
        ekuboCore.setAdversarialFlags(true, false, false, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.CallbackNotInvoked.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHopPacked(
            _EKUBO_ETH_WSTETH_CONFIG, w[0], w[1], w[2], w[3]
        );

        ekuboCore.setAdversarialFlags(false, true, false, false);
        vm.expectRevert(OasisAtomicRethBurnExecutor.UnexpectedCallback.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHopPacked(
            _EKUBO_ETH_WSTETH_CONFIG, w[0], w[1], w[2], w[3]
        );

        ekuboCore.setAdversarialFlags(false, false, true, false);
        vm.expectRevert(
            abi.encodeWithSelector(OasisAtomicRethBurnExecutor.InvalidSwapReturnData.selector, 32)
        );
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHopPacked(
            _EKUBO_ETH_WSTETH_CONFIG, w[0], w[1], w[2], w[3]
        );

        ekuboCore.setAdversarialFlags(false, false, false, true);
        vm.expectRevert();
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHopPacked(
            _EKUBO_ETH_WSTETH_CONFIG, w[0], w[1], w[2], w[3]
        );
        ekuboCore.setAdversarialFlags(false, false, false, false);

        // 15. Reentrancy blocked via malicious Ekubo core (`ReentrantCall`) & malicious coinbase.
        {
            ReentrantPackedTwoHopEkuboCoreMock evilEkubo = new ReentrantPackedTwoHopEkuboCoreMock(
                _EKUBO_ETH_WSTETH_CONFIG, w[0], w[1], w[2], w[3]
            );
            OasisAtomicRethBurnExecutor evilExec = new OasisAtomicRethBurnExecutor(
                address(reth),
                address(evilEkubo),
                address(v4Manager),
                owner,
                guardian,
                treasury,
                revenueSink
            );
            vm.startPrank(owner);
            evilExec.setOperator(operator, true);
            evilExec.setApprovedEkuboTwoHopPool(address(wsteth), _EKUBO_ETH_WSTETH_CONFIG, true);
            evilExec.setApprovedUniV4Pool(v4TwoHopPoolKey, true);
            vm.stopPrank();
            vm.expectRevert(OasisAtomicRethBurnExecutor.ReentrantCall.selector);
            vm.prank(operator);
            evilExec.executeAtomicBurnWstethTwoHopPacked(
                _EKUBO_ETH_WSTETH_CONFIG, w[0], w[1], w[2], w[3]
            );
        }

        {
            ReentrantPackedTwoHopCoinbaseMock evilCoinbase = new ReentrantPackedTwoHopCoinbaseMock(
                executor, _EKUBO_ETH_WSTETH_CONFIG, w[0], w[1], w[2], w[3]
            );
            vm.prank(owner);
            executor.setOperator(address(evilCoinbase), true);
            vm.coinbase(address(evilCoinbase));
            vm.expectRevert(OasisAtomicRethBurnExecutor.BribeTransferFailed.selector);
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked(
                _EKUBO_ETH_WSTETH_CONFIG, w[0], w[1], w[2], w[3]
            );
            vm.coinbase(coinbase);
        }
    }

    function _packWstethTwoHopWordsArray(TwoHopPackInput memory p)
        private
        pure
        returns (uint256[4] memory words)
    {
        (words[0], words[1], words[2], words[3]) = _packWstethTwoHopWords(p);
    }

    function testFuzz_executeAtomicBurnWstethTwoHopPacked_profitConservationAndParity(
        uint96 rawRethOut,
        uint64 rawPreBalance,
        uint48 rawBribe,
        uint32 rawSkipAhead
    ) public {
        uint256[4] memory words;
        uint256 expectedRethOut;
        uint256 expectedProfit;
        uint64 bribeWei;
        {
            uint96 rethOut = uint96(bound(uint256(rawRethOut), 0.01 ether, 5 ether));
            TriQuote memory q =
                _probeTwoHopQuote(_twoHopParams(rethOut, 10 ether, 0, new address[](0)));
            assertEq(q.rethOut, rethOut);
            assertGt(q.grossProfit, 0);

            uint256 maxBribe = q.grossProfit < 0.05 ether ? q.grossProfit : 0.05 ether;
            bribeWei = uint64(bound(uint256(rawBribe), 0, maxBribe));
            expectedRethOut = q.rethOut;
            expectedProfit = q.grossProfit - bribeWei;

            TwoHopPackInput memory pin =
                _defaultTwoHopPackInput(rethOut, uint96(q.ethOwed), bribeWei);
            pin.ekuboSkipAhead = rawSkipAhead & 0x7fffffff;
            pin.minNetEthAfterBribe =
                uint64(expectedProfit > type(uint64).max ? type(uint64).max : expectedProfit);
            words = _packWstethTwoHopWordsArray(pin);
        }

        if (rawPreBalance > 0) {
            vm.deal(address(executor), uint256(rawPreBalance));
        }
        uint256 cbBefore = coinbase.balance;

        vm.prank(operator);
        (uint256 rethBurned, uint256 ethProfit) = executor.executeAtomicBurnWstethTwoHopPacked(
            _EKUBO_ETH_WSTETH_CONFIG, words[0], words[1], words[2], words[3]
        );

        assertEq(rethBurned, expectedRethOut);
        assertEq(ethProfit, expectedProfit);
        assertEq(address(executor).balance, uint256(rawPreBalance) + ethProfit);
        assertEq(reth.balanceOf(address(executor)), 0);
        assertEq(wsteth.balanceOf(address(executor)), 0);
        assertEq(coinbase.balance - cbBefore, bribeWei);
    }

    function testFuzz_executeAtomicBurnWstethTwoHopPacked_reservedBitsAlwaysRevert(
        uint256 rawWord0,
        uint256 rawWord1,
        uint256 rawWord2,
        uint256 rawWord3,
        bool taintWord0,
        uint8 rawBitIdx
    ) public {
        uint256 w0 = rawWord0;
        uint256 w3 = rawWord3;
        if (taintWord0) {
            uint256 shift = 239 + (uint256(rawBitIdx) % 17);
            w0 |= uint256(1) << shift;
        } else {
            uint256 shift = 224 + (uint256(rawBitIdx) % 32);
            w3 |= uint256(1) << shift;
        }
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidPackedParams.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHopPacked(
            _EKUBO_ETH_WSTETH_CONFIG, w0, rawWord1, rawWord2, w3
        );
    }

    function test_executeAtomicBurnWstethTwoHopPacked_gasSavingsVsStruct() public {
        uint96 exactRethOut = uint96(0.1 ether);
        uint64 deadline = uint64(vm.getBlockTimestamp() + 60);

        // Prime steady-state nonzero executor & coinbase balances (matches mainnet steady state).
        OasisAtomicRethBurnExecutor.WstethTwoHopBurnParams memory primeParams =
            _twoHopParams(exactRethOut, 2 ether, _DEFAULT_BRIBE_WEI, new address[](0));
        primeParams.deadline = deadline;
        primeParams.minRethOut = exactRethOut;
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHop(primeParams);

        uint256 snap = vm.snapshotState();

        // Measure struct two-hop baseline.
        vm.revertToState(snap);
        vm.prank(operator);
        uint256 g0Struct = gasleft();
        (uint256 sReth,,, uint256 sProfit) = executor.executeAtomicBurnWstethTwoHop(primeParams);
        uint256 structCallGas = g0Struct - gasleft();
        uint256 structTxGas = IFrameGasVm(address(vm)).lastFrameGas().gasTotalUsed;

        // Measure 164B packed two-hop entrypoint on identical snapshot.
        vm.revertToState(snap);
        uint256[4] memory w;
        {
            TwoHopPackInput memory pin =
                _defaultTwoHopPackInput(exactRethOut, uint96(2 ether), uint64(_DEFAULT_BRIBE_WEI));
            pin.deadline = deadline;
            w = _packWstethTwoHopWordsArray(pin);
        }
        vm.prank(operator);
        uint256 g0Packed = gasleft();
        (uint256 pReth, uint256 pProfit) = executor.executeAtomicBurnWstethTwoHopPacked(
            _EKUBO_ETH_WSTETH_CONFIG, w[0], w[1], w[2], w[3]
        );
        uint256 packedCallGas = g0Packed - gasleft();
        uint256 packedTxGas = IFrameGasVm(address(vm)).lastFrameGas().gasTotalUsed;

        assertEq(pReth, sReth);
        assertEq(pProfit, sProfit);
        assertLt(packedTxGas, structTxGas, "packed two-hop tx gas must beat struct tx gas");
        assertGt(structTxGas, packedTxGas + 3_000, "packed two-hop must save > 3k tx gas");
        assertLt(packedCallGas, structCallGas, "packed two-hop call gas must beat struct call gas");

        console2.log(
            string.concat(
                "WstethTwoHop 0d structTxGas=",
                vm.toString(structTxGas),
                " packedTxGas=",
                vm.toString(packedTxGas),
                " txGasSaved=",
                vm.toString(structTxGas - packedTxGas)
            )
        );
        console2.log(
            string.concat(
                "WstethTwoHop 0d structCallGas=",
                vm.toString(structCallGas),
                " packedCallGas=",
                vm.toString(packedCallGas),
                " callGasSaved=",
                vm.toString(structCallGas - packedCallGas)
            )
        );
    }

    // -------------------------------------------------------------------------
    // Wave 43: Fixed-width 132B Ekubo 1d & 196B wstETH Two-Hop 1d packed tests
    // -------------------------------------------------------------------------

    function test_executeAtomicBurnEkuboPacked1_wireCalldataAndParityWithStruct() public {
        assertEq(IRocketMinipool.distributeBalance.selector, bytes4(0x54efc6e5));
        assertEq(
            OasisAtomicRethBurnExecutor.executeAtomicBurnEkuboPacked1.selector,
            bytes4(keccak256("executeAtomicBurnEkuboPacked1(bytes32,address,uint256,uint256)"))
        );
        assertEq(
            OasisAtomicRethBurnExecutor.executeAtomicBurnEkuboPacked1.selector, bytes4(0xe2ca5f76)
        );

        uint96 exactRethOut = uint96(0.5 ether);
        uint32 skipAhead = 7;
        uint64 deadline = uint64(vm.getBlockTimestamp() + 60);
        (uint256 word0, uint256 word1) = _packEkuboWords(
            exactRethOut,
            _EKUBO_SQRT_RATIO_LIMIT,
            uint64(_DEFAULT_BRIBE_WEI),
            exactRethOut,
            deadline,
            1,
            skipAhead
        );
        assertEq(
            abi.encodeCall(
                OasisAtomicRethBurnExecutor.executeAtomicBurnEkuboPacked1,
                (_EKUBO_ETH_RETH_CONFIG, address(mp1), word0, word1)
            )
            .length,
            132,
            "1d packed Ekubo calldata must be exactly 132 B"
        );

        // Leave rETH short of burn proceeds until mp1 distributes 0.5 ETH pre-burn reward.
        uint256 burnProceeds = reth.getEthValue(exactRethOut);
        vm.deal(address(reth), burnProceeds - 0.25 ether);
        mp1.setRewardBalance(0.5 ether);

        address[] memory oneMp = new address[](1);
        oneMp[0] = address(mp1);
        OasisAtomicRethBurnExecutor.EkuboBurnParams memory structParams =
            _ekuboParams(-int128(uint128(exactRethOut)), _DEFAULT_BRIBE_WEI, oneMp);
        structParams.deadline = deadline;
        structParams.skipAhead = uint32((uint256(1) << 31) | uint256(skipAhead));
        structParams.minRethOut = exactRethOut;
        assertEq(
            abi.encodeCall(OasisAtomicRethBurnExecutor.executeAtomicBurnEkubo, (structParams))
            .length,
            388
        );

        uint256 snap = vm.snapshotState();
        PackedParityBaseline memory base = _runEkuboStructBaseline(structParams);
        assertEq(mp1.rewardBalance(), 0, "struct 1d must distribute mp1");

        vm.revertToState(snap);
        uint256 cbBeforePacked = coinbase.balance;
        vm.prank(operator);
        (uint256 packedReth, uint256 packedNetProfit) = executor.executeAtomicBurnEkuboPacked1(
            _EKUBO_ETH_RETH_CONFIG, address(mp1), word0, word1
        );

        assertEq(packedReth, base.rethBurned);
        assertEq(packedReth, exactRethOut);
        assertEq(packedNetProfit, base.netProfit);
        assertEq(mp1.rewardBalance(), 0, "packed 1d must distribute mp1 before burn");
        assertEq(address(executor).balance, base.execBalance);
        assertEq(reth.balanceOf(address(executor)), 0);
        assertEq(coinbase.balance - cbBeforePacked, base.coinbaseGain);
        assertEq(keccak256(ekuboCore.lastSwapCalldata()), base.swapHash);
        assertEq(keccak256(ekuboCore.lastWithdrawCalldata()), base.withdrawHash);
        assertEq(
            ekuboCore.lastSwapCalldata(),
            _expectedEkuboExactOutSwapCalldata(exactRethOut, skipAhead)
        );
    }

    function test_executeAtomicBurnEkuboPacked1_ownerAllowlistOffZeroBribeAndConsecutiveCalls()
        public
    {
        uint64 deadline = uint64(vm.getBlockTimestamp() + 60);
        uint96 exactRethOut = uint96(0.25 ether);
        (uint256 w0, uint256 w1) = _packEkuboWords(
            exactRethOut, _EKUBO_SQRT_RATIO_LIMIT, 0, exactRethOut, deadline, 1, 0
        );

        // Owner fallback + zero bribe + mp1 distribution.
        mp1.setRewardBalance(0.2 ether);
        uint256 cbBefore = coinbase.balance;
        vm.prank(owner);
        (uint256 ownerReth, uint256 ownerProfit) =
            executor.executeAtomicBurnEkuboPacked1(_EKUBO_ETH_RETH_CONFIG, address(mp1), w0, w1);
        assertEq(ownerReth, exactRethOut);
        assertGt(ownerProfit, 0);
        assertEq(mp1.rewardBalance(), 0);
        assertEq(coinbase.balance, cbBefore);
        assertEq(reth.balanceOf(address(executor)), 0);

        // Allowlist OFF: non-allowlisted contract minipool succeeds, EOA minipool still reverts.
        MockAtomicRocketMinipool unapprovedMp = new MockAtomicRocketMinipool(payable(address(reth)));
        vm.deal(address(unapprovedMp), 2 ether);
        unapprovedMp.setRewardBalance(0.3 ether);

        vm.prank(owner);
        executor.setEnforceMinipoolAllowlist(false);

        vm.prank(operator);
        (uint256 openReth, uint256 openProfit) = executor.executeAtomicBurnEkuboPacked1(
            _EKUBO_ETH_RETH_CONFIG, address(unapprovedMp), w0, w1
        );
        assertEq(openReth, exactRethOut);
        assertGt(openProfit, 0);
        assertEq(unapprovedMp.rewardBalance(), 0);

        address eoaMinipool = makeAddr("eoaEkuboPacked1");
        vm.expectRevert();
        vm.prank(operator);
        executor.executeAtomicBurnEkuboPacked1(_EKUBO_ETH_RETH_CONFIG, eoaMinipool, w0, w1);

        // Consecutive 0d packed call in same tx: zero transient leakage.
        vm.prank(operator);
        (uint256 zeroReth, uint256 zeroProfit) =
            executor.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, w0, w1);
        assertEq(zeroReth, exactRethOut);
        assertGt(zeroProfit, 0);
        assertEq(reth.balanceOf(address(executor)), 0);
    }

    function _assertEkuboPacked1HotPathGuards(uint256 w0, uint256 w1, uint96 exactRethOut) private {
        // Unauthorized caller.
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnauthorizedOperator.selector, attacker
            )
        );
        vm.prank(attacker);
        executor.executeAtomicBurnEkuboPacked1(_EKUBO_ETH_RETH_CONFIG, address(mp1), w0, w1);

        // Paused executor.
        vm.prank(guardian);
        executor.setPaused(true);
        vm.expectRevert(OasisAtomicRethBurnExecutor.ExecutorPaused.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboPacked1(_EKUBO_ETH_RETH_CONFIG, address(mp1), w0, w1);
        vm.prank(owner);
        executor.setPaused(false);

        // Reserved bit 255 != 0 -> InvalidPackedParams().
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidPackedParams.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboPacked1(
            _EKUBO_ETH_RETH_CONFIG, address(mp1), w0, w1 | (uint256(1) << 255)
        );

        // Expired deadline.
        {
            uint64 expired = uint64(vm.getBlockTimestamp() - 1);
            (, uint256 expW1) = _packEkuboWords(
                exactRethOut,
                _EKUBO_SQRT_RATIO_LIMIT,
                uint64(_DEFAULT_BRIBE_WEI),
                exactRethOut,
                expired,
                1,
                0
            );
            vm.expectRevert(
                abi.encodeWithSelector(OasisAtomicRethBurnExecutor.DeadlinePassed.selector, expired)
            );
            vm.prank(operator);
            executor.executeAtomicBurnEkuboPacked1(_EKUBO_ETH_RETH_CONFIG, address(mp1), w0, expW1);
        }

        // Bribe exceeds cap.
        {
            uint64 overCap = uint64(0.05 ether + 1);
            (uint256 capW0,) = _packEkuboWords(
                exactRethOut,
                _EKUBO_SQRT_RATIO_LIMIT,
                overCap,
                exactRethOut,
                uint64(vm.getBlockTimestamp() + 60),
                1,
                0
            );
            vm.expectRevert(
                abi.encodeWithSelector(
                    OasisAtomicRethBurnExecutor.BribeExceedsCap.selector, overCap, 0.05 ether
                )
            );
            vm.prank(operator);
            executor.executeAtomicBurnEkuboPacked1(_EKUBO_ETH_RETH_CONFIG, address(mp1), capW0, w1);
        }
    }

    function test_executeAtomicBurnEkuboPacked1_validationMinipoolAndAdversarialGuards() public {
        uint96 exactRethOut = uint96(0.5 ether);
        uint64 deadline = uint64(vm.getBlockTimestamp() + 60);
        (uint256 w0, uint256 w1) = _packEkuboWords(
            exactRethOut,
            _EKUBO_SQRT_RATIO_LIMIT,
            uint64(_DEFAULT_BRIBE_WEI),
            exactRethOut,
            deadline,
            1,
            0
        );

        _assertEkuboPacked1HotPathGuards(w0, w1, exactRethOut);

        // ZeroAddress minipool.
        vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAddress.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboPacked1(_EKUBO_ETH_RETH_CONFIG, address(0), w0, w1);

        // UnapprovedMinipool when allowlist is enforced.
        address fakeMp = makeAddr("unapprovedEkuboMp");
        vm.expectRevert(
            abi.encodeWithSelector(OasisAtomicRethBurnExecutor.UnapprovedMinipool.selector, fakeMp)
        );
        vm.prank(operator);
        executor.executeAtomicBurnEkuboPacked1(_EKUBO_ETH_RETH_CONFIG, fakeMp, w0, w1);

        // EOA/empty-code minipool reverts even when allowlisted.
        vm.prank(owner);
        executor.setApprovedMinipool(fakeMp, true);
        vm.expectRevert();
        vm.prank(operator);
        executor.executeAtomicBurnEkuboPacked1(_EKUBO_ETH_RETH_CONFIG, fakeMp, w0, w1);

        // Reverting minipool bubbles exact custom error and preserves executor & rETH state.
        RevertingAtomicMinipoolMock revMp = new RevertingAtomicMinipoolMock();
        vm.prank(owner);
        executor.setApprovedMinipool(address(revMp), true);
        uint256 rethBalBefore = address(reth).balance;
        vm.expectRevert(
            abi.encodeWithSelector(
                RevertingAtomicMinipoolMock.CustomAtomicMinipoolFailure.selector, 777
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnEkuboPacked1(_EKUBO_ETH_RETH_CONFIG, address(revMp), w0, w1);
        assertEq(address(reth).balance, rethBalBefore);

        // Atomic rollback: mp1 distributes 0.4 ETH, then downstream coinbase failure OR
        // InsufficientNetEthAfterBribe rolls back mp1 atomically.
        mp1.setRewardBalance(0.4 ether);
        {
            RevertingAtomicCoinbaseMock badCoinbase = new RevertingAtomicCoinbaseMock();
            vm.coinbase(address(badCoinbase));
            vm.expectRevert(OasisAtomicRethBurnExecutor.BribeTransferFailed.selector);
            vm.prank(operator);
            executor.executeAtomicBurnEkuboPacked1(_EKUBO_ETH_RETH_CONFIG, address(mp1), w0, w1);
            vm.coinbase(coinbase);
        }
        assertEq(mp1.rewardBalance(), 0.4 ether, "mp1 distribution must roll back on bribe fail");
        assertEq(address(reth).balance, rethBalBefore);

        {
            (, uint256 highFloorW1) = _packEkuboWords(
                exactRethOut,
                _EKUBO_SQRT_RATIO_LIMIT,
                uint64(_DEFAULT_BRIBE_WEI),
                exactRethOut,
                deadline,
                uint64(1 ether),
                0
            );
            vm.expectRevert();
            vm.prank(operator);
            executor.executeAtomicBurnEkuboPacked1(
                _EKUBO_ETH_RETH_CONFIG, address(mp1), w0, highFloorW1
            );
        }
        assertEq(mp1.rewardBalance(), 0.4 ether, "mp1 distribution must roll back on profit floor");
        assertEq(address(reth).balance, rethBalBefore);

        // Malicious minipool attempting reentrancy into Packed (0d) & Packed1 (1d) -> ReentrantCall.
        for (uint8 mode = 0; mode < 2; ++mode) {
            ReentrantPacked1AtomicMinipoolMock evilMp = new ReentrantPacked1AtomicMinipoolMock(
                executor, _EKUBO_ETH_RETH_CONFIG, w0, w1, 0, 0, mode
            );
            vm.startPrank(owner);
            executor.setApprovedMinipool(address(evilMp), true);
            executor.setOperator(address(evilMp), true);
            vm.stopPrank();
            vm.expectRevert(OasisAtomicRethBurnExecutor.ReentrantCall.selector);
            vm.prank(operator);
            executor.executeAtomicBurnEkuboPacked1(_EKUBO_ETH_RETH_CONFIG, address(evilMp), w0, w1);
        }
    }

    function testFuzz_executeAtomicBurnEkuboPacked1_profitConservationAndMinipoolDistribution(
        uint96 rawRethOut,
        uint64 rawPreBalance,
        uint48 rawBribe,
        uint32 rawSkipAhead,
        uint64 rawReward
    ) public {
        uint96 rethOut = uint96(bound(uint256(rawRethOut), 0.001 ether, 25 ether));
        uint32 skipAhead = rawSkipAhead & 0x7fffffff;
        uint256 grossProfit;
        uint64 bribeWei;
        uint256 word0;
        uint256 word1;
        {
            uint256 ethOwed = (uint256(rethOut) * _DEX_PRICE_WAD) / 1e18;
            uint256 ethRedeemed = reth.getEthValue(rethOut);
            vm.assume(ethRedeemed > ethOwed);
            grossProfit = ethRedeemed - ethOwed;
            uint256 maxBribe = grossProfit < 0.05 ether ? grossProfit : 0.05 ether;
            bribeWei = uint64(bound(uint256(rawBribe), 0, maxBribe));
            uint64 minNet = uint64(
                grossProfit - bribeWei > type(uint64).max
                    ? type(uint64).max
                    : grossProfit - bribeWei
            );
            (word0, word1) = _packEkuboWords(
                rethOut,
                _EKUBO_SQRT_RATIO_LIMIT,
                bribeWei,
                rethOut,
                uint64(vm.getBlockTimestamp() + 60),
                minNet,
                skipAhead
            );
        }

        if (rawPreBalance > 0) {
            vm.deal(address(executor), uint256(rawPreBalance));
        }
        mp1.setRewardBalance(bound(uint256(rawReward), 0, 5 ether));
        uint256 cbBefore = coinbase.balance;

        vm.prank(operator);
        (uint256 rethBurned, uint256 ethProfit) = executor.executeAtomicBurnEkuboPacked1(
            _EKUBO_ETH_RETH_CONFIG, address(mp1), word0, word1
        );

        assertEq(rethBurned, rethOut);
        assertEq(ethProfit, grossProfit - bribeWei);
        assertEq(mp1.rewardBalance(), 0);
        assertEq(address(executor).balance, uint256(rawPreBalance) + ethProfit);
        assertEq(reth.balanceOf(address(executor)), 0);
        assertEq(coinbase.balance - cbBefore, bribeWei);
        assertEq(
            ekuboCore.lastSwapCalldata(), _expectedEkuboExactOutSwapCalldata(rethOut, skipAhead)
        );
    }

    function testFuzz_executeAtomicBurnEkuboPacked1_reservedBitAlwaysReverts(
        address rawMinipool,
        uint256 rawWord0,
        uint256 rawWord1
    ) public {
        uint256 taintedWord1 = rawWord1 | (uint256(1) << 255);
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidPackedParams.selector);
        vm.prank(operator);
        executor.executeAtomicBurnEkuboPacked1(
            _EKUBO_ETH_RETH_CONFIG, rawMinipool, rawWord0, taintedWord1
        );
    }

    struct PackedGasMeasurement {
        uint256 rethBurned;
        uint256 profit;
        uint256 callGas;
        uint256 txGas;
    }

    function test_executeAtomicBurnEkuboPacked1_gasSavingsVsStruct() public {
        uint96 exactRethOut = uint96(0.1 ether);
        uint64 deadline = uint64(vm.getBlockTimestamp() + 60);

        // Prime steady-state nonzero executor & coinbase balances (matches mainnet steady state).
        {
            OasisAtomicRethBurnExecutor.EkuboBurnParams memory primeParams =
                _ekuboParams(-int128(uint128(exactRethOut)), _DEFAULT_BRIBE_WEI, new address[](0));
            primeParams.deadline = deadline;
            primeParams.skipAhead = uint32(uint256(1) << 31);
            primeParams.minRethOut = exactRethOut;
            vm.prank(operator);
            executor.executeAtomicBurnEkubo(primeParams);
        }

        mp1.setRewardBalance(0.5 ether);
        uint256 snap = vm.snapshotState();

        PackedGasMeasurement memory sRes;
        {
            vm.revertToState(snap);
            address[] memory oneMp = new address[](1);
            oneMp[0] = address(mp1);
            OasisAtomicRethBurnExecutor.EkuboBurnParams memory struct1dParams =
                _ekuboParams(-int128(uint128(exactRethOut)), _DEFAULT_BRIBE_WEI, oneMp);
            struct1dParams.deadline = deadline;
            struct1dParams.skipAhead = uint32(uint256(1) << 31);
            struct1dParams.minRethOut = exactRethOut;
            vm.prank(operator);
            uint256 g0 = gasleft();
            (sRes.rethBurned,,, sRes.profit) = executor.executeAtomicBurnEkubo(struct1dParams);
            sRes.callGas = g0 - gasleft();
            sRes.txGas = IFrameGasVm(address(vm)).lastFrameGas().gasTotalUsed;
        }

        PackedGasMeasurement memory pRes;
        {
            vm.revertToState(snap);
            (uint256 w0, uint256 w1) = _packEkuboWords(
                exactRethOut,
                _EKUBO_SQRT_RATIO_LIMIT,
                uint64(_DEFAULT_BRIBE_WEI),
                exactRethOut,
                deadline,
                1,
                0
            );
            vm.prank(operator);
            uint256 g0 = gasleft();
            (pRes.rethBurned, pRes.profit) = executor.executeAtomicBurnEkuboPacked1(
                _EKUBO_ETH_RETH_CONFIG, address(mp1), w0, w1
            );
            pRes.callGas = g0 - gasleft();
            pRes.txGas = IFrameGasVm(address(vm)).lastFrameGas().gasTotalUsed;
        }

        assertEq(pRes.rethBurned, sRes.rethBurned);
        assertEq(pRes.profit, sRes.profit);
        assertLt(pRes.txGas, sRes.txGas, "1d packed Ekubo tx gas must beat 1d struct tx gas");
        assertGt(sRes.txGas, pRes.txGas + 2_000, "1d packed Ekubo must save > 2k tx gas");
        assertLt(
            pRes.callGas, sRes.callGas, "1d packed Ekubo call gas must beat 1d struct call gas"
        );

        console2.log(
            string.concat(
                "Ekubo 1d structTxGas=",
                vm.toString(sRes.txGas),
                " packedTxGas=",
                vm.toString(pRes.txGas),
                " txGasSaved=",
                vm.toString(sRes.txGas - pRes.txGas)
            )
        );
        console2.log(
            string.concat(
                "Ekubo 1d structCallGas=",
                vm.toString(sRes.callGas),
                " packedCallGas=",
                vm.toString(pRes.callGas),
                " callGasSaved=",
                vm.toString(sRes.callGas - pRes.callGas)
            )
        );
    }

    function test_executeAtomicBurnWstethTwoHopPacked1_wireCalldataAndParityWithStruct() public {
        assertEq(
            OasisAtomicRethBurnExecutor.executeAtomicBurnWstethTwoHopPacked1.selector,
            bytes4(
                keccak256(
                    "executeAtomicBurnWstethTwoHopPacked1(bytes32,address,uint256,uint256,uint256,uint256)"
                )
            )
        );
        assertEq(
            OasisAtomicRethBurnExecutor.executeAtomicBurnWstethTwoHopPacked1.selector,
            bytes4(0x1c477bc1)
        );

        uint96 exactRethOut = uint96(0.5 ether);
        uint32 skipAhead = 7;
        uint64 deadline = uint64(vm.getBlockTimestamp() + 60);

        TwoHopPackInput memory pin =
            _defaultTwoHopPackInput(exactRethOut, uint96(2 ether), uint64(_DEFAULT_BRIBE_WEI));
        pin.ekuboSkipAhead = skipAhead;
        pin.deadline = deadline;
        uint256[4] memory w = _packWstethTwoHopWordsArray(pin);

        assertEq(
            abi.encodeCall(
                OasisAtomicRethBurnExecutor.executeAtomicBurnWstethTwoHopPacked1,
                (_EKUBO_ETH_WSTETH_CONFIG, address(mp1), w[0], w[1], w[2], w[3])
            )
            .length,
            196,
            "1d packed two-hop calldata must be exactly 196 B"
        );

        // Leave rETH short of burn proceeds until mp1 distributes 0.5 ETH pre-burn reward.
        vm.deal(address(reth), reth.getEthValue(exactRethOut) - 0.25 ether);
        mp1.setRewardBalance(0.5 ether);

        PackedParityBaseline memory base;
        uint256 snap = vm.snapshotState();
        {
            address[] memory oneMp = new address[](1);
            oneMp[0] = address(mp1);
            OasisAtomicRethBurnExecutor.WstethTwoHopBurnParams memory structParams =
                _twoHopParams(exactRethOut, 2 ether, _DEFAULT_BRIBE_WEI, oneMp);
            structParams.deadline = deadline;
            structParams.ekuboSkipAhead = skipAhead;
            structParams.minRethOut = exactRethOut;
            assertEq(
                abi.encodeCall(
                    OasisAtomicRethBurnExecutor.executeAtomicBurnWstethTwoHop, (structParams)
                )
                .length,
                612
            );
            base = _runTwoHopStructBaseline(structParams);
            assertEq(mp1.rewardBalance(), 0, "struct 1d two-hop must distribute mp1");
        }

        vm.revertToState(snap);
        uint256 cbBeforePacked = coinbase.balance;
        vm.prank(operator);
        (uint256 packedReth, uint256 packedNetProfit) = executor.executeAtomicBurnWstethTwoHopPacked1(
            _EKUBO_ETH_WSTETH_CONFIG, address(mp1), w[0], w[1], w[2], w[3]
        );

        assertEq(packedReth, base.rethBurned);
        assertEq(packedReth, exactRethOut);
        assertEq(packedNetProfit, base.netProfit);
        assertEq(mp1.rewardBalance(), 0, "packed 1d two-hop must distribute mp1 before burn");
        assertEq(address(executor).balance, base.execBalance);
        assertEq(reth.balanceOf(address(executor)), 0);
        assertEq(wsteth.balanceOf(address(executor)), 0);
        assertEq(coinbase.balance - cbBeforePacked, base.coinbaseGain);
        assertEq(keccak256(ekuboCore.lastSwapCalldata()), base.swapHash);
        assertEq(keccak256(ekuboCore.lastWithdrawCalldata()), base.withdrawHash);
    }

    function test_executeAtomicBurnWstethTwoHopPacked1_allowlistOffSyncGriefingAndConsecutive()
        public
    {
        uint96 exactRethOut = uint96(0.25 ether);
        uint256[4] memory w = _packWstethTwoHopWordsArray(
            _defaultTwoHopPackInput(exactRethOut, uint96(2 ether), 0)
        );

        // Owner fallback + zero bribe + mp1 distribution.
        {
            mp1.setRewardBalance(0.2 ether);
            uint256 cbBefore = coinbase.balance;
            vm.prank(owner);
            (uint256 ownerReth, uint256 ownerProfit) = executor.executeAtomicBurnWstethTwoHopPacked1(
                _EKUBO_ETH_WSTETH_CONFIG, address(mp1), w[0], w[1], w[2], w[3]
            );
            assertEq(ownerReth, exactRethOut);
            assertGt(ownerProfit, 0);
            assertEq(mp1.rewardBalance(), 0);
            assertEq(coinbase.balance, cbBefore);
            assertEq(reth.balanceOf(address(executor)), 0);
            assertEq(wsteth.balanceOf(address(executor)), 0);
        }

        // Sync-griefing minipool calling PoolManager.sync(staleErc20) during distributeBalance.
        {
            SyncGriefingMinipoolMock syncGriefMp =
                new SyncGriefingMinipoolMock(v4Manager, address(reth));
            vm.prank(owner);
            executor.setApprovedMinipool(address(syncGriefMp), true);
            vm.prank(operator);
            (uint256 syncReth, uint256 syncProfit) = executor.executeAtomicBurnWstethTwoHopPacked1(
                _EKUBO_ETH_WSTETH_CONFIG, address(syncGriefMp), w[0], w[1], w[2], w[3]
            );
            assertEq(syncReth, exactRethOut);
            assertGt(syncProfit, 0);
            assertEq(reth.balanceOf(address(executor)), 0);
            assertEq(wsteth.balanceOf(address(executor)), 0);
        }

        // Allowlist OFF: non-allowlisted contract minipool succeeds, EOA minipool still reverts.
        {
            MockAtomicRocketMinipool unapprovedMp =
                new MockAtomicRocketMinipool(payable(address(reth)));
            vm.deal(address(unapprovedMp), 2 ether);
            unapprovedMp.setRewardBalance(0.3 ether);

            vm.prank(owner);
            executor.setEnforceMinipoolAllowlist(false);

            vm.prank(operator);
            (uint256 openReth, uint256 openProfit) = executor.executeAtomicBurnWstethTwoHopPacked1(
                _EKUBO_ETH_WSTETH_CONFIG, address(unapprovedMp), w[0], w[1], w[2], w[3]
            );
            assertEq(openReth, exactRethOut);
            assertGt(openProfit, 0);
            assertEq(unapprovedMp.rewardBalance(), 0);
        }

        {
            address eoaMinipool = makeAddr("eoaTwoHopPacked1");
            vm.expectRevert();
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked1(
                _EKUBO_ETH_WSTETH_CONFIG, eoaMinipool, w[0], w[1], w[2], w[3]
            );
        }

        // Consecutive 0d two-hop packed call in same tx: zero transient leakage.
        {
            vm.prank(operator);
            (uint256 zeroReth, uint256 zeroProfit) = executor.executeAtomicBurnWstethTwoHopPacked(
                _EKUBO_ETH_WSTETH_CONFIG, w[0], w[1], w[2], w[3]
            );
            assertEq(zeroReth, exactRethOut);
            assertGt(zeroProfit, 0);
            assertEq(reth.balanceOf(address(executor)), 0);
            assertEq(wsteth.balanceOf(address(executor)), 0);
        }
    }

    function _assertTwoHopPacked1HotPathAndTickGuards(
        uint256[4] memory w,
        TwoHopPackInput memory baseIn
    ) private {
        // Unauthorized caller.
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnauthorizedOperator.selector, attacker
            )
        );
        vm.prank(attacker);
        executor.executeAtomicBurnWstethTwoHopPacked1(
            _EKUBO_ETH_WSTETH_CONFIG, address(mp1), w[0], w[1], w[2], w[3]
        );

        // Paused executor.
        vm.prank(guardian);
        executor.setPaused(true);
        vm.expectRevert(OasisAtomicRethBurnExecutor.ExecutorPaused.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHopPacked1(
            _EKUBO_ETH_WSTETH_CONFIG, address(mp1), w[0], w[1], w[2], w[3]
        );
        vm.prank(owner);
        executor.setPaused(false);

        // Reserved bits in word0[239..255] and word3[224..255] -> InvalidPackedParams().
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidPackedParams.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHopPacked1(
            _EKUBO_ETH_WSTETH_CONFIG, address(mp1), w[0] | (uint256(1) << 239), w[1], w[2], w[3]
        );
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidPackedParams.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHopPacked1(
            _EKUBO_ETH_WSTETH_CONFIG, address(mp1), w[0], w[1], w[2], w[3] | (uint256(1) << 224)
        );

        // Tick spacing out of bounds (0, 32768).
        uint24[2] memory badSpacings = [uint24(0), uint24(32_768)];
        for (uint256 i = 0; i < 2; ++i) {
            TwoHopPackInput memory badIn = _cloneTwoHopPackInput(baseIn);
            badIn.uniV4TickSpacing = badSpacings[i];
            uint256[4] memory bw = _packWstethTwoHopWordsArray(badIn);
            vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidUniV4PoolKey.selector);
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked1(
                _EKUBO_ETH_WSTETH_CONFIG, address(mp1), bw[0], bw[1], bw[2], bw[3]
            );
        }

        // Expired deadline & bribe cap.
        {
            TwoHopPackInput memory expIn = _cloneTwoHopPackInput(baseIn);
            expIn.deadline = uint64(vm.getBlockTimestamp() - 1);
            uint256[4] memory ew = _packWstethTwoHopWordsArray(expIn);
            vm.expectRevert(
                abi.encodeWithSelector(
                    OasisAtomicRethBurnExecutor.DeadlinePassed.selector, expIn.deadline
                )
            );
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked1(
                _EKUBO_ETH_WSTETH_CONFIG, address(mp1), ew[0], ew[1], ew[2], ew[3]
            );

            TwoHopPackInput memory capIn = _cloneTwoHopPackInput(baseIn);
            capIn.bribeWei = uint64(0.05 ether + 1);
            uint256[4] memory cw = _packWstethTwoHopWordsArray(capIn);
            vm.expectRevert(
                abi.encodeWithSelector(
                    OasisAtomicRethBurnExecutor.BribeExceedsCap.selector, capIn.bribeWei, 0.05 ether
                )
            );
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked1(
                _EKUBO_ETH_WSTETH_CONFIG, address(mp1), cw[0], cw[1], cw[2], cw[3]
            );
        }
    }

    function test_executeAtomicBurnWstethTwoHopPacked1_validationMinipoolAndAdversarialGuards()
        public
    {
        uint96 exactRethOut = uint96(0.5 ether);
        TwoHopPackInput memory baseIn =
            _defaultTwoHopPackInput(exactRethOut, uint96(2 ether), uint64(_DEFAULT_BRIBE_WEI));
        uint256[4] memory w = _packWstethTwoHopWordsArray(baseIn);

        _assertTwoHopPacked1HotPathAndTickGuards(w, baseIn);

        // ZeroAddress minipool.
        vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAddress.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHopPacked1(
            _EKUBO_ETH_WSTETH_CONFIG, address(0), w[0], w[1], w[2], w[3]
        );

        // UnapprovedMinipool when allowlist is enforced.
        address fakeMp = makeAddr("unapprovedTwoHopMp");
        vm.expectRevert(
            abi.encodeWithSelector(OasisAtomicRethBurnExecutor.UnapprovedMinipool.selector, fakeMp)
        );
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHopPacked1(
            _EKUBO_ETH_WSTETH_CONFIG, fakeMp, w[0], w[1], w[2], w[3]
        );

        // EOA/empty-code minipool reverts even when allowlisted.
        vm.prank(owner);
        executor.setApprovedMinipool(fakeMp, true);
        vm.expectRevert();
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHopPacked1(
            _EKUBO_ETH_WSTETH_CONFIG, fakeMp, w[0], w[1], w[2], w[3]
        );

        // Reverting minipool bubbles exact custom error and preserves state.
        RevertingAtomicMinipoolMock revMp = new RevertingAtomicMinipoolMock();
        vm.prank(owner);
        executor.setApprovedMinipool(address(revMp), true);
        uint256 rethBalBefore = address(reth).balance;
        vm.expectRevert(
            abi.encodeWithSelector(
                RevertingAtomicMinipoolMock.CustomAtomicMinipoolFailure.selector, 777
            )
        );
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHopPacked1(
            _EKUBO_ETH_WSTETH_CONFIG, address(revMp), w[0], w[1], w[2], w[3]
        );
        assertEq(address(reth).balance, rethBalBefore);

        // Atomic rollback: mp1 distributes 0.4 ETH, then downstream coinbase failure OR
        // InsufficientNetEthAfterBribe rolls back mp1 atomically.
        mp1.setRewardBalance(0.4 ether);
        {
            RevertingAtomicCoinbaseMock badCoinbase = new RevertingAtomicCoinbaseMock();
            vm.coinbase(address(badCoinbase));
            vm.expectRevert(OasisAtomicRethBurnExecutor.BribeTransferFailed.selector);
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked1(
                _EKUBO_ETH_WSTETH_CONFIG, address(mp1), w[0], w[1], w[2], w[3]
            );
            vm.coinbase(coinbase);
        }
        assertEq(mp1.rewardBalance(), 0.4 ether, "mp1 distribution must roll back on bribe fail");
        assertEq(address(reth).balance, rethBalBefore);

        {
            TwoHopPackInput memory highFloorIn = _cloneTwoHopPackInput(baseIn);
            highFloorIn.minNetEthAfterBribe = uint64(1 ether);
            uint256[4] memory hfw = _packWstethTwoHopWordsArray(highFloorIn);
            vm.expectRevert();
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked1(
                _EKUBO_ETH_WSTETH_CONFIG, address(mp1), hfw[0], hfw[1], hfw[2], hfw[3]
            );
        }
        assertEq(mp1.rewardBalance(), 0.4 ether, "mp1 distribution must roll back on profit floor");
        assertEq(address(reth).balance, rethBalBefore);

        // Malicious minipool attempting reentrancy into TwoHopPacked (0d) & TwoHopPacked1 (1d).
        for (uint8 mode = 2; mode < 4; ++mode) {
            ReentrantPacked1AtomicMinipoolMock evilMp = new ReentrantPacked1AtomicMinipoolMock(
                executor, _EKUBO_ETH_WSTETH_CONFIG, w[0], w[1], w[2], w[3], mode
            );
            vm.startPrank(owner);
            executor.setApprovedMinipool(address(evilMp), true);
            executor.setOperator(address(evilMp), true);
            vm.stopPrank();
            vm.expectRevert(OasisAtomicRethBurnExecutor.ReentrantCall.selector);
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHopPacked1(
                _EKUBO_ETH_WSTETH_CONFIG, address(evilMp), w[0], w[1], w[2], w[3]
            );
        }
    }

    function testFuzz_executeAtomicBurnWstethTwoHopPacked1_profitConservationAndMinipool(
        uint96 rawRethOut,
        uint64 rawPreBalance,
        uint48 rawBribe,
        uint32 rawSkipAhead,
        uint64 rawReward
    ) public {
        uint256[4] memory words;
        uint256 expectedRethOut;
        uint256 expectedProfit;
        uint64 bribeWei;
        {
            uint96 rethOut = uint96(bound(uint256(rawRethOut), 0.01 ether, 5 ether));
            TriQuote memory q =
                _probeTwoHopQuote(_twoHopParams(rethOut, 10 ether, 0, new address[](0)));
            assertEq(q.rethOut, rethOut);
            assertGt(q.grossProfit, 0);

            uint256 maxBribe = q.grossProfit < 0.05 ether ? q.grossProfit : 0.05 ether;
            bribeWei = uint64(bound(uint256(rawBribe), 0, maxBribe));
            expectedRethOut = q.rethOut;
            expectedProfit = q.grossProfit - bribeWei;

            TwoHopPackInput memory pin =
                _defaultTwoHopPackInput(rethOut, uint96(q.ethOwed), bribeWei);
            pin.ekuboSkipAhead = rawSkipAhead & 0x7fffffff;
            pin.minNetEthAfterBribe =
                uint64(expectedProfit > type(uint64).max ? type(uint64).max : expectedProfit);
            words = _packWstethTwoHopWordsArray(pin);
        }

        if (rawPreBalance > 0) {
            vm.deal(address(executor), uint256(rawPreBalance));
        }
        mp1.setRewardBalance(bound(uint256(rawReward), 0, 5 ether));
        uint256 cbBefore = coinbase.balance;

        vm.prank(operator);
        (uint256 rethBurned, uint256 ethProfit) = executor.executeAtomicBurnWstethTwoHopPacked1(
            _EKUBO_ETH_WSTETH_CONFIG, address(mp1), words[0], words[1], words[2], words[3]
        );

        assertEq(rethBurned, expectedRethOut);
        assertEq(ethProfit, expectedProfit);
        assertEq(mp1.rewardBalance(), 0);
        assertEq(address(executor).balance, uint256(rawPreBalance) + ethProfit);
        assertEq(reth.balanceOf(address(executor)), 0);
        assertEq(wsteth.balanceOf(address(executor)), 0);
        assertEq(coinbase.balance - cbBefore, bribeWei);
    }

    function testFuzz_executeAtomicBurnWstethTwoHopPacked1_reservedBitsAlwaysRevert(
        address rawMinipool,
        uint256 rawWord0,
        uint256 rawWord1,
        uint256 rawWord2,
        uint256 rawWord3,
        bool taintWord0,
        uint8 rawBitIdx
    ) public {
        uint256 w0 = rawWord0;
        uint256 w3 = rawWord3;
        if (taintWord0) {
            uint256 shift = 239 + (uint256(rawBitIdx) % 17);
            w0 |= uint256(1) << shift;
        } else {
            uint256 shift = 224 + (uint256(rawBitIdx) % 32);
            w3 |= uint256(1) << shift;
        }
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidPackedParams.selector);
        vm.prank(operator);
        executor.executeAtomicBurnWstethTwoHopPacked1(
            _EKUBO_ETH_WSTETH_CONFIG, rawMinipool, w0, rawWord1, rawWord2, w3
        );
    }

    function test_executeAtomicBurnWstethTwoHopPacked1_gasSavingsVsStruct() public {
        uint96 exactRethOut = uint96(0.1 ether);
        uint64 deadline = uint64(vm.getBlockTimestamp() + 60);

        // Prime steady-state nonzero executor & coinbase balances (matches mainnet steady state).
        {
            OasisAtomicRethBurnExecutor.WstethTwoHopBurnParams memory primeParams =
                _twoHopParams(exactRethOut, 2 ether, _DEFAULT_BRIBE_WEI, new address[](0));
            primeParams.deadline = deadline;
            primeParams.minRethOut = exactRethOut;
            vm.prank(operator);
            executor.executeAtomicBurnWstethTwoHop(primeParams);
        }

        mp1.setRewardBalance(0.5 ether);
        uint256 snap = vm.snapshotState();

        PackedGasMeasurement memory sRes;
        {
            vm.revertToState(snap);
            address[] memory oneMp = new address[](1);
            oneMp[0] = address(mp1);
            OasisAtomicRethBurnExecutor.WstethTwoHopBurnParams memory struct1dParams =
                _twoHopParams(exactRethOut, 2 ether, _DEFAULT_BRIBE_WEI, oneMp);
            struct1dParams.deadline = deadline;
            struct1dParams.minRethOut = exactRethOut;
            vm.prank(operator);
            uint256 g0 = gasleft();
            (sRes.rethBurned,,, sRes.profit) =
                executor.executeAtomicBurnWstethTwoHop(struct1dParams);
            sRes.callGas = g0 - gasleft();
            sRes.txGas = IFrameGasVm(address(vm)).lastFrameGas().gasTotalUsed;
        }

        PackedGasMeasurement memory pRes;
        {
            vm.revertToState(snap);
            TwoHopPackInput memory pin =
                _defaultTwoHopPackInput(exactRethOut, uint96(2 ether), uint64(_DEFAULT_BRIBE_WEI));
            pin.deadline = deadline;
            uint256[4] memory w = _packWstethTwoHopWordsArray(pin);
            vm.prank(operator);
            uint256 g0 = gasleft();
            (pRes.rethBurned, pRes.profit) = executor.executeAtomicBurnWstethTwoHopPacked1(
                _EKUBO_ETH_WSTETH_CONFIG, address(mp1), w[0], w[1], w[2], w[3]
            );
            pRes.callGas = g0 - gasleft();
            pRes.txGas = IFrameGasVm(address(vm)).lastFrameGas().gasTotalUsed;
        }

        assertEq(pRes.rethBurned, sRes.rethBurned);
        assertEq(pRes.profit, sRes.profit);
        assertLt(pRes.txGas, sRes.txGas, "1d packed two-hop tx gas must beat 1d struct tx gas");
        assertGt(sRes.txGas, pRes.txGas + 3_000, "1d packed two-hop must save > 3k tx gas");
        assertLt(
            pRes.callGas, sRes.callGas, "1d packed two-hop call gas must beat 1d struct call gas"
        );

        console2.log(
            string.concat(
                "WstethTwoHop 1d structTxGas=",
                vm.toString(sRes.txGas),
                " packedTxGas=",
                vm.toString(pRes.txGas),
                " txGasSaved=",
                vm.toString(sRes.txGas - pRes.txGas)
            )
        );
        console2.log(
            string.concat(
                "WstethTwoHop 1d structCallGas=",
                vm.toString(sRes.callGas),
                " packedCallGas=",
                vm.toString(pRes.callGas),
                " callGasSaved=",
                vm.toString(sRes.callGas - pRes.callGas)
            )
        );
    }

    uint256 private constant _HOT_CONFIG_SLOT = 2;
    uint256 private constant _APPROVED_MINIPOOLS_SLOT = 5;
    address private constant _ROCKET_MEGAPOOL_IMPL = 0x1B389D76a04d01026c5f5B0a125D4CCF26F9cd51;

    function _megapoolProxyCode() private pure returns (bytes memory) {
        return abi.encodePacked(
            bytes10(0x363d3d373d3d3d363d73),
            _ROCKET_MEGAPOOL_IMPL,
            bytes15(0x5af43d82803e903d91602b57fd5bf3)
        );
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

    function _containsSlot(bytes32[] memory slots, bytes32 target) private pure returns (bool) {
        for (uint256 i = 0; i < slots.length; ++i) {
            if (slots[i] == target) return true;
        }
        return false;
    }

    function _installRealAtomicMegapoolProxy(string memory label, uint256 rewardWei)
        private
        returns (address proxy)
    {
        if (_ROCKET_MEGAPOOL_IMPL.code.length == 0) {
            MockAtomicRocketMegapoolImpl impl =
                new MockAtomicRocketMegapoolImpl(payable(address(reth)));
            vm.etch(_ROCKET_MEGAPOOL_IMPL, address(impl).code);
        }
        proxy = makeAddr(label);
        vm.etch(proxy, _megapoolProxyCode());
        vm.deal(proxy, rewardWei + 1 ether);
        vm.store(proxy, bytes32(uint256(0)), bytes32(rewardWei));
    }

    function _deployPatchedCanonicalAtomicExecutor(
        bytes32 v3Hash,
        bytes32 legacyHash,
        bytes32 nodeDistributorHash
    ) private returns (OasisAtomicRethBurnExecutor patchedExec) {
        patchedExec = new OasisAtomicRethBurnExecutor(
            address(reth),
            address(ekuboCore),
            address(v4Manager),
            owner,
            guardian,
            treasury,
            revenueSink
        );
        vm.startPrank(owner);
        patchedExec.setOperator(operator, true);
        patchedExec.setApprovedUniV3Pool(address(v3Pool), address(weth));
        patchedExec.setApprovedEkuboTwoHopPool(address(wsteth), _EKUBO_ETH_WSTETH_CONFIG, true);
        patchedExec.setApprovedUniV4Pool(v4TwoHopPoolKey, true);
        vm.stopPrank();

        bytes memory runtime = address(patchedExec).code;
        (bytes memory step1, uint256 v3Hits) =
            _replaceBytes32InBytecode(runtime, patchedExec.ROCKET_MINIPOOL_V3_CODEHASH(), v3Hash);
        (bytes memory step2, uint256 legacyHits) = _replaceBytes32InBytecode(
            step1, patchedExec.ROCKET_MINIPOOL_LEGACY_CODEHASH(), legacyHash
        );
        (bytes memory step3, uint256 distHits) = _replaceBytes32InBytecode(
            step2, patchedExec.ROCKET_NODE_DISTRIBUTOR_CODEHASH(), nodeDistributorHash
        );
        assertGe(v3Hits, 1, "ROCKET_MINIPOOL_V3_CODEHASH must be present in runtime bytecode");
        assertGe(
            legacyHits, 1, "ROCKET_MINIPOOL_LEGACY_CODEHASH must be present in runtime bytecode"
        );
        assertGe(
            distHits, 1, "ROCKET_NODE_DISTRIBUTOR_CODEHASH must be present in runtime bytecode"
        );
        vm.etch(address(patchedExec), step3);
    }

    function test_setAllowCanonicalMinipoolCodehash_ownerOnlyEventNoStateChangeAndNoCrosstalk()
        public
    {
        assertFalse(executor.allowCanonicalMinipoolCodehash());

        address[3] memory nonOwners = [attacker, operator, guardian];
        for (uint256 i = 0; i < nonOwners.length; ++i) {
            vm.expectRevert(
                abi.encodeWithSelector(Ownable.OwnableUnauthorizedAccount.selector, nonOwners[i])
            );
            vm.prank(nonOwners[i]);
            executor.setAllowCanonicalMinipoolCodehash(true);
        }

        vm.expectRevert(OasisAtomicRethBurnExecutor.NoStateChange.selector);
        vm.prank(owner);
        executor.setAllowCanonicalMinipoolCodehash(false);

        vm.expectEmit(true, false, false, true, address(executor));
        emit OasisAtomicRethBurnExecutor.CanonicalMinipoolCodehashAllowedSet(true, owner);
        vm.prank(owner);
        executor.setAllowCanonicalMinipoolCodehash(true);
        assertTrue(executor.allowCanonicalMinipoolCodehash());

        vm.expectRevert(OasisAtomicRethBurnExecutor.NoStateChange.selector);
        vm.prank(owner);
        executor.setAllowCanonicalMinipoolCodehash(true);

        // Pack all `_hotConfig` fields simultaneously -> zero crosstalk across bit 226.
        vm.startPrank(owner);
        executor.setMaxBribeWei(type(uint64).max);
        executor.setPaused(true);
        vm.stopPrank();

        assertTrue(executor.paused());
        assertTrue(executor.enforceMinipoolAllowlist());
        assertTrue(executor.allowCanonicalMinipoolCodehash());
        assertEq(executor.maxBribeWei(), type(uint64).max);

        vm.expectEmit(true, false, false, true, address(executor));
        emit OasisAtomicRethBurnExecutor.CanonicalMinipoolCodehashAllowedSet(false, owner);
        vm.prank(owner);
        executor.setAllowCanonicalMinipoolCodehash(false);

        assertFalse(executor.allowCanonicalMinipoolCodehash());
        assertTrue(executor.paused());
        assertTrue(executor.enforceMinipoolAllowlist());
        assertEq(executor.maxBribeWei(), type(uint64).max);

        vm.startPrank(owner);
        executor.setAllowCanonicalMinipoolCodehash(true);
        executor.setMaxBribeWei(0);
        executor.setEnforceMinipoolAllowlist(false);
        executor.setPaused(false);
        vm.stopPrank();

        assertTrue(executor.allowCanonicalMinipoolCodehash());
        assertFalse(executor.paused());
        assertFalse(executor.enforceMinipoolAllowlist());
        assertEq(executor.maxBribeWei(), 0);
    }

    function test_saturnMegapool_realEip1167Codehash_allEightAtomicEntrypointsAndZeroSload()
        public
    {
        address mega = _installRealAtomicMegapoolProxy("atomicMainnetMegapool", 0.5 ether);
        assertEq(mega.code.length, 45);
        assertEq(mega.codehash, executor.ROCKET_MEGAPOOL_CODEHASH());

        // Prove distributeBalance(bool) reverts on real Saturn-1 Megapool.
        vm.expectRevert(MockAtomicRocketMegapoolImpl.MegapoolRejectsDistributeBalance.selector);
        IRocketMinipool(mega).distributeBalance(true);

        uint256 initSnap = vm.snapshotState();

        // 1. Canonical OFF + allowlist ON: unapproved Megapool reverts; explicitly allowlisted
        //    Megapool auto-dispatches distribute()!
        {
            vm.revertToState(initSnap);
            uint96 exactOut = uint96(0.5 ether);
            (uint256 w0, uint256 w1) = _packEkuboWords(
                exactOut,
                _EKUBO_SQRT_RATIO_LIMIT,
                uint64(_DEFAULT_BRIBE_WEI),
                exactOut,
                uint64(vm.getBlockTimestamp() + 60),
                1,
                0
            );
            vm.expectRevert(
                abi.encodeWithSelector(
                    OasisAtomicRethBurnExecutor.UnapprovedMinipool.selector, mega
                )
            );
            vm.prank(operator);
            executor.executeAtomicBurnEkuboPacked1(_EKUBO_ETH_RETH_CONFIG, mega, w0, w1);

            vm.prank(owner);
            executor.setApprovedMinipool(mega, true);
            vm.prank(operator);
            (uint256 burned, uint256 profit) =
                executor.executeAtomicBurnEkuboPacked1(_EKUBO_ETH_RETH_CONFIG, mega, w0, w1);
            assertEq(burned, exactOut);
            assertGt(profit, 0);
            assertEq(MockAtomicRocketMegapoolImpl(payable(mega)).distributeCallCount(), 1);
            assertEq(MockAtomicRocketMegapoolImpl(payable(mega)).rewardBalance(), 0);
        }

        // 2. Canonical OFF + allowlist OFF: unapproved Megapool still auto-dispatches distribute().
        {
            vm.revertToState(initSnap);
            vm.prank(owner);
            executor.setEnforceMinipoolAllowlist(false);
            address[] memory arr = new address[](1);
            arr[0] = mega;
            vm.prank(operator);
            (uint256 burned,,, uint256 profit) =
                executor.executeAtomicBurnEkubo(_ekuboParams(1 ether, _DEFAULT_BRIBE_WEI, arr));
            assertGt(burned, 0);
            assertGt(profit, 0);
            assertEq(MockAtomicRocketMegapoolImpl(payable(mega)).distributeCallCount(), 1);
        }

        // 3. Canonical ON + allowlist ON + 0 approvals on UNMODIFIED production executor across
        //    ALL 8 atomic minipool entrypoints!
        vm.revertToState(initSnap);
        vm.prank(owner);
        executor.setAllowCanonicalMinipoolCodehash(true);
        assertFalse(executor.approvedMinipools(mega));
        uint256 canonSnap = vm.snapshotState();

        _assertMegapoolAllEightAtomicEntrypoints(canonSnap, mega);
    }

    function _assertMegapoolAllEightAtomicEntrypoints(uint256 canonSnap, address mega) private {
        bytes32 slotMega = keccak256(abi.encode(mega, _APPROVED_MINIPOOLS_SLOT));
        address[] memory oneMega = new address[](1);
        oneMega[0] = mega;

        // 1. executeAtomicBurnEkubo
        {
            vm.revertToState(canonSnap);
            vm.prank(operator);
            (uint256 b,,, uint256 p) =
                executor.executeAtomicBurnEkubo(_ekuboParams(1 ether, _DEFAULT_BRIBE_WEI, oneMega));
            assertGt(b, 0);
            assertGt(p, 0);
            assertEq(MockAtomicRocketMegapoolImpl(payable(mega)).distributeCallCount(), 1);
        }

        // 2. executeAtomicBurnEkuboPacked1 — EXACTLY 1 SLOAD (_hotConfig), 0 allowlist SLOADs!
        {
            vm.revertToState(canonSnap);
            uint96 exactOut = uint96(0.5 ether);
            (uint256 w0, uint256 w1) = _packEkuboWords(
                exactOut,
                _EKUBO_SQRT_RATIO_LIMIT,
                uint64(_DEFAULT_BRIBE_WEI),
                exactOut,
                uint64(vm.getBlockTimestamp() + 60),
                1,
                0
            );
            vm.record();
            vm.prank(operator);
            (uint256 b, uint256 p) =
                executor.executeAtomicBurnEkuboPacked1(_EKUBO_ETH_RETH_CONFIG, mega, w0, w1);
            (bytes32[] memory reads, bytes32[] memory writes) = vm.accesses(address(executor));
            assertEq(b, exactOut);
            assertGt(p, 0);
            assertEq(reads.length, 1, "EkuboPacked1 canonical Megapool must read ONLY _hotConfig");
            assertEq(reads[0], bytes32(_HOT_CONFIG_SLOT));
            assertFalse(_containsSlot(reads, slotMega));
            assertEq(writes.length, 0);
            assertEq(MockAtomicRocketMegapoolImpl(payable(mega)).distributeCallCount(), 1);
        }

        // 3. executeAtomicBurnUniV4
        {
            vm.revertToState(canonSnap);
            vm.prank(operator);
            (uint256 b,,, uint256 p) = executor.executeAtomicBurnUniV4(
                _uniV4Params(-int256(1 ether), _DEFAULT_BRIBE_WEI, oneMega)
            );
            assertGt(b, 0);
            assertGt(p, 0);
            assertEq(MockAtomicRocketMegapoolImpl(payable(mega)).distributeCallCount(), 1);
        }

        // 4. executeAtomicBurnEkuboUniV4Split
        {
            vm.revertToState(canonSnap);
            vm.prank(operator);
            (uint256 b,,, uint256 p) = executor.executeAtomicBurnEkuboUniV4Split(
                _splitParams(1 ether, -int256(1 ether), _DEFAULT_BRIBE_WEI, oneMega)
            );
            assertGt(b, 0);
            assertGt(p, 0);
            assertEq(MockAtomicRocketMegapoolImpl(payable(mega)).distributeCallCount(), 1);
        }

        // 5. executeAtomicBurnTriSplit
        {
            vm.revertToState(canonSnap);
            vm.prank(operator);
            (uint256 b,,, uint256 p) = executor.executeAtomicBurnTriSplit(
                _triSplitParams(
                    0.5 ether, -int256(0.5 ether), 0.5 ether, 1 ether, _DEFAULT_BRIBE_WEI, oneMega
                )
            );
            assertGt(b, 0);
            assertGt(p, 0);
            assertEq(MockAtomicRocketMegapoolImpl(payable(mega)).distributeCallCount(), 1);
        }

        // 6. executeAtomicBurnUniV4UniV3Split
        {
            vm.revertToState(canonSnap);
            vm.prank(operator);
            (uint256 b,,, uint256 p) = executor.executeAtomicBurnUniV4UniV3Split(
                _uniV4UniV3SplitParams(
                    -int256(0.5 ether), 0.5 ether, 1 ether, _DEFAULT_BRIBE_WEI, oneMega
                )
            );
            assertGt(b, 0);
            assertGt(p, 0);
            assertEq(MockAtomicRocketMegapoolImpl(payable(mega)).distributeCallCount(), 1);
        }

        // 7. executeAtomicBurnWstethTwoHop
        {
            vm.revertToState(canonSnap);
            vm.prank(operator);
            (uint256 b,,, uint256 p) = executor.executeAtomicBurnWstethTwoHop(
                _twoHopParams(0.5 ether, 2 ether, _DEFAULT_BRIBE_WEI, oneMega)
            );
            assertEq(b, 0.5 ether);
            assertGt(p, 0);
            assertEq(MockAtomicRocketMegapoolImpl(payable(mega)).distributeCallCount(), 1);
        }

        // 8. executeAtomicBurnWstethTwoHopPacked1 — 0 approvedMinipools SLOADs, 0 writes!
        {
            vm.revertToState(canonSnap);
            TwoHopPackInput memory pin = _defaultTwoHopPackInput(
                uint96(0.5 ether), uint96(2 ether), uint64(_DEFAULT_BRIBE_WEI)
            );
            uint256[4] memory w = _packWstethTwoHopWordsArray(pin);
            vm.record();
            vm.prank(operator);
            (uint256 b, uint256 p) = executor.executeAtomicBurnWstethTwoHopPacked1(
                _EKUBO_ETH_WSTETH_CONFIG, mega, w[0], w[1], w[2], w[3]
            );
            (bytes32[] memory reads, bytes32[] memory writes) = vm.accesses(address(executor));
            assertEq(b, 0.5 ether);
            assertGt(p, 0);
            assertTrue(_containsSlot(reads, bytes32(_HOT_CONFIG_SLOT)));
            assertFalse(
                _containsSlot(reads, slotMega), "TwoHopPacked1 canonical must skip allowlist SLOAD"
            );
            assertEq(writes.length, 0);
            assertEq(MockAtomicRocketMegapoolImpl(payable(mega)).distributeCallCount(), 1);
        }
    }

    function test_unifiedFourWayCanonicalDispatch_andNegativeGuards() public {
        address mega = _installRealAtomicMegapoolProxy("atomicFourWayMega", 0.3 ether);
        bytes memory v3Code = address(mp1).code;
        MockAtomicLegacyRocketMinipool legacyProto =
            new MockAtomicLegacyRocketMinipool(payable(address(reth)));
        bytes memory legacyCode = address(legacyProto).code;
        MockAtomicRocketNodeDistributor distProto =
            new MockAtomicRocketNodeDistributor(payable(address(reth)));
        bytes memory distCode = address(distProto).code;

        address mpV3 = makeAddr("atomicFourWayV3");
        address mpLegacy = makeAddr("atomicFourWayLegacy");
        address nodeDist = makeAddr("atomicFourWayNodeDist");
        vm.etch(mpV3, v3Code);
        vm.etch(mpLegacy, legacyCode);
        vm.etch(nodeDist, distCode);
        vm.deal(mpV3, 2 ether);
        vm.deal(mpLegacy, 2 ether);
        vm.deal(nodeDist, 2 ether);
        MockAtomicRocketMinipool(payable(mpV3)).setRewardBalance(0.2 ether);
        MockAtomicLegacyRocketMinipool(payable(mpLegacy)).setRewardBalance(0.2 ether);
        MockAtomicRocketNodeDistributor(payable(nodeDist)).setRewardBalance(0.4 ether);

        OasisAtomicRethBurnExecutor patchedExec = _deployPatchedCanonicalAtomicExecutor(
            keccak256(v3Code), keccak256(legacyCode), keccak256(distCode)
        );
        assertEq(patchedExec.ROCKET_MEGAPOOL_CODEHASH(), mega.codehash);

        vm.prank(owner);
        patchedExec.setAllowCanonicalMinipoolCodehash(true);
        uint256 snap = vm.snapshotState();

        // Mixed 4-target array [mega, mpV3, nodeDist, mpLegacy] across Ekubo, UniV4, TwoHop.
        address[] memory allFour = new address[](4);
        allFour[0] = mega;
        allFour[1] = mpV3;
        allFour[2] = nodeDist;
        allFour[3] = mpLegacy;

        {
            vm.revertToState(snap);
            vm.prank(operator);
            (uint256 b,,, uint256 p) = patchedExec.executeAtomicBurnEkubo(
                _ekuboParams(1 ether, _DEFAULT_BRIBE_WEI, allFour)
            );
            assertGt(b, 0);
            assertGt(p, 0);
            assertEq(MockAtomicRocketMegapoolImpl(payable(mega)).distributeCallCount(), 1);
            assertEq(MockAtomicRocketMinipool(payable(mpV3)).rewardBalance(), 0);
            assertEq(MockAtomicRocketNodeDistributor(payable(nodeDist)).distributeCallCount(), 1);
            assertEq(MockAtomicLegacyRocketMinipool(payable(mpLegacy)).rewardBalance(), 0);
        }

        // All 4 canonical types individually on EkuboPacked1 with 1 SLOAD total (_hotConfig only).
        {
            uint96 exactOut = uint96(0.5 ether);
            (uint256 w0, uint256 w1) = _packEkuboWords(
                exactOut,
                _EKUBO_SQRT_RATIO_LIMIT,
                uint64(_DEFAULT_BRIBE_WEI),
                exactOut,
                uint64(vm.getBlockTimestamp() + 60),
                1,
                0
            );
            for (uint256 i = 0; i < 4; ++i) {
                vm.revertToState(snap);
                vm.record();
                vm.prank(operator);
                (uint256 b, uint256 p) = patchedExec.executeAtomicBurnEkuboPacked1(
                    _EKUBO_ETH_RETH_CONFIG, allFour[i], w0, w1
                );
                (bytes32[] memory reads, bytes32[] memory writes) =
                    vm.accesses(address(patchedExec));
                assertEq(b, exactOut);
                assertGt(p, 0);
                assertEq(reads.length, 1, "All 4 canonical types must read ONLY _hotConfig");
                assertEq(reads[0], bytes32(_HOT_CONFIG_SLOT));
                assertEq(writes.length, 0);
            }
        }

        _assertAtomicCanonicalNegativeGuards(patchedExec, snap, v3Code, mega, nodeDist);
    }

    function _assertAtomicCanonicalNegativeGuards(
        OasisAtomicRethBurnExecutor patchedExec,
        uint256 snap,
        bytes memory v3Code,
        address mega,
        address nodeDist
    ) private {
        uint96 exactOut = uint96(0.5 ether);
        (uint256 w0, uint256 w1) = _packEkuboWords(
            exactOut,
            _EKUBO_SQRT_RATIO_LIMIT,
            uint64(_DEFAULT_BRIBE_WEI),
            exactOut,
            uint64(vm.getBlockTimestamp() + 60),
            1,
            0
        );

        // 1. Empty EOA (extcodehash == 0) AND funded EOA (extcodehash == _EMPTY_CODEHASH) revert
        //    UnapprovedMinipool even when allowlisted OR when allowlist OFF + canonical ON!
        vm.revertToState(snap);
        address emptyEoa = makeAddr("atomicEmptyEoa");
        address fundedEoa = makeAddr("atomicFundedEoa");
        vm.deal(fundedEoa, 1 ether);
        assertEq(emptyEoa.codehash, bytes32(0));
        assertEq(
            fundedEoa.codehash,
            bytes32(0xc5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470)
        );
        vm.startPrank(owner);
        patchedExec.setApprovedMinipool(emptyEoa, true);
        patchedExec.setApprovedMinipool(fundedEoa, true);
        vm.stopPrank();

        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnapprovedMinipool.selector, emptyEoa
            )
        );
        vm.prank(operator);
        patchedExec.executeAtomicBurnEkuboPacked1(_EKUBO_ETH_RETH_CONFIG, emptyEoa, w0, w1);

        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnapprovedMinipool.selector, fundedEoa
            )
        );
        vm.prank(operator);
        patchedExec.executeAtomicBurnEkuboPacked1(_EKUBO_ETH_RETH_CONFIG, fundedEoa, w0, w1);

        vm.prank(owner);
        patchedExec.setEnforceMinipoolAllowlist(false);
        address[] memory fundedArr = new address[](1);
        fundedArr[0] = fundedEoa;
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnapprovedMinipool.selector, fundedEoa
            )
        );
        vm.prank(operator);
        patchedExec.executeAtomicBurnEkubo(_ekuboParams(1 ether, _DEFAULT_BRIBE_WEI, fundedArr));

        // 2. 1-byte tampered Megapool AND tampered V3 revert UnapprovedMinipool when canonical ON.
        vm.revertToState(snap);
        address tamperedMega = makeAddr("atomicTamperedMega");
        address tamperedV3 = makeAddr("atomicTamperedV3");
        vm.etch(tamperedMega, bytes.concat(_megapoolProxyCode(), hex"00"));
        vm.etch(tamperedV3, bytes.concat(v3Code, hex"00"));

        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnapprovedMinipool.selector, tamperedMega
            )
        );
        vm.prank(operator);
        patchedExec.executeAtomicBurnEkuboPacked1(_EKUBO_ETH_RETH_CONFIG, tamperedMega, w0, w1);

        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnapprovedMinipool.selector, tamperedV3
            )
        );
        vm.prank(operator);
        patchedExec.executeAtomicBurnEkuboPacked1(_EKUBO_ETH_RETH_CONFIG, tamperedV3, w0, w1);

        // 3. Reverting Megapool & Node Distributor bubble custom errors verbatim.
        vm.revertToState(snap);
        MockAtomicRocketMegapoolImpl(payable(mega)).setRevertOnDistribute(true);
        vm.expectRevert(
            abi.encodeWithSelector(
                MockAtomicRocketMegapoolImpl.CustomMegapoolDistributeFailure.selector, 4242
            )
        );
        vm.prank(operator);
        patchedExec.executeAtomicBurnEkuboPacked1(_EKUBO_ETH_RETH_CONFIG, mega, w0, w1);

        vm.revertToState(snap);
        MockAtomicRocketNodeDistributor(payable(nodeDist)).setRevertOnDistribute(true);
        vm.expectRevert(
            abi.encodeWithSelector(
                MockAtomicRocketNodeDistributor.CustomNodeDistributorFailure.selector, 5353
            )
        );
        vm.prank(operator);
        patchedExec.executeAtomicBurnEkuboPacked1(_EKUBO_ETH_RETH_CONFIG, nodeDist, w0, w1);
    }

    function test_canonicalCodehash_gasSavings_ekuboPacked1AndTwoHopPacked1() public {
        address mega = _installRealAtomicMegapoolProxy("benchAtomicMegapool", 0.5 ether);
        bytes memory v3Code = address(mp1).code;
        MockAtomicLegacyRocketMinipool legacyProto =
            new MockAtomicLegacyRocketMinipool(payable(address(reth)));
        MockAtomicRocketNodeDistributor distProto =
            new MockAtomicRocketNodeDistributor(payable(address(reth)));

        OasisAtomicRethBurnExecutor benchExec = _deployPatchedCanonicalAtomicExecutor(
            keccak256(v3Code),
            keccak256(address(legacyProto).code),
            keccak256(address(distProto).code)
        );
        address coldV3 = makeAddr("benchAtomicColdV3");
        vm.etch(coldV3, v3Code);
        vm.deal(coldV3, 2 ether);
        vm.store(coldV3, bytes32(uint256(0)), bytes32(uint256(0.5 ether)));

        // Prime steady-state nonzero executor & coinbase balances.
        {
            uint96 primeOut = uint96(0.1 ether);
            (uint256 pw0, uint256 pw1) = _packEkuboWords(
                primeOut,
                _EKUBO_SQRT_RATIO_LIMIT,
                uint64(_DEFAULT_BRIBE_WEI),
                primeOut,
                uint64(vm.getBlockTimestamp() + 60),
                1,
                0
            );
            vm.prank(operator);
            benchExec.executeAtomicBurnEkuboPacked(_EKUBO_ETH_RETH_CONFIG, pw0, pw1);
        }

        uint256 baseSnap = vm.snapshotState();
        _measureAtomicCanonicalGasSavings(benchExec, baseSnap, mega, "Megapool");
        _measureAtomicCanonicalGasSavings(benchExec, baseSnap, coldV3, "V3Minipool");
    }

    function _measureAtomicCanonicalGasSavings(
        OasisAtomicRethBurnExecutor benchExec,
        uint256 baseSnap,
        address target,
        string memory label
    ) private {
        bytes32 allowSlot = keccak256(abi.encode(target, _APPROVED_MINIPOOLS_SLOT));
        uint96 exactOut = uint96(0.1 ether);

        uint256 ekuboAllowGas;
        uint256 ekuboCanonGas;
        {
            (uint256 w0, uint256 w1) = _packEkuboWords(
                exactOut,
                _EKUBO_SQRT_RATIO_LIMIT,
                uint64(_DEFAULT_BRIBE_WEI),
                exactOut,
                uint64(vm.getBlockTimestamp() + 60),
                1,
                0
            );

            vm.revertToState(baseSnap);
            vm.store(address(benchExec), allowSlot, bytes32(uint256(1)));
            vm.record();
            vm.prank(operator);
            benchExec.executeAtomicBurnEkuboPacked1(_EKUBO_ETH_RETH_CONFIG, target, w0, w1);
            ekuboAllowGas = IFrameGasVm(address(vm)).lastFrameGas().gasTotalUsed;
            (bytes32[] memory allowReadsEkubo,) = vm.accesses(address(benchExec));
            assertTrue(_containsSlot(allowReadsEkubo, allowSlot));

            vm.revertToState(baseSnap);
            vm.prank(owner);
            benchExec.setAllowCanonicalMinipoolCodehash(true);
            vm.record();
            vm.prank(operator);
            benchExec.executeAtomicBurnEkuboPacked1(_EKUBO_ETH_RETH_CONFIG, target, w0, w1);
            ekuboCanonGas = IFrameGasVm(address(vm)).lastFrameGas().gasTotalUsed;
            (bytes32[] memory canonReadsEkubo,) = vm.accesses(address(benchExec));
            assertFalse(_containsSlot(canonReadsEkubo, allowSlot));
            assertGt(
                ekuboAllowGas,
                ekuboCanonGas + 2_000,
                "Canonical EXTCODEHASH must save > 2k gas on EkuboPacked1"
            );
        }

        uint256 twoHopAllowGas;
        uint256 twoHopCanonGas;
        {
            TwoHopPackInput memory pin =
                _defaultTwoHopPackInput(exactOut, uint96(2 ether), uint64(_DEFAULT_BRIBE_WEI));
            uint256[4] memory tw = _packWstethTwoHopWordsArray(pin);

            vm.revertToState(baseSnap);
            vm.store(address(benchExec), allowSlot, bytes32(uint256(1)));
            vm.record();
            vm.prank(operator);
            benchExec.executeAtomicBurnWstethTwoHopPacked1(
                _EKUBO_ETH_WSTETH_CONFIG, target, tw[0], tw[1], tw[2], tw[3]
            );
            twoHopAllowGas = IFrameGasVm(address(vm)).lastFrameGas().gasTotalUsed;
            (bytes32[] memory allowReadsTwoHop,) = vm.accesses(address(benchExec));
            assertTrue(_containsSlot(allowReadsTwoHop, allowSlot));

            vm.revertToState(baseSnap);
            vm.prank(owner);
            benchExec.setAllowCanonicalMinipoolCodehash(true);
            vm.record();
            vm.prank(operator);
            benchExec.executeAtomicBurnWstethTwoHopPacked1(
                _EKUBO_ETH_WSTETH_CONFIG, target, tw[0], tw[1], tw[2], tw[3]
            );
            twoHopCanonGas = IFrameGasVm(address(vm)).lastFrameGas().gasTotalUsed;
            (bytes32[] memory canonReadsTwoHop,) = vm.accesses(address(benchExec));
            assertFalse(_containsSlot(canonReadsTwoHop, allowSlot));
            assertGt(
                twoHopAllowGas,
                twoHopCanonGas + 2_000,
                "Canonical EXTCODEHASH must save > 2k gas on WstethTwoHopPacked1"
            );
        }

        console2.log(
            string.concat(
                label,
                " EkuboPacked1 allow=",
                vm.toString(ekuboAllowGas),
                " canon=",
                vm.toString(ekuboCanonGas),
                " saved=",
                vm.toString(ekuboAllowGas - ekuboCanonGas)
            )
        );
        console2.log(
            string.concat(
                label,
                " TwoHopPacked1 allow=",
                vm.toString(twoHopAllowGas),
                " canon=",
                vm.toString(twoHopCanonGas),
                " saved=",
                vm.toString(twoHopAllowGas - twoHopCanonGas)
            )
        );
    }

    // -------------------------------------------------------------------------
    // Wave 67 Track 1: Monolithic `ekubo_wsteth_curve_2hop` (`0xbb890557`, 146 B)
    // -------------------------------------------------------------------------

    struct CurvePackInput {
        bytes4 selector;
        bytes32 ekuboPoolConfig;
        address curvePoolAddr;
        uint8 iIndex;
        uint8 jIndex;
        uint128 ethFlashInWei;
        uint128 minWstethOutWei;
        uint128 minRethOutWei;
        uint128 rethBurnWei;
        uint64 coinbaseBribeWei;
        uint64 deadline;
        uint64 minProfitWei;
    }

    function _encodeCurveTwoHopPacked(CurvePackInput memory p)
        private
        pure
        returns (bytes memory payload)
    {
        payload = abi.encodePacked(
            p.selector,
            p.ekuboPoolConfig,
            p.curvePoolAddr,
            p.iIndex,
            p.jIndex,
            p.ethFlashInWei,
            p.minWstethOutWei,
            p.minRethOutWei,
            p.rethBurnWei,
            p.coinbaseBribeWei,
            p.deadline,
            p.minProfitWei
        );
    }

    function _defaultCurvePackInput(uint128 ethFlashInWei, uint64 bribeWei, uint64 minProfitWei)
        private
        view
        returns (CurvePackInput memory)
    {
        return CurvePackInput({
            selector: _SEL_CURVE_TWO_HOP_PACKED,
            ekuboPoolConfig: _EKUBO_ETH_WSTETH_CONFIG,
            curvePoolAddr: address(curvePool),
            iIndex: 0,
            jIndex: 1,
            ethFlashInWei: ethFlashInWei,
            minWstethOutWei: 1,
            minRethOutWei: 1,
            rethBurnWei: type(uint128).max,
            coinbaseBribeWei: bribeWei,
            deadline: uint64(vm.getBlockTimestamp() + 60),
            minProfitWei: minProfitWei
        });
    }

    function _defaultCurvePackedCalldata(
        uint128 ethFlashInWei,
        uint64 bribeWei,
        uint64 minProfitWei
    ) private view returns (bytes memory) {
        return _encodeCurveTwoHopPacked(
            _defaultCurvePackInput(ethFlashInWei, bribeWei, minProfitWei)
        );
    }

    function _callCurvePacked(address caller, bytes memory payload)
        private
        returns (bool ok, bytes memory ret)
    {
        vm.prank(caller);
        (ok, ret) = address(executor).call(payload);
    }

    function _assertRevertSelector(bool ok, bytes memory ret, bytes4 expectedSelector)
        private
        pure
    {
        assertFalse(ok, "expected revert");
        assertGe(ret.length, 4, "empty revert");
        assertEq(bytes4(ret), expectedSelector, "unexpected revert selector");
    }

    function _sliceBytes(bytes memory data, uint256 start, uint256 len)
        private
        pure
        returns (bytes memory out)
    {
        out = new bytes(len);
        for (uint256 i = 0; i < len; ++i) {
            out[i] = data[start + i];
        }
    }

    function test_setApprovedCurvePool_allowlistValidationAndRevoke() public {
        MockCurveCryptoSwap altPool =
            new MockCurveCryptoSwap(address(wsteth), address(reth), _CURVE_WSTETH_RETH_RATE_WAD);
        MockCurveCryptoSwap badCoin0 =
            new MockCurveCryptoSwap(address(weth), address(reth), _CURVE_WSTETH_RETH_RATE_WAD);
        MockCurveCryptoSwap badCoin1 =
            new MockCurveCryptoSwap(address(wsteth), address(weth), _CURVE_WSTETH_RETH_RATE_WAD);
        MockCurveCryptoSwap revCoins =
            new MockCurveCryptoSwap(address(wsteth), address(reth), _CURVE_WSTETH_RETH_RATE_WAD);
        revCoins.setRevertCoins(true);

        // Non-owner (attacker and operator) cannot approve or revoke.
        vm.expectRevert(
            abi.encodeWithSelector(Ownable.OwnableUnauthorizedAccount.selector, attacker)
        );
        vm.prank(attacker);
        executor.setApprovedCurvePool(address(altPool), address(wsteth), 0, 1);

        vm.expectRevert(
            abi.encodeWithSelector(Ownable.OwnableUnauthorizedAccount.selector, operator)
        );
        vm.prank(operator);
        executor.setApprovedCurvePool(address(curvePool), address(0), 0, 1);

        // Zero curvePool reverts ZeroAddress.
        vm.expectRevert(OasisAtomicRethBurnExecutor.ZeroAddress.selector);
        vm.prank(owner);
        executor.setApprovedCurvePool(address(0), address(wsteth), 0, 1);

        // Revoking an unapproved pool reverts NoStateChange.
        vm.expectRevert(OasisAtomicRethBurnExecutor.NoStateChange.selector);
        vm.prank(owner);
        executor.setApprovedCurvePool(address(altPool), address(0), 0, 1);

        // intermediateToken == RETH_TOKEN reverts InvalidTwoHopIntermediateToken.
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidTwoHopIntermediateToken.selector, address(reth)
            )
        );
        vm.prank(owner);
        executor.setApprovedCurvePool(address(altPool), address(reth), 0, 1);

        // Wrong (iIndex, jIndex) reverts InvalidPackedParams.
        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidPackedParams.selector);
        vm.prank(owner);
        executor.setApprovedCurvePool(address(altPool), address(wsteth), 1, 0);

        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidPackedParams.selector);
        vm.prank(owner);
        executor.setApprovedCurvePool(address(altPool), address(wsteth), 0, 0);

        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidPackedParams.selector);
        vm.prank(owner);
        executor.setApprovedCurvePool(address(altPool), address(wsteth), 1, 1);

        vm.expectRevert(OasisAtomicRethBurnExecutor.InvalidPackedParams.selector);
        vm.prank(owner);
        executor.setApprovedCurvePool(address(altPool), address(wsteth), 0, 2);

        // Re-approving with identical intermediateToken reverts NoStateChange.
        vm.expectRevert(OasisAtomicRethBurnExecutor.NoStateChange.selector);
        vm.prank(owner);
        executor.setApprovedCurvePool(address(curvePool), address(wsteth), 0, 1);

        // Wrong coins(0), coins(1), reverting coins(), or EOA revert InvalidCurvePoolTokens.
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidCurvePoolTokens.selector, address(badCoin0)
            )
        );
        vm.prank(owner);
        executor.setApprovedCurvePool(address(badCoin0), address(wsteth), 0, 1);

        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidCurvePoolTokens.selector, address(badCoin1)
            )
        );
        vm.prank(owner);
        executor.setApprovedCurvePool(address(badCoin1), address(wsteth), 0, 1);

        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidCurvePoolTokens.selector, address(revCoins)
            )
        );
        vm.prank(owner);
        executor.setApprovedCurvePool(address(revCoins), address(wsteth), 0, 1);

        address eoaPool = makeAddr("curveEoaPool");
        vm.expectRevert(
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.InvalidCurvePoolTokens.selector, eoaPool
            )
        );
        vm.prank(owner);
        executor.setApprovedCurvePool(eoaPool, address(wsteth), 0, 1);

        // Approving valid pool sets mapping and emits ApprovedCurvePoolSet.
        vm.expectEmit(true, true, true, true, address(executor));
        emit OasisAtomicRethBurnExecutor.ApprovedCurvePoolSet(
            address(altPool), address(wsteth), owner
        );
        vm.prank(owner);
        executor.setApprovedCurvePool(address(altPool), address(wsteth), 0, 1);
        assertEq(executor.approvedCurvePools(address(altPool)), address(wsteth));

        // Revoking clears mapping, emits event, and blocks 0xbb890557 execution.
        vm.expectEmit(true, true, true, true, address(executor));
        emit OasisAtomicRethBurnExecutor.ApprovedCurvePoolSet(address(curvePool), address(0), owner);
        vm.prank(owner);
        executor.setApprovedCurvePool(address(curvePool), address(0), 0, 1);
        assertEq(executor.approvedCurvePools(address(curvePool)), address(0));

        bytes memory payload = _defaultCurvePackedCalldata(1 ether, uint64(_DEFAULT_BRIBE_WEI), 1);
        (bool ok, bytes memory ret) = _callCurvePacked(operator, payload);
        assertFalse(ok);
        assertEq(
            ret,
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnapprovedCurvePool.selector, address(curvePool)
            )
        );
    }

    function test_executeCurveTwoHopPacked_happyPath_zeroInventoryAndZeroProfit() public {
        uint256 snap = vm.snapshotState();
        uint128 ethIn = 2 ether;
        uint128 expWsteth = uint128((uint256(ethIn) * 1e18) / _WSTETH_ETH_PRICE_WAD);
        uint128 expReth = uint128((uint256(expWsteth) * _CURVE_WSTETH_RETH_RATE_WAD) / 1e18);
        uint256 expGross = reth.getEthValue(expReth) - ethIn;
        uint64 bribe = uint64(_DEFAULT_BRIBE_WEI);

        // 1. Happy path from 0 wei ETH / 0 wei rETH / 0 wei wstETH with coinbase bribe.
        {
            CurvePackInput memory p = _defaultCurvePackInput(ethIn, bribe, 1);
            p.minWstethOutWei = expWsteth;
            p.minRethOutWei = expReth;
            p.rethBurnWei = expReth;
            bytes memory payload = _encodeCurveTwoHopPacked(p);
            assertEq(payload.length, 146, "packed Curve wire must be exactly 146 B");

            (bool ok, bytes memory ret) = _callCurvePacked(operator, payload);
            assertTrue(ok, "happy path failed");
            assertEq(ret.length, 64, "return data must be 64-byte ABI (rethBurned, ethProfit)");
            (uint256 rethBurned, uint256 ethProfit) = abi.decode(ret, (uint256, uint256));
            assertEq(rethBurned, expReth);
            assertEq(ethProfit, expGross - bribe);
            assertEq(address(executor).balance, ethProfit);
            assertEq(coinbase.balance, bribe);
            assertEq(reth.balanceOf(address(executor)), 0);
            assertEq(wsteth.balanceOf(address(executor)), 0);
            assertEq(wsteth.allowance(address(executor), address(curvePool)), 0);

            // Verify exact Ekubo 132B wire: token0=0, token1=wstETH, MIN_SQRT_RATIO, +int128, tail=0.
            bytes memory swapCd = ekuboCore.lastSwapCalldata();
            assertEq(swapCd.length, 132);
            assertEq(uint96(bytes12(_sliceBytes(swapCd, 100, 12))), _EKUBO_SQRT_RATIO_LIMIT);
            assertEq(int128(uint128(bytes16(_sliceBytes(swapCd, 112, 16)))), int128(ethIn));
            assertEq(uint32(bytes4(_sliceBytes(swapCd, 128, 4))), 0);

            // Consecutive second call in the SAME tx proves `_exitNonReentrant()` unlocked cleanly,
            // and owner-fallback authorization succeeds too.
            (bool ok2, bytes memory ret2) = _callCurvePacked(owner, payload);
            assertTrue(ok2, "consecutive same-tx owner call failed");
            (uint256 rb2, uint256 ep2) = abi.decode(ret2, (uint256, uint256));
            assertEq(rb2, expReth);
            assertEq(ep2, expGross - bribe);
            assertEq(address(executor).balance, ethProfit + ep2);
            assertEq(coinbase.balance, uint256(bribe) * 2);
            assertEq(wsteth.allowance(address(executor), address(curvePool)), 0);
        }

        // 2. Exact 0-wei profit (coinbaseBribeWei == grossProfit, minProfitWei == 0).
        vm.revertToState(snap);
        {
            vm.prank(owner);
            executor.setMaxBribeWei(expGross);
            CurvePackInput memory pz = _defaultCurvePackInput(ethIn, uint64(expGross), 0);
            pz.minWstethOutWei = expWsteth;
            pz.minRethOutWei = expReth;
            pz.rethBurnWei = expReth;
            (bool okZero, bytes memory retZero) =
                _callCurvePacked(operator, _encodeCurveTwoHopPacked(pz));
            assertTrue(okZero, "exact 0-wei profit should succeed");
            (uint256 rbZero, uint256 epZero) = abi.decode(retZero, (uint256, uint256));
            assertEq(rbZero, expReth);
            assertEq(epZero, 0);
            assertEq(address(executor).balance, 0);
            assertEq(coinbase.balance, expGross);
            assertEq(wsteth.allowance(address(executor), address(curvePool)), 0);
        }
    }

    function test_executeCurveTwoHopPacked_partialBurnResidualAndPythonParity() public {
        uint256 snap = vm.snapshotState();
        uint128 ethIn = 2 ether;
        uint128 expWsteth = uint128((uint256(ethIn) * 1e18) / _WSTETH_ETH_PRICE_WAD);
        uint128 expReth = uint128((uint256(expWsteth) * _CURVE_WSTETH_RETH_RATE_WAD) / 1e18);
        uint64 bribe = uint64(_DEFAULT_BRIBE_WEI);

        // 1. Partial `rethBurnWei < rethReceived` cap: burns `rethBurnWei`, retains residual rETH.
        {
            uint128 cappedBurn = uint128((uint256(expReth) * 99) / 100);
            uint256 expectedResidualReth = uint256(expReth) - cappedBurn;
            uint256 cappedRedeemed = reth.getEthValue(cappedBurn);
            assertGt(cappedRedeemed, ethIn + bribe);
            CurvePackInput memory pc = _defaultCurvePackInput(ethIn, bribe, 1);
            pc.minWstethOutWei = expWsteth;
            pc.minRethOutWei = cappedBurn;
            pc.rethBurnWei = cappedBurn;
            (bool okCap, bytes memory retCap) =
                _callCurvePacked(operator, _encodeCurveTwoHopPacked(pc));
            assertTrue(okCap, "partial rethBurnWei cap failed");
            (uint256 rbCap, uint256 epCap) = abi.decode(retCap, (uint256, uint256));
            assertEq(rbCap, cappedBurn);
            assertEq(epCap, cappedRedeemed - ethIn - bribe);
            assertEq(reth.balanceOf(address(executor)), expectedResidualReth);
            assertEq(wsteth.allowance(address(executor), address(curvePool)), 0);

            vm.prank(operator);
            executor.sweepProfitToRevenueSink(address(reth), expectedResidualReth);
            assertEq(reth.balanceOf(revenueSink), expectedResidualReth);
        }

        // 2. Residual wstETH (Curve pool pulls only 90% of wstethOut): allowance STILL resets to 0.
        vm.revertToState(snap);
        {
            curvePool.setPartialPullBps(9_000);
            CurvePackInput memory pr = _defaultCurvePackInput(ethIn, bribe, 1);
            pr.minWstethOutWei = expWsteth;
            pr.minRethOutWei = expReth;
            pr.rethBurnWei = expReth;
            (bool okRes, bytes memory retRes) =
                _callCurvePacked(operator, _encodeCurveTwoHopPacked(pr));
            assertTrue(okRes, "residual wstETH execution failed");
            (, uint256 epRes) = abi.decode(retRes, (uint256, uint256));
            assertEq(epRes, reth.getEthValue(expReth) - ethIn - bribe);
            uint256 expPulled = (uint256(expWsteth) * 9_000) / 10_000;
            assertEq(wsteth.balanceOf(address(executor)), uint256(expWsteth) - expPulled);
            assertEq(wsteth.allowance(address(executor), address(curvePool)), 0);
        }

        // 3. Cross-language bit-for-bit parity with Python `encode_packed_ekubo_wsteth_curve_calldata`
        //    default 28 ETH sample vector (pinned mainnet Curve address 0x2570...7193, deadline 1.8e9).
        vm.revertToState(snap);
        {
            address pinnedCurve = 0x2570f1bD5D2735314FC102eb12Fc1aFe9e6E7193;
            MockCurveCryptoSwap pinnedImpl = new MockCurveCryptoSwap(
                address(wsteth), address(reth), _CURVE_WSTETH_RETH_RATE_WAD
            );
            vm.etch(pinnedCurve, address(pinnedImpl).code);
            vm.store(pinnedCurve, bytes32(uint256(0)), bytes32(_CURVE_WSTETH_RETH_RATE_WAD));
            reth.setExchangeRateWad(1.195 ether);
            reth.mint(pinnedCurve, 100 ether);
            vm.deal(address(reth), 200 ether);
            vm.warp(1_799_999_999);
            vm.prank(owner);
            executor.setApprovedCurvePool(pinnedCurve, address(wsteth), 0, 1);

            bytes memory pythonVector = bytes.concat(
                hex"bb890557",
                abi.encodePacked(_EKUBO_ETH_WSTETH_CONFIG, pinnedCurve),
                hex"0001",
                hex"00000000000000018493fba64ef00000",
                hex"00000000000000013b0699baf15e0000",
                hex"000000000000000147840af63b380000",
                hex"000000000000000147840af63b380000",
                hex"002386f26fc10000",
                hex"000000006b49d200",
                hex"00038d7ea4c68000"
            );
            assertEq(pythonVector.length, 146);
            (bool okPy, bytes memory retPy) = _callCurvePacked(operator, pythonVector);
            assertTrue(okPy, "exact Python 146B vector failed on Solidity executor");
            (uint256 pyBurned, uint256 pyProfit) = abi.decode(retPy, (uint256, uint256));
            assertEq(pyBurned, 23_600_000_000_000_000_000);
            assertGt(pyProfit, 1_000_000_000_000_000);
            assertEq(coinbase.balance, 10_000_000_000_000_000);
            assertEq(wsteth.allowance(address(executor), pinnedCurve), 0);
        }
    }

    function test_executeCurveTwoHopPacked_fallbackFailClosedAndValidationGuards() public {
        bytes memory validPayload = _defaultCurvePackedCalldata(1 ether, 0, 1);
        bool ok;
        bytes memory ret;

        // 1. Wrong selector with exact 146 B reverts InvalidPackedParams.
        {
            CurvePackInput memory p = _defaultCurvePackInput(1 ether, 0, 1);
            p.selector = bytes4(0xdeadbeef);
            (ok, ret) = _callCurvePacked(operator, _encodeCurveTwoHopPacked(p));
            _assertRevertSelector(ok, ret, OasisAtomicRethBurnExecutor.InvalidPackedParams.selector);
        }

        // 2. Wrong lengths: 145 B, 147 B, 4 B, 1 B all revert InvalidPackedParams.
        (ok, ret) = _callCurvePacked(operator, _sliceBytes(validPayload, 0, 145));
        _assertRevertSelector(ok, ret, OasisAtomicRethBurnExecutor.InvalidPackedParams.selector);
        (ok, ret) = _callCurvePacked(operator, bytes.concat(validPayload, hex"00"));
        _assertRevertSelector(ok, ret, OasisAtomicRethBurnExecutor.InvalidPackedParams.selector);
        (ok, ret) = _callCurvePacked(operator, abi.encodePacked(_SEL_CURVE_TWO_HOP_PACKED));
        _assertRevertSelector(ok, ret, OasisAtomicRethBurnExecutor.InvalidPackedParams.selector);
        (ok, ret) = _callCurvePacked(operator, hex"bb");
        _assertRevertSelector(ok, ret, OasisAtomicRethBurnExecutor.InvalidPackedParams.selector);

        // 3. 0 B calldata with ETH routes to receive() and succeeds; nonzero calldata with ETH reverts.
        vm.deal(operator, 1 ether);
        vm.prank(operator);
        (ok,) = address(executor).call{ value: 1 wei }("");
        assertTrue(ok, "receive() must accept 0-byte ETH transfer");
        assertEq(address(executor).balance, 1 wei);

        vm.prank(operator);
        (ok,) = address(executor).call{ value: 1 wei }(validPayload);
        assertFalse(ok, "non-payable fallback must reject ETH with valid 146B calldata");

        vm.prank(operator);
        (ok,) = address(executor).call{ value: 1 wei }(hex"deadbeef");
        assertFalse(ok, "non-payable fallback must reject ETH with arbitrary calldata");

        // 4. Unauthorized caller reverts UnauthorizedOperator.
        (ok, ret) = _callCurvePacked(attacker, validPayload);
        assertFalse(ok);
        assertEq(
            ret,
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.UnauthorizedOperator.selector, attacker
            )
        );

        // 5. Paused executor reverts ExecutorPaused.
        vm.prank(guardian);
        executor.setPaused(true);
        (ok, ret) = _callCurvePacked(operator, validPayload);
        _assertRevertSelector(ok, ret, OasisAtomicRethBurnExecutor.ExecutorPaused.selector);
        vm.prank(owner);
        executor.setPaused(false);

        // 6. Expired deadline reverts DeadlinePassed.
        {
            CurvePackInput memory p = _defaultCurvePackInput(1 ether, 0, 1);
            p.deadline = uint64(vm.getBlockTimestamp() - 1);
            (ok, ret) = _callCurvePacked(operator, _encodeCurveTwoHopPacked(p));
            _assertRevertSelector(ok, ret, OasisAtomicRethBurnExecutor.DeadlinePassed.selector);
        }

        // 7. Bribe exceeds cap reverts BribeExceedsCap.
        (ok, ret) = _callCurvePacked(
            operator, _defaultCurvePackedCalldata(1 ether, uint64(executor.maxBribeWei() + 1), 1)
        );
        _assertRevertSelector(ok, ret, OasisAtomicRethBurnExecutor.BribeExceedsCap.selector);

        // 8. Wrong (iIndex, jIndex) reverts InvalidPackedParams.
        {
            uint8[4] memory badI = [uint8(1), uint8(0), uint8(1), uint8(0)];
            uint8[4] memory badJ = [uint8(0), uint8(0), uint8(1), uint8(2)];
            for (uint256 k = 0; k < 4; ++k) {
                CurvePackInput memory p = _defaultCurvePackInput(1 ether, 0, 1);
                p.iIndex = badI[k];
                p.jIndex = badJ[k];
                (ok, ret) = _callCurvePacked(operator, _encodeCurveTwoHopPacked(p));
                _assertRevertSelector(
                    ok, ret, OasisAtomicRethBurnExecutor.InvalidPackedParams.selector
                );
            }
        }

        // 9. ethFlashInWei == 0 -> ZeroAmount; ethFlashInWei > int128.max -> InvalidPackedParams.
        (ok, ret) = _callCurvePacked(operator, _defaultCurvePackedCalldata(0, 0, 1));
        _assertRevertSelector(ok, ret, OasisAtomicRethBurnExecutor.ZeroAmount.selector);

        (ok, ret) = _callCurvePacked(
            operator,
            _defaultCurvePackedCalldata(uint128(uint256(uint128(type(int128).max)) + 1), 0, 1)
        );
        _assertRevertSelector(ok, ret, OasisAtomicRethBurnExecutor.InvalidPackedParams.selector);

        // 10. minWstethOut == 0, minRethOut == 0 -> ZeroAmount; rethBurnWei < minRethOut -> InvalidPackedParams.
        {
            CurvePackInput memory p = _defaultCurvePackInput(1 ether, 0, 1);
            p.minWstethOutWei = 0;
            (ok, ret) = _callCurvePacked(operator, _encodeCurveTwoHopPacked(p));
            _assertRevertSelector(ok, ret, OasisAtomicRethBurnExecutor.ZeroAmount.selector);

            p = _defaultCurvePackInput(1 ether, 0, 1);
            p.minRethOutWei = 0;
            (ok, ret) = _callCurvePacked(operator, _encodeCurveTwoHopPacked(p));
            _assertRevertSelector(ok, ret, OasisAtomicRethBurnExecutor.ZeroAmount.selector);

            p = _defaultCurvePackInput(1 ether, 0, 1);
            p.minRethOutWei = 100;
            p.rethBurnWei = 99;
            (ok, ret) = _callCurvePacked(operator, _encodeCurveTwoHopPacked(p));
            _assertRevertSelector(ok, ret, OasisAtomicRethBurnExecutor.InvalidPackedParams.selector);
        }

        // 11. Unapproved Curve pool (non-zero & zero) reverts UnapprovedCurvePool.
        {
            address unknownCurve = makeAddr("unknownCurvePool");
            CurvePackInput memory p = _defaultCurvePackInput(1 ether, 0, 1);
            p.curvePoolAddr = unknownCurve;
            (ok, ret) = _callCurvePacked(operator, _encodeCurveTwoHopPacked(p));
            assertFalse(ok);
            assertEq(
                ret,
                abi.encodeWithSelector(
                    OasisAtomicRethBurnExecutor.UnapprovedCurvePool.selector, unknownCurve
                )
            );

            p.curvePoolAddr = address(0);
            (ok, ret) = _callCurvePacked(operator, _encodeCurveTwoHopPacked(p));
            assertFalse(ok);
            assertEq(
                ret,
                abi.encodeWithSelector(
                    OasisAtomicRethBurnExecutor.UnapprovedCurvePool.selector, address(0)
                )
            );
        }

        // 12. Invalid / non-zero-extension / unapproved Ekubo pool config reverts.
        {
            CurvePackInput memory p = _defaultCurvePackInput(1 ether, 0, 1);
            p.ekuboPoolConfig = bytes32(0);
            (ok, ret) = _callCurvePacked(operator, _encodeCurveTwoHopPacked(p));
            _assertRevertSelector(ok, ret, OasisAtomicRethBurnExecutor.InvalidPoolConfig.selector);

            p.ekuboPoolConfig = bytes32((uint256(uint160(attacker)) << 96) | 1);
            (ok, ret) = _callCurvePacked(operator, _encodeCurveTwoHopPacked(p));
            _assertRevertSelector(
                ok, ret, OasisAtomicRethBurnExecutor.DisallowedEkuboExtension.selector
            );

            p.ekuboPoolConfig = bytes32(uint256(0x000346dc5d63886680000065));
            (ok, ret) = _callCurvePacked(operator, _encodeCurveTwoHopPacked(p));
            _assertRevertSelector(
                ok, ret, OasisAtomicRethBurnExecutor.UnapprovedEkuboTwoHopPool.selector
            );
        }
    }

    function test_executeCurveTwoHopPacked_adversarialAndEconomicGuards() public {
        uint256 snap = vm.snapshotState();
        uint128 ethIn = 2 ether;
        uint128 expWsteth = uint128((uint256(ethIn) * 1e18) / _WSTETH_ETH_PRICE_WAD);
        uint128 expReth = uint128((uint256(expWsteth) * _CURVE_WSTETH_RETH_RATE_WAD) / 1e18);
        bytes memory validPayload = _defaultCurvePackedCalldata(ethIn, 0, 1);
        bool ok;
        bytes memory ret;

        // 1. Malicious Curve pool returns inflated `dy >= minRethOutWei` while transferring short rETH:
        //    authoritative `RETH_TOKEN.balanceOf` delta catches it and reverts InsufficientRethOut!
        {
            CurvePackInput memory p = _defaultCurvePackInput(ethIn, 0, 1);
            p.minWstethOutWei = expWsteth;
            p.minRethOutWei = expReth;
            p.rethBurnWei = expReth;
            bytes memory exactMinPayload = _encodeCurveTwoHopPacked(p);

            curvePool.setShortTransferDeltaWei(1);
            (ok, ret) = _callCurvePacked(operator, exactMinPayload);
            assertFalse(ok);
            assertEq(
                ret,
                abi.encodeWithSelector(
                    OasisAtomicRethBurnExecutor.InsufficientRethOut.selector, expReth - 1, expReth
                )
            );

            vm.revertToState(snap);
            curvePool.setForceTransfer(true, 0);
            (ok, ret) = _callCurvePacked(operator, exactMinPayload);
            assertFalse(ok);
            assertEq(
                ret,
                abi.encodeWithSelector(
                    OasisAtomicRethBurnExecutor.InsufficientRethOut.selector, 0, expReth
                )
            );
        }

        // 2. Malicious Curve pool attempts reentrancy during `exchange(...)`:
        //    (a) Reentering `fallback()` (`0xbb890557`) is blocked with `ReentrantCall()`.
        vm.revertToState(snap);
        curvePool.setReenterAttack(address(executor), validPayload, false);
        (ok,) = _callCurvePacked(operator, validPayload);
        assertTrue(ok, "outer tx completes after inner reentrancy attempt fails");
        assertFalse(curvePool.lastReenterSucceeded(), "fallback reentrancy MUST fail");
        assertEq(
            curvePool.lastReenterErrorSelector(), OasisAtomicRethBurnExecutor.ReentrantCall.selector
        );

        //    (b) Reentering `sweepEthToRevenueSink` is blocked with `ReentrantCall()`.
        vm.revertToState(snap);
        curvePool.setReenterAttack(
            address(executor),
            abi.encodeWithSelector(OasisAtomicRethBurnExecutor.sweepEthToRevenueSink.selector, 1),
            false
        );
        (ok,) = _callCurvePacked(operator, validPayload);
        assertTrue(ok);
        assertFalse(curvePool.lastReenterSucceeded());
        assertEq(
            curvePool.lastReenterErrorSelector(), OasisAtomicRethBurnExecutor.ReentrantCall.selector
        );

        //    (c) Spoofing `locked_6416899205` from Curve pool is blocked with `UnauthorizedCallbackCaller`.
        vm.revertToState(snap);
        curvePool.setReenterAttack(
            address(executor),
            abi.encodeWithSelector(OasisAtomicRethBurnExecutor.locked_6416899205.selector, 1),
            false
        );
        (ok,) = _callCurvePacked(operator, validPayload);
        assertTrue(ok);
        assertFalse(curvePool.lastReenterSucceeded());
        assertEq(
            curvePool.lastReenterErrorSelector(),
            OasisAtomicRethBurnExecutor.UnauthorizedCallbackCaller.selector
        );

        // 3. `wstethOut < minWstethOutWei` reverts InsufficientIntermediateOut.
        vm.revertToState(snap);
        {
            CurvePackInput memory p = _defaultCurvePackInput(ethIn, 0, 1);
            p.minWstethOutWei = expWsteth + 1;
            (ok, ret) = _callCurvePacked(operator, _encodeCurveTwoHopPacked(p));
            assertFalse(ok);
            assertEq(
                ret,
                abi.encodeWithSelector(
                    OasisAtomicRethBurnExecutor.InsufficientIntermediateOut.selector,
                    expWsteth,
                    expWsteth + 1
                )
            );
        }

        // 4. Malicious Ekubo overcharging ETH (`delta0 > ethFlashInWei`) reverts TwoHopEthOwedExceedsMax.
        vm.revertToState(snap);
        ekuboCore.setOverchargeEthOwed(ethIn + 1);
        (ok, ret) = _callCurvePacked(operator, validPayload);
        assertFalse(ok);
        assertEq(
            ret,
            abi.encodeWithSelector(
                OasisAtomicRethBurnExecutor.TwoHopEthOwedExceedsMax.selector, ethIn + 1, ethIn
            )
        );

        // 5. Ekubo callback adversarial modes: skipped callback, double callback, flipped delta signs.
        vm.revertToState(snap);
        ekuboCore.setAdversarialFlags(true, false, false, false);
        (ok, ret) = _callCurvePacked(operator, validPayload);
        _assertRevertSelector(ok, ret, OasisAtomicRethBurnExecutor.CallbackNotInvoked.selector);

        vm.revertToState(snap);
        ekuboCore.setAdversarialFlags(false, true, false, false);
        (ok, ret) = _callCurvePacked(operator, validPayload);
        _assertRevertSelector(ok, ret, OasisAtomicRethBurnExecutor.UnexpectedCallback.selector);

        vm.revertToState(snap);
        ekuboCore.setAdversarialFlags(false, false, false, true);
        (ok, ret) = _callCurvePacked(operator, validPayload);
        _assertRevertSelector(ok, ret, OasisAtomicRethBurnExecutor.UnexpectedSwapDeltas.selector);

        // 6. Economic guards: minProfit not met, unprofitable rate, reverting coinbase.
        vm.revertToState(snap);
        (ok, ret) =
            _callCurvePacked(operator, _defaultCurvePackedCalldata(ethIn, 0, uint64(1 ether)));
        _assertRevertSelector(
            ok, ret, OasisAtomicRethBurnExecutor.InsufficientNetEthAfterBribe.selector
        );

        vm.revertToState(snap);
        curvePool.setRateWad(0.9 ether);
        (ok, ret) = _callCurvePacked(operator, validPayload);
        _assertRevertSelector(
            ok, ret, OasisAtomicRethBurnExecutor.InsufficientBurnProceeds.selector
        );

        vm.revertToState(snap);
        {
            RevertingAtomicCoinbaseMock badCoinbase = new RevertingAtomicCoinbaseMock();
            vm.coinbase(address(badCoinbase));
            (ok, ret) = _callCurvePacked(
                operator, _defaultCurvePackedCalldata(ethIn, uint64(_DEFAULT_BRIBE_WEI), 1)
            );
            _assertRevertSelector(ok, ret, OasisAtomicRethBurnExecutor.BribeTransferFailed.selector);
        }

        // 7. USDT-style non-zero->zero->non-zero approval token succeeds via `_forceApprove` and
        //    resets allowance to 0.
        vm.revertToState(snap);
        {
            MockUsdtStyleIntermediateToken usdtStyle = new MockUsdtStyleIntermediateToken();
            MockCurveCryptoSwap usdtCurve = new MockCurveCryptoSwap(
                address(usdtStyle), address(reth), _CURVE_WSTETH_RETH_RATE_WAD
            );
            usdtStyle.mint(address(ekuboCore), 100 ether);
            reth.mint(address(usdtCurve), 100 ether);
            ekuboCore.setTwoHopToken(address(usdtStyle), _WSTETH_ETH_PRICE_WAD);
            vm.startPrank(owner);
            executor.setApprovedEkuboTwoHopPool(address(usdtStyle), _EKUBO_ETH_WSTETH_CONFIG, true);
            executor.setApprovedCurvePool(address(usdtCurve), address(usdtStyle), 0, 1);
            vm.stopPrank();
            vm.prank(address(executor));
            assertTrue(usdtStyle.approve(address(usdtCurve), 123));
            CurvePackInput memory pu = _defaultCurvePackInput(ethIn, 0, 1);
            pu.curvePoolAddr = address(usdtCurve);
            (ok,) = _callCurvePacked(operator, _encodeCurveTwoHopPacked(pu));
            assertTrue(ok, "USDT-style forceApprove reset path must succeed");
            assertEq(usdtStyle.allowance(address(executor), address(usdtCurve)), 0);
        }
    }

    function testFuzz_executeCurveTwoHopPacked_profitConservationAndAllowanceReset(
        uint128 rawEthIn,
        uint64 rawPreBalance,
        uint64 rawBribe,
        uint64 rawMinProfit
    ) public {
        uint256 preBalance = bound(uint256(rawPreBalance), 0, 5 ether);
        if (preBalance > 0) {
            vm.deal(address(executor), preBalance);
        }

        uint128 expReth;
        uint64 bribe;
        uint256 availNet;
        bytes memory payload;
        {
            uint128 ethIn = uint128(bound(uint256(rawEthIn), 0.05 ether, 20 ether));
            uint128 expWsteth = uint128((uint256(ethIn) * 1e18) / _WSTETH_ETH_PRICE_WAD);
            expReth = uint128((uint256(expWsteth) * _CURVE_WSTETH_RETH_RATE_WAD) / 1e18);
            uint256 grossProfit = reth.getEthValue(expReth) - ethIn;
            uint256 cap = executor.maxBribeWei();
            bribe = uint64(bound(uint256(rawBribe), 0, grossProfit < cap ? grossProfit : cap));
            availNet = grossProfit - bribe;
            uint64 minProfit = uint64(bound(uint256(rawMinProfit), 0, availNet));

            CurvePackInput memory p = _defaultCurvePackInput(ethIn, bribe, minProfit);
            p.minWstethOutWei = expWsteth;
            p.minRethOutWei = expReth;
            p.rethBurnWei = expReth;
            payload = _encodeCurveTwoHopPacked(p);
        }

        uint256 coinbaseBefore = coinbase.balance;
        (bool ok, bytes memory ret) = _callCurvePacked(operator, payload);
        assertTrue(ok, "valid fuzzed Curve two-hop must succeed");
        assertEq(ret.length, 64);

        (uint256 rethBurned, uint256 ethProfit) = abi.decode(ret, (uint256, uint256));
        assertEq(rethBurned, expReth);
        assertEq(ethProfit, availNet);
        assertEq(address(executor).balance, preBalance + ethProfit);
        assertEq(coinbase.balance, coinbaseBefore + bribe);
        assertEq(reth.balanceOf(address(executor)), 0);
        assertEq(wsteth.balanceOf(address(executor)), 0);
        assertEq(wsteth.allowance(address(executor), address(curvePool)), 0);
    }
}
