// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {SwapMath} from "../src/libraries/SwapMath.sol";
import {TickMath} from "../src/libraries/TickMath.sol";
import {ProtocolFeeLibrary as Fees} from "../src/libraries/ProtocolFeeLibrary.sol";

interface FileReader {
    function readFileBinary(string calldata) external view returns (bytes memory);
}

/// @dev Run in a temporary, offline Forge project with the locked v4-core libraries.
contract RethDirectQuoteTest {
    struct Sample {
        uint160 price;
        int24 lower;
        uint128 liquidity;
        int256 requested;
        uint24 protocol;
        uint24 lp;
        uint256 quoted;
    }

    error QuoteMismatch(uint256 row);

    function test_4096DirectQuotes() external view {
        FileReader reader = FileReader(address(uint160(uint256(keccak256("hevm cheat code")))));
        Sample[] memory batch = abi.decode(reader.readFileBinary("cases.bin"), (Sample[]));
        require(batch.length == 4096);
        for (uint256 i; i < batch.length; i++) {
            Sample memory s = batch[i];
            require(Fees.isValidProtocolFee(s.protocol));
            uint24 total = Fees.calculateSwapFee(Fees.getZeroForOneFee(s.protocol), s.lp);
            uint160 target = TickMath.getSqrtPriceAtTick(s.lower);
            (uint160 next, uint256 amountIn, uint256 out, uint256 fee) =
                SwapMath.computeSwapStep(s.price, target, s.liquidity, s.requested, total);
            if (next <= target || out != uint256(s.requested) || amountIn + fee != s.quoted) {
                revert QuoteMismatch(i);
            }
        }
    }
}
