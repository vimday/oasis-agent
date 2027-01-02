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

import { IUniswapV3SwapCallback } from "./interfaces/IUniswapV3SwapCallback.sol";
import { IRocketTokenRETH } from "./OasisInventoryBurnExecutor.sol";

/// @notice Minimal Ekubo Core singleton interface for flash-accounting locks.
interface IEkuboCore {
    function lock() external;
}

/// @notice Minimal canonical Uniswap v3 pool interface (token identity + flash-swap entry).
interface IUniswapV3Pool {
    function token0() external view returns (address);
    function token1() external view returns (address);
    function swap(
        address recipient,
        bool zeroForOne,
        int256 amountSpecified,
        uint160 sqrtPriceLimitX96,
        bytes calldata data
    ) external returns (int256 amount0, int256 amount1);
}

/// @notice Minimal canonical WETH9 interface (native ETH wrap).
interface IWETH9 is IERC20 {
    function deposit() external payable;
}

/// @notice Minimal Curve CryptoSwap pool interface (coin identity + exchange).
interface ICurveCryptoSwap {
    function coins(uint256 i) external view returns (address);
    function exchange(uint256 i, uint256 j, uint256 dx, uint256 minDy) external returns (uint256);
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
contract OasisAtomicRethBurnExecutor is Ownable2Step, IUnlockCallback, IUniswapV3SwapCallback {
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

    /// @notice Bounded pure-atomic nested Ekubo Core + Uniswap v4 + Uniswap v3 tri-venue split
    ///         swap-and-burn intent sharing ONE single `rETH.burn`.
    struct TriSplitParams {
        uint64 deadline;
        bytes32 ekuboPoolConfig;
        uint96 ekuboSqrtRatioLimit;
        int128 ekuboSwapAmount;
        uint32 ekuboSkipAhead;
        PoolKey uniV4PoolKey;
        int256 uniV4AmountSpecified;
        uint160 uniV4SqrtPriceLimitX96;
        address uniV3Pool;
        uint128 uniV3RethOut;
        uint160 uniV3SqrtPriceLimitX96;
        uint256 maxUniV3WethIn;
        uint256 minTotalRethOut;
        uint256 bribeWei;
        uint256 minNetEthAfterBribe;
        address[] minipools;
    }

    /// @notice Bounded pure-atomic nested Uniswap v4 + Uniswap v3 2-venue split swap-and-burn
    ///         intent sharing ONE single `rETH.burn` with zero Ekubo Core interaction.
    struct UniV4UniV3SplitParams {
        uint64 deadline;
        PoolKey uniV4PoolKey;
        int256 uniV4AmountSpecified;
        uint160 uniV4SqrtPriceLimitX96;
        address uniV3Pool;
        uint128 uniV3RethOut;
        uint160 uniV3SqrtPriceLimitX96;
        uint256 maxUniV3WethIn;
        uint256 minTotalRethOut;
        uint256 bribeWei;
        uint256 minNetEthAfterBribe;
        address[] minipools;
    }

    /// @notice Bounded pure-atomic ETH -> intermediate (`wstETH`) -> rETH two-hop swap-and-burn
    ///         intent via nested Ekubo Core + Uniswap v4 PoolManager flash accounting.
    /// @dev Zero upfront capital, zero WETH wrap/unwrap, zero ERC-20 approvals, and ONE direct
    ///      `EKUBO_CORE -> UNIV4_POOL_MANAGER` intermediate token transfer.
    struct WstethTwoHopBurnParams {
        uint64 deadline;
        bytes32 ekuboPoolConfig;
        uint96 ekuboSqrtRatioLimit;
        uint32 ekuboSkipAhead;
        PoolKey uniV4PoolKey;
        uint128 rethOut;
        uint160 uniV4SqrtPriceLimitX96;
        uint256 maxEthOwed;
        uint256 minRethOut;
        uint256 bribeWei;
        uint256 minNetEthAfterBribe;
        address[] minipools;
    }

    uint256 private constant _MAX_MINIPOOLS = 8;
    uint256 private constant _DEFAULT_MAX_BRIBE_WEI = 0.05 ether;
    uint24 private constant _UNIV4_MAX_LP_FEE = 1_000_000;
    uint24 private constant _UNIV4_MAX_TICK_SPACING = 32_767;
    uint160 private constant _UNIV4_MIN_SQRT_PRICE = 4295128739;
    uint160 private constant _UNIV4_MAX_SQRT_PRICE =
        1461446703485210103287273052203988822378723970342;
    // Canonical Ekubo `SwapParameters` packs `isToken1` in bit 31 and `skipAhead` in bits [30..0].
    uint32 private constant _EKUBO_MAX_SKIP_AHEAD = 0x7fffffff;
    uint256 private constant _EKUBO_IS_TOKEN1_BIT = uint256(1) << 31;
    uint96 private constant _EKUBO_MIN_SQRT_RATIO = 0x400065a8177fae27;
    uint128 private constant _MAX_INT128_U128 = (uint128(1) << 127) - 1;
    // Fixed-width 146B raw-packed `ekubo_wsteth_curve_2hop` selector & wire length.
    bytes4 private constant _SEL_EKUBO_WSTETH_CURVE_PACKED = 0xbb890557;
    uint256 private constant _CURVE_PACKED_CALLDATA_LEN = 146;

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
    //   [227..255] reserved                       (29 bits, 0)
    uint256 private constant _OPERATOR_MASK = type(uint160).max;
    uint256 private constant _PAUSED_BIT = uint256(1) << 160;
    uint256 private constant _ALLOWLIST_BIT = uint256(1) << 161;
    uint256 private constant _MAX_BRIBE_SHIFT = 162;
    uint256 private constant _MAX_BRIBE_MASK = type(uint64).max;
    uint256 private constant _CANONICAL_CODEHASH_BIT = uint256(1) << 226;

    // Bit layout of fixed-width (100B) packed Ekubo exact-out atomic burn words:
    //   word0: [0..95]    absSwapAmount       (uint96, exact-out rETH > 0, negated to int128 < 0)
    //          [96..191]  sqrtRatioLimit      (uint96, full Ekubo sqrtRatioLimit != 0)
    //          [192..255] bribeWei            (uint64, <= _hotConfig.maxBribeWei)
    //   word1: [0..95]    minRethOut          (uint96, > 0)
    //          [96..159]  deadline            (uint64)
    //          [160..223] minNetEthAfterBribe (uint64)
    //          [224..254] skipAhead           (uint31, <= 0x7fffffff == _EKUBO_MAX_SKIP_AHEAD)
    //          [255]      reserved            (MUST be 0, else revert InvalidPackedParams())
    uint256 private constant _PACKED_UINT96_MASK = type(uint96).max;
    uint256 private constant _PACKED_UINT64_MASK = type(uint64).max;
    uint256 private constant _PACKED_SQRT_SHIFT = 96;
    uint256 private constant _PACKED_BRIBE_SHIFT = 192;
    uint256 private constant _PACKED_DEADLINE_SHIFT = 96;
    uint256 private constant _PACKED_MIN_NET_SHIFT = 160;
    uint256 private constant _PACKED_SKIP_SHIFT = 224;
    uint256 private constant _PACKED_RESERVED_SHIFT = 255;

    // Bit layout of fixed-width (164B) packed hookless two-hop atomic burn words:
    //   word0: [0..159]   intermediateToken       (address, non-zero & < RETH_TOKEN)
    //          [160..183] uniV4Fee                (uint24, <= _UNIV4_MAX_LP_FEE)
    //          [184..207] uniV4TickSpacing        (uint24, strictly positive 1..32767)
    //          [208..238] ekuboSkipAhead          (uint31, <= _EKUBO_MAX_SKIP_AHEAD)
    //          [239..255] reserved                (MUST be 0, else revert InvalidPackedParams())
    //   word1: [0..95]    rethOut                 (uint96, > 0)
    //          [96..191]  ekuboSqrtRatioLimit     (uint96, != 0)
    //          [192..255] bribeWei                (uint64, <= _hotConfig.maxBribeWei)
    //   word2: [0..95]    maxEthOwed              (uint96, > 0)
    //          [96..191]  minRethOut              (uint96, > 0)
    //          [192..255] deadline                (uint64)
    //   word3: [0..159]   uniV4SqrtPriceLimitX96  (uint160, strictly inside UniV4 sqrt bounds)
    //          [160..223] minNetEthAfterBribe     (uint64)
    //          [224..255] reserved                (MUST be 0, else revert InvalidPackedParams())
    uint256 private constant _TWOHOP_W0_FEE_SHIFT = 160;
    uint256 private constant _TWOHOP_W0_TICK_SPACING_SHIFT = 184;
    uint256 private constant _TWOHOP_W0_SKIP_SHIFT = 208;
    uint256 private constant _TWOHOP_W0_RESERVED_SHIFT = 239;
    uint256 private constant _TWOHOP_W3_MIN_NET_SHIFT = 160;
    uint256 private constant _TWOHOP_W3_RESERVED_SHIFT = 224;

    // Right-aligned 4-byte selectors for scratch-space (`0x1c..0x3f`) inline assembly calls.
    // bytes4(keccak256("lock()")) == IEkuboCore.lock.selector
    uint256 private constant _SEL_EKUBO_LOCK = 0xf83d08ba;
    // bytes4(keccak256("distributeBalance(bool)")) == IRocketMinipool.distributeBalance.selector
    uint256 private constant _SEL_DISTRIBUTE_BALANCE = 0x54efc6e5;
    // bytes4(keccak256("distribute()")) for Rocket Pool Saturn-1 Megapools & Node Distributors.
    uint256 private constant _SEL_DISTRIBUTE = 0xe4fc6b6d;
    // bytes4(keccak256("BribeTransferFailed()")) == BribeTransferFailed.selector
    uint256 private constant _SEL_BRIBE_TRANSFER_FAILED = 0x35001860;
    // bytes4(keccak256("approve(address,uint256)")) == IERC20.approve.selector
    uint256 private constant _SEL_APPROVE = 0x095ea7b3;
    // bytes4(keccak256("balanceOf(address)")) == IERC20.balanceOf.selector
    uint256 private constant _SEL_BALANCE_OF = 0x70a08231;
    // bytes4(keccak256("exchange(uint256,uint256,uint256,uint256)")) == ICurveCryptoSwap.exchange
    uint256 private constant _SEL_CURVE_EXCHANGE = 0x5b41b908;
    // bytes4(keccak256("coins(uint256)")) == ICurveCryptoSwap.coins.selector
    uint256 private constant _SEL_CURVE_COINS = 0xc6610657;
    // bytes4(keccak256("token0()")) == IUniswapV3Pool.token0.selector
    uint256 private constant _SEL_TOKEN0 = 0x0dfe1681;
    // bytes4(keccak256("token1()")) == IUniswapV3Pool.token1.selector
    uint256 private constant _SEL_TOKEN1 = 0xd21220a7;

    uint256 private constant _UNLOCKED = 0;
    uint256 private constant _LOCKED = 1;

    uint256 private constant _CB_NONE = 0;
    uint256 private constant _CB_EKUBO = 1;
    uint256 private constant _CB_UNIV4 = 2;
    uint256 private constant _CB_SPLIT_EKUBO = 3;
    uint256 private constant _CB_SPLIT_UNIV4 = 4;
    // Tri-venue and V4+V3 split stages; `_CB_*_EKUBO + 1 == _CB_*_UNIV4` and
    // `_CB_*_UNIV4 + 1 == _CB_*_UNIV3` (advanced inside callbacks).
    uint256 private constant _CB_TRI_EKUBO = 5;
    uint256 private constant _CB_TRI_UNIV4 = 6;
    uint256 private constant _CB_TRI_UNIV3 = 7;
    uint256 private constant _CB_V4V3_UNIV4 = 8;
    uint256 private constant _CB_V4V3_UNIV3 = 9;
    uint256 private constant _CB_TWOHOP_EKUBO = 10;
    uint256 private constant _CB_TWOHOP_UNIV4 = 11;
    uint256 private constant _CB_CURVE_EKUBO = 12;

    // EIP-1153 transient storage slots: lock and Curve base use `keccak256(...) - 1`;
    // internal single-tx callback gate and scratch parameter/result slots use compact indices
    // `1..15` (isolated EIP-1153 address space; non-upgradeable contract with zero inherited
    // transient storage).
    uint256 private constant _TSLOT_LOCK =
        0xcd941cab26353ad5b9f6396e85aec143484a52b2c937c6087f30c41370744635;
    uint256 private constant _TSLOT_EKUBO_CONFIG = 1;
    uint256 private constant _TSLOT_EKUBO_SWAP = 2;
    uint256 private constant _TSLOT_UNIV4_KEY = 3;
    uint256 private constant _TSLOT_UNIV4_AMOUNT = 4;
    uint256 private constant _TSLOT_SPLIT_EKUBO_LEG = 5;
    uint256 private constant _TSLOT_RES_PACKED = 6;
    uint256 private constant _TSLOT_RES_REDEEMED = 7;
    uint256 private constant _TSLOT_TRI_UNIV4_LEG = 8;
    uint256 private constant _TSLOT_UNIV3_POOL = 9;
    uint256 private constant _TSLOT_UNIV3_LIMIT = 10;
    uint256 private constant _TSLOT_UNIV3_AMOUNTS = 11;
    uint256 private constant _TSLOT_TWOHOP_TOKEN = 12;
    uint256 private constant _TSLOT_TWOHOP_MAX_ETH = 13;
    uint256 private constant _TSLOT_TWOHOP_WSTETH = 14;
    uint256 private constant _TSLOT_CALLBACK = 15;
    // keccak256("oasis.atomic-reth-burn.curve.base") - 1; 6 contiguous slots:
    //   +0 ekuboPoolConfig, +1 swapPacked, +2 intermediateToken, +3 curvePool,
    //   +4 (minWstethOutWei | minRethOutWei << 128), +5 rethBurnWei.
    uint256 private constant _TSLOT_CURVE_BASE =
        0xc484aadbe883df70935b8ad480f684983601db20803281793136c0688eaef1b3;

    error ZeroAddress();
    error ZeroAmount();
    error NoStateChange();
    error InvalidPackedParams();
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
    error UnapprovedUniV3Pool(address pool);
    error InvalidUniV3PoolTokens(address pool);
    error InvalidUniV3Amount(uint256 amount);
    error UniV3WethExceedsMax(uint256 wethOwed, uint256 maxWethIn);
    error UnexpectedUniV3Deltas(int256 amount0, int256 amount1);
    error WethTransferFailed();
    error UnapprovedEkuboTwoHopPool(bytes32 poolId);
    error UnapprovedUniV4Pool(bytes32 poolId);
    error InvalidTwoHopIntermediateToken(address token);
    error InvalidTwoHopRethOut(uint128 rethOut);
    error InvalidEkuboSkipAhead(uint32 skipAhead);
    error IntermediateTokenAmountMismatch(uint256 ekuboOut, uint256 uniV4Required);
    error TwoHopEthOwedExceedsMax(uint256 ethOwed, uint256 maxEthOwed);
    error InvalidCurvePoolTokens(address curvePool);
    error UnapprovedCurvePool(address curvePool);
    error InsufficientIntermediateOut(uint256 intermediateOut, uint256 minIntermediateOut);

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
    event CanonicalMinipoolCodehashAllowedSet(bool allowed, address indexed actor);
    event MaxBribeSet(uint256 oldMaxBribeWei, uint256 newMaxBribeWei, address indexed actor);
    event PausedSet(bool paused, address indexed actor);
    event ApprovedUniV3PoolSet(
        address indexed pool, address indexed wethToken, address indexed actor
    );
    event ApprovedEkuboTwoHopPoolSet(
        bytes32 indexed poolId,
        address indexed intermediateToken,
        bytes32 poolConfig,
        bool allowed,
        address indexed actor
    );
    event ApprovedUniV4PoolSet(
        bytes32 indexed poolId,
        address indexed intermediateToken,
        uint24 fee,
        int24 tickSpacing,
        bool allowed,
        address indexed actor
    );
    event ApprovedCurvePoolSet(
        address indexed curvePool, address indexed intermediateToken, address indexed actor
    );
    event WstethTwoHopBurnExecuted(
        address indexed intermediateToken,
        uint256 rethBurned,
        uint256 wstethSettled,
        uint256 ethOwed,
        uint256 ethRedeemed,
        uint256 bribeWei,
        uint256 netEthProfit
    );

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
    // Owner-only explicit Uniswap v3 rETH/WETH pool allowlist (`token0 == RETH_TOKEN`,
    // `token1 == wethToken`); `address(0)` means not approved.
    mapping(address pool => address wethToken) public approvedUniV3Pools;
    // Owner-only explicit Ekubo two-hop pool allowlist keyed by
    // `keccak256(abi.encode(address(0), intermediateToken, ekuboPoolConfig))`.
    mapping(bytes32 poolId => bool allowed) public approvedEkuboTwoHopPools;
    // Owner-only explicit Uniswap v4 two-hop pool allowlist keyed by `keccak256(abi.encode(key))`
    // where `currency0 == intermediateToken` (< `RETH_TOKEN`), `currency1 == RETH_TOKEN`, and
    // `hooks == address(0)`.
    mapping(bytes32 poolId => bool allowed) public approvedUniV4Pools;
    // Owner-only explicit Curve CryptoSwap `(intermediateToken, RETH_TOKEN)` pool allowlist
    // (`coins(0) == intermediateToken`, `coins(1) == RETH_TOKEN`); `address(0)` means unapproved.
    mapping(address curvePool => address intermediateToken) public approvedCurvePools;

    modifier onlyOwnerOrOperator() {
        _checkOwnerOrOperator();
        _;
    }

    modifier nonReentrant() {
        _enterNonReentrant();
        _;
        _exitNonReentrant();
    }

    function _enterNonReentrant() private {
        if (_tload(_TSLOT_LOCK) != _UNLOCKED) revert ReentrantCall();
        _tstore(_TSLOT_LOCK, _LOCKED);
    }

    function _exitNonReentrant() private {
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

    /// @notice Non-payable strict fail-closed raw-packed (`146 B`) entrypoint for monolithic
    ///         `ekubo_wsteth_curve_2hop` (`0xbb890557`) pure-atomic rETH burns.
    /// @dev Zero silent fallback behavior: any calldata whose selector != `0xbb890557` or length !=
    ///      `146` reverts immediately with `InvalidPackedParams()`. Returns raw 64-byte ABI-encoded
    ///      `(uint256 rethBurned, uint256 ethProfit)` from scratch space (`0x00..0x3f`).
    fallback() external {
        _enterNonReentrant();
        if (
            msg.data.length != _CURVE_PACKED_CALLDATA_LEN
                || msg.sig != _SEL_EKUBO_WSTETH_CURVE_PACKED
        ) {
            revert InvalidPackedParams();
        }
        (uint256 rethBurned, uint256 ethProfit) = _executeCurveTwoHopPacked();
        _exitNonReentrant();
        // Write ABI-encoded `(uint256 rethBurned, uint256 ethProfit)` to scratch space
        // (`0x00..0x3f`) and return 64 bytes with zero memory expansion.
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            mstore(0x00, rethBurned)
            mstore(0x20, ethProfit)
            return(0x00, 0x40)
        }
    }

    /// @notice Whether execution and profit sweeps are currently paused.
    function paused() external view returns (bool) {
        return (_hotConfig & _PAUSED_BIT) != 0;
    }

    /// @notice Whether pre-burn minipool distribution requires explicit allowlisting.
    function enforceMinipoolAllowlist() external view returns (bool) {
        return (_hotConfig & _ALLOWLIST_BIT) != 0;
    }

    /// @notice Whether canonical Rocket Pool codehashes bypass the allowlist SLOAD.
    function allowCanonicalMinipoolCodehash() external view returns (bool) {
        return (_hotConfig & _CANONICAL_CODEHASH_BIT) != 0;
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
        _setHotConfigBit(_PAUSED_BIT, paused_);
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

    /// @notice Allowlist (non-zero `wethToken`) or revoke (`wethToken == address(0)`) a Uniswap v3
    ///         rETH/WETH pool for the tri-venue split. Approval verifies on-chain pool identity
    ///         `token0() == RETH_TOKEN` and `token1() == wethToken`.
    function setApprovedUniV3Pool(address pool, address wethToken) external onlyOwner {
        if (pool == address(0)) revert ZeroAddress();
        address current = approvedUniV3Pools[pool];
        if (wethToken == address(0)) {
            if (current == address(0)) revert NoStateChange();
            delete approvedUniV3Pools[pool];
        } else {
            if (current == wethToken) revert NoStateChange();
            if (!_verifyPoolTokens(
                    pool, _SEL_TOKEN0, _SEL_TOKEN1, address(RETH_TOKEN), wethToken, false
                )) revert InvalidUniV3PoolTokens(pool);
            approvedUniV3Pools[pool] = wethToken;
        }
        emit ApprovedUniV3PoolSet(pool, wethToken, msg.sender);
    }

    /// @notice Allowlist or revoke an Ekubo Core `(ETH, intermediateToken, poolConfig)` pool for
    ///         pure-atomic two-hop execution (`executeAtomicBurnWstethTwoHop`).
    function setApprovedEkuboTwoHopPool(address intermediateToken, bytes32 poolConfig, bool allowed)
        external
        onlyOwner
    {
        if (intermediateToken == address(0)) revert ZeroAddress();
        if (intermediateToken == address(RETH_TOKEN)) {
            revert InvalidTwoHopIntermediateToken(intermediateToken);
        }
        _validateEkuboPoolConfig(poolConfig);

        bytes32 poolId = _ekuboTwoHopPoolId(intermediateToken, poolConfig);
        if (approvedEkuboTwoHopPools[poolId] == allowed) revert NoStateChange();
        approvedEkuboTwoHopPools[poolId] = allowed;
        emit ApprovedEkuboTwoHopPoolSet(poolId, intermediateToken, poolConfig, allowed, msg.sender);
    }

    /// @notice Allowlist or revoke a hookless Uniswap v4 `(intermediateToken, RETH_TOKEN)` pool
    ///         for pure-atomic two-hop execution (`executeAtomicBurnWstethTwoHop`).
    function setApprovedUniV4Pool(PoolKey calldata poolKey, bool allowed) external onlyOwner {
        address intermediateToken = Currency.unwrap(poolKey.currency0);
        if (
            intermediateToken == address(0) || intermediateToken >= address(RETH_TOKEN)
                || Currency.unwrap(poolKey.currency1) != address(RETH_TOKEN)
                || address(poolKey.hooks) != address(0) || poolKey.tickSpacing <= 0
                || poolKey.fee > _UNIV4_MAX_LP_FEE
        ) {
            revert InvalidUniV4PoolKey();
        }
        bytes32 poolId = _uniV4TwoHopPoolId(intermediateToken, poolKey.fee, poolKey.tickSpacing);
        if (approvedUniV4Pools[poolId] == allowed) revert NoStateChange();
        approvedUniV4Pools[poolId] = allowed;
        emit ApprovedUniV4PoolSet(
            poolId, intermediateToken, poolKey.fee, poolKey.tickSpacing, allowed, msg.sender
        );
    }

    /// @notice Allowlist (non-zero `intermediateToken`) or revoke
    ///         (`intermediateToken == address(0)`) a Curve CryptoSwap `(intermediateToken,
    ///         RETH_TOKEN)` pool for `ekubo_wsteth_curve_2hop` (`0xbb890557`). Approval verifies
    ///         on-chain `coins(0) == intermediateToken` and `coins(1) == RETH_TOKEN`.
    function setApprovedCurvePool(
        address curvePool,
        address intermediateToken,
        uint8 iIndex,
        uint8 jIndex
    ) external onlyOwner {
        if (curvePool == address(0)) revert ZeroAddress();
        address current = approvedCurvePools[curvePool];
        if (intermediateToken == address(0)) {
            if (current == address(0)) revert NoStateChange();
            delete approvedCurvePools[curvePool];
        } else {
            if (intermediateToken == address(RETH_TOKEN)) {
                revert InvalidTwoHopIntermediateToken(intermediateToken);
            }
            if (iIndex != 0 || jIndex != 1) revert InvalidPackedParams();
            if (current == intermediateToken) revert NoStateChange();
            if (!_verifyPoolTokens(
                    curvePool,
                    _SEL_CURVE_COINS,
                    _SEL_CURVE_COINS,
                    intermediateToken,
                    address(RETH_TOKEN),
                    true
                )) revert InvalidCurvePoolTokens(curvePool);
            approvedCurvePools[curvePool] = intermediateToken;
        }
        emit ApprovedCurvePoolSet(curvePool, intermediateToken, msg.sender);
    }

    /// @notice Toggle whether pre-burn minipool distribution requires explicit allowlisting.
    function setEnforceMinipoolAllowlist(bool enforced) external onlyOwner {
        _setHotConfigBit(_ALLOWLIST_BIT, enforced);
        emit MinipoolAllowlistEnforcedSet(enforced, msg.sender);
    }

    /// @notice Toggle whether canonical Rocket Pool codehashes bypass the allowlist SLOAD.
    function setAllowCanonicalMinipoolCodehash(bool allowed) external onlyOwner {
        _setHotConfigBit(_CANONICAL_CODEHASH_BIT, allowed);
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
        uint256 cfg = _validateHotPath(params.deadline, params.bribeWei);

        uint256 swapPacked = _validateAndPackEkuboSwap(
            params.poolConfig, params.sqrtRatioLimit, params.swapAmount, params.skipAhead
        );

        _validateAndDistributeMinipools(params.minipools, cfg);

        _tstore(_TSLOT_EKUBO_CONFIG, uint256(params.poolConfig));
        _tstore(_TSLOT_EKUBO_SWAP, swapPacked);
        _tstore(_TSLOT_CALLBACK, _CB_EKUBO);

        return
            _runEkuboLockAndFinalize(params.minRethOut, params.bribeWei, params.minNetEthAfterBribe);
    }

    /// @notice Ultra-low-gas fixed-width (100B calldata) 0-minipool pure-atomic Ekubo exact-out
    ///         rETH burn hot path.
    /// @dev Zero persistent SSTOREs on the hot path. Enforces identical Two-Zone custody,
    ///      single-SLOAD `_hotConfig` guards, EIP-1153 `nonReentrant`, single-use `_CB_EKUBO`
    ///      callback gate (`EKUBO_CORE.lock()`), strict zero-extension `poolConfig`, nonzero
    ///      `sqrtRatioLimit` / `absSwapAmount` / `minRethOut`, reserved bit 255 == 0, net ETH
    ///      profit floor, and zero-alloc `block.coinbase` bribe delivery.
    function executeAtomicBurnEkuboPacked(bytes32 poolConfig, uint256 word0, uint256 word1)
        external
        nonReentrant
        returns (uint256 rethBurned, uint256 ethProfit)
    {
        return _executeAtomicBurnEkuboPacked(poolConfig, address(0), false, word0, word1);
    }

    /// @notice Ultra-low-gas fixed-width (132B calldata) 1-minipool pure-atomic Ekubo exact-out
    ///         rETH burn hot path.
    /// @dev Enforces all `executeAtomicBurnEkuboPacked` invariants plus `minipool != address(0)`
    ///      and `approvedMinipools[minipool]` when allowlist enforcement is active, then executes
    ///      `minipool.distributeBalance(true)` before opening `EKUBO_CORE.lock()`.
    function executeAtomicBurnEkuboPacked1(
        bytes32 poolConfig,
        address minipool,
        uint256 word0,
        uint256 word1
    ) external nonReentrant returns (uint256 rethBurned, uint256 ethProfit) {
        return _executeAtomicBurnEkuboPacked(poolConfig, minipool, true, word0, word1);
    }

    function _executeAtomicBurnEkuboPacked(
        bytes32 poolConfig,
        address minipool,
        bool hasMinipool,
        uint256 word0,
        uint256 word1
    ) private returns (uint256 rethBurned, uint256 ethProfit) {
        if ((word1 >> _PACKED_RESERVED_SHIFT) != 0) revert InvalidPackedParams();

        uint256 bribeWei = word0 >> _PACKED_BRIBE_SHIFT;
        // Bounded to `uint64` by `_PACKED_UINT64_MASK`.
        // forge-lint: disable-next-line(unsafe-typecast)
        uint64 deadline = uint64((word1 >> _PACKED_DEADLINE_SHIFT) & _PACKED_UINT64_MASK);
        uint256 cfg = _validateHotPath(deadline, bribeWei);

        uint256 minRethOut = word1 & _PACKED_UINT96_MASK;
        if (minRethOut == 0) revert ZeroAmount();
        uint256 absSwapAmount = word0 & _PACKED_UINT96_MASK;
        uint256 swapPacked = _validateAndPackEkuboSwap(
            poolConfig,
            // Bounded to `uint96` by `_PACKED_UINT96_MASK`.
            // forge-lint: disable-next-line(unsafe-typecast)
            uint96((word0 >> _PACKED_SQRT_SHIFT) & _PACKED_UINT96_MASK),
            // `0 <= absSwapAmount <= type(uint96).max < type(int128).max`; negation never
            // overflows `int128` (`0` reverts `ZeroAmount()` inside `_validateAndPackEkuboSwap`).
            // forge-lint: disable-next-line(unsafe-typecast)
            int128(-int256(absSwapAmount)),
            // Bit 255 of `word1` was verified zero above, so `word1 >> 224` fits in 31 bits
            // (`<= _EKUBO_MAX_SKIP_AHEAD`) and is OR'd with `_EKUBO_IS_TOKEN1_BIT` (`isToken1=1`).
            // forge-lint: disable-next-line(unsafe-typecast)
            uint32(_EKUBO_IS_TOKEN1_BIT | (word1 >> _PACKED_SKIP_SHIFT))
        );

        if (hasMinipool) {
            _validateAndDistributeSingleMinipool(minipool, cfg);
        }

        _tstore(_TSLOT_EKUBO_CONFIG, uint256(poolConfig));
        _tstore(_TSLOT_EKUBO_SWAP, swapPacked);
        _tstore(_TSLOT_CALLBACK, _CB_EKUBO);

        return _executePackedEkuboLockAndSettle(
            minRethOut, bribeWei, (word1 >> _PACKED_MIN_NET_SHIFT) & _PACKED_UINT64_MASK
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
        uint256 cfg = _validateHotPath(params.deadline, params.bribeWei);

        uint256 swapPacked = _validateAndPackEkuboSwap(
            params.ekuboPoolConfig,
            params.ekuboSqrtRatioLimit,
            params.ekuboSwapAmount,
            params.ekuboSkipAhead
        );
        uint256 keyPacked = _validateAndPackUniV4Key(
            params.uniV4PoolKey, params.uniV4AmountSpecified, params.uniV4SqrtPriceLimitX96
        );

        _validateAndDistributeMinipools(params.minipools, cfg);

        _armEkuboUniV4Split(
            params.ekuboPoolConfig,
            swapPacked,
            keyPacked,
            params.uniV4AmountSpecified,
            _CB_SPLIT_EKUBO
        );

        return _runEkuboLockAndFinalize(
            params.minTotalRethOut, params.bribeWei, params.minNetEthAfterBribe
        );
    }

    /// @notice Execute a zero-inventory, zero-flash-loan-fee pure-atomic tri-venue split rETH burn
    ///         across Ekubo Core, Uniswap v4, AND an allowlisted Uniswap v3 rETH/WETH pool via
    ///         nested flash accounting (`Ekubo.lock()` -> `UniV4.unlock()` -> `UniV3.swap()` ->
    ///         single `rETH.burn(ekubo + univ4 + univ3)` -> pay UniV3 WETH -> settle UniV4 ->
    ///         settle Ekubo).
    /// @dev Zero persistent SSTOREs on the hot path. UniV3 leg is exact-output
    ///      (`zeroForOne == false`, `amountSpecified == -uniV3RethOut`) and its WETH debt is capped
    ///      by `maxUniV3WethIn`. Every stage is gated by a single-use transient callback flag plus
    ///      strict caller authentication.
    function executeAtomicBurnTriSplit(TriSplitParams calldata params)
        external
        nonReentrant
        returns (uint256 rethBurned, uint256 ethOwed, uint256 ethRedeemed, uint256 netEthProfit)
    {
        uint256 cfg = _validateHotPath(params.deadline, params.bribeWei);

        uint256 swapPacked = _validateAndPackEkuboSwap(
            params.ekuboPoolConfig,
            params.ekuboSqrtRatioLimit,
            params.ekuboSwapAmount,
            params.ekuboSkipAhead
        );
        uint256 keyPacked = _validateAndPackUniV4Key(
            params.uniV4PoolKey, params.uniV4AmountSpecified, params.uniV4SqrtPriceLimitX96
        );
        _validateAndArmUniV3Leg(
            params.uniV3Pool,
            params.uniV3RethOut,
            params.uniV3SqrtPriceLimitX96,
            params.maxUniV3WethIn
        );

        _validateAndDistributeMinipools(params.minipools, cfg);

        _armEkuboUniV4Split(
            params.ekuboPoolConfig,
            swapPacked,
            keyPacked,
            params.uniV4AmountSpecified,
            _CB_TRI_EKUBO
        );

        return _runEkuboLockAndFinalize(
            params.minTotalRethOut, params.bribeWei, params.minNetEthAfterBribe
        );
    }

    function _armEkuboUniV4Split(
        bytes32 ekuboPoolConfig,
        uint256 swapPacked,
        uint256 keyPacked,
        int256 uniV4AmountSpecified,
        uint256 cb
    ) private {
        _tstore(_TSLOT_EKUBO_CONFIG, uint256(ekuboPoolConfig));
        _tstore(_TSLOT_EKUBO_SWAP, swapPacked);
        _tstore(_TSLOT_UNIV4_KEY, keyPacked);
        // Signed two's complement bit-pattern preserved identically across transient storage.
        // forge-lint: disable-next-line(unsafe-typecast)
        _tstore(_TSLOT_UNIV4_AMOUNT, uint256(uniV4AmountSpecified));
        _tstore(_TSLOT_CALLBACK, cb);
    }

    /// @notice Execute a zero-inventory, zero-flash-loan-fee pure-atomic 2-venue split rETH burn
    ///         across Uniswap v4 AND an allowlisted Uniswap v3 rETH/WETH pool via nested flash
    ///         accounting (`UniV4.unlock()` -> `UniV3.swap()` -> single `rETH.burn(univ4 + univ3)`
    ///         -> pay UniV3 WETH -> settle UniV4 ETH), touching zero Ekubo storage or callbacks.
    /// @dev Zero persistent SSTOREs on the hot path. UniV3 leg is exact-output
    ///      (`zeroForOne == false`, `amountSpecified == -uniV3RethOut`) and its WETH debt is capped
    ///      by `maxUniV3WethIn`. Every stage is gated by a single-use transient callback flag plus
    ///      strict caller authentication (`_CB_V4V3_UNIV4` -> `_CB_V4V3_UNIV3`).
    function executeAtomicBurnUniV4UniV3Split(UniV4UniV3SplitParams calldata params)
        external
        nonReentrant
        returns (uint256 rethBurned, uint256 ethOwed, uint256 ethRedeemed, uint256 netEthProfit)
    {
        uint256 cfg = _validateHotPath(params.deadline, params.bribeWei);

        uint256 keyPacked = _validateAndPackUniV4Key(
            params.uniV4PoolKey, params.uniV4AmountSpecified, params.uniV4SqrtPriceLimitX96
        );
        _validateAndArmUniV3Leg(
            params.uniV3Pool,
            params.uniV3RethOut,
            params.uniV3SqrtPriceLimitX96,
            params.maxUniV3WethIn
        );

        _validateAndDistributeMinipools(params.minipools, cfg);

        _tstore(_TSLOT_UNIV4_KEY, keyPacked);
        // Signed two's complement bit-pattern preserved identically across transient storage.
        // forge-lint: disable-next-line(unsafe-typecast)
        _tstore(_TSLOT_UNIV4_AMOUNT, uint256(params.uniV4AmountSpecified));
        _tstore(_TSLOT_CALLBACK, _CB_V4V3_UNIV4);

        return _runUniV4UnlockAndFinalize(
            params.minTotalRethOut, params.bribeWei, params.minNetEthAfterBribe
        );
    }

    /// @notice Execute a zero-inventory, zero-flash-loan-fee pure-atomic two-hop rETH burn routing
    ///         `Ekubo Core (ETH -> intermediateToken) -> Uniswap v4 (intermediateToken -> rETH) ->
    ///         rETH.burn()` with ONE direct `EKUBO_CORE -> UNIV4_POOL_MANAGER` ERC-20 transfer,
    ///         zero WETH wrap/unwrap, and zero ERC-20 approvals.
    /// @dev Both the Ekubo `(ETH, intermediateToken, ekuboPoolConfig)` pool AND the hookless
    ///      Uniswap v4 `(intermediateToken, RETH_TOKEN)` pool MUST be explicitly owner-allowlisted.
    ///      Enforces exact 0-wei intermediate conservation (`-ekuboDelta1 == -uniV4Delta0 ==
    ///      uniV4SettlePaid`), `ethOwed <= maxEthOwed`, `rethBurned >= minRethOut`, and positive
    ///      net ETH profit >= `minNetEthAfterBribe` after optional capped builder bribe.
    function executeAtomicBurnWstethTwoHop(WstethTwoHopBurnParams calldata params)
        external
        nonReentrant
        returns (uint256 rethBurned, uint256 ethOwed, uint256 ethRedeemed, uint256 netEthProfit)
    {
        address intermediateToken = _validateAndArmTwoHop(params);

        (rethBurned, ethOwed, ethRedeemed, netEthProfit) = _runEkuboLockAndFinalize(
            params.minRethOut, params.bribeWei, params.minNetEthAfterBribe
        );

        // `nonReentrant` (EIP-1153) blocks reentrancy; realized settlement values are only known
        // after `EKUBO_CORE.lock()` and `_finalizeSettlement` complete.
        // forge-lint: disable-start(reentrancy-events)
        // slither-disable-start reentrancy-events
        emit WstethTwoHopBurnExecuted(
            intermediateToken,
            rethBurned,
            _tload(_TSLOT_TWOHOP_WSTETH),
            ethOwed,
            ethRedeemed,
            params.bribeWei,
            netEthProfit
        );
        // slither-disable-end reentrancy-events
        // forge-lint: disable-end(reentrancy-events)
    }

    function _validateAndArmTwoHop(WstethTwoHopBurnParams calldata params)
        private
        returns (address intermediateToken)
    {
        uint256 cfg = _validateHotPath(params.deadline, params.bribeWei);

        if (params.rethOut == 0 || params.maxEthOwed == 0) revert ZeroAmount();
        if (params.rethOut > _MAX_INT128_U128) {
            revert InvalidTwoHopRethOut(params.rethOut);
        }

        uint256 keyPacked;
        (intermediateToken, keyPacked) =
            _validateAndPackTwoHopUniV4Key(params.uniV4PoolKey, params.uniV4SqrtPriceLimitX96);
        uint256 ekuboMeta = _validateAndPackTwoHopEkuboMeta(
            intermediateToken,
            params.ekuboPoolConfig,
            params.ekuboSqrtRatioLimit,
            params.ekuboSkipAhead
        );

        _validateAndDistributeMinipools(params.minipools, cfg);

        _armTwoHopTransient(
            params.ekuboPoolConfig,
            ekuboMeta,
            keyPacked,
            uint256(params.rethOut),
            intermediateToken,
            params.maxEthOwed
        );
    }

    /// @notice Ultra-low-gas fixed-width (164B calldata) 0-minipool pure-atomic hookless two-hop
    ///         rETH burn hot path (`Ekubo Core ETH -> intermediateToken -> UniV4 -> rETH.burn()`).
    /// @dev Zero persistent SSTOREs on the hot path. Enforces identical Two-Zone custody,
    ///      single-SLOAD `_hotConfig` guards, EIP-1153 `nonReentrant`, single-use
    ///      `_CB_TWOHOP_EKUBO` -> `_CB_TWOHOP_UNIV4` callback gates, owner-approved Ekubo & UniV4
    ///      pool allowlists, zero reserved bits (`word0[239..255]`, `word3[224..255]`), 0-wei
    ///      intermediate conservation, `maxEthOwed`, `minRethOut`, net ETH profit floor, and
    ///      zero-alloc scratch-space `EKUBO_CORE.lock()` & `block.coinbase` bribe delivery.
    function executeAtomicBurnWstethTwoHopPacked(
        bytes32 ekuboPoolConfig,
        uint256 word0,
        uint256 word1,
        uint256 word2,
        uint256 word3
    ) external nonReentrant returns (uint256 rethBurned, uint256 ethProfit) {
        return _executeAtomicBurnWstethTwoHopPacked(
                ekuboPoolConfig, address(0), false, word0, word1, word2, word3
            );
    }

    /// @notice Ultra-low-gas fixed-width (196B calldata) 1-minipool pure-atomic hookless two-hop
    ///         rETH burn hot path (`Ekubo Core ETH -> intermediateToken -> UniV4 -> rETH.burn()`).
    /// @dev Enforces all `executeAtomicBurnWstethTwoHopPacked` invariants plus
    ///      `minipool != address(0)` and `approvedMinipools[minipool]` when allowlist enforcement
    ///      is active, then executes `minipool.distributeBalance(true)` before opening
    ///      `EKUBO_CORE.lock()`.
    function executeAtomicBurnWstethTwoHopPacked1(
        bytes32 ekuboPoolConfig,
        address minipool,
        uint256 word0,
        uint256 word1,
        uint256 word2,
        uint256 word3
    ) external nonReentrant returns (uint256 rethBurned, uint256 ethProfit) {
        return _executeAtomicBurnWstethTwoHopPacked(
                ekuboPoolConfig, minipool, true, word0, word1, word2, word3
            );
    }

    function _executeAtomicBurnWstethTwoHopPacked(
        bytes32 ekuboPoolConfig,
        address minipool,
        bool hasMinipool,
        uint256 word0,
        uint256 word1,
        uint256 word2,
        uint256 word3
    ) private returns (uint256 rethBurned, uint256 ethProfit) {
        if (((word0 >> _TWOHOP_W0_RESERVED_SHIFT) | (word3 >> _TWOHOP_W3_RESERVED_SHIFT)) != 0) {
            revert InvalidPackedParams();
        }

        uint256 bribeWei = word1 >> _PACKED_BRIBE_SHIFT;
        // Bounded to `uint64` (`word2 >> 192` leaves top 64 bits only).
        // forge-lint: disable-next-line(unsafe-typecast)
        uint256 cfg = _validateHotPath(uint64(word2 >> _PACKED_BRIBE_SHIFT), bribeWei);

        uint256 minRethOut = (word2 >> _PACKED_SQRT_SHIFT) & _PACKED_UINT96_MASK;
        uint256 maxEthOwed = word2 & _PACKED_UINT96_MASK;
        if (minRethOut == 0 || maxEthOwed == 0) revert ZeroAmount();

        _validateAndPrepareTwoHopPacked(
            ekuboPoolConfig,
            word0,
            word1,
            maxEthOwed,
            // Low 160 bits of `word3` hold `uniV4SqrtPriceLimitX96`.
            // forge-lint: disable-next-line(unsafe-typecast)
            uint160(word3)
        );

        if (hasMinipool) {
            _validateAndDistributeSingleMinipool(minipool, cfg);
        }
        _tstore(_TSLOT_CALLBACK, _CB_TWOHOP_EKUBO);

        // Reserved bits `[224..255]` of `word3` verified zero above, so `word3 >> 160` holds
        // the exact 64-bit `minNetEthAfterBribe`.
        return
            _executePackedEkuboLockAndSettle(
                minRethOut, bribeWei, word3 >> _TWOHOP_W3_MIN_NET_SHIFT
            );
    }

    function _validateAndPrepareTwoHopPacked(
        bytes32 ekuboPoolConfig,
        uint256 word0,
        uint256 word1,
        uint256 maxEthOwed,
        uint160 uniV4SqrtPriceLimitX96
    ) private {
        uint256 rethOut = word1 & _PACKED_UINT96_MASK;
        if (rethOut == 0) revert ZeroAmount();

        // Low 160 bits of `word0` hold `intermediateToken`.
        // forge-lint: disable-next-line(unsafe-typecast)
        address intermediateToken = address(uint160(word0));
        uint256 keyPacked;
        {
            // Bits `[184..207]` of `word0` hold `uniV4TickSpacing`, strictly bounded to `1..32767`.
            // forge-lint: disable-next-line(unsafe-typecast)
            uint24 uniV4TickSpacingRaw = uint24(word0 >> _TWOHOP_W0_TICK_SPACING_SHIFT);
            if (uniV4TickSpacingRaw == 0 || uniV4TickSpacingRaw > _UNIV4_MAX_TICK_SPACING) {
                revert InvalidUniV4PoolKey();
            }
            keyPacked = _validateAndPackTwoHopUniV4Fields(
                intermediateToken,
                // Bits `[160..183]` of `word0` hold `uniV4Fee`.
                // forge-lint: disable-next-line(unsafe-typecast)
                uint24(word0 >> _TWOHOP_W0_FEE_SHIFT),
                // Bounded to `[1, 32767]` above, strictly positive `int24`.
                // forge-lint: disable-next-line(unsafe-typecast)
                int24(uniV4TickSpacingRaw),
                uniV4SqrtPriceLimitX96
            );
        }
        uint256 ekuboMeta = _validateAndPackTwoHopEkuboMeta(
            intermediateToken,
            ekuboPoolConfig,
            // Bits `[96..191]` of `word1` hold `ekuboSqrtRatioLimit`.
            // forge-lint: disable-next-line(unsafe-typecast)
            uint96((word1 >> _PACKED_SQRT_SHIFT) & _PACKED_UINT96_MASK),
            // Reserved bits `[239..255]` of `word0` verified zero above, so `word0 >> 208`
            // fits strictly in 31 bits (`<= _EKUBO_MAX_SKIP_AHEAD`).
            // forge-lint: disable-next-line(unsafe-typecast)
            uint32(word0 >> _TWOHOP_W0_SKIP_SHIFT)
        );

        _storeTwoHopTransientParams(
            ekuboPoolConfig, ekuboMeta, keyPacked, rethOut, intermediateToken, maxEthOwed
        );
    }

    function _storeTwoHopTransientParams(
        bytes32 ekuboPoolConfig,
        uint256 ekuboMeta,
        uint256 keyPacked,
        uint256 rethOut,
        address intermediateToken,
        uint256 maxEthOwed
    ) private {
        _tstore(_TSLOT_EKUBO_CONFIG, uint256(ekuboPoolConfig));
        _tstore(_TSLOT_EKUBO_SWAP, ekuboMeta);
        _tstore(_TSLOT_UNIV4_KEY, keyPacked);
        _tstore(_TSLOT_UNIV4_AMOUNT, rethOut);
        _tstore(_TSLOT_TWOHOP_TOKEN, uint256(uint160(intermediateToken)));
        _tstore(_TSLOT_TWOHOP_MAX_ETH, maxEthOwed);
    }

    function _armTwoHopTransient(
        bytes32 ekuboPoolConfig,
        uint256 ekuboMeta,
        uint256 keyPacked,
        uint256 rethOut,
        address intermediateToken,
        uint256 maxEthOwed
    ) private {
        _storeTwoHopTransientParams(
            ekuboPoolConfig, ekuboMeta, keyPacked, rethOut, intermediateToken, maxEthOwed
        );
        _tstore(_TSLOT_CALLBACK, _CB_TWOHOP_EKUBO);
    }

    function _executePackedEkuboLockAndSettle(
        uint256 minRethOut,
        uint256 bribeWei,
        uint256 minNetEthAfterBribe
    ) private returns (uint256 rethBurned, uint256 ethProfit) {
        uint256 ethBefore;
        uint256 ethAfter;
        uint256 cbRemaining;
        uint256 resPacked;
        address ekuboCore = EKUBO_CORE;
        // Invoke `IEkuboCore.lock()` (`0xf83d08ba`) from scratch space (`0x1c..0x1f`) with zero
        // memory expansion, then read callback state and packed result. `nonReentrant` and
        // single-use `_TSLOT_CALLBACK` guard execution; `selfbalance()` delta measures
        // authoritative net ETH gain.
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            ethBefore := selfbalance()
            mstore(0x00, _SEL_EKUBO_LOCK)
            if iszero(call(gas(), ekuboCore, 0x00, 0x1c, 0x04, 0x00, 0x00)) {
                let rdsize := returndatasize()
                returndatacopy(0x00, 0x00, rdsize)
                revert(0x00, rdsize)
            }
            ethAfter := selfbalance()
            cbRemaining := tload(_TSLOT_CALLBACK)
            resPacked := tload(_TSLOT_RES_PACKED)
        }

        if (cbRemaining != _CB_NONE) revert CallbackNotInvoked();

        rethBurned = resPacked & type(uint128).max;
        if (rethBurned < minRethOut) revert InsufficientRethOut(rethBurned, minRethOut);

        ethProfit = _checkProfitAndPayBribe(ethBefore, ethAfter, bribeWei, minNetEthAfterBribe);
    }

    function _runEkuboLockAndFinalize(
        uint256 minRethOut,
        uint256 bribeWei,
        uint256 minNetEthAfterBribe
    )
        private
        returns (uint256 rethBurned, uint256 ethOwed, uint256 ethRedeemed, uint256 netEthProfit)
    {
        return _runLockAndFinalize(false, minRethOut, bribeWei, minNetEthAfterBribe);
    }

    function _runUniV4UnlockAndFinalize(
        uint256 minRethOut,
        uint256 bribeWei,
        uint256 minNetEthAfterBribe
    )
        private
        returns (uint256 rethBurned, uint256 ethOwed, uint256 ethRedeemed, uint256 netEthProfit)
    {
        return _runLockAndFinalize(true, minRethOut, bribeWei, minNetEthAfterBribe);
    }

    function _runLockAndFinalize(
        bool useUniV4,
        uint256 minRethOut,
        uint256 bribeWei,
        uint256 minNetEthAfterBribe
    )
        private
        returns (uint256 rethBurned, uint256 ethOwed, uint256 ethRedeemed, uint256 netEthProfit)
    {
        // `nonReentrant` guards execution; balance delta measures authoritative net ETH gain.
        // forge-lint: disable-start(reentrancy-balance)
        // slither-disable-start reentrancy-balance
        uint256 ethBefore = address(this).balance;
        if (useUniV4) {
            _unlockUniV4();
        } else {
            IEkuboCore(EKUBO_CORE).lock();
        }
        uint256 ethAfter = address(this).balance;
        // slither-disable-end reentrancy-balance
        // forge-lint: disable-end(reentrancy-balance)

        return _finalizeSettlement(ethBefore, ethAfter, minRethOut, bribeWei, minNetEthAfterBribe);
    }

    function _unlockUniV4() private {
        // `nonReentrant` and single-use `_TSLOT_CALLBACK` guard execution.
        // forge-lint: disable-next-line(reentrancy-balance)
        bytes memory unlockResult = UNIV4_POOL_MANAGER.unlock("");
        if (unlockResult.length != 0) revert UnexpectedCallbackData();
    }

    /// @notice Ekubo Core lock callback (canonical selector `0x00000000`).
    /// @dev Authenticated strictly by `msg.sender == EKUBO_CORE` and single-use transient flag
    ///      `_TSLOT_CALLBACK` (`_CB_EKUBO`, `_CB_SPLIT_EKUBO`, `_CB_TRI_EKUBO`, or
    ///      `_CB_TWOHOP_EKUBO`), cleared prior to any external call.
    // Canonical Ekubo Core callback name whose 4-byte selector hashes to `0x00000000`.
    // forge-lint: disable-next-line(mixed-case-function)
    // slither-disable-next-line naming-convention
    function locked_6416899205(uint256) external {
        if (msg.sender != EKUBO_CORE) revert UnauthorizedCallbackCaller(msg.sender);
        uint256 cb = _tload(_TSLOT_CALLBACK);
        if (
            cb != _CB_EKUBO && cb != _CB_SPLIT_EKUBO && cb != _CB_TRI_EKUBO
                && cb != _CB_TWOHOP_EKUBO && cb != _CB_CURVE_EKUBO
        ) {
            revert UnexpectedCallback();
        }
        _tstore(_TSLOT_CALLBACK, _CB_NONE);

        if (cb == _CB_TWOHOP_EKUBO) {
            _handleTwoHopEkuboLock();
            return;
        }
        if (cb == _CB_CURVE_EKUBO) {
            _handleCurveTwoHopEkuboLock();
            return;
        }

        // Transient parameter slots are unconditionally overwritten before `_CB_EKUBO` /
        // `_CB_SPLIT_EKUBO` / `_CB_TRI_EKUBO` is armed and auto-cleared by EIP-1153 at tx end.
        bytes32 poolConfig = bytes32(_tload(_TSLOT_EKUBO_CONFIG));
        uint256 swapPacked = _tload(_TSLOT_EKUBO_SWAP);

        (int128 delta0, int128 delta1) = _ekuboSwap(address(RETH_TOKEN), poolConfig, swapPacked);
        if (delta0 <= 0 || delta1 >= 0) revert UnexpectedSwapDeltas(delta0, delta1);

        // `delta0 > 0` fits in [1, 2^127-1]; `delta1 < 0` gives `-int256(delta1)` in [1, 2^127].
        uint128 ethOwed;
        uint128 rethOut;
        unchecked {
            // forge-lint: disable-start(unsafe-typecast)
            ethOwed = uint128(uint256(int256(delta0)));
            rethOut = uint128(uint256(-int256(delta1)));
            // forge-lint: disable-end(unsafe-typecast)
        }

        _ekuboWithdrawTo(address(RETH_TOKEN), address(this), rethOut);

        if (cb == _CB_EKUBO) {
            uint256 ethRedeemed = _burnRethForEth(rethOut, ethOwed);
            _payEkubo(ethOwed);

            _tstore(_TSLOT_RES_PACKED, uint256(rethOut) | (uint256(ethOwed) << 128));
            _tstore(_TSLOT_RES_REDEEMED, ethRedeemed);
            return;
        }

        // Nested split stage 2: hand Ekubo leg amounts to UniV4 `unlockCallback`, execute the
        // nested UniV4 (+ UniV3) leg(s) + combined single `rETH.burn`, verify callback execution,
        // then pay Ekubo native ETH debt. `cb + 1` advances `_CB_SPLIT_EKUBO -> _CB_SPLIT_UNIV4`
        // or `_CB_TRI_EKUBO -> _CB_TRI_UNIV4`.
        _tstore(_TSLOT_SPLIT_EKUBO_LEG, uint256(rethOut) | (uint256(ethOwed) << 128));
        uint256 nextCb;
        unchecked {
            nextCb = cb + 1;
        }
        _tstore(_TSLOT_CALLBACK, nextCb);

        _unlockUniV4();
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
        uint256 cfg = _validateHotPath(params.deadline, params.bribeWei);

        uint256 keyPacked = _validateAndPackUniV4Key(
            params.poolKey, params.amountSpecified, params.sqrtPriceLimitX96
        );

        _validateAndDistributeMinipools(params.minipools, cfg);

        _tstore(_TSLOT_UNIV4_KEY, keyPacked);
        // Signed two's complement bit-pattern preserved identically across transient storage.
        // forge-lint: disable-next-line(unsafe-typecast)
        _tstore(_TSLOT_UNIV4_AMOUNT, uint256(params.amountSpecified));
        _tstore(_TSLOT_CALLBACK, _CB_UNIV4);

        return _runUniV4UnlockAndFinalize(
            params.minRethOut, params.bribeWei, params.minNetEthAfterBribe
        );
    }

    /// @notice Canonical Uniswap v4 `PoolManager` unlock callback (`0x91dd7346`).
    /// @dev Authenticated strictly by `msg.sender == address(UNIV4_POOL_MANAGER)`, empty callback
    ///      data, and single-use transient flag `_TSLOT_CALLBACK` (`_CB_UNIV4`, `_CB_SPLIT_UNIV4`,
    ///      `_CB_TRI_UNIV4`, `_CB_V4V3_UNIV4`, or `_CB_TWOHOP_UNIV4`).
    function unlockCallback(bytes calldata data) external override returns (bytes memory) {
        if (msg.sender != address(UNIV4_POOL_MANAGER)) {
            revert UnauthorizedCallbackCaller(msg.sender);
        }
        uint256 cb = _tload(_TSLOT_CALLBACK);
        if (
            cb != _CB_UNIV4 && cb != _CB_SPLIT_UNIV4 && cb != _CB_TRI_UNIV4 && cb != _CB_V4V3_UNIV4
                && cb != _CB_TWOHOP_UNIV4
        ) {
            revert UnexpectedCallback();
        }
        if (data.length != 0) revert UnexpectedCallbackData();
        _tstore(_TSLOT_CALLBACK, _CB_NONE);

        if (cb == _CB_TWOHOP_UNIV4) {
            _handleTwoHopUniV4Unlock();
            return "";
        }

        (uint128 uniV4EthOwed, uint128 uniV4RethOut) = _uniV4SwapAndTake();

        if (cb == _CB_TRI_UNIV4 || cb == _CB_V4V3_UNIV4) {
            // Nested UniV4 -> UniV3 stage: hand UniV4 leg amounts to `uniswapV3SwapCallback`,
            // which performs the single combined `rETH.burn` and pays the UniV3 WETH debt.
            // `cb + 1` advances `_CB_TRI_UNIV4 -> _CB_TRI_UNIV3` or
            // `_CB_V4V3_UNIV4 -> _CB_V4V3_UNIV3`.
            _tstore(_TSLOT_TRI_UNIV4_LEG, uint256(uniV4RethOut) | (uint256(uniV4EthOwed) << 128));
            uint256 nextCb;
            unchecked {
                nextCb = cb + 1;
            }
            _executeUniV3Leg(nextCb);
        } else {
            uint128 totalRethOut = uniV4RethOut;
            uint128 totalEthOwed = uniV4EthOwed;
            if (cb == _CB_SPLIT_UNIV4) {
                uint256 ekuboLeg = _tload(_TSLOT_SPLIT_EKUBO_LEG);
                // Mathematically bounded by `2^127 + (2^127 - 1) == type(uint128).max`.
                unchecked {
                    // forge-lint: disable-start(unsafe-typecast)
                    totalRethOut += uint128(ekuboLeg);
                    totalEthOwed += uint128(ekuboLeg >> 128);
                    // forge-lint: disable-end(unsafe-typecast)
                }
            }

            uint256 ethRedeemed = _burnRethForEth(totalRethOut, totalEthOwed);
            _tstore(_TSLOT_RES_PACKED, uint256(totalRethOut) | (uint256(totalEthOwed) << 128));
            _tstore(_TSLOT_RES_REDEEMED, ethRedeemed);
        }

        _settleUniV4(uniV4EthOwed);
        return "";
    }

    /// @notice Canonical Uniswap v3 pool swap callback (`0xfa461e33`) for tri-venue and
    ///         UniV4+UniV3 splits.
    /// @dev Authenticated strictly by single-use transient flag (`_CB_TRI_UNIV3` or
    ///      `_CB_V4V3_UNIV3`), `msg.sender ==` the allowlisted pool armed for this execution,
    ///      and empty callback data. Performs the ONE combined `rETH.burn` and repays ONLY the
    ///      UniV3 WETH debt; UniV4 (and Ekubo for tri-split) native ETH debts settle as the
    ///      callback stack unwinds.
    function uniswapV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data)
        external
        override
    {
        uint256 cb = _tload(_TSLOT_CALLBACK);
        if (cb != _CB_TRI_UNIV3 && cb != _CB_V4V3_UNIV3) revert UnexpectedCallback();
        // Low 160 bits hold the validated allowlisted pool address packed in `_validateAndArmUniV3Leg`.
        // forge-lint: disable-next-line(unsafe-typecast)
        if (msg.sender != address(uint160(_tload(_TSLOT_UNIV3_POOL)))) {
            revert UnauthorizedCallbackCaller(msg.sender);
        }
        if (data.length != 0) revert UnexpectedCallbackData();
        _tstore(_TSLOT_CALLBACK, _CB_NONE);

        // Transient parameter slots are unconditionally overwritten before `_CB_TRI_EKUBO` /
        // `_CB_V4V3_UNIV4` is armed and auto-cleared by EIP-1153 at transaction end.
        uint256 amounts = _tload(_TSLOT_UNIV3_AMOUNTS);
        // Low 128 bits: exact `uniV3RethOut`; high 128 bits: `maxUniV3WethIn` (both validated).
        // forge-lint: disable-next-line(unsafe-typecast)
        uint128 uniV3RethOut = uint128(amounts);
        uint256 maxWethIn = amounts >> 128;
        int256 expectedDelta0;
        unchecked {
            expectedDelta0 = -int256(uint256(uniV3RethOut));
        }
        if (amount0Delta != expectedDelta0 || amount1Delta <= 0) {
            revert UnexpectedUniV3Deltas(amount0Delta, amount1Delta);
        }
        // `amount1Delta > 0` checked above.
        // forge-lint: disable-next-line(unsafe-typecast)
        uint256 uniV3WethOwed = uint256(amount1Delta);
        if (uniV3WethOwed > maxWethIn) revert UniV3WethExceedsMax(uniV3WethOwed, maxWethIn);

        uint256 uniV4Leg = _tload(_TSLOT_TRI_UNIV4_LEG);
        // Checked `uint128` additions revert on overflow, guaranteeing clean result packing.
        // `uniV3WethOwed <= maxWethIn <= type(uint128).max` validated above.
        // forge-lint: disable-start(unsafe-typecast)
        uint128 totalRethOut = uint128(uniV4Leg) + uniV3RethOut;
        uint128 totalEthOwed = uint128(uniV4Leg >> 128) + uint128(uniV3WethOwed);
        if (cb == _CB_TRI_UNIV3) {
            uint256 ekuboLeg = _tload(_TSLOT_SPLIT_EKUBO_LEG);
            totalRethOut += uint128(ekuboLeg);
            totalEthOwed += uint128(ekuboLeg >> 128);
        }
        // forge-lint: disable-end(unsafe-typecast)

        uint256 ethRedeemed = _burnRethForEth(totalRethOut, totalEthOwed);

        // Wrap and repay ONLY the UniV3 WETH debt to the authenticated allowlisted pool. WETH
        // token is cached in the low 160 bits of `_TSLOT_UNIV3_LIMIT` from `approvedUniV3Pools`
        // during `_validateAndArmUniV3Leg`, avoiding a duplicate mapping hash + SLOAD.
        // forge-lint: disable-next-line(unsafe-typecast)
        IWETH9 weth = IWETH9(address(uint160(_tload(_TSLOT_UNIV3_LIMIT))));
        // Destination is the owner-allowlisted WETH9 bound to the authenticated pool's `token1`.
        // forge-lint: disable-start(arbitrary-send-eth)
        // slither-disable-next-line arbitrary-send-eth
        weth.deposit{ value: uniV3WethOwed }();
        // forge-lint: disable-end(arbitrary-send-eth)
        if (!weth.transfer(msg.sender, uniV3WethOwed)) revert WethTransferFailed();

        _tstore(_TSLOT_RES_PACKED, uint256(totalRethOut) | (uint256(totalEthOwed) << 128));
        _tstore(_TSLOT_RES_REDEEMED, ethRedeemed);
    }

    function _handleTwoHopEkuboLock() private {
        _tstore(_TSLOT_CALLBACK, _CB_TWOHOP_UNIV4);
        _unlockUniV4();
        if (_tload(_TSLOT_CALLBACK) != _CB_NONE) revert CallbackNotInvoked();

        uint256 resPacked = _tload(_TSLOT_RES_PACKED);
        // Low 128 bits hold `rethOutActual`, high 128 bits hold `ethOwed` (packed inside
        // `_handleTwoHopUniV4Unlock`).
        // forge-lint: disable-start(unsafe-typecast)
        uint128 rethOutActual = uint128(resPacked);
        uint128 ethOwed = uint128(resPacked >> 128);
        // forge-lint: disable-end(unsafe-typecast)

        uint256 ethRedeemed = _burnRethForEth(rethOutActual, ethOwed);
        _payEkubo(ethOwed);
        _tstore(_TSLOT_RES_REDEEMED, ethRedeemed);
    }

    function _executeCurveTwoHopPacked() private returns (uint256 rethBurned, uint256 ethProfit) {
        uint256 coinbaseBribeWei;
        uint64 deadline;
        uint64 minProfitWei;
        // Memory-safe big-endian extraction of `[122..146)` (`coinbaseBribeWei`, `deadline`,
        // `minProfitWei`); `msg.data.length == 146` was verified by `fallback()`.
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            let w4 := calldataload(122)
            coinbaseBribeWei := shr(192, w4)
            deadline := and(shr(128, w4), 0xffffffffffffffff)
            minProfitWei := and(shr(64, w4), 0xffffffffffffffff)
        }
        // Packed Curve two-hop has zero minipools; `_hotConfig` return value is not needed here.
        // slither-disable-next-line unused-return
        _validateHotPath(deadline, coinbaseBribeWei);

        uint256 minRethOutWei = _decodeValidateAndArmCurveTwoHop();
        return _executePackedEkuboLockAndSettle(minRethOutWei, coinbaseBribeWei, minProfitWei);
    }

    function _decodeValidateAndArmCurveTwoHop() private returns (uint256 minRethOutWei) {
        bytes32 ekuboPoolConfig;
        address curvePool;
        uint256 indices;
        uint256 ethFlashInWei;
        uint256 minWstethOutWei;
        uint256 rethBurnWei;
        // Memory-safe big-endian extraction of fixed-width 146B wire `[4..122)`.
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            ekuboPoolConfig := calldataload(4)
            let w1 := calldataload(36)
            curvePool := shr(96, w1)
            indices := and(shr(80, w1), 0xffff)
            let w2 := calldataload(58)
            ethFlashInWei := shr(128, w2)
            minWstethOutWei := and(w2, 0xffffffffffffffffffffffffffffffff)
            let w3 := calldataload(90)
            minRethOutWei := shr(128, w3)
            rethBurnWei := and(w3, 0xffffffffffffffffffffffffffffffff)
        }

        if (indices != 1 || ethFlashInWei > _MAX_INT128_U128 || rethBurnWei < minRethOutWei) {
            revert InvalidPackedParams();
        }
        if (ethFlashInWei == 0 || minWstethOutWei == 0 || minRethOutWei == 0) {
            revert ZeroAmount();
        }

        address intermediateToken = approvedCurvePools[curvePool];
        if (intermediateToken == address(0)) revert UnapprovedCurvePool(curvePool);

        _validateEkuboPoolConfig(ekuboPoolConfig);
        bytes32 ekuboPoolId = _ekuboTwoHopPoolId(intermediateToken, ekuboPoolConfig);
        if (!approvedEkuboTwoHopPools[ekuboPoolId]) revert UnapprovedEkuboTwoHopPool(ekuboPoolId);

        // Pack all 6 Curve transient slots sequentially from `_TSLOT_CURVE_BASE` and arm callback.
        // Exact-input `ETH (token0) -> intermediateToken (token1)`:
        // `sqrtRatioLimit = _EKUBO_MIN_SQRT_RATIO`, `swapAmount = +int128(ethFlashInWei)`,
        // `isToken1 = 0`, `skipAhead = 0`.
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            let b := _TSLOT_CURVE_BASE
            tstore(b, ekuboPoolConfig)
            tstore(add(b, 1), or(shl(160, _EKUBO_MIN_SQRT_RATIO), shl(32, ethFlashInWei)))
            tstore(add(b, 2), and(intermediateToken, 0xffffffffffffffffffffffffffffffffffffffff))
            tstore(add(b, 3), and(curvePool, 0xffffffffffffffffffffffffffffffffffffffff))
            tstore(add(b, 4), or(minWstethOutWei, shl(128, minRethOutWei)))
            tstore(add(b, 5), rethBurnWei)
            tstore(_TSLOT_CALLBACK, _CB_CURVE_EKUBO)
        }
    }

    function _handleCurveTwoHopEkuboLock() private {
        bytes32 ekuboPoolConfig;
        uint256 swapPacked;
        address intermediateToken;
        address curvePool;
        uint256 mins;
        uint256 rethBurnWei;
        // Read all 6 contiguous Curve transient slots from `_TSLOT_CURVE_BASE`.
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            let b := _TSLOT_CURVE_BASE
            ekuboPoolConfig := tload(b)
            swapPacked := tload(add(b, 1))
            intermediateToken := tload(add(b, 2))
            curvePool := tload(add(b, 3))
            mins := tload(add(b, 4))
            rethBurnWei := tload(add(b, 5))
        }

        (int128 delta0, int128 delta1) = _ekuboSwap(intermediateToken, ekuboPoolConfig, swapPacked);
        if (delta0 <= 0 || delta1 >= 0) revert UnexpectedSwapDeltas(delta0, delta1);

        uint128 ethOwed;
        uint128 wstethOut;
        unchecked {
            // `delta0 > 0` in `[1, 2^127-1]`; `delta1 < 0` => `-int256(delta1)` in `[1, 2^127]`.
            // forge-lint: disable-start(unsafe-typecast)
            ethOwed = uint128(uint256(int256(delta0)));
            wstethOut = uint128(uint256(-int256(delta1)));
            // forge-lint: disable-end(unsafe-typecast)
        }
        // Bits `[159..32]` of `swapPacked` hold validated `ethFlashInWei` (`<= _MAX_INT128_U128`).
        // forge-lint: disable-next-line(unsafe-typecast)
        uint128 ethFlashInWei = uint128(swapPacked >> 32);
        if (ethOwed > ethFlashInWei) revert TwoHopEthOwedExceedsMax(ethOwed, ethFlashInWei);

        // Low 128 bits: `minWstethOutWei`; high 128 bits: `minRethOutWei`.
        // forge-lint: disable-start(unsafe-typecast)
        uint128 minWstethOutWei = uint128(mins);
        uint128 minRethOutWei = uint128(mins >> 128);
        // forge-lint: disable-end(unsafe-typecast)
        if (wstethOut < minWstethOutWei) {
            revert InsufficientIntermediateOut(wstethOut, minWstethOutWei);
        }

        _ekuboWithdrawTo(intermediateToken, address(this), wstethOut);

        uint256 burnAmount = _curveSwapAndComputeBurnAmount(
            intermediateToken, curvePool, wstethOut, minRethOutWei, rethBurnWei
        );
        uint256 ethRedeemed = _burnRethForEth(burnAmount, ethOwed);
        _payEkubo(ethOwed);

        _tstore(_TSLOT_RES_PACKED, burnAmount | (uint256(ethOwed) << 128));
        _tstore(_TSLOT_RES_REDEEMED, ethRedeemed);
    }

    function _curveSwapAndComputeBurnAmount(
        address intermediateToken,
        address curvePool,
        uint128 wstethOut,
        uint128 minRethOutWei,
        uint256 rethBurnWei
    ) private returns (uint256 burnAmount) {
        uint256 rethBefore = _rethBalance();

        _forceApprove(intermediateToken, curvePool, wstethOut);
        _curveExchange(curvePool, wstethOut, minRethOutWei);
        _forceApprove(intermediateToken, curvePool, 0);

        uint256 rethAfter = _rethBalance();
        uint256 rethReceived;
        unchecked {
            rethReceived = rethAfter > rethBefore ? rethAfter - rethBefore : 0;
        }
        if (rethReceived < minRethOutWei) revert InsufficientRethOut(rethReceived, minRethOutWei);

        burnAmount = rethReceived <= rethBurnWei ? rethReceived : rethBurnWei;
        if (burnAmount < minRethOutWei) revert InsufficientRethOut(burnAmount, minRethOutWei);
    }

    function _verifyPoolTokens(
        address target,
        uint256 sel0,
        uint256 sel1,
        address expected0,
        address expected1,
        bool passIndex
    ) private view returns (bool matched) {
        // Memory-safe scratch-space (`0x00..0x3f`) 2-step staticcall verifying both pool tokens
        // (`token0()`/`token1()` for UniV3 or `coins(0)`/`coins(1)` for Curve CryptoSwap).
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            let len := 0x04
            if passIndex { len := 0x24 }
            matched := 1
            for { let i := 0 } lt(i, 2) { i := add(i, 1) } {
                let sel := sel0
                let want := expected0
                if i {
                    sel := sel1
                    want := expected1
                }
                mstore(0x00, sel)
                mstore(0x20, i)
                let ok := staticcall(gas(), target, 0x1c, len, 0x00, 0x20)
                let word := mload(0x00)
                if or(
                    iszero(ok),
                    or(
                        lt(returndatasize(), 0x20),
                        iszero(eq(word, and(want, 0xffffffffffffffffffffffffffffffffffffffff)))
                    )
                ) {
                    matched := 0
                    break
                }
            }
        }
    }

    function _setHotConfigBit(uint256 bit, bool enabled) private {
        uint256 cfg = _hotConfig;
        if (((cfg & bit) != 0) == enabled) revert NoStateChange();
        _hotConfig = enabled ? (cfg | bit) : (cfg & ~bit);
    }

    function _uniV4TwoHopPoolId(address intermediateToken, uint24 fee, int24 tickSpacing)
        private
        view
        returns (bytes32 poolId)
    {
        address rethToken = address(RETH_TOKEN);
        // Memory-safe `keccak256(abi.encode(intermediateToken, RETH_TOKEN, fee, tickSpacing, 0))`.
        // `tickSpacing > 0` validated by callers; zero-extension equals sign-extension for int24 > 0.
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            let fmp := mload(0x40)
            mstore(fmp, and(intermediateToken, 0xffffffffffffffffffffffffffffffffffffffff))
            mstore(add(fmp, 0x20), and(rethToken, 0xffffffffffffffffffffffffffffffffffffffff))
            mstore(add(fmp, 0x40), and(fee, 0xffffff))
            mstore(add(fmp, 0x60), signextend(2, tickSpacing))
            mstore(add(fmp, 0x80), 0)
            poolId := keccak256(fmp, 0xa0)
        }
    }

    function _ekuboTwoHopPoolId(address intermediateToken, bytes32 poolConfig)
        private
        pure
        returns (bytes32 poolId)
    {
        // Memory-safe `keccak256(abi.encode(address(0), intermediateToken, poolConfig))`.
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            let fmp := mload(0x40)
            mstore(fmp, 0)
            mstore(
                add(fmp, 0x20),
                and(intermediateToken, 0xffffffffffffffffffffffffffffffffffffffff)
            )
            mstore(add(fmp, 0x40), poolConfig)
            poolId := keccak256(fmp, 0x60)
        }
    }

    function _rethBalance() private view returns (uint256 bal) {
        address rethToken = address(RETH_TOKEN);
        // Memory-safe scratch-space (`0x00..0x3f`) `balanceOf(address(this))` on immutable `RETH_TOKEN`.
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
            bal := mload(0x00)
        }
    }

    function _tryApprove(address token, address spender, uint256 amount) private returns (bool ok) {
        // Memory-safe `IERC20.approve(spender, amount)` matching OZ `SafeERC20._callOptionalReturnBool`.
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            let fmp := mload(0x40)
            mstore(fmp, shl(224, _SEL_APPROVE))
            mstore(add(fmp, 0x04), and(spender, 0xffffffffffffffffffffffffffffffffffffffff))
            mstore(add(fmp, 0x24), amount)
            let success := call(gas(), token, 0x00, fmp, 0x44, 0x00, 0x20)
            let rdsize := returndatasize()
            ok := and(
                success,
                or(
                    and(iszero(rdsize), gt(extcodesize(token), 0)),
                    and(iszero(lt(rdsize, 0x20)), eq(mload(0x00), 1))
                )
            )
        }
    }

    function _forceApprove(address token, address spender, uint256 amount) private {
        if (!_tryApprove(token, spender, amount)) {
            if (
                amount == 0 || !_tryApprove(token, spender, 0)
                    || !_tryApprove(token, spender, amount)
            ) {
                revert SafeERC20.SafeERC20FailedOperation(token);
            }
        }
    }

    function _curveExchange(address curvePool, uint128 wstethOut, uint128 minRethOutWei) private {
        // Memory-safe `ICurveCryptoSwap.exchange(0, 1, wstethOut, minRethOutWei)` (`0x5b41b908`)
        // against owner-allowlisted `curvePool`; return value is intentionally ignored in favor of
        // authoritative `RETH_TOKEN.balanceOf` delta accounting.
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            if iszero(extcodesize(curvePool)) { revert(0x00, 0x00) }
            let fmp := mload(0x40)
            mstore(fmp, shl(224, _SEL_CURVE_EXCHANGE))
            mstore(add(fmp, 0x04), 0)
            mstore(add(fmp, 0x24), 1)
            mstore(add(fmp, 0x44), wstethOut)
            mstore(add(fmp, 0x64), minRethOutWei)
            if iszero(call(gas(), curvePool, 0x00, fmp, 0x84, 0x00, 0x00)) {
                let rdsize := returndatasize()
                returndatacopy(0x00, 0x00, rdsize)
                revert(0x00, rdsize)
            }
        }
    }

    function _handleTwoHopUniV4Unlock() private {
        // Transient parameter slots are unconditionally overwritten before `_CB_TWOHOP_EKUBO` is
        // armed and auto-cleared by EIP-1153 at tx end.
        // Low 160 bits hold the validated allowlisted intermediate token (`wstETH`).
        // forge-lint: disable-next-line(unsafe-typecast)
        address intermediateToken = address(uint160(_tload(_TSLOT_TWOHOP_TOKEN)));
        (uint128 wstethRequired, uint128 rethOutActual) = _twoHopUniV4Swap(intermediateToken);

        // Checkpoint UniV4 `PoolManager` reserves of `intermediateToken` BEFORE Ekubo executes
        // the direct ERC-20 transfer (`EKUBO_CORE -> UNIV4_POOL_MANAGER`).
        UNIV4_POOL_MANAGER.sync(Currency.wrap(intermediateToken));

        uint128 ethOwed = _twoHopEkuboSwapExactOut(intermediateToken, wstethRequired);

        // ONE direct transfer `EKUBO_CORE -> UNIV4_POOL_MANAGER` (zero approvals, zero holding).
        _ekuboWithdrawTo(intermediateToken, address(UNIV4_POOL_MANAGER), wstethRequired);

        uint256 settled = UNIV4_POOL_MANAGER.settle();
        if (settled != wstethRequired) {
            revert UnexpectedSettlementAmount(settled, wstethRequired);
        }

        _takeUniV4Reth(rethOutActual);

        _tstore(_TSLOT_RES_PACKED, uint256(rethOutActual) | (uint256(ethOwed) << 128));
        _tstore(_TSLOT_TWOHOP_WSTETH, uint256(wstethRequired));
    }

    function _takeUniV4Reth(uint128 rethAmount) private {
        UNIV4_POOL_MANAGER.take(Currency.wrap(address(RETH_TOKEN)), address(this), rethAmount);
    }

    function _execUniV4Swap(address currency0)
        private
        returns (int128 amount0, int128 amount1, int256 amountSpecified)
    {
        uint256 keyPacked = _tload(_TSLOT_UNIV4_KEY);
        // Restore signed two's complement `int256` from transient storage.
        // forge-lint: disable-next-line(unsafe-typecast)
        amountSpecified = int256(_tload(_TSLOT_UNIV4_AMOUNT));

        PoolKey memory key = PoolKey({
            currency0: Currency.wrap(currency0),
            currency1: Currency.wrap(address(RETH_TOKEN)),
            // Bounded bit-slices packed in `_packUniV4KeyParams`.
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
                // Bounded 160-bit slice packed in `_packUniV4KeyParams`.
                // forge-lint: disable-next-line(unsafe-typecast)
                sqrtPriceLimitX96: uint160(keyPacked >> 48)
            }),
            ""
        );
        amount0 = delta.amount0();
        amount1 = delta.amount1();
    }

    function _twoHopUniV4Swap(address intermediateToken)
        private
        returns (uint128 wstethRequired, uint128 rethOutActual)
    {
        (int128 amount0, int128 amount1, int256 amountSpecified) = _execUniV4Swap(intermediateToken);
        if (
            amount0 >= 0 || amount0 == type(int128).min || amount1 <= 0
                || int256(amount1) > amountSpecified
        ) {
            revert UnexpectedSwapDeltas(amount0, amount1);
        }

        // `amount0` in `[-(2^127-1), -1]` => `wstethRequired` in `[1, 2^127-1]`;
        // `amount1` in `[1, amountSpecified]` => `rethOutActual` in `[1, 2^127-1]`.
        unchecked {
            // forge-lint: disable-start(unsafe-typecast)
            wstethRequired = uint128(uint256(-int256(amount0)));
            rethOutActual = uint128(uint256(int256(amount1)));
            // forge-lint: disable-end(unsafe-typecast)
        }
    }

    function _twoHopEkuboSwapExactOut(address intermediateToken, uint128 wstethRequired)
        private
        returns (uint128 ethOwed)
    {
        bytes32 ekuboPoolConfig = bytes32(_tload(_TSLOT_EKUBO_CONFIG));
        uint256 ekuboMeta = _tload(_TSLOT_EKUBO_SWAP);
        int128 ekuboExactOut;
        unchecked {
            // `1 <= wstethRequired <= type(int128).max` verified in `_twoHopUniV4Swap`.
            // forge-lint: disable-next-line(unsafe-typecast)
            ekuboExactOut = -int128(wstethRequired);
        }
        // Preserves exact 16-byte two's complement bit-pattern of negative `ekuboExactOut`;
        // `ekuboMeta` already carries `sqrtRatioLimit`, `isToken1 = 1` (bit 31), and `skipAhead`.
        // forge-lint: disable-next-line(unsafe-typecast)
        uint256 swapPacked = ekuboMeta | (uint256(uint128(ekuboExactOut)) << 32);

        (int128 ekuboDelta0, int128 ekuboDelta1) =
            _ekuboSwap(intermediateToken, ekuboPoolConfig, swapPacked);
        if (ekuboDelta0 <= 0 || ekuboDelta1 >= 0) {
            revert UnexpectedSwapDeltas(ekuboDelta0, ekuboDelta1);
        }

        uint128 ekuboWstethOut;
        unchecked {
            // forge-lint: disable-start(unsafe-typecast)
            ethOwed = uint128(uint256(int256(ekuboDelta0)));
            ekuboWstethOut = uint128(uint256(-int256(ekuboDelta1)));
            // forge-lint: disable-end(unsafe-typecast)
        }
        // Exact 0-wei intermediate conservation: Ekubo output MUST match UniV4 input exactly.
        if (ekuboWstethOut != wstethRequired) {
            revert IntermediateTokenAmountMismatch(ekuboWstethOut, wstethRequired);
        }
        uint256 maxEthOwed = _tload(_TSLOT_TWOHOP_MAX_ETH);
        if (ethOwed > maxEthOwed) revert TwoHopEthOwedExceedsMax(ethOwed, maxEthOwed);
    }

    function _uniV4SwapAndTake() private returns (uint128 uniV4EthOwed, uint128 uniV4RethOut) {
        (int128 amount0, int128 amount1,) = _execUniV4Swap(address(0));
        if (amount0 >= 0 || amount1 <= 0) revert UnexpectedSwapDeltas(amount0, amount1);

        // `amount0 < 0` gives `-int256(amount0)` in [1, 2^127]; `amount1 > 0` in [1, 2^127-1].
        unchecked {
            // forge-lint: disable-start(unsafe-typecast)
            uniV4EthOwed = uint128(uint256(-int256(amount0)));
            uniV4RethOut = uint128(uint256(int256(amount1)));
            // forge-lint: disable-end(unsafe-typecast)
        }

        _takeUniV4Reth(uniV4RethOut);
    }

    function _executeUniV3Leg(uint256 callbackStage) private {
        // Low 160 bits of `_TSLOT_UNIV3_POOL` hold `pool`; high 96 bits hold upper 96 bits of
        // `sqrtPriceLimitX96`. High 64 bits of `_TSLOT_UNIV3_LIMIT` hold lower 64 bits of limit.
        uint256 poolWord = _tload(_TSLOT_UNIV3_POOL);
        uint256 wethWord = _tload(_TSLOT_UNIV3_LIMIT);
        // forge-lint: disable-start(unsafe-typecast)
        address pool = address(uint160(poolWord));
        uint160 sqrtPriceLimitX96 = uint160(((poolWord >> 160) << 64) | (wethWord >> 160));
        // forge-lint: disable-end(unsafe-typecast)
        uint256 amounts = _tload(_TSLOT_UNIV3_AMOUNTS);
        // Low 128 bits hold validated exact `uniV3RethOut` (<= 2^128 - 1 << int256.max).
        int256 exactOut;
        unchecked {
            // forge-lint: disable-next-line(unsafe-typecast)
            exactOut = -int256(uint256(uint128(amounts)));
        }

        _tstore(_TSLOT_CALLBACK, callbackStage);
        // Exact-output WETH(token1) -> rETH(token0) flash swap on the allowlisted pool.
        (int256 amount0, int256 amount1) =
            IUniswapV3Pool(pool).swap(address(this), false, exactOut, sqrtPriceLimitX96, "");
        if (_tload(_TSLOT_CALLBACK) != _CB_NONE) revert CallbackNotInvoked();
        // Cross-check pool return values against the strictly validated callback deltas.
        // Transient parameter slots are unconditionally overwritten before re-arming and
        // auto-cleared by EIP-1153 at tx end.
        // forge-lint: disable-next-line(unsafe-typecast)
        if (amount0 != exactOut || amount1 <= 0 || uint256(amount1) > (amounts >> 128)) {
            revert UnexpectedUniV3Deltas(amount0, amount1);
        }
    }

    function _settleUniV4(uint128 uniV4EthOwed) private {
        // Canonical `@uniswap/v4-core@1.0.2` `PoolManager._settle` reads `CurrencyReserves` first
        // and reverts `NonzeroNativeValue()` if any prior call in the same transaction (composed
        // multicall or minipool withdrawal callback) left an ERC-20 synced. Resetting via
        // `sync(address(0))` prevents that DoS vector per `PoolManager.sol` (`_settle`).
        UNIV4_POOL_MANAGER.sync(Currency.wrap(address(0)));
        // Destination is strictly immutable `UNIV4_POOL_MANAGER`; reachable only from the
        // authenticated `unlockCallback`.
        // forge-lint: disable-start(arbitrary-send-eth)
        // slither-disable-next-line arbitrary-send-eth
        uint256 settled = UNIV4_POOL_MANAGER.settle{ value: uniV4EthOwed }();
        // forge-lint: disable-end(arbitrary-send-eth)
        if (settled != uniV4EthOwed) revert UnexpectedSettlementAmount(settled, uniV4EthOwed);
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
        _safeTransferToken(token, REVENUE_SINK, amount);
    }

    /// @notice Sweep ETH profit exclusively to immutable `REVENUE_SINK`.
    function sweepEthToRevenueSink(uint256 amount) external nonReentrant onlyOwnerOrOperator {
        if ((_hotConfig & _PAUSED_BIT) != 0) revert ExecutorPaused();
        if (amount == 0) revert ZeroAmount();
        emit ProfitSwept(address(0), REVENUE_SINK, amount, msg.sender);
        _sendEth(REVENUE_SINK, amount);
    }

    /// @notice Owner-only emergency ERC-20 rescue routing exclusively to immutable `TREASURY`.
    function emergencyRescueToken(address token, uint256 amount) external nonReentrant onlyOwner {
        if (token == address(0)) revert ZeroAddress();
        if (amount == 0) revert ZeroAmount();
        emit EmergencyRescued(token, TREASURY, amount, msg.sender);
        _safeTransferToken(token, TREASURY, amount);
    }

    function _safeTransferToken(address token, address recipient, uint256 amount) private {
        IERC20(token).safeTransfer(recipient, amount);
    }

    /// @notice Owner-only emergency ETH rescue routing exclusively to immutable `TREASURY`.
    function emergencyRescueEth(uint256 amount) external nonReentrant onlyOwner {
        if (amount == 0) revert ZeroAmount();
        emit EmergencyRescued(address(0), TREASURY, amount, msg.sender);
        _sendEth(TREASURY, amount);
    }

    function _checkOwnerOrOperator() private view {
        if (!isOperator[msg.sender] && msg.sender != owner()) {
            revert UnauthorizedOperator(msg.sender);
        }
    }

    function _validateHotPath(uint64 deadline, uint256 bribeWei)
        private
        view
        returns (uint256 cfg)
    {
        cfg = _hotConfig;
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
    }

    function _validateEkuboPoolConfig(bytes32 poolConfig) private pure {
        if (poolConfig == bytes32(0)) revert InvalidPoolConfig();
        // Upper 20 bytes of Ekubo `PoolConfig` hold the pool extension address.
        // forge-lint: disable-next-line(unsafe-typecast)
        address extension = address(bytes20(poolConfig));
        if (extension != address(0)) revert DisallowedEkuboExtension(extension);
    }

    function _validateSqrtPriceLimit(uint160 sqrtPriceLimitX96) private pure {
        if (
            sqrtPriceLimitX96 <= _UNIV4_MIN_SQRT_PRICE || sqrtPriceLimitX96 >= _UNIV4_MAX_SQRT_PRICE
        ) {
            revert InvalidSqrtPriceLimit(sqrtPriceLimitX96);
        }
    }

    function _validateAndPackEkuboSwap(
        bytes32 poolConfig,
        uint96 sqrtRatioLimit,
        int128 swapAmount,
        uint32 skipAhead
    ) private pure returns (uint256 swapPacked) {
        _validateEkuboPoolConfig(poolConfig);
        if (sqrtRatioLimit == 0) revert ZeroSqrtRatioLimit();
        if (swapAmount == 0) revert ZeroAmount();
        if (swapAmount == type(int128).min) revert InvalidSwapAmount(swapAmount);

        // Pack (uint96 sqrtRatioLimit || int128 swapAmount || uint32 skipAhead) into one word.
        // Preserves exact 16-byte two's complement bit-pattern of `int128 swapAmount`.
        // forge-lint: disable-next-line(unsafe-typecast)
        uint256 swapAmountBits = uint256(uint128(swapAmount));
        swapPacked = (uint256(sqrtRatioLimit) << 160) | (swapAmountBits << 32) | uint256(skipAhead);
    }

    function _packUniV4KeyParams(uint24 fee, int24 tickSpacing, uint160 sqrtPriceLimitX96)
        private
        pure
        returns (uint256 keyPacked)
    {
        if (tickSpacing <= 0 || fee > _UNIV4_MAX_LP_FEE) revert InvalidUniV4PoolKey();
        _validateSqrtPriceLimit(sqrtPriceLimitX96);
        // `tickSpacing > 0` validated above; safe to encode in 24 bits.
        // forge-lint: disable-next-line(unsafe-typecast)
        keyPacked = uint256(fee) | (uint256(uint24(tickSpacing)) << 24)
            | (uint256(sqrtPriceLimitX96) << 48);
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
        keyPacked = _packUniV4KeyParams(poolKey.fee, poolKey.tickSpacing, sqrtPriceLimitX96);
    }

    function _validateAndPackTwoHopUniV4Key(PoolKey calldata poolKey, uint160 sqrtPriceLimitX96)
        private
        view
        returns (address intermediateToken, uint256 keyPacked)
    {
        if (
            Currency.unwrap(poolKey.currency1) != address(RETH_TOKEN)
                || address(poolKey.hooks) != address(0)
        ) {
            revert InvalidUniV4PoolKey();
        }
        intermediateToken = Currency.unwrap(poolKey.currency0);
        keyPacked = _validateAndPackTwoHopUniV4Fields(
            intermediateToken, poolKey.fee, poolKey.tickSpacing, sqrtPriceLimitX96
        );
    }

    function _validateAndPackTwoHopUniV4Fields(
        address intermediateToken,
        uint24 fee,
        int24 tickSpacing,
        uint160 sqrtPriceLimitX96
    ) private view returns (uint256 keyPacked) {
        if (intermediateToken == address(0) || intermediateToken >= address(RETH_TOKEN)) {
            revert InvalidUniV4PoolKey();
        }
        keyPacked = _packUniV4KeyParams(fee, tickSpacing, sqrtPriceLimitX96);
        bytes32 uniV4PoolId = _uniV4TwoHopPoolId(intermediateToken, fee, tickSpacing);
        if (!approvedUniV4Pools[uniV4PoolId]) revert UnapprovedUniV4Pool(uniV4PoolId);
    }

    function _validateAndPackTwoHopEkuboMeta(
        address intermediateToken,
        bytes32 ekuboPoolConfig,
        uint96 ekuboSqrtRatioLimit,
        uint32 ekuboSkipAhead
    ) private view returns (uint256 ekuboMeta) {
        _validateEkuboPoolConfig(ekuboPoolConfig);
        if (ekuboSqrtRatioLimit == 0) revert ZeroSqrtRatioLimit();
        if (ekuboSkipAhead > _EKUBO_MAX_SKIP_AHEAD) revert InvalidEkuboSkipAhead(ekuboSkipAhead);

        bytes32 ekuboPoolId = _ekuboTwoHopPoolId(intermediateToken, ekuboPoolConfig);
        if (!approvedEkuboTwoHopPools[ekuboPoolId]) revert UnapprovedEkuboTwoHopPool(ekuboPoolId);

        // Pre-pack `(sqrtRatioLimit << 160) | (isToken1=1 << 31) | skipAhead`; the exact-output
        // negative `int128` amount (`bits [159..32]`) is OR'd in once UniV4 quotes `wstethRequired`.
        ekuboMeta =
            (uint256(ekuboSqrtRatioLimit) << 160) | _EKUBO_IS_TOKEN1_BIT | uint256(ekuboSkipAhead);
    }

    function _validateAndArmUniV3Leg(
        address pool,
        uint128 uniV3RethOut,
        uint160 sqrtPriceLimitX96,
        uint256 maxUniV3WethIn
    ) private {
        address wethToken = approvedUniV3Pools[pool];
        if (wethToken == address(0)) {
            revert UnapprovedUniV3Pool(pool);
        }
        if (uniV3RethOut == 0) revert InvalidUniV3Amount(uniV3RethOut);
        if (maxUniV3WethIn == 0 || maxUniV3WethIn > type(uint128).max) {
            revert InvalidUniV3Amount(maxUniV3WethIn);
        }
        // Uniswap v3 `TickMath` shares the exact v4 `[MIN_SQRT_RATIO, MAX_SQRT_RATIO]` bounds.
        _validateSqrtPriceLimit(sqrtPriceLimitX96);
        // Pack 480 bits `(pool, wethToken, sqrtPriceLimitX96)` across 2 transient words so
        // `uniswapV3SwapCallback` avoids a duplicate `approvedUniV3Pools[msg.sender]` lookup:
        //   _TSLOT_UNIV3_POOL:  [0..159] pool      | [160..255] sqrtPriceLimitX96 >> 64 (96 bits)
        //   _TSLOT_UNIV3_LIMIT: [0..159] wethToken | [160..223] sqrtPriceLimitX96 & 2^64-1 (64 bits)
        uint256 limitBits = uint256(sqrtPriceLimitX96);
        _tstore(_TSLOT_UNIV3_POOL, uint256(uint160(pool)) | ((limitBits >> 64) << 160));
        _tstore(
            _TSLOT_UNIV3_LIMIT,
            uint256(uint160(wethToken)) | ((limitBits & type(uint64).max) << 160)
        );
        _tstore(_TSLOT_UNIV3_AMOUNTS, uint256(uniV3RethOut) | (maxUniV3WethIn << 128));
    }

    function _validateAndDistributeSingleMinipool(address minipool, uint256 cfg) private {
        // Called directly or from bounded `<= 8` target validation loops; any failure rolls back.
        // forge-lint: disable-next-line(require-revert-in-loop)
        if (minipool == address(0)) revert ZeroAddress();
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
        bool canonicalAuthorized = (cfg & _CANONICAL_CODEHASH_BIT) != 0
            && (isNoArg
                || ch == ROCKET_MINIPOOL_V3_CODEHASH
                || ch == ROCKET_MINIPOOL_LEGACY_CODEHASH);
        if (
            !canonicalAuthorized
                && (ch == bytes32(0)
                    || ch == _EMPTY_CODEHASH
                    || ((cfg & _ALLOWLIST_BIT) != 0 && !approvedMinipools[minipool]))
        ) {
            // Called directly or from bounded `<= 8` target validation loops; atomic rollback.
            // forge-lint: disable-next-line(require-revert-in-loop)
            revert UnapprovedMinipool(minipool);
        }
        // Memory-safe scratch-space (`0x00..0x3f`) dispatch on validated non-empty target:
        // 4-byte `distribute()` (`0xe4fc6b6d`) for Saturn-1 Megapools & Node Distributors, or
        // 36-byte `distributeBalance(true)` (`0x54efc6e5`) for classic Rocket Pool minipools.
        // Bubbles exact revert data verbatim.
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            let callSize := 0x24
            switch isNoArg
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

    function _validateAndDistributeMinipools(address[] calldata minipools, uint256 cfg) private {
        uint256 count = minipools.length;
        if (count > _MAX_MINIPOOLS) revert TooManyMinipools(count);
        // Bounded single-pass loop (`<= 8` targets); any revert rolls back the entire tx.
        // forge-lint: disable-start(calls-loop,require-revert-in-loop)
        for (uint256 i = 0; i < count;) {
            _validateAndDistributeSingleMinipool(minipools[i], cfg);
            unchecked {
                ++i;
            }
        }
        // forge-lint: disable-end(calls-loop,require-revert-in-loop)
    }

    function _ekuboSwap(address token1, bytes32 poolConfig, uint256 swapPacked)
        private
        returns (int128 delta0, int128 delta1)
    {
        address ekuboCore = EKUBO_CORE;
        uint256 rdsize;
        uint256 word0;
        // Exact 132-byte Ekubo Core packed swap call (`0x00000000`, token0=0, token1,
        // poolConfig, sqrtRatioLimit, swapAmount, isToken1|skipAhead) with 64-byte return decode.
        // Temporary free memory at `fmp` is restored to zero before exit (memory-safe).
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            let fmp := mload(0x40)
            let cleanToken1 := and(token1, 0xffffffffffffffffffffffffffffffffffffffff)
            mstore(fmp, 0)
            mstore(add(fmp, 32), 0)
            mstore(add(fmp, 36), cleanToken1)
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

    function _ekuboWithdrawTo(address token, address recipient, uint128 amount) private {
        address ekuboCore = EKUBO_CORE;
        // Exact 60-byte Ekubo Core packed withdraw payload:
        // `abi.encodePacked(bytes4(0x3ccfd60b), token, recipient, amount)`.
        // Uses scratch space `0x00..0x3f` (64 bytes) exclusively (memory-safe).
        // slither-disable-next-line assembly
        assembly ("memory-safe") {
            let cleanToken := and(token, 0xffffffffffffffffffffffffffffffffffffffff)
            let cleanRecipient := and(recipient, 0xffffffffffffffffffffffffffffffffffffffff)
            let cleanAmount := and(amount, 0xffffffffffffffffffffffffffffffff)
            mstore(0x00, or(shl(224, 0x3ccfd60b), or(shl(64, cleanToken), shr(96, cleanRecipient))))
            mstore(0x20, or(shl(160, cleanRecipient), shl(32, cleanAmount)))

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

        netEthProfit = _checkProfitAndPayBribe(ethBefore, ethAfter, bribeWei, minNetEthAfterBribe);

        // Result transient slots are guarded by `_TSLOT_CALLBACK == _CB_NONE` above and
        // unconditionally overwritten inside each callback before returning.
        ethRedeemed = _tload(_TSLOT_RES_REDEEMED);
    }

    function _checkProfitAndPayBribe(
        uint256 ethBefore,
        uint256 ethAfter,
        uint256 bribeWei,
        uint256 minNetEthAfterBribe
    ) private returns (uint256 ethProfit) {
        bool loss = ethAfter < ethBefore;
        unchecked {
            uint256 grossProfit = loss ? 0 : ethAfter - ethBefore;
            if (loss || grossProfit < bribeWei || grossProfit - bribeWei < minNetEthAfterBribe) {
                revert InsufficientNetEthAfterBribe(grossProfit, bribeWei, minNetEthAfterBribe);
            }
            ethProfit = grossProfit - bribeWei;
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

    function _sendEth(address recipient, uint256 amount) private {
        // Recipient is strictly constrained to immutable `REVENUE_SINK` or immutable `TREASURY`.
        // `nonReentrant` blocks reentrancy.
        // forge-lint: disable-start(arbitrary-send-eth)
        // slither-disable-next-line low-level-calls
        (bool ok,) = recipient.call{ value: amount }("");
        // forge-lint: disable-end(arbitrary-send-eth)
        if (!ok) revert EthTransferFailed();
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
