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

    /// @notice Gas-golfed exact-amount rETH burn intent for bundle-targeted execution.
    struct ExactBurnParams {
        uint64 deadline;
        uint256 rethBurnAmount;
        uint256 minEthOut;
        uint256 bribeWei;
        uint256 minNetEthAfterBribe;
        address[] minipools;
    }

    uint256 private constant _MAX_MINIPOOLS = 8;
    uint256 private constant _DEFAULT_MAX_BRIBE_WEI = 0.05 ether;
    uint256 private constant _DEFAULT_MIN_DUST_SENTINEL_WEI = 1;

    /// @notice Canonical Ethereum Mainnet Rocket Pool v3 minipool proxy runtime bytecode hash.
    bytes32 public constant ROCKET_MINIPOOL_V3_CODEHASH =
        0x26d864293ab640d5742c797a7a66b01cfea8120ebc91dcb773099e5c7dfbb543;
    /// @notice Canonical Ethereum Mainnet Rocket Pool legacy minipool proxy runtime bytecode hash.
    bytes32 public constant ROCKET_MINIPOOL_LEGACY_CODEHASH =
        0x1d30a769f76826622a936e725cb5d8eb20fa652d4253065a04e652b80656bea1;
    /// @notice Canonical Ethereum Mainnet Rocket Pool Saturn-1 Megapool proxy runtime bytecode hash.
    bytes32 public constant ROCKET_MEGAPOOL_CODEHASH =
        0xe8d97189e33a5a6c83d266e9d6c44cdaa1d95c32db285f27291e091f1f5c74e9;
    /// @notice Canonical Ethereum Mainnet Rocket Pool Node Distributor proxy runtime bytecode hash.
    bytes32 public constant ROCKET_NODE_DISTRIBUTOR_CODEHASH =
        0x3b1aaa01cac7fbe54249b003e6e10ec7ba7c6c7247e8fd18220e455b62a20ea3;

    // `keccak256("")` returned by `EXTCODEHASH` for existing accounts with empty runtime code.
    bytes32 private constant _EMPTY_CODEHASH =
        0xc5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470;

    // Bit layout of single-slot `_hotConfig` (256 bits total — one cold SLOAD for all guards):
    //   [0..159]   fastOperator                   (address, 160 bits)
    //   [160]      paused                         (bool, 1 bit)
    //   [161]      enforceMinipoolAllowlist       (bool, 1 bit)
    //   [162..225] maxBribeWei                    (uint64, 64 bits; <= ~18.44 ETH per tx)
    //   [226]      allowCanonicalMinipoolCodehash (bool, 1 bit)
    //   [227..255] minDustSentinelWei             (uint29, 29 bits; <= ~0.537 Gwei sentinel)
    uint256 private constant _OPERATOR_MASK = type(uint160).max;
    uint256 private constant _PAUSED_BIT = uint256(1) << 160;
    uint256 private constant _ALLOWLIST_BIT = uint256(1) << 161;
    uint256 private constant _MAX_BRIBE_SHIFT = 162;
    uint256 private constant _MAX_BRIBE_MASK = type(uint64).max;
    uint256 private constant _CANONICAL_CODEHASH_BIT = uint256(1) << 226;
    uint256 private constant _SENTINEL_SHIFT = 227;
    uint256 private constant _MAX_SENTINEL_WEI = (uint256(1) << 29) - 1;

    // Bit layout of fixed-width packed burn words:
    //   word0: [0..95]   rethBurnAmount (uint96)
    //          [96..191] minEthOut      (uint96)
    //          [192..255] bribeWei      (uint64)
    //   word1: [0..95]   minNetEthAfterBribe (uint96)
    //          [96..159] deadline            (uint64)
    //          [160..255] reserved (MUST be 0)
    uint256 private constant _PACKED_UINT96_MASK = type(uint96).max;
    uint256 private constant _PACKED_MIN_ETH_SHIFT = 96;
    uint256 private constant _PACKED_BRIBE_SHIFT = 192;
    uint256 private constant _PACKED_DEADLINE_SHIFT = 96;
    uint256 private constant _PACKED_RESERVED_SHIFT = 160;

    // Right-aligned 4-byte selectors for scratch-space (`0x1c..0x3f`) inline assembly calls
    // without SHL or memory expansion beyond `0x40`.
    // bytes4(keccak256("balanceOf(address)")) == IRocketTokenRETH.balanceOf.selector
    uint256 private constant _SEL_BALANCE_OF = 0x70a08231;
    // bytes4(keccak256("burn(uint256)")) == IRocketTokenRETH.burn.selector
    uint256 private constant _SEL_BURN = 0x42966c68;
    // bytes4(keccak256("distributeBalance(bool)")) == IRocketMinipool.distributeBalance.selector
    uint256 private constant _SEL_DISTRIBUTE_BALANCE = 0x54efc6e5;
    // bytes4(keccak256("distribute()")) for Rocket Pool Saturn-1 Megapools & Node Distributors.
    uint256 private constant _SEL_DISTRIBUTE = 0xe4fc6b6d;
    // bytes4(keccak256("ReentrantCall()")) == ReentrantCall.selector
    uint256 private constant _SEL_REENTRANT_CALL = 0x37ed32e8;
    // bytes4(keccak256("BribeTransferFailed()")) == BribeTransferFailed.selector
    uint256 private constant _SEL_BRIBE_TRANSFER_FAILED = 0x35001860;

    uint256 private constant _UNLOCKED = 0;
    uint256 private constant _LOCKED = 1;

    // EIP-1153 transient storage slot: uint256(keccak256("oasis.inventory.burn.lock")) - 1.
    uint256 private constant _TSLOT_LOCK =
        0xe68ec499f3b011ac8d2c83b9bf45fc9318289355b427a91c80190fa01da098f0;

    error ZeroAddress();
    error ZeroAmount();
    error NoStateChange();
    error InvalidPackedParams();
    error ConfigValueOutOfBounds(uint256 value, uint256 maxAllowed);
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
    error InsufficientRethForSentinel(
        uint256 balance, uint256 requestedAmount, uint256 minDustSentinelWei
    );
    error InsufficientRethReceived(uint256 rethReceived, uint256 minRethOut);
    error RethOutputMismatch(uint256 reported, uint256 received);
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
    event CanonicalMinipoolCodehashAllowedSet(bool allowed, address indexed actor);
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

    // Single hot-path storage slot packs active operator + paused + allowlist + bribe cap +
    // dust sentinel into 256 bits so `executeInventoryBurnExact` pays ONE cold SLOAD for all five.
    uint256 private _hotConfig;

    // Cold-path control slot (20 + 8 = 28 bytes); untouched by `executeInventoryBurnExact`.
    // Packing `lastNonce` alongside nonzero `guardian` avoids a 0->nonzero SSTORE on first nonce.
    address public guardian;
    uint64 public lastNonce;

    mapping(address operator => bool allowed) public isOperator;
    mapping(address minipool => bool allowed) public approvedMinipools;
    mapping(address adapter => bool allowed) public approvedRebalanceAdapters;

    modifier onlyOwnerOrOperator() {
        _checkOwnerOrOperator();
        _;
    }

    modifier nonReentrant() {
        uint256 lockSlot = _TSLOT_LOCK;
        // EIP-1153 transient reentrancy mutex on Cancun EVM; scratch-space revert avoids 0x40
        // memory allocation and avoids repeated 32-byte constant codecopy loads.
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            if tload(lockSlot) {
                mstore(0x00, _SEL_REENTRANT_CALL)
                revert(0x1c, 0x04)
            }
            tstore(lockSlot, _LOCKED)
        }
        _;
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            tstore(lockSlot, _UNLOCKED)
        }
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
        _hotConfig = _ALLOWLIST_BIT | (_DEFAULT_MAX_BRIBE_WEI << _MAX_BRIBE_SHIFT)
            | (_DEFAULT_MIN_DUST_SENTINEL_WEI << _SENTINEL_SHIFT);
    }

    /// @notice Accept ETH returned from `RETH_TOKEN.burn` or direct inventory funding.
    receive() external payable { }

    /// @notice Non-payable ultra-compact raw-bytes rETH inventory burn fast path (`33B`/`53B`/`73B`).
    /// @dev Wire layout (big-endian unsigned integers, zero ABI padding):
    ///      - `[0]`      mode (`0x00` => 33B 0d, `0x01` => 53B 1d, `0x02` => 73B 2d)
    ///      - `[1..10]`  `rethBurnAmount` (`uint80`, > 0)
    ///      - `[11..20]` `minEthOut` (`uint80`, >= `bribeWei`)
    ///      - `[21..28]` `bribeWei` (`uint64`, <= `maxBribeWei`)
    ///      - `[29..32]` `deadline` (`uint32`, >= `block.timestamp`)
    ///      - `[33..52]` `minipool0` (20B raw address, when `mode >= 1`)
    ///      - `[53..72]` `minipool1` (20B raw address, when `mode == 2`, distinct from `minipool0`)
    ///      Enforces every `_hotConfig` governance invariant (operator/owner auth, pause, deadline,
    ///      bribe cap, canonical-codehash or allowlisted non-EOA minipools, dust sentinel when > 0,
    ///      EIP-1153 reentrancy lock, `minEthOut >= bribeWei` principal protection, and coinbase
    ///      bribe delivery) while returning empty bytes (zero return memory allocation).
    fallback() external nonReentrant {
        (uint256 cfg, uint256 mode, uint256 rethBurnAmount, uint256 minEthOut, uint256 bribeWei) =
            _decodeAndValidateFallbackHeader();

        address mp0 = address(0);
        address mp1 = address(0);
        uint256 noArgMask = 0;
        if (mode != 0) {
            (mp0, mp1, noArgMask) = _decodeAndValidateFallbackMinipools(mode, cfg);
        }

        address rethToken = address(RETH_TOKEN);
        {
            uint256 sentinel = cfg >> _SENTINEL_SHIFT;
            if (sentinel != 0) {
                _checkPackedSentinel(rethToken, rethBurnAmount, sentinel);
            }
        }

        if (mode != 0) {
            _distributeMinipoolPacked(mp0, (noArgMask & 1) != 0);
            if (mode == 2) {
                _distributeMinipoolPacked(mp1, (noArgMask & 2) != 0);
            }
        }

        _fallbackBurnAndPayBribe(rethToken, rethBurnAmount, minEthOut, bribeWei);
    }

    /// @notice Whether execution, rebalancing, and profit sweeps are currently paused.
    function paused() external view returns (bool) {
        return (_hotConfig & _PAUSED_BIT) != 0;
    }

    /// @notice Whether pre-burn minipool distribution requires explicit allowlisting.
    function enforceMinipoolAllowlist() external view returns (bool) {
        return (_hotConfig & _ALLOWLIST_BIT) != 0;
    }

    /// @notice Whether canonical Rocket Pool minipool codehashes bypass the allowlist SLOAD.
    function allowCanonicalMinipoolCodehash() external view returns (bool) {
        return (_hotConfig & _CANONICAL_CODEHASH_BIT) != 0;
    }

    /// @notice Maximum per-transaction builder bribe ceiling in wei.
    function maxBribeWei() external view returns (uint256) {
        return (_hotConfig >> _MAX_BRIBE_SHIFT) & _MAX_BRIBE_MASK;
    }

    /// @notice Warm-slot dust sentinel retained on rETH burns and ETH rebalances.
    function minDustSentinelWei() external view returns (uint256) {
        return _hotConfig >> _SENTINEL_SHIFT;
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

    /// @notice Grant or revoke operator execution, rebalance, and profit-sweep authority.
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

    /// @notice Allowlist or revoke a rebalance adapter used to convert ETH back into rETH.
    function setApprovedRebalanceAdapter(address adapter, bool allowed) external onlyOwner {
        if (adapter == address(0)) revert ZeroAddress();
        if (approvedRebalanceAdapters[adapter] == allowed) revert NoStateChange();
        approvedRebalanceAdapters[adapter] = allowed;
        emit ApprovedAdapterSet(adapter, allowed, msg.sender);
    }

    /// @notice Toggle whether pre-burn minipool distribution requires explicit allowlisting.
    function setEnforceMinipoolAllowlist(bool enforced) external onlyOwner {
        uint256 cfg = _hotConfig;
        bool currentlyEnforced = (cfg & _ALLOWLIST_BIT) != 0;
        if (currentlyEnforced == enforced) revert NoStateChange();
        _hotConfig = enforced ? (cfg | _ALLOWLIST_BIT) : (cfg & ~_ALLOWLIST_BIT);
        emit MinipoolAllowlistEnforcedSet(enforced, msg.sender);
    }

    /// @notice Toggle whether canonical Rocket Pool minipool codehashes bypass the allowlist SLOAD.
    function setAllowCanonicalMinipoolCodehash(bool allowed) external onlyOwner {
        uint256 cfg = _hotConfig;
        bool currentlyAllowed = (cfg & _CANONICAL_CODEHASH_BIT) != 0;
        if (currentlyAllowed == allowed) revert NoStateChange();
        _hotConfig = allowed ? (cfg | _CANONICAL_CODEHASH_BIT) : (cfg & ~_CANONICAL_CODEHASH_BIT);
        emit CanonicalMinipoolCodehashAllowedSet(allowed, msg.sender);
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

    /// @notice Update the warm-slot dust sentinel retained on rETH burns and ETH rebalances.
    function setMinDustSentinelWei(uint256 newSentinelWei) external onlyOwner {
        if (newSentinelWei > _MAX_SENTINEL_WEI) {
            revert ConfigValueOutOfBounds(newSentinelWei, _MAX_SENTINEL_WEI);
        }
        uint256 cfg = _hotConfig;
        uint256 oldSentinelWei = cfg >> _SENTINEL_SHIFT;
        if (oldSentinelWei == newSentinelWei) revert NoStateChange();
        _hotConfig =
            (cfg & ~(_MAX_SENTINEL_WEI << _SENTINEL_SHIFT)) | (newSentinelWei << _SENTINEL_SHIFT);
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
        (uint256 sentinel, uint256 noArgMask) = _validateBurnParams(params);

        // Strict CEI and replay defense: consume nonce prior to any external call.
        lastNonce = params.nonce;

        _distributeMinipools(params.minipools, noArgMask);

        uint256 rethBal = RETH_TOKEN.balanceOf(address(this));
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

    /// @notice Gas-golfed exact-amount rETH burn hot path with zero persistent storage writes.
    /// @dev Uses `block.timestamp <= params.deadline` and bundle-targeted exact
    ///      `params.rethBurnAmount` instead of a persistent `lastNonce` SSTORE. Reads `_hotConfig`
    ///      in ONE cold SLOAD for operator fast-path auth, pause, allowlist flag, bribe cap, and
    ///      dust sentinel. Skips redundant pre-burn `getTotalCollateral()` / `getEthValue()` calls
    ///      (already executed inside Rocket Pool `rETH.burn`) and omits event emission (Rocket Pool
    ///      emits canonical `TokensBurned`). Preserves all Two-Zone custody, pause, EIP-1153
    ///      reentrancy, minipool allowlist, bribe cap, principal protection, and sentinel guards.
    function executeInventoryBurnExact(ExactBurnParams calldata params)
        external
        nonReentrant
        returns (uint256 ethReceived)
    {
        // Single packed SLOAD verifies active operator + all hot-path execution invariants.
        uint256 cfg = _hotConfig;
        if ((cfg & _OPERATOR_MASK) != uint256(uint160(msg.sender))) {
            _checkOwnerOrOperator();
        }
        if ((cfg & _PAUSED_BIT) != 0) revert ExecutorPaused();

        // Short-lived bundle expiry deadline against bounded block timestamps.
        // forge-lint: disable-start(block-timestamp)
        // slither-disable-start timestamp
        if (block.timestamp > params.deadline) revert DeadlinePassed(params.deadline);
        // slither-disable-end timestamp
        // forge-lint: disable-end(block-timestamp)

        uint256 rethBurnAmount = params.rethBurnAmount;
        if (rethBurnAmount == 0) revert ZeroAmount();

        uint256 bribeWei = params.bribeWei;
        uint256 bribeCap = (cfg >> _MAX_BRIBE_SHIFT) & _MAX_BRIBE_MASK;
        if (bribeWei > bribeCap) revert BribeExceedsCap(bribeWei, bribeCap);

        uint256 sentinel = cfg >> _SENTINEL_SHIFT;
        uint256 rethBal = RETH_TOKEN.balanceOf(address(this));
        if (rethBal <= sentinel || rethBurnAmount > rethBal - sentinel) {
            revert InsufficientRethForSentinel(rethBal, rethBurnAmount, sentinel);
        }

        _validateAndDistributeMinipools(params.minipools, cfg);

        ethReceived = _burnAndPayBribe(
            rethBurnAmount, params.minEthOut, bribeWei, params.minNetEthAfterBribe
        );
    }

    /// @notice Ultra-low-gas fixed-width (68B calldata) 0-minipool rETH inventory burn hot path.
    /// @dev Enforces all `_hotConfig` guards (fast operator / owner-or-operator fallback, pause,
    ///      deadline, nonzero burn, bribe cap, warm dust sentinel when `sentinel > 0`), EIP-1153
    ///      reentrancy mutex, principal protection, and `block.coinbase` bribe delivery with zero
    ///      persistent SSTOREs and scratch-space (`0x00..0x3f`) external calls.
    function executeInventoryBurnPacked(uint256 word0, uint256 word1)
        external
        nonReentrant
        returns (uint256 ethReceived)
    {
        (uint256 cfg, uint256 rethBurnAmount, uint256 bribeWei) = _validatePackedCore(word0, word1);

        address rethToken = address(RETH_TOKEN);
        uint256 sentinel = cfg >> _SENTINEL_SHIFT;
        if (sentinel != 0) {
            _checkPackedSentinel(rethToken, rethBurnAmount, sentinel);
        }

        ethReceived = _packedBurnAndPayBribe(rethToken, rethBurnAmount, bribeWei, word0, word1);
    }

    /// @notice Ultra-low-gas fixed-width (100B calldata) 1-minipool rETH inventory burn hot path.
    /// @dev Enforces all `executeInventoryBurnPacked` invariants plus `minipool != address(0)` and
    ///      canonical codehash or `approvedMinipools[minipool]` validation, then dispatches
    ///      `distribute()` (Saturn-1 Megapool / Node Distributor) or `distributeBalance(true)`
    ///      (classic minipool) before burning rETH.
    function executeInventoryBurnPacked1(uint256 word0, uint256 word1, address minipool)
        external
        nonReentrant
        returns (uint256 ethReceived)
    {
        (uint256 cfg, uint256 rethBurnAmount, uint256 bribeWei) = _validatePackedCore(word0, word1);

        bool useDistributeNoArg = _validateMinipool(minipool, cfg);

        address rethToken = address(RETH_TOKEN);
        uint256 sentinel = cfg >> _SENTINEL_SHIFT;
        if (sentinel != 0) {
            _checkPackedSentinel(rethToken, rethBurnAmount, sentinel);
        }

        _distributeMinipoolPacked(minipool, useDistributeNoArg);

        ethReceived = _packedBurnAndPayBribe(rethToken, rethBurnAmount, bribeWei, word0, word1);
    }

    /// @notice Ultra-low-gas fixed-width (132B calldata) 2-minipool rETH inventory burn hot path.
    /// @dev Enforces all `executeInventoryBurnPacked1` invariants plus non-zero & distinct
    ///      `minipool0 != minipool1` (`InvalidPackedParams()`) and canonical codehash or allowlist
    ///      validation on both targets, then dispatches `distribute()` or `distributeBalance(true)`
    ///      for `minipool0` and `minipool1` before burning rETH and paying the capped bribe.
    function executeInventoryBurnPacked2(
        uint256 word0,
        uint256 word1,
        address minipool0,
        address minipool1
    ) external nonReentrant returns (uint256 ethReceived) {
        (uint256 cfg, uint256 rethBurnAmount, uint256 bribeWei) = _validatePackedCore(word0, word1);

        if (minipool0 == address(0) || minipool1 == address(0)) revert ZeroAddress();
        if (minipool0 == minipool1) revert InvalidPackedParams();
        uint256 noArgMask = (_validateMinipoolNonZero(minipool0, cfg) ? 1 : 0)
            | (_validateMinipoolNonZero(minipool1, cfg) ? 2 : 0);

        address rethToken = address(RETH_TOKEN);
        {
            uint256 sentinel = cfg >> _SENTINEL_SHIFT;
            if (sentinel != 0) {
                _checkPackedSentinel(rethToken, rethBurnAmount, sentinel);
            }
        }

        _distributeMinipoolPacked(minipool0, (noArgMask & 1) != 0);
        _distributeMinipoolPacked(minipool1, (noArgMask & 2) != 0);

        ethReceived = _packedBurnAndPayBribe(rethToken, rethBurnAmount, bribeWei, word0, word1);
    }

    /// @notice Replenish rETH inventory via an allowlisted adapter while keeping ETH sentinel.
    /// @dev The adapter must report the exact rETH delivered and meet a nonzero minimum.
    function rebalanceEthToReth(
        address adapter,
        uint256 ethAmount,
        uint256 minRethOut,
        uint64 deadline
    ) external nonReentrant onlyOwnerOrOperator returns (uint256 rethReceived) {
        uint256 cfg = _hotConfig;
        if ((cfg & _PAUSED_BIT) != 0) revert ExecutorPaused();
        // Short-lived bundle expiry deadline against bounded block timestamps.
        // forge-lint: disable-start(block-timestamp)
        // slither-disable-start timestamp
        if (block.timestamp > deadline) revert DeadlinePassed(deadline);
        // slither-disable-end timestamp
        // forge-lint: disable-end(block-timestamp)
        if (!approvedRebalanceAdapters[adapter]) revert UnapprovedAdapter(adapter);
        if (ethAmount == 0) revert ZeroAmount();

        uint256 ethBalance = address(this).balance;
        uint256 sentinel = cfg >> _SENTINEL_SHIFT;
        if (ethBalance < ethAmount || ethBalance - ethAmount < sentinel) {
            revert InsufficientEthForSentinel(ethBalance, ethAmount, sentinel);
        }
        if (minRethOut == 0) revert ZeroAmount();

        // `nonReentrant` blocks reentrancy; balance delta measures authoritative rETH received.
        // forge-lint: disable-start(reentrancy-balance)
        // slither-disable-start reentrancy-balance
        uint256 rethBefore = RETH_TOKEN.balanceOf(address(this));
        // Destination is strictly restricted to allowlisted `approvedRebalanceAdapters`.
        // forge-lint: disable-start(arbitrary-send-eth)
        uint256 reported =
            IRebalanceAdapter(adapter).swapEthForReth{ value: ethAmount }(minRethOut, deadline);
        // forge-lint: disable-end(arbitrary-send-eth)
        uint256 rethAfter = RETH_TOKEN.balanceOf(address(this));
        // slither-disable-end reentrancy-balance
        // forge-lint: disable-end(reentrancy-balance)

        rethReceived = rethAfter > rethBefore ? rethAfter - rethBefore : 0;
        if (rethReceived < minRethOut) {
            revert InsufficientRethReceived(rethReceived, minRethOut);
        }
        if (reported != rethReceived) revert RethOutputMismatch(reported, rethReceived);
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

    function _validateBurnParams(BurnParams calldata params)
        private
        view
        returns (uint256 sentinel, uint256 noArgMask)
    {
        uint256 cfg = _hotConfig;
        if ((cfg & _PAUSED_BIT) != 0) revert ExecutorPaused();
        uint256 bribeCap = (cfg >> _MAX_BRIBE_SHIFT) & _MAX_BRIBE_MASK;
        sentinel = cfg >> _SENTINEL_SHIFT;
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
        if (params.bribeWei > bribeCap) {
            revert BribeExceedsCap(params.bribeWei, bribeCap);
        }
        noArgMask = _validateMinipools(params.minipools, cfg);
    }

    function _validateMinipool(address minipool, uint256 cfg)
        private
        view
        returns (bool useDistributeNoArg)
    {
        // Called directly or from bounded `<= 8` minipool validation loops; any failure rolls back.
        // forge-lint: disable-next-line(require-revert-in-loop)
        if (minipool == address(0)) revert ZeroAddress();
        return _validateMinipoolNonZero(minipool, cfg);
    }

    function _validateMinipoolNonZero(address minipool, uint256 cfg)
        private
        view
        returns (bool useDistributeNoArg)
    {
        bytes32 ch;
        // Memory-safe `EXTCODEHASH` warms `minipool` once, proves non-empty bytecode, detects
        // Saturn-1 Megapool / Node Distributor `distribute()` vs classic minipool
        // `distributeBalance(bool)`, and lets all 4 canonical Rocket Pool codehashes bypass the
        // cold `approvedMinipools` SLOAD when `_CANONICAL_CODEHASH_BIT` is enabled.
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            ch := extcodehash(minipool)
        }
        bool isNoArg = ch == ROCKET_MEGAPOOL_CODEHASH || ch == ROCKET_NODE_DISTRIBUTOR_CODEHASH;
        if (
            (cfg & _CANONICAL_CODEHASH_BIT) != 0
                && (isNoArg
                    || ch == ROCKET_MINIPOOL_V3_CODEHASH
                    || ch == ROCKET_MINIPOOL_LEGACY_CODEHASH)
        ) {
            return isNoArg;
        }
        if (
            ch == bytes32(0) || ch == _EMPTY_CODEHASH
                || ((cfg & _ALLOWLIST_BIT) != 0 && !approvedMinipools[minipool])
        ) {
            // Called directly or from bounded `<= 8` minipool validation loops; atomic rollback.
            // forge-lint: disable-next-line(require-revert-in-loop)
            revert UnapprovedMinipool(minipool);
        }
        return isNoArg;
    }

    function _validateMinipools(address[] calldata minipools, uint256 cfg)
        private
        view
        returns (uint256 noArgMask)
    {
        uint256 count = minipools.length;
        if (count > _MAX_MINIPOOLS) revert TooManyMinipools(count);
        // Bounded loop (`<= 8` minipools); atomic pre-validation precedes any external call.
        // forge-lint: disable-start(require-revert-in-loop)
        for (uint256 i = 0; i < count;) {
            if (_validateMinipool(minipools[i], cfg)) {
                noArgMask |= uint256(1) << i;
            }
            unchecked {
                ++i;
            }
        }
        // forge-lint: disable-end(require-revert-in-loop)
    }

    function _distributeMinipools(address[] calldata minipools, uint256 noArgMask) private {
        uint256 count = minipools.length;
        // Bounded loop (`<= 8` validated targets); sequential distribution precedes collateral
        // measurement within the same atomic transaction.
        // forge-lint: disable-start(calls-loop)
        for (uint256 i = 0; i < count;) {
            _distributeMinipoolPacked(minipools[i], ((noArgMask >> i) & 1) != 0);
            unchecked {
                ++i;
            }
        }
        // forge-lint: disable-end(calls-loop)
    }

    function _validateAndDistributeMinipools(address[] calldata minipools, uint256 cfg) private {
        uint256 count = minipools.length;
        if (count > _MAX_MINIPOOLS) revert TooManyMinipools(count);
        // Bounded single-pass loop (`<= 8` targets); any revert rolls back the entire tx.
        // forge-lint: disable-start(calls-loop,require-revert-in-loop)
        for (uint256 i = 0; i < count;) {
            address mp = minipools[i];
            bool useDistributeNoArg = _validateMinipool(mp, cfg);
            _distributeMinipoolPacked(mp, useDistributeNoArg);
            unchecked {
                ++i;
            }
        }
        // forge-lint: disable-end(calls-loop,require-revert-in-loop)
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
        ethReceived = _burnAndPayBribe(
            burnAmount, params.minEthOut, params.bribeWei, params.minNetEthAfterBribe
        );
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

    function _burnAndPayBribe(
        uint256 burnAmount,
        uint256 minEthOut,
        uint256 bribeWei,
        uint256 minNetEthAfterBribe
    ) private returns (uint256 ethReceived) {
        // `nonReentrant` guards the full burn and bribe settlement; balance delta measures ETH out.
        // forge-lint: disable-start(reentrancy-balance)
        // slither-disable-start reentrancy-balance
        uint256 ethBefore = address(this).balance;
        RETH_TOKEN.burn(burnAmount);
        uint256 ethAfter = address(this).balance;
        // slither-disable-end reentrancy-balance
        // forge-lint: disable-end(reentrancy-balance)

        ethReceived = ethAfter > ethBefore ? ethAfter - ethBefore : 0;
        if (ethReceived < minEthOut) {
            revert InsufficientEthOut(ethReceived, minEthOut);
        }
        if (ethReceived < bribeWei || ethReceived - bribeWei < minNetEthAfterBribe) {
            revert InsufficientNetEthAfterBribe(ethReceived, bribeWei, minNetEthAfterBribe);
        }
        if (bribeWei > 0) {
            _sendEth(block.coinbase, bribeWei, true);
        }
    }

    function _validatePackedCore(uint256 word0, uint256 word1)
        private
        view
        returns (uint256 cfg, uint256 rethBurnAmount, uint256 bribeWei)
    {
        cfg = _hotConfig;
        if ((cfg & _OPERATOR_MASK) != uint256(uint160(msg.sender))) {
            _checkOwnerOrOperator();
        }
        if ((cfg & _PAUSED_BIT) != 0) revert ExecutorPaused();
        if ((word1 >> _PACKED_RESERVED_SHIFT) != 0) revert InvalidPackedParams();

        {
            uint256 deadline = word1 >> _PACKED_DEADLINE_SHIFT;
            // Short-lived bundle expiry deadline against bounded block timestamps.
            // forge-lint: disable-start(block-timestamp)
            // slither-disable-start timestamp
            if (block.timestamp > deadline) {
                // Bounded to `uint64` because reserved upper bits `[160..255]` were verified zero.
                // forge-lint: disable-next-line(unsafe-typecast)
                revert DeadlinePassed(uint64(deadline));
            }
            // slither-disable-end timestamp
            // forge-lint: disable-end(block-timestamp)
        }

        rethBurnAmount = word0 & _PACKED_UINT96_MASK;
        if (rethBurnAmount == 0) revert ZeroAmount();

        bribeWei = word0 >> _PACKED_BRIBE_SHIFT;
        uint256 bribeCap = (cfg >> _MAX_BRIBE_SHIFT) & _MAX_BRIBE_MASK;
        if (bribeWei > bribeCap) revert BribeExceedsCap(bribeWei, bribeCap);
    }

    function _checkPackedSentinel(address rethToken, uint256 rethBurnAmount, uint256 sentinel)
        private
        view
    {
        uint256 rethBal;
        // Memory-safe scratch-space (`0x00..0x3f`) staticcall to immutable `RETH_TOKEN`.
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            mstore(0x00, _SEL_BALANCE_OF)
            mstore(0x20, address())
            if iszero(staticcall(gas(), rethToken, 0x1c, 0x24, 0x00, 0x20)) {
                let rdsize := returndatasize()
                returndatacopy(0x00, 0x00, rdsize)
                revert(0x00, rdsize)
            }
            if lt(returndatasize(), 0x20) { revert(0x00, 0x00) }
            rethBal := mload(0x00)
        }
        unchecked {
            if (rethBal <= sentinel || rethBurnAmount > rethBal - sentinel) {
                revert InsufficientRethForSentinel(rethBal, rethBurnAmount, sentinel);
            }
        }
    }

    function _distributeMinipoolPacked(address minipool, bool useDistributeNoArg) private {
        // Memory-safe scratch-space (`0x00..0x3f`) dispatch on a target whose non-empty bytecode
        // was already verified via `extcodehash` in `_validateMinipool`: 4-byte `distribute()`
        // (`0xe4fc6b6d`) for Saturn-1 Megapools & Node Distributors, or 36-byte
        // `distributeBalance(true)` (`0x54efc6e5`) for classic Rocket Pool minipools.
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            let callSize := 0x24
            switch useDistributeNoArg
            case 0 {
                mstore(0x00, _SEL_DISTRIBUTE_BALANCE)
                mstore(0x20, 0x01)
            }
            default {
                mstore(0x00, _SEL_DISTRIBUTE)
                callSize := 0x04
            }
            if iszero(call(gas(), minipool, 0x00, 0x1c, callSize, 0x00, 0x00)) {
                let rdsize := returndatasize()
                returndatacopy(0x00, 0x00, rdsize)
                // Called directly or from bounded `<= 8` target loops; atomic tx rollback.
                // forge-lint: disable-next-line(require-revert-in-loop)
                revert(0x00, rdsize)
            }
        }
    }

    function _decodeAndValidateFallbackHeader()
        private
        view
        returns (
            uint256 cfg,
            uint256 mode,
            uint256 rethBurnAmount,
            uint256 minEthOut,
            uint256 bribeWei
        )
    {
        uint256 cdSize;
        // Memory-safe raw header inspection: enforces exact `33B`/`53B`/`73B` payload lengths.
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            cdSize := calldatasize()
            mode := byte(0, calldataload(0))
        }
        unchecked {
            if (mode > 2 || cdSize != 33 + mode * 20) revert InvalidPackedParams();
        }

        cfg = _hotConfig;
        if ((cfg & _OPERATOR_MASK) != uint256(uint160(msg.sender))) {
            _checkOwnerOrOperator();
        }
        if ((cfg & _PAUSED_BIT) != 0) revert ExecutorPaused();

        uint256 deadline;
        // Memory-safe big-endian extraction of `[1..32]` without ABI decoding overhead.
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            let w := calldataload(1)
            rethBurnAmount := shr(176, w)
            minEthOut := shr(176, calldataload(11))
            bribeWei := shr(192, calldataload(21))
            deadline := and(w, 0xffffffff)
        }

        // Short-lived bundle expiry deadline against bounded block timestamps.
        // forge-lint: disable-start(block-timestamp)
        // slither-disable-start timestamp
        if (block.timestamp > deadline) {
            // Bounded to `uint32` via `and(w, 0xffffffff)`.
            // forge-lint: disable-next-line(unsafe-typecast)
            revert DeadlinePassed(uint64(deadline));
        }
        // slither-disable-end timestamp
        // forge-lint: disable-end(block-timestamp)

        if (rethBurnAmount == 0) revert ZeroAmount();

        uint256 bribeCap = (cfg >> _MAX_BRIBE_SHIFT) & _MAX_BRIBE_MASK;
        if (bribeWei > bribeCap) revert BribeExceedsCap(bribeWei, bribeCap);
        if (minEthOut < bribeWei) revert InvalidPackedParams();
    }

    function _decodeAndValidateFallbackMinipools(uint256 mode, uint256 cfg)
        private
        view
        returns (address mp0, address mp1, uint256 noArgMask)
    {
        // Memory-safe raw 20B address extraction at byte offset `33`.
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            mp0 := shr(96, calldataload(33))
        }
        if (mode == 1) {
            noArgMask = _validateMinipool(mp0, cfg) ? 1 : 0;
            return (mp0, address(0), noArgMask);
        }
        // Memory-safe raw 20B address extraction at byte offset `53`.
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            mp1 := shr(96, calldataload(53))
        }
        if (mp0 == address(0) || mp1 == address(0)) revert ZeroAddress();
        if (mp0 == mp1) revert InvalidPackedParams();
        noArgMask = (_validateMinipoolNonZero(mp0, cfg) ? 1 : 0)
            | (_validateMinipoolNonZero(mp1, cfg) ? 2 : 0);
    }

    function _fallbackBurnAndPayBribe(
        address rethToken,
        uint256 burnAmount,
        uint256 minEthOut,
        uint256 bribeWei
    ) private {
        uint256 ethReceived;
        // `nonReentrant` guards the full burn and bribe settlement; scratch-space (`0x00..0x3f`)
        // `burn(uint256)` call against immutable `RETH_TOKEN` avoids memory expansion and extra
        // returndata decoding while bubbling any revert reason verbatim.
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            let ethBefore := selfbalance()
            mstore(0x00, _SEL_BURN)
            mstore(0x20, burnAmount)
            if iszero(call(gas(), rethToken, 0x00, 0x1c, 0x24, 0x00, 0x00)) {
                let rdsize := returndatasize()
                returndatacopy(0x00, 0x00, rdsize)
                revert(0x00, rdsize)
            }
            let ethAfter := selfbalance()
            ethReceived := mul(gt(ethAfter, ethBefore), sub(ethAfter, ethBefore))
        }

        // Upfront `minEthOut >= bribeWei` guarantees `ethReceived >= bribeWei` and
        // `ethReceived - bribeWei >= minEthOut - bribeWei` whenever `ethReceived >= minEthOut`.
        if (ethReceived < minEthOut) {
            revert InsufficientEthOut(ethReceived, minEthOut);
        }
        if (bribeWei != 0) {
            // Destination is strictly `block.coinbase` (capped builder bribe); `nonReentrant`
            // blocks reentrancy; zero-length return avoids returnbomb memory expansion.
            // slither-disable-next-line assembly
            assembly ("memory-safe") {
                if iszero(call(gas(), coinbase(), bribeWei, 0x00, 0x00, 0x00, 0x00)) {
                    mstore(0x00, _SEL_BRIBE_TRANSFER_FAILED)
                    revert(0x1c, 0x04)
                }
            }
        }
    }

    function _packedBurnAndPayBribe(
        address rethToken,
        uint256 burnAmount,
        uint256 bribeWei,
        uint256 word0,
        uint256 word1
    ) private returns (uint256 ethReceived) {
        // `nonReentrant` guards the full burn and bribe settlement; scratch-space (`0x00..0x3f`)
        // `burn(uint256)` call against immutable `RETH_TOKEN` avoids memory expansion and extra
        // returndata decoding while bubbling any revert reason verbatim.
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            let ethBefore := selfbalance()
            mstore(0x00, _SEL_BURN)
            mstore(0x20, burnAmount)
            if iszero(call(gas(), rethToken, 0x00, 0x1c, 0x24, 0x00, 0x00)) {
                let rdsize := returndatasize()
                returndatacopy(0x00, 0x00, rdsize)
                revert(0x00, rdsize)
            }
            let ethAfter := selfbalance()
            ethReceived := mul(gt(ethAfter, ethBefore), sub(ethAfter, ethBefore))
        }

        uint256 minEthOut = (word0 >> _PACKED_MIN_ETH_SHIFT) & _PACKED_UINT96_MASK;
        if (ethReceived < minEthOut) {
            revert InsufficientEthOut(ethReceived, minEthOut);
        }
        uint256 minNetEthAfterBribe = word1 & _PACKED_UINT96_MASK;
        unchecked {
            if (ethReceived < bribeWei || ethReceived - bribeWei < minNetEthAfterBribe) {
                revert InsufficientNetEthAfterBribe(ethReceived, bribeWei, minNetEthAfterBribe);
            }
        }
        if (bribeWei != 0) {
            // Destination is strictly `block.coinbase` (capped builder bribe); `nonReentrant`
            // blocks reentrancy; zero-length return avoids returnbomb memory expansion.
            // slither-disable-next-line assembly
            assembly ("memory-safe") {
                if iszero(call(gas(), coinbase(), bribeWei, 0x00, 0x00, 0x00, 0x00)) {
                    mstore(0x00, _SEL_BRIBE_TRANSFER_FAILED)
                    revert(0x1c, 0x04)
                }
            }
        }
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
}
