// SPDX-License-Identifier: BUSL-1.1
pragma solidity 0.8.26;

import { Script } from "forge-std/Script.sol";

import { OasisBatchCycleExecutor } from "../src/OasisBatchCycleExecutor.sol";

/// @notice Two-Zone Software EOA compatible deterministic CREATE2 deployment for the EIP-1153
///         `OasisBatchCycleExecutor` contract.
/// @dev This script intentionally never reads a private key. Use Foundry encrypted software
///      keystores (`cast wallet new` / `--account`), external wallets, remote signers, or optional
///      multisigs. Enforces Two-Zone Cold-vs-Hot Plane Separation between the Cold Admin Plane
///      (`deployer`, `owner`, `guardian`, `treasury`, `revenueSink`) and the Hot Canary Plane
///      (`operator`). By default every cold role must be distinct. A solo operator may instead set
///      `OASIS_ALLOW_SOLO_ROLE_COLLAPSE=true` to share one Cold Admin EOA across all Cold roles;
///      when `deployer == owner` and `OASIS_WIRE_OPERATORS_ON_DEPLOY=true`,
///      `deployAndWireSoloOperator` also executes post-deploy operator wiring atomically.
contract DeployOasisBatchCycleExecutor is Script {
    struct DeployParams {
        uint256 expectedChainId;
        address deployer;
        address owner;
        address guardian;
        address operator;
        address treasury;
        address revenueSink;
        bytes32 batchExecutorSalt;
        bool allowSoloRoleCollapse;
    }

    struct DeployedBatchCycleExecutor {
        OasisBatchCycleExecutor batchExecutor;
        bytes32 batchExecutorCodeHash;
    }

    error WrongChain(uint256 actual, uint256 expected);
    error ZeroAddress();
    error RolesNotSeparated();
    error DeployerMustBeOwnerToWire();
    error DeploymentVerificationFailed();

    uint256 private constant _COLD_ROLE_COUNT = 5;

    /// @notice Read deployment parameters from environment variables and deploy deterministically.
    function run() external returns (DeployedBatchCycleExecutor memory deployed) {
        DeployParams memory params = _loadEnvParams();
        bool wireSolo = vm.envOr("OASIS_WIRE_OPERATORS_ON_DEPLOY", false);
        if (wireSolo) {
            return deployAndWireSoloOperator(params);
        }
        return deployBatchCycleExecutor(params);
    }

    /// @notice Validate Two-Zone custody separation, deploy batch executor via CREATE2, and verify.
    function deployBatchCycleExecutor(DeployParams memory params)
        public
        returns (DeployedBatchCycleExecutor memory deployed)
    {
        _validateParams(params);

        vm.startBroadcast(params.deployer);
        OasisBatchCycleExecutor batchExecutor = new OasisBatchCycleExecutor{
            salt: params.batchExecutorSalt
        }(
            params.owner, params.guardian, params.treasury, params.revenueSink
        );
        vm.stopBroadcast();

        bytes32 batchExecutorCodeHash = _verifyDeployment(params, batchExecutor);

        deployed = DeployedBatchCycleExecutor({
            batchExecutor: batchExecutor, batchExecutorCodeHash: batchExecutorCodeHash
        });
    }

    /// @notice Deploy via CREATE2 and atomically wire Hot operator when `deployer == owner`.
    function deployAndWireSoloOperator(DeployParams memory params)
        public
        returns (DeployedBatchCycleExecutor memory deployed)
    {
        deployed = deployBatchCycleExecutor(params);
        if (params.deployer != params.owner) revert DeployerMustBeOwnerToWire();

        vm.startBroadcast(params.owner);
        deployed.batchExecutor.setOperator(params.operator, true);
        vm.stopBroadcast();

        _verifyWiredState(params, deployed.batchExecutor);
    }

    function _loadEnvParams() private view returns (DeployParams memory params) {
        uint256 expectedChainId = vm.envUint("OASIS_CHAIN_ID");
        address owner = vm.envAddress("OASIS_PROFIT_OWNER");
        address operator = vm.envAddress("OASIS_PROFIT_OPERATOR");
        bool allowSolo = vm.envOr("OASIS_ALLOW_SOLO_ROLE_COLLAPSE", false);
        params = DeployParams({
            expectedChainId: expectedChainId,
            deployer: allowSolo
                ? _envAddressOr("OASIS_DEPLOYER", owner)
                : vm.envAddress("OASIS_DEPLOYER"),
            owner: owner,
            guardian: allowSolo
                ? _envAddressOr("OASIS_PROFIT_GUARDIAN", owner)
                : vm.envAddress("OASIS_PROFIT_GUARDIAN"),
            operator: operator,
            treasury: allowSolo
                ? _envAddressOr("OASIS_TREASURY", owner)
                : vm.envAddress("OASIS_TREASURY"),
            revenueSink: allowSolo
                ? _envAddressOr("OASIS_REVENUE_SINK", owner)
                : vm.envAddress("OASIS_REVENUE_SINK"),
            batchExecutorSalt: vm.envBytes32("OASIS_BATCH_EXECUTOR_SALT"),
            allowSoloRoleCollapse: allowSolo
        });
    }

    function _envAddressOr(string memory name, address fallbackAddress)
        private
        view
        returns (address)
    {
        string memory raw = vm.envOr(name, string(""));
        if (bytes(raw).length == 0) {
            return fallbackAddress;
        }
        return vm.parseAddress(raw);
    }

    function _validateParams(DeployParams memory params) private view {
        if (block.chainid != params.expectedChainId) {
            revert WrongChain(block.chainid, params.expectedChainId);
        }

        address[_COLD_ROLE_COUNT] memory cold =
            [params.deployer, params.owner, params.guardian, params.treasury, params.revenueSink];

        for (uint256 i = 0; i < _COLD_ROLE_COUNT; ++i) {
            if (cold[i] == address(0)) revert ZeroAddress();
        }
        if (params.operator == address(0)) revert ZeroAddress();

        for (uint256 c = 0; c < _COLD_ROLE_COUNT; ++c) {
            if (params.operator == cold[c]) revert RolesNotSeparated();
        }
        if (params.allowSoloRoleCollapse) {
            return;
        }
        // Strict default: every cold role is distinct from every other cold role.
        for (uint256 i = 0; i < _COLD_ROLE_COUNT; ++i) {
            for (uint256 j = i + 1; j < _COLD_ROLE_COUNT; ++j) {
                if (cold[i] == cold[j]) revert RolesNotSeparated();
            }
        }
    }

    function _verifyDeployment(DeployParams memory params, OasisBatchCycleExecutor batchExecutor)
        private
        view
        returns (bytes32 batchExecutorCodeHash)
    {
        if (address(batchExecutor) == address(0) || address(batchExecutor).code.length == 0) {
            revert DeploymentVerificationFailed();
        }

        batchExecutorCodeHash = address(batchExecutor).codehash;
        if (batchExecutorCodeHash == bytes32(0)) {
            revert DeploymentVerificationFailed();
        }

        if (
            batchExecutor.owner() != params.owner || batchExecutor.guardian() != params.guardian
                || batchExecutor.TREASURY() != params.treasury
                || batchExecutor.REVENUE_SINK() != params.revenueSink || batchExecutor.paused()
                || batchExecutor.lastNonce() != 0 || batchExecutor.isOperator(params.operator)
                || batchExecutor.pendingOwner() != address(0)
        ) {
            revert DeploymentVerificationFailed();
        }
    }

    function _verifyWiredState(DeployParams memory params, OasisBatchCycleExecutor batchExecutor)
        private
        view
    {
        if (!batchExecutor.isOperator(params.operator) || batchExecutor.owner() != params.owner) {
            revert DeploymentVerificationFailed();
        }
    }
}
