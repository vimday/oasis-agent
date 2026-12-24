// SPDX-License-Identifier: BUSL-1.1
pragma solidity 0.8.26;

import { Ownable } from "@openzeppelin/contracts/access/Ownable.sol";
import { Ownable2Step } from "@openzeppelin/contracts/access/Ownable2Step.sol";
import { IERC20 } from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import { SafeERC20 } from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import { IHooks } from "@uniswap/v4-core/src/interfaces/IHooks.sol";
import { IPoolManager } from "@uniswap/v4-core/src/interfaces/IPoolManager.sol";
import { IUnlockCallback } from "@uniswap/v4-core/src/interfaces/callback/IUnlockCallback.sol";
import { BalanceDelta } from "@uniswap/v4-core/src/types/BalanceDelta.sol";
import { Currency } from "@uniswap/v4-core/src/types/Currency.sol";
import { PoolKey } from "@uniswap/v4-core/src/types/PoolKey.sol";
import { SwapParams } from "@uniswap/v4-core/src/types/PoolOperation.sol";

import { IRocketMinipool, IRocketTokenRETH } from "./OasisInventoryBurnExecutor.sol";

/// @notice Minimal Ekubo Core singleton interface for flash-accounting locks.
interface IEkuboCore {
    function lock() external;
}

/// @notice Zero-inventory, zero-flash-loan-fee pure-atomic rETH burn executor with Two-Zone
///         custody supporting both Ekubo Core and Uniswap v4 PoolManager flash accounting.
/// @dev Custody invariant: operator-triggered profit sweeps route exclusively to immutable
///      `REVENUE_SINK`, and owner-only emergency rescues route exclusively to immutable `TREASURY`.
///      There is no arbitrary recipient withdrawal surface and no arbitrary call proxy.
///
///      Execution invariant: zero persistent SSTOREs occur during atomic execution. A single cold
///      SLOAD of bit-packed `_hotConfig` validates operator fast-path auth, pause, allowlist
///      enforcement, and bribe ceiling; EIP-1153 transient storage holds the reentrancy mutex,
///      single-use callback gates (`EKUBO_CORE` / `UNIV4_POOL_MANAGER`), and callback parameters.
///      Starting from `0 wei` ETH and `0 wei` rETH balance, the contract draws rETH on credit via
///      singleton flash accounting, burns rETH directly on Rocket Pool for native ETH, settles the
///      exact ETH debt back to the singleton, enforces `ethAfter >= ethBefore + minNetEthAfterBribe
///      + bribeWei`, pays the capped builder bribe to `block.coinbase`, and retains net ETH profit.
contract OasisAtomicRethBurnExecutor is Ownable2Step, IUnlockCallback {
    using SafeERC20 for IERC20;

    /// @notice Bounded pure-atomic Ekubo Core ETH/rETH swap-and-burn intent.
    struct EkuboBurnParams {
        uint64 deadline;
        bytes32 poolConfig;
        uint96 sqrtRatioLimit;
        int128 swapAmount;
        uint32 skipAhead;
        uint256 minRethOut;
        uint256 bribeWei;
        uint256 minNetEthAfterBribe;
        address[] minipools;
    }

    /// @notice Bounded pure-atomic Uniswap v4 PoolManager ETH/rETH swap-and-burn intent.
    struct UniV4BurnParams {
        uint64 deadline;
        PoolKey poolKey;
        int256 amountSpecified;
        uint160 sqrtPriceLimitX96;
        uint256 minRethOut;
        uint256 bribeWei;
        uint256 minNetEthAfterBribe;
        address[] minipools;
    }

    /// @notice Bounded pure-atomic nested Ekubo Core + Uniswap v4 split swap-and-burn intent.
    struct EkuboUniV4SplitParams {
        uint64 deadline;
        bytes32 ekuboPoolConfig;
        uint96 ekuboSqrtRatioLimit;
        int128 ekuboSwapAmount;
        uint32 ekuboSkipAhead;
        PoolKey uniV4PoolKey;
        int256 uniV4AmountSpecified;
        uint160 uniV4SqrtPriceLimitX96;
        uint256 minTotalRethOut;
        uint256 bribeWei;
        uint256 minNetEthAfterBribe;
        address[] minipools;
    }

    uint256 private constant _MAX_MINIPOOLS = 8;
    uint256 private constant _DEFAULT_MAX_BRIBE_WEI = 0.05 ether;
    uint24 private constant _UNIV4_MAX_LP_FEE = 1_000_000;
    uint160 private constant _UNIV4_MIN_SQRT_PRICE = 4295128739;
    uint160 private constant _UNIV4_MAX_SQRT_PRICE =
        1461446703485210103287273052203988822378723970342;

    // Bit layout of single-slot `_hotConfig` (256 bits total — one cold SLOAD for all guards):
    //   [0..159]   fastOperator             (address, 160 bits)
    //   [160]      paused                   (bool, 1 bit)
    //   [161]      enforceMinipoolAllowlist (bool, 1 bit)
    //   [162..225] maxBribeWei              (uint64, 64 bits; <= ~18.44 ETH per tx)
    //   [226..255] reserved                 (30 bits, 0)
    uint256 private constant _OPERATOR_MASK = type(uint160).max;
    uint256 private constant _PAUSED_BIT = uint256(1) << 160;
    uint256 private constant _ALLOWLIST_BIT = uint256(1) << 161;
    uint256 private constant _MAX_BRIBE_SHIFT = 162;
    uint256 private constant _MAX_BRIBE_MASK = type(uint64).max;

    uint256 private constant _UNLOCKED = 0;
    uint256 private constant _LOCKED = 1;

    uint256 private constant _CB_NONE = 0;
    uint256 private constant _CB_EKUBO = 1;
    uint256 private constant _CB_UNIV4 = 2;
    uint256 private constant _CB_SPLIT_EKUBO = 3;
    uint256 private constant _CB_SPLIT_UNIV4 = 4;

    // EIP-1153 transient storage slots: uint256(keccak256(label)) - 1.
    uint256 private constant _TSLOT_LOCK =
        0xcd941cab26353ad5b9f6396e85aec143484a52b2c937c6087f30c41370744635;
    uint256 private constant _TSLOT_CALLBACK =
        0x67bdf3ac75df00e712b202291d85588887b0e5951afcc06fb907ee6e7b6507c5;
    uint256 private constant _TSLOT_EKUBO_CONFIG =
        0x8c4eb7572cc9bfdd33fc3c598615bee55634bf9f8d3665d5d503c856dacfe72f;
    uint256 private constant _TSLOT_EKUBO_SWAP =
        0x790ff38b5245c4d4ec1fce0aeb7e331541d87597253556de3f056ce42239f0a2;
    uint256 private constant _TSLOT_UNIV4_KEY =
        0xb2555ab4e96ca585e4a8815eb4aa4c0979e72d597eb8028896fdcc37c10bec19;
    uint256 private constant _TSLOT_UNIV4_AMOUNT =
        0x3365eb401a3e1cea22abbd5e66ab381abdea02dc5c0ed1c3cc3a67ffcb584d3c;
    uint256 private constant _TSLOT_SPLIT_EKUBO_LEG =
        0x443e59d01bcb3742ed0076a881c2bd5e16ebdf7b5ac36535a673f9767d74b08d;
    uint256 private constant _TSLOT_RES_PACKED =
        0x778346b692666293d973117b8c796998429786da69174f830146090ec923abd9;
    uint256 private constant _TSLOT_RES_REDEEMED =
        0x11d32e57a75778dc3a3e28a50faec92c82167825278b562a30e0e27c5624f25a;

    error ZeroAddress();
    error ZeroAmount();
    error NoStateChange();
    error ConfigValueOutOfBounds(uint256 value, uint256 maxAllowed);
    error ExecutorPaused();
    error ReentrantCall();
    error UnauthorizedOperator(address caller);
    error UnauthorizedPauseCaller(address caller);
    error UnauthorizedCallbackCaller(address caller);
    error UnexpectedCallback();
    error UnexpectedCallbackData();
    error CallbackNotInvoked();
    error DeadlinePassed(uint64 deadline);
    error TooManyMinipools(uint256 count);
    error UnapprovedMinipool(address minipool);
    error BribeExceedsCap(uint256 bribeWei, uint256 maxBribeWei);
    error InvalidPoolConfig();
    error DisallowedEkuboExtension(address extension);
    error ZeroSqrtRatioLimit();
    error InvalidSwapAmount(int128 swapAmount);
    error InvalidSwapReturnData(uint256 size);
    error UnexpectedSwapDeltas(int128 delta0, int128 delta1);
    error InvalidUniV4PoolKey();
    error InvalidUniV4AmountSpecified(int256 amountSpecified);
    error InvalidSqrtPriceLimit(uint160 sqrtPriceLimitX96);
    error InsufficientRethOut(uint256 rethOut, uint256 minRethOut);
    error InsufficientBurnProceeds(uint256 ethRedeemed, uint256 ethOwed);
    error EkuboPaymentFailed();
    error UnexpectedSettlementAmount(uint256 settled, uint256 expected);
    error InsufficientNetEthAfterBribe(
        uint256 grossProfit, uint256 bribeWei, uint256 minNetEthAfterBribe
    );
    error BribeTransferFailed();
    error EthTransferFailed();

    event ProfitSwept(
        address indexed token, address indexed revenueSink, uint256 amount, address indexed actor
    );
    event EmergencyRescued(
        address indexed token, address indexed treasury, uint256 amount, address indexed actor
    );
    event GuardianSet(address indexed oldGuardian, address indexed newGuardian);
    event OperatorSet(address indexed operator, bool allowed, address indexed actor);
    event ApprovedMinipoolSet(address indexed minipool, bool allowed, address indexed actor);
    event MinipoolAllowlistEnforcedSet(bool enforced, address indexed actor);
    event MaxBribeSet(uint256 oldMaxBribeWei, uint256 newMaxBribeWei, address indexed actor);
    event PausedSet(bool paused, address indexed actor);

    // Immutable references use SCREAMING_SNAKE per Solidity convention.
    // slither-disable-next-line naming-convention
    IRocketTokenRETH public immutable RETH_TOKEN;
    // slither-disable-next-line naming-convention
    address public immutable EKUBO_CORE;
    // slither-disable-next-line naming-convention
    IPoolManager public immutable UNIV4_POOL_MANAGER;
    // slither-disable-next-line naming-convention
    address public immutable TREASURY;
    // slither-disable-next-line naming-convention
    address public immutable REVENUE_SINK;

    // Single hot-path storage slot packs active operator + paused + allowlist + bribe cap
    // into 256 bits so atomic execution pays ONE cold SLOAD for all four invariants.
    uint256 private _hotConfig;

    // Emergency pause-only guardian; untouched by hot-path atomic execution.
    address public guardian;

    mapping(address operator => bool allowed) public isOperator;
    mapping(address minipool => bool allowed) public approvedMinipools;

    modifier onlyOwnerOrOperator() {
        _checkOwnerOrOperator();
        _;
    }

    modifier nonReentrant() {
        if (_tload(_TSLOT_LOCK) != _UNLOCKED) revert ReentrantCall();
        _tstore(_TSLOT_LOCK, _LOCKED);
        _;
        _tstore(_TSLOT_LOCK, _UNLOCKED);
    }

    constructor(
        address rethToken_,
        address ekuboCore_,
        address uniV4PoolManager_,
        address owner_,
        address guardian_,
        address treasury_,
        address revenueSink_
    ) Ownable(owner_) {
        if (
            rethToken_ == address(0) || ekuboCore_ == address(0) || uniV4PoolManager_ == address(0)
                || owner_ == address(0) || guardian_ == address(0) || treasury_ == address(0)
                || revenueSink_ == address(0)
        ) revert ZeroAddress();
        RETH_TOKEN = IRocketTokenRETH(rethToken_);
        EKUBO_CORE = ekuboCore_;
        UNIV4_POOL_MANAGER = IPoolManager(uniV4PoolManager_);
        TREASURY = treasury_;
        REVENUE_SINK = revenueSink_;
        guardian = guardian_;
        _hotConfig = _ALLOWLIST_BIT | (_DEFAULT_MAX_BRIBE_WEI << _MAX_BRIBE_SHIFT);
    }

    /// @notice Accept native ETH returned from `RETH_TOKEN.burn`.
    receive() external payable { }

    /// @notice Whether execution and profit sweeps are currently paused.
    function paused() external view returns (bool) {
        return (_hotConfig & _PAUSED_BIT) != 0;
    }

    /// @notice Whether pre-burn minipool distribution requires explicit allowlisting.
    function enforceMinipoolAllowlist() external view returns (bool) {
        return (_hotConfig & _ALLOWLIST_BIT) != 0;
    }

    /// @notice Maximum per-transaction builder bribe ceiling in wei.
    function maxBribeWei() external view returns (uint256) {
        return (_hotConfig >> _MAX_BRIBE_SHIFT) & _MAX_BRIBE_MASK;
    }

    /// @notice Rotate the emergency guardian address.
    function setGuardian(address newGuardian) external onlyOwner {
        if (newGuardian == address(0)) revert ZeroAddress();
        address oldGuardian = guardian;
        if (newGuardian == oldGuardian) revert NoStateChange();
        guardian = newGuardian;
        emit GuardianSet(oldGuardian, newGuardian);
    }

    /// @notice Toggle pause state. Owner may pause or unpause; guardian may only pause.
    function setPaused(bool paused_) external {
        bool callerIsOwner = msg.sender == owner();
        if (!callerIsOwner && !(msg.sender == guardian && paused_)) {
            revert UnauthorizedPauseCaller(msg.sender);
        }
        uint256 cfg = _hotConfig;
        bool currentlyPaused = (cfg & _PAUSED_BIT) != 0;
        if (currentlyPaused == paused_) revert NoStateChange();
        _hotConfig = paused_ ? (cfg | _PAUSED_BIT) : (cfg & ~_PAUSED_BIT);
        emit PausedSet(paused_, msg.sender);
    }

    /// @notice Grant or revoke operator execution and profit-sweep authority.
    function setOperator(address operator, bool allowed) external onlyOwner {
        if (operator == address(0)) revert ZeroAddress();
        if (isOperator[operator] == allowed) revert NoStateChange();
        // Event `OperatorSet` is emitted immediately below.
        // forge-lint: disable-next-line(missing-events-access-control)
        isOperator[operator] = allowed;
        uint256 cfg = _hotConfig;
        if (allowed) {
            _hotConfig = (cfg & ~_OPERATOR_MASK) | uint256(uint160(operator));
        } else if ((cfg & _OPERATOR_MASK) == uint256(uint160(operator))) {
            _hotConfig = cfg & ~_OPERATOR_MASK;
        }
        emit OperatorSet(operator, allowed, msg.sender);
    }

    /// @notice Allowlist or revoke a Rocket Pool minipool for pre-burn reward distribution.
    function setApprovedMinipool(address minipool, bool allowed) external onlyOwner {
        if (minipool == address(0)) revert ZeroAddress();
        if (approvedMinipools[minipool] == allowed) revert NoStateChange();
        approvedMinipools[minipool] = allowed;
        emit ApprovedMinipoolSet(minipool, allowed, msg.sender);
    }

    /// @notice Toggle whether pre-burn minipool distribution requires explicit allowlisting.
    function setEnforceMinipoolAllowlist(bool enforced) external onlyOwner {
        uint256 cfg = _hotConfig;
        bool currentlyEnforced = (cfg & _ALLOWLIST_BIT) != 0;
        if (currentlyEnforced == enforced) revert NoStateChange();
        _hotConfig = enforced ? (cfg | _ALLOWLIST_BIT) : (cfg & ~_ALLOWLIST_BIT);
        emit MinipoolAllowlistEnforcedSet(enforced, msg.sender);
    }

    /// @notice Update the per-transaction builder bribe ceiling in wei.
    function setMaxBribeWei(uint256 newMaxBribeWei) external onlyOwner {
        if (newMaxBribeWei > _MAX_BRIBE_MASK) {
            revert ConfigValueOutOfBounds(newMaxBribeWei, _MAX_BRIBE_MASK);
        }
        uint256 cfg = _hotConfig;
        uint256 oldMaxBribeWei = (cfg >> _MAX_BRIBE_SHIFT) & _MAX_BRIBE_MASK;
        if (oldMaxBribeWei == newMaxBribeWei) revert NoStateChange();
        _hotConfig =
            (cfg & ~(_MAX_BRIBE_MASK << _MAX_BRIBE_SHIFT)) | (newMaxBribeWei << _MAX_BRIBE_SHIFT);
        emit MaxBribeSet(oldMaxBribeWei, newMaxBribeWei, msg.sender);
    }

    /// @notice Execute a zero-inventory, zero-flash-loan-fee pure-atomic rETH burn via Ekubo Core.
    /// @dev Zero persistent SSTOREs on the hot path. Distributes optional validated minipools, opens
    ///      an Ekubo Core lock, swaps native ETH -> rETH, withdraws rETH, burns on Rocket Pool,
    ///      settles native ETH directly to Ekubo Core, verifies net ETH profit >= bribe + floor,
    ///      and pays the capped coinbase bribe.
    function executeAtomicBurnEkubo(EkuboBurnParams calldata params)
        external
        nonReentrant
        returns (uint256 rethBurned, uint256 ethOwed, uint256 ethRedeemed, uint256 netEthProfit)
    {
        bool checkAllowlist = _validateHotPath(params.deadline, params.bribeWei);

        uint256 swapPacked = _validateAndPackEkuboSwap(
            params.poolConfig, params.sqrtRatioLimit, params.swapAmount, params.skipAhead
        );

        _validateAndDistributeMinipools(params.minipools, checkAllowlist);

        _tstore(_TSLOT_EKUBO_CONFIG, uint256(params.poolConfig));
        _tstore(_TSLOT_EKUBO_SWAP, swapPacked);
        _tstore(_TSLOT_CALLBACK, _CB_EKUBO);

        // `nonReentrant` guards execution; balance delta measures authoritative net ETH gain.
        // forge-lint: disable-start(reentrancy-balance)
        // slither-disable-start reentrancy-balance
        uint256 ethBefore = address(this).balance;
        IEkuboCore(EKUBO_CORE).lock();
        uint256 ethAfter = address(this).balance;
        // slither-disable-end reentrancy-balance
        // forge-lint: disable-end(reentrancy-balance)

        return _finalizeSettlement(
            ethBefore, ethAfter, params.minRethOut, params.bribeWei, params.minNetEthAfterBribe
        );
    }

    /// @notice Execute a zero-inventory, zero-flash-loan-fee pure-atomic split rETH burn across
    ///         BOTH Ekubo Core and Uniswap v4 via nested flash accounting (`Ekubo.lock()` ->
    ///         `UniV4.unlock()` -> single `rETH.burn(ekuboRethOut + uniV4RethOut)` -> settle BOTH).
    /// @dev Zero persistent SSTOREs on the hot path. Saves an entire Rocket Pool `rETH.burn` call
    ///      compared to two separate single-venue burns while enforcing identical Two-Zone custody,
    ///      EIP-1153 `nonReentrant`, and strict two-stage single-use callback authentication.
    function executeAtomicBurnEkuboUniV4Split(EkuboUniV4SplitParams calldata params)
        external
        nonReentrant
        returns (uint256 rethBurned, uint256 ethOwed, uint256 ethRedeemed, uint256 netEthProfit)
    {
        bool checkAllowlist = _validateHotPath(params.deadline, params.bribeWei);

        uint256 swapPacked = _validateAndPackEkuboSwap(
            params.ekuboPoolConfig,
            params.ekuboSqrtRatioLimit,
            params.ekuboSwapAmount,
            params.ekuboSkipAhead
        );
        uint256 keyPacked = _validateAndPackUniV4Key(
            params.uniV4PoolKey, params.uniV4AmountSpecified, params.uniV4SqrtPriceLimitX96
        );

        _validateAndDistributeMinipools(params.minipools, checkAllowlist);

        _tstore(_TSLOT_EKUBO_CONFIG, uint256(params.ekuboPoolConfig));
        _tstore(_TSLOT_EKUBO_SWAP, swapPacked);
        _tstore(_TSLOT_UNIV4_KEY, keyPacked);
        // Signed two's complement bit-pattern preserved identically across transient storage.
        // forge-lint: disable-next-line(unsafe-typecast)
        _tstore(_TSLOT_UNIV4_AMOUNT, uint256(params.uniV4AmountSpecified));
        _tstore(_TSLOT_CALLBACK, _CB_SPLIT_EKUBO);

        // `nonReentrant` guards execution; balance delta measures authoritative net ETH gain.
        // forge-lint: disable-start(reentrancy-balance)
        // slither-disable-start reentrancy-balance
        uint256 ethBefore = address(this).balance;
        IEkuboCore(EKUBO_CORE).lock();
        uint256 ethAfter = address(this).balance;
        // slither-disable-end reentrancy-balance
        // forge-lint: disable-end(reentrancy-balance)

        return _finalizeSettlement(
            ethBefore, ethAfter, params.minTotalRethOut, params.bribeWei, params.minNetEthAfterBribe
        );
    }

    /// @notice Ekubo Core lock callback (canonical selector `0x00000000`).
    /// @dev Authenticated strictly by `msg.sender == EKUBO_CORE` and single-use transient flag
    ///      `_TSLOT_CALLBACK` (`_CB_EKUBO` or `_CB_SPLIT_EKUBO`), cleared prior to any external
    ///      call.
    // Canonical Ekubo Core callback name whose 4-byte selector hashes to `0x00000000`.
    // forge-lint: disable-next-line(mixed-case-function)
    // slither-disable-next-line naming-convention
    function locked_6416899205(uint256) external {
        if (msg.sender != EKUBO_CORE) revert UnauthorizedCallbackCaller(msg.sender);
        uint256 cb = _tload(_TSLOT_CALLBACK);
        if (cb != _CB_EKUBO && cb != _CB_SPLIT_EKUBO) revert UnexpectedCallback();
        _tstore(_TSLOT_CALLBACK, _CB_NONE);

        // Transient parameter slots are unconditionally overwritten before `_CB_EKUBO` /
        // `_CB_SPLIT_EKUBO` is armed and auto-cleared by EIP-1153 at transaction end.
        bytes32 poolConfig = bytes32(_tload(_TSLOT_EKUBO_CONFIG));
        uint256 swapPacked = _tload(_TSLOT_EKUBO_SWAP);

        (int128 delta0, int128 delta1) = _ekuboSwap(poolConfig, swapPacked);
        if (delta0 <= 0 || delta1 >= 0) revert UnexpectedSwapDeltas(delta0, delta1);

        // `delta0 > 0` fits in [1, 2^127-1]; `delta1 < 0` gives `-int256(delta1)` in [1, 2^127].
        // forge-lint: disable-next-line(unsafe-typecast)
        uint128 ethOwed = uint128(uint256(int256(delta0)));
        // forge-lint: disable-next-line(unsafe-typecast)
        uint128 rethOut = uint128(uint256(-int256(delta1)));

        _ekuboWithdraw(rethOut);

        if (cb == _CB_EKUBO) {
            uint256 ethRedeemed = _burnRethForEth(rethOut, ethOwed);
            _payEkubo(ethOwed);

            _tstore(_TSLOT_RES_PACKED, uint256(rethOut) | (uint256(ethOwed) << 128));
            _tstore(_TSLOT_RES_REDEEMED, ethRedeemed);
            return;
        }

        // Nested split stage 2: hand Ekubo leg amounts to UniV4 `unlockCallback`, execute the
        // nested UniV4 leg + combined single `rETH.burn`, verify callback execution, then pay
        // Ekubo native ETH debt.
        _tstore(_TSLOT_SPLIT_EKUBO_LEG, uint256(rethOut) | (uint256(ethOwed) << 128));
        _tstore(_TSLOT_CALLBACK, _CB_SPLIT_UNIV4);

        bytes memory unlockResult = UNIV4_POOL_MANAGER.unlock("");
        if (unlockResult.length != 0) revert UnexpectedCallbackData();
        if (_tload(_TSLOT_CALLBACK) != _CB_NONE) revert CallbackNotInvoked();

        _payEkubo(ethOwed);
    }

    /// @notice Execute a zero-inventory, zero-flash-loan-fee pure-atomic rETH burn via Uniswap v4.
    /// @dev Restricts `poolKey` to direct native-ETH / `RETH_TOKEN` hookless pools
    ///      (`currency0 == address(0)`, `currency1 == RETH_TOKEN`, `hooks == address(0)`).
    function executeAtomicBurnUniV4(UniV4BurnParams calldata params)
        external
        nonReentrant
        returns (uint256 rethBurned, uint256 ethOwed, uint256 ethRedeemed, uint256 netEthProfit)
    {
        bool checkAllowlist = _validateHotPath(params.deadline, params.bribeWei);

        uint256 keyPacked = _validateAndPackUniV4Key(
            params.poolKey, params.amountSpecified, params.sqrtPriceLimitX96
        );

        _validateAndDistributeMinipools(params.minipools, checkAllowlist);

        _tstore(_TSLOT_UNIV4_KEY, keyPacked);
        // Signed two's complement bit-pattern preserved identically across transient storage.
        // forge-lint: disable-next-line(unsafe-typecast)
        _tstore(_TSLOT_UNIV4_AMOUNT, uint256(params.amountSpecified));
        _tstore(_TSLOT_CALLBACK, _CB_UNIV4);

        // `nonReentrant` guards execution; balance delta measures authoritative net ETH gain.
        // forge-lint: disable-start(reentrancy-balance)
        // slither-disable-start reentrancy-balance
        uint256 ethBefore = address(this).balance;
        bytes memory unlockResult = UNIV4_POOL_MANAGER.unlock("");
        uint256 ethAfter = address(this).balance;
        // slither-disable-end reentrancy-balance
        // forge-lint: disable-end(reentrancy-balance)

        if (unlockResult.length != 0) revert UnexpectedCallbackData();

        return _finalizeSettlement(
            ethBefore, ethAfter, params.minRethOut, params.bribeWei, params.minNetEthAfterBribe
        );
    }

    /// @notice Canonical Uniswap v4 `PoolManager` unlock callback (`0x91dd7346`).
    /// @dev Authenticated strictly by `msg.sender == address(UNIV4_POOL_MANAGER)`, empty callback
    ///      data, and single-use transient flag `_TSLOT_CALLBACK` (`_CB_UNIV4` or
    ///      `_CB_SPLIT_UNIV4`).
    function unlockCallback(bytes calldata data) external override returns (bytes memory) {
        if (msg.sender != address(UNIV4_POOL_MANAGER)) {
            revert UnauthorizedCallbackCaller(msg.sender);
        }
        uint256 cb = _tload(_TSLOT_CALLBACK);
        if (cb != _CB_UNIV4 && cb != _CB_SPLIT_UNIV4) revert UnexpectedCallback();
        if (data.length != 0) revert UnexpectedCallbackData();
        _tstore(_TSLOT_CALLBACK, _CB_NONE);

        // Transient parameter slots are unconditionally overwritten before `_CB_UNIV4` /
        // `_CB_SPLIT_UNIV4` is armed and auto-cleared by EIP-1153 at transaction end.
        uint256 keyPacked = _tload(_TSLOT_UNIV4_KEY);
        // Restore signed two's complement `int256` from transient storage.
        // forge-lint: disable-next-line(unsafe-typecast)
        int256 amountSpecified = int256(_tload(_TSLOT_UNIV4_AMOUNT));

        PoolKey memory key = PoolKey({
            currency0: Currency.wrap(address(0)),
            currency1: Currency.wrap(address(RETH_TOKEN)),
            // Bounded bit-slices packed in `_validateAndPackUniV4Key`.
            // forge-lint: disable-next-line(unsafe-typecast)
            fee: uint24(keyPacked),
            // forge-lint: disable-next-line(unsafe-typecast)
            tickSpacing: int24(uint24(keyPacked >> 24)),
            hooks: IHooks(address(0))
        });

        BalanceDelta delta = UNIV4_POOL_MANAGER.swap(
            key,
            SwapParams({
                zeroForOne: true,
                amountSpecified: amountSpecified,
                // Bounded 160-bit slice packed in `_validateAndPackUniV4Key`.
                // forge-lint: disable-next-line(unsafe-typecast)
                sqrtPriceLimitX96: uint160(keyPacked >> 48)
            }),
            ""
        );

        int128 amount0 = delta.amount0();
        int128 amount1 = delta.amount1();
        if (amount0 >= 0 || amount1 <= 0) revert UnexpectedSwapDeltas(amount0, amount1);

        // `amount0 < 0` gives `-int256(amount0)` in [1, 2^127]; `amount1 > 0` in [1, 2^127-1].
        // forge-lint: disable-next-line(unsafe-typecast)
        uint128 uniV4EthOwed = uint128(uint256(-int256(amount0)));
        // forge-lint: disable-next-line(unsafe-typecast)
        uint128 uniV4RethOut = uint128(uint256(int256(amount1)));

        UNIV4_POOL_MANAGER.take(Currency.wrap(address(RETH_TOKEN)), address(this), uniV4RethOut);

        uint128 totalRethOut = uniV4RethOut;
        uint128 totalEthOwed = uniV4EthOwed;
        if (cb == _CB_SPLIT_UNIV4) {
            uint256 ekuboLeg = _tload(_TSLOT_SPLIT_EKUBO_LEG);
            // Checked `uint128` addition guarantees clean packing into `_TSLOT_RES_PACKED`;
            // mathematically bounded by `2^127 + (2^127 - 1) == type(uint128).max`.
            // forge-lint: disable-next-line(unsafe-typecast)
            totalRethOut += uint128(ekuboLeg);
            // forge-lint: disable-next-line(unsafe-typecast)
            totalEthOwed += uint128(ekuboLeg >> 128);
        }

        uint256 ethRedeemed = _burnRethForEth(totalRethOut, totalEthOwed);

        // Canonical `@uniswap/v4-core@1.0.2` `PoolManager._settle` reads `CurrencyReserves` first
        // and reverts `NonzeroNativeValue()` if any prior call in the same transaction (composed
        // multicall or minipool withdrawal callback) left an ERC-20 synced. Resetting via
        // `sync(address(0))` prevents that DoS vector per `PoolManager.sol` (`_settle`).
        UNIV4_POOL_MANAGER.sync(Currency.wrap(address(0)));
        // Destination is strictly immutable `UNIV4_POOL_MANAGER`.
        // forge-lint: disable-next-line(arbitrary-send-eth)
        uint256 settled = UNIV4_POOL_MANAGER.settle{ value: uniV4EthOwed }();
        if (settled != uniV4EthOwed) revert UnexpectedSettlementAmount(settled, uniV4EthOwed);

        _tstore(_TSLOT_RES_PACKED, uint256(totalRethOut) | (uint256(totalEthOwed) << 128));
        _tstore(_TSLOT_RES_REDEEMED, ethRedeemed);
        return "";
    }

    /// @notice Sweep ERC-20 profit exclusively to immutable `REVENUE_SINK`.
    function sweepProfitToRevenueSink(address token, uint256 amount)
        external
        nonReentrant
        onlyOwnerOrOperator
    {
        if ((_hotConfig & _PAUSED_BIT) != 0) revert ExecutorPaused();
        if (token == address(0)) revert ZeroAddress();
        if (amount == 0) revert ZeroAmount();
        emit ProfitSwept(token, REVENUE_SINK, amount, msg.sender);
        IERC20(token).safeTransfer(REVENUE_SINK, amount);
    }

    /// @notice Sweep ETH profit exclusively to immutable `REVENUE_SINK`.
    function sweepEthToRevenueSink(uint256 amount) external nonReentrant onlyOwnerOrOperator {
        if ((_hotConfig & _PAUSED_BIT) != 0) revert ExecutorPaused();
        if (amount == 0) revert ZeroAmount();
        emit ProfitSwept(address(0), REVENUE_SINK, amount, msg.sender);
        _sendEth(REVENUE_SINK, amount, false);
    }

    /// @notice Owner-only emergency ERC-20 rescue routing exclusively to immutable `TREASURY`.
    function emergencyRescueToken(address token, uint256 amount) external nonReentrant onlyOwner {
        if (token == address(0)) revert ZeroAddress();
        if (amount == 0) revert ZeroAmount();
        emit EmergencyRescued(token, TREASURY, amount, msg.sender);
        IERC20(token).safeTransfer(TREASURY, amount);
    }

    /// @notice Owner-only emergency ETH rescue routing exclusively to immutable `TREASURY`.
    function emergencyRescueEth(uint256 amount) external nonReentrant onlyOwner {
        if (amount == 0) revert ZeroAmount();
        emit EmergencyRescued(address(0), TREASURY, amount, msg.sender);
        _sendEth(TREASURY, amount, false);
    }

    function _checkOwnerOrOperator() private view {
        if (!isOperator[msg.sender] && msg.sender != owner()) {
            revert UnauthorizedOperator(msg.sender);
        }
    }

    function _validateHotPath(uint64 deadline, uint256 bribeWei)
        private
        view
        returns (bool checkAllowlist)
    {
        uint256 cfg = _hotConfig;
        if ((cfg & _OPERATOR_MASK) != uint256(uint160(msg.sender))) {
            _checkOwnerOrOperator();
        }
        if ((cfg & _PAUSED_BIT) != 0) revert ExecutorPaused();

        // Short-lived bundle expiry deadline against bounded block timestamps.
        // forge-lint: disable-start(block-timestamp)
        // slither-disable-start timestamp
        if (block.timestamp > deadline) revert DeadlinePassed(deadline);
        // slither-disable-end timestamp
        // forge-lint: disable-end(block-timestamp)

        if (bribeWei != 0) {
            uint256 bribeCap = (cfg >> _MAX_BRIBE_SHIFT) & _MAX_BRIBE_MASK;
            if (bribeWei > bribeCap) revert BribeExceedsCap(bribeWei, bribeCap);
        }
        checkAllowlist = (cfg & _ALLOWLIST_BIT) != 0;
    }

    function _validateAndPackEkuboSwap(
        bytes32 poolConfig,
        uint96 sqrtRatioLimit,
        int128 swapAmount,
        uint32 skipAhead
    ) private pure returns (uint256 swapPacked) {
        if (poolConfig == bytes32(0)) revert InvalidPoolConfig();
        // Upper 20 bytes of Ekubo `PoolConfig` hold the pool extension address.
        // forge-lint: disable-next-line(unsafe-typecast)
        address extension = address(bytes20(poolConfig));
        if (extension != address(0)) revert DisallowedEkuboExtension(extension);
        if (sqrtRatioLimit == 0) revert ZeroSqrtRatioLimit();
        if (swapAmount == 0) revert ZeroAmount();
        if (swapAmount == type(int128).min) revert InvalidSwapAmount(swapAmount);

        // Pack (uint96 sqrtRatioLimit || int128 swapAmount || uint32 skipAhead) into one word.
        // Preserves exact 16-byte two's complement bit-pattern of `int128 swapAmount`.
        // forge-lint: disable-next-line(unsafe-typecast)
        uint256 swapAmountBits = uint256(uint128(swapAmount));
        swapPacked = (uint256(sqrtRatioLimit) << 160) | (swapAmountBits << 32) | uint256(skipAhead);
    }

    function _validateAndPackUniV4Key(
        PoolKey calldata poolKey,
        int256 amountSpecified,
        uint160 sqrtPriceLimitX96
    ) private view returns (uint256 keyPacked) {
        if (
            Currency.unwrap(poolKey.currency0) != address(0)
                || Currency.unwrap(poolKey.currency1) != address(RETH_TOKEN)
                || address(poolKey.hooks) != address(0) || poolKey.tickSpacing <= 0
                || poolKey.fee > _UNIV4_MAX_LP_FEE
        ) {
            revert InvalidUniV4PoolKey();
        }
        if (amountSpecified == 0) revert ZeroAmount();
        if (amountSpecified == type(int256).min) {
            revert InvalidUniV4AmountSpecified(amountSpecified);
        }
        if (
            sqrtPriceLimitX96 <= _UNIV4_MIN_SQRT_PRICE || sqrtPriceLimitX96 >= _UNIV4_MAX_SQRT_PRICE
        ) {
            revert InvalidSqrtPriceLimit(sqrtPriceLimitX96);
        }

        // `tickSpacing > 0` validated above; safe to encode in 24 bits.
        // forge-lint: disable-next-line(unsafe-typecast)
        uint256 tickSpacingBits = uint256(uint24(poolKey.tickSpacing));
        keyPacked =
            uint256(poolKey.fee) | (tickSpacingBits << 24) | (uint256(sqrtPriceLimitX96) << 48);
    }

    function _validateAndDistributeMinipools(address[] calldata minipools, bool checkAllowlist)
        private
    {
        uint256 count = minipools.length;
        if (count > _MAX_MINIPOOLS) revert TooManyMinipools(count);
        // Bounded single-pass loop (`<= 8` minipools); any revert rolls back the entire tx.
        // forge-lint: disable-start(calls-loop,require-revert-in-loop)
        for (uint256 i = 0; i < count;) {
            address mp = minipools[i];
            if (mp == address(0)) revert ZeroAddress();
            if (checkAllowlist && !approvedMinipools[mp]) revert UnapprovedMinipool(mp);
            IRocketMinipool(mp).distributeBalance(true);
            unchecked {
                ++i;
            }
        }
        // forge-lint: disable-end(calls-loop,require-revert-in-loop)
    }

    function _ekuboSwap(bytes32 poolConfig, uint256 swapPacked)
        private
        returns (int128 delta0, int128 delta1)
    {
        address ekuboCore = EKUBO_CORE;
        address rethToken = address(RETH_TOKEN);
        uint256 rdsize;
        uint256 word0;
        // Exact 132-byte Ekubo Core packed swap call (`0x00000000`, token0=0, token1=rETH,
        // poolConfig, sqrtRatioLimit, swapAmount, skipAhead) with 64-byte return decode.
        // Temporary free memory at `fmp` is restored to zero before exit (memory-safe).
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            let fmp := mload(0x40)
            mstore(fmp, 0)
            mstore(add(fmp, 32), 0)
            mstore(add(fmp, 36), rethToken)
            mstore(add(fmp, 68), poolConfig)
            mstore(add(fmp, 100), swapPacked)

            let ok := call(gas(), ekuboCore, 0, fmp, 132, 0x00, 32)
            rdsize := returndatasize()
            if iszero(ok) {
                returndatacopy(fmp, 0, rdsize)
                revert(fmp, rdsize)
            }
            word0 := mload(0x00)

            delta0 := sar(128, word0)
            delta1 := signextend(15, word0)
        }
        if (rdsize < 64) revert InvalidSwapReturnData(rdsize);
    }

    function _ekuboWithdraw(uint128 rethOut) private {
        address ekuboCore = EKUBO_CORE;
        address rethToken = address(RETH_TOKEN);
        // Exact 60-byte Ekubo Core packed withdraw payload:
        // `abi.encodePacked(bytes4(0x3ccfd60b), address(RETH_TOKEN), address(this), rethOut)`.
        // Uses scratch space `0x00..0x3f` (64 bytes) exclusively (memory-safe).
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            let selfAddr := address()
            let cleanRethOut := and(rethOut, 0xffffffffffffffffffffffffffffffff)
            mstore(0x00, or(shl(224, 0x3ccfd60b), or(shl(64, rethToken), shr(96, selfAddr))))
            mstore(0x20, or(shl(160, selfAddr), shl(32, cleanRethOut)))

            let ok := call(gas(), ekuboCore, 0, 0x00, 60, 0, 0)
            if iszero(ok) {
                let fmp := mload(0x40)
                returndatacopy(fmp, 0, returndatasize())
                revert(fmp, returndatasize())
            }
        }
    }

    function _burnRethForEth(uint256 rethAmount, uint256 minProceedsWei)
        private
        returns (uint256 ethRedeemed)
    {
        // `nonReentrant` and single-use callback token guard execution; balance delta measures
        // authoritative native ETH received from Rocket Pool `rETH.burn`.
        // forge-lint: disable-start(reentrancy-balance)
        // slither-disable-start reentrancy-balance
        uint256 ethBeforeBurn = address(this).balance;
        RETH_TOKEN.burn(rethAmount);
        uint256 ethAfterBurn = address(this).balance;
        // slither-disable-end reentrancy-balance
        // forge-lint: disable-end(reentrancy-balance)

        unchecked {
            ethRedeemed = ethAfterBurn > ethBeforeBurn ? ethAfterBurn - ethBeforeBurn : 0;
        }
        if (ethRedeemed < minProceedsWei) {
            revert InsufficientBurnProceeds(ethRedeemed, minProceedsWei);
        }
    }

    function _payEkubo(uint256 ethOwed) private {
        // Destination is strictly immutable `EKUBO_CORE`; reachable only inside `locked_6416899205`
        // after authenticating `msg.sender == EKUBO_CORE` and consuming `_CB_EKUBO`.
        // forge-lint: disable-start(arbitrary-send-eth)
        // slither-disable-next-line arbitrary-send-eth,low-level-calls
        (bool ok,) = EKUBO_CORE.call{ value: ethOwed }("");
        // forge-lint: disable-end(arbitrary-send-eth)
        if (!ok) revert EkuboPaymentFailed();
    }

    function _finalizeSettlement(
        uint256 ethBefore,
        uint256 ethAfter,
        uint256 minRethOut,
        uint256 bribeWei,
        uint256 minNetEthAfterBribe
    )
        private
        returns (uint256 rethBurned, uint256 ethOwed, uint256 ethRedeemed, uint256 netEthProfit)
    {
        if (_tload(_TSLOT_CALLBACK) != _CB_NONE) revert CallbackNotInvoked();

        uint256 resPacked = _tload(_TSLOT_RES_PACKED);
        rethBurned = resPacked & type(uint128).max;
        ethOwed = resPacked >> 128;
        if (rethBurned < minRethOut) revert InsufficientRethOut(rethBurned, minRethOut);

        if (ethAfter < ethBefore) {
            revert InsufficientNetEthAfterBribe(0, bribeWei, minNetEthAfterBribe);
        }
        uint256 grossProfit;
        unchecked {
            grossProfit = ethAfter - ethBefore;
        }
        if (grossProfit < bribeWei) {
            revert InsufficientNetEthAfterBribe(grossProfit, bribeWei, minNetEthAfterBribe);
        }
        unchecked {
            netEthProfit = grossProfit - bribeWei;
        }
        if (netEthProfit < minNetEthAfterBribe) {
            revert InsufficientNetEthAfterBribe(grossProfit, bribeWei, minNetEthAfterBribe);
        }
        if (bribeWei != 0) {
            _sendEth(block.coinbase, bribeWei, true);
        }

        // Result transient slots are guarded by `_TSLOT_CALLBACK == _CB_NONE` above and
        // unconditionally overwritten inside each callback before returning.
        ethRedeemed = _tload(_TSLOT_RES_REDEEMED);
    }

    function _sendEth(address recipient, uint256 amount, bool isBribe) private {
        // Recipient is strictly constrained to immutable `REVENUE_SINK`, immutable `TREASURY`, or
        // `block.coinbase` (for capped builder bribes). `nonReentrant` blocks reentrancy.
        // forge-lint: disable-start(arbitrary-send-eth)
        // slither-disable-next-line low-level-calls
        (bool ok,) = recipient.call{ value: amount }("");
        // forge-lint: disable-end(arbitrary-send-eth)
        if (!ok) {
            if (isBribe) revert BribeTransferFailed();
            revert EthTransferFailed();
        }
    }

    function _tload(uint256 slot) private view returns (uint256 value) {
        // EIP-1153 transient storage read on Cancun EVM; memory-safe single-opcode load.
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            value := tload(slot)
        }
    }

    function _tstore(uint256 slot, uint256 value) private {
        // EIP-1153 transient storage write on Cancun EVM; memory-safe single-opcode store.
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            tstore(slot, value)
        }
    }
}
