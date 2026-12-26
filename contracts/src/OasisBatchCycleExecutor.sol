// SPDX-License-Identifier: BUSL-1.1
pragma solidity 0.8.26;

import { Ownable } from "@openzeppelin/contracts/access/Ownable.sol";
import { Ownable2Step } from "@openzeppelin/contracts/access/Ownable2Step.sol";
import { IERC20 } from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import { SafeERC20 } from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";

import { IUniswapV3SwapCallback } from "./interfaces/IUniswapV3SwapCallback.sol";
import { IV2Pair, IV3Pool, IV3PoolState } from "./OasisAtomicExecutor.sol";

/// @notice Gas-lean EIP-1153 multi-cycle atomic arbitrage executor with dual-plane custody.
/// @dev Custody invariant: operator-triggered profit sweeps route exclusively to immutable
///      `REVENUE_SINK`, and owner-only emergency rescues route exclusively to immutable `TREASURY`.
///      There is no arbitrary recipient withdrawal surface, no ETH receive surface, and no
///      arbitrary call proxy.
///
///      EIP-1153 transient storage holds the reentrancy mutex and single-use V3/Slipstream
///      callback gate, eliminating persistent SSTORE churn across every swap leg while keeping
///      all persistent control fields (`guardian`, `paused`, `lastNonce`) packed in one slot.
contract OasisBatchCycleExecutor is Ownable2Step, IUniswapV3SwapCallback {
    using SafeERC20 for IERC20;

    /// @notice Supported AMM pool adapters (`UNISWAP_V3` covers Uniswap V3 and Slipstream).
    enum PoolKind {
        NONE,
        UNISWAP_V2,
        UNISWAP_V3
    }

    /// @notice Optional slot0 price-band precheck executed before any swap leg.
    struct PrecheckGuard {
        address pool;
        uint160 minSqrtPriceX96;
        uint160 maxSqrtPriceX96;
    }

    /// @notice Single swap leg inside an atomic cycle.
    struct SwapLeg {
        address pool;
        address tokenIn;
        address tokenOut;
        bool zeroForOne;
        uint160 sqrtPriceLimitX96;
        uint24 v2FeeBps;
    }

    /// @notice Single cycle specification inside an atomic batch.
    struct CycleSpec {
        uint256 initialAmount;
        SwapLeg[] legs;
    }

    /// @notice Full bounded multi-cycle batch intent submitted by an authorized operator or owner.
    struct BatchParams {
        uint64 nonce;
        uint64 deadline;
        address profitToken;
        uint256 minNetProfit;
        PrecheckGuard guard;
        CycleSpec[] cycles;
    }

    uint256 private constant _BPS_DENOMINATOR = 10_000;
    uint256 private constant _MAX_INT256 = (uint256(1) << 255) - 1;
    uint256 private constant _MAX_CYCLES = 8;
    uint256 private constant _MIN_LEGS_PER_CYCLE = 2;
    uint256 private constant _MAX_LEGS_PER_CYCLE = 6;
    uint256 private constant _MAX_TOTAL_LEGS = 16;

    uint256 private constant _UNLOCKED = 0;
    uint256 private constant _LOCKED = 1;

    // EIP-1153 transient storage slots: uint256(keccak256(label)) - 1.
    // "oasis.batch.lock"
    uint256 private constant _TSLOT_LOCK =
        0xe46410d3ebf226526d68bd78d755609716b4f567b4df2329c570fa6af2252c67;
    // "oasis.batch.cb.pool"
    uint256 private constant _TSLOT_CB_POOL =
        0x8e8614fd837ad730b8b407ca3e56cb7847ecf0e4678bd48d17d128e82431e461;
    // "oasis.batch.cb.token"
    uint256 private constant _TSLOT_CB_TOKEN =
        0xcfb0df0923322b0a6c4a75f78cb17c0e14f2d8a3140c1473e731e5813961fd4b;
    // "oasis.batch.cb.amount"
    uint256 private constant _TSLOT_CB_AMOUNT =
        0x4f7509fd8b302154f762fc7319b3f5a2983d71c3d24fd2a977e814990b248771;
    // "oasis.batch.cb.zeroForOne"
    uint256 private constant _TSLOT_CB_ZERO_FOR_ONE =
        0x4304b611e23184fe542781c0f372d4099b51e1e713023b4b7e755c3323748320;
    // "oasis.batch.cb.deltaHash" (`uint256(keccak256("oasis.batch.cb.delta0")) - 1`)
    uint256 private constant _TSLOT_CB_DELTA_HASH =
        0xe897164003b5a6d2cdde622adad504341b6f1dcdc70ffa7d5e395dad065b6e38;

    error ZeroAddress();
    error ZeroAmount();
    error NoStateChange();
    error ExecutorPaused();
    error ReentrantCall();
    error UnauthorizedOperator(address caller);
    error UnauthorizedGuardian(address caller);
    error StaleNonce(uint64 nonce, uint64 lastNonce);
    error DeadlinePassed(uint64 deadline);
    error InvalidCycleCount(uint256 count);
    error InvalidLegCount(uint256 count);
    error TooManyTotalLegs(uint256 totalLegs);
    error InvalidCyclePath();
    error UnapprovedToken(address token);
    error UnapprovedPool(address pool);
    error InvalidGuardPool(address pool);
    error InvalidGuardBounds(uint160 minSqrtPriceX96, uint160 maxSqrtPriceX96);
    error InvalidV2FeeBps(uint24 feeBps);
    error InsufficientBalance(address token, uint256 available, uint256 required);
    error InsufficientLiquidity(address pool);
    error InsufficientOutputAmount(address pool);
    error ZeroOutputReceived(address pool, address tokenOut);
    error AmountOverflow(uint256 amount);
    error InvalidCallbackCaller(address caller);
    error InvalidSwapDelta(int256 amount0Delta, int256 amount1Delta);
    error ExcessiveCallbackPayment(uint256 owed, uint256 maxAllowed);
    error InsufficientNetProfit(uint256 balBefore, uint256 balAfter, uint256 minNetProfit);

    event GuardianSet(address indexed oldGuardian, address indexed newGuardian);
    event OperatorSet(address indexed operator, bool allowed, address indexed actor);
    event ApprovedPoolSet(address indexed pool, PoolKind kind, address indexed actor);
    event ApprovedTokenSet(address indexed token, bool allowed, address indexed actor);
    event PausedSet(bool paused, address indexed actor);
    event ProfitSwept(
        address indexed token, address indexed revenueSink, uint256 amount, address indexed actor
    );
    event EmergencyRescued(
        address indexed token, address indexed treasury, uint256 amount, address indexed actor
    );
    event EarlyAborted(uint64 indexed nonce, address indexed pool, uint160 sqrtPriceX96);
    event BatchExecuted(
        uint64 indexed nonce,
        address indexed profitToken,
        uint8 cycleCount,
        uint256 netProfit,
        address indexed actor
    );

    // Immutable custody destinations use SCREAMING_SNAKE per Solidity convention.
    // slither-disable-next-line naming-convention
    address public immutable TREASURY;
    // slither-disable-next-line naming-convention
    address public immutable REVENUE_SINK;

    // Single storage slot packs all persistent control state (20 + 1 + 8 = 29 bytes).
    address public guardian;
    bool public paused;
    uint64 public lastNonce;

    mapping(address operator => bool allowed) public isOperator;
    mapping(address pool => PoolKind kind) public approvedPools;
    mapping(address token => bool allowed) public approvedTokens;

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

    constructor(address initialOwner_, address guardian_, address treasury_, address revenueSink_)
        Ownable(initialOwner_)
    {
        if (
            initialOwner_ == address(0) || guardian_ == address(0) || treasury_ == address(0)
                || revenueSink_ == address(0)
        ) revert ZeroAddress();
        TREASURY = treasury_;
        REVENUE_SINK = revenueSink_;
        guardian = guardian_;
    }

    /// @notice Rotate the emergency guardian address.
    function setGuardian(address newGuardian) external onlyOwner {
        if (newGuardian == address(0)) revert ZeroAddress();
        address oldGuardian = guardian;
        if (newGuardian == oldGuardian) revert NoStateChange();
        guardian = newGuardian;
        emit GuardianSet(oldGuardian, newGuardian);
    }

    /// @notice Grant or revoke operator submission and profit-sweep authority.
    function setOperator(address operator, bool allowed) external onlyOwner {
        if (operator == address(0)) revert ZeroAddress();
        if (isOperator[operator] == allowed) revert NoStateChange();
        // Event `OperatorSet` is emitted immediately below.
        // forge-lint: disable-next-line(missing-events-access-control)
        isOperator[operator] = allowed;
        emit OperatorSet(operator, allowed, msg.sender);
    }

    /// @notice Allowlist or revoke an AMM pool and pin its adapter kind.
    function setApprovedPool(address pool, PoolKind kind) external onlyOwner {
        if (pool == address(0)) revert ZeroAddress();
        if (approvedPools[pool] == kind) revert NoStateChange();
        approvedPools[pool] = kind;
        emit ApprovedPoolSet(pool, kind, msg.sender);
    }

    /// @notice Allowlist or revoke an ERC-20 token for cycle routing.
    function setApprovedToken(address token, bool allowed) external onlyOwner {
        if (token == address(0)) revert ZeroAddress();
        if (approvedTokens[token] == allowed) revert NoStateChange();
        approvedTokens[token] = allowed;
        emit ApprovedTokenSet(token, allowed, msg.sender);
    }

    /// @notice Owner-only pause/unpause toggle.
    function setPaused(bool paused_) external onlyOwner {
        if (paused == paused_) revert NoStateChange();
        paused = paused_;
        emit PausedSet(paused_, msg.sender);
    }

    /// @notice Guardian-only one-way emergency halt; guardian cannot unpause or move funds.
    function emergencyPause() external {
        if (msg.sender != guardian) revert UnauthorizedGuardian(msg.sender);
        if (paused) revert NoStateChange();
        paused = true;
        emit PausedSet(true, msg.sender);
    }

    /// @notice Sweep realized profit exclusively to the immutable `REVENUE_SINK`.
    function sweepProfit(IERC20 token, uint256 amount) external nonReentrant onlyOwnerOrOperator {
        if (paused) revert ExecutorPaused();
        if (address(token) == address(0)) revert ZeroAddress();
        if (amount == 0) revert ZeroAmount();
        emit ProfitSwept(address(token), REVENUE_SINK, amount, msg.sender);
        token.safeTransfer(REVENUE_SINK, amount);
    }

    /// @notice Owner-only emergency rescue sending tokens exclusively to immutable `TREASURY`.
    function emergencyRescue(IERC20 token, uint256 amount) external nonReentrant onlyOwner {
        if (address(token) == address(0)) revert ZeroAddress();
        if (amount == 0) revert ZeroAmount();
        emit EmergencyRescued(address(token), TREASURY, amount, msg.sender);
        token.safeTransfer(TREASURY, amount);
    }

    /// @notice Execute 1..8 sequential atomic arbitrage cycles with a single unified profit floor.
    /// @dev Consumes `params.nonce` prior to external precheck/swap calls so stale frames cannot
    ///      be replayed after an `EarlyAborted` outcome.
    function executeBatch(BatchParams calldata params)
        external
        onlyOwnerOrOperator
        returns (bool executed, uint256 netProfit)
    {
        if (_tload(_TSLOT_LOCK) != _UNLOCKED) revert ReentrantCall();
        if (paused) revert ExecutorPaused();
        if (params.nonce <= lastNonce) revert StaleNonce(params.nonce, lastNonce);
        // Short-lived bundle expiry deadline against bounded block timestamps.
        // forge-lint: disable-start(block-timestamp)
        // slither-disable-start timestamp
        if (block.timestamp > params.deadline) revert DeadlinePassed(params.deadline);
        // slither-disable-end timestamp
        // forge-lint: disable-end(block-timestamp)

        _validateBatch(params);

        address guardPool = params.guard.pool;
        if (guardPool != address(0)) {
            if (approvedPools[guardPool] != PoolKind.UNISWAP_V3) {
                revert InvalidGuardPool(guardPool);
            }
            if (params.guard.minSqrtPriceX96 > params.guard.maxSqrtPriceX96) {
                revert InvalidGuardBounds(
                    params.guard.minSqrtPriceX96, params.guard.maxSqrtPriceX96
                );
            }
        }

        // Strict CEI & replay defense: consume nonce before any external call.
        lastNonce = params.nonce;

        if (guardPool != address(0)) {
            uint160 sqrtPriceX96 = IV3PoolState(guardPool).slot0();
            if (
                sqrtPriceX96 < params.guard.minSqrtPriceX96
                    || sqrtPriceX96 > params.guard.maxSqrtPriceX96
            ) {
                emit EarlyAborted(params.nonce, guardPool, sqrtPriceX96);
                return (false, 0);
            }
        }

        return _executeSwaps(params);
    }

    function _executeSwaps(BatchParams calldata params)
        private
        nonReentrant
        returns (bool executed, uint256 netProfit)
    {
        address profitToken = params.profitToken;
        uint256 balBefore = IERC20(profitToken).balanceOf(address(this));
        uint256 cycleCount = params.cycles.length;

        // Bounded loop (`1..8` cycles, `<= 16` total legs); each cycle requires sequential balance
        // checks and atomic reverts on insufficient balance or swap failure.
        // forge-lint: disable-start(calls-loop,require-revert-in-loop)
        // `nonReentrant` blocks reentrancy across every swap leg, and `_TSLOT_CB_POOL` prevents
        // spoofed or duplicate callbacks; observing balance deltas is required to measure actual
        // swap proceeds across fee-on-transfer and partial-fill tokens.
        // slither-disable-start reentrancy-balance
        // slither-disable-start reentrancy-benign
        for (uint256 i = 0; i < cycleCount;) {
            CycleSpec calldata cycle = params.cycles[i];
            uint256 available = i == 0 ? balBefore : IERC20(profitToken).balanceOf(address(this));
            uint256 currentAmount = cycle.initialAmount;
            if (available < currentAmount) {
                revert InsufficientBalance(profitToken, available, currentAmount);
            }

            uint256 legCount = cycle.legs.length;
            for (uint256 j = 0; j < legCount;) {
                currentAmount = _executeLeg(cycle.legs[j], currentAmount);
                unchecked {
                    ++j;
                }
            }
            unchecked {
                ++i;
            }
        }
        // forge-lint: disable-end(calls-loop,require-revert-in-loop)

        // Defense-in-depth: guarantee callback transient slots are zero on exit.
        _clearCallbackSlots();

        uint256 balAfter = IERC20(profitToken).balanceOf(address(this));
        if (balAfter < balBefore || balAfter - balBefore < params.minNetProfit) {
            revert InsufficientNetProfit(balBefore, balAfter, params.minNetProfit);
        }
        // slither-disable-end reentrancy-benign
        // slither-disable-end reentrancy-balance

        netProfit = balAfter - balBefore;
        // `nonReentrant` guards the full swap sequence; `netProfit` depends on actual proceeds.
        // forge-lint: disable-start(reentrancy-events)
        emit BatchExecuted(
            params.nonce,
            profitToken,
            // Bounded by `1 <= cycleCount <= _MAX_CYCLES (8)` in `_validateBatch`.
            // forge-lint: disable-next-line(unsafe-typecast)
            uint8(cycleCount),
            netProfit,
            msg.sender
        );
        // forge-lint: disable-end(reentrancy-events)
        return (true, netProfit);
    }

    /// @notice Uniswap V3 and Aerodrome Slipstream swap callback, authenticated via EIP-1153.
    function uniswapV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata)
        external
        override
    {
        if (
            _tload(_TSLOT_LOCK) != _LOCKED || msg.sender == address(0)
                // Only `uint256(uint160(address))` is ever written to `_TSLOT_CB_POOL`.
                // forge-lint: disable-next-line(unsafe-typecast)
                || msg.sender != address(uint160(_tload(_TSLOT_CB_POOL)))
        ) {
            revert InvalidCallbackCaller(msg.sender);
        }
        bool expectedZeroForOne = _tload(_TSLOT_CB_ZERO_FOR_ONE) != 0;
        if (expectedZeroForOne) {
            if (amount0Delta <= 0 || amount1Delta > 0) {
                revert InvalidSwapDelta(amount0Delta, amount1Delta);
            }
        } else {
            if (amount1Delta <= 0 || amount0Delta > 0) {
                revert InvalidSwapDelta(amount0Delta, amount1Delta);
            }
        }

        // Positivity is guaranteed by the directional delta checks above.
        // forge-lint: disable-next-line(unsafe-typecast)
        uint256 amountOwed = expectedZeroForOne ? uint256(amount0Delta) : uint256(amount1Delta);
        uint256 maxAllowed = _tload(_TSLOT_CB_AMOUNT);
        if (amountOwed == 0 || amountOwed > maxAllowed) {
            revert ExcessiveCallbackPayment(amountOwed, maxAllowed);
        }

        // Only `uint256(uint160(address))` is ever written to `_TSLOT_CB_TOKEN`.
        // forge-lint: disable-next-line(unsafe-typecast)
        address payToken = address(uint160(_tload(_TSLOT_CB_TOKEN)));
        // Clear all single-use callback transient slots strictly before token transfer.
        _clearCallbackSlots();
        _tstore(_TSLOT_CB_DELTA_HASH, uint256(keccak256(abi.encode(amount0Delta, amount1Delta))));

        IERC20(payToken).safeTransfer(msg.sender, amountOwed);
    }

    function _checkOwnerOrOperator() private view {
        if (!isOperator[msg.sender] && msg.sender != owner()) {
            revert UnauthorizedOperator(msg.sender);
        }
    }

    function _validateBatch(BatchParams calldata params) private view {
        uint256 cycleCount = params.cycles.length;
        if (cycleCount == 0 || cycleCount > _MAX_CYCLES) {
            revert InvalidCycleCount(cycleCount);
        }
        address profitToken = params.profitToken;
        if (!approvedTokens[profitToken]) revert UnapprovedToken(profitToken);

        uint256 totalLegs = 0;
        // Bounded validation loop (`1..8` cycles, `<= 16` total legs); reverts abort malformed batches.
        // forge-lint: disable-start(require-revert-in-loop)
        for (uint256 i = 0; i < cycleCount;) {
            totalLegs += _validateCycle(params.cycles[i], profitToken);
            if (totalLegs > _MAX_TOTAL_LEGS) {
                revert TooManyTotalLegs(totalLegs);
            }
            unchecked {
                ++i;
            }
        }
        // forge-lint: disable-end(require-revert-in-loop)
    }

    function _validateCycle(CycleSpec calldata cycle, address profitToken)
        private
        view
        returns (uint256 legCount)
    {
        // Called only from bounded `_validateBatch` loop (`1..8` cycles, `<= 16` total legs).
        // forge-lint: disable-start(require-revert-in-loop)
        if (cycle.initialAmount == 0) revert ZeroAmount();

        legCount = cycle.legs.length;
        if (legCount < _MIN_LEGS_PER_CYCLE || legCount > _MAX_LEGS_PER_CYCLE) {
            revert InvalidLegCount(legCount);
        }
        if (
            cycle.legs[0].tokenIn != profitToken || cycle.legs[legCount - 1].tokenOut != profitToken
        ) {
            revert InvalidCyclePath();
        }

        uint256 lastIdx = legCount - 1;
        for (uint256 j = 0; j < legCount;) {
            SwapLeg calldata leg = cycle.legs[j];
            _validateLegPoolOnly(leg);
            if (j < lastIdx) {
                if (!approvedTokens[leg.tokenOut]) revert UnapprovedToken(leg.tokenOut);
                if (leg.tokenOut != cycle.legs[j + 1].tokenIn) revert InvalidCyclePath();
            }
            unchecked {
                ++j;
            }
        }
        // forge-lint: disable-end(require-revert-in-loop)
    }

    function _validateLegPoolOnly(SwapLeg calldata leg) private view {
        // Called only from bounded `_validateBatch` loop (`<= 16` total legs).
        // forge-lint: disable-start(require-revert-in-loop)
        if (leg.tokenIn == leg.tokenOut) revert InvalidCyclePath();
        PoolKind kind = approvedPools[leg.pool];
        if (kind == PoolKind.NONE) revert UnapprovedPool(leg.pool);
        if (kind == PoolKind.UNISWAP_V2 && leg.v2FeeBps >= _BPS_DENOMINATOR) {
            revert InvalidV2FeeBps(leg.v2FeeBps);
        }
        // forge-lint: disable-end(require-revert-in-loop)
    }

    function _executeLeg(SwapLeg calldata leg, uint256 currentAmount)
        private
        returns (uint256 receivedAmount)
    {
        if (approvedPools[leg.pool] == PoolKind.UNISWAP_V2) {
            return _executeV2Leg(leg, currentAmount);
        }
        return _executeV3Leg(leg, currentAmount);
    }

    function _executeV2Leg(SwapLeg calldata leg, uint256 currentAmount)
        private
        returns (uint256 receivedAmount)
    {
        // Called only from bounded `_executeSwaps` loop (`<= 16` total legs); sequential pool
        // execution and atomic reverts are required invariants.
        // forge-lint: disable-start(calls-loop,require-revert-in-loop)
        IERC20(leg.tokenIn).safeTransfer(leg.pool, currentAmount);
        // `blockTimestampLast` is intentionally unused for instantaneous constant-product sizing.
        // forge-lint: disable-start(unused-return)
        // slither-disable-start unused-return
        (uint112 reserve0, uint112 reserve1,) = IV2Pair(leg.pool).getReserves();
        // slither-disable-end unused-return
        // forge-lint: disable-end(unused-return)
        (uint256 reserveIn, uint256 reserveOut) = leg.zeroForOne
            ? (uint256(reserve0), uint256(reserve1))
            : (uint256(reserve1), uint256(reserve0));
        if (reserveIn == 0 || reserveOut == 0) revert InsufficientLiquidity(leg.pool);

        uint256 amountInWithFee = currentAmount * (_BPS_DENOMINATOR - uint256(leg.v2FeeBps));
        uint256 numerator = amountInWithFee * reserveOut;
        uint256 denominator = (reserveIn * _BPS_DENOMINATOR) + amountInWithFee;
        uint256 amountOut = numerator / denominator;
        if (amountOut < 1 || amountOut >= reserveOut) revert InsufficientOutputAmount(leg.pool);

        // `nonReentrant` prevents any reentrant call from mutating balances mid-swap.
        // slither-disable-start reentrancy-balance
        uint256 balOutBefore = IERC20(leg.tokenOut).balanceOf(address(this));
        (uint256 amount0Out, uint256 amount1Out) =
            leg.zeroForOne ? (uint256(0), amountOut) : (amountOut, uint256(0));
        IV2Pair(leg.pool).swap(amount0Out, amount1Out, address(this), "");

        uint256 balOutAfter = IERC20(leg.tokenOut).balanceOf(address(this));
        if (balOutAfter <= balOutBefore) revert ZeroOutputReceived(leg.pool, leg.tokenOut);
        // slither-disable-end reentrancy-balance
        // forge-lint: disable-end(calls-loop,require-revert-in-loop)
        return balOutAfter - balOutBefore;
    }

    function _executeV3Leg(SwapLeg calldata leg, uint256 currentAmount)
        private
        returns (uint256 receivedAmount)
    {
        // Called only from bounded `_executeSwaps` loop (`<= 16` total legs); sequential pool
        // execution and atomic reverts are required invariants.
        // forge-lint: disable-start(calls-loop,require-revert-in-loop)
        if (currentAmount > _MAX_INT256) revert AmountOverflow(currentAmount);

        // `nonReentrant` and single-use transient callback slots guard this swap and its callback.
        // slither-disable-start reentrancy-balance
        // slither-disable-start reentrancy-benign
        uint256 balInBefore = IERC20(leg.tokenIn).balanceOf(address(this));
        uint256 balOutBefore = IERC20(leg.tokenOut).balanceOf(address(this));

        _tstore(_TSLOT_CB_POOL, uint256(uint160(leg.pool)));
        _tstore(_TSLOT_CB_TOKEN, uint256(uint160(leg.tokenIn)));
        _tstore(_TSLOT_CB_AMOUNT, currentAmount);
        _tstore(_TSLOT_CB_ZERO_FOR_ONE, leg.zeroForOne ? 1 : 0);
        _tstore(_TSLOT_CB_DELTA_HASH, 0);

        (int256 amount0, int256 amount1) = IV3Pool(leg.pool)
            .swap(
                address(this),
                leg.zeroForOne,
                // Explicitly bounded <= _MAX_INT256 above.
                // forge-lint: disable-next-line(unsafe-typecast)
                int256(currentAmount),
                leg.sqrtPriceLimitX96,
                abi.encode(leg.tokenIn)
            );

        bool callbackPending = _tload(_TSLOT_CB_POOL) != 0;
        bytes32 cbHash = bytes32(_tload(_TSLOT_CB_DELTA_HASH));
        _clearCallbackSlots();

        uint256 balOutAfter = IERC20(leg.tokenOut).balanceOf(address(this));
        if (balOutAfter <= balOutBefore) revert ZeroOutputReceived(leg.pool, leg.tokenOut);
        receivedAmount = balOutAfter - balOutBefore;

        uint256 balInAfter = IERC20(leg.tokenIn).balanceOf(address(this));
        // slither-disable-end reentrancy-benign
        // slither-disable-end reentrancy-balance

        if (callbackPending || cbHash != keccak256(abi.encode(amount0, amount1))) {
            revert InvalidSwapDelta(amount0, amount1);
        }
        uint256 spentIn = balInAfter < balInBefore ? balInBefore - balInAfter : 0;
        _verifyV3Settlement(leg.zeroForOne, amount0, amount1, spentIn, receivedAmount);
        // forge-lint: disable-end(calls-loop,require-revert-in-loop)
        return receivedAmount;
    }

    function _verifyV3Settlement(
        bool zeroForOne,
        int256 amount0,
        int256 amount1,
        uint256 spentIn,
        uint256 receivedAmount
    ) private pure {
        // Called only from bounded `_executeSwaps` loop (`<= 16` total legs); mismatches abort atomically.
        // forge-lint: disable-start(require-revert-in-loop)
        (int256 inDelta, int256 outDelta) = zeroForOne ? (amount0, amount1) : (amount1, amount0);
        // Reject non-positive input, non-negative output, and `type(int256).min` (unnegatable).
        // forge-lint: disable-next-line(unsafe-typecast)
        if (inDelta <= 0 || outDelta >= 0 || outDelta < -int256(_MAX_INT256)) {
            revert InvalidSwapDelta(amount0, amount1);
        }
        // Signs and `type(int256).min` exclusion are verified directly above.
        // forge-lint: disable-next-line(unsafe-typecast)
        uint256 reportedIn = uint256(inDelta);
        // forge-lint: disable-next-line(unsafe-typecast)
        uint256 reportedOut = uint256(-outDelta);
        if (spentIn != reportedIn || receivedAmount > reportedOut) {
            revert InvalidSwapDelta(amount0, amount1);
        }
        // forge-lint: disable-end(require-revert-in-loop)
    }

    function _clearCallbackSlots() private {
        _tstore(_TSLOT_CB_POOL, 0);
        _tstore(_TSLOT_CB_TOKEN, 0);
        _tstore(_TSLOT_CB_AMOUNT, 0);
        _tstore(_TSLOT_CB_ZERO_FOR_ONE, 0);
        _tstore(_TSLOT_CB_DELTA_HASH, 0);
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
