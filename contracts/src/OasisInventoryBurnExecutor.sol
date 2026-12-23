// SPDX-License-Identifier: BUSL-1.1
pragma solidity 0.8.26;

import { Ownable } from "@openzeppelin/contracts/access/Ownable.sol";
import { Ownable2Step } from "@openzeppelin/contracts/access/Ownable2Step.sol";
import { IERC20 } from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import { SafeERC20 } from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import { Math } from "@openzeppelin/contracts/utils/math/Math.sol";

/// @notice Minimal Rocket Pool rETH interface required for inventory burn execution.
interface IRocketTokenRETH {
    function burn(uint256 _rethAmount) external;
    function getEthValue(uint256 _rethAmount) external view returns (uint256);
    function getTotalCollateral() external view returns (uint256);
    function balanceOf(address account) external view returns (uint256);
}

/// @notice Minimal Rocket Pool minipool interface for pre-burn reward distribution.
interface IRocketMinipool {
    function distributeBalance(bool _rewardsOnly) external;
}

/// @notice Allowlisted adapter used to replenish rETH inventory from contract ETH.
interface IRebalanceAdapter {
    function swapEthForReth(uint256 minRethOut, uint64 deadline)
        external
        payable
        returns (uint256 rethOut);
}

/// @notice EIP-1153 light-inventory rETH burn executor with Two-Zone custody.
/// @dev Custody invariant: operator-triggered profit sweeps route exclusively to immutable
///      `REVENUE_SINK`, and owner-only emergency rescues route exclusively to immutable `TREASURY`.
///      There is no arbitrary recipient withdrawal surface and no arbitrary call proxy.
///
///      Holding pre-positioned rETH with a `minDustSentinelWei` floor avoids flash-loan, DEX
///      swap, and WETH wrap/unwrap legs while keeping the contract's rETH balance slot warm.
///      EIP-1153 transient storage holds the reentrancy mutex so persistent control fields
///      (`guardian`, `paused`, `enforceMinipoolAllowlist`, `lastNonce`) pack into one slot.
contract OasisInventoryBurnExecutor is Ownable2Step {
    using SafeERC20 for IERC20;

    /// @notice Bounded rETH burn intent submitted by an authorized operator or owner.
    struct BurnParams {
        uint64 nonce;
        uint64 deadline;
        uint256 maxRethBurn;
        uint256 minRethBurn;
        uint256 minEthOut;
        uint256 bribeWei;
        uint256 minNetEthAfterBribe;
        address[] minipools;
    }

    uint256 private constant _MAX_MINIPOOLS = 8;
    uint256 private constant _DEFAULT_MAX_BRIBE_WEI = 0.05 ether;
    uint256 private constant _DEFAULT_MIN_DUST_SENTINEL_WEI = 1;

    uint256 private constant _UNLOCKED = 0;
    uint256 private constant _LOCKED = 1;

    // EIP-1153 transient storage slot: uint256(keccak256("oasis.inventory.burn.lock")) - 1.
    uint256 private constant _TSLOT_LOCK =
        0xe68ec499f3b011ac8d2c83b9bf45fc9318289355b427a91c80190fa01da098f0;

    error ZeroAddress();
    error ZeroAmount();
    error NoStateChange();
    error ExecutorPaused();
    error ReentrantCall();
    error UnauthorizedOperator(address caller);
    error UnauthorizedPauseCaller(address caller);
    error StaleNonce(uint64 nonce, uint64 lastNonce);
    error DeadlinePassed(uint64 deadline);
    error InvalidBurnBounds(uint256 minRethBurn, uint256 maxRethBurn);
    error TooManyMinipools(uint256 count);
    error UnapprovedMinipool(address minipool);
    error UnapprovedAdapter(address adapter);
    error BribeExceedsCap(uint256 bribeWei, uint256 maxBribeWei);
    error InsufficientEthOut(uint256 ethReceived, uint256 minEthOut);
    error InsufficientNetEthAfterBribe(
        uint256 ethReceived, uint256 bribeWei, uint256 minNetEthAfterBribe
    );
    error InsufficientEthForSentinel(
        uint256 balance, uint256 requestedAmount, uint256 minDustSentinelWei
    );
    error InsufficientRethReceived(uint256 rethReceived, uint256 minRethOut);
    error BribeTransferFailed();
    error EthTransferFailed();

    event InventoryBurnExecuted(
        uint64 indexed nonce,
        uint8 minipoolCount,
        uint256 rethBurned,
        uint256 ethReceived,
        uint256 bribePaid,
        address indexed actor
    );
    event EarlyAborted(uint64 indexed nonce, uint256 availableCollateral, uint256 minRethRequired);
    event InventoryRebalanced(
        address indexed adapter, uint256 ethSpent, uint256 rethReceived, address indexed actor
    );
    event ProfitSwept(
        address indexed token, address indexed revenueSink, uint256 amount, address indexed actor
    );
    event EmergencyRescued(
        address indexed token, address indexed treasury, uint256 amount, address indexed actor
    );
    event GuardianSet(address indexed oldGuardian, address indexed newGuardian);
    event OperatorSet(address indexed operator, bool allowed, address indexed actor);
    event ApprovedMinipoolSet(address indexed minipool, bool allowed, address indexed actor);
    event ApprovedAdapterSet(address indexed adapter, bool allowed, address indexed actor);
    event MinipoolAllowlistEnforcedSet(bool enforced, address indexed actor);
    event MaxBribeSet(uint256 oldMaxBribeWei, uint256 newMaxBribeWei, address indexed actor);
    event MinDustSentinelSet(uint256 oldSentinelWei, uint256 newSentinelWei, address indexed actor);
    event PausedSet(bool paused, address indexed actor);

    // Immutable references use SCREAMING_SNAKE per Solidity convention.
    // slither-disable-next-line naming-convention
    IRocketTokenRETH public immutable RETH_TOKEN;
    // slither-disable-next-line naming-convention
    address public immutable TREASURY;
    // slither-disable-next-line naming-convention
    address public immutable REVENUE_SINK;

    // Single storage slot packs persistent control state (20 + 1 + 1 + 8 = 30 bytes).
    address public guardian;
    bool public paused;
    bool public enforceMinipoolAllowlist;
    uint64 public lastNonce;

    uint256 public maxBribeWei;
    uint256 public minDustSentinelWei;

    mapping(address operator => bool allowed) public isOperator;
    mapping(address minipool => bool allowed) public approvedMinipools;
    mapping(address adapter => bool allowed) public approvedRebalanceAdapters;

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
        address owner_,
        address guardian_,
        address treasury_,
        address revenueSink_
    ) Ownable(owner_) {
        if (
            rethToken_ == address(0) || owner_ == address(0) || guardian_ == address(0)
                || treasury_ == address(0) || revenueSink_ == address(0)
        ) revert ZeroAddress();
        RETH_TOKEN = IRocketTokenRETH(rethToken_);
        TREASURY = treasury_;
        REVENUE_SINK = revenueSink_;
        guardian = guardian_;
        enforceMinipoolAllowlist = true;
        maxBribeWei = _DEFAULT_MAX_BRIBE_WEI;
        minDustSentinelWei = _DEFAULT_MIN_DUST_SENTINEL_WEI;
    }

    /// @notice Accept ETH returned from `RETH_TOKEN.burn` or direct inventory funding.
    receive() external payable { }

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
        if (paused == paused_) revert NoStateChange();
        paused = paused_;
        emit PausedSet(paused_, msg.sender);
    }

    /// @notice Grant or revoke operator execution, rebalance, and profit-sweep authority.
    function setOperator(address operator, bool allowed) external onlyOwner {
        if (operator == address(0)) revert ZeroAddress();
        if (isOperator[operator] == allowed) revert NoStateChange();
        // Event `OperatorSet` is emitted immediately below.
        // forge-lint: disable-next-line(missing-events-access-control)
        isOperator[operator] = allowed;
        emit OperatorSet(operator, allowed, msg.sender);
    }

    /// @notice Allowlist or revoke a Rocket Pool minipool for pre-burn reward distribution.
    function setApprovedMinipool(address minipool, bool allowed) external onlyOwner {
        if (minipool == address(0)) revert ZeroAddress();
        if (approvedMinipools[minipool] == allowed) revert NoStateChange();
        approvedMinipools[minipool] = allowed;
        emit ApprovedMinipoolSet(minipool, allowed, msg.sender);
    }

    /// @notice Allowlist or revoke a rebalance adapter used to convert ETH back into rETH.
    function setApprovedRebalanceAdapter(address adapter, bool allowed) external onlyOwner {
        if (adapter == address(0)) revert ZeroAddress();
        if (approvedRebalanceAdapters[adapter] == allowed) revert NoStateChange();
        approvedRebalanceAdapters[adapter] = allowed;
        emit ApprovedAdapterSet(adapter, allowed, msg.sender);
    }

    /// @notice Toggle whether pre-burn minipool distribution requires explicit allowlisting.
    function setEnforceMinipoolAllowlist(bool enforced) external onlyOwner {
        if (enforceMinipoolAllowlist == enforced) revert NoStateChange();
        enforceMinipoolAllowlist = enforced;
        emit MinipoolAllowlistEnforcedSet(enforced, msg.sender);
    }

    /// @notice Update the per-transaction builder bribe ceiling in wei.
    function setMaxBribeWei(uint256 newMaxBribeWei) external onlyOwner {
        uint256 oldMaxBribeWei = maxBribeWei;
        if (oldMaxBribeWei == newMaxBribeWei) revert NoStateChange();
        maxBribeWei = newMaxBribeWei;
        emit MaxBribeSet(oldMaxBribeWei, newMaxBribeWei, msg.sender);
    }

    /// @notice Update the warm-slot dust sentinel retained on rETH burns and ETH rebalances.
    function setMinDustSentinelWei(uint256 newSentinelWei) external onlyOwner {
        uint256 oldSentinelWei = minDustSentinelWei;
        if (oldSentinelWei == newSentinelWei) revert NoStateChange();
        minDustSentinelWei = newSentinelWei;
        emit MinDustSentinelSet(oldSentinelWei, newSentinelWei, msg.sender);
    }

    /// @notice Distribute optional minipool rewards and burn pre-positioned rETH inventory.
    /// @dev Consumes `params.nonce` before external calls so stale intents cannot be replayed
    ///      after an `EarlyAborted` exit. Preserves `minDustSentinelWei` rETH in contract storage.
    function executeInventoryBurn(BurnParams calldata params)
        external
        nonReentrant
        onlyOwnerOrOperator
        returns (bool executed, uint256 rethBurned, uint256 ethReceived)
    {
        _validateBurnParams(params);

        // Strict CEI and replay defense: consume nonce prior to any external call.
        lastNonce = params.nonce;

        _distributeMinipools(params.minipools);

        uint256 rethBal = RETH_TOKEN.balanceOf(address(this));
        uint256 sentinel = minDustSentinelWei;
        uint256 usableReth = rethBal > sentinel ? rethBal - sentinel : 0;
        uint256 candidateReth = usableReth > params.maxRethBurn ? params.maxRethBurn : usableReth;

        uint256 collateralEth = RETH_TOKEN.getTotalCollateral();
        uint256 burnAmount = _resolveBurnAmount(candidateReth, collateralEth, params.minRethBurn);

        if (burnAmount < 1) {
            emit EarlyAborted(params.nonce, collateralEth, params.minRethBurn);
            return (false, 0, 0);
        }

        ethReceived = _settleBurn(params, burnAmount);
        return (true, burnAmount, ethReceived);
    }

    /// @notice Replenish rETH inventory via an allowlisted adapter while keeping ETH sentinel.
    function rebalanceEthToReth(
        address adapter,
        uint256 ethAmount,
        uint256 minRethOut,
        uint64 deadline
    ) external nonReentrant onlyOwnerOrOperator returns (uint256 rethReceived) {
        if (paused) revert ExecutorPaused();
        // Short-lived bundle expiry deadline against bounded block timestamps.
        // forge-lint: disable-start(block-timestamp)
        // slither-disable-start timestamp
        if (block.timestamp > deadline) revert DeadlinePassed(deadline);
        // slither-disable-end timestamp
        // forge-lint: disable-end(block-timestamp)
        if (!approvedRebalanceAdapters[adapter]) revert UnapprovedAdapter(adapter);
        if (ethAmount == 0) revert ZeroAmount();

        uint256 ethBalance = address(this).balance;
        uint256 sentinel = minDustSentinelWei;
        if (ethBalance < ethAmount || ethBalance - ethAmount < sentinel) {
            revert InsufficientEthForSentinel(ethBalance, ethAmount, sentinel);
        }

        // `nonReentrant` blocks reentrancy; balance delta measures authoritative rETH received.
        // forge-lint: disable-start(reentrancy-balance)
        // slither-disable-start reentrancy-balance
        uint256 rethBefore = RETH_TOKEN.balanceOf(address(this));
        // Authoritative received rETH is measured from token balance delta below.
        // Destination is strictly restricted to allowlisted `approvedRebalanceAdapters`.
        // forge-lint: disable-start(unused-return,arbitrary-send-eth)
        // slither-disable-start unused-return
        IRebalanceAdapter(adapter).swapEthForReth{ value: ethAmount }(minRethOut, deadline);
        // slither-disable-end unused-return
        // forge-lint: disable-end(unused-return,arbitrary-send-eth)
        uint256 rethAfter = RETH_TOKEN.balanceOf(address(this));
        // slither-disable-end reentrancy-balance
        // forge-lint: disable-end(reentrancy-balance)

        if (rethAfter < rethBefore || rethAfter - rethBefore < minRethOut) {
            rethReceived = rethAfter > rethBefore ? rethAfter - rethBefore : 0;
            revert InsufficientRethReceived(rethReceived, minRethOut);
        }
        rethReceived = rethAfter - rethBefore;
        // `nonReentrant` guards the full rebalance call; event reflects settled rETH delta.
        // forge-lint: disable-next-line(reentrancy-events)
        emit InventoryRebalanced(adapter, ethAmount, rethReceived, msg.sender);
    }

    /// @notice Sweep ERC-20 profit exclusively to immutable `REVENUE_SINK`.
    function sweepProfitToRevenueSink(address token, uint256 amount)
        external
        nonReentrant
        onlyOwnerOrOperator
    {
        if (paused) revert ExecutorPaused();
        if (token == address(0)) revert ZeroAddress();
        if (amount == 0) revert ZeroAmount();
        emit ProfitSwept(token, REVENUE_SINK, amount, msg.sender);
        IERC20(token).safeTransfer(REVENUE_SINK, amount);
    }

    /// @notice Sweep ETH profit exclusively to immutable `REVENUE_SINK`.
    function sweepEthToRevenueSink(uint256 amount) external nonReentrant onlyOwnerOrOperator {
        if (paused) revert ExecutorPaused();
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

    function _validateBurnParams(BurnParams calldata params) private view {
        if (paused) revert ExecutorPaused();
        if (params.nonce <= lastNonce) revert StaleNonce(params.nonce, lastNonce);
        // Short-lived bundle expiry deadline against bounded block timestamps.
        // forge-lint: disable-start(block-timestamp)
        // slither-disable-start timestamp
        if (block.timestamp > params.deadline) revert DeadlinePassed(params.deadline);
        // slither-disable-end timestamp
        // forge-lint: disable-end(block-timestamp)
        if (params.maxRethBurn == 0) revert ZeroAmount();
        if (params.minRethBurn > params.maxRethBurn) {
            revert InvalidBurnBounds(params.minRethBurn, params.maxRethBurn);
        }
        if (params.bribeWei > 0 && params.bribeWei > maxBribeWei) {
            revert BribeExceedsCap(params.bribeWei, maxBribeWei);
        }
        _validateMinipools(params.minipools);
    }

    function _validateMinipools(address[] calldata minipools) private view {
        uint256 count = minipools.length;
        if (count > _MAX_MINIPOOLS) revert TooManyMinipools(count);
        bool checkAllowlist = enforceMinipoolAllowlist;
        // Bounded loop (`<= 8` minipools); atomic pre-validation precedes any external call.
        // forge-lint: disable-start(require-revert-in-loop)
        for (uint256 i = 0; i < count;) {
            address mp = minipools[i];
            if (mp == address(0)) revert ZeroAddress();
            if (checkAllowlist && !approvedMinipools[mp]) revert UnapprovedMinipool(mp);
            unchecked {
                ++i;
            }
        }
        // forge-lint: disable-end(require-revert-in-loop)
    }

    function _distributeMinipools(address[] calldata minipools) private {
        uint256 count = minipools.length;
        // Bounded loop (`<= 8` validated minipools); sequential distribution precedes collateral
        // measurement within the same atomic transaction.
        // forge-lint: disable-start(calls-loop)
        for (uint256 i = 0; i < count;) {
            IRocketMinipool(minipools[i]).distributeBalance(true);
            unchecked {
                ++i;
            }
        }
        // forge-lint: disable-end(calls-loop)
    }

    function _resolveBurnAmount(uint256 candidateReth, uint256 collateralEth, uint256 minRethBurn)
        private
        view
        returns (uint256)
    {
        if (candidateReth < 1 || collateralEth < 1) return 0;
        (uint256 burnAmount, bool collateralCapped) =
            _capBurnByCollateral(candidateReth, collateralEth);
        if (burnAmount < 1 || burnAmount < minRethBurn) return 0;
        if (collateralCapped && RETH_TOKEN.getEthValue(burnAmount) > collateralEth) {
            unchecked {
                --burnAmount;
            }
            if (burnAmount < 1 || burnAmount < minRethBurn) return 0;
        }
        return burnAmount;
    }

    function _capBurnByCollateral(uint256 candidateReth, uint256 collateralEth)
        private
        view
        returns (uint256 burnAmount, bool capped)
    {
        uint256 ethValue = RETH_TOKEN.getEthValue(candidateReth);
        if (ethValue < 1) return (0, false);
        if (ethValue <= collateralEth) return (candidateReth, false);
        return (Math.mulDiv(candidateReth, collateralEth, ethValue), true);
    }

    function _settleBurn(BurnParams calldata params, uint256 burnAmount)
        private
        returns (uint256 ethReceived)
    {
        // `nonReentrant` guards the full burn and bribe settlement; balance delta measures ETH out.
        // forge-lint: disable-start(reentrancy-balance)
        // slither-disable-start reentrancy-balance
        uint256 ethBefore = address(this).balance;
        RETH_TOKEN.burn(burnAmount);
        uint256 ethAfter = address(this).balance;
        // slither-disable-end reentrancy-balance
        // forge-lint: disable-end(reentrancy-balance)

        ethReceived = ethAfter > ethBefore ? ethAfter - ethBefore : 0;
        if (ethReceived < params.minEthOut) {
            revert InsufficientEthOut(ethReceived, params.minEthOut);
        }
        if (
            ethReceived < params.bribeWei
                || ethReceived - params.bribeWei < params.minNetEthAfterBribe
        ) {
            revert InsufficientNetEthAfterBribe(
                ethReceived, params.bribeWei, params.minNetEthAfterBribe
            );
        }
        if (params.bribeWei > 0) {
            _sendEth(block.coinbase, params.bribeWei, true);
        }
        // `nonReentrant` guards execution; event reports settled post-burn proceeds and bribe.
        // forge-lint: disable-start(reentrancy-events)
        emit InventoryBurnExecuted(
            params.nonce,
            // Bounded by `count <= _MAX_MINIPOOLS (8)` in `_validateMinipools`.
            // forge-lint: disable-next-line(unsafe-typecast)
            uint8(params.minipools.length),
            burnAmount,
            ethReceived,
            params.bribeWei,
            msg.sender
        );
        // forge-lint: disable-end(reentrancy-events)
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
