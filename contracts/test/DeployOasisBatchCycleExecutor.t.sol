// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.26;

import { Test } from "forge-std/Test.sol";
import { Ownable } from "@openzeppelin/contracts/access/Ownable.sol";

import { DeployOasisBatchCycleExecutor } from "../script/DeployOasisBatchCycleExecutor.s.sol";
import { OasisBatchCycleExecutor } from "../src/OasisBatchCycleExecutor.sol";

contract DeployOasisBatchCycleExecutorTest is Test {
    address private constant DEPLOYER = address(0x1001);
    address private constant OWNER = address(0x1002);
    address private constant GUARDIAN = address(0x1003);
    address private constant OPERATOR = address(0x1004);
    address private constant TREASURY = address(0x1006);
    address private constant REVENUE_SINK = address(0x1007);
    address private constant SOLO_ADMIN_EOA = address(0x2001);
    address private constant SOLO_HOT_EOA = address(0x2002);

    bytes32 private constant BATCH_EXECUTOR_SALT = keccak256("oasis.profit.batch_executor.salt.v1");

    DeployOasisBatchCycleExecutor private script;

    function setUp() public {
        script = new DeployOasisBatchCycleExecutor();
    }

    function test_deployBatchCycleExecutorDeterministicCreate2AndRoleGetters() public {
        DeployOasisBatchCycleExecutor.DeployParams memory params = _defaultParams();
        address expectedAddress = _expectedBatchExecutorAddress(params);

        DeployOasisBatchCycleExecutor.DeployedBatchCycleExecutor memory deployed =
            script.deployBatchCycleExecutor(params);

        assertEq(address(deployed.batchExecutor), expectedAddress);
        assertGt(address(deployed.batchExecutor).code.length, 0);
        assertTrue(deployed.batchExecutorCodeHash != bytes32(0));
        assertEq(deployed.batchExecutorCodeHash, address(deployed.batchExecutor).codehash);

        assertEq(deployed.batchExecutor.owner(), OWNER);
        assertEq(deployed.batchExecutor.guardian(), GUARDIAN);
        assertEq(deployed.batchExecutor.TREASURY(), TREASURY);
        assertEq(deployed.batchExecutor.REVENUE_SINK(), REVENUE_SINK);
        assertFalse(deployed.batchExecutor.paused());
        assertEq(deployed.batchExecutor.lastNonce(), 0);
        assertFalse(deployed.batchExecutor.isOperator(OPERATOR));
        assertEq(deployed.batchExecutor.pendingOwner(), address(0));

        // Deployer has zero post-deploy governance power; only owner may wire operators.
        vm.prank(DEPLOYER);
        vm.expectRevert(
            abi.encodeWithSelector(Ownable.OwnableUnauthorizedAccount.selector, DEPLOYER)
        );
        deployed.batchExecutor.setOperator(OPERATOR, true);

        vm.prank(OWNER);
        deployed.batchExecutor.setOperator(OPERATOR, true);
        assertTrue(deployed.batchExecutor.isOperator(OPERATOR));
    }

    function test_deployBatchCycleExecutorDeterministicAcrossScriptInstancesAndSalts() public {
        DeployOasisBatchCycleExecutor.DeployParams memory params = _defaultParams();
        DeployOasisBatchCycleExecutor.DeployedBatchCycleExecutor memory first =
            script.deployBatchCycleExecutor(params);

        params.batchExecutorSalt = bytes32(uint256(99));
        DeployOasisBatchCycleExecutor freshScript = new DeployOasisBatchCycleExecutor();
        DeployOasisBatchCycleExecutor.DeployedBatchCycleExecutor memory shifted =
            freshScript.deployBatchCycleExecutor(params);

        assertEq(address(shifted.batchExecutor), _expectedBatchExecutorAddress(params));
        assertTrue(address(shifted.batchExecutor) != address(first.batchExecutor));
        assertEq(shifted.batchExecutorCodeHash, first.batchExecutorCodeHash);
    }

    function test_runReadsEnvVarsAndDeploysDeterministically() public {
        // Sequential env-var checks in one test avoid Foundry parallel env races.
        // 1. Minimal required vars + solo collapse + atomic operator wiring.
        vm.setEnv("OASIS_CHAIN_ID", vm.toString(block.chainid));
        vm.setEnv("OASIS_PROFIT_OWNER", vm.toString(SOLO_ADMIN_EOA));
        vm.setEnv("OASIS_PROFIT_OPERATOR", vm.toString(SOLO_HOT_EOA));
        vm.setEnv("OASIS_BATCH_EXECUTOR_SALT", vm.toString(bytes32(uint256(303))));
        vm.setEnv("OASIS_WIRE_OPERATORS_ON_DEPLOY", "true");
        vm.setEnv("OASIS_ALLOW_SOLO_ROLE_COLLAPSE", "true");

        DeployOasisBatchCycleExecutor.DeployParams memory soloParams = _soloParams();
        soloParams.batchExecutorSalt = bytes32(uint256(303));

        DeployOasisBatchCycleExecutor.DeployedBatchCycleExecutor memory soloDeployed = script.run();

        assertEq(address(soloDeployed.batchExecutor), _expectedBatchExecutorAddress(soloParams));
        assertEq(soloDeployed.batchExecutor.owner(), SOLO_ADMIN_EOA);
        assertEq(soloDeployed.batchExecutor.guardian(), SOLO_ADMIN_EOA);
        assertEq(soloDeployed.batchExecutor.TREASURY(), SOLO_ADMIN_EOA);
        assertEq(soloDeployed.batchExecutor.REVENUE_SINK(), SOLO_ADMIN_EOA);
        assertTrue(soloDeployed.batchExecutor.isOperator(SOLO_HOT_EOA));

        // 2. Full strict separation override with wire=false leaves operator unwired.
        vm.setEnv("OASIS_DEPLOYER", vm.toString(DEPLOYER));
        vm.setEnv("OASIS_PROFIT_OWNER", vm.toString(OWNER));
        vm.setEnv("OASIS_PROFIT_GUARDIAN", vm.toString(GUARDIAN));
        vm.setEnv("OASIS_PROFIT_OPERATOR", vm.toString(OPERATOR));
        vm.setEnv("OASIS_TREASURY", vm.toString(TREASURY));
        vm.setEnv("OASIS_REVENUE_SINK", vm.toString(REVENUE_SINK));
        vm.setEnv("OASIS_BATCH_EXECUTOR_SALT", vm.toString(bytes32(uint256(101))));
        vm.setEnv("OASIS_WIRE_OPERATORS_ON_DEPLOY", "false");
        vm.setEnv("OASIS_ALLOW_SOLO_ROLE_COLLAPSE", "false");

        DeployOasisBatchCycleExecutor.DeployParams memory expectedParams = _defaultParams();
        expectedParams.batchExecutorSalt = bytes32(uint256(101));

        DeployOasisBatchCycleExecutor.DeployedBatchCycleExecutor memory deployed = script.run();

        assertEq(address(deployed.batchExecutor), _expectedBatchExecutorAddress(expectedParams));
        assertGt(address(deployed.batchExecutor).code.length, 0);
        assertEq(deployed.batchExecutor.owner(), OWNER);
        assertEq(deployed.batchExecutor.guardian(), GUARDIAN);
        assertEq(deployed.batchExecutor.TREASURY(), TREASURY);
        assertEq(deployed.batchExecutor.REVENUE_SINK(), REVENUE_SINK);
        assertFalse(deployed.batchExecutor.isOperator(OPERATOR));

        // 3. Empty optional vars fall back to owner in solo mode and respect wire=false.
        vm.setEnv("OASIS_DEPLOYER", "");
        vm.setEnv("OASIS_PROFIT_OWNER", vm.toString(SOLO_ADMIN_EOA));
        vm.setEnv("OASIS_PROFIT_GUARDIAN", "");
        vm.setEnv("OASIS_PROFIT_OPERATOR", vm.toString(SOLO_HOT_EOA));
        vm.setEnv("OASIS_TREASURY", "");
        vm.setEnv("OASIS_REVENUE_SINK", "");
        vm.setEnv("OASIS_BATCH_EXECUTOR_SALT", vm.toString(bytes32(uint256(505))));
        vm.setEnv("OASIS_ALLOW_SOLO_ROLE_COLLAPSE", "true");

        DeployOasisBatchCycleExecutor.DeployParams memory fallbackParams = _soloParams();
        fallbackParams.batchExecutorSalt = bytes32(uint256(505));

        DeployOasisBatchCycleExecutor.DeployedBatchCycleExecutor memory unwiredSolo = script.run();
        assertEq(address(unwiredSolo.batchExecutor), _expectedBatchExecutorAddress(fallbackParams));
        assertFalse(unwiredSolo.batchExecutor.isOperator(SOLO_HOT_EOA));
    }

    function test_allowsTwoZoneSoloOperatorColdRoleSharing() public {
        DeployOasisBatchCycleExecutor.DeployParams memory params = _soloParams();

        DeployOasisBatchCycleExecutor.DeployedBatchCycleExecutor memory deployed =
            script.deployBatchCycleExecutor(params);

        assertEq(address(deployed.batchExecutor), _expectedBatchExecutorAddress(params));
        assertEq(deployed.batchExecutor.owner(), SOLO_ADMIN_EOA);
        assertEq(deployed.batchExecutor.guardian(), SOLO_ADMIN_EOA);
        assertEq(deployed.batchExecutor.TREASURY(), SOLO_ADMIN_EOA);
        assertEq(deployed.batchExecutor.REVENUE_SINK(), SOLO_ADMIN_EOA);
        assertFalse(deployed.batchExecutor.isOperator(SOLO_HOT_EOA));
    }

    function test_deployAndWireSoloOperatorDeploysAndWiresAtomically() public {
        DeployOasisBatchCycleExecutor.DeployParams memory params = _soloParams();

        DeployOasisBatchCycleExecutor.DeployedBatchCycleExecutor memory deployed =
            script.deployAndWireSoloOperator(params);

        assertEq(address(deployed.batchExecutor), _expectedBatchExecutorAddress(params));
        assertTrue(deployed.batchExecutor.isOperator(SOLO_HOT_EOA));
        assertEq(deployed.batchExecutor.owner(), SOLO_ADMIN_EOA);
    }

    function test_deployAndWireSoloOperatorRevertsWhenDeployerIsNotOwner() public {
        DeployOasisBatchCycleExecutor.DeployParams memory params = _defaultParams();
        address expectedAddress = _expectedBatchExecutorAddress(params);

        vm.expectRevert(DeployOasisBatchCycleExecutor.DeployerMustBeOwnerToWire.selector);
        script.deployAndWireSoloOperator(params);

        assertEq(expectedAddress.code.length, 0);
    }

    function test_revertsOnWrongChain() public {
        DeployOasisBatchCycleExecutor.DeployParams memory params = _defaultParams();
        params.expectedChainId = block.chainid + 1;

        vm.expectRevert(
            abi.encodeWithSelector(
                DeployOasisBatchCycleExecutor.WrongChain.selector, block.chainid, block.chainid + 1
            )
        );
        script.deployBatchCycleExecutor(params);

        params.expectedChainId = 0;
        vm.expectRevert(
            abi.encodeWithSelector(
                DeployOasisBatchCycleExecutor.WrongChain.selector, block.chainid, uint256(0)
            )
        );
        script.deployBatchCycleExecutor(params);
    }

    function test_revertsOnZeroAddressForEveryRole() public {
        for (uint256 roleIdx = 0; roleIdx < 6; ++roleIdx) {
            DeployOasisBatchCycleExecutor.DeployParams memory params = _defaultParams();
            address[6] memory roles = _rolesArray(params);
            roles[roleIdx] = address(0);
            params = _applyRoles(params, roles);

            vm.expectRevert(DeployOasisBatchCycleExecutor.ZeroAddress.selector);
            script.deployBatchCycleExecutor(params);
        }
    }

    function test_zeroAddressTakesPrecedenceOverRolesNotSeparated() public {
        DeployOasisBatchCycleExecutor.DeployParams memory params = _defaultParams();
        params.operator = OWNER;
        params.revenueSink = address(0);

        vm.expectRevert(DeployOasisBatchCycleExecutor.ZeroAddress.selector);
        script.deployBatchCycleExecutor(params);
    }

    function test_revertsOnEveryColdHotAndColdColdRolesNotSeparatedCollision() public {
        uint256[5] memory coldIndices = [uint256(0), uint256(1), uint256(2), uint256(4), uint256(5)];

        // Hot operator colliding with any cold role.
        for (uint256 c = 0; c < 5; ++c) {
            DeployOasisBatchCycleExecutor.DeployParams memory params = _defaultParams();
            address[6] memory roles = _rolesArray(params);
            roles[3] = roles[coldIndices[c]];
            params = _applyRoles(params, roles);

            vm.expectRevert(DeployOasisBatchCycleExecutor.RolesNotSeparated.selector);
            script.deployBatchCycleExecutor(params);
        }

        // Strict mode: any two cold roles colliding.
        for (uint256 i = 0; i < 5; ++i) {
            for (uint256 j = i + 1; j < 5; ++j) {
                DeployOasisBatchCycleExecutor.DeployParams memory params = _defaultParams();
                address[6] memory roles = _rolesArray(params);
                roles[coldIndices[j]] = roles[coldIndices[i]];
                params = _applyRoles(params, roles);

                vm.expectRevert(DeployOasisBatchCycleExecutor.RolesNotSeparated.selector);
                script.deployBatchCycleExecutor(params);
            }
        }
    }

    function test_revertsOnDuplicateCreate2Deployment() public {
        DeployOasisBatchCycleExecutor.DeployParams memory params = _defaultParams();
        script.deployBatchCycleExecutor(params);

        vm.expectRevert();
        script.deployBatchCycleExecutor(params);
    }

    function _defaultParams()
        private
        view
        returns (DeployOasisBatchCycleExecutor.DeployParams memory params)
    {
        params = DeployOasisBatchCycleExecutor.DeployParams({
            expectedChainId: block.chainid,
            deployer: DEPLOYER,
            owner: OWNER,
            guardian: GUARDIAN,
            operator: OPERATOR,
            treasury: TREASURY,
            revenueSink: REVENUE_SINK,
            batchExecutorSalt: BATCH_EXECUTOR_SALT,
            allowSoloRoleCollapse: false
        });
    }

    function _soloParams()
        private
        view
        returns (DeployOasisBatchCycleExecutor.DeployParams memory params)
    {
        params = DeployOasisBatchCycleExecutor.DeployParams({
            expectedChainId: block.chainid,
            deployer: SOLO_ADMIN_EOA,
            owner: SOLO_ADMIN_EOA,
            guardian: SOLO_ADMIN_EOA,
            operator: SOLO_HOT_EOA,
            treasury: SOLO_ADMIN_EOA,
            revenueSink: SOLO_ADMIN_EOA,
            batchExecutorSalt: BATCH_EXECUTOR_SALT,
            allowSoloRoleCollapse: true
        });
    }

    function _rolesArray(DeployOasisBatchCycleExecutor.DeployParams memory params)
        private
        pure
        returns (address[6] memory roles)
    {
        roles[0] = params.deployer;
        roles[1] = params.owner;
        roles[2] = params.guardian;
        roles[3] = params.operator;
        roles[4] = params.treasury;
        roles[5] = params.revenueSink;
    }

    function _applyRoles(
        DeployOasisBatchCycleExecutor.DeployParams memory params,
        address[6] memory roles
    ) private pure returns (DeployOasisBatchCycleExecutor.DeployParams memory updated) {
        updated = params;
        updated.deployer = roles[0];
        updated.owner = roles[1];
        updated.guardian = roles[2];
        updated.operator = roles[3];
        updated.treasury = roles[4];
        updated.revenueSink = roles[5];
    }

    function _expectedBatchExecutorAddress(DeployOasisBatchCycleExecutor.DeployParams memory params)
        private
        pure
        returns (address)
    {
        bytes memory initCode = abi.encodePacked(
            type(OasisBatchCycleExecutor).creationCode,
            abi.encode(params.owner, params.guardian, params.treasury, params.revenueSink)
        );
        return vm.computeCreate2Address(params.batchExecutorSalt, keccak256(initCode));
    }
}
