import { $, apiGet, badgeHtml, esc, fmtInt, renderStats, renderTable, short } from "./core.js";

const columns = ["事件 ID", "标的", "类型", "方向", "置信度 (bps)", "风险冻结"];
const rethGateColumns = ["门禁", "状态", "详情"];
const expired = "雷达快照已过期，旧数据已清除。";
const shadowNonDirectBadge = "shadow_only / non-direct-gate";
const sha256Pattern = /^[0-9a-f]{64}$/;
const hash32Pattern = /^0x[0-9a-fA-F]{64}$/;
const uintStrPattern = /^(?:0|[1-9][0-9]*)$/;
const posUintStrPattern = /^[1-9][0-9]*$/;
const signedIntStrPattern = /^(?:0|-?[1-9][0-9]*)$/;
const gweiDecimalPattern = /^(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$/;
const minipoolShareSources = new Set([
  "onchain_multicall_verified",
  "offline_protocol_formula_diagnostic",
  "mixed",
]);
const routeArbiterSchemas = new Set([
  "oasis.reth-route-arbiter-analysis.v1",
  "oasis.reth-joint-arbiter-replay.v1",
]);
const lifecycleTiers = [
  "fast_only",
  "bounded_combo",
  "deep_combo",
  "insufficient_evidence",
];
const lifecycleTierSet = new Set(lifecycleTiers);
const attributionRouteClasses = [
  "inventory_only",
  "direct_eth_reth",
  "wsteth_two_hop",
  "other_multi_venue",
  "unverified_conservation",
];
const attributionBaseFeeBuckets = [
  "lt_0_1_gwei",
  "0_1_to_0_3_gwei",
  "0_3_to_0_6_gwei",
  "0_6_to_1_5_gwei",
  "gte_1_5_gwei",
];
const attributionBaseFeeBounds = {
  lt_0_1_gwei: ["0", "100000000"],
  "0_1_to_0_3_gwei": ["100000000", "300000000"],
  "0_3_to_0_6_gwei": ["300000000", "600000000"],
  "0_6_to_1_5_gwei": ["600000000", "1500000000"],
  gte_1_5_gwei: ["1500000000", null],
};
const attributionGasQuantileKeys = ["min", "p25", "median", "p75", "max"];
const attributionBurnSizeBuckets = [
  "lt_0_05_reth",
  "0_05_to_0_2_reth",
  "0_2_to_1_0_reth",
  "gte_1_0_reth",
];
const closeoutCoreRouteClasses = [
  "inventory_only",
  "direct_eth_reth",
  "wsteth_two_hop",
];
const closeoutAtomicModes = ["atomic_ekubo", "atomic_wsteth_two_hop"];
const closeoutExecutorModes = ["atomic_ekubo", "atomic_wsteth_two_hop", "inventory"];
const closeoutExecutorModeToMainnetClass = {
  atomic_ekubo: "direct_eth_reth",
  atomic_wsteth_two_hop: "wsteth_two_hop",
  inventory: "inventory_only",
};
const closeoutStaticGateStatus = "unchanged_not_evaluated_here";
const sevenDayWindowSeconds = 604_800;
const sizeSweepRouteKeys = [
  "direct_single",
  "direct_split",
  "light_inventory",
  "none",
  "wsteth_two_hop",
];
const sizeSweepCapacityKeys = [
  "capacity_mode",
  "blocks_capacity_exhausted",
  "blocks_unbounded_would_revert",
  "capacity_cap_sizes_injected",
  "total_sizes_filtered_by_capacity",
];
const sizeSweepBoundedCapacityModes = new Set([
  "collateral",
  "collateral_plus_eip4895",
]);
const closeoutLegacyProgressKeys = [
  "runs_completed",
  "target_runs",
  "completion_bps",
  "campaign_complete",
  "from_block",
  "to_block",
  "blocks_span",
  "zero_gap_verified",
  "unique_receipts",
  "conservation_verified_count",
  "attribution_runs_scanned",
  "attribution_raw_logs_verified_runs",
  "total_reth_burned_wei",
  "total_eth_redeemed_wei",
  "requests_used",
  "rpc_cost_usd_micros",
];
const closeoutProgressKeys = [
  ...closeoutLegacyProgressKeys,
  "forward_event_span_seconds",
  "seven_day_window_satisfied",
];
const closeoutRegimeKeys = [
  "unknown_base_fee_count",
  "low_base_fee_inventory_share_bps",
  "mid_base_fee_inventory_share_bps",
  "high_base_fee_inventory_share_bps",
  "elevated_base_fee_inventory_share_bps",
  "high_base_fee_wsteth_receipts",
  "above_0_6_gwei_total_receipts",
  "inventory_share_rises_with_base_fee",
  "wsteth_eliminated_above_0_6_gwei",
  "inventory_zero_priority_share_bps",
  "direct_zero_priority_share_bps",
  "wsteth_zero_priority_share_bps",
  "burn_size_direct_whale_share_bps",
  "burn_size_whale_total_receipts",
  "burn_size_whale_direct_receipts",
  "wsteth_reth_burned_wei",
  "direct_reth_burned_wei",
  "wsteth_vs_direct_volume_ratio",
  "true_base_fee_buckets",
  "bidding_channels",
];
const closeoutRegimeBucketKeys = [
  "total_receipts",
  "inventory_only_count",
  "inventory_only_share_bps",
  "direct_eth_reth_count",
  "direct_eth_reth_share_bps",
  "wsteth_two_hop_count",
  "wsteth_two_hop_share_bps",
  "total_reth_burned_wei",
];
const closeoutBiddingKeys = [
  "known_priority_fee_count",
  "unknown_priority_fee_count",
  "zero_priority_fee_count",
  "positive_priority_fee_count",
  "zero_priority_share_bps",
  "priority_fee_paid_sum_wei",
  "median_priority_fee_wei",
];
const closeoutGasBenchmarksKeys = [
  "mainnet_gas_used_by_route_class",
  "pbs_drill_summary",
  "osaka_anvil_vs_mainnet",
];
const closeoutGasQuantileKeys = ["n", "min", "p25", "median", "p75", "max"];
const closeoutGasComparisonKeys = [
  "executor_mode",
  "mainnet_route_class",
  "executed_gas_used",
  "executed_scenarios",
  "mainnet_sample_count",
  "mainnet_min_gas",
  "mainnet_p25_gas",
  "mainnet_median_gas",
  "delta_vs_median_gas",
  "savings_vs_median_bps",
  "delta_vs_p25_gas",
  "savings_vs_p25_bps",
  "delta_vs_min_gas",
  "savings_vs_min_bps",
  "beats_mainnet_min",
];
const closeoutLegacyPbsSummaryKeys = [
  "schema",
  "report_sha256",
  "hardfork",
  "fork_block_number",
  "fork_block_hash",
  "probe_size_reth_wei",
  "all_scenarios_passed",
  "all_invariants_passed",
  "self_bid_collisions_admitted",
  "self_bid_collisions_prevented",
  "dynamic_regime_switching_verified",
  "both_atomic_paths_executed_onchain",
  "both_atomic_paths_selected_naturally",
  "executed_atomic_gas_used",
  "rust_dual_engine_consensus",
  "lifecycle_calibration",
];
const closeoutPbsSummaryKeys = [
  ...closeoutLegacyPbsSummaryKeys,
  "all_three_paths_executed_onchain",
  "executed_inventory_gas_used",
];
const closeoutSafetyKeys = [
  "execution_eligible",
  "release_permitted",
  "promotion_evaluated",
  "counts_toward_direct_5bps_gate",
  "static_three_pool_5bps_gate_status",
];
const closeoutPbsRustConsensusKeys = [
  "enabled",
  "scenarios_verified",
  "all_sha256_matched",
  "median_rust_arbiter_us",
];
const closeoutPbsLifecycleKeys = [
  "enabled",
  "model_sha256",
  "fast_lag_blocks",
  "slow_lag_blocks",
  "revert_share_of_miss_bps",
  "scenarios_calibrated",
  "raw_vs_calibrated_winner_flips",
];
const inflowBuckets = ["0d", "1d", "2d", "3d", "4d_plus"];
const inflowPackedBuckets = ["0d", "1d", "2d"];
const inflowCfRouteClasses = ["inventory_only", "direct_eth_reth", "wsteth_two_hop"];
const inflowGas0dSources = new Set(["default", "pbs_drill", "cli_override"]);
const inflowGasIncSources = new Set(["default", "pbs_drill", "cli_override"]);
const inflowElevatedBaseFeeWei = 300_000_000;
const inflowGasModelKeys = [
  "inventory_0d_gas",
  "ekubo_0d_gas",
  "wsteth_0d_gas",
  "minipool_gas_increment",
  "inventory_0d_gas_source",
  "ekubo_0d_gas_source",
  "wsteth_0d_gas_source",
  "minipool_gas_increment_source",
  "elevated_base_fee_threshold_wei",
  "counterfactual_caveat",
];
const inflowGasModelDualTierKeys = [
  ...inflowGasModelKeys,
  "additional_minipool_gas_increment",
  "additional_minipool_gas_increment_source",
];
const inflowDominanceKeys = [
  "total_receipts",
  "zero_minipool_receipts",
  "zero_minipool_share_bps",
  "bundled_minipool_receipts",
  "bundled_minipool_share_bps",
  "single_minipool_receipts",
  "single_minipool_share_bps",
  "packed_0d_1d_coverage_receipts",
  "packed_0d_1d_coverage_bps",
  "packed_0d_1d_2d_coverage_receipts",
  "packed_0d_1d_2d_coverage_bps",
  "dominant_minipool_bucket",
];
const inflowBucketKeys = [
  "receipts_count",
  "share_bps",
  "total_reth_burned_wei",
  "total_eth_redeemed_wei",
  "gas_used_stats",
  "median_base_fee_wei",
  "median_priority_fee_wei",
  "total_priority_fee_wei",
  "top_of_block_tx_index_0_count",
  "early_block_tx_index_le_3_count",
];
const inflowBurnClusteringKeys = [
  "total_burns",
  "unique_burn_blocks",
  "multi_burn_blocks",
  "tx_index_0_count",
  "tx_index_1_to_3_count",
  "tx_index_4_to_10_count",
  "tx_index_gt_10_count",
  "block_span",
  "burns_per_1000_blocks_bps",
];
const inflowCfKeys = [
  "is_counterfactual",
  "executable_profit_guarantee",
  "disclaimer",
  "elevated_base_fee_threshold_wei",
  "route_class_evaluated_counts",
  "by_bucket",
  "0d_to_2d_total",
];
const inflowCfEntryKeys = [
  "receipts_evaluated",
  "gas_beats_observed_count",
  "gas_beats_observed_share_bps",
  "median_gas_delta",
  "total_base_fee_savings_wei",
  "total_effective_fee_savings_wei",
  "elevated_base_fee_ge_0_3_gwei_savings_wei",
];
const lowerAddrPattern = /^0x[0-9a-f]{40}$/;
const lowerHash32Pattern = /^0x[0-9a-f]{64}$/;
const depositProbeRocketStorage = "0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46";
const depositProbeRethAddress = "0xae78736cd615f374d3085123a210448e74fc6393";
const depositProbeZeroAddr = "0x0000000000000000000000000000000000000000";
const depositProbeZeroHash32 = "0x" + "0".repeat(64);
const depositProbeWad = 1_000_000_000_000_000_000n;
const depositProbeProvenanceKeys = [
  "chain_id",
  "rpc_url_redacted",
  "rocket_storage_address",
  "deposit_pool_address",
  "reth_address",
  "from_block",
  "to_block",
  "to_block_hash",
  "to_block_timestamp",
  "block_span",
  "requests_used",
  "rpc_cost_usd_micros",
  "evidence_count",
  "evidence_digest_sha256",
];
const depositProbeCurrentStateKeys = [
  "deposit_pool_balance_wei",
  "deposit_pool_excess_balance_wei",
  "reth_total_collateral_wei",
  "exchange_rate_wad",
  "max_burnable_reth_wei",
];
const depositProbeDepositSummaryKeys = [
  "total_deposits",
  "whale_deposits_ge_threshold",
  "whale_threshold_eth_wei",
  "total_deposit_eth_wei",
  "median_deposit_eth_wei",
  "max_deposit_eth_wei",
  "total_burns_in_window",
  "total_burn_eth_wei",
];
const depositProbeCaptureLagKeys = [
  "max_lag_blocks",
  "paired_deposits",
  "unpaired_beyond_horizon",
  "paired_same_block_h0",
  "paired_within_1_block",
  "paired_within_5_blocks",
  "same_block_backrun_share_bps",
  "within_1_block_capture_share_bps",
  "within_5_block_capture_share_bps",
  "whale_paired_same_block_h0",
  "whale_same_block_share_bps",
  "lag_blocks_stats",
];
const minipoolScanMulticall3 = "0xca11bde05977b3631167028862be2a173976ca11";
const minipoolScanModes = new Set(["latest", "strided"]);
const minipoolScanMaxTop = 32;
const minipoolScanRewardsMaxWei = 8_000_000_000_000_000_000n;
const minipoolScanEmpirical1stGas = 51_481;
const minipoolScanEmpiricalAddGas = 44_932;
const minipoolScanProvenanceKeys = [
  "chain_id",
  "rpc_url_redacted",
  "rocket_storage_address",
  "minipool_manager_address",
  "deposit_pool_address",
  "reth_address",
  "multicall3_address",
  "block_number",
  "block_hash",
  "block_timestamp",
  "base_fee_per_gas_wei",
  "scan_mode",
  "sample_count_requested",
  "requests_used",
  "rpc_cost_usd_micros",
  "evidence_count",
  "evidence_digest_sha256",
];
const minipoolScanNetworkStateKeys = [
  "total_minipools_on_chain",
  "staking_minipools_on_chain",
  "deposit_pool_balance_wei",
  "deposit_pool_excess_balance_wei",
  "reth_total_collateral_wei",
  "exchange_rate_wad",
  "existing_max_burnable_reth_wei",
];
const minipoolScanSummaryKeys = [
  "minipools_sampled",
  "multicall_failures",
  "staking_sampled",
  "non_finalised_staking_sampled",
  "with_nonzero_eth_balance",
  "excluded_refund_only_count",
  "excluded_above_8eth_count",
  "eligible_rewards_only_count",
  "total_distributable_eth_wei",
  "total_protocol_share_eth_wei",
  "top_1_protocol_share_eth_wei",
  "top_2_protocol_share_eth_wei",
  "top_8_protocol_share_eth_wei",
  "top_8_max_additional_burnable_reth_wei",
  "empirical_first_minipool_gas",
  "empirical_additional_minipool_gas",
  "min_protocol_share_to_cover_1st_mp_gas_at_100bps_wei",
  "candidates_above_1st_mp_gas_breakeven_100bps",
];
const minipoolScanCandidateKeys = [
  "index",
  "address",
  "eth_balance_wei",
  "node_refund_balance_wei",
  "distributable_balance_wei",
  "protocol_share_eth_wei",
  "node_deposit_wei",
  "user_deposit_wei",
  "node_fee_wad",
];
const eip4895ProbeGweiToWei = 1_000_000_000n;
const eip4895ProbeRewardsMaxWei = 8_000_000_000_000_000_000n;
const eip4895ProbeMaxWithdrawalsPerBlock = 16;
const eip4895ProbeProvenanceKeys = [
  "chain_id",
  "rpc_url_redacted",
  "rocket_storage_address",
  "minipool_manager_address",
  "reth_address",
  "multicall3_address",
  "from_block",
  "to_block",
  "from_block_hash",
  "to_block_hash",
  "to_block_timestamp",
  "block_count",
  "requests_used",
  "rpc_cost_usd_micros",
  "evidence_count",
  "evidence_digest_sha256",
];
const eip4895ProbeWithdrawalSummaryKeys = [
  "total_eip4895_withdrawals",
  "unique_withdrawal_addresses",
  "rp_minipool_withdrawals",
  "rp_unique_minipools_hit",
  "rp_rewards_sweep_count",
  "rp_full_exit_ge_8eth_count",
  "rp_withdrawal_share_bps",
  "total_rp_withdrawal_eth_wei",
  "rp_rewards_sweep_eth_wei",
  "median_rp_rewards_sweep_eth_wei",
  "max_rp_rewards_sweep_eth_wei",
  "total_ether_deposited_logs",
  "total_tokens_burned_logs",
];
const eip4895ProbeCooccurrenceKeys = [
  "blocks_with_0_rp_sweeps",
  "blocks_with_1_rp_sweep",
  "blocks_with_2_rp_sweeps",
  "blocks_with_3_rp_sweeps",
  "blocks_with_4plus_rp_sweeps",
  "max_rp_sweeps_in_single_block",
  "multi_sweep_blocks_ge_2",
];
const eip4895ProbeCaptureLagKeys = [
  "max_lag_blocks",
  "paired_rewards_sweeps",
  "unpaired_rewards_sweeps",
  "same_tx_burn_paired_count",
  "paired_same_block_h0",
  "paired_within_1_block",
  "paired_within_5_blocks",
  "same_block_capture_share_bps",
  "within_1_block_capture_share_bps",
  "within_5_block_capture_share_bps",
  "lag_blocks_stats",
];
const inflowTaxonomySourceClasses = [
  "megapool",
  "node_distributor",
  "minipool_rewards_sweep",
  "minipool_full_exit",
  "deposit_pool",
  "smoothing_pool",
  "other",
];
const inflowTaxonomySourceClassSet = new Set(inflowTaxonomySourceClasses);
const inflowTaxonomyNonMinipoolClasses = [
  "megapool",
  "node_distributor",
  "deposit_pool",
  "smoothing_pool",
  "other",
];
const inflowTaxonomyRewardsMaxWei = 8_000_000_000_000_000_000n;
const inflowTaxonomyMaxTopSenders = 20;
const inflowTaxonomyMaxBlockSpan = 20_000;
const inflowTaxonomyProvenanceKeys = [
  "chain_id",
  "rpc_url_redacted",
  "rocket_storage_address",
  "minipool_manager_address",
  "deposit_pool_address",
  "smoothing_pool_address",
  "megapool_manager_address",
  "reth_address",
  "multicall3_address",
  "from_block",
  "to_block",
  "to_block_hash",
  "to_block_timestamp",
  "block_span",
  "requests_used",
  "rpc_cost_usd_micros",
  "evidence_count",
  "evidence_digest_sha256",
];
const inflowTaxonomySummaryKeys = [
  "total_ether_deposited_events",
  "total_unique_senders",
  "total_deposited_eth_wei",
  "total_tokens_burned_events",
  "total_burned_eth_wei",
  "same_tx_burn_bundled_events",
  "same_tx_burn_bundled_share_bps",
  "same_block_burn_events",
  "same_block_burn_share_bps",
  "distribute_noarg_events",
  "distribute_noarg_event_share_bps",
  "distribute_noarg_eth_wei",
  "distribute_noarg_eth_share_bps",
  "dominant_event_source",
  "dominant_eth_source",
];
const inflowTaxonomyClassRowKeys = [
  "events_count",
  "unique_senders",
  "event_share_bps",
  "total_eth_wei",
  "eth_share_bps",
  "same_tx_burn_bundled_count",
  "same_tx_burn_share_bps",
  "same_block_burn_count",
  "max_event_eth_wei",
];
const inflowTaxonomyTopSenderKeys = [
  "address",
  "source_class",
  "events_count",
  "total_eth_wei",
  "same_tx_burn_bundled_count",
  "max_event_eth_wei",
];
const saturnScanModes = new Set(["all", "latest", "strided"]);
const saturnScanSourceKinds = new Set(["megapool", "node_distributor"]);
const saturnScanLockReason = "pending_validator_exit";
const saturnScanMaxNodesCap = 10_000;
const saturnScanMinGasCost = 1;
const saturnScanMaxGasCost = 1_000_000;
const saturnScanMaxCandidates = 256;
const saturnScanProvenanceKeys = [
  "chain_id",
  "rpc_url_redacted",
  "rocket_storage_address",
  "node_manager_address",
  "megapool_factory_address",
  "node_distributor_factory_address",
  "deposit_pool_address",
  "reth_address",
  "multicall3_address",
  "block_number",
  "block_hash",
  "block_timestamp",
  "base_fee_per_gas_wei",
  "scan_mode",
  "skip_node_distributors",
  "megapool_gas_cost",
  "node_distributor_gas_cost",
  "requests_used",
  "rpc_cost_usd_micros",
  "evidence_count",
  "evidence_digest_sha256",
];
const saturnScanProtocolStateKeys = [
  "reth_total_collateral_wei",
  "reth_exchange_rate_wad",
  "deposit_pool_balance_wei",
  "deposit_pool_excess_wei",
  "total_nodes_onchain",
  "nodes_scanned",
];
const saturnScanSummaryKeys = [
  "megapools_deployed",
  "megapools_active_validators_total",
  "megapools_with_balance",
  "megapools_refund_only",
  "megapools_distributable",
  "megapool_distributable_eth_wei",
  "megapool_protocol_share_eth_wei",
  "megapools_exit_locked",
  "megapool_exit_locked_distributable_eth_wei",
  "megapool_exit_locked_protocol_share_eth_wei",
  "megapool_refund_balance_eth_wei",
  "node_distributors_initialised",
  "node_distributors_with_balance",
  "node_distributors_distributable",
  "node_distributor_distributable_eth_wei",
  "node_distributor_protocol_share_eth_wei",
  "total_distributable_candidates",
  "total_protocol_share_eth_wei",
  "candidates_exceeding_100bps_breakeven",
];
const saturnScanCandidateKeys = [
  "address",
  "node_address",
  "source_kind",
  "eth_balance_wei",
  "distributable_balance_wei",
  "protocol_share_eth_wei",
  "refund_value_wei",
  "active_validator_count",
  "exiting_validator_count",
  "debt_wei",
  "gas_cost",
  "breakeven_base_fee_wei",
  "allowlisted",
];
const saturnScanExitLockedKeys = [
  "address",
  "node_address",
  "source_kind",
  "eth_balance_wei",
  "distributable_balance_wei",
  "protocol_share_eth_wei",
  "refund_value_wei",
  "active_validator_count",
  "exiting_validator_count",
  "debt_wei",
  "gas_cost",
  "breakeven_base_fee_wei",
  "lock_reason",
];
const whaleExitSplitExitModes = new Set([
  "inflow_taxonomy_probe",
  "explicit_exit_deposits",
]);
const whaleExitSplitWinnerStrategies = new Set([
  "single_venue_direct",
  "multivenue_cl_split",
  "wsteth_two_hop_atomic",
  "light_inventory_0d",
  "hybrid_inventory_plus_split",
  "none_profitable",
]);
const whaleExitSplitMaxEvents = 256;
const whaleExitSplitProvenanceKeys = [
  "chain_id",
  "cl_probe_block_number",
  "cl_probe_block_hash",
  "cl_probe_report_sha256",
  "effective_exchange_rate_wad",
  "exit_input_mode",
  "inflow_taxonomy_report_sha256",
  "wsteth_source_sha256",
  "pbs_drill_report_sha256",
  "rpc_cost_usd_micros",
];
const whaleExitSplitSummaryKeys = [
  "events_modeled",
  "total_eth_collateral_modeled_wei",
  "total_max_burnable_reth_wei",
  "multivenue_split_beats_single_cells",
  "total_regime_cells",
  "inventory_dominates_cells",
  "hybrid_beats_inventory_only_cells",
  "hybrid_beats_all_single_tx_cells",
  "optimal_winner_inventory_cap_reth_wei",
  "optimal_winner_aggregate_net_profit_wei",
  "max_multivenue_split_gain_vs_single_wei",
  "max_hybrid_gain_vs_inventory_only_wei",
  "average_optimal_burn_utilization_bps",
  "wsteth_two_hop_enabled",
];
const whaleExitSplitDomRowKeys = [
  "base_fee_wei",
  "dominant_strategy",
  "best_cell_inventory_cap_reth_wei",
  "best_cell_total_net_profit_wei",
  "max_multivenue_split_gain_vs_single_wei",
  "max_hybrid_gain_vs_inventory_only_wei",
];
const saturnExitUnlocksStatuses = new Set([
  "unlocked_callable",
  "exit_locked",
  "unlocked_swept",
  "idle",
]);
const saturnExitUnlocksMaxLookback = 20_000;
const saturnExitUnlocksMaxWatched = 256;
const saturnExitUnlocksMaxValidators = 10_000;
const saturnExitUnlocksMaxValBatch = 256;
const saturnExitUnlocksMaxPubkeys = 256;
const saturnExitUnlocksProvenanceKeys = [
  "chain_id",
  "rpc_url_redacted",
  "reth_address",
  "multicall3_address",
  "block_number",
  "block_hash",
  "block_timestamp",
  "base_fee_per_gas_wei",
  "baseline_scan_schema",
  "baseline_scan_sha256",
  "baseline_block_number",
  "baseline_block_hash",
  "log_from_block",
  "log_to_block",
  "log_scan_blocks",
  "megapool_gas_cost",
  "validator_batch_size",
  "max_pubkeys_per_megapool",
  "requests_used",
  "rpc_cost_usd_micros",
  "evidence_count",
  "evidence_digest_sha256",
];
const saturnExitUnlocksSummaryKeys = [
  "watched_count",
  "still_exit_locked_count",
  "unlocked_callable_count",
  "unlocked_swept_count",
  "total_exiting_validators",
  "total_pubkeys_captured",
  "total_locked_distributable_eth_wei",
  "total_locked_protocol_share_eth_wei",
  "total_callable_protocol_share_eth_wei",
  "total_protocol_share_delta_wei",
  "unlock_deposit_events_observed",
  "unlock_same_tx_bundled_burns_observed",
];
const saturnExitUnlocksTopKeys = [
  "address",
  "node_address",
  "exiting_validator_count",
  "locked_validator_count",
  "distributable_balance_wei",
  "protocol_share_eth_wei",
  "breakeven_base_fee_wei",
  "status",
  "unlocked_since_baseline",
  "protocol_share_delta_wei",
  "protocol_share_per_1000_blocks_wei",
  "pubkeys_captured_count",
];
const saturnExitUnlocksWatchedKeys = [
  "address",
  "node_address",
  "eth_balance_wei",
  "distributable_balance_wei",
  "protocol_share_eth_wei",
  "refund_value_wei",
  "active_validator_count",
  "validator_count",
  "exiting_validator_count",
  "locked_validator_count",
  "debt_wei",
  "gas_cost",
  "breakeven_base_fee_wei",
  "status",
  "unlocked_since_baseline",
  "baseline_exiting_validator_count",
  "baseline_pending_rewards_wei",
  "baseline_protocol_share_eth_wei",
  "blocks_elapsed",
  "pending_rewards_delta_wei",
  "protocol_share_delta_wei",
  "exiting_validator_count_delta",
  "protocol_share_per_1000_blocks_wei",
  "pubkeys_captured_count",
];
const saturnExitUnlocksEventKeys = [
  "block_number",
  "log_index",
  "tx_hash",
  "megapool_address",
  "eth_deposited_wei",
  "same_tx_burn_bundled",
];
const whaleOsakaDrillHardforks = new Set(["osaka", "prague", "cancun"]);
const whaleOsakaDrillBackends = new Set(["local", "docker"]);
const whaleOsakaDrillAtomicStrategies = [
  "atomic_ekubo_single_0d",
  "atomic_wsteth_two_hop_0d",
  "atomic_tri_split_0d",
];
const whaleOsakaDrillInventoryStrategies = [
  "inventory_light_1_23_reth_0d",
  "inventory_full_whale_0d",
];
const whaleOsakaDrillStrategies = [
  ...whaleOsakaDrillAtomicStrategies,
  ...whaleOsakaDrillInventoryStrategies,
];
const whaleOsakaDrillAtomicSet = new Set(whaleOsakaDrillAtomicStrategies);
const whaleOsakaDrillWinnerSet = new Set([...whaleOsakaDrillStrategies, "none_profitable"]);
const whaleOsakaDrillEntrypointVenues = {
  executeAtomicBurnTriSplit: ["ekubo", "univ4", "univ3"],
  executeAtomicBurnEkuboUniV4Split: ["ekubo", "univ4"],
  executeAtomicBurnUniV4UniV3Split: ["univ4", "univ3"],
  executeAtomicBurnEkubo: ["ekubo"],
  executeAtomicBurnUniV4: ["univ4"],
};
const whaleOsakaDrillMinTxGas = 21_000;
const whaleOsakaDrillProvenanceKeys = [
  "chain_id",
  "hardfork",
  "anvil_backend",
  "fork_block_number",
  "fork_block_hash",
  "state_block_number",
  "state_block_hash",
  "execution_base_fee_wei",
  "synthetic_whale_deposit_eth_wei",
  "exchange_rate_wad",
  "max_burnable_reth_wei",
  "inventory_refill_cost_bps",
  "bribe_share_bps",
];
const whaleOsakaDrillSummaryKeys = [
  "all_strategies_passed",
  "all_invariants_passed",
  "strategies_executed_count",
  "strategies_passed_count",
  "all_zero_wei_residuals",
  "all_single_tokens_burned_verified",
  "tri_split_active_entrypoint",
  "tri_split_active_venues",
  "tri_split_beats_ekubo_single_all_base_fees",
  "tri_split_beats_inventory_light_all_base_fees",
  "gas_used_by_strategy",
  "calldata_bytes_by_strategy",
  "reth_burned_wei_by_strategy",
  "capital_deployed_reth_wei_by_strategy",
  "winners_by_base_fee_wei",
];
const beaconCountdownStateIds = new Set(["finalized", "head"]);
const beaconCountdownGenesisTime = 1_606_824_023;
const beaconCountdownGenesisRoot =
  "0x4b363db94e286120d76eb905340fdd4e54bfe9f06bf33ff6cf5ad27f511bfe95";
const beaconCountdownSlotsPerEpoch = 32;
const beaconCountdownSecondsPerSlot = 12;
const beaconCountdownMaxFiniteEpoch = 100_000_000_000;
const beaconCountdownMaxBatch = 128;
const beaconCountdownMaxMegapools = 256;
const beaconCountdownMaxValidators = 10_000;
const beaconCountdownSeconds24h = 86_400;
const beaconCountdownSeconds7d = 604_800;
const beaconCountdownNoneSecs = 1_000_000_000_000_000_000n;
const beaconCountdownValStatuses = new Set([
  "pending_initialized",
  "pending_queued",
  "active_ongoing",
  "active_exiting",
  "active_slashed",
  "exited_unslashed",
  "exited_slashed",
  "withdrawal_possible",
  "withdrawal_done",
]);
const beaconCountdownReadinessStates = new Set([
  "already_unlocked",
  "ready_now",
  "imminent_lt_24h",
  "near_lt_7d",
  "delayed_gt_7d",
  "delayed_slashed",
  "unknown_far_future",
]);
const beaconCountdownProvenanceKeys = [
  "chain_id",
  "beacon_url_redacted",
  "state_id",
  "genesis_time",
  "genesis_validators_root",
  "slots_per_epoch",
  "seconds_per_slot",
  "head_slot",
  "head_epoch",
  "head_root",
  "head_timestamp_s",
  "exit_unlocks_schema",
  "exit_unlocks_sha256",
  "exit_unlocks_block_number",
  "exit_unlocks_block_hash",
  "validator_batch_size",
  "requests_used",
  "rpc_cost_usd_micros",
  "evidence_count",
  "evidence_digest_sha256",
];
const beaconCountdownSummaryKeys = [
  "megapools_tracked",
  "validators_requested",
  "validators_resolved",
  "slashed_validators_total",
  "ready_for_final_balance_total",
  "far_future_validators_total",
  "megapools_ready_now",
  "megapools_imminent_lt_24h",
  "megapools_near_lt_7d",
  "megapools_delayed_slashed",
  "megapools_delayed_gt_7d",
  "megapools_unknown_far_future",
  "total_locked_protocol_share_eth_wei",
  "ready_now_protocol_share_eth_wei",
  "imminent_24h_protocol_share_eth_wei",
];
const beaconCountdownNextKeys = [
  "address",
  "unlock_readiness",
  "epochs_until_unlock",
  "seconds_until_unlock",
  "max_withdrawable_epoch",
  "slashed_count",
  "protocol_share_eth_wei",
];
const beaconCountdownMegapoolKeys = [
  "address",
  "node_address",
  "watch_status",
  "protocol_share_eth_wei",
  "distributable_balance_wei",
  "exiting_validator_count",
  "exiting_pubkeys_captured",
  "exiting_validators_resolved",
  "all_exiting_pubkeys_resolved",
  "status_counts",
  "slashed_count",
  "ready_for_final_balance_count",
  "far_future_exit_count",
  "total_validator_balance_gwei",
  "max_withdrawable_epoch",
  "earliest_unlock_slot",
  "epochs_until_unlock",
  "seconds_until_unlock",
  "earliest_unlock_timestamp_s",
  "unlock_readiness",
];
const dualDeepWhaleCurveSources = new Set([
  "explicit_pool_snapshot",
  "quote_table",
  "osaka_drill_anchored_constant_product",
]);
const dualDeepWhaleDeployableWinners = [
  "ekubo_direct_only",
  "wsteth_two_hop_only",
  "dual_deep_sequential_2tx",
  "none_profitable",
];
const dualDeepWhaleCfWinners = [
  "ekubo_direct_only",
  "wsteth_two_hop_only",
  "dual_deep_sequential_2tx",
  "dual_deep_atomic_1tx_counterfactual",
  "none_profitable",
];
const dualDeepWhaleProvenanceKeys = [
  "chain_id",
  "cl_probe_block_number",
  "cl_probe_block_hash",
  "cl_probe_report_sha256",
  "effective_exchange_rate_wad",
  "ekubo_direct_pool_id",
  "wsteth_curve_source",
  "wsteth_source_schema",
  "wsteth_source_sha256",
  "osaka_whale_drill_report_sha256",
];
const dualDeepWhaleParametersKeys = [
  "surge_deposits_eth_wei",
  "base_fees_wei",
  "ekubo_0d_gas",
  "wsteth_two_hop_0d_gas",
  "sequential_2tx_gas",
  "atomic_1tx_counterfactual_gas",
  "bribe_share_bps",
  "split_grid_steps",
];
const dualDeepWhaleCapacityKeys = [
  "max_surge_deposit_eth_wei",
  "max_surge_burnable_reth_wei",
  "ekubo_direct_max_fillable_reth_wei",
  "wsteth_two_hop_max_fillable_reth_wei",
  "combined_disjoint_max_fillable_reth_wei",
];
const dualDeepWhaleSummaryKeys = [
  "wsteth_curve_source",
  "surge_count",
  "base_fee_count",
  "total_cells",
  "winner_deployable_today_counts",
  "winner_with_counterfactual_1tx_counts",
  "first_crossover_surge_eth_wei_by_base_fee",
  "first_counterfactual_1tx_crossover_surge_eth_wei_by_base_fee",
  "dual_2tx_wins_count",
  "dual_1tx_wins_count",
  "counterfactual_1tx_winner_flip_count",
  "max_dual_2tx_gain_vs_single_wei",
  "max_dual_1tx_gain_vs_single_wei",
  "max_atomic_1tx_gas_savings_wei",
  "max_feasible_1tx_gas_savings_wei",
  "recommend_1tx_savings_threshold_wei",
  "recommend_new_1tx_contract_entrypoint",
  "recommendation_rationale",
];
const dualDeep2txWinners = [
  "ekubo_direct_only_1tx",
  "wsteth_two_hop_only_1tx",
  "dual_deep_sequential_2tx",
  "none_profitable",
];
const dualDeep2txProvenanceKeys = [
  "chain_id",
  "hardfork",
  "anvil_backend",
  "fork_block_number",
  "fork_block_hash",
  "state_block_number",
  "state_block_hash",
  "execution_base_fee_wei",
  "exchange_rate_wad",
  "ekubo_direct_pool_id",
  "wsteth_leg1_pool_id",
  "wsteth_leg2_pool_id",
  "pool_disjointness_verified",
  "surge_deposits_eth_wei",
  "base_fees_wei",
  "bribe_share_bps",
  "counterfactual_1tx_gas_estimate",
  "counterfactual_only",
];
const dualDeep2txSummaryKeys = [
  "all_surges_passed",
  "all_invariants_passed",
  "surge_count",
  "base_fee_count",
  "total_cells",
  "surges_passed_count",
  "dual_splits_executed_count",
  "dual_splits_passed_count",
  "all_zero_wei_residuals",
  "all_pool_disjointness_verified",
  "all_same_block_verified",
  "all_two_tokens_burned_verified",
  "dual_2tx_wins_count",
  "winner_counts_by_strategy",
  "first_2tx_crossover_surge_eth_wei_by_base_fee",
  "max_dual_2tx_gain_vs_best_single_wei",
  "counterfactual_1tx_gas_estimate",
  "counterfactual_only",
  "max_counterfactual_1tx_gas_savings_wei",
  "measured_gas_by_surge",
];
const dualDeep2txMeasuredGasKeys = [
  "surge_id",
  "synthetic_surge_deposit_eth_wei",
  "ekubo_1tx_gas_used",
  "wsteth_1tx_gas_used",
  "dual_2tx_tx1_gas_used",
  "dual_2tx_tx2_gas_used",
  "dual_2tx_combined_gas_used",
  "dual_split_executed",
];
const dualDeep2txMaxSurges = 16;
const wstethPoolsSnapshotHexQtyPattern = /^0x[0-9a-fA-F]{1,64}$/;
const wstethPoolsSnapshotEkuboMinTick = -88_722_883;
const wstethPoolsSnapshotEkuboMaxTick = 88_722_883;
const wstethPoolsSnapshotUniV4MinTick = -887_272;
const wstethPoolsSnapshotUniV4MaxTick = 887_272;
const wstethPoolsSnapshotRequiredReqs = 4;
const wstethPoolsSnapshotPass1Subcalls = 9;
const wstethPoolsSnapshotMaxReqs = 1_000;
const wstethPoolsSnapshotMaxWords = 32;
const wstethPoolsSnapshotMaxTicks = 64;
const wstethPoolsSnapshotMaxEkuboSteps = 64;
const wstethPoolsSnapshotUniV4Specs = {
  "0xf24af07c4397096fc200645ae2f8b2676428fdea5e52bdef7772827b095b4f4d": [
    "univ4_wsteth_reth_f24af07c",
    1,
  ],
  "0x5a28ed79bed5ce2fd1eb1ba211e7bcba143f0e51df390366a69a60ace80b43cc": [
    "univ4_wsteth_reth_5a28ed79",
    25,
  ],
};
const wstethPoolsSnapshotUniV4Ids = Object.keys(wstethPoolsSnapshotUniV4Specs);
const wstethPoolsSnapshotSampleSizes = [
  "1000000000000000000",
  "10000000000000000000",
  "20000000000000000000",
  "50000000000000000000",
  "80000000000000000000",
];
const wstethPoolsSnapshotProvenanceKeys = [
  "chain_id",
  "rpc_url_redacted",
  "block_tag_requested",
  "block_number",
  "block_hash",
  "parent_hash",
  "block_timestamp",
  "base_fee_per_gas_wei",
  "exchange_rate_wad",
  "words_per_pool",
  "requested_max_ticks_per_pool",
  "ekubo_steps",
  "subcall_counts",
  "requests_used",
  "max_requests",
  "rpc_cost_usd_micros",
  "evidence_count",
  "evidence_digest_sha256",
];
const wstethPoolsSnapshotSubcallKeys = ["pass1_state", "pass2_bitmap", "pass3_ticks"];
const wstethPoolsSnapshotSummaryKeys = [
  "ekubo_pool_usable",
  "ekubo_active_tick",
  "ekubo_active_liquidity",
  "ekubo_ticks_probed",
  "ekubo_initialized_ticks_found",
  "univ4_usable_pool_count",
  "univ4_bitmap_summary",
  "total_univ4_initialized_ticks_discovered",
  "total_univ4_ticks_fetched",
  "sample_quote_sizes_reth_wei",
  "sample_quote_ladder",
  "sample_ladder_quoted_count",
  "max_sample_quoted_reth_wei",
];
const wstethPoolsSnapshotBitmapKeys = [
  "venue",
  "usable",
  "tick_spacing",
  "active_tick",
  "active_liquidity",
  "words_scanned",
  "total_initialized_ticks_in_window",
  "ticks_fetched",
  "window_start_tick",
  "window_end_tick",
];
const wstethPoolsSnapshotLadderKeys = [
  "reth_out_wei",
  "status",
  "selected_v4_pool_id",
  "selected_v4_venue",
  "eth_in_wei",
  "wsteth_intermediate_wei",
  "effective_eth_per_reth_wad",
  "eth_redeemed_wei",
  "gross_spread_wei",
  "gross_spread_bps",
  "leg1_ticks_crossed",
  "leg2_ticks_crossed",
  "total_ticks_crossed",
];
const saturnCalLowerPubkey48Pattern = /^0x[0-9a-f]{96}$/;
const saturnCalZeroPubkey48 = "0x" + "0".repeat(96);
const saturnCalUint64Max = (1n << 64n) - 1n;
const saturnCalFarFutureEpoch = (1n << 64n) - 1n;
const saturnCalMaxMp1dGas = 5_000_000;
const saturnCalMaxProjHorizonS = 365 * 86_400;
const saturnCalMaxProjAddWei = 1_000n * 10n ** 18n;
const saturnCalPollTransientOrUnlockedS = 12;
const saturnCalPollLt24hS = 300;
const saturnCalPoll24hTo7dS = 3_600;
const saturnCalPollGt7dS = 21_600;
const saturnCalPollDrainedS = 86_400;
const saturnCalLifecycleStates = [
  "execution_unlocked_callable",
  "beacon_withdrawable_awaiting_final_proof",
  "imminent_window_lt_24h",
  "exiting_scheduled",
  "slashed_long_delay",
  "unknown_far_future",
  "distributed_or_drained",
];
const saturnCalLifecycleSet = new Set(saturnCalLifecycleStates);
const saturnCalLockedStates = new Set([
  "beacon_withdrawable_awaiting_final_proof",
  "imminent_window_lt_24h",
  "exiting_scheduled",
  "slashed_long_delay",
  "unknown_far_future",
]);
const saturnCalUnlockedStates = new Set([
  "execution_unlocked_callable",
  "distributed_or_drained",
]);
const saturnCalAlertLevels = [
  "info",
  "watch",
  "imminent",
  "transient_awaiting_proof",
  "unlocked_shadow_trigger",
];
const saturnCalAlertSet = new Set(saturnCalAlertLevels);
const saturnCalProvenanceKeys = [
  "chain_id",
  "rpc_cost_usd_micros",
  "exit_unlocks_schema",
  "exit_unlocks_sha256",
  "exit_unlocks_block_number",
  "exit_unlocks_block_hash",
  "exit_unlocks_block_timestamp",
  "exit_unlocks_base_fee_per_gas_wei",
  "beacon_countdown_schema",
  "beacon_countdown_sha256",
  "beacon_state_id",
  "beacon_genesis_time",
  "beacon_genesis_validators_root",
  "beacon_source_exit_unlocks_sha256",
  "beacon_source_exit_unlocks_block_number",
  "beacon_head_slot",
  "beacon_head_epoch",
  "beacon_head_root",
  "beacon_head_timestamp_s",
  "beacon_head_utc",
  "allow_independent_snapshots",
  "snapshots_strictly_linked",
  "previous_calendar_schema",
  "previous_calendar_sha256",
  "previous_head_slot",
  "previous_head_epoch",
  "previous_head_timestamp_s",
  "previous_exit_unlocks_block_number",
];
const saturnCalParametersKeys = [
  "megapool_1d_gas",
  "breakeven_spread_bps",
  "accrual_projection_enabled",
  "max_projection_horizon_seconds",
  "max_projected_additional_eth_wei",
];
const saturnCalScheduleKeys = [
  "global_alert_level",
  "recommended_next_poll_seconds",
  "recommended_next_poll_timestamp_s",
  "recommended_next_poll_utc",
  "next_unlock_window",
];
const saturnCalNextWindowKeys = [
  "address",
  "lifecycle_state",
  "alert_level",
  "earliest_unlock_timestamp_s",
  "earliest_unlock_utc",
  "seconds_until_unlock",
  "max_withdrawable_epoch",
  "exiting_validator_count",
  "slashed_validator_count",
  "pending_protocol_share_eth_wei",
  "current_locked_protocol_share_eth_wei",
  "projected_protocol_share_at_unlock_wei",
  "current_breakeven_base_fee_gwei_x1000",
  "recommended_poll_interval_s",
];
const saturnCalSummaryKeys = [
  "megapools_tracked",
  "active_megapools_count",
  "state_counts",
  "alert_level_counts",
  "total_exiting_validators",
  "total_resolved_validators",
  "total_slashed_validators",
  "total_validators_ready_for_final_balance",
  "total_far_future_validators",
  "total_pending_protocol_share_eth_wei",
  "total_locked_protocol_share_eth_wei",
  "total_callable_protocol_share_eth_wei",
  "total_projected_additional_protocol_share_wei",
  "total_projected_protocol_share_at_unlock_wei",
  "global_alert_level",
  "recommended_next_poll_seconds",
  "recommended_next_poll_utc",
];
const saturnCalMegapoolKeys = [
  "address",
  "node_address",
  "execution_watch_status",
  "beacon_unlock_readiness",
  "lifecycle_state",
  "alert_level",
  "recommended_poll_interval_s",
  "pending_protocol_share_eth_wei",
  "current_locked_protocol_share_eth_wei",
  "current_callable_protocol_share_eth_wei",
  "distributable_balance_wei",
  "eth_balance_wei",
  "protocol_share_per_1000_blocks_wei",
  "projected_additional_protocol_share_wei",
  "projected_protocol_share_at_unlock_wei",
  "accrual_projection",
  "megapool_1d_gas",
  "current_breakeven_base_fee_wei",
  "current_breakeven_base_fee_gwei_x1000",
  "exiting_validator_count",
  "locked_validator_count",
  "validator_count",
  "exiting_pubkeys_captured",
  "exiting_validators_resolved",
  "all_exiting_pubkeys_resolved",
  "slashed_validator_count",
  "validators_ready_for_final_balance",
  "far_future_validator_count",
  "max_withdrawable_epoch",
  "earliest_unlock_slot",
  "epochs_until_unlock",
  "seconds_until_unlock",
  "earliest_unlock_timestamp_s",
  "earliest_unlock_utc",
];
const saturnCalAccrualKeys = [
  "projection_only",
  "enabled",
  "remaining_blocks_estimate",
  "effective_blocks_used",
  "clamped",
  "projected_additional_protocol_share_wei",
  "projected_protocol_share_at_unlock_wei",
];
const saturnCalTransitionsKeys = [
  "previous_calendar_sha256",
  "previous_head_slot",
  "current_head_slot",
  "elapsed_slots",
  "elapsed_seconds",
  "elapsed_execution_blocks",
  "state_changes",
  "newly_ready_for_final_balance_validators",
  "newly_unlocked_megapools",
  "newly_slashed_validators",
  "added_megapools",
  "removed_megapools",
  "total_protocol_share_delta_wei",
  "total_locked_protocol_share_delta_wei",
  "countdown_drift_detected",
  "countdown_drifts",
];
const saturnCalStateChangeKeys = ["megapool", "from_state", "to_state"];
const saturnCalValEventKeys = [
  "megapool",
  "validator_id",
  "pubkey_hex",
  "beacon_index",
  "status",
  "withdrawable_epoch",
];
const saturnCalDriftKeys = [
  "megapool",
  "previous_max_withdrawable_epoch",
  "current_max_withdrawable_epoch",
  "epoch_delta",
];
const dualDeepMbMinBlocks = 1;
const dualDeepMbMaxBlocks = 32;
const dualDeepMbMaxSurges = 16;
const dualDeepMbMedianFormula = "odd: s[n//2]; even: (s[n//2 - 1] + s[n//2]) // 2";
const dualDeepMbWinRateFormula = "(wins * 10000) // total";
const dualDeepMbValidVerdicts = new Set([
  "preserve_eip170_use_2tx",
  "review_1tx_entrypoint",
]);
const dualDeepMbSectionKeys = [
  "available",
  "schema",
  "report_sha256",
  "real_state_only",
  "shadow_only",
  "raw_signed_tx_redacted",
  "provenance",
  "per_block_summaries",
  "summary",
  "counts_toward_direct_5bps_gate",
  "execution_eligible",
  "release_permitted",
  "promotion_evaluated",
];
const dualDeepMbProvenanceKeys = [
  "chain_id",
  "source_drill_schema",
  "source_drill_count",
  "source_drill_sha256s",
  "source_drill_file_sha256s",
  "source_drills_digest_sha256",
  "surge_deposits_eth_wei",
  "base_fees_wei",
  "counterfactual_1tx_gas_estimate",
  "counterfactual_only",
  "median_formula",
  "win_rate_bps_formula",
];
const dualDeepMbBlockSummaryKeys = [
  "fork_block_number",
  "fork_block_hash",
  "source_drill_sha256",
  "source_drill_file_sha256",
  "hardfork",
  "anvil_backend",
  "exchange_rate_wad",
  "surges_passed_count",
  "dual_splits_executed_count",
  "dual_2tx_wins_count",
  "ekubo_1tx_wins_count",
  "wsteth_1tx_wins_count",
  "none_profitable_count",
  "total_cells_count",
  "dual_2tx_win_rate_bps",
  "max_dual_2tx_gain_vs_best_single_wei",
  "min_dual_2tx_gain_vs_best_single_wei",
  "max_counterfactual_1tx_gas_savings_wei",
  "combined_gas_min",
  "combined_gas_max",
];
const dualDeepMbSummaryKeys = [
  "blocks_evaluated_count",
  "block_number_min",
  "block_number_max",
  "block_span",
  "surge_count",
  "base_fee_count",
  "total_cells_evaluated",
  "dual_2tx_wins_total",
  "dual_2tx_win_rate_bps",
  "ekubo_1tx_wins_total",
  "wsteth_1tx_wins_total",
  "none_profitable_total",
  "all_blocks_invariants_passed",
  "combined_gas_min",
  "combined_gas_median",
  "combined_gas_max",
  "worst_case_dual_2tx_gain_wei",
  "best_case_dual_2tx_gain_wei",
  "counterfactual_only",
  "counterfactual_1tx_gas_estimate",
  "max_counterfactual_1tx_gas_savings_wei",
  "recommend_1tx_savings_threshold_wei",
  "recommend_new_1tx_contract_entrypoint",
  "architectural_verdict",
  "architectural_verdict_rationale",
];
const dualDeepShadowCaptureModes = new Set([
  "offline_snapshots",
  "live_same_block_multicall3",
]);
const dualDeepShadowComputeBackends = new Set([
  "rust_compiled_ffi",
  "python_fallback",
]);
const dualDeepShadowBribePolicies = new Set([
  "tx2_backloaded_full",
  "tx2_backloaded_solvent_split",
  "single_tx_full",
  "none",
]);
const dualDeepShadowSectionKeys = [
  "available",
  "schema",
  "disclaimer",
  "shadow_only",
  "unsigned_only",
  "raw_signed_tx_present",
  "broadcast_attempted",
  "rpc_cost_usd_micros",
  "execution_eligible",
  "release_permitted",
  "promotion_evaluated",
  "counts_toward_direct_5bps_gate",
  "block_binding",
  "provenance",
  "parameters",
  "plan",
  "anti_self_bid_ledger",
  "shadow_bundle",
  "telemetry",
  "report_sha256",
  "summary",
];
const dualDeepShadowSummaryKeys = [
  "chain_id",
  "block_number",
  "block_hash",
  "same_block_verified",
  "effective_base_fee_wei",
  "exchange_rate_wad",
  "deadline",
  "capture_mode",
  "capture_requests_used",
  "rpc_cost_usd_micros",
  "compute_backend",
  "rust_kernel_used",
  "python_parity_verified",
  "surge_deposit_eth_wei",
  "selected_plan",
  "tx_count",
  "selected_net_profit_wei",
  "dual_2tx_gain_vs_incumbent_wei",
  "incumbent_single_tx_route",
  "ekubo_share_bps",
  "wsteth_share_bps",
  "policy_max_bribe_wei",
  "bribe_allocation_policy",
  "total_bribe_wei",
  "disjoint_pools_verified",
  "pool_intersection_count",
  "anti_self_bid_passed",
  "self_bid_collisions_admitted",
  "total_estimated_gas",
  "total_calldata_bytes",
  "bundle_calldata_sha256",
  "skip_reason",
  "unsigned_only",
  "raw_signed_tx_present",
  "broadcast_attempted",
  "rust_plan_us",
  "ledger_admit_us",
  "calldata_encode_us",
  "total_compute_us",
];
const dualDeepShadowTelemetryKeys = [
  "rust_plan_us",
  "calldata_encode_us",
  "ledger_admit_us",
  "total_compute_us",
];
const dualDeepShadowMonitorCaptureModes = new Set([
  "offline_bundles",
  "live_rolling_window",
  "mixed_offline_and_live",
]);
const dualDeepShadowMonitorParityStatuses = new Set([
  "not_evaluated",
  "verified_within_threshold",
  "drift_threshold_exceeded",
]);
const dualDeepShadowMonitorSectionKeys = [
  "available",
  "schema",
  "disclaimer",
  "rpc_cost_usd_micros",
  "shadow_only",
  "unsigned_only",
  "raw_signed_tx_present",
  "broadcast_attempted",
  "execution_eligible",
  "release_permitted",
  "promotion_evaluated",
  "counts_toward_direct_5bps_gate",
  "provenance",
  "window_summary",
  "drift_metrics",
  "latency_telemetry",
  "safety_invariants",
  "osaka_anvil_parity",
  "per_block_samples",
  "report_sha256",
  "summary",
];
const dualDeepShadowMonitorSummaryKeys = [
  "chain_id",
  "monitor_capture_mode",
  "sample_count",
  "min_block_number",
  "max_block_number",
  "block_span",
  "surge_deposit_eth_wei",
  "bundle_capture_requests_used",
  "head_query_requests_used",
  "total_capture_requests_used",
  "rpc_cost_usd_micros",
  "dual_2tx_selected_count",
  "ekubo_only_selected_count",
  "wsteth_only_selected_count",
  "other_or_none_selected_count",
  "dual_2tx_win_rate_bps",
  "net_profit_min_wei",
  "net_profit_median_wei",
  "net_profit_max_wei",
  "net_profit_drift_range_wei",
  "net_profit_drift_bps",
  "gain_vs_incumbent_min_wei",
  "gain_vs_incumbent_median_wei",
  "gain_vs_incumbent_max_wei",
  "ekubo_share_min_bps",
  "ekubo_share_median_bps",
  "ekubo_share_max_bps",
  "ekubo_share_drift_bps",
  "base_fee_min_wei",
  "base_fee_median_wei",
  "base_fee_max_wei",
  "exchange_rate_regime_count",
  "parity_verified_sample_count",
  "hotpath_sample_count",
  "hotpath_rust_plan_p50_us",
  "hotpath_rust_plan_p95_us",
  "hotpath_total_compute_p50_us",
  "hotpath_total_compute_p95_us",
  "all_samples_rust_plan_p50_us",
  "all_samples_rust_plan_p95_us",
  "all_samples_total_compute_p50_us",
  "all_samples_total_compute_p95_us",
  "osaka_supplied_drill_count",
  "osaka_matched_block_count",
  "osaka_max_anvil_parity_drift_bps",
  "osaka_parity_status",
  "osaka_all_matched_within_threshold",
  "osaka_max_abs_diff_wei",
  "osaka_max_abs_diff_bps_of_surge",
  "osaka_max_abs_diff_bps_of_evm_profit",
  "all_disjoint_pools_verified",
  "all_anti_self_bid_passed",
  "total_self_bid_collisions_admitted",
  "all_unsigned_only",
  "any_raw_signed_tx_present",
  "any_broadcast_attempted",
  "all_same_block_verified",
  "all_rpc_cost_zero",
  "all_safety_invariants_passed",
];
const dualDeepShadowMonitorPercentileKeys = ["min", "p50", "p95", "max"];
const dualDeepShadowMonitorLatencyBucketKeys = [
  "sample_count",
  "rust_plan_us",
  "ledger_admit_us",
  "calldata_encode_us",
  "total_compute_us",
];
const saturnWatcherCaptureModes = new Set([
  "offline_diff",
  "live_beacon_refresh",
]);
const saturnWatcherWallClockSources = new Set([
  "beacon_head_timestamp",
  "caller_observed_wall_clock",
]);
const saturnWatcherVerdicts = new Set([
  "steady_countdown",
  "horizon_crossed",
  "validator_state_changed",
  "queue_composition_changed",
  "imminent_unlock_window",
  "unlocked_shadow_trigger",
]);
const saturnWatcherSectionKeys = [
  "available",
  "schema",
  "disclaimer",
  "provenance",
  "calendar_snapshots",
  "parameters",
  "beacon_delta",
  "watcher_status_verdict",
  "material_change_detected",
  "next_recommended_check_seconds",
  "next_recommended_check_timestamp_s",
  "next_recommended_check_utc",
  "summary",
  "queue_diff",
  "horizon_crossings",
  "megapool_diffs",
  "imminent_unlock_clusters",
  "rpc_cost_usd_micros",
  "shadow_only",
  "observation_only",
  "execution_eligible",
  "release_permitted",
  "promotion_evaluated",
  "counts_toward_direct_5bps_gate",
  "report_sha256",
];
const saturnWatcherBeaconDeltaKeys = [
  "baseline_head_slot",
  "current_head_slot",
  "head_slot_delta",
  "baseline_head_epoch",
  "current_head_epoch",
  "head_epoch_delta",
  "baseline_head_timestamp_s",
  "current_head_timestamp_s",
  "baseline_head_utc",
  "current_head_utc",
  "elapsed_wall_seconds",
  "expected_slot_seconds",
  "slot_clock_drift_s",
  "wall_clock_source",
  "baseline_execution_block_number",
  "current_execution_block_number",
  "execution_block_delta",
];
const saturnWatcherSummaryKeys = [
  "watcher_status_verdict",
  "material_change_detected",
  "baseline_global_alert_level",
  "current_global_alert_level",
  "global_alert_level_changed",
  "baseline_megapools_tracked",
  "current_megapools_tracked",
  "added_megapool_count",
  "removed_megapool_count",
  "newly_unlocked_megapool_count",
  "newly_beacon_withdrawable_megapool_count",
  "megapool_lifecycle_transition_count",
  "newly_exiting_validator_count",
  "newly_completed_withdrawal_count",
  "removed_validator_count",
  "validator_transition_count",
  "newly_slashed_validator_count",
  "withdrawable_epoch_change_count",
  "horizon_crossing_count",
  "imminent_unlock_cluster_count",
  "total_baseline_eth_to_unlock_wei",
  "total_current_eth_to_unlock_wei",
  "total_eth_to_unlock_delta_wei",
  "total_current_locked_eth_wei",
  "total_current_callable_eth_wei",
  "earliest_cluster_megapool",
  "earliest_cluster_unlock_utc_timestamp_s",
  "earliest_cluster_unlock_utc",
  "earliest_cluster_countdown_s",
  "earliest_cluster_expected_unlock_eth_wei",
  "next_recommended_check_seconds",
  "next_recommended_check_utc",
];
const saturnWatcherCrossingKeys = [
  "megapool",
  "threshold_s",
  "threshold_label",
  "baseline_countdown_s",
  "current_countdown_s",
  "current_lifecycle_state",
  "current_alert_level",
  "expected_unlock_eth_wei",
  "triggers_unlocked_shadow",
];
const saturnWatcherClusterKeys = [
  "megapool",
  "node_address",
  "lifecycle_state",
  "earliest_unlock_utc_timestamp_s",
  "earliest_unlock_utc",
  "seconds_until_unlock",
  "max_withdrawable_epoch",
  "exiting_validator_count",
  "slashed_validator_count",
  "expected_unlock_eth_wei",
  "projected_unlock_eth_wei",
  "breakeven_base_fee_gwei_x1000",
  "current_alert_level",
  "recommended_poll_interval_s",
  "crossed_thresholds_s",
];
const saturnElWatchCaptureModes = new Set([
  "offline_snapshot",
  "live_el_probe",
]);
const saturnElWatchAllowedMethods = new Set([
  "eth_getBlockByNumber",
  "eth_call",
]);
const saturnElWatchVerdicts = new Set([
  "quiet_locked",
  "deposit_pool_surge_observed",
  "megapool_balance_credited",
  "megapool_balance_distributed",
  "early_unlock_shadow_trigger",
]);
const saturnElWatchClApproachingStates = new Set([
  "execution_unlocked_callable",
  "beacon_withdrawable_awaiting_final_proof",
  "imminent_window_lt_24h",
]);
const saturnElWatchSectionKeys = [
  "available",
  "schema",
  "disclaimer",
  "provenance",
  "parameters",
  "baseline_el",
  "current_el",
  "prior_el",
  "cl_context",
  "el_delta",
  "el_watch_verdict",
  "material_activity_detected",
  "summary",
  "megapools",
  "rpc_cost_usd_micros",
  "shadow_only",
  "observation_only",
  "execution_eligible",
  "release_permitted",
  "promotion_evaluated",
  "counts_toward_direct_5bps_gate",
  "report_sha256",
];
const saturnElWatchSectionKeysWithAudit = [
  ...saturnElWatchSectionKeys,
  "burnable_collateral_audit",
];
const saturnRocketStorageAddress = "0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46";
const saturnRocketDepositPoolKeyBytes32 =
  "0x65dd923ddfc8d8ae6088f80077201d2403cbd565f0ba25e09841e2799ec90bb2";
const saturnLegacyDepositPoolAddress = "0xdd3f50f8a6cafbe9b31a427582963f465e745af8";
const saturnRethTokenAddress = "0xae78736cd615f374d3085123a210448e74fc6393";
const saturnAuditUint256Max = (1n << 256n) - 1n;
const saturnElWatchBurnableAuditKeys = [
  "rocket_storage_address",
  "rocket_deposit_pool_key_bytes32",
  "resolved_deposit_pool_address",
  "legacy_deposit_pool_address",
  "deposit_pool_upgraded_from_legacy",
  "reth_token_address",
  "deposit_pool_balance_wei",
  "deposit_pool_excess_balance_wei",
  "deposit_pool_node_balance_wei",
  "queue_locked_deposit_pool_wei",
  "reth_contract_eth_balance_wei",
  "reth_total_collateral_wei",
  "immediately_burnable_eth_wei",
  "conservation_verified",
  "legacy_deposit_pool_excess_balance_wei",
  "legacy_excess_phantom_wei",
  "legacy_stale_address_phantom_detected",
  "deposit_pool_surge_is_queue_locked",
  "immediate_burnable_surge_detected",
];
const saturnElWatchProvenanceKeys = [
  "chain_id",
  "rpc_cost_usd_micros",
  "capture_mode",
  "el_requests_used",
  "rpc_url_redacted",
  "multicall3_address",
  "deposit_pool_address",
  "reth_token_address",
  "baseline_exit_unlocks_schema",
  "baseline_exit_unlocks_sha256",
  "baseline_exit_unlocks_file_sha256",
  "current_el_snapshot_file_sha256",
  "cl_source_schema",
  "cl_source_sha256",
  "cl_source_file_sha256",
  "cl_strictly_linked_to_baseline",
  "prior_el_watch_schema",
  "prior_el_watch_sha256",
  "prior_el_watch_file_sha256",
  "evidence_count",
  "evidence_digest_sha256",
  "rpc_evidence",
  "watch_binding_sha256",
];
const saturnElWatchRpcEvidenceKeys = [
  "id",
  "stage",
  "method",
  "status_code",
  "request_sha256",
  "response_sha256",
];
const saturnElWatchParametersKeys = [
  "credit_alert_threshold_wei",
  "deposit_pool_surge_threshold_wei",
  "early_unlock_trigger_threshold_wei",
  "cl_approaching_window_s",
  "max_live_el_requests",
];
const saturnElWatchBaselineElKeys = [
  "block_number",
  "block_hash",
  "block_timestamp",
  "block_utc",
  "base_fee_wei",
  "deposit_pool_balance_wei",
  "deposit_pool_excess_wei",
  "reth_exchange_rate_wad",
];
const saturnElWatchCurrentElKeys = [
  "block_number",
  "block_hash",
  "parent_hash",
  "block_timestamp",
  "block_utc",
  "base_fee_wei",
  "deposit_pool_balance_wei",
  "deposit_pool_excess_wei",
  "reth_exchange_rate_wad",
];
const saturnElWatchPriorElKeys = [
  "report_sha256",
  "block_number",
  "block_hash",
  "block_timestamp",
  "block_utc",
  "base_fee_wei",
  "deposit_pool_balance_wei",
  "reth_exchange_rate_wad",
  "el_watch_verdict",
];
const saturnElWatchClContextKeys = [
  "source_schema",
  "report_sha256",
  "beacon_head_slot",
  "beacon_head_epoch",
  "beacon_head_timestamp_s",
  "beacon_head_utc",
  "global_alert_level",
  "watcher_status_verdict",
  "strictly_linked_to_baseline",
];
const saturnElWatchElDeltaKeys = [
  "block_delta",
  "elapsed_block_timestamp_s",
  "base_fee_delta_wei",
  "deposit_pool_delta_wei",
  "reth_exchange_rate_delta_wad",
  "prior_block_delta",
  "prior_elapsed_block_timestamp_s",
  "prior_deposit_pool_delta_wei",
  "prior_reth_exchange_rate_delta_wad",
];
const saturnElWatchMegapoolRowKeys = [
  "megapool",
  "node_address",
  "baseline_watch_status",
  "baseline_exiting_validator_count",
  "baseline_eth_balance_wei",
  "current_eth_balance_wei",
  "balance_delta_wei",
  "prior_eth_balance_wei",
  "prior_balance_delta_wei",
  "early_credit_detected",
  "early_distribution_detected",
  "early_unlock_credit_trigger",
  "cl_lifecycle_state",
  "cl_earliest_unlock_utc_timestamp_s",
  "cl_earliest_unlock_utc",
  "cl_seconds_until_unlock",
  "cl_expected_unlock_eth_wei",
  "cl_alert_level",
  "early_pre_window_activity",
];
const saturnElWatchSummaryKeys = [
  "el_watch_verdict",
  "material_activity_detected",
  "tracked_megapool_count",
  "total_baseline_megapool_balance_wei",
  "total_current_megapool_balance_wei",
  "total_megapool_balance_delta_wei",
  "total_prior_megapool_balance_delta_wei",
  "credited_megapool_count",
  "distributed_megapool_count",
  "early_unlock_credit_trigger_count",
  "early_pre_window_activity_count",
  "deposit_pool_balance_wei",
  "deposit_pool_delta_wei",
  "prior_deposit_pool_delta_wei",
  "deposit_pool_surge_detected",
  "reth_exchange_rate_wad",
  "reth_exchange_rate_delta_wad",
  "cl_joined",
  "cl_window_approaching_or_crossed",
  "earliest_cl_megapool",
  "earliest_cl_unlock_utc_timestamp_s",
  "earliest_cl_unlock_utc",
  "earliest_cl_seconds_until_unlock",
];
const saturnJointWatchCaptureModes = new Set([
  "offline_composition",
  "live_joint_refresh",
]);
const saturnJointWatchVerdicts = new Set([
  "quiet_countdown",
  "horizon_crossed",
  "deposit_pool_surge_observed",
  "validator_state_changed",
  "megapool_balance_activity",
  "imminent_unlock_window",
  "unlocked_shadow_trigger",
]);
const saturnJointWatchClDiffStatuses = new Set([
  "retained",
  "added",
]);
const saturnJointWatchSectionKeys = [
  "available",
  "schema",
  "disclaimer",
  "sequence_index",
  "provenance",
  "parameters",
  "cl_snapshot",
  "el_snapshot",
  "series_origin",
  "prior_joint",
  "rolling_deltas",
  "rolling_history",
  "joint_verdict",
  "material_activity_detected",
  "summary",
  "megapools",
  "rpc_cost_usd_micros",
  "shadow_only",
  "observation_only",
  "execution_eligible",
  "release_permitted",
  "promotion_evaluated",
  "counts_toward_direct_5bps_gate",
  "report_sha256",
];
const saturnJointWatchSectionKeysWithAudit = [
  ...saturnJointWatchSectionKeys,
  "burnable_collateral_audit",
];
const saturnJointWatchProvenanceKeys = [
  "chain_id",
  "rpc_cost_usd_micros",
  "capture_mode",
  "beacon_requests_used",
  "el_requests_used",
  "total_requests_used",
  "beacon_url_redacted",
  "el_rpc_url_redacted",
  "baseline_exit_unlocks_schema",
  "baseline_exit_unlocks_sha256",
  "cl_watcher_schema",
  "cl_watcher_sha256",
  "cl_watcher_file_sha256",
  "cl_capture_mode",
  "el_watch_schema",
  "el_watch_sha256",
  "el_watch_file_sha256",
  "el_capture_mode",
  "prior_joint_watch_schema",
  "prior_joint_watch_sha256",
  "prior_joint_watch_file_sha256",
  "joint_binding_sha256",
];
const saturnJointWatchParametersKeys = [
  "max_history_ticks",
  "max_live_beacon_requests",
  "max_live_el_requests",
  "max_live_joint_total_requests",
  "cl_horizon_alert_thresholds_s",
  "el_credit_alert_threshold_wei",
  "el_deposit_pool_surge_threshold_wei",
  "el_early_unlock_trigger_threshold_wei",
  "el_cl_approaching_window_s",
];
const saturnJointWatchClSnapshotKeys = [
  "report_sha256",
  "baseline_calendar_sha256",
  "current_calendar_sha256",
  "baseline_exit_unlocks_sha256",
  "current_exit_unlocks_sha256",
  "head_slot",
  "head_epoch",
  "head_root",
  "head_timestamp_s",
  "head_utc",
  "head_slot_delta_vs_baseline",
  "elapsed_wall_seconds_vs_baseline",
  "slot_clock_drift_s",
  "global_alert_level",
  "watcher_status_verdict",
  "horizon_crossing_count",
  "validator_transition_count",
  "newly_slashed_validator_count",
  "imminent_unlock_cluster_count",
  "next_recommended_check_seconds",
  "next_recommended_check_timestamp_s",
  "next_recommended_check_utc",
  "source_beacon_requests_used",
];
const saturnJointWatchElSnapshotKeys = [
  "report_sha256",
  "baseline_block_number",
  "baseline_block_hash",
  "block_number",
  "block_hash",
  "parent_hash",
  "block_timestamp",
  "block_utc",
  "block_delta_vs_baseline",
  "elapsed_block_timestamp_s_vs_baseline",
  "base_fee_wei",
  "deposit_pool_balance_wei",
  "deposit_pool_delta_vs_baseline_wei",
  "deposit_pool_surge_detected",
  "reth_exchange_rate_wad",
  "reth_exchange_rate_delta_vs_baseline_wad",
  "el_watch_verdict",
  "credited_megapool_count",
  "distributed_megapool_count",
  "early_unlock_credit_trigger_count",
  "early_pre_window_activity_count",
  "cl_window_approaching_or_crossed",
  "source_el_requests_used",
];
const saturnJointWatchSeriesOriginKeys = [
  "sequence_index",
  "head_slot",
  "head_epoch",
  "head_timestamp_s",
  "head_utc",
  "el_block_number",
  "el_block_hash",
  "el_block_timestamp",
  "el_block_utc",
  "deposit_pool_balance_wei",
  "total_megapool_balance_wei",
  "reth_exchange_rate_wad",
  "cl_watcher_sha256",
  "el_watch_sha256",
];
const saturnJointWatchPriorJointKeys = [
  "report_sha256",
  "sequence_index",
  "head_slot",
  "head_epoch",
  "head_root",
  "head_timestamp_s",
  "head_utc",
  "el_block_number",
  "el_block_hash",
  "el_block_timestamp",
  "el_block_utc",
  "deposit_pool_balance_wei",
  "total_megapool_balance_wei",
  "reth_exchange_rate_wad",
  "joint_verdict",
  "cl_watcher_sha256",
  "el_watch_sha256",
];
const saturnJointWatchRollingDeltasKeys = [
  "tick_head_slot_delta",
  "tick_el_block_delta",
  "tick_elapsed_cl_seconds",
  "tick_elapsed_el_seconds",
  "tick_deposit_pool_delta_wei",
  "tick_megapool_balance_delta_wei",
  "tick_reth_exchange_rate_delta_wad",
  "cumulative_head_slot_delta",
  "cumulative_el_block_delta",
  "cumulative_elapsed_cl_seconds",
  "cumulative_elapsed_el_seconds",
  "cumulative_deposit_pool_delta_wei",
  "cumulative_megapool_balance_delta_wei",
  "cumulative_reth_exchange_rate_delta_wad",
];
const saturnJointWatchHistoryTickKeys = [
  "sequence_index",
  "head_slot",
  "head_utc",
  "el_block_number",
  "deposit_pool_balance_wei",
  "total_megapool_balance_wei",
  "earliest_countdown_s",
  "joint_verdict",
  "cl_watcher_sha256",
  "el_watch_sha256",
];
const saturnJointWatchMegapoolRowKeys = [
  "megapool",
  "node_address",
  "cl_diff_status",
  "lifecycle_state",
  "lifecycle_state_changed",
  "alert_level",
  "exiting_validator_count",
  "slashed_validator_count",
  "validator_transition_count",
  "earliest_unlock_utc_timestamp_s",
  "earliest_unlock_utc",
  "seconds_until_unlock",
  "countdown_delta_s",
  "expected_unlock_eth_wei",
  "crossed_thresholds_s",
  "el_baseline_watch_status",
  "el_baseline_eth_balance_wei",
  "el_current_eth_balance_wei",
  "el_balance_delta_vs_baseline_wei",
  "el_prior_tick_eth_balance_wei",
  "el_balance_delta_vs_prior_tick_wei",
  "el_early_credit_detected",
  "el_early_distribution_detected",
  "el_early_unlock_credit_trigger",
  "early_pre_window_activity",
];
const saturnJointWatchSummaryKeys = [
  "joint_verdict",
  "material_activity_detected",
  "sequence_index",
  "rolling_history_count",
  "tracked_megapool_count",
  "cl_watcher_verdict",
  "el_watch_verdict",
  "deposit_pool_balance_wei",
  "deposit_pool_surge_detected",
  "total_baseline_megapool_balance_wei",
  "total_current_megapool_balance_wei",
  "total_megapool_balance_delta_vs_baseline_wei",
  "tick_deposit_pool_delta_wei",
  "tick_megapool_balance_delta_wei",
  "cumulative_head_slot_delta",
  "cumulative_el_block_delta",
  "cumulative_deposit_pool_delta_wei",
  "cumulative_megapool_balance_delta_wei",
  "credited_megapool_count",
  "distributed_megapool_count",
  "early_unlock_credit_trigger_count",
  "early_pre_window_activity_count",
  "horizon_crossing_count",
  "validator_transition_count",
  "earliest_megapool",
  "earliest_unlock_utc_timestamp_s",
  "earliest_unlock_utc",
  "earliest_countdown_s",
  "next_recommended_check_seconds",
  "next_recommended_check_utc",
];
const liveDepositRegimeSchema = "oasis.reth-live-deposit-regime.v1";
const liveDepositRegimeDepositPoolAddress = "0xdd3f50f8a6cafbe9b31a427582963f465e745af8";
const liveDepositRegimeCaptureModes = new Set([
  "offline_snapshots",
  "live_same_block_multicall3",
]);
const liveDepositRegimeComputeBackends = new Set([
  "rust_compiled_ffi",
  "python_fallback",
]);
const liveDepositRegimeDepositPoolSources = new Set([
  "explicit_parameter",
  "el_balance_watch_report",
  "live_multicall3_get_balance",
]);
const liveDepositRegimeActionabilities = new Set([
  "zero_deposit_pool",
  "unprofitable_at_live_base_fee",
  "profitable_single_tx_ekubo",
  "profitable_single_tx_wsteth",
  "profitable_dual_deep_2tx",
]);
const liveDepositRegimeDeployableWinners = new Set([
  "ekubo_direct_only",
  "wsteth_two_hop_only",
  "dual_deep_sequential_2tx",
  "none_profitable",
]);
const liveDepositRegimeSingleRoutes = new Set([
  "ekubo_direct_only",
  "wsteth_two_hop_only",
  "none_profitable",
]);
const liveDepositRegimeCrossoverRoutes = new Set([
  "ekubo_direct_only",
  "wsteth_two_hop_only",
]);
const liveDepositRegimeEmptyNonAuthFields = [
  "schema",
  "report_sha256",
  "capture_mode",
  "compute_backend",
  "python_parity_verified",
  "deposit_pool_source",
  "deposit_pool_address",
  "capture_requests_used",
  "rpc_cost_usd_micros",
  "block_number",
  "block_hash",
  "block_timestamp",
  "effective_base_fee_wei",
  "pinned_base_fee_wei",
  "exchange_rate_wad",
  "same_block_verified",
  "dynamic_tick_gas_enabled",
  "ekubo_per_crossed_tick_gas",
  "wsteth_per_crossed_tick_gas",
  "ekubo_0d_gas",
  "wsteth_two_hop_0d_gas",
  "sequential_2tx_gas",
  "live_deposit_pool_wei",
  "max_burnable_reth_wei",
  "live_actionability",
  "live_winner",
  "live_net_profit_wei",
  "best_single_tx_route",
  "best_single_tx_net_profit_wei",
  "dual_2tx_net_profit_wei",
  "dual_2tx_gain_vs_best_single_wei",
  "ekubo_breakeven_base_fee_wei",
  "wsteth_breakeven_base_fee_wei",
  "dual_2tx_breakeven_base_fee_wei",
  "breakeven_base_fee_wei",
  "crossover_reference_single_route",
  "dual_vs_single_crossover_base_fee_wei",
  "smallest_profitable_reference_deposit_wei",
  "smallest_dual_2tx_winning_reference_deposit_wei",
  "deposit_size_count",
  "reference_deposit_count",
  "base_fee_count",
  "frontier_cell_count",
  "dual_2tx_winning_frontier_cell_count",
  "ekubo_winning_frontier_cell_count",
  "wsteth_winning_frontier_cell_count",
  "unprofitable_frontier_cell_count",
  "rust_eval_elapsed_us",
  "shadow_only",
  "observation_only",
];
const liveDepositRegimeSectionKeys = [
  "available",
  ...liveDepositRegimeEmptyNonAuthFields,
  "execution_eligible",
  "release_permitted",
  "promotion_evaluated",
  "counts_toward_direct_5bps_gate",
];
const liveDepositRegimeSectionKeysWithMinDualLeg = [
  ...liveDepositRegimeSectionKeys,
  "min_dual_leg_reth_wei",
];
const liveDepositRegimeLowerHash32Pattern = /^0x[0-9a-f]{64}$/;
const liveDepositRegimeZeroHash32 = "0x" + "0".repeat(64);
const liveDepositRegimeUint256Max = (1n << 256n) - 1n;
const liveDepositRegimeWad = 1_000_000_000_000_000_000n;
const burnableCollateralRegimeSchema = "oasis.reth-burnable-collateral-regime.v1";
const burnableCollateralRocketStorageAddress = "0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46";
const burnableCollateralLegacyDepositPoolAddress = "0xdd3f50f8a6cafbe9b31a427582963f465e745af8";
const burnableCollateralRethTokenAddress = "0xae78736cd615f374d3085123a210448e74fc6393";
const burnableCollateralLowerAddrPattern = /^0x[0-9a-f]{40}$/;
const burnableCollateralZeroAddress = "0x" + "0".repeat(40);
const burnableCollateralSources = new Set([
  "explicit_parameters",
  "collateral_snapshot_json",
  "live_rocket_storage_multicall3",
]);
const burnableCollateralActionabilities = new Set([
  "zero_burnable_collateral",
  "unprofitable_at_live_base_fee",
  "profitable_single_tx_ekubo",
  "profitable_single_tx_wsteth",
  "profitable_dual_deep_2tx",
]);
const burnableCollateralRegimeEmptyNonAuthFields = [
  "schema",
  "report_sha256",
  "capture_mode",
  "compute_backend",
  "python_parity_verified",
  "collateral_source",
  "capture_requests_used",
  "rpc_cost_usd_micros",
  "block_number",
  "block_hash",
  "block_timestamp",
  "effective_base_fee_wei",
  "pinned_base_fee_wei",
  "exchange_rate_wad",
  "same_block_verified",
  "dynamic_tick_gas_enabled",
  "ekubo_per_crossed_tick_gas",
  "wsteth_per_crossed_tick_gas",
  "ekubo_0d_gas",
  "wsteth_two_hop_0d_gas",
  "sequential_2tx_gas",
  "rocket_storage_address",
  "resolved_deposit_pool_address",
  "legacy_deposit_pool_address",
  "deposit_pool_upgraded_from_legacy",
  "reth_token_address",
  "reth_contract_eth_balance_wei",
  "deposit_pool_balance_wei",
  "deposit_pool_excess_balance_wei",
  "deposit_pool_node_balance_wei",
  "reth_total_collateral_wei",
  "conservation_verified",
  "queue_locked_deposit_pool_wei",
  "immediately_burnable_eth_wei",
  "legacy_deposit_pool_excess_balance_wei",
  "legacy_excess_phantom_wei",
  "max_burnable_reth_wei",
  "immediate_actionability",
  "live_winner",
  "live_net_profit_wei",
  "best_single_tx_route",
  "best_single_tx_net_profit_wei",
  "dual_2tx_net_profit_wei",
  "dual_2tx_gain_vs_best_single_wei",
  "ekubo_breakeven_base_fee_wei",
  "wsteth_breakeven_base_fee_wei",
  "dual_2tx_breakeven_base_fee_wei",
  "breakeven_base_fee_wei",
  "crossover_reference_single_route",
  "dual_vs_single_crossover_base_fee_wei",
  "smallest_profitable_megapool_inflow_wei",
  "smallest_dual_2tx_winning_megapool_inflow_wei",
  "phantom_liquidity_trap_detected",
  "phantom_profit_overstatement_wei",
  "legacy_stale_address_phantom_detected",
  "naive_deposit_pool_winner",
  "naive_deposit_pool_net_profit_wei",
  "naive_deposit_pool_breakeven_base_fee_wei",
  "naive_deposit_pool_dual_vs_single_crossover_base_fee_wei",
  "size_count",
  "reference_megapool_inflow_count",
  "base_fee_count",
  "frontier_cell_count",
  "dual_2tx_winning_frontier_cell_count",
  "ekubo_winning_frontier_cell_count",
  "wsteth_winning_frontier_cell_count",
  "unprofitable_frontier_cell_count",
  "rust_eval_elapsed_us",
  "shadow_only",
  "observation_only",
];
const burnableCollateralRegimeSectionKeys = [
  "available",
  ...burnableCollateralRegimeEmptyNonAuthFields,
  "execution_eligible",
  "release_permitted",
  "promotion_evaluated",
  "counts_toward_direct_5bps_gate",
];
const burnableCollateralRegimeSectionKeysWithMinDualLeg = [
  ...burnableCollateralRegimeSectionKeys,
  "min_dual_leg_reth_wei",
];
const maxMinDualLegRethWei = 100n * 10n ** 18n;
const saturnExitSettlementForecastSchema = "oasis.reth-saturn-exit-settlement-forecast.v1";
const saturnExitSettlementForecastCaptureModes = new Set([
  "offline_snapshot",
  "live_el_probe",
]);
const saturnExitSettlementForecastAbiVersions = new Set([
  "v1.4_6arg",
  "upgraded_check_v141_gloas_abi",
]);
const saturnExitSettlementForecastLiveRequests = 3;
const saturnExitSettlementForecastEpochSeconds = 384;
const saturnExitSettlementForecastMaxDelayEpochs = 1_000_000;
const saturnExitSettlementForecastMaxDissolveSeconds = 3_153_600_000;
const saturnExitSettlementForecastMaxMegapools = 256;
const saturnExitSettlementForecastMaxValidatorsPerMp = 10_000;
const saturnExitSettlementForecastValDepositWei = 32n * 1_000_000_000_000_000_000n;
const canonicalUtcStrPattern = /^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$/;
const saturnExitSettlementForecastEmptyNonAuthFields = [
  "schema",
  "report_sha256",
  "forecast_binding_sha256",
  "capture_mode",
  "block_number",
  "block_hash",
  "abi_version",
  "el_requests_used",
  "rpc_cost_usd_micros",
  "target_collateral_rate_wad",
  "target_collateral_eth_wei",
  "reth_contract_eth_balance_wei",
  "deposit_pool_excess_balance_wei",
  "immediately_burnable_eth_wei",
  "collateral_shortfall_eth_wei",
  "reth_total_collateral_conservation_verified",
  "buffer_accepts_direct_retention",
  "deposit_pool_balance_wei",
  "deposit_pool_node_balance_wei",
  "minipool_queue_effective_capacity_wei",
  "requested_total_wei",
  "queue_total_demand_wei",
  "queue_deficit_to_excess_wei",
  "deposit_pool_excess_identity_verified",
  "deposit_pool_is_queue_locked",
  "tracked_megapool_count",
  "megapools_with_exiting_validators",
  "total_active_validator_count",
  "total_exiting_validator_count",
  "total_locked_validator_count",
  "total_exiting_to_user_eth_wei",
  "total_exiting_to_node_eth_wei",
  "total_exiting_debt_repaid_eth_wei",
  "aggregate_retained_burnable_eth_wei",
  "aggregate_swept_to_deposit_pool_eth_wei",
  "remaining_collateral_shortfall_after_exits_wei",
  "aggregate_bypasses_deposit_pool_queue",
  "dual_deep_2tx_zone_megapool_count",
  "ekubo_direct_zone_megapool_count",
  "below_min_profitable_megapool_count",
  "no_exclusive_window_epochs",
  "no_exclusive_window_seconds",
  "shortfall_delay_epochs",
  "time_before_dissolve_seconds",
  "earliest_cl_megapool",
  "earliest_cl_unlock_utc",
  "earliest_cl_seconds_until_unlock",
  "shadow_only",
  "observation_only",
];
const saturnExitSettlementForecastSectionKeys = [
  "available",
  ...saturnExitSettlementForecastEmptyNonAuthFields,
  "execution_eligible",
  "release_permitted",
  "promotion_evaluated",
  "counts_toward_direct_5bps_gate",
];
const saturnExitSettlementForecastSectionKeySet = new Set(saturnExitSettlementForecastSectionKeys);
const curveVenuesProbeSchema = "oasis.reth-curve-venues-probe.v1";
const curveVenuesProbeModes = new Set(["offline_snapshot", "live_el_probe"]);
const curveVenuesProbePoolCount = 4;
const curveVenuesProbeEip170MarginBytes = 2_429;
const curveVenuesProbeEdgeBpsMin = -10_000;
const curveVenuesProbeEdgeBpsMax = 10_000_000;
const curveVenuesProbeDirectPoolKeys = new Set([
  "curve_weth_reth_ng",
  "curve_weth_reth_crypto",
]);
const curveVenuesProbeWstethPoolKeys = new Set([
  "curve_reth_wsteth_stable",
  "curve_wsteth_reth_crypto",
]);
const curveVenuesProbeCanonicalOrder = {
  curve_weth_reth_ng: 0,
  curve_weth_reth_crypto: 1,
  curve_reth_wsteth_stable: 2,
  curve_wsteth_reth_crypto: 3,
};
const curveVenuesProbeVerdicts = new Set([
  "keep_ekubo_univ4_only",
  "evaluate_curve_direct_adapter",
  "evaluate_curve_wsteth_second_leg_adapter",
  "evaluate_both_curve_adapters",
]);
const curveVenuesProbeEmptyNonAuthFields = [
  "status",
  "schema",
  "report_sha256",
  "source_file_sha256",
  "block_number",
  "block_hash",
  "probe_mode",
  "rpc_requests_used",
  "pool_count",
  "verified_pool_count",
  "total_reth_reserve_wei",
  "total_tvl_eth_wei",
  "adapter_verdict",
  "best_direct_pool_key",
  "best_direct_edge_bps",
  "best_wsteth_pool_key",
  "best_wsteth_edge_bps",
  "qualifying_pool_keys",
  "eip170_remaining_bytes",
  "rpc_cost_usd_micros",
  "shadow_only",
  "observation_only",
];
const curveVenuesProbeSectionKeys = [
  "available",
  ...curveVenuesProbeEmptyNonAuthFields,
  "execution_eligible",
  "release_permitted",
  "promotion_evaluated",
  "counts_toward_direct_5bps_gate",
];
const curveVenuesProbeSectionKeySet = new Set(curveVenuesProbeSectionKeys);
const dualDeepCrossoverSweepSchema = "oasis.reth-dual-deep-2tx-crossover-sweep.v1";
const dualDeepCrossoverSweepCaptureModes = new Set([
  "offline_snapshots",
  "live_same_block_multicall3",
]);
const dualDeepCrossoverSweepMinSurges = 2;
const dualDeepCrossoverSweepMaxSurges = 16;
const dualDeepCrossoverSweepEmptyNonAuthFields = [
  "status",
  "schema",
  "report_sha256",
  "source_file_sha256",
  "block_number",
  "block_hash",
  "sweep_capture_mode",
  "total_rpc_requests_used",
  "osaka_drill_invocations",
  "surge_count",
  "min_surge_eth_wei",
  "max_surge_eth_wei",
  "effective_base_fee_wei",
  "concentrate_bribe_on_final_tx",
  "crossover_detected",
  "highest_single_tx_surge_eth_wei",
  "lowest_dual_2tx_surge_eth_wei",
  "monotonic_crossover",
  "max_dual_2tx_gain_wei",
  "max_final_tx_bribe_share_bps",
  "osaka_parity_evaluated",
  "all_osaka_winner_agreed",
  "max_osaka_drift_bps",
  "all_safety_invariants_passed",
  "rpc_cost_usd_micros",
  "shadow_only",
  "unsigned_only",
  "raw_signed_tx_present",
  "broadcast_attempted",
];
const dualDeepCrossoverSweepSectionKeys = [
  "available",
  ...dualDeepCrossoverSweepEmptyNonAuthFields,
  "execution_eligible",
  "release_permitted",
  "promotion_evaluated",
  "counts_toward_direct_5bps_gate",
];
const dualDeepCrossoverSweepSectionKeySet = new Set(dualDeepCrossoverSweepSectionKeys);
const triDeepCurveEvalSchema = "oasis.reth-tri-deep-curve-eval.v1";
const triDeepCurveEvalEip170MaxBytes = 24_576;
const triDeepCurveEvalVerdicts = new Set([
  "keep_ekubo_univ4_2tx_only",
  "consider_curve_2tx_swap_in_future",
  "consider_curve_3tx_adapter_after_fluid_firsthop",
  "evaluate_curve_adapter_bytecode_budget",
]);
const triDeepCurveEvalEmptyNonAuthFields = [
  "status",
  "schema",
  "report_sha256",
  "eval_binding_sha256",
  "source_file_sha256",
  "cl_probe_block_number",
  "wsteth_pools_block_number",
  "curve_venues_block_number",
  "same_block_all_three",
  "block_drift_curve_vs_cl",
  "target_curve_pool_key",
  "total_cells",
  "incumbent_win_count",
  "candidate_b_win_count",
  "candidate_c_win_count",
  "none_profitable_count",
  "cells_any_curve_beats_incumbent",
  "max_best_curve_gain_vs_incumbent_wei",
  "max_best_curve_gain_bps_of_incumbent",
  "max_shared_first_hop_marginal_slippage_wei",
  "qualifying_max_c_unshared_potential_wei",
  "curve_adapter_contract_verdict",
  "eip170_executor_remaining_bytes",
  "projected_post_adapter_margin_bytes",
  "rpc_cost_usd_micros",
  "shadow_only",
  "observation_only",
];
const triDeepCurveEvalSectionKeys = [
  "available",
  ...triDeepCurveEvalEmptyNonAuthFields,
  "execution_eligible",
  "release_permitted",
  "promotion_evaluated",
  "counts_toward_direct_5bps_gate",
];
const triDeepCurveEvalSectionKeySet = new Set(triDeepCurveEvalSectionKeys);
const fluidWstethProbeSchema = "oasis.reth-fluid-wsteth-probe.v1";
const fluidWstethProbeCaptureModes = new Set(["offline_snapshot", "live_el_probe"]);
const fluidWstethProbePoolKey = "fluid_wsteth_eth_dex1";
const fluidWstethProbePoolAddress = "0x0b1a513ee24972daef112bc777a5610d4325c9e7";
const fluidWstethProbeEip170MarginBytes = 2_429;
const fluidWstethProbeMinLadder = 1;
const fluidWstethProbeMaxLadder = 16;
const fluidWstethProbeMaxSizeEth = 10_000;
const fluidWstethProbePipsScale = 1_000_000;
const fluidWstethProbeImpactMin = -1_000_000_000;
const fluidWstethProbeImpactMax = 10_000_000;
const fluidWstethProbeVerdicts = new Set([
  "keep_ekubo_first_hop_only",
  "evaluate_fluid_first_hop_for_multi_exit_surges",
  "evaluate_fluid_first_hop_immediately",
]);
const fluidWstethProbeEmptyNonAuthFields = [
  "status",
  "schema",
  "report_sha256",
  "probe_binding_sha256",
  "source_file_sha256",
  "block_number",
  "block_hash",
  "capture_mode",
  "el_requests_used",
  "pool_key",
  "pool_address",
  "fee_pips",
  "total_available_wsteth_wei",
  "total_available_eth_wei",
  "ladder_count",
  "fluid_quotable_count",
  "ekubo_baseline_available",
  "crossover_size_eth",
  "crossover_size_gross_eth",
  "ekubo_depth_cliff_sizes_eth",
  "max_size_fluid_price_impact_vs_1eth_millibps",
  "first_hop_adapter_verdict",
  "eip170_executor_remaining_bytes",
  "rpc_cost_usd_micros",
  "shadow_only",
  "observation_only",
];
const fluidWstethProbeSectionKeys = [
  "available",
  ...fluidWstethProbeEmptyNonAuthFields,
  "execution_eligible",
  "release_permitted",
  "promotion_evaluated",
  "counts_toward_direct_5bps_gate",
];
const fluidWstethProbeSectionKeySet = new Set(fluidWstethProbeSectionKeys);
const triDeepFluidDisjointSchema = "oasis.reth-tri-deep-fluid-disjoint.v1";
const triDeepFluidDisjointCaptureModes = new Set(["offline_four_artifacts", "live_same_block"]);
const triDeepFluidDisjointEip170MaxBytes = 24_576;
const triDeepFluidDisjointVerdicts = new Set([
  "keep_dual_deep_2tx_only",
  "monolithic_curve_only_without_fluid",
  "evaluate_companion_tx3_fluid_curve_executor",
  "evaluate_monolithic_if_margin_expanded",
]);
const triDeepFluidDisjointEmptyNonAuthFields = [
  "status",
  "schema",
  "report_sha256",
  "eval_binding_sha256",
  "source_file_sha256",
  "capture_mode",
  "rpc_requests_used",
  "cl_probe_block_number",
  "same_block_all_four",
  "max_block_drift",
  "candidate_d_disjoint_pools_verified",
  "candidate_d_unique_pool_count",
  "candidate_d_shared_pool_count",
  "total_cells",
  "incumbent_win_count",
  "candidate_b_win_count",
  "candidate_c_win_count",
  "candidate_d_win_count",
  "none_profitable_count",
  "cells_candidate_d_beats_incumbent",
  "cells_candidate_d_beats_candidate_c",
  "max_candidate_d_gain_vs_incumbent_wei",
  "max_candidate_d_gain_vs_incumbent_bps",
  "max_candidate_d_gain_vs_candidate_c_wei",
  "max_shared_first_hop_slippage_wei",
  "eip170_architecture_verdict",
  "monolithic_post_margin_bytes",
  "companion_post_margin_bytes",
  "rpc_cost_usd_micros",
  "shadow_only",
  "observation_only",
];
const triDeepFluidDisjointSectionKeys = [
  "available",
  ...triDeepFluidDisjointEmptyNonAuthFields,
  "execution_eligible",
  "release_permitted",
  "promotion_evaluated",
  "counts_toward_direct_5bps_gate",
];
const triDeepFluidDisjointSectionKeySet = new Set(triDeepFluidDisjointSectionKeys);
const triDeep3TxShadowBundleSchema = "oasis.reth-tri-deep-3tx-shadow-bundle.v1";
const triDeep3TxArchModes = new Set(["tri_deep_fluid_disjoint_3tx", "tri_deep_shared_ekubo_3tx"]);
const triDeep3TxBribePolicies = new Set(["proportional_net_profit", "reverse_waterfall_final_tx"]);
const triDeep3TxMaxBuilders = 4;
const triDeep3TxShadowBundleEmptyNonAuthFields = [
  "status",
  "schema",
  "report_sha256",
  "spec_sha256",
  "source_file_sha256",
  "architecture_mode",
  "bribe_policy",
  "builder_count",
  "tx_count",
  "all_legs_pool_disjoint",
  "unique_pool_count",
  "pool_overlap_count",
  "self_bid_collisions_admitted",
  "sequential_depletion_accounted",
  "combined_net_before_bribe_wei",
  "total_policy_bribe_wei",
  "combined_net_profit_after_bribe_wei",
  "final_tx3_bribe_share_bps",
  "bribe_concentration_lift_bps",
  "fluid_disjoint_net_gain_vs_shared_wei",
  "total_gas_used",
  "rpc_cost_usd_micros",
  "shadow_only",
  "observation_only",
  "unsigned_only",
  "raw_signed_tx_present",
  "broadcast_attempted",
];
const triDeep3TxShadowBundleSectionKeys = [
  "available",
  ...triDeep3TxShadowBundleEmptyNonAuthFields,
  "execution_eligible",
  "release_permitted",
  "promotion_evaluated",
  "counts_toward_direct_5bps_gate",
];
const triDeep3TxShadowBundleSectionKeySet = new Set(triDeep3TxShadowBundleSectionKeys);
const triDeepFluidMonitorSchema = "oasis.reth-tri-deep-fluid-disjoint-monitor.v1";
const triDeepFluidMonitorCaptureModes = new Set([
  "offline_eval_reports",
  "live_multi_block",
  "mixed_offline_and_live",
]);
const triDeepFluidMonitorRecommendations = new Set([
  "insufficient_samples_continue_shadow",
  "prioritize_companion_tx3_fluid_curve_executor",
  "prioritize_monolithic_curve_only_first",
  "hold_dual_deep_2tx_incumbent",
]);
const triDeepFluidMonitorMinSamples = 1;
const triDeepFluidMonitorMaxSamples = 64;
const triDeepFluidMonitorEmptyNonAuthFields = [
  "status",
  "schema",
  "report_sha256",
  "monitor_binding_sha256",
  "source_file_sha256",
  "monitor_capture_mode",
  "total_monitor_rpc_requests_used",
  "sample_count",
  "same_block_sample_count",
  "cross_block_sample_count",
  "first_block_number",
  "last_block_number",
  "block_span",
  "max_observed_block_drift",
  "rolling_architecture_recommendation",
  "monolithic_curve_only_same_block_count",
  "monolithic_curve_only_same_block_rate_bps",
  "companion_tx3_same_block_count",
  "companion_tx3_same_block_rate_bps",
  "ekubo_hit_tick_cap_same_block_count",
  "ekubo_hit_tick_cap_same_block_rate_bps",
  "samples_candidate_d_beats_c_count",
  "samples_candidate_d_beats_c_rate_bps",
  "ekubo_capacity_median_wsteth_wei",
  "fluid_available_median_wsteth_wei",
  "curve_reth_reserve_median_wei",
  "candidate_c_gain_median_wei",
  "candidate_d_gain_median_wei",
  "candidate_d_vs_c_gain_median_wei",
  "all_same_block_all_four",
  "rpc_cost_usd_micros",
  "shadow_only",
  "observation_only",
];
const triDeepFluidMonitorSectionKeys = [
  "available",
  ...triDeepFluidMonitorEmptyNonAuthFields,
  "execution_eligible",
  "release_permitted",
  "promotion_evaluated",
  "counts_toward_direct_5bps_gate",
];
const triDeepFluidMonitorSectionKeySet = new Set(triDeepFluidMonitorSectionKeys);
const curveOsakaGasDrillSchema = "oasis.reth-curve-osaka-gas-drill.v1";
const curveOsakaGasDrillCaptureModes = new Set([
  "live_osaka_fork",
  "offline_fixture",
]);
const curveOsakaGasDrillHardforks = new Set(["osaka", "prague", "cancun"]);
const curveOsakaGasDrillVerdicts = new Set([
  "conservative_470k_has_headroom",
  "conservative_470k_calibrated_exact",
  "raise_gas_assumption_above_470k",
]);
const curveOsakaGasDrillZeroHash32 = "0x" + "0".repeat(64);
const curveOsakaGasDrillMinSizes = 1;
const curveOsakaGasDrillMaxSizes = 16;
const curveOsakaGasDrillMinReceiptGas = 21_000n;
const curveOsakaGasDrillMaxReceiptGas = 16_777_216n;
const curveOsakaGasDrillMaxOverheadGas = 1_000_000n;
const curveOsakaGasDrillBaselineGas = 470_000n;
const curveOsakaGasDrillBufferStep = 5_000n;
const curveOsakaGasDrillParityTolBps = 1n;
const curveOsakaGasDrillEmptyNonAuthFields = [
  "status",
  "schema",
  "report_sha256",
  "source_file_sha256",
  "capture_mode",
  "fork_block_number",
  "fork_block_hash",
  "hardfork",
  "size_count",
  "executed_size_count",
  "failed_size_count",
  "all_sizes_executed",
  "all_exact_0wei_parity",
  "all_within_1bps_parity",
  "all_burn_eth_parity_0wei",
  "all_probe_get_dy_match_0wei",
  "all_offline_lower_bound_conservative",
  "max_abs_evm_vs_get_dy_drift_wei",
  "max_evm_vs_get_dy_drift_bps",
  "median_curve_exchange_gas",
  "max_curve_exchange_gas",
  "median_reth_burn_gas",
  "ekubo_first_hop_overhead_gas",
  "median_calibrated_curve_tx_total_gas",
  "max_calibrated_curve_tx_total_gas",
  "conservative_baseline_gas",
  "recommended_calibrated_curve_tx_base_gas",
  "gas_calibration_verdict",
  "delta_vs_470k_gas",
  "rpc_cost_usd_micros",
  "shadow_only",
  "observation_only",
  "local_fork_only",
];
const curveOsakaGasDrillSectionKeys = [
  "available",
  ...curveOsakaGasDrillEmptyNonAuthFields,
  "execution_eligible",
  "release_permitted",
  "promotion_evaluated",
  "counts_toward_direct_5bps_gate",
];
const curveOsakaGasDrillSectionKeySet = new Set(curveOsakaGasDrillSectionKeys);

const curveAdapterEip170AuditSchema = "oasis.reth-curve-adapter-eip170-audit.v1";
const curveAdapterEip170LimitBytes = 24_576n;
const curveAdapterEip3860LimitBytes = 49_152n;
const curveAdapterMinComponentBytes = 7n;
const curveAdapterMaxBudgetBytes = 1_200n;
const curveAdapterSelectorHex = "0xbb890557";
const curveAdapterPackedCalldataBytes = 146n;
const curveAdapterCalldataBytesSaved = 210n;
const curveAdapterValidReadiness = new Set([
  "ready_for_isolated_anvil_prototype",
  "defer_to_companion_tx3_design",
  "hold_pending_multiblock_evidence",
]);
const curveAdapterValidReasons = new Set([
  "eip170_safe_headroom_and_multiblock_monolithic_curve_consensus",
  "eip170_safe_margin_floor_breached",
  "monitor_recommends_companion_tx3_fluid_curve_executor",
  "monitor_report_absent",
  "monitor_same_block_sample_count_below_minimum_floor",
  "monitor_recommends_insufficient_samples_continue_shadow",
  "monitor_recommends_hold_dual_deep_2tx_incumbent",
]);
const curveAdapterHoldMonitorReasons = new Set([
  "monitor_same_block_sample_count_below_minimum_floor",
  "monitor_recommends_insufficient_samples_continue_shadow",
  "monitor_recommends_hold_dual_deep_2tx_incumbent",
]);
const curveAdapterEip170AuditEmptyNonAuthFields = [
  "status",
  "schema",
  "report_sha256",
  "source_file_sha256",
  "runtime_bytecode_bytes",
  "eip170_limit_bytes",
  "remaining_eip170_margin_bytes",
  "within_eip170_limit",
  "creation_bytecode_bytes",
  "eip3860_initcode_limit_bytes",
  "remaining_eip3860_margin_bytes",
  "within_eip3860_limit",
  "runtime_bytecode_keccak256",
  "estimated_curve_adapter_bytes",
  "safe_margin_floor_bytes",
  "projected_runtime_bytes",
  "projected_remaining_margin_bytes",
  "fits_within_eip170_safely",
  "selector_hex",
  "packed_calldata_bytes",
  "calldata_bytes_saved_vs_standard_abi",
  "selector_non_collision_verified",
  "eip2028_calldata_gas",
  "eip7623_calldata_floor_gas",
  "monitor_provided",
  "monitor_verified",
  "monitor_report_sha256",
  "contract_prototype_readiness",
  "readiness_reason",
  "safety_invariants_all_passed",
  "contract_modified",
  "rpc_requests_used",
  "rpc_cost_usd_micros",
  "shadow_only",
  "observation_only",
];
const curveAdapterEip170AuditSectionKeys = [
  "available",
  ...curveAdapterEip170AuditEmptyNonAuthFields,
  "execution_eligible",
  "release_permitted",
  "promotion_evaluated",
  "counts_toward_direct_5bps_gate",
];
const curveAdapterEip170AuditSectionKeySet = new Set(curveAdapterEip170AuditSectionKeys);
const read = path => apiGet(path, { fresh: true, quiet: true });
let generation = 0;
let expiryTimer;

function isPlainObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function isNonNegSafeInt(value) {
  return Number.isSafeInteger(value) && value >= 0;
}

function isPosSafeInt(value) {
  return Number.isSafeInteger(value) && value >= 1;
}

function isUintStr(value) {
  return typeof value === "string" && uintStrPattern.test(value);
}

function isPosUintStr(value) {
  return typeof value === "string" && posUintStrPattern.test(value);
}

function isSignedIntStr(value) {
  return typeof value === "string" && signedIntStrPattern.test(value);
}

function floorDivBigInt(num, den) {
  const q = num / den;
  const r = num % den;
  return r < 0n ? q - 1n : q;
}

function isNonNegIntOrUintStr(value) {
  return isNonNegSafeInt(value) || isUintStr(value);
}

function isPosIntOrUintStr(value) {
  return isPosSafeInt(value) || (typeof value === "string" && posUintStrPattern.test(value));
}

function isSignedIntOrIntStr(value) {
  return Number.isSafeInteger(value) || isSignedIntStr(value);
}

function hasUnlockedNestedAuthority(value) {
  if (Array.isArray(value)) return value.some(hasUnlockedNestedAuthority);
  if (!isPlainObject(value)) return false;
  for (const flag of [
    "execution_eligible",
    "release_permitted",
    "promotion_evaluated",
    "counts_toward_direct_5bps_gate",
  ]) {
    if (Object.hasOwn(value, flag) && value[flag] !== false) return true;
  }
  return Object.values(value).some(hasUnlockedNestedAuthority);
}

function hasExactKeys(obj, keys) {
  return isPlainObject(obj) &&
    Object.keys(obj).length === keys.length &&
    keys.every(key => Object.hasOwn(obj, key));
}

function bigintGcd(a, b) {
  let x = a < 0n ? -a : a;
  let y = b < 0n ? -b : b;
  while (y !== 0n) {
    const t = x % y;
    x = y;
    y = t;
  }
  return x;
}

function closeoutShareBpsOrNull(count, total) {
  return total <= 0 ? null : Math.floor((count * 10_000) / total);
}

function inflowShareBps(count, total) {
  return total <= 0 ? 0 : Math.floor((count * 10_000) / total);
}

function inflowWeiShareBps(wei, totalWei) {
  return totalWei <= 0n ? 0 : Number((wei * 10_000n) / totalWei);
}

function formatWeiToEth6(weiStr) {
  const wei = BigInt(weiStr);
  const whole = wei / 1_000_000_000_000_000_000n;
  const frac = ((wei % 1_000_000_000_000_000_000n) / 1_000_000_000_000n)
    .toString()
    .padStart(6, "0");
  return `${whole.toString()}.${frac}`;
}

function formatWeiToEth6Grouped(weiStr) {
  const wei = BigInt(weiStr);
  const whole = wei / 1_000_000_000_000_000_000n;
  const frac = ((wei % 1_000_000_000_000_000_000n) / 1_000_000_000_000n)
    .toString()
    .padStart(6, "0");
  return `${fmtInt(whole.toString())}.${frac}`;
}

function formatWadPct2(wadStr) {
  const bps = (BigInt(wadStr) * 10_000n) / liveDepositRegimeWad;
  const whole = bps / 100n;
  const frac = (bps % 100n).toString().padStart(2, "0");
  return `${whole.toString()}.${frac}%`;
}

function formatNoExclusiveDuration(secs) {
  if (secs > 0 && secs % 86_400 === 0) {
    return `${fmtInt(secs / 86_400)}d`;
  }
  return formatCountdownSeconds(secs);
}

function formatSignedBps(bps) {
  if (bps === null || bps === undefined) return "n/a";
  return bps > 0 ? `+${fmtInt(bps)} bps` : `${fmtInt(bps)} bps`;
}

function formatSurgeWeiToEth(weiStr) {
  const wei = BigInt(weiStr);
  const scale = 1_000_000_000_000_000_000n;
  const whole = wei / scale;
  const rem = wei % scale;
  if (rem === 0n) return `${fmtInt(whole.toString())} ETH`;
  const frac = rem.toString().padStart(18, "0").replace(/0+$/, "");
  return `${fmtInt(whole.toString())}.${frac} ETH`;
}

function formatBpsPct2(bps) {
  const whole = Math.trunc(bps / 100);
  const frac = String(bps % 100).padStart(2, "0");
  return `${whole}.${frac}%`;
}

function formatCurveAdapterVerdictLabel(verdict) {
  if (verdict === "keep_ekubo_univ4_only") return "KEEP EKUBO/UNIV4 ONLY";
  if (verdict === "evaluate_curve_direct_adapter") return "EVALUATE CURVE DIRECT";
  if (verdict === "evaluate_curve_wsteth_second_leg_adapter") {
    return "EVALUATE CURVE WSTETH 2ND-LEG";
  }
  if (verdict === "evaluate_both_curve_adapters") return "EVALUATE BOTH CURVE ADAPTERS";
  return verdict;
}

function formatWeiToEth2Grouped(weiStr) {
  const wei = BigInt(weiStr);
  const whole = wei / 1_000_000_000_000_000_000n;
  const frac = ((wei % 1_000_000_000_000_000_000n) / 10_000_000_000_000_000n)
    .toString()
    .padStart(2, "0");
  return `${fmtInt(whole.toString())}.${frac}`;
}

function formatSignedMillibps(mbps) {
  if (mbps === null || mbps === undefined) return "n/a";
  const val = BigInt(mbps);
  const sign = val < 0n ? "-" : val > 0n ? "+" : "";
  const mag = val < 0n ? -val : val;
  const whole = mag / 1_000n;
  const frac = (mag % 1_000n).toString().padStart(3, "0");
  return `${sign}${fmtInt(whole.toString())}.${frac} bps`;
}

function formatFeePipsToBps2(feePips) {
  const val = BigInt(feePips);
  const whole = val / 100n;
  const frac = (val % 100n).toString().padStart(2, "0");
  return `${fmtInt(whole.toString())}.${frac} bps`;
}

function formatTriDeepCurveVerdictLabel(verdict) {
  if (verdict === "keep_ekubo_univ4_2tx_only") return "KEEP EKUBO/UNIV4 2-TX ONLY";
  if (verdict === "consider_curve_2tx_swap_in_future") return "CONSIDER CURVE 2-TX SWAP";
  if (verdict === "consider_curve_3tx_adapter_after_fluid_firsthop") {
    return "CONSIDER CURVE 3-TX AFTER FLUID 1ST-HOP";
  }
  if (verdict === "evaluate_curve_adapter_bytecode_budget") {
    return "EVALUATE CURVE ADAPTER BYTECODE";
  }
  return verdict;
}

function formatFluidFirstHopVerdictLabel(verdict) {
  if (verdict === "keep_ekubo_first_hop_only") return "KEEP EKUBO 1ST-HOP ONLY";
  if (verdict === "evaluate_fluid_first_hop_for_multi_exit_surges") {
    return "EVALUATE FLUID 1ST-HOP (MULTI-EXIT SURGES)";
  }
  if (verdict === "evaluate_fluid_first_hop_immediately") {
    return "EVALUATE FLUID 1ST-HOP IMMEDIATELY";
  }
  return verdict;
}

function formatTriDeepFluidDisjointVerdictLabel(verdict) {
  if (verdict === "keep_dual_deep_2tx_only") return "KEEP DUAL-DEEP 2-TX ONLY";
  if (verdict === "monolithic_curve_only_without_fluid") {
    return "MONOLITHIC CURVE-ONLY (NO FLUID)";
  }
  if (verdict === "evaluate_companion_tx3_fluid_curve_executor") {
    return "EVALUATE COMPANION-TX3 FLUID+CURVE";
  }
  if (verdict === "evaluate_monolithic_if_margin_expanded") {
    return "EVALUATE MONOLITHIC (MARGIN EXPANDED)";
  }
  return verdict;
}

function formatTriDeep3TxArchModeLabel(mode) {
  if (mode === "tri_deep_fluid_disjoint_3tx") return "5-POOL FLUID DISJOINT 3-TX";
  if (mode === "tri_deep_shared_ekubo_3tx") return "4-POOL SHARED EKUBO 3-TX";
  return mode;
}

function formatTriDeep3TxBribePolicyLabel(policy) {
  if (policy === "reverse_waterfall_final_tx") return "REVERSE-WATERFALL FINAL-TX3";
  if (policy === "proportional_net_profit") return "PROPORTIONAL NET-PROFIT";
  return policy;
}

function formatTriDeepFluidMonitorRecLabel(rec) {
  if (rec === "insufficient_samples_continue_shadow") {
    return "INSUFFICIENT SAMPLES (CONTINUE SHADOW)";
  }
  if (rec === "prioritize_companion_tx3_fluid_curve_executor") {
    return "PRIORITIZE COMPANION-TX3 FLUID+CURVE";
  }
  if (rec === "prioritize_monolithic_curve_only_first") {
    return "PRIORITIZE MONOLITHIC CURVE-ONLY FIRST";
  }
  if (rec === "hold_dual_deep_2tx_incumbent") {
    return "HOLD DUAL-DEEP 2-TX INCUMBENT";
  }
  return rec;
}

function formatCurveOsakaGasVerdictLabel(verdict) {
  if (verdict === "conservative_470k_has_headroom") {
    return "470K HAS HEADROOM";
  }
  if (verdict === "conservative_470k_calibrated_exact") {
    return "470K CALIBRATED EXACT";
  }
  if (verdict === "raise_gas_assumption_above_470k") {
    return "RAISE GAS ABOVE 470K";
  }
  return verdict;
}

function formatCurveAdapterReadinessLabel(readiness) {
  if (readiness === "ready_for_isolated_anvil_prototype") {
    return "READY FOR ISOLATED ANVIL PROTOTYPE";
  }
  if (readiness === "defer_to_companion_tx3_design") {
    return "DEFER TO COMPANION-TX3 DESIGN";
  }
  if (readiness === "hold_pending_multiblock_evidence") {
    return "HOLD PENDING MULTIBLOCK EVIDENCE";
  }
  return readiness;
}

function formatSignedInt(value) {
  if (!Number.isSafeInteger(value)) return String(value ?? "–");
  return value > 0 ? `+${fmtInt(value)}` : fmtInt(value);
}

function isCanonicalUtcStr(value) {
  if (typeof value !== "string" || !canonicalUtcStrPattern.test(value)) return false;
  const ms = Date.parse(value);
  return Number.isFinite(ms) && new Date(ms).toISOString().replace(".000Z", "Z") === value;
}

function formatWeiExactOrEth6(weiStr) {
  const wei = BigInt(weiStr);
  if (wei < 1_000_000_000_000n) {
    return `${fmtInt(wei.toString())} wei`;
  }
  return `${formatWeiToEth6(weiStr)} ETH`;
}

function formatWeiExactOrReth6(weiStr) {
  const wei = BigInt(weiStr);
  if (wei < 1_000_000_000_000n) {
    return `${fmtInt(wei.toString())} wei`;
  }
  return `${formatWeiToEth6(weiStr)} rETH`;
}

function formatSignedWeiToEth6(weiStr) {
  const wei = BigInt(weiStr);
  const sign = wei < 0n ? "-" : wei > 0n ? "+" : "";
  const mag = wei < 0n ? -wei : wei;
  return `${sign}${formatWeiToEth6(mag.toString())}`;
}

function formatWeiToGwei3(weiStr) {
  const wei = BigInt(weiStr);
  const whole = wei / 1_000_000_000n;
  const frac = ((wei % 1_000_000_000n) / 1_000_000n)
    .toString()
    .padStart(3, "0");
  return `${whole.toString()}.${frac}`;
}

function formatCountdownSeconds(secs) {
  if (secs === null || secs === undefined) return "unknown";
  if (secs === 0) return "0s (ready)";
  const days = Math.floor(secs / 86_400);
  const remAfterDays = secs % 86_400;
  const hours = Math.floor(remAfterDays / 3_600);
  const remAfterHours = remAfterDays % 3_600;
  const minutes = Math.floor(remAfterHours / 60);
  const seconds = remAfterHours % 60;
  if (days > 0) return `${days}d ${String(hours).padStart(2, "0")}h ${String(minutes).padStart(2, "0")}m`;
  if (hours > 0) return `${hours}h ${String(minutes).padStart(2, "0")}m`;
  if (minutes > 0) return `${minutes}m ${String(seconds).padStart(2, "0")}s`;
  return `${seconds}s`;
}

function fmtSignedInt(value) {
  if (value === null || value === undefined) return "N/A";
  return value > 0 ? `+${fmtInt(value)}` : fmtInt(value);
}

function formatHorizonLabel(label) {
  if (typeof label !== "string" || !label) return "unknown";
  return label.startsWith("le_") ? `<= ${label.slice(3)}` : label;
}

function closeoutCompletionBps(runsCompleted, targetRuns) {
  return Math.min(10_000, Math.floor((runsCompleted * 10_000) / targetRuns));
}

function closeoutSavingsBps(baselineGas, executedGas) {
  const num = BigInt(baselineGas - executedGas) * 10_000n;
  const den = BigInt(baselineGas);
  const q = num / den;
  const r = num % den;
  return Number(r < 0n ? q - 1n : q);
}

function isOptIntRatio(value) {
  return value == null || (
    isPlainObject(value) &&
    Object.keys(value).length === 2 &&
    isNonNegSafeInt(value.numerator) &&
    isPosSafeInt(value.denominator)
  );
}

function isLockedNonAuthority(obj) {
  return isPlainObject(obj) &&
    obj.execution_eligible === false &&
    obj.release_permitted === false &&
    obj.promotion_evaluated === false &&
    obj.counts_toward_direct_5bps_gate === false;
}

function isBpsInt(value) {
  return isNonNegSafeInt(value) && value <= 10_000;
}

function isOptBpsInt(value) {
  return value === null || isBpsInt(value);
}

function hasNonIntegerNumber(value) {
  if (typeof value === "number") return !Number.isSafeInteger(value);
  if (Array.isArray(value)) return value.some(hasNonIntegerNumber);
  if (isPlainObject(value)) return Object.values(value).some(hasNonIntegerNumber);
  return false;
}

function isSha256(value) {
  return typeof value === "string" && sha256Pattern.test(value);
}

function isRatioDictOrNull(value) {
  return value === null || (
    isPlainObject(value) &&
    typeof value.numerator === "string" && uintStrPattern.test(value.numerator) &&
    typeof value.denominator === "string" && posUintStrPattern.test(value.denominator)
  );
}

function isWaveNonAuthority(section) {
  return isPlainObject(section) &&
    typeof section.available === "boolean" &&
    section.execution_eligible === false &&
    section.release_permitted === false &&
    section.promotion_evaluated === false &&
    section.counts_toward_direct_5bps_gate === false;
}

function isValidMinipoolOracle(section) {
  if (!isWaveNonAuthority(section)) return false;
  if (!section.available) return section.report_sha256 == null;
  const within1 = section.within_1_bps_hits;
  return section.schema === "oasis.reth-minipool-oracle-backtest.v1" &&
    isSha256(section.report_sha256) &&
    minipoolShareSources.has(section.share_source) &&
    typeof section.strictly_causal_onchain_verified === "boolean" &&
    (!section.strictly_causal_onchain_verified ||
      section.share_source === "onchain_multicall_verified") &&
    isNonNegSafeInt(section.transactions) &&
    isNonNegSafeInt(section.floor_exact_hits) &&
    isNonNegSafeInt(section.any_candidate_exact_hits) &&
    isNonNegSafeInt(section.natural_32_exact_hits) &&
    section.floor_exact_hits <= section.any_candidate_exact_hits &&
    section.any_candidate_exact_hits <= section.transactions &&
    section.natural_32_exact_hits <= section.transactions &&
    (within1 == null || (
      isNonNegSafeInt(within1) &&
      within1 >= section.any_candidate_exact_hits &&
      within1 <= section.transactions
    ));
}

function isValidNaturalV4(nat) {
  if (nat == null) return true;
  if (!isPlainObject(nat)) return false;
  if (
    nat.execution_eligible !== false ||
    nat.release_permitted !== false ||
    nat.promotion_evaluated !== false ||
    nat.counts_toward_direct_5bps_gate !== false ||
    nat.counts_toward_two_hop_threshold !== false
  ) {
    return false;
  }
  if (
    !isNonNegSafeInt(nat.total_natural_buys) ||
    !isNonNegSafeInt(nat.timely_paired_buys) ||
    nat.timely_paired_buys > nat.total_natural_buys ||
    !isRatioDictOrNull(nat.median_leg2_error_bps) ||
    !isRatioDictOrNull(nat.max_leg2_error_bps)
  ) {
    return false;
  }
  const pairMetricsOk = nat.timely_paired_buys === 0
    ? nat.median_leg2_error_bps === null && nat.max_leg2_error_bps === null
    : nat.median_leg2_error_bps !== null && nat.max_leg2_error_bps !== null;
  if (!pairMetricsOk) return false;
  if (nat.by_pool == null) return true;
  if (!isPlainObject(nat.by_pool)) return false;
  const entries = Object.values(nat.by_pool);
  let sumTotal = 0;
  let sumPaired = 0;
  for (const entry of entries) {
    if (!isPlainObject(entry)) return false;
    if (
      !isNonNegSafeInt(entry.total_natural_buys) ||
      !isNonNegSafeInt(entry.timely_paired_buys) ||
      entry.timely_paired_buys > entry.total_natural_buys ||
      !isRatioDictOrNull(entry.median_leg2_error_bps) ||
      !isRatioDictOrNull(entry.max_leg2_error_bps)
    ) {
      return false;
    }
    const poolMetricsOk = entry.timely_paired_buys === 0
      ? entry.median_leg2_error_bps === null && entry.max_leg2_error_bps === null
      : entry.median_leg2_error_bps !== null && entry.max_leg2_error_bps !== null;
    if (!poolMetricsOk) return false;
    sumTotal += entry.total_natural_buys;
    sumPaired += entry.timely_paired_buys;
  }
  return entries.length === 0 || (
    sumTotal === nat.total_natural_buys && sumPaired === nat.timely_paired_buys
  );
}

function isValidWstethForward(section) {
  if (!isWaveNonAuthority(section)) return false;
  if (!section.available) return section.report_sha256 == null;
  return section.schema === "oasis.reth-wsteth-forward-replay.v1" &&
    isSha256(section.report_sha256) &&
    isNonNegSafeInt(section.blocks_verified) && section.blocks_verified >= 1 &&
    isNonNegSafeInt(section.timely_publication_confirmed_pairs) &&
    section.timely_publication_confirmed_pairs <= section.blocks_verified - 1 &&
    isNonNegSafeInt(section.total_two_hop_fills) &&
    isNonNegSafeInt(section.parent_predicted_exact_hits) &&
    section.parent_predicted_exact_hits <= section.total_two_hop_fills &&
    isValidNaturalV4(section.natural_v4_swap_validation);
}

function isValidDirectRustParity(dr, blocksEvaluated) {
  if (!isLockedNonAuthority(dr) || dr.mode !== "shadow") return false;
  if (
    !isNonNegSafeInt(dr.blocks_compared) || dr.blocks_compared > blocksEvaluated ||
    !isNonNegSafeInt(dr.blocks_exact_zero_wei) || dr.blocks_exact_zero_wei > dr.blocks_compared ||
    !isNonNegSafeInt(dr.blocks_mismatched) ||
    dr.blocks_mismatched !== dr.blocks_compared - dr.blocks_exact_zero_wei ||
    !isNonNegSafeInt(dr.total_pools_compared) ||
    (dr.blocks_compared === 0 && dr.total_pools_compared !== 0) ||
    !isNonNegSafeInt(dr.total_mismatches) ||
    (dr.blocks_mismatched > 0) !== (dr.total_mismatches > 0) ||
    dr.total_mismatches < dr.blocks_mismatched ||
    dr.total_mismatches > dr.total_pools_compared ||
    !isUintStr(dr.max_abs_diff_wei) ||
    !isNonNegSafeInt(dr.median_python_us) ||
    !isNonNegSafeInt(dr.median_rust_us) ||
    !isNonNegSafeInt(dr.total_python_us) ||
    !isNonNegSafeInt(dr.total_rust_us) ||
    !isOptIntRatio(dr.speedup_ratio) ||
    typeof dr.all_zero_wei_matched !== "boolean"
  ) {
    return false;
  }
  if (
    dr.blocks_compared === 0 &&
    (dr.median_python_us !== 0 || dr.median_rust_us !== 0 ||
      dr.total_python_us !== 0 || dr.total_rust_us !== 0)
  ) {
    return false;
  }
  if (dr.median_python_us > dr.total_python_us || dr.median_rust_us > dr.total_rust_us) {
    return false;
  }
  if (dr.total_rust_us === 0) {
    if (dr.speedup_ratio !== null) return false;
  } else {
    if (dr.speedup_ratio === null) return false;
    if (dr.total_python_us > 0 && dr.speedup_ratio.numerator < 1) return false;
    if (dr.total_python_us === 0 && dr.speedup_ratio.numerator !== 0) return false;
  }
  if (BigInt(dr.max_abs_diff_wei) > 0n && dr.total_mismatches === 0) return false;
  const expectedAll = dr.blocks_compared > 0 &&
    dr.blocks_mismatched === 0 &&
    dr.total_mismatches === 0 &&
    dr.max_abs_diff_wei === "0";
  return dr.all_zero_wei_matched === expectedAll;
}

function isValidTwoHopRustParity(th, blocksEvaluated) {
  if (!isLockedNonAuthority(th) || th.mode !== "shadow") return false;
  if (
    !isNonNegSafeInt(th.blocks_compared) || th.blocks_compared > blocksEvaluated ||
    !isNonNegSafeInt(th.blocks_exact_zero_wei) || th.blocks_exact_zero_wei > th.blocks_compared ||
    !isNonNegSafeInt(th.blocks_mismatched) ||
    th.blocks_mismatched !== th.blocks_compared - th.blocks_exact_zero_wei ||
    !isNonNegSafeInt(th.total_mismatches) ||
    (th.blocks_mismatched > 0) !== (th.total_mismatches > 0) ||
    (th.total_rungs_compared != null &&
      (!isNonNegSafeInt(th.total_rungs_compared) ||
        th.total_mismatches > th.total_rungs_compared)) ||
    (th.max_abs_diff_wei != null && !isUintStr(th.max_abs_diff_wei)) ||
    !isNonNegSafeInt(th.median_python_us) ||
    !isNonNegSafeInt(th.median_rust_us) ||
    !isOptIntRatio(th.speedup_ratio) ||
    typeof th.all_zero_wei_matched !== "boolean"
  ) {
    return false;
  }
  if (th.max_abs_diff_wei != null && BigInt(th.max_abs_diff_wei) > 0n && th.total_mismatches === 0) {
    return false;
  }
  const expectedAll = th.blocks_compared > 0 &&
    th.blocks_mismatched === 0 &&
    th.total_mismatches === 0 &&
    (th.max_abs_diff_wei == null || th.max_abs_diff_wei === "0");
  return th.all_zero_wei_matched === expectedAll;
}

function isValidArbiterRustParityEngine(ar, blocksEvaluated) {
  if (!isLockedNonAuthority(ar) || ar.mode !== "shadow") return false;
  if (
    !isNonNegSafeInt(ar.blocks_compared) || ar.blocks_compared > blocksEvaluated ||
    !isNonNegSafeInt(ar.blocks_exact_sha256_matched) ||
    ar.blocks_exact_sha256_matched > ar.blocks_compared ||
    !isNonNegSafeInt(ar.blocks_mismatched) ||
    ar.blocks_mismatched !== ar.blocks_compared - ar.blocks_exact_sha256_matched ||
    !isNonNegSafeInt(ar.total_mismatches) ||
    (ar.blocks_mismatched > 0) !== (ar.total_mismatches > 0) ||
    (ar.total_stress_regimes_compared != null && !isNonNegSafeInt(ar.total_stress_regimes_compared)) ||
    (ar.total_crossovers_compared != null && !isNonNegSafeInt(ar.total_crossovers_compared)) ||
    !isNonNegSafeInt(ar.median_python_us) ||
    !isNonNegSafeInt(ar.median_rust_us) ||
    !isOptIntRatio(ar.speedup_ratio) ||
    typeof ar.all_exact_sha256_matched !== "boolean"
  ) {
    return false;
  }
  const expectedAll = ar.blocks_compared > 0 &&
    ar.blocks_mismatched === 0 &&
    ar.total_mismatches === 0;
  return ar.all_exact_sha256_matched === expectedAll;
}

function isValidJointBlockRustParity(jb, blocksEvaluated) {
  if (!isLockedNonAuthority(jb) || jb.mode !== "shadow") return false;
  if (
    !isNonNegSafeInt(jb.blocks_compared) || jb.blocks_compared > blocksEvaluated ||
    !isNonNegSafeInt(jb.blocks_all_exact) || jb.blocks_all_exact > jb.blocks_compared ||
    !isNonNegSafeInt(jb.blocks_mismatched) ||
    jb.blocks_mismatched !== jb.blocks_compared - jb.blocks_all_exact ||
    !isNonNegSafeInt(jb.total_direct_pools_compared) ||
    !isNonNegSafeInt(jb.total_two_hop_rungs_compared) ||
    !isNonNegSafeInt(jb.total_stress_regimes_compared) ||
    !isNonNegSafeInt(jb.total_crossovers_compared) ||
    !isNonNegSafeInt(jb.total_mismatches) ||
    (jb.blocks_mismatched > 0) !== (jb.total_mismatches > 0) ||
    jb.total_mismatches < jb.blocks_mismatched ||
    !isNonNegSafeInt(jb.median_python_us) ||
    !isNonNegSafeInt(jb.median_rust_us) ||
    !isNonNegSafeInt(jb.total_python_us) ||
    !isNonNegSafeInt(jb.total_rust_us) ||
    !isOptIntRatio(jb.speedup_ratio) ||
    typeof jb.all_exact_matched !== "boolean"
  ) {
    return false;
  }
  if (
    jb.blocks_compared === 0 &&
    (jb.total_direct_pools_compared !== 0 || jb.total_two_hop_rungs_compared !== 0 ||
      jb.total_stress_regimes_compared !== 0 || jb.total_crossovers_compared !== 0 ||
      jb.median_python_us !== 0 || jb.median_rust_us !== 0 ||
      jb.total_python_us !== 0 || jb.total_rust_us !== 0)
  ) {
    return false;
  }
  if (jb.median_python_us > jb.total_python_us || jb.median_rust_us > jb.total_rust_us) {
    return false;
  }
  if (jb.total_rust_us === 0) {
    if (jb.speedup_ratio !== null) return false;
  } else {
    if (jb.speedup_ratio === null) return false;
    if (jb.total_python_us > 0 && jb.speedup_ratio.numerator < 1) return false;
    if (jb.total_python_us === 0 && jb.speedup_ratio.numerator !== 0) return false;
  }
  const expectedAll = jb.blocks_compared > 0 &&
    jb.blocks_mismatched === 0 &&
    jb.total_mismatches === 0;
  return jb.all_exact_matched === expectedAll;
}

function isValidJointVerdictRustParity(jv, blocksEvaluated) {
  if (!isLockedNonAuthority(jv) || jv.mode !== "shadow") return false;
  if (
    !isNonNegSafeInt(jv.blocks_compared) || jv.blocks_compared > blocksEvaluated ||
    !isNonNegSafeInt(jv.blocks_all_exact) || jv.blocks_all_exact > jv.blocks_compared ||
    !isNonNegSafeInt(jv.blocks_mismatched) ||
    jv.blocks_mismatched !== jv.blocks_compared - jv.blocks_all_exact ||
    !isNonNegSafeInt(jv.total_stress_verdicts_compared) ||
    !isNonNegSafeInt(jv.total_crossovers_compared) ||
    !isNonNegSafeInt(jv.total_mismatches) ||
    (jv.blocks_mismatched > 0) !== (jv.total_mismatches > 0) ||
    jv.total_mismatches < jv.blocks_mismatched ||
    !isNonNegSafeInt(jv.median_python_us) ||
    !isNonNegSafeInt(jv.median_rust_us) ||
    !isNonNegSafeInt(jv.total_python_us) ||
    !isNonNegSafeInt(jv.total_rust_us) ||
    !isOptIntRatio(jv.speedup_ratio) ||
    typeof jv.all_exact_matched !== "boolean"
  ) {
    return false;
  }
  if (
    jv.blocks_compared === 0 &&
    (jv.total_stress_verdicts_compared !== 0 || jv.total_crossovers_compared !== 0 ||
      jv.median_python_us !== 0 || jv.median_rust_us !== 0 ||
      jv.total_python_us !== 0 || jv.total_rust_us !== 0)
  ) {
    return false;
  }
  if (jv.median_python_us > jv.total_python_us || jv.median_rust_us > jv.total_rust_us) {
    return false;
  }
  if (jv.total_rust_us === 0) {
    if (jv.speedup_ratio !== null) return false;
  } else {
    if (jv.speedup_ratio === null) return false;
    if (jv.total_python_us > 0 && jv.speedup_ratio.numerator < 1) return false;
    if (jv.total_python_us === 0 && jv.speedup_ratio.numerator !== 0) return false;
  }
  const expectedAll = jv.blocks_compared > 0 &&
    jv.blocks_mismatched === 0 &&
    jv.total_mismatches === 0;
  return jv.all_exact_matched === expectedAll;
}

function isValidSizeSweepRustParity(ss, blocksEvaluated) {
  if (!isLockedNonAuthority(ss) || ss.mode !== "shadow") return false;
  if (
    !isNonNegSafeInt(ss.blocks_compared) || ss.blocks_compared > blocksEvaluated ||
    !isNonNegSafeInt(ss.blocks_all_exact) || ss.blocks_all_exact > ss.blocks_compared ||
    !isNonNegSafeInt(ss.blocks_mismatched) ||
    ss.blocks_mismatched !== ss.blocks_compared - ss.blocks_all_exact ||
    !isNonNegSafeInt(ss.total_sizes_compared) ||
    !isNonNegSafeInt(ss.total_mismatches) ||
    (ss.blocks_mismatched > 0) !== (ss.total_mismatches > 0) ||
    ss.total_mismatches < ss.blocks_mismatched ||
    !hasExactKeys(ss.optimal_route_win_counts, sizeSweepRouteKeys) ||
    !isNonNegSafeInt(ss.optimal_size_beats_fixed_probe_blocks) ||
    ss.optimal_size_beats_fixed_probe_blocks > ss.blocks_compared ||
    !isNonNegSafeInt(ss.eip4895_predicted_sizes_injected) ||
    !isNonNegSafeInt(ss.median_python_us) ||
    !isNonNegSafeInt(ss.median_rust_us) ||
    !isNonNegSafeInt(ss.total_python_us) ||
    !isNonNegSafeInt(ss.total_rust_us) ||
    !isOptIntRatio(ss.speedup_ratio) ||
    typeof ss.all_exact_matched !== "boolean"
  ) {
    return false;
  }
  let winsSum = 0;
  for (const key of sizeSweepRouteKeys) {
    const count = ss.optimal_route_win_counts[key];
    if (!isNonNegSafeInt(count)) return false;
    winsSum += count;
  }
  if (winsSum !== ss.blocks_compared) return false;
  if (
    ss.blocks_compared === 0 &&
    (ss.total_sizes_compared !== 0 || ss.optimal_size_beats_fixed_probe_blocks !== 0 ||
      ss.eip4895_predicted_sizes_injected !== 0 ||
      ss.median_python_us !== 0 || ss.median_rust_us !== 0 ||
      ss.total_python_us !== 0 || ss.total_rust_us !== 0)
  ) {
    return false;
  }
  if (ss.median_python_us > ss.total_python_us || ss.median_rust_us > ss.total_rust_us) {
    return false;
  }
  if (ss.total_rust_us === 0) {
    if (ss.speedup_ratio !== null) return false;
  } else {
    if (ss.speedup_ratio === null) return false;
    const num = BigInt(ss.speedup_ratio.numerator);
    const den = BigInt(ss.speedup_ratio.denominator);
    if (bigintGcd(num, den) !== 1n) return false;
    if (num * BigInt(ss.total_rust_us) !== BigInt(ss.total_python_us) * den) return false;
  }
  const expectedAll = ss.blocks_compared > 0 &&
    ss.blocks_mismatched === 0 &&
    ss.total_mismatches === 0;
  if (ss.all_exact_matched !== expectedAll) return false;

  const presentCapKeys = sizeSweepCapacityKeys.filter(key => Object.hasOwn(ss, key));
  if (presentCapKeys.length > 0) {
    if (presentCapKeys.length !== sizeSweepCapacityKeys.length) return false;
    if (
      typeof ss.capacity_mode !== "string" ||
      !sizeSweepBoundedCapacityModes.has(ss.capacity_mode) ||
      !isNonNegSafeInt(ss.blocks_capacity_exhausted) ||
      !isNonNegSafeInt(ss.blocks_unbounded_would_revert) ||
      !isNonNegSafeInt(ss.capacity_cap_sizes_injected) ||
      !isNonNegSafeInt(ss.total_sizes_filtered_by_capacity) ||
      ss.blocks_capacity_exhausted > ss.blocks_compared ||
      ss.blocks_unbounded_would_revert > ss.blocks_compared ||
      ss.blocks_capacity_exhausted > ss.blocks_unbounded_would_revert ||
      ss.blocks_capacity_exhausted > ss.optimal_route_win_counts.none ||
      ss.capacity_cap_sizes_injected > ss.blocks_compared ||
      ss.total_sizes_filtered_by_capacity > ss.total_sizes_compared ||
      ss.total_sizes_filtered_by_capacity < ss.blocks_unbounded_would_revert
    ) {
      return false;
    }
  }
  return true;
}

function isValidRouteArbiterRustParity(rp, blocksEvaluated) {
  if (rp == null) return true;
  if (!isLockedNonAuthority(rp) || rp.mode !== "shadow") return false;
  const dr = rp.direct ?? null;
  const th = rp.two_hop ?? null;
  const ar = rp.arbiter ?? null;
  const jb = rp.joint_block ?? null;
  const jv = rp.joint_verdict ?? null;
  const ss = rp.size_sweep ?? null;
  if (dr === null && th === null && ar === null && jb === null && jv === null && ss === null) {
    return false;
  }
  if (dr !== null && !isValidDirectRustParity(dr, blocksEvaluated)) return false;
  if (th !== null && !isValidTwoHopRustParity(th, blocksEvaluated)) return false;
  if (ar !== null && !isValidArbiterRustParityEngine(ar, blocksEvaluated)) return false;
  if (jb !== null && !isValidJointBlockRustParity(jb, blocksEvaluated)) return false;
  if (jv !== null && !isValidJointVerdictRustParity(jv, blocksEvaluated)) return false;
  if (ss !== null && !isValidSizeSweepRustParity(ss, blocksEvaluated)) return false;
  const expectedAll = (dr !== null ? dr.all_zero_wei_matched : true) &&
    (th !== null ? th.all_zero_wei_matched : true) &&
    (ar !== null ? ar.all_exact_sha256_matched : true) &&
    (jb !== null ? jb.all_exact_matched : true) &&
    (jv !== null ? jv.all_exact_matched : true) &&
    (ss !== null ? ss.all_exact_matched : true);
  const expectedMismatches = (dr !== null ? dr.total_mismatches : 0) +
    (th !== null ? th.total_mismatches : 0) +
    (ar !== null ? ar.total_mismatches : 0) +
    (jb !== null ? jb.total_mismatches : 0) +
    (jv !== null ? jv.total_mismatches : 0) +
    (ss !== null ? ss.total_mismatches : 0);
  return typeof rp.all_matched === "boolean" &&
    rp.all_matched === expectedAll &&
    isNonNegSafeInt(rp.total_mismatches) &&
    rp.total_mismatches === expectedMismatches;
}

function isValidRouteArbiter(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (!section.available) return section.report_sha256 == null && section.rust_parity == null;
  if (
    !routeArbiterSchemas.has(section.schema) ||
    !isSha256(section.report_sha256) ||
    !isNonNegSafeInt(section.blocks_evaluated) ||
    !isNonNegSafeInt(section.overlap_blocks_count) ||
    section.overlap_blocks_count > section.blocks_evaluated ||
    !isNonNegSafeInt(section.self_bid_collisions_admitted) ||
    !isPlainObject(section.route_win_counts) ||
    !isPlainObject(section.crossover_medians_gwei)
  ) {
    return false;
  }
  let totalWins = 0;
  for (const count of Object.values(section.route_win_counts)) {
    if (!isNonNegSafeInt(count)) return false;
    totalWins += count;
  }
  if (totalWins > section.blocks_evaluated) return false;
  if (Object.hasOwn(section.route_win_counts, "none") && totalWins !== section.blocks_evaluated) {
    return false;
  }
  if (!Object.values(section.crossover_medians_gwei).every(
    value => typeof value === "string" && gweiDecimalPattern.test(value)
  )) {
    return false;
  }
  return isValidRouteArbiterRustParity(section.rust_parity, section.blocks_evaluated);
}

function isCleanNonEmptyStr(value) {
  if (typeof value !== "string" || !value || value !== value.trim()) return false;
  for (let i = 0; i < value.length; i += 1) {
    if (value.charCodeAt(i) < 32) return false;
  }
  return true;
}

function isValidLifecycleRustParity(rp, section, minObservations) {
  if (rp == null) return true;
  if (!isLockedNonAuthority(rp) || rp.mode !== "shadow") return false;
  if (
    !isSha256(rp.python_model_sha256) ||
    rp.python_model_sha256 !== section.model_sha256 ||
    (rp.rust_model_sha256 !== null && !isCleanNonEmptyStr(rp.rust_model_sha256)) ||
    typeof rp.exact_model_sha256_matched !== "boolean" ||
    (rp.exact_model_sha256_matched &&
      (!isSha256(rp.rust_model_sha256) || rp.rust_model_sha256 !== rp.python_model_sha256)) ||
    typeof rp.exact_dict_matched !== "boolean" ||
    (rp.exact_dict_matched && !rp.exact_model_sha256_matched) ||
    !isNonNegSafeInt(rp.observations_count) ||
    rp.observations_count < minObservations ||
    !isNonNegSafeInt(rp.pool_count) ||
    rp.pool_count !== section.pool_count ||
    !isNonNegSafeInt(rp.python_lifecycle_us) ||
    !isNonNegSafeInt(rp.rust_lifecycle_us) ||
    !isOptIntRatio(rp.speedup_ratio) ||
    !isNonNegSafeInt(rp.mismatches_count)
  ) {
    return false;
  }
  const allMatched = rp.exact_model_sha256_matched && rp.exact_dict_matched;
  return allMatched ? rp.mismatches_count === 0 : rp.mismatches_count >= 1;
}

function isValidOpportunityLifecycle(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (section.requests_used != null && section.requests_used !== 0) return false;
  if (!section.available) {
    return section.schema == null &&
      section.report_sha256 == null &&
      section.model_sha256 == null &&
      section.merged_blocks_count == null &&
      section.pool_count == null &&
      section.slow_to_fast_flips == null &&
      section.rust_parity == null &&
      (section.tier_counts == null ||
        (isPlainObject(section.tier_counts) && Object.keys(section.tier_counts).length === 0)) &&
      (section.pools_summary == null ||
        (isPlainObject(section.pools_summary) && Object.keys(section.pools_summary).length === 0));
  }
  if (
    section.schema !== "oasis.opportunity-lifecycle-report.v1" ||
    !isSha256(section.report_sha256) ||
    !isSha256(section.model_sha256) ||
    !isNonNegSafeInt(section.merged_blocks_count) ||
    !isNonNegSafeInt(section.pool_count) ||
    !isNonNegSafeInt(section.slow_to_fast_flips) ||
    section.slow_to_fast_flips > section.merged_blocks_count ||
    !isPlainObject(section.tier_counts) ||
    !isPlainObject(section.pools_summary)
  ) {
    return false;
  }
  const tierKeys = Object.keys(section.tier_counts);
  if (tierKeys.length !== lifecycleTiers.length) return false;
  let tierSum = 0;
  for (const tier of lifecycleTiers) {
    if (!Object.hasOwn(section.tier_counts, tier) || !isNonNegSafeInt(section.tier_counts[tier])) {
      return false;
    }
    tierSum += section.tier_counts[tier];
  }
  if (tierSum !== section.pool_count) return false;

  const poolEntries = Object.entries(section.pools_summary);
  if (poolEntries.length !== section.pool_count) return false;
  const countedTiers = {
    fast_only: 0,
    bounded_combo: 0,
    deep_combo: 0,
    insufficient_evidence: 0,
  };
  let minObservations = 0;
  for (const [poolId, pool] of poolEntries) {
    if (!isCleanNonEmptyStr(poolId) || !isPlainObject(pool) || !isCleanNonEmptyStr(pool.venue)) {
      return false;
    }
    if (
      !isNonNegSafeInt(pool.observations_count) ||
      pool.observations_count < 1 ||
      pool.observations_count > section.merged_blocks_count ||
      !lifecycleTierSet.has(pool.scheduling_tier) ||
      !isOptBpsInt(pool.price_change_rate_bps) ||
      !isOptBpsInt(pool.liquidity_change_rate_bps) ||
      !isBpsInt(pool.burn_competition_rate_bps) ||
      !isOptBpsInt(pool.lag1_survival_net_rate_bps) ||
      !isOptBpsInt(pool.lag5_survival_net_rate_bps)
    ) {
      return false;
    }
    countedTiers[pool.scheduling_tier] += 1;
    minObservations += pool.observations_count;
  }
  if (!lifecycleTiers.every(tier => countedTiers[tier] === section.tier_counts[tier])) {
    return false;
  }
  return isValidLifecycleRustParity(section.rust_parity, section, minObservations);
}

function isValidAttributionRouteCounts(counts, expectedTotal) {
  if (!isPlainObject(counts) || Object.keys(counts).length !== attributionRouteClasses.length) {
    return false;
  }
  let sum = 0;
  for (const rc of attributionRouteClasses) {
    if (!Object.hasOwn(counts, rc) || !isNonNegSafeInt(counts[rc])) return false;
    sum += counts[rc];
  }
  return sum === expectedTotal;
}

function isValidAttributionShareBps(shares, counts, total) {
  if (!isPlainObject(shares) || Object.keys(shares).length !== attributionRouteClasses.length) {
    return false;
  }
  for (const rc of attributionRouteClasses) {
    if (!Object.hasOwn(shares, rc) || !isBpsInt(shares[rc])) return false;
    const expected = total > 0 ? Math.floor((counts[rc] * 10_000) / total) : 0;
    if (shares[rc] !== expected) return false;
  }
  return true;
}

function isValidStrIntMap(map) {
  if (!isPlainObject(map)) return false;
  for (const [k, v] of Object.entries(map)) {
    if (!isCleanNonEmptyStr(k) || !isNonNegSafeInt(v)) return false;
  }
  return true;
}

function validateAttributionMatrix(matrix, expectedKeys, expectedBounds = null) {
  if (!isPlainObject(matrix) || Object.keys(matrix).length !== expectedKeys.length) return null;
  let totalReceipts = 0;
  let totalBurnedWei = 0n;
  const classSums = Object.fromEntries(attributionRouteClasses.map(rc => [rc, 0]));
  for (const key of expectedKeys) {
    if (!Object.hasOwn(matrix, key) || !isPlainObject(matrix[key])) return null;
    const bucket = matrix[key];
    if (expectedBounds !== null) {
      if (!Object.hasOwn(bucket, "min_wei") || !Object.hasOwn(bucket, "max_wei_exclusive")) {
        return null;
      }
      const [expMin, expMax] = expectedBounds[key];
      if (!isUintStr(bucket.min_wei) || bucket.min_wei !== expMin) return null;
      if (expMax === null) {
        if (bucket.max_wei_exclusive !== null) return null;
      } else if (!isUintStr(bucket.max_wei_exclusive) || bucket.max_wei_exclusive !== expMax) {
        return null;
      }
    }
    if (
      !isNonNegSafeInt(bucket.total_receipts) ||
      !isValidAttributionRouteCounts(bucket.route_class_counts, bucket.total_receipts) ||
      !isValidAttributionShareBps(
        bucket.route_class_share_bps,
        bucket.route_class_counts,
        bucket.total_receipts
      ) ||
      !isUintStr(bucket.total_reth_burned_wei) ||
      (bucket.total_receipts === 0 && bucket.total_reth_burned_wei !== "0")
    ) {
      return null;
    }
    totalReceipts += bucket.total_receipts;
    totalBurnedWei += BigInt(bucket.total_reth_burned_wei);
    for (const rc of attributionRouteClasses) {
      classSums[rc] += bucket.route_class_counts[rc];
    }
  }
  return { totalReceipts, totalBurnedWei, classSums };
}

function isValidBiddingChannelMatrix(matrix, routeClassCounts) {
  if (!isPlainObject(matrix) || Object.keys(matrix).length !== attributionRouteClasses.length) {
    return false;
  }
  for (const rc of attributionRouteClasses) {
    if (!Object.hasOwn(matrix, rc) || !isPlainObject(matrix[rc])) return false;
    const entry = matrix[rc];
    if (
      !isNonNegSafeInt(entry.known_priority_fee_count) ||
      !isNonNegSafeInt(entry.unknown_priority_fee_count) ||
      !isNonNegSafeInt(entry.zero_priority_fee_count) ||
      !isNonNegSafeInt(entry.positive_priority_fee_count) ||
      !isBpsInt(entry.zero_priority_share_bps) ||
      !isUintStr(entry.priority_fee_paid_sum_wei) ||
      !Object.hasOwn(entry, "median_priority_fee_wei")
    ) {
      return false;
    }
    const known = entry.known_priority_fee_count;
    const unknown = entry.unknown_priority_fee_count;
    const zero = entry.zero_priority_fee_count;
    const positive = entry.positive_priority_fee_count;
    if (known + unknown !== routeClassCounts[rc] || zero + positive !== known) return false;
    const expectedZeroBps = known > 0 ? Math.floor((zero * 10_000) / known) : 0;
    if (entry.zero_priority_share_bps !== expectedZeroBps) return false;
    if (positive === 0 && entry.priority_fee_paid_sum_wei !== "0") return false;
    if (known === 0) {
      if (entry.median_priority_fee_wei !== null) return false;
    } else {
      if (!isNonNegSafeInt(entry.median_priority_fee_wei)) return false;
      if (positive === 0 && entry.median_priority_fee_wei !== 0) return false;
      if (zero === 0 && entry.median_priority_fee_wei === 0) return false;
    }
  }
  return true;
}

function isValidGasUsedByRouteClass(matrix, routeClassCounts) {
  if (!isPlainObject(matrix) || Object.keys(matrix).length !== attributionRouteClasses.length) {
    return false;
  }
  for (const rc of attributionRouteClasses) {
    if (!Object.hasOwn(matrix, rc) || !isPlainObject(matrix[rc])) return false;
    const entry = matrix[rc];
    if (!isNonNegSafeInt(entry.n) || entry.n !== routeClassCounts[rc]) return false;
    if (!attributionGasQuantileKeys.every(k => Object.hasOwn(entry, k))) return false;
    if (entry.n === 0) {
      if (!attributionGasQuantileKeys.every(k => entry[k] === null)) return false;
    } else {
      if (!attributionGasQuantileKeys.every(k => isNonNegSafeInt(entry[k]))) return false;
      if (
        entry.min > entry.p25 ||
        entry.p25 > entry.median ||
        entry.median > entry.p75 ||
        entry.p75 > entry.max
      ) {
        return false;
      }
      if (entry.n === 1 && entry.min !== entry.max) return false;
    }
  }
  return true;
}

function isValidCampaignAttribution(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (!section.available) {
    return section.schema == null &&
      section.report_sha256 == null &&
      section.runs_scanned == null &&
      section.unique_receipts == null &&
      section.unknown_base_fee_count == null &&
      (section.true_base_fee_regime_matrix == null ||
        (isPlainObject(section.true_base_fee_regime_matrix) &&
          Object.keys(section.true_base_fee_regime_matrix).length === 0)) &&
      (section.bidding_channel_matrix == null ||
        (isPlainObject(section.bidding_channel_matrix) &&
          Object.keys(section.bidding_channel_matrix).length === 0)) &&
      (section.gas_used_by_route_class == null ||
        (isPlainObject(section.gas_used_by_route_class) &&
          Object.keys(section.gas_used_by_route_class).length === 0)) &&
      (section.top_burners == null || (Array.isArray(section.top_burners) && section.top_burners.length === 0));
  }
  if (
    section.schema !== "oasis.reth-campaign-attribution.v1" ||
    !isSha256(section.report_sha256) ||
    section.chain_id !== 1 ||
    section.requests_used !== 0 ||
    !isPosSafeInt(section.runs_scanned) ||
    !isNonNegSafeInt(section.raw_logs_verified_runs) ||
    section.raw_logs_verified_runs > section.runs_scanned ||
    (section.from_block === null) !== (section.to_block === null) ||
    (section.from_block !== null &&
      (!isNonNegSafeInt(section.from_block) ||
        !isNonNegSafeInt(section.to_block) ||
        section.to_block < section.from_block)) ||
    !isNonNegSafeInt(section.unique_receipts) ||
    !isNonNegSafeInt(section.conservation_verified_count) ||
    section.conservation_verified_count > section.unique_receipts ||
    !isUintStr(section.total_reth_burned_wei) ||
    !isUintStr(section.total_eth_redeemed_wei) ||
    !isNonNegSafeInt(section.unknown_burn_size_count) ||
    section.unknown_burn_size_count > section.unique_receipts ||
    !isValidStrIntMap(section.direct_pool_counts) ||
    !isValidStrIntMap(section.wsteth_pool_pair_counts) ||
    !Array.isArray(section.top_burners)
  ) {
    return false;
  }
  if (
    !isValidAttributionRouteCounts(section.route_class_counts, section.unique_receipts) ||
    !isValidAttributionShareBps(
      section.route_class_share_bps,
      section.route_class_counts,
      section.unique_receipts
    ) ||
    !isPlainObject(section.route_class_reth_burned_wei) ||
    Object.keys(section.route_class_reth_burned_wei).length !== attributionRouteClasses.length
  ) {
    return false;
  }
  const totalBurnedWei = BigInt(section.total_reth_burned_wei);
  let rcBurnedSum = 0n;
  for (const rc of attributionRouteClasses) {
    if (!Object.hasOwn(section.route_class_reth_burned_wei, rc) ||
        !isUintStr(section.route_class_reth_burned_wei[rc]) ||
        (section.route_class_counts[rc] === 0 && section.route_class_reth_burned_wei[rc] !== "0")) {
      return false;
    }
    rcBurnedSum += BigInt(section.route_class_reth_burned_wei[rc]);
  }
  if (rcBurnedSum !== totalBurnedWei) return false;
  if (section.unique_receipts === 0 && section.total_eth_redeemed_wei !== "0") return false;

  const bf = validateAttributionMatrix(section.base_fee_regime_matrix, attributionBaseFeeBuckets);
  if (
    bf === null ||
    bf.totalReceipts !== section.unique_receipts ||
    bf.totalBurnedWei !== totalBurnedWei ||
    !attributionRouteClasses.every(rc => bf.classSums[rc] === section.route_class_counts[rc])
  ) {
    return false;
  }
  const bs = validateAttributionMatrix(section.burn_size_matrix, attributionBurnSizeBuckets);
  if (
    bs === null ||
    bs.totalReceipts !== section.unique_receipts - section.unknown_burn_size_count ||
    bs.totalBurnedWei !== totalBurnedWei ||
    attributionRouteClasses.some(rc => bs.classSums[rc] > section.route_class_counts[rc])
  ) {
    return false;
  }
  if (section.unique_receipts === 0 && section.top_burners.length > 0) return false;
  const seen = new Set();
  let burnerReceipts = 0;
  let burnerWei = 0n;
  for (const burner of section.top_burners) {
    if (
      !isPlainObject(burner) ||
      !isCleanNonEmptyStr(burner.address) ||
      seen.has(burner.address) ||
      !isPosSafeInt(burner.receipt_count) ||
      burner.receipt_count > section.unique_receipts ||
      !isBpsInt(burner.share_bps) ||
      !isUintStr(burner.total_reth_burned_wei)
    ) {
      return false;
    }
    seen.add(burner.address);
    const expectedShare = Math.floor((burner.receipt_count * 10_000) / section.unique_receipts);
    if (Math.abs(burner.share_bps - expectedShare) > 1) return false;
    const bWei = BigInt(burner.total_reth_burned_wei);
    if (bWei > totalBurnedWei) return false;
    if (
      burner.route_class_counts != null &&
      !(isPlainObject(burner.route_class_counts) && Object.keys(burner.route_class_counts).length === 0) &&
      !isValidAttributionRouteCounts(burner.route_class_counts, burner.receipt_count)
    ) {
      return false;
    }
    burnerReceipts += burner.receipt_count;
    burnerWei += bWei;
  }
  if (burnerReceipts > section.unique_receipts || burnerWei > totalBurnedWei) return false;

  const hasTrueBf = Object.hasOwn(section, "true_base_fee_regime_matrix");
  const hasUnknownBf = Object.hasOwn(section, "unknown_base_fee_count");
  if (hasTrueBf !== hasUnknownBf) return false;
  if (hasTrueBf) {
    if (
      !isNonNegSafeInt(section.unknown_base_fee_count) ||
      section.unknown_base_fee_count > section.unique_receipts
    ) {
      return false;
    }
    const tbf = validateAttributionMatrix(
      section.true_base_fee_regime_matrix,
      attributionBaseFeeBuckets,
      attributionBaseFeeBounds
    );
    if (
      tbf === null ||
      tbf.totalReceipts + section.unknown_base_fee_count !== section.unique_receipts
    ) {
      return false;
    }
    if (section.unknown_base_fee_count === 0) {
      if (
        tbf.totalBurnedWei !== totalBurnedWei ||
        !attributionRouteClasses.every(rc => tbf.classSums[rc] === section.route_class_counts[rc])
      ) {
        return false;
      }
    } else if (
      tbf.totalBurnedWei > totalBurnedWei ||
      attributionRouteClasses.some(rc => tbf.classSums[rc] > section.route_class_counts[rc])
    ) {
      return false;
    }
  }
  if (Object.hasOwn(section, "bidding_channel_matrix")) {
    if (!isValidBiddingChannelMatrix(section.bidding_channel_matrix, section.route_class_counts)) {
      return false;
    }
    if (hasUnknownBf) {
      let unknownPrioritySum = 0;
      for (const rc of attributionRouteClasses) {
        unknownPrioritySum += section.bidding_channel_matrix[rc].unknown_priority_fee_count;
      }
      if (unknownPrioritySum !== section.unknown_base_fee_count) return false;
    }
  }
  if (
    Object.hasOwn(section, "gas_used_by_route_class") &&
    !isValidGasUsedByRouteClass(section.gas_used_by_route_class, section.route_class_counts)
  ) {
    return false;
  }
  return true;
}

function isValidCloseoutGasQuantiles(entry) {
  if (!hasExactKeys(entry, closeoutGasQuantileKeys)) return false;
  if (!isNonNegSafeInt(entry.n)) return false;
  if (entry.n === 0) {
    return attributionGasQuantileKeys.every(k => entry[k] === null);
  }
  const vals = attributionGasQuantileKeys.map(k => entry[k]);
  if (!vals.every(isNonNegSafeInt)) return false;
  for (let i = 1; i < vals.length; i += 1) {
    if (vals[i] < vals[i - 1]) return false;
  }
  return true;
}

function isValidCloseoutPbsSummary(pbs) {
  const isLegacy = hasExactKeys(pbs, closeoutLegacyPbsSummaryKeys);
  const isWave38 = hasExactKeys(pbs, closeoutPbsSummaryKeys);
  if (!isLegacy && !isWave38) return false;
  if (
    pbs.schema !== "oasis.reth-dynamic-pbs-drill.v1" ||
    !isSha256(pbs.report_sha256) ||
    !isCleanNonEmptyStr(pbs.hardfork) ||
    !isNonNegSafeInt(pbs.fork_block_number) ||
    typeof pbs.fork_block_hash !== "string" ||
    !hash32Pattern.test(pbs.fork_block_hash) ||
    !isUintStr(pbs.probe_size_reth_wei) ||
    typeof pbs.all_scenarios_passed !== "boolean" ||
    typeof pbs.all_invariants_passed !== "boolean" ||
    !isNonNegSafeInt(pbs.self_bid_collisions_admitted) ||
    !isNonNegSafeInt(pbs.self_bid_collisions_prevented) ||
    typeof pbs.dynamic_regime_switching_verified !== "boolean" ||
    typeof pbs.both_atomic_paths_executed_onchain !== "boolean" ||
    (pbs.both_atomic_paths_selected_naturally !== null &&
      typeof pbs.both_atomic_paths_selected_naturally !== "boolean")
  ) {
    return false;
  }
  const execGas = pbs.executed_atomic_gas_used;
  if (!hasExactKeys(execGas, closeoutAtomicModes)) return false;
  for (const mode of closeoutAtomicModes) {
    const val = execGas[mode];
    if (val !== null && !isPosSafeInt(val)) return false;
  }
  const expectedBoth = closeoutAtomicModes.every(m => execGas[m] !== null);
  if (pbs.both_atomic_paths_executed_onchain !== expectedBoth) return false;
  if (isWave38) {
    if (typeof pbs.all_three_paths_executed_onchain !== "boolean") return false;
    const invGas = pbs.executed_inventory_gas_used;
    if (invGas !== null && !isPosSafeInt(invGas)) return false;
    const expectedAllThree = expectedBoth && invGas !== null;
    if (pbs.all_three_paths_executed_onchain !== expectedAllThree) return false;
  }
  if (pbs.rust_dual_engine_consensus !== null) {
    const rc = pbs.rust_dual_engine_consensus;
    if (
      !hasExactKeys(rc, closeoutPbsRustConsensusKeys) ||
      typeof rc.enabled !== "boolean" ||
      !isNonNegSafeInt(rc.scenarios_verified) ||
      typeof rc.all_sha256_matched !== "boolean" ||
      (rc.median_rust_arbiter_us !== null && !isNonNegSafeInt(rc.median_rust_arbiter_us))
    ) {
      return false;
    }
  }
  if (pbs.lifecycle_calibration !== null) {
    const lc = pbs.lifecycle_calibration;
    if (
      !hasExactKeys(lc, closeoutPbsLifecycleKeys) ||
      typeof lc.enabled !== "boolean" ||
      (lc.model_sha256 !== null && !isSha256(lc.model_sha256)) ||
      (lc.enabled && lc.model_sha256 === null) ||
      (lc.fast_lag_blocks !== null && !isPosSafeInt(lc.fast_lag_blocks)) ||
      (lc.slow_lag_blocks !== null && !isPosSafeInt(lc.slow_lag_blocks)) ||
      !isOptBpsInt(lc.revert_share_of_miss_bps) ||
      (lc.scenarios_calibrated !== null && !isNonNegSafeInt(lc.scenarios_calibrated)) ||
      (lc.raw_vs_calibrated_winner_flips !== null &&
        !isNonNegSafeInt(lc.raw_vs_calibrated_winner_flips))
    ) {
      return false;
    }
  }
  return true;
}

function isValidCloseoutGasComparison(entry, mode, expectedGas, mainnetQuantiles) {
  if (!hasExactKeys(entry, closeoutGasComparisonKeys)) return false;
  const expectedRc = closeoutExecutorModeToMainnetClass[mode];
  if (
    entry.executor_mode !== mode ||
    entry.mainnet_route_class !== expectedRc ||
    !isPosSafeInt(entry.executed_gas_used) ||
    entry.executed_gas_used !== expectedGas ||
    !Array.isArray(entry.executed_scenarios) ||
    !entry.executed_scenarios.every(isCleanNonEmptyStr) ||
    !isNonNegSafeInt(entry.mainnet_sample_count) ||
    entry.mainnet_sample_count !== mainnetQuantiles.n
  ) {
    return false;
  }
  if (
    mainnetQuantiles.n === 0 ||
    mainnetQuantiles.min === null ||
    mainnetQuantiles.p25 === null ||
    mainnetQuantiles.median === null
  ) {
    return entry.mainnet_min_gas === null &&
      entry.mainnet_p25_gas === null &&
      entry.mainnet_median_gas === null &&
      entry.delta_vs_median_gas === null &&
      entry.savings_vs_median_bps === null &&
      entry.delta_vs_p25_gas === null &&
      entry.savings_vs_p25_bps === null &&
      entry.delta_vs_min_gas === null &&
      entry.savings_vs_min_bps === null &&
      entry.beats_mainnet_min === null;
  }
  const gMin = mainnetQuantiles.min;
  const gP25 = mainnetQuantiles.p25;
  const gMed = mainnetQuantiles.median;
  const expSavMed = gMed <= 0 ? null : closeoutSavingsBps(gMed, expectedGas);
  const expSavP25 = gP25 <= 0 ? null : closeoutSavingsBps(gP25, expectedGas);
  const expSavMin = gMin <= 0 ? null : closeoutSavingsBps(gMin, expectedGas);
  return entry.mainnet_min_gas === gMin &&
    entry.mainnet_p25_gas === gP25 &&
    entry.mainnet_median_gas === gMed &&
    Number.isSafeInteger(entry.delta_vs_median_gas) &&
    entry.delta_vs_median_gas === expectedGas - gMed &&
    entry.savings_vs_median_bps === expSavMed &&
    Number.isSafeInteger(entry.delta_vs_p25_gas) &&
    entry.delta_vs_p25_gas === expectedGas - gP25 &&
    entry.savings_vs_p25_bps === expSavP25 &&
    Number.isSafeInteger(entry.delta_vs_min_gas) &&
    entry.delta_vs_min_gas === expectedGas - gMin &&
    entry.savings_vs_min_bps === expSavMin &&
    entry.beats_mainnet_min === (expectedGas < gMin);
}

function isValidCampaignCloseout(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (!section.available) {
    return section.schema == null &&
      section.report_sha256 == null &&
      section.chain_id == null &&
      section.requests_used == null &&
      section.campaign_progress == null &&
      section.empirical_regime_validation == null &&
      section.executor_gas_benchmarks == null &&
      section.safety_and_gate_status == null;
  }
  if (
    section.schema !== "oasis.reth-campaign-closeout.v1" ||
    !isSha256(section.report_sha256) ||
    section.chain_id !== 1 ||
    section.requests_used !== 0
  ) {
    return false;
  }

  const safety = section.safety_and_gate_status;
  if (
    !hasExactKeys(safety, closeoutSafetyKeys) ||
    !isLockedNonAuthority(safety) ||
    safety.static_three_pool_5bps_gate_status !== closeoutStaticGateStatus
  ) {
    return false;
  }

  const cp = section.campaign_progress;
  const hasLegacyProgress = hasExactKeys(cp, closeoutLegacyProgressKeys);
  const hasWave41Progress = hasExactKeys(cp, closeoutProgressKeys);
  if (
    (!hasLegacyProgress && !hasWave41Progress) ||
    !isNonNegSafeInt(cp.runs_completed) ||
    !isPosSafeInt(cp.target_runs) ||
    !isBpsInt(cp.completion_bps) ||
    cp.completion_bps !== closeoutCompletionBps(cp.runs_completed, cp.target_runs) ||
    typeof cp.campaign_complete !== "boolean" ||
    cp.campaign_complete !== (cp.runs_completed >= cp.target_runs) ||
    !isNonNegSafeInt(cp.from_block) ||
    !isNonNegSafeInt(cp.to_block) ||
    cp.to_block < cp.from_block ||
    !isNonNegSafeInt(cp.blocks_span) ||
    cp.blocks_span !== cp.to_block - cp.from_block + 1 ||
    typeof cp.zero_gap_verified !== "boolean" ||
    !isNonNegSafeInt(cp.unique_receipts) ||
    !isNonNegSafeInt(cp.conservation_verified_count) ||
    cp.conservation_verified_count > cp.unique_receipts ||
    !isPosSafeInt(cp.attribution_runs_scanned) ||
    !isNonNegSafeInt(cp.attribution_raw_logs_verified_runs) ||
    cp.attribution_raw_logs_verified_runs > cp.attribution_runs_scanned ||
    !isUintStr(cp.total_reth_burned_wei) ||
    !isUintStr(cp.total_eth_redeemed_wei) ||
    !isNonNegSafeInt(cp.requests_used) ||
    !isNonNegSafeInt(cp.rpc_cost_usd_micros)
  ) {
    return false;
  }
  if (hasWave41Progress) {
    const spanSec = cp.forward_event_span_seconds;
    if (spanSec !== null && !isNonNegSafeInt(spanSec)) return false;
    if (typeof cp.seven_day_window_satisfied !== "boolean") return false;
    const expectedSevenDay = cp.runs_completed >= cp.target_runs &&
      cp.zero_gap_verified === true &&
      spanSec !== null &&
      spanSec >= sevenDayWindowSeconds;
    if (cp.seven_day_window_satisfied !== expectedSevenDay) return false;
  }

  const ev = section.empirical_regime_validation;
  if (
    !hasExactKeys(ev, closeoutRegimeKeys) ||
    !isNonNegSafeInt(ev.unknown_base_fee_count) ||
    ev.unknown_base_fee_count > cp.unique_receipts ||
    !hasExactKeys(ev.true_base_fee_buckets, attributionBaseFeeBuckets) ||
    !hasExactKeys(ev.bidding_channels, closeoutCoreRouteClasses)
  ) {
    return false;
  }
  let bucketSum = 0;
  for (const key of attributionBaseFeeBuckets) {
    const b = ev.true_base_fee_buckets[key];
    if (
      !hasExactKeys(b, closeoutRegimeBucketKeys) ||
      !isNonNegSafeInt(b.total_receipts) ||
      !isNonNegSafeInt(b.inventory_only_count) ||
      !isNonNegSafeInt(b.direct_eth_reth_count) ||
      !isNonNegSafeInt(b.wsteth_two_hop_count) ||
      b.inventory_only_count + b.direct_eth_reth_count + b.wsteth_two_hop_count > b.total_receipts ||
      !isOptBpsInt(b.inventory_only_share_bps) ||
      !isOptBpsInt(b.direct_eth_reth_share_bps) ||
      !isOptBpsInt(b.wsteth_two_hop_share_bps) ||
      b.inventory_only_share_bps !== closeoutShareBpsOrNull(b.inventory_only_count, b.total_receipts) ||
      b.direct_eth_reth_share_bps !== closeoutShareBpsOrNull(b.direct_eth_reth_count, b.total_receipts) ||
      b.wsteth_two_hop_share_bps !== closeoutShareBpsOrNull(b.wsteth_two_hop_count, b.total_receipts) ||
      !isUintStr(b.total_reth_burned_wei)
    ) {
      return false;
    }
    bucketSum += b.total_receipts;
  }
  if (bucketSum !== cp.unique_receipts - ev.unknown_base_fee_count) return false;

  const lowB = ev.true_base_fee_buckets.lt_0_1_gwei;
  const midB = ev.true_base_fee_buckets["0_3_to_0_6_gwei"];
  const highB = ev.true_base_fee_buckets["0_6_to_1_5_gwei"];
  const gte15B = ev.true_base_fee_buckets.gte_1_5_gwei;
  if (
    ev.low_base_fee_inventory_share_bps !== lowB.inventory_only_share_bps ||
    ev.mid_base_fee_inventory_share_bps !== midB.inventory_only_share_bps ||
    ev.high_base_fee_inventory_share_bps !== highB.inventory_only_share_bps
  ) {
    return false;
  }
  const lowTot = lowB.total_receipts;
  const lowInv = lowB.inventory_only_count;
  const elevTot = midB.total_receipts + highB.total_receipts + gte15B.total_receipts;
  const elevInv = midB.inventory_only_count + highB.inventory_only_count + gte15B.inventory_only_count;
  if (ev.elevated_base_fee_inventory_share_bps !== closeoutShareBpsOrNull(elevInv, elevTot)) {
    return false;
  }
  const expRises = lowTot === 0 || elevTot === 0
    ? null
    : (BigInt(elevInv) * BigInt(lowTot) > BigInt(lowInv) * BigInt(elevTot));
  if (ev.inventory_share_rises_with_base_fee !== expRises) return false;

  const above06Tot = highB.total_receipts + gte15B.total_receipts;
  const highWst = highB.wsteth_two_hop_count + gte15B.wsteth_two_hop_count;
  if (
    ev.above_0_6_gwei_total_receipts !== above06Tot ||
    ev.high_base_fee_wsteth_receipts !== highWst
  ) {
    return false;
  }
  const expElim = above06Tot === 0 ? null : highWst === 0;
  if (ev.wsteth_eliminated_above_0_6_gwei !== expElim) return false;

  for (const rc of closeoutCoreRouteClasses) {
    const ch = ev.bidding_channels[rc];
    if (
      !hasExactKeys(ch, closeoutBiddingKeys) ||
      !isNonNegSafeInt(ch.known_priority_fee_count) ||
      !isNonNegSafeInt(ch.unknown_priority_fee_count) ||
      !isNonNegSafeInt(ch.zero_priority_fee_count) ||
      !isNonNegSafeInt(ch.positive_priority_fee_count) ||
      ch.zero_priority_fee_count + ch.positive_priority_fee_count !== ch.known_priority_fee_count ||
      ch.zero_priority_share_bps !== closeoutShareBpsOrNull(ch.zero_priority_fee_count, ch.known_priority_fee_count) ||
      !isUintStr(ch.priority_fee_paid_sum_wei)
    ) {
      return false;
    }
    if (ch.known_priority_fee_count === 0) {
      if (ch.median_priority_fee_wei !== null) return false;
    } else if (!isNonNegIntOrUintStr(ch.median_priority_fee_wei)) {
      return false;
    }
  }
  if (
    ev.inventory_zero_priority_share_bps !== ev.bidding_channels.inventory_only.zero_priority_share_bps ||
    ev.direct_zero_priority_share_bps !== ev.bidding_channels.direct_eth_reth.zero_priority_share_bps ||
    ev.wsteth_zero_priority_share_bps !== ev.bidding_channels.wsteth_two_hop.zero_priority_share_bps
  ) {
    return false;
  }

  if (
    !isNonNegSafeInt(ev.burn_size_whale_total_receipts) ||
    !isNonNegSafeInt(ev.burn_size_whale_direct_receipts) ||
    ev.burn_size_whale_direct_receipts > ev.burn_size_whale_total_receipts ||
    ev.burn_size_whale_total_receipts > cp.unique_receipts ||
    ev.burn_size_direct_whale_share_bps !== closeoutShareBpsOrNull(
      ev.burn_size_whale_direct_receipts,
      ev.burn_size_whale_total_receipts
    ) ||
    !isUintStr(ev.wsteth_reth_burned_wei) ||
    !isUintStr(ev.direct_reth_burned_wei)
  ) {
    return false;
  }
  const wstWei = BigInt(ev.wsteth_reth_burned_wei);
  const dirWei = BigInt(ev.direct_reth_burned_wei);
  const ratio = ev.wsteth_vs_direct_volume_ratio;
  if (dirWei === 0n) {
    if (ratio !== null) return false;
  } else {
    if (
      !hasExactKeys(ratio, ["numerator", "denominator"]) ||
      !isNonNegIntOrUintStr(ratio.numerator) ||
      !isPosIntOrUintStr(ratio.denominator)
    ) {
      return false;
    }
    const rNum = BigInt(ratio.numerator);
    const rDen = BigInt(ratio.denominator);
    if (bigintGcd(rNum, rDen) !== 1n || rNum * dirWei !== wstWei * rDen) return false;
  }

  const gb = section.executor_gas_benchmarks;
  if (
    !hasExactKeys(gb, closeoutGasBenchmarksKeys) ||
    !hasExactKeys(gb.mainnet_gas_used_by_route_class, closeoutCoreRouteClasses) ||
    !closeoutCoreRouteClasses.every(
      rc => isValidCloseoutGasQuantiles(gb.mainnet_gas_used_by_route_class[rc])
    )
  ) {
    return false;
  }
  if (gb.pbs_drill_summary === null) {
    return gb.osaka_anvil_vs_mainnet === null;
  }
  if (!isValidCloseoutPbsSummary(gb.pbs_drill_summary)) {
    return false;
  }
  const invGas = Object.hasOwn(gb.pbs_drill_summary, "executed_inventory_gas_used")
    ? gb.pbs_drill_summary.executed_inventory_gas_used
    : null;
  const expectInventoryCmp =
    invGas !== null && gb.mainnet_gas_used_by_route_class.inventory_only.n > 0;
  const expectedVsKeys = expectInventoryCmp ? closeoutExecutorModes : closeoutAtomicModes;
  if (!hasExactKeys(gb.osaka_anvil_vs_mainnet, expectedVsKeys)) {
    return false;
  }
  for (const mode of closeoutAtomicModes) {
    const execGas = gb.pbs_drill_summary.executed_atomic_gas_used[mode];
    const cmp = gb.osaka_anvil_vs_mainnet[mode];
    if (execGas === null) {
      if (cmp !== null) return false;
    } else {
      const mainnetRc = closeoutExecutorModeToMainnetClass[mode];
      if (!isValidCloseoutGasComparison(cmp, mode, execGas, gb.mainnet_gas_used_by_route_class[mainnetRc])) {
        return false;
      }
    }
  }
  if (expectInventoryCmp) {
    if (
      !isValidCloseoutGasComparison(
        gb.osaka_anvil_vs_mainnet.inventory,
        "inventory",
        invGas,
        gb.mainnet_gas_used_by_route_class.inventory_only
      )
    ) {
      return false;
    }
  }
  return true;
}

function isValidInflowCounterfactualEntry(entry) {
  if (!hasExactKeys(entry, inflowCfEntryKeys)) return false;
  if (
    !isNonNegSafeInt(entry.receipts_evaluated) ||
    !isNonNegSafeInt(entry.gas_beats_observed_count) ||
    entry.gas_beats_observed_count > entry.receipts_evaluated ||
    !isBpsInt(entry.gas_beats_observed_share_bps) ||
    entry.gas_beats_observed_share_bps !==
      inflowShareBps(entry.gas_beats_observed_count, entry.receipts_evaluated) ||
    !isUintStr(entry.total_base_fee_savings_wei) ||
    !isUintStr(entry.total_effective_fee_savings_wei) ||
    !isUintStr(entry.elevated_base_fee_ge_0_3_gwei_savings_wei)
  ) {
    return false;
  }
  if (entry.receipts_evaluated === 0) {
    if (entry.median_gas_delta !== null) return false;
  } else if (!Number.isSafeInteger(entry.median_gas_delta)) {
    return false;
  }
  const bf = BigInt(entry.total_base_fee_savings_wei);
  const eff = BigInt(entry.total_effective_fee_savings_wei);
  const elev = BigInt(entry.elevated_base_fee_ge_0_3_gwei_savings_wei);
  if (elev < 0n || elev > bf || bf > eff) return false;
  if (entry.gas_beats_observed_count === 0 && (bf !== 0n || eff !== 0n || elev !== 0n)) {
    return false;
  }
  return true;
}

function isValidInflowBacktest(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (!section.available) {
    return section.schema == null &&
      section.report_sha256 == null &&
      section.chain_id == null &&
      section.requests_used == null &&
      section.from_block == null &&
      section.to_block == null &&
      section.block_span == null &&
      section.panel_sha256 == null &&
      section.gas_model == null &&
      section.inflow_dominance == null &&
      section.inflow_buckets == null &&
      section.burn_clustering == null &&
      section.counterfactual_packed_gas_edge == null;
  }
  if (
    section.schema !== "oasis.reth-inflow-event-backtest.v1" ||
    !isSha256(section.report_sha256) ||
    !isSha256(section.panel_sha256) ||
    section.chain_id !== 1 ||
    section.requests_used !== 0 ||
    !isNonNegSafeInt(section.from_block) ||
    !isNonNegSafeInt(section.to_block) ||
    !isPosSafeInt(section.block_span) ||
    section.from_block > section.to_block ||
    section.block_span !== section.to_block - section.from_block + 1
  ) {
    return false;
  }

  const gm = section.gas_model;
  const isLegacyGm = hasExactKeys(gm, inflowGasModelKeys);
  const isDualTierGm = hasExactKeys(gm, inflowGasModelDualTierKeys);
  if (
    (!isLegacyGm && !isDualTierGm) ||
    !isPosSafeInt(gm.inventory_0d_gas) ||
    !isPosSafeInt(gm.ekubo_0d_gas) ||
    !isPosSafeInt(gm.wsteth_0d_gas) ||
    !isNonNegSafeInt(gm.minipool_gas_increment) ||
    !inflowGas0dSources.has(gm.inventory_0d_gas_source) ||
    !inflowGas0dSources.has(gm.ekubo_0d_gas_source) ||
    !inflowGas0dSources.has(gm.wsteth_0d_gas_source) ||
    !inflowGasIncSources.has(gm.minipool_gas_increment_source) ||
    gm.elevated_base_fee_threshold_wei !== inflowElevatedBaseFeeWei ||
    typeof gm.counterfactual_caveat !== "string" ||
    !gm.counterfactual_caveat.trim()
  ) {
    return false;
  }
  if (
    isDualTierGm &&
    (!isNonNegSafeInt(gm.additional_minipool_gas_increment) ||
      !inflowGasIncSources.has(gm.additional_minipool_gas_increment_source))
  ) {
    return false;
  }

  const dom = section.inflow_dominance;
  const buckets = section.inflow_buckets;
  if (
    !hasExactKeys(dom, inflowDominanceKeys) ||
    !hasExactKeys(buckets, inflowBuckets) ||
    !isNonNegSafeInt(dom.total_receipts)
  ) {
    return false;
  }
  const counts = {};
  for (const bName of inflowBuckets) {
    const b = buckets[bName];
    if (
      !hasExactKeys(b, inflowBucketKeys) ||
      !isNonNegSafeInt(b.receipts_count) ||
      !isBpsInt(b.share_bps) ||
      b.share_bps !== inflowShareBps(b.receipts_count, dom.total_receipts) ||
      !isUintStr(b.total_reth_burned_wei) ||
      !isUintStr(b.total_eth_redeemed_wei) ||
      !isUintStr(b.total_priority_fee_wei) ||
      !isValidCloseoutGasQuantiles(b.gas_used_stats) ||
      b.gas_used_stats.n !== b.receipts_count ||
      !(b.median_base_fee_wei === null || isNonNegSafeInt(b.median_base_fee_wei)) ||
      !(b.median_priority_fee_wei === null || isNonNegSafeInt(b.median_priority_fee_wei)) ||
      !isNonNegSafeInt(b.top_of_block_tx_index_0_count) ||
      !isNonNegSafeInt(b.early_block_tx_index_le_3_count) ||
      b.top_of_block_tx_index_0_count > b.early_block_tx_index_le_3_count ||
      b.early_block_tx_index_le_3_count > b.receipts_count
    ) {
      return false;
    }
    if (
      b.receipts_count === 0 &&
      (b.total_reth_burned_wei !== "0" ||
        b.total_eth_redeemed_wei !== "0" ||
        b.total_priority_fee_wei !== "0" ||
        b.median_base_fee_wei !== null ||
        b.median_priority_fee_wei !== null)
    ) {
      return false;
    }
    counts[bName] = b.receipts_count;
  }

  const c0 = counts["0d"];
  const c1 = counts["1d"];
  const c2 = counts["2d"];
  const c3 = counts["3d"];
  const c4 = counts["4d_plus"];
  if (c0 + c1 + c2 + c3 + c4 !== dom.total_receipts) return false;
  const bundled = dom.total_receipts - c0;
  const cov01 = c0 + c1;
  const cov012 = c0 + c1 + c2;
  let expectedDom = null;
  if (dom.total_receipts > 0) {
    let bestCount = -1;
    for (const bName of inflowBuckets) {
      if (counts[bName] > bestCount) {
        bestCount = counts[bName];
        expectedDom = bName;
      }
    }
  }
  if (
    dom.zero_minipool_receipts !== c0 ||
    dom.zero_minipool_share_bps !== inflowShareBps(c0, dom.total_receipts) ||
    dom.bundled_minipool_receipts !== bundled ||
    dom.bundled_minipool_share_bps !== inflowShareBps(bundled, dom.total_receipts) ||
    dom.single_minipool_receipts !== c1 ||
    dom.single_minipool_share_bps !== inflowShareBps(c1, dom.total_receipts) ||
    dom.packed_0d_1d_coverage_receipts !== cov01 ||
    dom.packed_0d_1d_coverage_bps !== inflowShareBps(cov01, dom.total_receipts) ||
    dom.packed_0d_1d_2d_coverage_receipts !== cov012 ||
    dom.packed_0d_1d_2d_coverage_bps !== inflowShareBps(cov012, dom.total_receipts) ||
    dom.dominant_minipool_bucket !== expectedDom
  ) {
    return false;
  }

  const cl = section.burn_clustering;
  if (
    !hasExactKeys(cl, inflowBurnClusteringKeys) ||
    !isNonNegSafeInt(cl.total_burns) ||
    cl.total_burns < dom.total_receipts ||
    !isNonNegSafeInt(cl.unique_burn_blocks) ||
    !isNonNegSafeInt(cl.multi_burn_blocks) ||
    !isNonNegSafeInt(cl.tx_index_0_count) ||
    !isNonNegSafeInt(cl.tx_index_1_to_3_count) ||
    !isNonNegSafeInt(cl.tx_index_4_to_10_count) ||
    !isNonNegSafeInt(cl.tx_index_gt_10_count) ||
    cl.block_span !== section.block_span ||
    cl.unique_burn_blocks > cl.total_burns ||
    cl.unique_burn_blocks > cl.block_span ||
    cl.multi_burn_blocks > cl.unique_burn_blocks ||
    cl.unique_burn_blocks + cl.multi_burn_blocks > cl.total_burns ||
    (cl.total_burns > cl.unique_burn_blocks) !== (cl.multi_burn_blocks > 0) ||
    cl.tx_index_0_count + cl.tx_index_1_to_3_count +
      cl.tx_index_4_to_10_count + cl.tx_index_gt_10_count !== cl.total_burns ||
    !isNonNegSafeInt(cl.burns_per_1000_blocks_bps) ||
    BigInt(cl.burns_per_1000_blocks_bps) !==
      (BigInt(cl.total_burns) * 10_000_000n) / BigInt(cl.block_span)
  ) {
    return false;
  }

  const cf = section.counterfactual_packed_gas_edge;
  if (
    !hasExactKeys(cf, inflowCfKeys) ||
    cf.is_counterfactual !== true ||
    cf.executable_profit_guarantee !== false ||
    typeof cf.disclaimer !== "string" ||
    !cf.disclaimer.trim() ||
    cf.elevated_base_fee_threshold_wei !== inflowElevatedBaseFeeWei ||
    !hasExactKeys(cf.route_class_evaluated_counts, inflowCfRouteClasses) ||
    !hasExactKeys(cf.by_bucket, inflowPackedBuckets) ||
    !isValidInflowCounterfactualEntry(cf["0d_to_2d_total"])
  ) {
    return false;
  }
  let rcSum = 0;
  for (const rc of inflowCfRouteClasses) {
    if (!isNonNegSafeInt(cf.route_class_evaluated_counts[rc])) return false;
    rcSum += cf.route_class_evaluated_counts[rc];
  }
  let sumEval = 0;
  let sumBeats = 0;
  let sumBf = 0n;
  let sumEff = 0n;
  let sumElev = 0n;
  for (const bName of inflowPackedBuckets) {
    const entry = cf.by_bucket[bName];
    if (!isValidInflowCounterfactualEntry(entry) || entry.receipts_evaluated !== counts[bName]) {
      return false;
    }
    sumEval += entry.receipts_evaluated;
    sumBeats += entry.gas_beats_observed_count;
    sumBf += BigInt(entry.total_base_fee_savings_wei);
    sumEff += BigInt(entry.total_effective_fee_savings_wei);
    sumElev += BigInt(entry.elevated_base_fee_ge_0_3_gwei_savings_wei);
  }
  const tot = cf["0d_to_2d_total"];
  return (
    tot.receipts_evaluated === cov012 &&
    tot.receipts_evaluated === sumEval &&
    rcSum === cov012 &&
    tot.gas_beats_observed_count === sumBeats &&
    BigInt(tot.total_base_fee_savings_wei) === sumBf &&
    BigInt(tot.total_effective_fee_savings_wei) === sumEff &&
    BigInt(tot.elevated_base_fee_ge_0_3_gwei_savings_wei) === sumElev
  );
}

function isValidDepositProbe(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (!section.available) {
    return section.schema == null &&
      section.report_sha256 == null &&
      section.provenance == null &&
      section.current_state == null &&
      section.deposit_summary == null &&
      section.capture_lag_summary == null;
  }
  if (
    section.schema !== "oasis.reth-deposit-pool-inflow-probe.v1" ||
    !isSha256(section.report_sha256)
  ) {
    return false;
  }

  const prov = section.provenance;
  if (
    !hasExactKeys(prov, depositProbeProvenanceKeys) ||
    prov.chain_id !== 1 ||
    typeof prov.rpc_url_redacted !== "string" ||
    !prov.rpc_url_redacted.startsWith("https://") ||
    /[\s?#@]/.test(prov.rpc_url_redacted) ||
    prov.rocket_storage_address !== depositProbeRocketStorage ||
    typeof prov.deposit_pool_address !== "string" ||
    !lowerAddrPattern.test(prov.deposit_pool_address) ||
    prov.deposit_pool_address === depositProbeZeroAddr ||
    prov.reth_address !== depositProbeRethAddress ||
    !isNonNegSafeInt(prov.from_block) ||
    !isNonNegSafeInt(prov.to_block) ||
    prov.from_block > prov.to_block ||
    typeof prov.to_block_hash !== "string" ||
    !lowerHash32Pattern.test(prov.to_block_hash) ||
    prov.to_block_hash === depositProbeZeroHash32 ||
    !isPosSafeInt(prov.to_block_timestamp) ||
    !isPosSafeInt(prov.block_span) ||
    prov.block_span !== prov.to_block - prov.from_block + 1 ||
    !isPosSafeInt(prov.requests_used) ||
    prov.rpc_cost_usd_micros !== 0 ||
    !isPosSafeInt(prov.evidence_count) ||
    prov.evidence_count > prov.requests_used ||
    !isSha256(prov.evidence_digest_sha256)
  ) {
    return false;
  }

  const cs = section.current_state;
  if (
    !hasExactKeys(cs, depositProbeCurrentStateKeys) ||
    !isUintStr(cs.deposit_pool_balance_wei) ||
    !isUintStr(cs.deposit_pool_excess_balance_wei) ||
    !isUintStr(cs.reth_total_collateral_wei) ||
    typeof cs.exchange_rate_wad !== "string" ||
    !posUintStrPattern.test(cs.exchange_rate_wad) ||
    !isUintStr(cs.max_burnable_reth_wei)
  ) {
    return false;
  }
  const expectedBurnable = (BigInt(cs.reth_total_collateral_wei) * depositProbeWad) /
    BigInt(cs.exchange_rate_wad);
  if (BigInt(cs.max_burnable_reth_wei) !== expectedBurnable) return false;

  const ds = section.deposit_summary;
  const lag = section.capture_lag_summary;
  if (
    !hasExactKeys(ds, depositProbeDepositSummaryKeys) ||
    !hasExactKeys(lag, depositProbeCaptureLagKeys) ||
    !isNonNegSafeInt(ds.total_deposits) ||
    !isNonNegSafeInt(ds.whale_deposits_ge_threshold) ||
    ds.whale_deposits_ge_threshold > ds.total_deposits ||
    typeof ds.whale_threshold_eth_wei !== "string" ||
    !posUintStrPattern.test(ds.whale_threshold_eth_wei) ||
    !isUintStr(ds.total_deposit_eth_wei) ||
    !isNonNegSafeInt(ds.total_burns_in_window) ||
    !isUintStr(ds.total_burn_eth_wei)
  ) {
    return false;
  }
  const totalDepEth = BigInt(ds.total_deposit_eth_wei);
  const whaleThresh = BigInt(ds.whale_threshold_eth_wei);
  if (ds.total_deposits === 0) {
    if (
      totalDepEth !== 0n ||
      ds.median_deposit_eth_wei !== null ||
      ds.max_deposit_eth_wei !== null ||
      ds.whale_deposits_ge_threshold !== 0
    ) {
      return false;
    }
  } else {
    if (!isUintStr(ds.median_deposit_eth_wei) || !isUintStr(ds.max_deposit_eth_wei)) {
      return false;
    }
    const medDep = BigInt(ds.median_deposit_eth_wei);
    const maxDep = BigInt(ds.max_deposit_eth_wei);
    if (medDep > maxDep || maxDep > totalDepEth) return false;
    if (ds.total_deposits === 1 && (medDep !== maxDep || maxDep !== totalDepEth)) return false;
    if (
      ds.whale_deposits_ge_threshold > 0 &&
      (maxDep < whaleThresh || totalDepEth < BigInt(ds.whale_deposits_ge_threshold) * whaleThresh)
    ) {
      return false;
    }
  }
  if (ds.total_burns_in_window === 0 && ds.total_burn_eth_wei !== "0") return false;

  if (
    !isPosSafeInt(lag.max_lag_blocks) ||
    lag.max_lag_blocks > 500 ||
    !isNonNegSafeInt(lag.paired_deposits) ||
    !isNonNegSafeInt(lag.unpaired_beyond_horizon) ||
    !isNonNegSafeInt(lag.paired_same_block_h0) ||
    !isNonNegSafeInt(lag.paired_within_1_block) ||
    !isNonNegSafeInt(lag.paired_within_5_blocks) ||
    !isBpsInt(lag.same_block_backrun_share_bps) ||
    !isBpsInt(lag.within_1_block_capture_share_bps) ||
    !isBpsInt(lag.within_5_block_capture_share_bps) ||
    !isNonNegSafeInt(lag.whale_paired_same_block_h0) ||
    !isBpsInt(lag.whale_same_block_share_bps) ||
    lag.paired_same_block_h0 > lag.paired_within_1_block ||
    lag.paired_within_1_block > lag.paired_within_5_blocks ||
    lag.paired_within_5_blocks > lag.paired_deposits ||
    lag.paired_deposits > ds.total_deposits ||
    lag.paired_deposits + lag.unpaired_beyond_horizon !== ds.total_deposits ||
    lag.whale_paired_same_block_h0 > ds.whale_deposits_ge_threshold ||
    lag.whale_paired_same_block_h0 > lag.paired_same_block_h0 ||
    (ds.total_burns_in_window === 0 && lag.paired_deposits !== 0) ||
    (lag.max_lag_blocks <= 1 && lag.paired_within_1_block !== lag.paired_deposits) ||
    (lag.max_lag_blocks <= 5 && lag.paired_within_5_blocks !== lag.paired_deposits) ||
    lag.same_block_backrun_share_bps !==
      inflowShareBps(lag.paired_same_block_h0, ds.total_deposits) ||
    lag.within_1_block_capture_share_bps !==
      inflowShareBps(lag.paired_within_1_block, ds.total_deposits) ||
    lag.within_5_block_capture_share_bps !==
      inflowShareBps(lag.paired_within_5_blocks, ds.total_deposits) ||
    lag.whale_same_block_share_bps !==
      inflowShareBps(lag.whale_paired_same_block_h0, ds.whale_deposits_ge_threshold) ||
    !isValidCloseoutGasQuantiles(lag.lag_blocks_stats) ||
    lag.lag_blocks_stats.n !== lag.paired_deposits
  ) {
    return false;
  }
  if (lag.paired_deposits > 0) {
    const st = lag.lag_blocks_stats;
    if (
      st.max > lag.max_lag_blocks ||
      (lag.paired_same_block_h0 > 0) !== (st.min === 0) ||
      (lag.paired_same_block_h0 === lag.paired_deposits) !== (st.max === 0) ||
      (lag.paired_within_1_block > 0) !== (st.min <= 1) ||
      (lag.paired_within_1_block === lag.paired_deposits) !== (st.max <= 1) ||
      (lag.paired_within_5_blocks > 0) !== (st.min <= 5) ||
      (lag.paired_within_5_blocks === lag.paired_deposits) !== (st.max <= 5)
    ) {
      return false;
    }
  }
  return true;
}

function isValidMinipoolScan(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (!section.available) {
    return section.schema == null &&
      section.report_sha256 == null &&
      section.provenance == null &&
      section.network_state == null &&
      section.scan_summary == null &&
      section.top_candidates == null;
  }
  if (
    section.schema !== "oasis.reth-active-minipool-scan.v1" ||
    !isSha256(section.report_sha256)
  ) {
    return false;
  }

  const prov = section.provenance;
  if (
    !hasExactKeys(prov, minipoolScanProvenanceKeys) ||
    prov.chain_id !== 1 ||
    typeof prov.rpc_url_redacted !== "string" ||
    !prov.rpc_url_redacted.startsWith("https://") ||
    /[\s?#@]/.test(prov.rpc_url_redacted) ||
    prov.rocket_storage_address !== depositProbeRocketStorage ||
    typeof prov.minipool_manager_address !== "string" ||
    !lowerAddrPattern.test(prov.minipool_manager_address) ||
    prov.minipool_manager_address === depositProbeZeroAddr ||
    typeof prov.deposit_pool_address !== "string" ||
    !lowerAddrPattern.test(prov.deposit_pool_address) ||
    prov.deposit_pool_address === depositProbeZeroAddr ||
    prov.reth_address !== depositProbeRethAddress ||
    prov.multicall3_address !== minipoolScanMulticall3 ||
    !isNonNegSafeInt(prov.block_number) ||
    typeof prov.block_hash !== "string" ||
    !lowerHash32Pattern.test(prov.block_hash) ||
    prov.block_hash === depositProbeZeroHash32 ||
    !isPosSafeInt(prov.block_timestamp) ||
    !isUintStr(prov.base_fee_per_gas_wei) ||
    !minipoolScanModes.has(prov.scan_mode) ||
    !isPosSafeInt(prov.sample_count_requested) ||
    prov.sample_count_requested > 512 ||
    !isPosSafeInt(prov.requests_used) ||
    prov.rpc_cost_usd_micros !== 0 ||
    !isPosSafeInt(prov.evidence_count) ||
    prov.evidence_count > prov.requests_used ||
    !isSha256(prov.evidence_digest_sha256)
  ) {
    return false;
  }

  const ns = section.network_state;
  if (
    !hasExactKeys(ns, minipoolScanNetworkStateKeys) ||
    !isNonNegSafeInt(ns.total_minipools_on_chain) ||
    !isNonNegSafeInt(ns.staking_minipools_on_chain) ||
    ns.staking_minipools_on_chain > ns.total_minipools_on_chain ||
    !isUintStr(ns.deposit_pool_balance_wei) ||
    !isUintStr(ns.deposit_pool_excess_balance_wei) ||
    !isUintStr(ns.reth_total_collateral_wei) ||
    typeof ns.exchange_rate_wad !== "string" ||
    !posUintStrPattern.test(ns.exchange_rate_wad) ||
    !isUintStr(ns.existing_max_burnable_reth_wei)
  ) {
    return false;
  }
  const rateWad = BigInt(ns.exchange_rate_wad);
  const expectedExistingBurnable = (BigInt(ns.reth_total_collateral_wei) * depositProbeWad) /
    rateWad;
  if (BigInt(ns.existing_max_burnable_reth_wei) !== expectedExistingBurnable) return false;

  const ss = section.scan_summary;
  if (
    !hasExactKeys(ss, minipoolScanSummaryKeys) ||
    !isNonNegSafeInt(ss.minipools_sampled) ||
    !isNonNegSafeInt(ss.multicall_failures) ||
    !isNonNegSafeInt(ss.staking_sampled) ||
    !isNonNegSafeInt(ss.non_finalised_staking_sampled) ||
    !isNonNegSafeInt(ss.with_nonzero_eth_balance) ||
    !isNonNegSafeInt(ss.excluded_refund_only_count) ||
    !isNonNegSafeInt(ss.excluded_above_8eth_count) ||
    !isNonNegSafeInt(ss.eligible_rewards_only_count) ||
    ss.minipools_sampled > prov.sample_count_requested ||
    ss.minipools_sampled > ns.total_minipools_on_chain ||
    ss.multicall_failures > ss.minipools_sampled ||
    ss.staking_sampled > ss.minipools_sampled - ss.multicall_failures ||
    ss.non_finalised_staking_sampled > ss.staking_sampled ||
    ss.with_nonzero_eth_balance > ss.non_finalised_staking_sampled ||
    ss.excluded_refund_only_count +
      ss.excluded_above_8eth_count +
      ss.eligible_rewards_only_count !==
      ss.with_nonzero_eth_balance ||
    !isUintStr(ss.total_distributable_eth_wei) ||
    !isUintStr(ss.total_protocol_share_eth_wei) ||
    !isUintStr(ss.top_1_protocol_share_eth_wei) ||
    !isUintStr(ss.top_2_protocol_share_eth_wei) ||
    !isUintStr(ss.top_8_protocol_share_eth_wei) ||
    !isUintStr(ss.top_8_max_additional_burnable_reth_wei) ||
    ss.empirical_first_minipool_gas !== minipoolScanEmpirical1stGas ||
    ss.empirical_additional_minipool_gas !== minipoolScanEmpiricalAddGas ||
    !isUintStr(ss.min_protocol_share_to_cover_1st_mp_gas_at_100bps_wei) ||
    !isNonNegSafeInt(ss.candidates_above_1st_mp_gas_breakeven_100bps) ||
    ss.candidates_above_1st_mp_gas_breakeven_100bps > ss.eligible_rewards_only_count
  ) {
    return false;
  }

  const totDist = BigInt(ss.total_distributable_eth_wei);
  const totProto = BigInt(ss.total_protocol_share_eth_wei);
  const top1 = BigInt(ss.top_1_protocol_share_eth_wei);
  const top2 = BigInt(ss.top_2_protocol_share_eth_wei);
  const top8 = BigInt(ss.top_8_protocol_share_eth_wei);
  const expectedTop8Reth = (top8 * depositProbeWad) / rateWad;
  const expectedMinShare = BigInt(minipoolScanEmpirical1stGas) *
    BigInt(prov.base_fee_per_gas_wei) *
    100n;
  if (
    top1 > top2 ||
    top2 > top8 ||
    top8 > totProto ||
    totProto > totDist ||
    BigInt(ss.top_8_max_additional_burnable_reth_wei) !== expectedTop8Reth ||
    BigInt(ss.min_protocol_share_to_cover_1st_mp_gas_at_100bps_wei) !== expectedMinShare
  ) {
    return false;
  }
  const eligible = ss.eligible_rewards_only_count;
  if (eligible === 0) {
    if (totDist !== 0n || totProto !== 0n || top1 !== 0n || top2 !== 0n || top8 !== 0n) {
      return false;
    }
  } else {
    if (totDist < BigInt(eligible) || totDist >= BigInt(eligible) * minipoolScanRewardsMaxWei) {
      return false;
    }
    if (eligible === 1 && (top1 !== top2 || top2 !== top8 || top8 !== totProto)) return false;
    if (eligible <= 2 && (top2 !== top8 || top8 !== totProto)) return false;
    if (eligible <= 8 && top8 !== totProto) return false;
  }

  const top = section.top_candidates;
  const expectedLen = Math.min(eligible, minipoolScanMaxTop);
  if (!Array.isArray(top) || top.length !== expectedLen) return false;

  const seenIdx = new Set();
  const seenAddr = new Set();
  let prevProto = null;
  let prevAddr = null;
  let sumTop1 = 0n;
  let sumTop2 = 0n;
  let sumTop8 = 0n;
  let sumProto = 0n;
  let sumDist = 0n;
  let passCount = 0;

  for (let i = 0; i < top.length; i += 1) {
    const row = top[i];
    if (
      !hasExactKeys(row, minipoolScanCandidateKeys) ||
      !isNonNegSafeInt(row.index) ||
      row.index >= ns.total_minipools_on_chain ||
      seenIdx.has(row.index) ||
      typeof row.address !== "string" ||
      !lowerAddrPattern.test(row.address) ||
      row.address === depositProbeZeroAddr ||
      seenAddr.has(row.address) ||
      !posUintStrPattern.test(row.eth_balance_wei) ||
      !isUintStr(row.node_refund_balance_wei) ||
      !posUintStrPattern.test(row.distributable_balance_wei) ||
      !isUintStr(row.protocol_share_eth_wei) ||
      !isUintStr(row.node_deposit_wei) ||
      !isUintStr(row.user_deposit_wei) ||
      !isUintStr(row.node_fee_wad)
    ) {
      return false;
    }
    const ethBal = BigInt(row.eth_balance_wei);
    const refund = BigInt(row.node_refund_balance_wei);
    const dist = BigInt(row.distributable_balance_wei);
    const proto = BigInt(row.protocol_share_eth_wei);
    if (
      refund >= ethBal ||
      dist !== ethBal - refund ||
      dist >= minipoolScanRewardsMaxWei ||
      proto > dist
    ) {
      return false;
    }
    if (prevProto !== null) {
      if (proto > prevProto) return false;
      if (proto === prevProto && row.address <= prevAddr) return false;
    }
    prevProto = proto;
    prevAddr = row.address;
    seenIdx.add(row.index);
    seenAddr.add(row.address);
    if (i < 1) sumTop1 += proto;
    if (i < 2) sumTop2 += proto;
    if (i < 8) sumTop8 += proto;
    sumProto += proto;
    sumDist += dist;
    if (proto > 0n && proto >= expectedMinShare) passCount += 1;
  }

  if (sumTop1 !== top1 || sumTop2 !== top2 || sumTop8 !== top8) return false;
  if (eligible <= minipoolScanMaxTop) {
    if (
      sumDist !== totDist ||
      sumProto !== totProto ||
      passCount !== ss.candidates_above_1st_mp_gas_breakeven_100bps
    ) {
      return false;
    }
  } else {
    if (sumDist > totDist || sumProto > totProto) return false;
    if (passCount < minipoolScanMaxTop) {
      if (ss.candidates_above_1st_mp_gas_breakeven_100bps !== passCount) return false;
    } else if (ss.candidates_above_1st_mp_gas_breakeven_100bps < minipoolScanMaxTop) {
      return false;
    }
  }
  return true;
}

function isValidEip4895Probe(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (!section.available) {
    return section.schema == null &&
      section.report_sha256 == null &&
      section.provenance == null &&
      section.withdrawal_summary == null &&
      section.cooccurrence_summary == null &&
      section.capture_lag_summary == null;
  }
  if (
    section.schema !== "oasis.reth-eip4895-withdrawal-probe.v1" ||
    !isSha256(section.report_sha256)
  ) {
    return false;
  }

  const prov = section.provenance;
  if (
    !hasExactKeys(prov, eip4895ProbeProvenanceKeys) ||
    prov.chain_id !== 1 ||
    typeof prov.rpc_url_redacted !== "string" ||
    !prov.rpc_url_redacted.startsWith("https://") ||
    /[\s?#@]/.test(prov.rpc_url_redacted) ||
    prov.rocket_storage_address !== depositProbeRocketStorage ||
    typeof prov.minipool_manager_address !== "string" ||
    !lowerAddrPattern.test(prov.minipool_manager_address) ||
    prov.minipool_manager_address === depositProbeZeroAddr ||
    prov.reth_address !== depositProbeRethAddress ||
    prov.multicall3_address !== minipoolScanMulticall3 ||
    !isNonNegSafeInt(prov.from_block) ||
    !isNonNegSafeInt(prov.to_block) ||
    prov.from_block > prov.to_block ||
    typeof prov.from_block_hash !== "string" ||
    !lowerHash32Pattern.test(prov.from_block_hash) ||
    prov.from_block_hash === depositProbeZeroHash32 ||
    typeof prov.to_block_hash !== "string" ||
    !lowerHash32Pattern.test(prov.to_block_hash) ||
    prov.to_block_hash === depositProbeZeroHash32 ||
    (prov.from_block === prov.to_block && prov.from_block_hash !== prov.to_block_hash) ||
    (prov.from_block < prov.to_block && prov.from_block_hash === prov.to_block_hash) ||
    !isPosSafeInt(prov.to_block_timestamp) ||
    !isPosSafeInt(prov.block_count) ||
    prov.block_count > 240 ||
    prov.block_count !== prov.to_block - prov.from_block + 1 ||
    !isPosSafeInt(prov.requests_used) ||
    prov.rpc_cost_usd_micros !== 0 ||
    !isPosSafeInt(prov.evidence_count) ||
    prov.evidence_count !== prov.requests_used ||
    !isSha256(prov.evidence_digest_sha256)
  ) {
    return false;
  }

  const ws = section.withdrawal_summary;
  const co = section.cooccurrence_summary;
  const lag = section.capture_lag_summary;
  if (
    !hasExactKeys(ws, eip4895ProbeWithdrawalSummaryKeys) ||
    !hasExactKeys(co, eip4895ProbeCooccurrenceKeys) ||
    !hasExactKeys(lag, eip4895ProbeCaptureLagKeys) ||
    !isNonNegSafeInt(ws.total_eip4895_withdrawals) ||
    ws.total_eip4895_withdrawals > prov.block_count * eip4895ProbeMaxWithdrawalsPerBlock ||
    !isNonNegSafeInt(ws.unique_withdrawal_addresses) ||
    ws.unique_withdrawal_addresses > ws.total_eip4895_withdrawals ||
    (ws.unique_withdrawal_addresses === 0) !== (ws.total_eip4895_withdrawals === 0) ||
    !isNonNegSafeInt(ws.rp_minipool_withdrawals) ||
    ws.rp_minipool_withdrawals > ws.total_eip4895_withdrawals ||
    !isNonNegSafeInt(ws.rp_unique_minipools_hit) ||
    ws.rp_unique_minipools_hit > ws.rp_minipool_withdrawals ||
    ws.rp_unique_minipools_hit > ws.unique_withdrawal_addresses ||
    (ws.rp_unique_minipools_hit === 0) !== (ws.rp_minipool_withdrawals === 0) ||
    !isNonNegSafeInt(ws.rp_rewards_sweep_count) ||
    !isNonNegSafeInt(ws.rp_full_exit_ge_8eth_count) ||
    ws.rp_rewards_sweep_count + ws.rp_full_exit_ge_8eth_count > ws.rp_minipool_withdrawals ||
    !isBpsInt(ws.rp_withdrawal_share_bps) ||
    ws.rp_withdrawal_share_bps !==
      inflowShareBps(ws.rp_minipool_withdrawals, ws.total_eip4895_withdrawals) ||
    !isUintStr(ws.total_rp_withdrawal_eth_wei) ||
    !isUintStr(ws.rp_rewards_sweep_eth_wei) ||
    !isUintStr(ws.max_rp_rewards_sweep_eth_wei) ||
    !isNonNegSafeInt(ws.total_ether_deposited_logs) ||
    !isNonNegSafeInt(ws.total_tokens_burned_logs)
  ) {
    return false;
  }

  const totRpWei = BigInt(ws.total_rp_withdrawal_eth_wei);
  const sweepWei = BigInt(ws.rp_rewards_sweep_eth_wei);
  const maxSweepWei = BigInt(ws.max_rp_rewards_sweep_eth_wei);
  if (
    totRpWei % eip4895ProbeGweiToWei !== 0n ||
    sweepWei % eip4895ProbeGweiToWei !== 0n ||
    maxSweepWei % eip4895ProbeGweiToWei !== 0n ||
    sweepWei > totRpWei ||
    totRpWei - sweepWei < BigInt(ws.rp_full_exit_ge_8eth_count) * eip4895ProbeRewardsMaxWei ||
    (ws.rp_full_exit_ge_8eth_count === 0 && totRpWei !== sweepWei)
  ) {
    return false;
  }

  if (ws.rp_rewards_sweep_count === 0) {
    if (sweepWei !== 0n || ws.median_rp_rewards_sweep_eth_wei !== null || maxSweepWei !== 0n) {
      return false;
    }
  } else {
    if (
      typeof ws.median_rp_rewards_sweep_eth_wei !== "string" ||
      !posUintStrPattern.test(ws.median_rp_rewards_sweep_eth_wei) ||
      maxSweepWei <= 0n
    ) {
      return false;
    }
    const medSweepWei = BigInt(ws.median_rp_rewards_sweep_eth_wei);
    const sweepsBig = BigInt(ws.rp_rewards_sweep_count);
    if (
      medSweepWei % eip4895ProbeGweiToWei !== 0n ||
      medSweepWei < eip4895ProbeGweiToWei ||
      medSweepWei > maxSweepWei ||
      maxSweepWei >= eip4895ProbeRewardsMaxWei ||
      sweepWei < sweepsBig * eip4895ProbeGweiToWei ||
      sweepWei < maxSweepWei ||
      sweepWei > maxSweepWei * sweepsBig
    ) {
      return false;
    }
    if (
      ws.rp_rewards_sweep_count === 1 &&
      (medSweepWei !== maxSweepWei || maxSweepWei !== sweepWei)
    ) {
      return false;
    }
  }

  if (
    !isNonNegSafeInt(co.blocks_with_0_rp_sweeps) ||
    !isNonNegSafeInt(co.blocks_with_1_rp_sweep) ||
    !isNonNegSafeInt(co.blocks_with_2_rp_sweeps) ||
    !isNonNegSafeInt(co.blocks_with_3_rp_sweeps) ||
    !isNonNegSafeInt(co.blocks_with_4plus_rp_sweeps) ||
    !isNonNegSafeInt(co.max_rp_sweeps_in_single_block) ||
    !isNonNegSafeInt(co.multi_sweep_blocks_ge_2) ||
    co.blocks_with_0_rp_sweeps +
      co.blocks_with_1_rp_sweep +
      co.blocks_with_2_rp_sweeps +
      co.blocks_with_3_rp_sweeps +
      co.blocks_with_4plus_rp_sweeps !==
      prov.block_count ||
    co.multi_sweep_blocks_ge_2 !==
      co.blocks_with_2_rp_sweeps +
        co.blocks_with_3_rp_sweeps +
        co.blocks_with_4plus_rp_sweeps ||
    co.max_rp_sweeps_in_single_block > eip4895ProbeMaxWithdrawalsPerBlock ||
    co.max_rp_sweeps_in_single_block > ws.rp_rewards_sweep_count
  ) {
    return false;
  }
  const b4 = co.blocks_with_4plus_rp_sweeps;
  const b3 = co.blocks_with_3_rp_sweeps;
  const b2 = co.blocks_with_2_rp_sweeps;
  const b1 = co.blocks_with_1_rp_sweep;
  const maxBlk = co.max_rp_sweeps_in_single_block;
  if (
    (b4 > 0 && maxBlk < 4) ||
    (b4 === 0 && b3 > 0 && maxBlk !== 3) ||
    (b4 === 0 && b3 === 0 && b2 > 0 && maxBlk !== 2) ||
    (b4 === 0 && b3 === 0 && b2 === 0 && b1 > 0 && maxBlk !== 1) ||
    (b4 === 0 && b3 === 0 && b2 === 0 && b1 === 0 && maxBlk !== 0)
  ) {
    return false;
  }
  const baseSweeps = b1 + 2 * b2 + 3 * b3;
  if (b4 === 0) {
    if (ws.rp_rewards_sweep_count !== baseSweeps) return false;
  } else {
    if (
      ws.rp_rewards_sweep_count < baseSweeps + 4 * b4 ||
      ws.rp_rewards_sweep_count > baseSweeps + b4 * maxBlk
    ) {
      return false;
    }
    if (b4 === 1 && ws.rp_rewards_sweep_count !== baseSweeps + maxBlk) return false;
  }

  if (
    !isPosSafeInt(lag.max_lag_blocks) ||
    lag.max_lag_blocks > 240 ||
    !isNonNegSafeInt(lag.paired_rewards_sweeps) ||
    !isNonNegSafeInt(lag.unpaired_rewards_sweeps) ||
    !isNonNegSafeInt(lag.same_tx_burn_paired_count) ||
    !isNonNegSafeInt(lag.paired_same_block_h0) ||
    !isNonNegSafeInt(lag.paired_within_1_block) ||
    !isNonNegSafeInt(lag.paired_within_5_blocks) ||
    !isBpsInt(lag.same_block_capture_share_bps) ||
    !isBpsInt(lag.within_1_block_capture_share_bps) ||
    !isBpsInt(lag.within_5_block_capture_share_bps) ||
    lag.paired_same_block_h0 > lag.paired_within_1_block ||
    lag.paired_within_1_block > lag.paired_within_5_blocks ||
    lag.paired_within_5_blocks > lag.paired_rewards_sweeps ||
    lag.paired_rewards_sweeps > ws.rp_rewards_sweep_count ||
    lag.paired_rewards_sweeps + lag.unpaired_rewards_sweeps !== ws.rp_rewards_sweep_count ||
    lag.same_tx_burn_paired_count > lag.paired_rewards_sweeps ||
    (ws.total_ether_deposited_logs === 0 && lag.paired_rewards_sweeps !== 0) ||
    (ws.total_tokens_burned_logs === 0 && lag.same_tx_burn_paired_count !== 0) ||
    (lag.max_lag_blocks <= 1 && lag.paired_within_1_block !== lag.paired_rewards_sweeps) ||
    (lag.max_lag_blocks <= 5 && lag.paired_within_5_blocks !== lag.paired_rewards_sweeps) ||
    lag.same_block_capture_share_bps !==
      inflowShareBps(lag.paired_same_block_h0, ws.rp_rewards_sweep_count) ||
    lag.within_1_block_capture_share_bps !==
      inflowShareBps(lag.paired_within_1_block, ws.rp_rewards_sweep_count) ||
    lag.within_5_block_capture_share_bps !==
      inflowShareBps(lag.paired_within_5_blocks, ws.rp_rewards_sweep_count) ||
    !isValidCloseoutGasQuantiles(lag.lag_blocks_stats) ||
    lag.lag_blocks_stats.n !== lag.paired_rewards_sweeps
  ) {
    return false;
  }
  if (lag.paired_rewards_sweeps > 0) {
    const st = lag.lag_blocks_stats;
    if (
      st.max > lag.max_lag_blocks ||
      (lag.paired_same_block_h0 > 0) !== (st.min === 0) ||
      (lag.paired_same_block_h0 === lag.paired_rewards_sweeps) !== (st.max === 0) ||
      (lag.paired_within_1_block > 0) !== (st.min <= 1) ||
      (lag.paired_within_1_block === lag.paired_rewards_sweeps) !== (st.max <= 1) ||
      (lag.paired_within_5_blocks > 0) !== (st.min <= 5) ||
      (lag.paired_within_5_blocks === lag.paired_rewards_sweeps) !== (st.max <= 5)
    ) {
      return false;
    }
  }
  return true;
}

function isValidInflowTaxonomy(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (!section.available) {
    return section.schema == null &&
      section.report_sha256 == null &&
      section.provenance == null &&
      section.summary == null &&
      section.by_source_class == null &&
      section.top_senders == null;
  }
  if (
    section.schema !== "oasis.reth-inflow-taxonomy-probe.v1" ||
    !isSha256(section.report_sha256)
  ) {
    return false;
  }

  const prov = section.provenance;
  if (
    !hasExactKeys(prov, inflowTaxonomyProvenanceKeys) ||
    prov.chain_id !== 1 ||
    typeof prov.rpc_url_redacted !== "string" ||
    !prov.rpc_url_redacted.startsWith("https://") ||
    /[\s?#@]/.test(prov.rpc_url_redacted) ||
    prov.rocket_storage_address !== depositProbeRocketStorage ||
    prov.reth_address !== depositProbeRethAddress ||
    prov.multicall3_address !== minipoolScanMulticall3 ||
    !isNonNegSafeInt(prov.from_block) ||
    !isNonNegSafeInt(prov.to_block) ||
    prov.from_block > prov.to_block ||
    typeof prov.to_block_hash !== "string" ||
    !lowerHash32Pattern.test(prov.to_block_hash) ||
    prov.to_block_hash === depositProbeZeroHash32 ||
    !isPosSafeInt(prov.to_block_timestamp) ||
    !isPosSafeInt(prov.block_span) ||
    prov.block_span > inflowTaxonomyMaxBlockSpan ||
    prov.block_span !== prov.to_block - prov.from_block + 1 ||
    !isPosSafeInt(prov.requests_used) ||
    prov.rpc_cost_usd_micros !== 0 ||
    !isPosSafeInt(prov.evidence_count) ||
    prov.evidence_count !== prov.requests_used ||
    !isSha256(prov.evidence_digest_sha256)
  ) {
    return false;
  }
  for (const field of [
    "minipool_manager_address",
    "deposit_pool_address",
    "smoothing_pool_address",
    "megapool_manager_address",
  ]) {
    const addr = prov[field];
    if (
      typeof addr !== "string" ||
      !lowerAddrPattern.test(addr) ||
      addr === depositProbeZeroAddr
    ) {
      return false;
    }
  }
  if (prov.deposit_pool_address === prov.smoothing_pool_address) return false;

  const s = section.summary;
  const byCls = section.by_source_class;
  const top = section.top_senders;
  if (
    !hasExactKeys(s, inflowTaxonomySummaryKeys) ||
    !hasExactKeys(byCls, inflowTaxonomySourceClasses) ||
    !Array.isArray(top)
  ) {
    return false;
  }

  if (
    !isNonNegSafeInt(s.total_ether_deposited_events) ||
    !isNonNegSafeInt(s.total_unique_senders) ||
    s.total_unique_senders > s.total_ether_deposited_events ||
    (s.total_unique_senders === 0) !== (s.total_ether_deposited_events === 0) ||
    !isUintStr(s.total_deposited_eth_wei) ||
    !isNonNegSafeInt(s.total_tokens_burned_events) ||
    !isUintStr(s.total_burned_eth_wei) ||
    !isNonNegSafeInt(s.same_tx_burn_bundled_events) ||
    !isBpsInt(s.same_tx_burn_bundled_share_bps) ||
    !isNonNegSafeInt(s.same_block_burn_events) ||
    !isBpsInt(s.same_block_burn_share_bps) ||
    !isNonNegSafeInt(s.distribute_noarg_events) ||
    !isBpsInt(s.distribute_noarg_event_share_bps) ||
    !isUintStr(s.distribute_noarg_eth_wei) ||
    !isBpsInt(s.distribute_noarg_eth_share_bps) ||
    (s.dominant_event_source !== null &&
      (typeof s.dominant_event_source !== "string" ||
        !inflowTaxonomySourceClassSet.has(s.dominant_event_source))) ||
    (s.dominant_eth_source !== null &&
      (typeof s.dominant_eth_source !== "string" ||
        !inflowTaxonomySourceClassSet.has(s.dominant_eth_source)))
  ) {
    return false;
  }

  const totalEvents = s.total_ether_deposited_events;
  const totalUnique = s.total_unique_senders;
  const totalDepWei = BigInt(s.total_deposited_eth_wei);
  const totalBurnWei = BigInt(s.total_burned_eth_wei);
  const noargWei = BigInt(s.distribute_noarg_eth_wei);
  if (
    (totalEvents === 0 && totalDepWei !== 0n) ||
    (s.total_tokens_burned_events === 0 && totalBurnWei !== 0n) ||
    s.same_tx_burn_bundled_events > s.same_block_burn_events ||
    s.same_block_burn_events > totalEvents ||
    (s.total_tokens_burned_events === 0 &&
      (s.same_tx_burn_bundled_events !== 0 || s.same_block_burn_events !== 0)) ||
    s.same_tx_burn_bundled_share_bps !==
      inflowShareBps(s.same_tx_burn_bundled_events, totalEvents) ||
    s.same_block_burn_share_bps !== inflowShareBps(s.same_block_burn_events, totalEvents) ||
    s.distribute_noarg_events > totalEvents ||
    noargWei > totalDepWei ||
    s.distribute_noarg_event_share_bps !==
      inflowShareBps(s.distribute_noarg_events, totalEvents) ||
    s.distribute_noarg_eth_share_bps !== inflowWeiShareBps(noargWei, totalDepWei)
  ) {
    return false;
  }

  let sumEvents = 0;
  let sumEthWei = 0n;
  let sumSameTx = 0;
  let sumSameBlk = 0;
  let bestEventCls = null;
  let bestEventCnt = 0;
  let bestEthCls = null;
  let bestEthWei = 0n;

  for (const cls of inflowTaxonomySourceClasses) {
    const row = byCls[cls];
    if (
      !hasExactKeys(row, inflowTaxonomyClassRowKeys) ||
      !isNonNegSafeInt(row.events_count) ||
      !isNonNegSafeInt(row.unique_senders) ||
      row.unique_senders > row.events_count ||
      (row.unique_senders === 0) !== (row.events_count === 0) ||
      !isBpsInt(row.event_share_bps) ||
      !isUintStr(row.total_eth_wei) ||
      !isBpsInt(row.eth_share_bps) ||
      !isNonNegSafeInt(row.same_tx_burn_bundled_count) ||
      !isBpsInt(row.same_tx_burn_share_bps) ||
      !isNonNegSafeInt(row.same_block_burn_count) ||
      !isUintStr(row.max_event_eth_wei)
    ) {
      return false;
    }
    const evCnt = row.events_count;
    const ethVal = BigInt(row.total_eth_wei);
    const maxVal = BigInt(row.max_event_eth_wei);
    if (
      row.event_share_bps !== inflowShareBps(evCnt, totalEvents) ||
      row.eth_share_bps !== inflowWeiShareBps(ethVal, totalDepWei) ||
      row.same_tx_burn_bundled_count > row.same_block_burn_count ||
      row.same_block_burn_count > evCnt ||
      row.same_tx_burn_share_bps !== inflowShareBps(row.same_tx_burn_bundled_count, evCnt) ||
      (evCnt === 0 && (ethVal !== 0n || maxVal !== 0n)) ||
      (evCnt > 0 && (maxVal > ethVal || ethVal > maxVal * BigInt(evCnt))) ||
      (evCnt === 1 && maxVal !== ethVal) ||
      ((cls === "deposit_pool" || cls === "smoothing_pool") && row.unique_senders > 1) ||
      (cls === "minipool_rewards_sweep" && maxVal >= inflowTaxonomyRewardsMaxWei) ||
      (cls === "minipool_full_exit" &&
        evCnt > 0 &&
        (maxVal < inflowTaxonomyRewardsMaxWei ||
          ethVal < BigInt(evCnt) * inflowTaxonomyRewardsMaxWei))
    ) {
      return false;
    }
    sumEvents += evCnt;
    sumEthWei += ethVal;
    sumSameTx += row.same_tx_burn_bundled_count;
    sumSameBlk += row.same_block_burn_count;
    if (evCnt > bestEventCnt) {
      bestEventCnt = evCnt;
      bestEventCls = cls;
    }
    if (ethVal > bestEthWei) {
      bestEthWei = ethVal;
      bestEthCls = cls;
    }
  }

  if (
    sumEvents !== totalEvents ||
    sumEthWei !== totalDepWei ||
    sumSameTx !== s.same_tx_burn_bundled_events ||
    sumSameBlk !== s.same_block_burn_events ||
    s.dominant_event_source !== bestEventCls ||
    s.dominant_eth_source !== bestEthCls
  ) {
    return false;
  }

  let nonMpUnique = 0;
  for (const cls of inflowTaxonomyNonMinipoolClasses) {
    nonMpUnique += byCls[cls].unique_senders;
  }
  const mpSweepU = byCls.minipool_rewards_sweep.unique_senders;
  const mpExitU = byCls.minipool_full_exit.unique_senders;
  if (
    totalUnique < nonMpUnique + Math.max(mpSweepU, mpExitU) ||
    totalUnique > nonMpUnique + mpSweepU + mpExitU ||
    s.distribute_noarg_events !== byCls.megapool.events_count + byCls.node_distributor.events_count ||
    noargWei !== BigInt(byCls.megapool.total_eth_wei) + BigInt(byCls.node_distributor.total_eth_wei)
  ) {
    return false;
  }

  const expectedTopLen = Math.min(totalUnique, inflowTaxonomyMaxTopSenders);
  if (top.length !== expectedTopLen) return false;
  const seenAddrs = new Set();
  let prevEth = null;
  let prevEv = 0;
  let prevAddr = "";
  let tSumEv = 0;
  let tSumEth = 0n;
  let tSumTx = 0;
  const tCnt = Object.fromEntries(inflowTaxonomySourceClasses.map(c => [c, 0]));
  const tEv = Object.fromEntries(inflowTaxonomySourceClasses.map(c => [c, 0]));
  const tEth = Object.fromEntries(inflowTaxonomySourceClasses.map(c => [c, 0n]));
  const tTx = Object.fromEntries(inflowTaxonomySourceClasses.map(c => [c, 0]));
  const tMax = Object.fromEntries(inflowTaxonomySourceClasses.map(c => [c, 0n]));

  for (const row of top) {
    if (
      !hasExactKeys(row, inflowTaxonomyTopSenderKeys) ||
      typeof row.address !== "string" ||
      !lowerAddrPattern.test(row.address) ||
      row.address === depositProbeZeroAddr ||
      seenAddrs.has(row.address) ||
      typeof row.source_class !== "string" ||
      !inflowTaxonomySourceClassSet.has(row.source_class) ||
      !isPosSafeInt(row.events_count) ||
      !isUintStr(row.total_eth_wei) ||
      !isNonNegSafeInt(row.same_tx_burn_bundled_count) ||
      row.same_tx_burn_bundled_count > row.events_count ||
      (s.total_tokens_burned_events === 0 && row.same_tx_burn_bundled_count !== 0) ||
      !isUintStr(row.max_event_eth_wei)
    ) {
      return false;
    }
    if ((row.address === prov.deposit_pool_address) !== (row.source_class === "deposit_pool")) {
      return false;
    }
    if ((row.address === prov.smoothing_pool_address) !== (row.source_class === "smoothing_pool")) {
      return false;
    }
    const ethVal = BigInt(row.total_eth_wei);
    const maxVal = BigInt(row.max_event_eth_wei);
    if (
      maxVal > ethVal ||
      ethVal > maxVal * BigInt(row.events_count) ||
      (row.events_count === 1 && maxVal !== ethVal) ||
      (row.source_class === "minipool_full_exit" && maxVal < inflowTaxonomyRewardsMaxWei) ||
      (row.source_class === "minipool_rewards_sweep" && maxVal >= inflowTaxonomyRewardsMaxWei)
    ) {
      return false;
    }
    if (prevEth !== null) {
      const ordered =
        ethVal < prevEth ||
        (ethVal === prevEth && row.events_count < prevEv) ||
        (ethVal === prevEth && row.events_count === prevEv && row.address > prevAddr);
      if (!ordered) return false;
    }
    prevEth = ethVal;
    prevEv = row.events_count;
    prevAddr = row.address;
    seenAddrs.add(row.address);
    tSumEv += row.events_count;
    tSumEth += ethVal;
    tSumTx += row.same_tx_burn_bundled_count;
    tCnt[row.source_class] += 1;
    tEv[row.source_class] += row.events_count;
    tEth[row.source_class] += ethVal;
    tTx[row.source_class] += row.same_tx_burn_bundled_count;
    if (maxVal > tMax[row.source_class]) tMax[row.source_class] = maxVal;
  }

  const mpTotEv = byCls.minipool_rewards_sweep.events_count + byCls.minipool_full_exit.events_count;
  const mpTotEth =
    BigInt(byCls.minipool_rewards_sweep.total_eth_wei) + BigInt(byCls.minipool_full_exit.total_eth_wei);
  const mpTotTx =
    byCls.minipool_rewards_sweep.same_tx_burn_bundled_count +
    byCls.minipool_full_exit.same_tx_burn_bundled_count;

  if (totalUnique <= inflowTaxonomyMaxTopSenders) {
    if (tSumEv !== totalEvents || tSumEth !== totalDepWei || tSumTx !== s.same_tx_burn_bundled_events) {
      return false;
    }
    for (const cls of inflowTaxonomyNonMinipoolClasses) {
      const cRow = byCls[cls];
      if (
        tCnt[cls] !== cRow.unique_senders ||
        tEv[cls] !== cRow.events_count ||
        tEth[cls] !== BigInt(cRow.total_eth_wei) ||
        tTx[cls] !== cRow.same_tx_burn_bundled_count ||
        tMax[cls] !== BigInt(cRow.max_event_eth_wei)
      ) {
        return false;
      }
    }
    if (
      tCnt.minipool_full_exit !== byCls.minipool_full_exit.unique_senders ||
      tCnt.minipool_rewards_sweep > byCls.minipool_rewards_sweep.unique_senders ||
      tEv.minipool_rewards_sweep + tEv.minipool_full_exit !== mpTotEv ||
      tEth.minipool_rewards_sweep + tEth.minipool_full_exit !== mpTotEth ||
      tTx.minipool_rewards_sweep + tTx.minipool_full_exit !== mpTotTx
    ) {
      return false;
    }
  } else {
    if (tSumEv > totalEvents || tSumEth > totalDepWei || tSumTx > s.same_tx_burn_bundled_events) {
      return false;
    }
    for (const cls of inflowTaxonomyNonMinipoolClasses) {
      const cRow = byCls[cls];
      if (
        tCnt[cls] > cRow.unique_senders ||
        tEv[cls] > cRow.events_count ||
        tEth[cls] > BigInt(cRow.total_eth_wei) ||
        tTx[cls] > cRow.same_tx_burn_bundled_count ||
        tMax[cls] > BigInt(cRow.max_event_eth_wei)
      ) {
        return false;
      }
    }
    if (
      tCnt.minipool_full_exit > byCls.minipool_full_exit.unique_senders ||
      tCnt.minipool_rewards_sweep > byCls.minipool_rewards_sweep.unique_senders ||
      tEv.minipool_rewards_sweep + tEv.minipool_full_exit > mpTotEv ||
      tEth.minipool_rewards_sweep + tEth.minipool_full_exit > mpTotEth ||
      tTx.minipool_rewards_sweep + tTx.minipool_full_exit > mpTotTx
    ) {
      return false;
    }
  }
  return true;
}

function isValidSaturnInflowScan(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (!section.available) {
    return section.schema == null &&
      section.report_sha256 == null &&
      section.provenance == null &&
      section.protocol_state == null &&
      section.summary == null &&
      section.candidates == null &&
      section.exit_locked_megapools == null;
  }
  if (
    section.schema !== "oasis.reth-saturn-inflow-scan.v1" ||
    !isSha256(section.report_sha256)
  ) {
    return false;
  }

  const prov = section.provenance;
  if (
    !hasExactKeys(prov, saturnScanProvenanceKeys) ||
    prov.chain_id !== 1 ||
    typeof prov.rpc_url_redacted !== "string" ||
    !prov.rpc_url_redacted.startsWith("https://") ||
    /[\s?#@]/.test(prov.rpc_url_redacted) ||
    prov.rocket_storage_address !== depositProbeRocketStorage ||
    prov.reth_address !== depositProbeRethAddress ||
    prov.multicall3_address !== minipoolScanMulticall3 ||
    !isNonNegSafeInt(prov.block_number) ||
    typeof prov.block_hash !== "string" ||
    !lowerHash32Pattern.test(prov.block_hash) ||
    prov.block_hash === depositProbeZeroHash32 ||
    !isPosSafeInt(prov.block_timestamp) ||
    !isUintStr(prov.base_fee_per_gas_wei) ||
    typeof prov.scan_mode !== "string" ||
    !saturnScanModes.has(prov.scan_mode) ||
    typeof prov.skip_node_distributors !== "boolean" ||
    !isPosSafeInt(prov.megapool_gas_cost) ||
    prov.megapool_gas_cost < saturnScanMinGasCost ||
    prov.megapool_gas_cost > saturnScanMaxGasCost ||
    !isPosSafeInt(prov.node_distributor_gas_cost) ||
    prov.node_distributor_gas_cost < saturnScanMinGasCost ||
    prov.node_distributor_gas_cost > saturnScanMaxGasCost ||
    !isPosSafeInt(prov.requests_used) ||
    prov.rpc_cost_usd_micros !== 0 ||
    !isPosSafeInt(prov.evidence_count) ||
    prov.evidence_count !== prov.requests_used ||
    !isSha256(prov.evidence_digest_sha256)
  ) {
    return false;
  }
  const resolvedSet = new Set();
  for (const field of [
    "node_manager_address",
    "megapool_factory_address",
    "node_distributor_factory_address",
    "deposit_pool_address",
  ]) {
    const addr = prov[field];
    if (
      typeof addr !== "string" ||
      !lowerAddrPattern.test(addr) ||
      addr === depositProbeZeroAddr
    ) {
      return false;
    }
    resolvedSet.add(addr);
  }
  if (resolvedSet.size !== 4) return false;

  const ps = section.protocol_state;
  if (
    !hasExactKeys(ps, saturnScanProtocolStateKeys) ||
    !isUintStr(ps.reth_total_collateral_wei) ||
    typeof ps.reth_exchange_rate_wad !== "string" ||
    !posUintStrPattern.test(ps.reth_exchange_rate_wad) ||
    !isUintStr(ps.deposit_pool_balance_wei) ||
    !isUintStr(ps.deposit_pool_excess_wei) ||
    !isNonNegSafeInt(ps.total_nodes_onchain) ||
    !isNonNegSafeInt(ps.nodes_scanned) ||
    ps.nodes_scanned > ps.total_nodes_onchain ||
    ps.nodes_scanned > saturnScanMaxNodesCap
  ) {
    return false;
  }

  const s = section.summary;
  const cands = section.candidates;
  const locked = section.exit_locked_megapools;
  if (
    !hasExactKeys(s, saturnScanSummaryKeys) ||
    !Array.isArray(cands) ||
    !Array.isArray(locked)
  ) {
    return false;
  }

  if (
    !isNonNegSafeInt(s.megapools_deployed) ||
    !isNonNegSafeInt(s.megapools_active_validators_total) ||
    !isNonNegSafeInt(s.megapools_with_balance) ||
    !isNonNegSafeInt(s.megapools_refund_only) ||
    !isNonNegSafeInt(s.megapools_distributable) ||
    !isUintStr(s.megapool_distributable_eth_wei) ||
    !isUintStr(s.megapool_protocol_share_eth_wei) ||
    !isNonNegSafeInt(s.megapools_exit_locked) ||
    !isUintStr(s.megapool_exit_locked_distributable_eth_wei) ||
    !isUintStr(s.megapool_exit_locked_protocol_share_eth_wei) ||
    !isUintStr(s.megapool_refund_balance_eth_wei) ||
    !isNonNegSafeInt(s.node_distributors_initialised) ||
    !isNonNegSafeInt(s.node_distributors_with_balance) ||
    !isNonNegSafeInt(s.node_distributors_distributable) ||
    !isUintStr(s.node_distributor_distributable_eth_wei) ||
    !isUintStr(s.node_distributor_protocol_share_eth_wei) ||
    !isNonNegSafeInt(s.total_distributable_candidates) ||
    !isUintStr(s.total_protocol_share_eth_wei) ||
    !isNonNegSafeInt(s.candidates_exceeding_100bps_breakeven)
  ) {
    return false;
  }

  const mpDistWei = BigInt(s.megapool_distributable_eth_wei);
  const mpProtoWei = BigInt(s.megapool_protocol_share_eth_wei);
  const mpLockDistWei = BigInt(s.megapool_exit_locked_distributable_eth_wei);
  const mpLockProtoWei = BigInt(s.megapool_exit_locked_protocol_share_eth_wei);
  const mpRefWei = BigInt(s.megapool_refund_balance_eth_wei);
  const ndDistWei = BigInt(s.node_distributor_distributable_eth_wei);
  const ndProtoWei = BigInt(s.node_distributor_protocol_share_eth_wei);
  const totProtoWei = BigInt(s.total_protocol_share_eth_wei);

  if (
    s.megapools_deployed > ps.nodes_scanned ||
    s.megapools_with_balance > s.megapools_deployed ||
    s.megapools_refund_only + s.megapools_distributable + s.megapools_exit_locked >
      s.megapools_with_balance ||
    (s.megapools_deployed === 0 && (s.megapools_active_validators_total !== 0 || mpRefWei !== 0n)) ||
    mpProtoWei > mpDistWei ||
    (s.megapools_distributable === 0 && (mpDistWei !== 0n || mpProtoWei !== 0n)) ||
    (s.megapools_distributable > 0 && mpProtoWei < BigInt(s.megapools_distributable)) ||
    mpLockProtoWei > mpLockDistWei ||
    (s.megapools_exit_locked === 0 && (mpLockDistWei !== 0n || mpLockProtoWei !== 0n)) ||
    (s.megapools_exit_locked > 0 && mpLockProtoWei < BigInt(s.megapools_exit_locked)) ||
    (prov.skip_node_distributors && s.node_distributors_initialised !== 0) ||
    s.node_distributors_initialised > ps.nodes_scanned ||
    s.node_distributors_with_balance > s.node_distributors_initialised ||
    s.node_distributors_distributable > s.node_distributors_with_balance ||
    ndProtoWei > ndDistWei ||
    (s.node_distributors_distributable === 0 && (ndDistWei !== 0n || ndProtoWei !== 0n)) ||
    (s.node_distributors_distributable > 0 &&
      ndProtoWei < BigInt(s.node_distributors_distributable)) ||
    s.total_distributable_candidates !==
      s.megapools_distributable + s.node_distributors_distributable ||
    totProtoWei !== mpProtoWei + ndProtoWei ||
    s.candidates_exceeding_100bps_breakeven > s.total_distributable_candidates
  ) {
    return false;
  }

  const expectedLen = Math.min(s.total_distributable_candidates, saturnScanMaxCandidates);
  if (cands.length !== expectedLen || locked.length !== s.megapools_exit_locked) return false;

  const baseFeeWei = BigInt(prov.base_fee_per_gas_wei);
  const seenAddrs = new Set();
  let prevProto = null;
  let prevGas = null;
  let prevAddr = null;
  let mpSeen = 0;
  let mpDistSum = 0n;
  let mpProtoSum = 0n;
  let mpRefSum = 0n;
  let mpValSum = 0;
  let ndSeen = 0;
  let ndDistSum = 0n;
  let ndProtoSum = 0n;
  let passCount = 0;

  for (const row of cands) {
    if (
      !hasExactKeys(row, saturnScanCandidateKeys) ||
      typeof row.address !== "string" ||
      !lowerAddrPattern.test(row.address) ||
      row.address === depositProbeZeroAddr ||
      seenAddrs.has(row.address) ||
      typeof row.node_address !== "string" ||
      !lowerAddrPattern.test(row.node_address) ||
      row.node_address === depositProbeZeroAddr ||
      typeof row.source_kind !== "string" ||
      !saturnScanSourceKinds.has(row.source_kind) ||
      typeof row.eth_balance_wei !== "string" ||
      !posUintStrPattern.test(row.eth_balance_wei) ||
      typeof row.distributable_balance_wei !== "string" ||
      !posUintStrPattern.test(row.distributable_balance_wei) ||
      typeof row.protocol_share_eth_wei !== "string" ||
      !posUintStrPattern.test(row.protocol_share_eth_wei) ||
      !isUintStr(row.refund_value_wei) ||
      !isNonNegSafeInt(row.active_validator_count) ||
      row.exiting_validator_count !== 0 ||
      !isUintStr(row.debt_wei) ||
      !isPosSafeInt(row.gas_cost) ||
      !isUintStr(row.breakeven_base_fee_wei) ||
      row.allowlisted !== true
    ) {
      return false;
    }

    const ethWei = BigInt(row.eth_balance_wei);
    const distWei = BigInt(row.distributable_balance_wei);
    const protoWei = BigInt(row.protocol_share_eth_wei);
    const refWei = BigInt(row.refund_value_wei);
    const beWei = BigInt(row.breakeven_base_fee_wei);
    const gasBi = BigInt(row.gas_cost);
    if (protoWei < 1n || protoWei > distWei || distWei > ethWei) return false;

    if (row.source_kind === "megapool") {
      if (row.gas_cost !== prov.megapool_gas_cost) return false;
      mpSeen += 1;
      mpDistSum += distWei;
      mpProtoSum += protoWei;
      mpRefSum += refWei;
      mpValSum += row.active_validator_count;
    } else {
      if (
        prov.skip_node_distributors ||
        row.gas_cost !== prov.node_distributor_gas_cost ||
        distWei !== ethWei ||
        refWei !== 0n ||
        row.active_validator_count !== 0 ||
        row.debt_wei !== "0"
      ) {
        return false;
      }
      ndSeen += 1;
      ndDistSum += distWei;
      ndProtoSum += protoWei;
    }

    const expectedBe = (protoWei * 100n) / (10_000n * gasBi);
    if (beWei !== expectedBe) return false;

    if (prevProto !== null) {
      const lhs = prevProto * gasBi;
      const rhs = protoWei * prevGas;
      const ordered =
        lhs > rhs ||
        (lhs === rhs && prevProto > protoWei) ||
        (lhs === rhs && prevProto === protoWei && prevAddr < row.address);
      if (!ordered) return false;
    }
    prevProto = protoWei;
    prevGas = gasBi;
    prevAddr = row.address;
    seenAddrs.add(row.address);
    if (beWei >= baseFeeWei) passCount += 1;
  }

  let prevLockProto = null;
  let prevLockAddr = null;
  let lockDistSum = 0n;
  let lockProtoSum = 0n;
  let lockRefSum = 0n;
  let lockValSum = 0;

  for (const row of locked) {
    if (
      !hasExactKeys(row, saturnScanExitLockedKeys) ||
      typeof row.address !== "string" ||
      !lowerAddrPattern.test(row.address) ||
      row.address === depositProbeZeroAddr ||
      seenAddrs.has(row.address) ||
      typeof row.node_address !== "string" ||
      !lowerAddrPattern.test(row.node_address) ||
      row.node_address === depositProbeZeroAddr ||
      row.source_kind !== "megapool" ||
      typeof row.eth_balance_wei !== "string" ||
      !posUintStrPattern.test(row.eth_balance_wei) ||
      typeof row.distributable_balance_wei !== "string" ||
      !posUintStrPattern.test(row.distributable_balance_wei) ||
      typeof row.protocol_share_eth_wei !== "string" ||
      !posUintStrPattern.test(row.protocol_share_eth_wei) ||
      !isUintStr(row.refund_value_wei) ||
      !isNonNegSafeInt(row.active_validator_count) ||
      !isPosSafeInt(row.exiting_validator_count) ||
      !isUintStr(row.debt_wei) ||
      row.gas_cost !== prov.megapool_gas_cost ||
      !isUintStr(row.breakeven_base_fee_wei) ||
      row.lock_reason !== saturnScanLockReason
    ) {
      return false;
    }

    const ethWei = BigInt(row.eth_balance_wei);
    const distWei = BigInt(row.distributable_balance_wei);
    const protoWei = BigInt(row.protocol_share_eth_wei);
    const refWei = BigInt(row.refund_value_wei);
    const beWei = BigInt(row.breakeven_base_fee_wei);
    const gasBi = BigInt(row.gas_cost);
    if (protoWei < 1n || protoWei > distWei || distWei > ethWei) return false;
    if (beWei !== (protoWei * 100n) / (10_000n * gasBi)) return false;

    if (prevLockProto !== null) {
      const ordered =
        prevLockProto > protoWei ||
        (prevLockProto === protoWei && prevLockAddr < row.address);
      if (!ordered) return false;
    }
    prevLockProto = protoWei;
    prevLockAddr = row.address;
    seenAddrs.add(row.address);
    lockDistSum += distWei;
    lockProtoSum += protoWei;
    lockRefSum += refWei;
    lockValSum += row.active_validator_count;
  }

  if (lockDistSum !== mpLockDistWei || lockProtoSum !== mpLockProtoWei) {
    return false;
  }
  if (
    mpValSum + lockValSum > s.megapools_active_validators_total ||
    mpRefSum + lockRefSum + BigInt(s.megapools_refund_only) > mpRefWei
  ) {
    return false;
  }
  if (s.total_distributable_candidates <= saturnScanMaxCandidates) {
    if (
      mpSeen !== s.megapools_distributable ||
      mpDistSum !== mpDistWei ||
      mpProtoSum !== mpProtoWei ||
      ndSeen !== s.node_distributors_distributable ||
      ndDistSum !== ndDistWei ||
      ndProtoSum !== ndProtoWei ||
      passCount !== s.candidates_exceeding_100bps_breakeven
    ) {
      return false;
    }
  } else {
    if (
      mpSeen > s.megapools_distributable ||
      mpDistSum > mpDistWei ||
      mpProtoSum > mpProtoWei ||
      ndSeen > s.node_distributors_distributable ||
      ndDistSum > ndDistWei ||
      ndProtoSum > ndProtoWei
    ) {
      return false;
    }
    if (passCount < saturnScanMaxCandidates) {
      if (s.candidates_exceeding_100bps_breakeven !== passCount) return false;
    } else if (
      s.candidates_exceeding_100bps_breakeven < saturnScanMaxCandidates ||
      s.candidates_exceeding_100bps_breakeven > s.total_distributable_candidates
    ) {
      return false;
    }
  }
  return true;
}

function isValidWhaleExitSplit(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (!section.available) {
    return section.schema == null &&
      section.report_sha256 == null &&
      section.provenance == null &&
      section.summary == null &&
      section.dominant_strategy_by_base_fee == null;
  }
  if (
    section.schema !== "oasis.reth-whale-exit-split-analysis.v1" ||
    !isSha256(section.report_sha256)
  ) {
    return false;
  }

  const prov = section.provenance;
  if (
    !hasExactKeys(prov, whaleExitSplitProvenanceKeys) ||
    prov.chain_id !== 1 ||
    !isNonNegSafeInt(prov.cl_probe_block_number) ||
    typeof prov.cl_probe_block_hash !== "string" ||
    !lowerHash32Pattern.test(prov.cl_probe_block_hash) ||
    prov.cl_probe_block_hash === depositProbeZeroHash32 ||
    !isSha256(prov.cl_probe_report_sha256) ||
    !isUintStr(prov.effective_exchange_rate_wad) ||
    BigInt(prov.effective_exchange_rate_wad) < 1n ||
    typeof prov.exit_input_mode !== "string" ||
    !whaleExitSplitExitModes.has(prov.exit_input_mode) ||
    (prov.inflow_taxonomy_report_sha256 !== null && !isSha256(prov.inflow_taxonomy_report_sha256)) ||
    (prov.exit_input_mode === "inflow_taxonomy_probe") !== (prov.inflow_taxonomy_report_sha256 !== null) ||
    (prov.wsteth_source_sha256 !== null && !isSha256(prov.wsteth_source_sha256)) ||
    (prov.pbs_drill_report_sha256 !== null && !isSha256(prov.pbs_drill_report_sha256)) ||
    prov.rpc_cost_usd_micros !== 0
  ) {
    return false;
  }

  const s = section.summary;
  const dom = section.dominant_strategy_by_base_fee;
  if (
    !hasExactKeys(s, whaleExitSplitSummaryKeys) ||
    !Array.isArray(dom) ||
    dom.length === 0
  ) {
    return false;
  }
  if (
    !isPosSafeInt(s.events_modeled) ||
    s.events_modeled > whaleExitSplitMaxEvents ||
    !isUintStr(s.total_eth_collateral_modeled_wei) ||
    !isUintStr(s.total_max_burnable_reth_wei) ||
    !isNonNegSafeInt(s.multivenue_split_beats_single_cells) ||
    !isPosSafeInt(s.total_regime_cells) ||
    !isNonNegSafeInt(s.inventory_dominates_cells) ||
    !isNonNegSafeInt(s.hybrid_beats_inventory_only_cells) ||
    !isNonNegSafeInt(s.hybrid_beats_all_single_tx_cells) ||
    !isUintStr(s.optimal_winner_inventory_cap_reth_wei) ||
    !isUintStr(s.optimal_winner_aggregate_net_profit_wei) ||
    !isUintStr(s.max_multivenue_split_gain_vs_single_wei) ||
    !isSignedIntStr(s.max_hybrid_gain_vs_inventory_only_wei) ||
    !isNonNegSafeInt(s.average_optimal_burn_utilization_bps) ||
    s.average_optimal_burn_utilization_bps > 10_000 ||
    typeof s.wsteth_two_hop_enabled !== "boolean"
  ) {
    return false;
  }

  if (s.wsteth_two_hop_enabled !== (prov.wsteth_source_sha256 !== null)) return false;
  const totEth = BigInt(s.total_eth_collateral_modeled_wei);
  const totBurn = BigInt(s.total_max_burnable_reth_wei);
  const rateWad = BigInt(prov.effective_exchange_rate_wad);
  const maxBurnUpper = (totEth * depositProbeWad) / rateWad;
  const lowerBound = maxBurnUpper - BigInt(s.events_modeled) > 1n
    ? maxBurnUpper - BigInt(s.events_modeled)
    : 1n;
  if (totEth < 1n || totBurn < 1n || totBurn < lowerBound || totBurn > maxBurnUpper) {
    return false;
  }
  if (
    s.total_regime_cells < dom.length ||
    s.total_regime_cells % dom.length !== 0 ||
    s.multivenue_split_beats_single_cells > s.total_regime_cells ||
    s.inventory_dominates_cells > s.total_regime_cells ||
    s.hybrid_beats_inventory_only_cells > s.total_regime_cells ||
    s.hybrid_beats_all_single_tx_cells > s.total_regime_cells ||
    s.inventory_dominates_cells + s.hybrid_beats_all_single_tx_cells > s.total_regime_cells
  ) {
    return false;
  }

  let prevFee = null;
  let obsMaxSp = null;
  let obsMaxHy = null;
  for (const row of dom) {
    if (
      !hasExactKeys(row, whaleExitSplitDomRowKeys) ||
      !isUintStr(row.base_fee_wei) ||
      typeof row.dominant_strategy !== "string" ||
      !whaleExitSplitWinnerStrategies.has(row.dominant_strategy) ||
      (!s.wsteth_two_hop_enabled && row.dominant_strategy === "wsteth_two_hop_atomic") ||
      !isUintStr(row.best_cell_inventory_cap_reth_wei) ||
      !isUintStr(row.best_cell_total_net_profit_wei) ||
      !isUintStr(row.max_multivenue_split_gain_vs_single_wei) ||
      !isSignedIntStr(row.max_hybrid_gain_vs_inventory_only_wei)
    ) {
      return false;
    }
    const fee = BigInt(row.base_fee_wei);
    if (prevFee !== null && fee <= prevFee) return false;
    prevFee = fee;
    const sp = BigInt(row.max_multivenue_split_gain_vs_single_wei);
    const hy = BigInt(row.max_hybrid_gain_vs_inventory_only_wei);
    obsMaxSp = obsMaxSp === null || sp > obsMaxSp ? sp : obsMaxSp;
    obsMaxHy = obsMaxHy === null || hy > obsMaxHy ? hy : obsMaxHy;
  }

  const maxSp = BigInt(s.max_multivenue_split_gain_vs_single_wei);
  const maxHy = BigInt(s.max_hybrid_gain_vs_inventory_only_wei);
  if (maxSp !== obsMaxSp || maxHy !== obsMaxHy) return false;
  if ((s.multivenue_split_beats_single_cells > 0) !== (maxSp > 0n)) return false;
  if ((s.hybrid_beats_inventory_only_cells > 0) !== (maxHy > 0n)) return false;
  return true;
}

function isValidSaturnExitUnlocks(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (!section.available) {
    return section.schema == null &&
      section.report_sha256 == null &&
      section.provenance == null &&
      section.summary == null &&
      section.top_imminent_unlock == null &&
      section.watched_megapools == null &&
      section.unlock_events == null;
  }
  if (
    section.schema !== "oasis.reth-saturn-exit-unlock-probe.v1" ||
    !isSha256(section.report_sha256)
  ) {
    return false;
  }

  const prov = section.provenance;
  if (
    !hasExactKeys(prov, saturnExitUnlocksProvenanceKeys) ||
    prov.chain_id !== 1 ||
    typeof prov.rpc_url_redacted !== "string" ||
    !prov.rpc_url_redacted.startsWith("https://") ||
    /[\s?#@]/.test(prov.rpc_url_redacted) ||
    prov.reth_address !== depositProbeRethAddress ||
    prov.multicall3_address !== minipoolScanMulticall3 ||
    !isNonNegSafeInt(prov.block_number) ||
    typeof prov.block_hash !== "string" ||
    !lowerHash32Pattern.test(prov.block_hash) ||
    prov.block_hash === depositProbeZeroHash32 ||
    !isPosSafeInt(prov.block_timestamp) ||
    !isUintStr(prov.base_fee_per_gas_wei) ||
    !isPosSafeInt(prov.megapool_gas_cost) ||
    prov.megapool_gas_cost < saturnScanMinGasCost ||
    prov.megapool_gas_cost > saturnScanMaxGasCost ||
    !isPosSafeInt(prov.validator_batch_size) ||
    prov.validator_batch_size > saturnExitUnlocksMaxValBatch ||
    !isNonNegSafeInt(prov.max_pubkeys_per_megapool) ||
    prov.max_pubkeys_per_megapool > saturnExitUnlocksMaxPubkeys ||
    !isPosSafeInt(prov.requests_used) ||
    prov.rpc_cost_usd_micros !== 0 ||
    !isPosSafeInt(prov.evidence_count) ||
    prov.evidence_count !== prov.requests_used ||
    !isSha256(prov.evidence_digest_sha256)
  ) {
    return false;
  }

  const baseFields = [
    prov.baseline_scan_schema,
    prov.baseline_scan_sha256,
    prov.baseline_block_number,
    prov.baseline_block_hash,
  ];
  const allBaseNull = baseFields.every(v => v === null);
  const allBaseSet = baseFields.every(v => v !== null);
  if (!allBaseNull && !allBaseSet) return false;
  if (allBaseSet) {
    if (
      prov.baseline_scan_schema !== "oasis.reth-saturn-inflow-scan.v1" ||
      !isSha256(prov.baseline_scan_sha256) ||
      !isNonNegSafeInt(prov.baseline_block_number) ||
      prov.baseline_block_number > prov.block_number ||
      typeof prov.baseline_block_hash !== "string" ||
      !lowerHash32Pattern.test(prov.baseline_block_hash) ||
      prov.baseline_block_hash === depositProbeZeroHash32 ||
      (prov.baseline_block_number === prov.block_number && prov.baseline_block_hash !== prov.block_hash)
    ) {
      return false;
    }
  }

  if (
    !isNonNegSafeInt(prov.log_scan_blocks) ||
    prov.log_scan_blocks > saturnExitUnlocksMaxLookback
  ) {
    return false;
  }
  if (prov.log_scan_blocks === 0) {
    if (prov.log_from_block !== null || prov.log_to_block !== null) return false;
  } else if (
    !isNonNegSafeInt(prov.log_from_block) ||
    !isNonNegSafeInt(prov.log_to_block) ||
    prov.log_from_block > prov.log_to_block ||
    prov.log_to_block > prov.block_number ||
    prov.log_to_block - prov.log_from_block + 1 !== prov.log_scan_blocks
  ) {
    return false;
  }

  const s = section.summary;
  const watched = section.watched_megapools;
  const events = section.unlock_events;
  if (
    !hasExactKeys(s, saturnExitUnlocksSummaryKeys) ||
    !Array.isArray(watched) ||
    watched.length > saturnExitUnlocksMaxWatched ||
    !Array.isArray(events)
  ) {
    return false;
  }
  if (watched.length === 0 && prov.log_scan_blocks !== 0) return false;

  const seenAddrs = new Set();
  let prevSort = null;
  let stillLocked = 0;
  let unlockedCallable = 0;
  let unlockedSwept = 0;
  let totalExiting = 0;
  let totalPubkeys = 0;
  let lockedDistSum = 0n;
  let lockedProtoSum = 0n;
  let callableProtoSum = 0n;
  let totalProtoDelta = 0n;
  const mpGasBig = BigInt(prov.megapool_gas_cost);

  for (const row of watched) {
    if (
      !hasExactKeys(row, saturnExitUnlocksWatchedKeys) ||
      typeof row.address !== "string" ||
      !lowerAddrPattern.test(row.address) ||
      row.address === depositProbeZeroAddr ||
      seenAddrs.has(row.address) ||
      (row.node_address !== null && (
        typeof row.node_address !== "string" ||
        !lowerAddrPattern.test(row.node_address) ||
        row.node_address === depositProbeZeroAddr
      )) ||
      !isUintStr(row.eth_balance_wei) ||
      !isUintStr(row.distributable_balance_wei) ||
      !isUintStr(row.protocol_share_eth_wei) ||
      !isUintStr(row.refund_value_wei) ||
      !isNonNegSafeInt(row.active_validator_count) ||
      !isNonNegSafeInt(row.validator_count) ||
      row.validator_count > saturnExitUnlocksMaxValidators ||
      !isNonNegSafeInt(row.exiting_validator_count) ||
      !isNonNegSafeInt(row.locked_validator_count) ||
      row.active_validator_count > row.validator_count ||
      row.exiting_validator_count > row.validator_count ||
      row.locked_validator_count > row.validator_count ||
      !isUintStr(row.debt_wei) ||
      row.gas_cost !== prov.megapool_gas_cost ||
      !isUintStr(row.breakeven_base_fee_wei) ||
      typeof row.status !== "string" ||
      !saturnExitUnlocksStatuses.has(row.status) ||
      typeof row.unlocked_since_baseline !== "boolean" ||
      !isNonNegSafeInt(row.pubkeys_captured_count)
    ) {
      return false;
    }

    const ethWei = BigInt(row.eth_balance_wei);
    const distWei = BigInt(row.distributable_balance_wei);
    const protoWei = BigInt(row.protocol_share_eth_wei);
    if (protoWei > distWei || distWei > ethWei) return false;
    const expBe = (protoWei * 100n) / (10_000n * mpGasBig);
    if (BigInt(row.breakeven_base_fee_wei) !== expBe) return false;

    const pkMin = Math.min(
      Math.max(row.exiting_validator_count, row.locked_validator_count),
      prov.max_pubkeys_per_megapool,
    );
    const pkMax = Math.min(
      row.exiting_validator_count + row.locked_validator_count,
      row.validator_count,
      prov.max_pubkeys_per_megapool,
    );
    if (row.pubkeys_captured_count < pkMin || row.pubkeys_captured_count > pkMax) return false;

    const baseBundle = [
      row.baseline_exiting_validator_count,
      row.baseline_pending_rewards_wei,
      row.baseline_protocol_share_eth_wei,
      row.blocks_elapsed,
      row.pending_rewards_delta_wei,
      row.protocol_share_delta_wei,
      row.exiting_validator_count_delta,
    ];
    const rowBaseNull = baseBundle.every(v => v === null);
    const rowBaseSet = baseBundle.every(v => v !== null);
    if (!rowBaseNull && !rowBaseSet) return false;

    let checkedBaseExit = null;
    if (rowBaseNull) {
      if (row.protocol_share_per_1000_blocks_wei !== null || row.unlocked_since_baseline !== false) {
        return false;
      }
    } else {
      if (
        prov.baseline_block_number === null ||
        !isPosSafeInt(row.baseline_exiting_validator_count) ||
        !isUintStr(row.baseline_pending_rewards_wei) ||
        !isUintStr(row.baseline_protocol_share_eth_wei) ||
        !isNonNegSafeInt(row.blocks_elapsed) ||
        row.blocks_elapsed !== prov.block_number - prov.baseline_block_number ||
        !isSignedIntStr(row.pending_rewards_delta_wei) ||
        !isSignedIntStr(row.protocol_share_delta_wei) ||
        !Number.isSafeInteger(row.exiting_validator_count_delta)
      ) {
        return false;
      }
      const expPendDelta = distWei - BigInt(row.baseline_pending_rewards_wei);
      const expProtoDelta = protoWei - BigInt(row.baseline_protocol_share_eth_wei);
      if (
        BigInt(row.pending_rewards_delta_wei) !== expPendDelta ||
        BigInt(row.protocol_share_delta_wei) !== expProtoDelta ||
        row.exiting_validator_count_delta !==
          row.exiting_validator_count - row.baseline_exiting_validator_count ||
        row.unlocked_since_baseline !== (row.exiting_validator_count === 0)
      ) {
        return false;
      }
      if (row.blocks_elapsed === 0) {
        if (row.protocol_share_per_1000_blocks_wei !== null) return false;
      } else {
        if (!isSignedIntStr(row.protocol_share_per_1000_blocks_wei)) return false;
        const expVel = floorDivBigInt(expProtoDelta * 1_000n, BigInt(row.blocks_elapsed));
        if (BigInt(row.protocol_share_per_1000_blocks_wei) !== expVel) return false;
      }
      totalProtoDelta += expProtoDelta;
      checkedBaseExit = row.baseline_exiting_validator_count;
    }

    const expStatus = row.exiting_validator_count > 0
      ? "exit_locked"
      : protoWei > 0n
        ? "unlocked_callable"
        : (checkedBaseExit !== null && checkedBaseExit > 0)
          ? "unlocked_swept"
          : "idle";
    if (row.status !== expStatus) return false;

    const rank = row.status === "unlocked_callable" ? 0 : row.status === "exit_locked" ? 1 : 2;
    const curSort = [rank, row.exiting_validator_count, protoWei, row.address];
    if (prevSort !== null) {
      const ordered =
        prevSort[0] < curSort[0] ||
        (prevSort[0] === curSort[0] && prevSort[1] < curSort[1]) ||
        (prevSort[0] === curSort[0] && prevSort[1] === curSort[1] && prevSort[2] > curSort[2]) ||
        (prevSort[0] === curSort[0] &&
          prevSort[1] === curSort[1] &&
          prevSort[2] === curSort[2] &&
          prevSort[3] < curSort[3]);
      if (!ordered) return false;
    }
    prevSort = curSort;
    seenAddrs.add(row.address);

    if (row.status === "exit_locked") {
      stillLocked += 1;
      lockedDistSum += distWei;
      lockedProtoSum += protoWei;
    } else if (row.status === "unlocked_callable") {
      unlockedCallable += 1;
      callableProtoSum += protoWei;
    } else if (row.status === "unlocked_swept") {
      unlockedSwept += 1;
    }
    totalExiting += row.exiting_validator_count;
    totalPubkeys += row.pubkeys_captured_count;
  }

  if (prov.log_scan_blocks === 0 && events.length > 0) return false;
  let prevEv = null;
  let bundledBurns = 0;
  for (const ev of events) {
    if (
      !hasExactKeys(ev, saturnExitUnlocksEventKeys) ||
      !isNonNegSafeInt(ev.block_number) ||
      !isNonNegSafeInt(ev.log_index) ||
      prov.log_from_block === null ||
      prov.log_to_block === null ||
      ev.block_number < prov.log_from_block ||
      ev.block_number > prov.log_to_block ||
      typeof ev.tx_hash !== "string" ||
      !lowerHash32Pattern.test(ev.tx_hash) ||
      ev.tx_hash === depositProbeZeroHash32 ||
      typeof ev.megapool_address !== "string" ||
      !seenAddrs.has(ev.megapool_address) ||
      !isUintStr(ev.eth_deposited_wei) ||
      typeof ev.same_tx_burn_bundled !== "boolean"
    ) {
      return false;
    }
    if (prevEv !== null) {
      const ordered =
        prevEv[0] < ev.block_number ||
        (prevEv[0] === ev.block_number && prevEv[1] < ev.log_index);
      if (!ordered) return false;
    }
    prevEv = [ev.block_number, ev.log_index];
    if (ev.same_tx_burn_bundled) bundledBurns += 1;
  }

  if (
    s.watched_count !== watched.length ||
    s.still_exit_locked_count !== stillLocked ||
    s.unlocked_callable_count !== unlockedCallable ||
    s.unlocked_swept_count !== unlockedSwept ||
    s.total_exiting_validators !== totalExiting ||
    s.total_pubkeys_captured !== totalPubkeys ||
    s.total_locked_distributable_eth_wei !== lockedDistSum.toString() ||
    s.total_locked_protocol_share_eth_wei !== lockedProtoSum.toString() ||
    s.total_callable_protocol_share_eth_wei !== callableProtoSum.toString() ||
    s.total_protocol_share_delta_wei !== totalProtoDelta.toString() ||
    s.unlock_deposit_events_observed !== events.length ||
    s.unlock_same_tx_bundled_burns_observed !== bundledBurns
  ) {
    return false;
  }

  const top = section.top_imminent_unlock;
  if (watched.length === 0) {
    if (top !== null) return false;
  } else {
    const w0 = watched[0];
    if (
      !hasExactKeys(top, saturnExitUnlocksTopKeys) ||
      top.address !== w0.address ||
      top.node_address !== w0.node_address ||
      top.exiting_validator_count !== w0.exiting_validator_count ||
      top.locked_validator_count !== w0.locked_validator_count ||
      top.distributable_balance_wei !== w0.distributable_balance_wei ||
      top.protocol_share_eth_wei !== w0.protocol_share_eth_wei ||
      top.breakeven_base_fee_wei !== w0.breakeven_base_fee_wei ||
      top.status !== w0.status ||
      top.unlocked_since_baseline !== w0.unlocked_since_baseline ||
      top.protocol_share_delta_wei !== w0.protocol_share_delta_wei ||
      top.protocol_share_per_1000_blocks_wei !== w0.protocol_share_per_1000_blocks_wei ||
      top.pubkeys_captured_count !== w0.pubkeys_captured_count
    ) {
      return false;
    }
  }
  return true;
}

function isValidWhaleOsakaDrill(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (!section.available) {
    return section.schema == null &&
      section.report_sha256 == null &&
      section.real_state_only == null &&
      section.shadow_only == null &&
      section.raw_signed_tx_redacted == null &&
      section.provenance == null &&
      section.summary == null;
  }
  if (
    section.schema !== "oasis.reth-whale-exit-osaka-drill.v1" ||
    !isSha256(section.report_sha256) ||
    section.real_state_only !== false ||
    section.shadow_only !== true ||
    section.raw_signed_tx_redacted !== true
  ) {
    return false;
  }

  const prov = section.provenance;
  if (
    !hasExactKeys(prov, whaleOsakaDrillProvenanceKeys) ||
    prov.chain_id !== 1 ||
    typeof prov.hardfork !== "string" ||
    !whaleOsakaDrillHardforks.has(prov.hardfork) ||
    typeof prov.anvil_backend !== "string" ||
    !whaleOsakaDrillBackends.has(prov.anvil_backend) ||
    !isPosSafeInt(prov.fork_block_number) ||
    typeof prov.fork_block_hash !== "string" ||
    !lowerHash32Pattern.test(prov.fork_block_hash) ||
    prov.fork_block_hash === depositProbeZeroHash32 ||
    !isPosSafeInt(prov.state_block_number) ||
    typeof prov.state_block_hash !== "string" ||
    !lowerHash32Pattern.test(prov.state_block_hash) ||
    prov.state_block_hash === depositProbeZeroHash32 ||
    typeof prov.execution_base_fee_wei !== "string" ||
    !posUintStrPattern.test(prov.execution_base_fee_wei) ||
    typeof prov.synthetic_whale_deposit_eth_wei !== "string" ||
    !posUintStrPattern.test(prov.synthetic_whale_deposit_eth_wei) ||
    typeof prov.exchange_rate_wad !== "string" ||
    !posUintStrPattern.test(prov.exchange_rate_wad) ||
    typeof prov.max_burnable_reth_wei !== "string" ||
    !posUintStrPattern.test(prov.max_burnable_reth_wei) ||
    !isNonNegSafeInt(prov.inventory_refill_cost_bps) ||
    prov.inventory_refill_cost_bps > 10_000 ||
    !isNonNegSafeInt(prov.bribe_share_bps) ||
    prov.bribe_share_bps > 10_000
  ) {
    return false;
  }

  const s = section.summary;
  if (!hasExactKeys(s, whaleOsakaDrillSummaryKeys)) return false;
  if (
    typeof s.all_strategies_passed !== "boolean" ||
    typeof s.all_invariants_passed !== "boolean" ||
    !isNonNegSafeInt(s.strategies_executed_count) ||
    s.strategies_executed_count > whaleOsakaDrillStrategies.length ||
    !isNonNegSafeInt(s.strategies_passed_count) ||
    s.strategies_passed_count > s.strategies_executed_count ||
    typeof s.all_zero_wei_residuals !== "boolean" ||
    typeof s.all_single_tokens_burned_verified !== "boolean" ||
    typeof s.tri_split_beats_ekubo_single_all_base_fees !== "boolean" ||
    typeof s.tri_split_beats_inventory_light_all_base_fees !== "boolean"
  ) {
    return false;
  }
  if (s.all_strategies_passed !== (s.strategies_passed_count === whaleOsakaDrillStrategies.length)) {
    return false;
  }
  if (
    s.all_invariants_passed !==
      (s.all_strategies_passed && s.all_zero_wei_residuals && s.all_single_tokens_burned_verified)
  ) {
    return false;
  }

  if (
    typeof s.tri_split_active_entrypoint !== "string" ||
    !Object.hasOwn(whaleOsakaDrillEntrypointVenues, s.tri_split_active_entrypoint) ||
    !Array.isArray(s.tri_split_active_venues)
  ) {
    return false;
  }
  const expVenues = whaleOsakaDrillEntrypointVenues[s.tri_split_active_entrypoint];
  if (
    s.tri_split_active_venues.length !== expVenues.length ||
    s.tri_split_active_venues.some((v, idx) => v !== expVenues[idx])
  ) {
    return false;
  }

  if (
    !hasExactKeys(s.gas_used_by_strategy, whaleOsakaDrillStrategies) ||
    !hasExactKeys(s.calldata_bytes_by_strategy, whaleOsakaDrillStrategies) ||
    !hasExactKeys(s.reth_burned_wei_by_strategy, whaleOsakaDrillStrategies) ||
    !hasExactKeys(s.capital_deployed_reth_wei_by_strategy, whaleOsakaDrillStrategies)
  ) {
    return false;
  }
  const maxBurn = BigInt(prov.max_burnable_reth_wei);
  for (const name of whaleOsakaDrillStrategies) {
    const g = s.gas_used_by_strategy[name];
    const cd = s.calldata_bytes_by_strategy[name];
    const burnS = s.reth_burned_wei_by_strategy[name];
    const capS = s.capital_deployed_reth_wei_by_strategy[name];
    if (
      !isNonNegSafeInt(g) ||
      !isNonNegSafeInt(cd) ||
      !isUintStr(burnS) ||
      !isUintStr(capS) ||
      (s.all_strategies_passed && (g < whaleOsakaDrillMinTxGas || cd < 4)) ||
      BigInt(burnS) > maxBurn
    ) {
      return false;
    }
    if (whaleOsakaDrillAtomicSet.has(name)) {
      if (capS !== "0") return false;
    } else if (capS !== burnS) {
      return false;
    }
  }

  const winners = s.winners_by_base_fee_wei;
  if (!isPlainObject(winners)) return false;
  const wEntries = Object.entries(winners);
  if (wEntries.length === 0) return false;
  for (const [bfK, wV] of wEntries) {
    if (!posUintStrPattern.test(bfK) || typeof wV !== "string" || !whaleOsakaDrillWinnerSet.has(wV)) {
      return false;
    }
  }
  return true;
}

function isValidBeaconCountdown(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (!section.available) {
    return section.schema == null &&
      section.report_sha256 == null &&
      section.provenance == null &&
      section.summary == null &&
      section.next_unlock == null &&
      section.megapools == null;
  }
  if (
    section.schema !== "oasis.reth-beacon-unlock-countdown.v1" ||
    !isSha256(section.report_sha256)
  ) {
    return false;
  }

  const prov = section.provenance;
  if (
    !hasExactKeys(prov, beaconCountdownProvenanceKeys) ||
    prov.chain_id !== 1 ||
    typeof prov.beacon_url_redacted !== "string" ||
    !prov.beacon_url_redacted.startsWith("https://") ||
    /[\s?#@]/.test(prov.beacon_url_redacted) ||
    typeof prov.state_id !== "string" ||
    !beaconCountdownStateIds.has(prov.state_id) ||
    prov.genesis_time !== beaconCountdownGenesisTime ||
    prov.genesis_validators_root !== beaconCountdownGenesisRoot ||
    prov.slots_per_epoch !== beaconCountdownSlotsPerEpoch ||
    prov.seconds_per_slot !== beaconCountdownSecondsPerSlot ||
    !isNonNegSafeInt(prov.head_slot) ||
    prov.head_slot > beaconCountdownMaxFiniteEpoch * beaconCountdownSlotsPerEpoch ||
    !isNonNegSafeInt(prov.head_epoch) ||
    prov.head_epoch !== Math.floor(prov.head_slot / beaconCountdownSlotsPerEpoch) ||
    typeof prov.head_root !== "string" ||
    !lowerHash32Pattern.test(prov.head_root) ||
    prov.head_root === depositProbeZeroHash32 ||
    !isPosSafeInt(prov.head_timestamp_s) ||
    BigInt(prov.head_timestamp_s) !==
      BigInt(beaconCountdownGenesisTime) +
        BigInt(prov.head_slot) * BigInt(beaconCountdownSecondsPerSlot) ||
    prov.exit_unlocks_schema !== "oasis.reth-saturn-exit-unlock-probe.v1" ||
    !isSha256(prov.exit_unlocks_sha256) ||
    !isNonNegSafeInt(prov.exit_unlocks_block_number) ||
    typeof prov.exit_unlocks_block_hash !== "string" ||
    !lowerHash32Pattern.test(prov.exit_unlocks_block_hash) ||
    prov.exit_unlocks_block_hash === depositProbeZeroHash32 ||
    !isPosSafeInt(prov.validator_batch_size) ||
    prov.validator_batch_size > beaconCountdownMaxBatch ||
    !isPosSafeInt(prov.requests_used) ||
    prov.requests_used < 2 ||
    prov.rpc_cost_usd_micros !== 0 ||
    prov.evidence_count !== prov.requests_used ||
    !isSha256(prov.evidence_digest_sha256)
  ) {
    return false;
  }

  const s = section.summary;
  const mps = section.megapools;
  if (
    !hasExactKeys(s, beaconCountdownSummaryKeys) ||
    !Array.isArray(mps) ||
    mps.length > beaconCountdownMaxMegapools
  ) {
    return false;
  }

  const seenAddrs = new Set();
  let prevSort = null;
  let valsReq = 0;
  let valsRes = 0;
  let slashedTot = 0;
  let readyTot = 0;
  let farTot = 0;
  let readyNowC = 0;
  let immC = 0;
  let nearC = 0;
  let delSlC = 0;
  let delGt7dC = 0;
  let unkFarC = 0;
  let lockedProto = 0n;
  let readyProto = 0n;
  let immProto = 0n;

  for (const row of mps) {
    if (
      !hasExactKeys(row, beaconCountdownMegapoolKeys) ||
      typeof row.address !== "string" ||
      !lowerAddrPattern.test(row.address) ||
      row.address === depositProbeZeroAddr ||
      seenAddrs.has(row.address) ||
      (row.node_address !== null && (
        typeof row.node_address !== "string" ||
        !lowerAddrPattern.test(row.node_address) ||
        row.node_address === depositProbeZeroAddr
      )) ||
      typeof row.watch_status !== "string" ||
      !saturnExitUnlocksStatuses.has(row.watch_status) ||
      !isUintStr(row.protocol_share_eth_wei) ||
      !isUintStr(row.distributable_balance_wei) ||
      !isNonNegSafeInt(row.exiting_validator_count) ||
      row.exiting_validator_count > beaconCountdownMaxValidators ||
      !isNonNegSafeInt(row.exiting_pubkeys_captured) ||
      !isNonNegSafeInt(row.exiting_validators_resolved) ||
      row.exiting_validators_resolved > row.exiting_pubkeys_captured ||
      row.exiting_pubkeys_captured > row.exiting_validator_count ||
      (row.watch_status === "exit_locked") !== (row.exiting_validator_count > 0) ||
      typeof row.all_exiting_pubkeys_resolved !== "boolean" ||
      row.all_exiting_pubkeys_resolved !==
        (row.exiting_validators_resolved === row.exiting_validator_count) ||
      !isPlainObject(row.status_counts) ||
      !isNonNegSafeInt(row.slashed_count) ||
      !isNonNegSafeInt(row.ready_for_final_balance_count) ||
      !isNonNegSafeInt(row.far_future_exit_count) ||
      !isUintStr(row.total_validator_balance_gwei) ||
      typeof row.unlock_readiness !== "string" ||
      !beaconCountdownReadinessStates.has(row.unlock_readiness)
    ) {
      return false;
    }

    const protoWei = BigInt(row.protocol_share_eth_wei);
    if (protoWei > BigInt(row.distributable_balance_wei)) return false;

    const scKeys = Object.keys(row.status_counts);
    const scSorted = [...scKeys].sort();
    if (scKeys.some((k, i) => k !== scSorted[i])) return false;
    let scSum = 0;
    for (const sk of scKeys) {
      const sv = row.status_counts[sk];
      if (!beaconCountdownValStatuses.has(sk) || !isPosSafeInt(sv)) return false;
      scSum += sv;
    }
    if (scSum !== row.exiting_validators_resolved) return false;

    const minSl = (row.status_counts.active_slashed ?? 0) + (row.status_counts.exited_slashed ?? 0);
    const minRd =
      (row.status_counts.withdrawal_possible ?? 0) + (row.status_counts.withdrawal_done ?? 0);
    if (
      row.slashed_count < minSl ||
      row.slashed_count > row.exiting_validators_resolved ||
      row.ready_for_final_balance_count < minRd ||
      row.ready_for_final_balance_count > row.exiting_validators_resolved ||
      row.far_future_exit_count > row.exiting_validators_resolved ||
      (row.exiting_validators_resolved === 0 && row.total_validator_balance_gwei !== "0")
    ) {
      return false;
    }

    let expSecsBig = beaconCountdownNoneSecs;
    let expReadiness;
    if (
      row.exiting_validator_count === 0 ||
      row.exiting_validators_resolved === 0 ||
      row.far_future_exit_count > 0
    ) {
      if (
        row.max_withdrawable_epoch !== null ||
        row.earliest_unlock_slot !== null ||
        row.epochs_until_unlock !== null ||
        row.seconds_until_unlock !== null ||
        row.earliest_unlock_timestamp_s !== null
      ) {
        return false;
      }
      expReadiness = row.exiting_validator_count === 0 ? "already_unlocked" : "unknown_far_future";
    } else {
      if (
        !isNonNegSafeInt(row.max_withdrawable_epoch) ||
        row.max_withdrawable_epoch > beaconCountdownMaxFiniteEpoch ||
        !isNonNegSafeInt(row.earliest_unlock_slot) ||
        !isNonNegSafeInt(row.epochs_until_unlock) ||
        !isNonNegSafeInt(row.seconds_until_unlock) ||
        !isPosSafeInt(row.earliest_unlock_timestamp_s)
      ) {
        return false;
      }
      const expSlot = BigInt(row.max_withdrawable_epoch) * BigInt(beaconCountdownSlotsPerEpoch);
      const expEp = row.max_withdrawable_epoch > prov.head_epoch
        ? row.max_withdrawable_epoch - prov.head_epoch
        : 0;
      const slotDiff = expSlot > BigInt(prov.head_slot) ? expSlot - BigInt(prov.head_slot) : 0n;
      expSecsBig = slotDiff * BigInt(beaconCountdownSecondsPerSlot);
      const expTs =
        BigInt(beaconCountdownGenesisTime) + expSlot * BigInt(beaconCountdownSecondsPerSlot);
      if (
        BigInt(row.earliest_unlock_slot) !== expSlot ||
        row.epochs_until_unlock !== expEp ||
        BigInt(row.seconds_until_unlock) !== expSecsBig ||
        BigInt(row.earliest_unlock_timestamp_s) !== expTs
      ) {
        return false;
      }
      if (
        row.max_withdrawable_epoch <= prov.head_epoch &&
        row.ready_for_final_balance_count !== row.exiting_validators_resolved
      ) {
        return false;
      }
      if (expEp === 0 && row.all_exiting_pubkeys_resolved) {
        expReadiness = "ready_now";
      } else if (row.seconds_until_unlock <= beaconCountdownSeconds24h) {
        expReadiness = "imminent_lt_24h";
      } else if (row.seconds_until_unlock <= beaconCountdownSeconds7d) {
        expReadiness = "near_lt_7d";
      } else if (row.slashed_count > 0) {
        expReadiness = "delayed_slashed";
      } else {
        expReadiness = "delayed_gt_7d";
      }
    }
    if (row.unlock_readiness !== expReadiness) return false;

    const rank = expReadiness === "ready_now"
      ? 0
      : expReadiness === "imminent_lt_24h"
        ? 1
        : expReadiness === "near_lt_7d"
          ? 2
          : expReadiness === "delayed_gt_7d"
            ? 3
            : expReadiness === "delayed_slashed"
              ? 4
              : 5;
    const curSort = [rank, expSecsBig, protoWei, row.address];
    if (prevSort !== null) {
      const ordered =
        prevSort[0] < curSort[0] ||
        (prevSort[0] === curSort[0] && prevSort[1] < curSort[1]) ||
        (prevSort[0] === curSort[0] && prevSort[1] === curSort[1] && prevSort[2] > curSort[2]) ||
        (prevSort[0] === curSort[0] &&
          prevSort[1] === curSort[1] &&
          prevSort[2] === curSort[2] &&
          prevSort[3] < curSort[3]);
      if (!ordered) return false;
    }
    prevSort = curSort;
    seenAddrs.add(row.address);

    valsReq += row.exiting_pubkeys_captured;
    valsRes += row.exiting_validators_resolved;
    slashedTot += row.slashed_count;
    readyTot += row.ready_for_final_balance_count;
    farTot += row.far_future_exit_count;
    if (row.exiting_validator_count > 0) lockedProto += protoWei;
    if (expReadiness === "ready_now") {
      readyNowC += 1;
      readyProto += protoWei;
    } else if (expReadiness === "imminent_lt_24h") {
      immC += 1;
      immProto += protoWei;
    } else if (expReadiness === "near_lt_7d") {
      nearC += 1;
    } else if (expReadiness === "delayed_slashed") {
      delSlC += 1;
    } else if (expReadiness === "delayed_gt_7d") {
      delGt7dC += 1;
    } else if (expReadiness === "unknown_far_future") {
      unkFarC += 1;
    }
  }

  const expReqs =
    2 + (valsReq > 0 ? Math.floor((valsReq + prov.validator_batch_size - 1) / prov.validator_batch_size) : 0);
  if (prov.requests_used !== expReqs) return false;

  if (
    s.megapools_tracked !== mps.length ||
    s.validators_requested !== valsReq ||
    s.validators_resolved !== valsRes ||
    s.slashed_validators_total !== slashedTot ||
    s.ready_for_final_balance_total !== readyTot ||
    s.far_future_validators_total !== farTot ||
    s.megapools_ready_now !== readyNowC ||
    s.megapools_imminent_lt_24h !== immC ||
    s.megapools_near_lt_7d !== nearC ||
    s.megapools_delayed_slashed !== delSlC ||
    s.megapools_delayed_gt_7d !== delGt7dC ||
    s.megapools_unknown_far_future !== unkFarC ||
    s.total_locked_protocol_share_eth_wei !== lockedProto.toString() ||
    s.ready_now_protocol_share_eth_wei !== readyProto.toString() ||
    s.imminent_24h_protocol_share_eth_wei !== immProto.toString()
  ) {
    return false;
  }

  const nxt = section.next_unlock;
  if (mps.length === 0) {
    if (nxt !== null) return false;
  } else {
    const m0 = mps[0];
    if (
      !hasExactKeys(nxt, beaconCountdownNextKeys) ||
      nxt.address !== m0.address ||
      nxt.unlock_readiness !== m0.unlock_readiness ||
      nxt.epochs_until_unlock !== m0.epochs_until_unlock ||
      nxt.seconds_until_unlock !== m0.seconds_until_unlock ||
      nxt.max_withdrawable_epoch !== m0.max_withdrawable_epoch ||
      nxt.slashed_count !== m0.slashed_count ||
      nxt.protocol_share_eth_wei !== m0.protocol_share_eth_wei
    ) {
      return false;
    }
  }
  return true;
}

function isStrictlyAscendingBigIntList(arr, pattern) {
  if (!Array.isArray(arr) || arr.length === 0) return false;
  let prev = null;
  for (const item of arr) {
    if (typeof item !== "string" || !pattern.test(item)) return false;
    const v = BigInt(item);
    if (prev !== null && v <= prev) return false;
    prev = v;
  }
  return true;
}

function isValidDualDeepWhale(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (!section.available) {
    return section.schema == null &&
      section.report_sha256 == null &&
      section.shadow_only == null &&
      section.rpc_cost_usd_micros == null &&
      section.provenance == null &&
      section.parameters == null &&
      section.capacity_diagnostics == null &&
      section.summary == null;
  }
  if (
    section.schema !== "oasis.reth-dual-deep-whale-split.v1" ||
    !isSha256(section.report_sha256) ||
    section.shadow_only !== true ||
    section.rpc_cost_usd_micros !== 0
  ) {
    return false;
  }

  const prov = section.provenance;
  if (
    !hasExactKeys(prov, dualDeepWhaleProvenanceKeys) ||
    prov.chain_id !== 1 ||
    !isNonNegSafeInt(prov.cl_probe_block_number) ||
    typeof prov.cl_probe_block_hash !== "string" ||
    !lowerHash32Pattern.test(prov.cl_probe_block_hash) ||
    prov.cl_probe_block_hash === depositProbeZeroHash32 ||
    !isSha256(prov.cl_probe_report_sha256) ||
    typeof prov.effective_exchange_rate_wad !== "string" ||
    !posUintStrPattern.test(prov.effective_exchange_rate_wad) ||
    typeof prov.ekubo_direct_pool_id !== "string" ||
    !lowerHash32Pattern.test(prov.ekubo_direct_pool_id) ||
    prov.ekubo_direct_pool_id === depositProbeZeroHash32 ||
    typeof prov.wsteth_curve_source !== "string" ||
    !dualDeepWhaleCurveSources.has(prov.wsteth_curve_source) ||
    typeof prov.wsteth_source_schema !== "string" ||
    prov.wsteth_source_schema.trim() === "" ||
    !isSha256(prov.wsteth_source_sha256) ||
    (prov.osaka_whale_drill_report_sha256 !== null &&
      !isSha256(prov.osaka_whale_drill_report_sha256)) ||
    (prov.wsteth_curve_source === "osaka_drill_anchored_constant_product" &&
      prov.osaka_whale_drill_report_sha256 !== prov.wsteth_source_sha256)
  ) {
    return false;
  }

  const params = section.parameters;
  if (
    !hasExactKeys(params, dualDeepWhaleParametersKeys) ||
    !isStrictlyAscendingBigIntList(params.surge_deposits_eth_wei, posUintStrPattern) ||
    !isStrictlyAscendingBigIntList(params.base_fees_wei, uintStrPattern) ||
    !isNonNegSafeInt(params.ekubo_0d_gas) ||
    params.ekubo_0d_gas < whaleOsakaDrillMinTxGas ||
    !isNonNegSafeInt(params.wsteth_two_hop_0d_gas) ||
    params.wsteth_two_hop_0d_gas < whaleOsakaDrillMinTxGas ||
    !isNonNegSafeInt(params.sequential_2tx_gas) ||
    params.sequential_2tx_gas < 2 * whaleOsakaDrillMinTxGas ||
    !isNonNegSafeInt(params.atomic_1tx_counterfactual_gas) ||
    params.atomic_1tx_counterfactual_gas < whaleOsakaDrillMinTxGas ||
    !isNonNegSafeInt(params.bribe_share_bps) ||
    params.bribe_share_bps > 10_000 ||
    !isNonNegSafeInt(params.split_grid_steps) ||
    params.split_grid_steps < 4 ||
    params.split_grid_steps > 100
  ) {
    return false;
  }

  const cap = section.capacity_diagnostics;
  const maxSurge = BigInt(params.surge_deposits_eth_wei[params.surge_deposits_eth_wei.length - 1]);
  const rate = BigInt(prov.effective_exchange_rate_wad);
  if (
    !hasExactKeys(cap, dualDeepWhaleCapacityKeys) ||
    typeof cap.max_surge_deposit_eth_wei !== "string" ||
    !posUintStrPattern.test(cap.max_surge_deposit_eth_wei) ||
    typeof cap.max_surge_burnable_reth_wei !== "string" ||
    !posUintStrPattern.test(cap.max_surge_burnable_reth_wei) ||
    !isUintStr(cap.ekubo_direct_max_fillable_reth_wei) ||
    !isUintStr(cap.wsteth_two_hop_max_fillable_reth_wei) ||
    !isUintStr(cap.combined_disjoint_max_fillable_reth_wei) ||
    BigInt(cap.max_surge_deposit_eth_wei) !== maxSurge ||
    BigInt(cap.max_surge_burnable_reth_wei) !== (maxSurge * 10n ** 18n) / rate ||
    BigInt(cap.combined_disjoint_max_fillable_reth_wei) !==
      BigInt(cap.ekubo_direct_max_fillable_reth_wei) +
        BigInt(cap.wsteth_two_hop_max_fillable_reth_wei)
  ) {
    return false;
  }

  const s = section.summary;
  const surgeCount = params.surge_deposits_eth_wei.length;
  const bfCount = params.base_fees_wei.length;
  const totalCells = surgeCount * bfCount;
  if (
    !hasExactKeys(s, dualDeepWhaleSummaryKeys) ||
    s.wsteth_curve_source !== prov.wsteth_curve_source ||
    s.surge_count !== surgeCount ||
    s.base_fee_count !== bfCount ||
    s.total_cells !== totalCells ||
    !hasExactKeys(s.winner_deployable_today_counts, dualDeepWhaleDeployableWinners) ||
    !hasExactKeys(s.winner_with_counterfactual_1tx_counts, dualDeepWhaleCfWinners) ||
    !isNonNegSafeInt(s.dual_2tx_wins_count) ||
    !isNonNegSafeInt(s.dual_1tx_wins_count) ||
    !isNonNegSafeInt(s.counterfactual_1tx_winner_flip_count) ||
    !isUintStr(s.max_dual_2tx_gain_vs_single_wei) ||
    !isUintStr(s.max_dual_1tx_gain_vs_single_wei) ||
    !isUintStr(s.max_atomic_1tx_gas_savings_wei) ||
    !isUintStr(s.max_feasible_1tx_gas_savings_wei) ||
    typeof s.recommend_1tx_savings_threshold_wei !== "string" ||
    !posUintStrPattern.test(s.recommend_1tx_savings_threshold_wei) ||
    typeof s.recommend_new_1tx_contract_entrypoint !== "boolean" ||
    typeof s.recommendation_rationale !== "string" ||
    s.recommendation_rationale.trim() === ""
  ) {
    return false;
  }

  let depSum = 0;
  for (const k of dualDeepWhaleDeployableWinners) {
    const v = s.winner_deployable_today_counts[k];
    if (!isNonNegSafeInt(v)) return false;
    depSum += v;
  }
  let cfSum = 0;
  for (const k of dualDeepWhaleCfWinners) {
    const v = s.winner_with_counterfactual_1tx_counts[k];
    if (!isNonNegSafeInt(v)) return false;
    cfSum += v;
  }
  if (
    depSum !== totalCells ||
    cfSum !== totalCells ||
    s.dual_2tx_wins_count !== s.winner_deployable_today_counts.dual_deep_sequential_2tx ||
    s.dual_1tx_wins_count !==
      s.winner_with_counterfactual_1tx_counts.dual_deep_atomic_1tx_counterfactual ||
    s.counterfactual_1tx_winner_flip_count > s.dual_1tx_wins_count
  ) {
    return false;
  }

  const surgeSet = new Set(params.surge_deposits_eth_wei);
  for (const [fmap, winCnt] of [
    [s.first_crossover_surge_eth_wei_by_base_fee, s.dual_2tx_wins_count],
    [s.first_counterfactual_1tx_crossover_surge_eth_wei_by_base_fee, s.dual_1tx_wins_count],
  ]) {
    if (!hasExactKeys(fmap, params.base_fees_wei)) return false;
    let nonNull = 0;
    for (const bf of params.base_fees_wei) {
      const fv = fmap[bf];
      if (fv !== null) {
        if (typeof fv !== "string" || !surgeSet.has(fv)) return false;
        nonNull += 1;
      }
    }
    if ((winCnt === 0 && nonNull > 0) || (winCnt > 0 && nonNull === 0)) return false;
  }

  const maxWinSav = BigInt(s.max_atomic_1tx_gas_savings_wei);
  const maxFeasSav = BigInt(s.max_feasible_1tx_gas_savings_wei);
  const thresh = BigInt(s.recommend_1tx_savings_threshold_wei);
  if (maxWinSav > maxFeasSav) return false;
  const expRec =
    maxWinSav > 0n && (s.counterfactual_1tx_winner_flip_count > 0 || maxWinSav >= thresh);
  return s.recommend_new_1tx_contract_entrypoint === expRec;
}

function isValidDualDeep2txDrill(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (!section.available) {
    return section.schema == null &&
      section.report_sha256 == null &&
      section.real_state_only == null &&
      section.shadow_only == null &&
      section.raw_signed_tx_redacted == null &&
      section.provenance == null &&
      section.summary == null;
  }
  if (
    section.schema !== "oasis.reth-dual-deep-2tx-osaka-drill.v1" ||
    !isSha256(section.report_sha256) ||
    section.real_state_only !== false ||
    section.shadow_only !== true ||
    section.raw_signed_tx_redacted !== true
  ) {
    return false;
  }

  const prov = section.provenance;
  if (
    !hasExactKeys(prov, dualDeep2txProvenanceKeys) ||
    prov.chain_id !== 1 ||
    typeof prov.hardfork !== "string" ||
    !whaleOsakaDrillHardforks.has(prov.hardfork) ||
    typeof prov.anvil_backend !== "string" ||
    !whaleOsakaDrillBackends.has(prov.anvil_backend) ||
    !isPosSafeInt(prov.fork_block_number) ||
    typeof prov.fork_block_hash !== "string" ||
    !lowerHash32Pattern.test(prov.fork_block_hash) ||
    prov.fork_block_hash === depositProbeZeroHash32 ||
    !isPosSafeInt(prov.state_block_number) ||
    typeof prov.state_block_hash !== "string" ||
    !lowerHash32Pattern.test(prov.state_block_hash) ||
    prov.state_block_hash === depositProbeZeroHash32 ||
    typeof prov.execution_base_fee_wei !== "string" ||
    !posUintStrPattern.test(prov.execution_base_fee_wei) ||
    typeof prov.exchange_rate_wad !== "string" ||
    !posUintStrPattern.test(prov.exchange_rate_wad) ||
    typeof prov.ekubo_direct_pool_id !== "string" ||
    !lowerHash32Pattern.test(prov.ekubo_direct_pool_id) ||
    prov.ekubo_direct_pool_id === depositProbeZeroHash32 ||
    typeof prov.wsteth_leg1_pool_id !== "string" ||
    !lowerHash32Pattern.test(prov.wsteth_leg1_pool_id) ||
    prov.wsteth_leg1_pool_id === depositProbeZeroHash32 ||
    typeof prov.wsteth_leg2_pool_id !== "string" ||
    !lowerHash32Pattern.test(prov.wsteth_leg2_pool_id) ||
    prov.wsteth_leg2_pool_id === depositProbeZeroHash32 ||
    prov.pool_disjointness_verified !== true ||
    prov.ekubo_direct_pool_id === prov.wsteth_leg1_pool_id ||
    prov.ekubo_direct_pool_id === prov.wsteth_leg2_pool_id ||
    prov.wsteth_leg1_pool_id === prov.wsteth_leg2_pool_id ||
    !isStrictlyAscendingBigIntList(prov.surge_deposits_eth_wei, posUintStrPattern) ||
    prov.surge_deposits_eth_wei.length > dualDeep2txMaxSurges ||
    !isStrictlyAscendingBigIntList(prov.base_fees_wei, posUintStrPattern) ||
    !isNonNegSafeInt(prov.bribe_share_bps) ||
    prov.bribe_share_bps > 10_000 ||
    !isNonNegSafeInt(prov.counterfactual_1tx_gas_estimate) ||
    prov.counterfactual_1tx_gas_estimate < whaleOsakaDrillMinTxGas ||
    prov.counterfactual_only !== true
  ) {
    return false;
  }

  const s = section.summary;
  const surgeCount = prov.surge_deposits_eth_wei.length;
  const bfCount = prov.base_fees_wei.length;
  const totalCells = surgeCount * bfCount;
  if (
    !hasExactKeys(s, dualDeep2txSummaryKeys) ||
    typeof s.all_surges_passed !== "boolean" ||
    typeof s.all_invariants_passed !== "boolean" ||
    s.surge_count !== surgeCount ||
    s.base_fee_count !== bfCount ||
    s.total_cells !== totalCells ||
    !isNonNegSafeInt(s.surges_passed_count) ||
    s.surges_passed_count > surgeCount ||
    !isNonNegSafeInt(s.dual_splits_executed_count) ||
    s.dual_splits_executed_count > surgeCount ||
    !isNonNegSafeInt(s.dual_splits_passed_count) ||
    s.dual_splits_passed_count > s.dual_splits_executed_count ||
    typeof s.all_zero_wei_residuals !== "boolean" ||
    typeof s.all_pool_disjointness_verified !== "boolean" ||
    typeof s.all_same_block_verified !== "boolean" ||
    typeof s.all_two_tokens_burned_verified !== "boolean" ||
    !isNonNegSafeInt(s.dual_2tx_wins_count) ||
    !isUintStr(s.max_dual_2tx_gain_vs_best_single_wei) ||
    s.counterfactual_1tx_gas_estimate !== prov.counterfactual_1tx_gas_estimate ||
    s.counterfactual_only !== true ||
    !isUintStr(s.max_counterfactual_1tx_gas_savings_wei) ||
    s.all_surges_passed !== (s.surges_passed_count === surgeCount) ||
    (s.dual_splits_executed_count === 0 &&
      (s.all_same_block_verified || s.all_two_tokens_burned_verified)) ||
    s.all_invariants_passed !==
      (s.all_surges_passed &&
        s.all_zero_wei_residuals &&
        s.all_pool_disjointness_verified &&
        s.all_same_block_verified &&
        s.all_two_tokens_burned_verified)
  ) {
    return false;
  }

  if (!hasExactKeys(s.winner_counts_by_strategy, dualDeep2txWinners)) return false;
  let wSum = 0;
  for (const k of dualDeep2txWinners) {
    const v = s.winner_counts_by_strategy[k];
    if (!isNonNegSafeInt(v)) return false;
    wSum += v;
  }
  if (
    wSum !== totalCells ||
    s.winner_counts_by_strategy.dual_deep_sequential_2tx !== s.dual_2tx_wins_count
  ) {
    return false;
  }

  const surgeSet = new Set(prov.surge_deposits_eth_wei);
  if (!hasExactKeys(s.first_2tx_crossover_surge_eth_wei_by_base_fee, prov.base_fees_wei)) {
    return false;
  }
  let fcNonNull = 0;
  for (const bf of prov.base_fees_wei) {
    const fv = s.first_2tx_crossover_surge_eth_wei_by_base_fee[bf];
    if (fv !== null) {
      if (typeof fv !== "string" || !surgeSet.has(fv)) return false;
      fcNonNull += 1;
    }
  }
  if ((s.dual_2tx_wins_count === 0 && fcNonNull > 0) ||
      (s.dual_2tx_wins_count > 0 && fcNonNull === 0)) {
    return false;
  }

  if (!Array.isArray(s.measured_gas_by_surge) || s.measured_gas_by_surge.length !== surgeCount) {
    return false;
  }
  let countedDualExec = 0;
  for (let i = 0; i < surgeCount; i++) {
    const grow = s.measured_gas_by_surge[i];
    const expId = `surge_${String(i + 1).padStart(2, "0")}`;
    if (
      !hasExactKeys(grow, dualDeep2txMeasuredGasKeys) ||
      grow.surge_id !== expId ||
      grow.synthetic_surge_deposit_eth_wei !== prov.surge_deposits_eth_wei[i] ||
      !isNonNegSafeInt(grow.ekubo_1tx_gas_used) ||
      !isNonNegSafeInt(grow.wsteth_1tx_gas_used) ||
      !isNonNegSafeInt(grow.dual_2tx_tx1_gas_used) ||
      !isNonNegSafeInt(grow.dual_2tx_tx2_gas_used) ||
      !isNonNegSafeInt(grow.dual_2tx_combined_gas_used) ||
      typeof grow.dual_split_executed !== "boolean" ||
      grow.dual_2tx_combined_gas_used !== grow.dual_2tx_tx1_gas_used + grow.dual_2tx_tx2_gas_used
    ) {
      return false;
    }
    if (grow.dual_split_executed) {
      countedDualExec += 1;
      if (
        grow.dual_2tx_tx1_gas_used < whaleOsakaDrillMinTxGas ||
        grow.dual_2tx_tx2_gas_used < whaleOsakaDrillMinTxGas
      ) {
        return false;
      }
    } else if (
      grow.dual_2tx_tx1_gas_used !== 0 ||
      grow.dual_2tx_tx2_gas_used !== 0 ||
      grow.dual_2tx_combined_gas_used !== 0
    ) {
      return false;
    }
  }
  return countedDualExec === s.dual_splits_executed_count;
}

function formatUtcTimestampFromSec(tsSec) {
  if (!isPosSafeInt(tsSec) || tsSec > 253_402_300_799) return null;
  return new Date(tsSec * 1000).toISOString().replace(".000Z", "Z");
}

function isValidWstethPoolsSnapshot(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (!section.available) {
    return section.schema == null &&
      section.report_sha256 == null &&
      section.chain_id == null &&
      section.shadow_only == null &&
      section.block_number == null &&
      section.block_hash == null &&
      section.max_ticks_per_pool == null &&
      section.provenance == null &&
      section.summary == null;
  }
  if (
    section.schema !== "oasis.reth-wsteth-pools-snapshot.v1" ||
    !isSha256(section.report_sha256) ||
    section.chain_id !== 1 ||
    section.shadow_only !== true ||
    !isPosSafeInt(section.block_number) ||
    typeof section.block_hash !== "string" ||
    !lowerHash32Pattern.test(section.block_hash) ||
    section.block_hash === depositProbeZeroHash32 ||
    !isPosSafeInt(section.max_ticks_per_pool) ||
    section.max_ticks_per_pool > wstethPoolsSnapshotMaxTicks
  ) {
    return false;
  }

  const prov = section.provenance;
  if (
    !hasExactKeys(prov, wstethPoolsSnapshotProvenanceKeys) ||
    prov.chain_id !== 1 ||
    typeof prov.rpc_url_redacted !== "string" ||
    !prov.rpc_url_redacted.startsWith("https://") ||
    /[\s?#@]/.test(prov.rpc_url_redacted) ||
    typeof prov.block_tag_requested !== "string" ||
    (prov.block_tag_requested !== "latest" &&
      !wstethPoolsSnapshotHexQtyPattern.test(prov.block_tag_requested)) ||
    prov.block_number !== section.block_number ||
    prov.block_hash !== section.block_hash ||
    typeof prov.parent_hash !== "string" ||
    !lowerHash32Pattern.test(prov.parent_hash) ||
    prov.parent_hash === depositProbeZeroHash32 ||
    !isPosSafeInt(prov.block_timestamp) ||
    !isUintStr(prov.base_fee_per_gas_wei) ||
    typeof prov.exchange_rate_wad !== "string" ||
    !posUintStrPattern.test(prov.exchange_rate_wad) ||
    !isPosSafeInt(prov.words_per_pool) ||
    prov.words_per_pool > wstethPoolsSnapshotMaxWords ||
    !isPosSafeInt(prov.requested_max_ticks_per_pool) ||
    prov.requested_max_ticks_per_pool > wstethPoolsSnapshotMaxTicks ||
    !isPosSafeInt(prov.ekubo_steps) ||
    prov.ekubo_steps > wstethPoolsSnapshotMaxEkuboSteps ||
    !hasExactKeys(prov.subcall_counts, wstethPoolsSnapshotSubcallKeys) ||
    prov.subcall_counts.pass1_state !== wstethPoolsSnapshotPass1Subcalls ||
    !isPosSafeInt(prov.subcall_counts.pass2_bitmap) ||
    !isPosSafeInt(prov.subcall_counts.pass3_ticks) ||
    prov.requests_used !== wstethPoolsSnapshotRequiredReqs ||
    !isPosSafeInt(prov.max_requests) ||
    prov.max_requests < prov.requests_used ||
    prov.max_requests > wstethPoolsSnapshotMaxReqs ||
    prov.rpc_cost_usd_micros !== 0 ||
    prov.evidence_count !== prov.requests_used ||
    !isSha256(prov.evidence_digest_sha256)
  ) {
    return false;
  }

  const s = section.summary;
  if (
    !hasExactKeys(s, wstethPoolsSnapshotSummaryKeys) ||
    s.ekubo_pool_usable !== true ||
    !Number.isSafeInteger(s.ekubo_active_tick) ||
    s.ekubo_active_tick < wstethPoolsSnapshotEkuboMinTick ||
    s.ekubo_active_tick >= wstethPoolsSnapshotEkuboMaxTick ||
    !isUintStr(s.ekubo_active_liquidity) ||
    !isNonNegSafeInt(s.ekubo_ticks_probed) ||
    s.ekubo_ticks_probed > prov.ekubo_steps ||
    !isNonNegSafeInt(s.ekubo_initialized_ticks_found) ||
    s.ekubo_initialized_ticks_found > s.ekubo_ticks_probed ||
    section.max_ticks_per_pool !== Math.max(prov.requested_max_ticks_per_pool, s.ekubo_ticks_probed) ||
    !hasExactKeys(s.univ4_bitmap_summary, wstethPoolsSnapshotUniV4Ids)
  ) {
    return false;
  }

  let usableV4 = 0;
  let totalWords = 0;
  let totalDisc = 0;
  let totalFetched = 0;
  const usablePids = new Set();
  for (const pid of wstethPoolsSnapshotUniV4Ids) {
    const [expVenue, expSpacing] = wstethPoolsSnapshotUniV4Specs[pid];
    const bm = s.univ4_bitmap_summary[pid];
    if (
      !hasExactKeys(bm, wstethPoolsSnapshotBitmapKeys) ||
      bm.venue !== expVenue ||
      typeof bm.usable !== "boolean" ||
      bm.tick_spacing !== expSpacing ||
      !isUintStr(bm.active_liquidity) ||
      !isNonNegSafeInt(bm.words_scanned) ||
      !isNonNegSafeInt(bm.total_initialized_ticks_in_window) ||
      !isNonNegSafeInt(bm.ticks_fetched) ||
      bm.ticks_fetched > bm.total_initialized_ticks_in_window ||
      bm.ticks_fetched > prov.requested_max_ticks_per_pool
    ) {
      return false;
    }
    if (bm.usable) {
      usableV4 += 1;
      usablePids.add(pid);
      if (
        !Number.isSafeInteger(bm.active_tick) ||
        bm.active_tick < wstethPoolsSnapshotUniV4MinTick ||
        bm.active_tick >= wstethPoolsSnapshotUniV4MaxTick ||
        bm.words_scanned > prov.words_per_pool ||
        !Number.isSafeInteger(bm.window_start_tick) ||
        bm.window_start_tick < wstethPoolsSnapshotUniV4MinTick ||
        bm.window_start_tick > wstethPoolsSnapshotUniV4MaxTick
      ) {
        return false;
      }
      if (bm.words_scanned > 0) {
        if (
          !Number.isSafeInteger(bm.window_end_tick) ||
          bm.window_end_tick < wstethPoolsSnapshotUniV4MinTick ||
          bm.window_end_tick > bm.window_start_tick
        ) {
          return false;
        }
      } else if (bm.window_end_tick !== null) {
        return false;
      }
    } else if (
      (bm.active_tick !== null && !Number.isSafeInteger(bm.active_tick)) ||
      bm.words_scanned !== 0 ||
      bm.total_initialized_ticks_in_window !== 0 ||
      bm.ticks_fetched !== 0 ||
      bm.window_start_tick !== null ||
      bm.window_end_tick !== null
    ) {
      return false;
    }
    totalWords += bm.words_scanned;
    totalDisc += bm.total_initialized_ticks_in_window;
    totalFetched += bm.ticks_fetched;
  }

  if (
    usableV4 < 1 ||
    s.univ4_usable_pool_count !== usableV4 ||
    s.total_univ4_initialized_ticks_discovered !== totalDisc ||
    s.total_univ4_ticks_fetched !== totalFetched ||
    prov.subcall_counts.pass2_bitmap !== 2 + totalWords ||
    prov.subcall_counts.pass3_ticks !== 2 + totalFetched + (s.ekubo_ticks_probed > 0 ? 1 : 0)
  ) {
    return false;
  }

  if (
    !Array.isArray(s.sample_quote_sizes_reth_wei) ||
    s.sample_quote_sizes_reth_wei.length !== wstethPoolsSnapshotSampleSizes.length ||
    !s.sample_quote_sizes_reth_wei.every((v, i) => v === wstethPoolsSnapshotSampleSizes[i]) ||
    !Array.isArray(s.sample_quote_ladder) ||
    s.sample_quote_ladder.length !== wstethPoolsSnapshotSampleSizes.length
  ) {
    return false;
  }

  const rateBig = BigInt(prov.exchange_rate_wad);
  const quotedSizes = [];
  for (let i = 0; i < wstethPoolsSnapshotSampleSizes.length; i++) {
    const expSize = wstethPoolsSnapshotSampleSizes[i];
    const row = s.sample_quote_ladder[i];
    if (
      !hasExactKeys(row, wstethPoolsSnapshotLadderKeys) ||
      row.reth_out_wei !== expSize ||
      typeof row.status !== "string" ||
      row.status.trim() === "" ||
      !isNonNegSafeInt(row.leg1_ticks_crossed) ||
      !isNonNegSafeInt(row.leg2_ticks_crossed) ||
      !isNonNegSafeInt(row.total_ticks_crossed)
    ) {
      return false;
    }
    if (row.status === "quoted") {
      if (
        typeof row.selected_v4_pool_id !== "string" ||
        !usablePids.has(row.selected_v4_pool_id) ||
        row.selected_v4_venue !== wstethPoolsSnapshotUniV4Specs[row.selected_v4_pool_id][0] ||
        typeof row.eth_in_wei !== "string" ||
        !posUintStrPattern.test(row.eth_in_wei) ||
        typeof row.wsteth_intermediate_wei !== "string" ||
        !posUintStrPattern.test(row.wsteth_intermediate_wei) ||
        typeof row.effective_eth_per_reth_wad !== "string" ||
        !posUintStrPattern.test(row.effective_eth_per_reth_wad) ||
        typeof row.eth_redeemed_wei !== "string" ||
        !posUintStrPattern.test(row.eth_redeemed_wei) ||
        !isSignedIntStr(row.gross_spread_wei) ||
        !Number.isSafeInteger(row.gross_spread_bps) ||
        row.total_ticks_crossed !== row.leg1_ticks_crossed + row.leg2_ticks_crossed
      ) {
        return false;
      }
      const ethInBig = BigInt(row.eth_in_wei);
      const expRed = (BigInt(expSize) * rateBig) / 10n ** 18n;
      const expSpread = expRed - ethInBig;
      const expBps = floorDivBigInt(expSpread * 10_000n, ethInBig);
      if (
        BigInt(row.eth_redeemed_wei) !== expRed ||
        BigInt(row.gross_spread_wei) !== expSpread ||
        BigInt(row.gross_spread_bps) !== expBps
      ) {
        return false;
      }
      quotedSizes.push(expSize);
    } else if (
      row.selected_v4_pool_id !== null ||
      row.selected_v4_venue !== null ||
      row.eth_in_wei !== null ||
      row.wsteth_intermediate_wei !== null ||
      row.effective_eth_per_reth_wad !== null ||
      row.eth_redeemed_wei !== null ||
      row.gross_spread_wei !== null ||
      row.gross_spread_bps !== null ||
      row.leg1_ticks_crossed !== 0 ||
      row.leg2_ticks_crossed !== 0 ||
      row.total_ticks_crossed !== 0
    ) {
      return false;
    }
  }

  const expMaxQuoted = quotedSizes.length > 0 ? quotedSizes[quotedSizes.length - 1] : null;
  return (
    s.sample_ladder_quoted_count === quotedSizes.length &&
    s.max_sample_quoted_reth_wei === expMaxQuoted
  );
}

function classifySaturnCalLifecycleState(
  exitingCnt,
  pendingWei,
  resolvedCnt,
  allResolved,
  farFutureCnt,
  slashedCnt,
  maxWithdrawableEpoch,
  headEpoch,
  secondsUntilUnlock
) {
  if (exitingCnt === 0) {
    return pendingWei > 0n ? "execution_unlocked_callable" : "distributed_or_drained";
  }
  if (
    resolvedCnt === 0 ||
    farFutureCnt > 0 ||
    maxWithdrawableEpoch === null ||
    secondsUntilUnlock === null
  ) {
    return "unknown_far_future";
  }
  if (secondsUntilUnlock === 0) {
    return allResolved && maxWithdrawableEpoch <= headEpoch
      ? "beacon_withdrawable_awaiting_final_proof"
      : "unknown_far_future";
  }
  if (secondsUntilUnlock <= beaconCountdownSeconds24h) return "imminent_window_lt_24h";
  if (slashedCnt > 0 && maxWithdrawableEpoch > headEpoch) return "slashed_long_delay";
  return "exiting_scheduled";
}

function determineSaturnCalAlertLevel(lcState, secsUntil) {
  if (lcState === "execution_unlocked_callable") return "unlocked_shadow_trigger";
  if (lcState === "beacon_withdrawable_awaiting_final_proof") return "transient_awaiting_proof";
  if (lcState === "imminent_window_lt_24h") return "imminent";
  if (
    (lcState === "exiting_scheduled" || lcState === "slashed_long_delay") &&
    secsUntil !== null &&
    secsUntil <= beaconCountdownSeconds7d
  ) {
    return "watch";
  }
  return "info";
}

function determineSaturnCalPollIntervalS(lcState, secsUntil) {
  if (
    lcState === "execution_unlocked_callable" ||
    lcState === "beacon_withdrawable_awaiting_final_proof"
  ) {
    return saturnCalPollTransientOrUnlockedS;
  }
  if (lcState === "distributed_or_drained") return saturnCalPollDrainedS;
  if (lcState === "imminent_window_lt_24h") return saturnCalPollLt24hS;
  if (
    (lcState === "exiting_scheduled" || lcState === "slashed_long_delay") &&
    secsUntil !== null
  ) {
    if (secsUntil <= beaconCountdownSeconds24h) return saturnCalPollLt24hS;
    if (secsUntil <= beaconCountdownSeconds7d) return saturnCalPoll24hTo7dS;
    return saturnCalPollGt7dS;
  }
  return saturnCalPollGt7dS;
}

function saturnCalCompareTuple(a, b) {
  for (let i = 0; i < a.length; i++) {
    if (a[i] < b[i]) return -1;
    if (a[i] > b[i]) return 1;
  }
  return 0;
}

function saturnCalNextWindowSortKey(mp) {
  const tier =
    mp.lifecycle_state === "execution_unlocked_callable"
      ? 0
      : mp.lifecycle_state === "beacon_withdrawable_awaiting_final_proof"
        ? 1
        : mp.seconds_until_unlock !== null
          ? 2
          : 3;
  const secsKey =
    tier <= 1
      ? 0n
      : mp.seconds_until_unlock === null
        ? beaconCountdownNoneSecs
        : BigInt(mp.seconds_until_unlock);
  return [tier, secsKey, -BigInt(mp.pending_protocol_share_eth_wei), mp.address];
}

function isValidSaturnUnlockCalendar(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (!section.available) {
    return section.schema == null &&
      section.report_sha256 == null &&
      section.chain_id == null &&
      section.shadow_only == null &&
      section.rpc_cost_usd_micros == null &&
      section.provenance == null &&
      section.parameters == null &&
      section.schedule == null &&
      section.summary == null &&
      section.megapools == null &&
      section.transitions == null;
  }
  if (
    section.schema !== "oasis.reth-saturn-unlock-calendar.v1" ||
    !isSha256(section.report_sha256) ||
    section.chain_id !== 1 ||
    section.shadow_only !== true ||
    section.rpc_cost_usd_micros !== 0
  ) {
    return false;
  }

  const prov = section.provenance;
  if (
    !hasExactKeys(prov, saturnCalProvenanceKeys) ||
    prov.chain_id !== 1 ||
    prov.rpc_cost_usd_micros !== 0 ||
    prov.exit_unlocks_schema !== "oasis.reth-saturn-exit-unlock-probe.v1" ||
    !isSha256(prov.exit_unlocks_sha256) ||
    !isNonNegSafeInt(prov.exit_unlocks_block_number) ||
    typeof prov.exit_unlocks_block_hash !== "string" ||
    !lowerHash32Pattern.test(prov.exit_unlocks_block_hash) ||
    prov.exit_unlocks_block_hash === depositProbeZeroHash32 ||
    !isPosSafeInt(prov.exit_unlocks_block_timestamp) ||
    !isUintStr(prov.exit_unlocks_base_fee_per_gas_wei) ||
    prov.beacon_countdown_schema !== "oasis.reth-beacon-unlock-countdown.v1" ||
    !isSha256(prov.beacon_countdown_sha256) ||
    typeof prov.beacon_state_id !== "string" ||
    !beaconCountdownStateIds.has(prov.beacon_state_id) ||
    prov.beacon_genesis_time !== beaconCountdownGenesisTime ||
    prov.beacon_genesis_validators_root !== beaconCountdownGenesisRoot ||
    !isSha256(prov.beacon_source_exit_unlocks_sha256) ||
    !isNonNegSafeInt(prov.beacon_source_exit_unlocks_block_number) ||
    !isNonNegSafeInt(prov.beacon_head_slot) ||
    prov.beacon_head_slot > beaconCountdownMaxFiniteEpoch * beaconCountdownSlotsPerEpoch ||
    prov.beacon_head_epoch !== Math.floor(prov.beacon_head_slot / beaconCountdownSlotsPerEpoch) ||
    typeof prov.beacon_head_root !== "string" ||
    !lowerHash32Pattern.test(prov.beacon_head_root) ||
    prov.beacon_head_root === depositProbeZeroHash32 ||
    prov.beacon_head_timestamp_s !==
      beaconCountdownGenesisTime + prov.beacon_head_slot * beaconCountdownSecondsPerSlot ||
    typeof prov.beacon_head_utc !== "string" ||
    prov.beacon_head_utc !== formatUtcTimestampFromSec(prov.beacon_head_timestamp_s) ||
    typeof prov.allow_independent_snapshots !== "boolean" ||
    typeof prov.snapshots_strictly_linked !== "boolean"
  ) {
    return false;
  }
  if (prov.snapshots_strictly_linked) {
    if (
      prov.beacon_source_exit_unlocks_sha256 !== prov.exit_unlocks_sha256 ||
      prov.beacon_source_exit_unlocks_block_number !== prov.exit_unlocks_block_number
    ) {
      return false;
    }
  } else if (!prov.allow_independent_snapshots) {
    return false;
  }

  const prevFields = [
    prov.previous_calendar_schema,
    prov.previous_calendar_sha256,
    prov.previous_head_slot,
    prov.previous_head_epoch,
    prov.previous_head_timestamp_s,
    prov.previous_exit_unlocks_block_number,
  ];
  const hasPrev = prevFields.some(v => v !== null);
  if (hasPrev) {
    if (
      prevFields.some(v => v === null) ||
      prov.previous_calendar_schema !== "oasis.reth-saturn-unlock-calendar.v1" ||
      !isSha256(prov.previous_calendar_sha256) ||
      !isNonNegSafeInt(prov.previous_head_slot) ||
      prov.previous_head_slot > prov.beacon_head_slot ||
      prov.previous_head_epoch !==
        Math.floor(prov.previous_head_slot / beaconCountdownSlotsPerEpoch) ||
      prov.previous_head_timestamp_s !==
        beaconCountdownGenesisTime + prov.previous_head_slot * beaconCountdownSecondsPerSlot ||
      !isNonNegSafeInt(prov.previous_exit_unlocks_block_number) ||
      prov.previous_exit_unlocks_block_number > prov.exit_unlocks_block_number
    ) {
      return false;
    }
  }

  const params = section.parameters;
  if (
    !hasExactKeys(params, saturnCalParametersKeys) ||
    !isPosSafeInt(params.megapool_1d_gas) ||
    params.megapool_1d_gas > saturnCalMaxMp1dGas ||
    params.breakeven_spread_bps !== 100 ||
    typeof params.accrual_projection_enabled !== "boolean" ||
    !isNonNegSafeInt(params.max_projection_horizon_seconds) ||
    params.max_projection_horizon_seconds > saturnCalMaxProjHorizonS ||
    !isUintStr(params.max_projected_additional_eth_wei) ||
    BigInt(params.max_projected_additional_eth_wei) > saturnCalMaxProjAddWei
  ) {
    return false;
  }

  const mps = section.megapools;
  if (!Array.isArray(mps) || mps.length > beaconCountdownMaxMegapools) return false;
  const seenAddrs = new Set();
  const mpByAddr = new Map();
  let prevSort = null;
  const stateCounts = Object.fromEntries(saturnCalLifecycleStates.map(st => [st, 0]));
  const alertCounts = Object.fromEntries(saturnCalAlertLevels.map(al => [al, 0]));
  let activeCnt = 0;
  let totEx = 0;
  let totRes = 0;
  let totSl = 0;
  let totRd = 0;
  let totFf = 0;
  let totPend = 0n;
  let totLock = 0n;
  let totCall = 0n;
  let totPadd = 0n;
  let totPunlk = 0n;

  const mpGasBig = BigInt(params.megapool_1d_gas);
  const maxAddBig = BigInt(params.max_projected_additional_eth_wei);
  const maxHorizonBlocks = Math.floor(
    params.max_projection_horizon_seconds / beaconCountdownSecondsPerSlot
  );

  for (const mp of mps) {
    if (
      !hasExactKeys(mp, saturnCalMegapoolKeys) ||
      typeof mp.address !== "string" ||
      !lowerAddrPattern.test(mp.address) ||
      mp.address === depositProbeZeroAddr ||
      seenAddrs.has(mp.address) ||
      (mp.node_address !== null &&
        (typeof mp.node_address !== "string" ||
          !lowerAddrPattern.test(mp.node_address) ||
          mp.node_address === depositProbeZeroAddr)) ||
      typeof mp.execution_watch_status !== "string" ||
      !saturnExitUnlocksStatuses.has(mp.execution_watch_status) ||
      (mp.beacon_unlock_readiness !== null &&
        (typeof mp.beacon_unlock_readiness !== "string" ||
          !beaconCountdownReadinessStates.has(mp.beacon_unlock_readiness))) ||
      (prov.snapshots_strictly_linked && mp.beacon_unlock_readiness === null) ||
      typeof mp.lifecycle_state !== "string" ||
      !saturnCalLifecycleSet.has(mp.lifecycle_state) ||
      typeof mp.alert_level !== "string" ||
      !saturnCalAlertSet.has(mp.alert_level) ||
      !isPosSafeInt(mp.recommended_poll_interval_s) ||
      !isUintStr(mp.pending_protocol_share_eth_wei) ||
      !isUintStr(mp.current_locked_protocol_share_eth_wei) ||
      !isUintStr(mp.current_callable_protocol_share_eth_wei) ||
      !isUintStr(mp.distributable_balance_wei) ||
      !isUintStr(mp.eth_balance_wei) ||
      (mp.protocol_share_per_1000_blocks_wei !== null &&
        !isSignedIntStr(mp.protocol_share_per_1000_blocks_wei)) ||
      !isUintStr(mp.projected_additional_protocol_share_wei) ||
      !isUintStr(mp.projected_protocol_share_at_unlock_wei) ||
      !hasExactKeys(mp.accrual_projection, saturnCalAccrualKeys) ||
      mp.megapool_1d_gas !== params.megapool_1d_gas ||
      !isUintStr(mp.current_breakeven_base_fee_wei) ||
      !isNonNegSafeInt(mp.current_breakeven_base_fee_gwei_x1000) ||
      !isNonNegSafeInt(mp.exiting_validator_count) ||
      !isNonNegSafeInt(mp.locked_validator_count) ||
      !isNonNegSafeInt(mp.validator_count) ||
      mp.validator_count > beaconCountdownMaxValidators ||
      mp.exiting_validator_count > mp.validator_count ||
      mp.locked_validator_count > mp.validator_count ||
      !isNonNegSafeInt(mp.exiting_pubkeys_captured) ||
      !isNonNegSafeInt(mp.exiting_validators_resolved) ||
      mp.exiting_validators_resolved > mp.exiting_pubkeys_captured ||
      mp.exiting_pubkeys_captured > mp.exiting_validator_count ||
      mp.all_exiting_pubkeys_resolved !==
        (mp.exiting_validators_resolved === mp.exiting_validator_count) ||
      !isNonNegSafeInt(mp.slashed_validator_count) ||
      mp.slashed_validator_count > mp.exiting_validators_resolved ||
      !isNonNegSafeInt(mp.validators_ready_for_final_balance) ||
      mp.validators_ready_for_final_balance > mp.exiting_validators_resolved ||
      !isNonNegSafeInt(mp.far_future_validator_count) ||
      mp.far_future_validator_count > mp.exiting_validators_resolved
    ) {
      return false;
    }

    const pendBig = BigInt(mp.pending_protocol_share_eth_wei);
    const lockBig = BigInt(mp.current_locked_protocol_share_eth_wei);
    const callBig = BigInt(mp.current_callable_protocol_share_eth_wei);
    const distBig = BigInt(mp.distributable_balance_wei);
    const ethBig = BigInt(mp.eth_balance_wei);
    if (pendBig > distBig || distBig > ethBig || lockBig + callBig !== pendBig) return false;
    if (mp.exiting_validator_count > 0) {
      if (lockBig !== pendBig || callBig !== 0n || mp.execution_watch_status !== "exit_locked") {
        return false;
      }
    } else {
      if (lockBig !== 0n || callBig !== pendBig) return false;
      if (pendBig > 0n) {
        if (mp.execution_watch_status !== "unlocked_callable") return false;
      } else if (
        mp.execution_watch_status !== "unlocked_swept" &&
        mp.execution_watch_status !== "idle"
      ) {
        return false;
      }
    }

    const expBeWei = (pendBig * 100n) / (10_000n * mpGasBig);
    if (
      BigInt(mp.current_breakeven_base_fee_wei) !== expBeWei ||
      BigInt(mp.current_breakeven_base_fee_gwei_x1000) !== expBeWei / 1_000_000n
    ) {
      return false;
    }

    if (
      mp.exiting_validator_count === 0 ||
      mp.exiting_validators_resolved === 0 ||
      mp.far_future_validator_count > 0
    ) {
      if (
        mp.max_withdrawable_epoch !== null ||
        mp.earliest_unlock_slot !== null ||
        mp.epochs_until_unlock !== null ||
        mp.seconds_until_unlock !== null ||
        mp.earliest_unlock_timestamp_s !== null ||
        mp.earliest_unlock_utc !== null
      ) {
        return false;
      }
    } else {
      if (
        !isNonNegSafeInt(mp.max_withdrawable_epoch) ||
        mp.max_withdrawable_epoch > beaconCountdownMaxFiniteEpoch
      ) {
        return false;
      }
      const expSlot = mp.max_withdrawable_epoch * beaconCountdownSlotsPerEpoch;
      const expEp = Math.max(0, mp.max_withdrawable_epoch - prov.beacon_head_epoch);
      const expSecs = Math.max(0, expSlot - prov.beacon_head_slot) * beaconCountdownSecondsPerSlot;
      const expTs = beaconCountdownGenesisTime + expSlot * beaconCountdownSecondsPerSlot;
      if (
        mp.earliest_unlock_slot !== expSlot ||
        mp.epochs_until_unlock !== expEp ||
        mp.seconds_until_unlock !== expSecs ||
        mp.earliest_unlock_timestamp_s !== expTs ||
        typeof mp.earliest_unlock_utc !== "string" ||
        mp.earliest_unlock_utc !== formatUtcTimestampFromSec(expTs) ||
        (mp.max_withdrawable_epoch <= prov.beacon_head_epoch &&
          mp.validators_ready_for_final_balance !== mp.exiting_validators_resolved)
      ) {
        return false;
      }
    }

    const expLc = classifySaturnCalLifecycleState(
      mp.exiting_validator_count,
      pendBig,
      mp.exiting_validators_resolved,
      mp.all_exiting_pubkeys_resolved,
      mp.far_future_validator_count,
      mp.slashed_validator_count,
      mp.max_withdrawable_epoch,
      prov.beacon_head_epoch,
      mp.seconds_until_unlock
    );
    const expAlert = determineSaturnCalAlertLevel(expLc, mp.seconds_until_unlock);
    const expPoll = determineSaturnCalPollIntervalS(expLc, mp.seconds_until_unlock);
    if (
      mp.lifecycle_state !== expLc ||
      mp.alert_level !== expAlert ||
      mp.recommended_poll_interval_s !== expPoll
    ) {
      return false;
    }

    const remBlocks =
      mp.exiting_validator_count === 0 || mp.seconds_until_unlock === null
        ? 0
        : Math.floor(mp.seconds_until_unlock / beaconCountdownSecondsPerSlot);
    const velBig =
      mp.protocol_share_per_1000_blocks_wei === null
        ? null
        : BigInt(mp.protocol_share_per_1000_blocks_wei);
    let expEffBlocks = 0;
    let expClamped = false;
    let expProjAdd = 0n;
    let expProjUnlk = pendBig;
    if (
      params.accrual_projection_enabled &&
      mp.exiting_validator_count > 0 &&
      mp.seconds_until_unlock !== null &&
      mp.seconds_until_unlock > 0 &&
      velBig !== null &&
      velBig > 0n
    ) {
      expEffBlocks = Math.min(remBlocks, maxHorizonBlocks);
      const unclamped = (velBig * BigInt(remBlocks)) / 1000n;
      const horizonAdd = (velBig * BigInt(expEffBlocks)) / 1000n;
      expProjAdd = horizonAdd < maxAddBig ? horizonAdd : maxAddBig;
      expClamped = expProjAdd < unclamped;
      expProjUnlk = pendBig + expProjAdd;
    }
    const ap = mp.accrual_projection;
    if (
      ap.projection_only !== true ||
      ap.enabled !== params.accrual_projection_enabled ||
      ap.remaining_blocks_estimate !== remBlocks ||
      ap.effective_blocks_used !== expEffBlocks ||
      ap.clamped !== expClamped ||
      ap.projected_additional_protocol_share_wei !== expProjAdd.toString() ||
      ap.projected_protocol_share_at_unlock_wei !== expProjUnlk.toString() ||
      mp.projected_additional_protocol_share_wei !== expProjAdd.toString() ||
      mp.projected_protocol_share_at_unlock_wei !== expProjUnlk.toString()
    ) {
      return false;
    }

    const sortKey = [
      saturnCalLifecycleStates.indexOf(expLc),
      mp.seconds_until_unlock === null ? beaconCountdownNoneSecs : BigInt(mp.seconds_until_unlock),
      -pendBig,
      mp.address,
    ];
    if (prevSort !== null && saturnCalCompareTuple(prevSort, sortKey) >= 0) return false;
    prevSort = sortKey;
    seenAddrs.add(mp.address);
    mpByAddr.set(mp.address, mp);

    stateCounts[expLc] += 1;
    alertCounts[expAlert] += 1;
    if (expLc !== "distributed_or_drained") activeCnt += 1;
    totEx += mp.exiting_validator_count;
    totRes += mp.exiting_validators_resolved;
    totSl += mp.slashed_validator_count;
    totRd += mp.validators_ready_for_final_balance;
    totFf += mp.far_future_validator_count;
    totPend += pendBig;
    totLock += lockBig;
    totCall += callBig;
    totPadd += expProjAdd;
    totPunlk += expProjUnlk;
  }

  let expGlobalAlert = "info";
  let expNextPollS = saturnCalPollDrainedS;
  let expNextWin = null;
  if (mps.length > 0) {
    let maxRank = 0;
    for (const mp of mps) {
      const r = saturnCalAlertLevels.indexOf(mp.alert_level);
      if (r > maxRank) maxRank = r;
    }
    expGlobalAlert = saturnCalAlertLevels[maxRank];
    const activeMps = mps.filter(mp => mp.lifecycle_state !== "distributed_or_drained");
    if (activeMps.length > 0) {
      expNextPollS = Math.min(...activeMps.map(mp => mp.recommended_poll_interval_s));
      let soonest = activeMps[0];
      let soonestKey = saturnCalNextWindowSortKey(soonest);
      for (let i = 1; i < activeMps.length; i++) {
        const k = saturnCalNextWindowSortKey(activeMps[i]);
        if (saturnCalCompareTuple(k, soonestKey) < 0) {
          soonest = activeMps[i];
          soonestKey = k;
        }
      }
      expNextWin = {
        address: soonest.address,
        lifecycle_state: soonest.lifecycle_state,
        alert_level: soonest.alert_level,
        earliest_unlock_timestamp_s: soonest.earliest_unlock_timestamp_s,
        earliest_unlock_utc: soonest.earliest_unlock_utc,
        seconds_until_unlock: soonest.seconds_until_unlock,
        max_withdrawable_epoch: soonest.max_withdrawable_epoch,
        exiting_validator_count: soonest.exiting_validator_count,
        slashed_validator_count: soonest.slashed_validator_count,
        pending_protocol_share_eth_wei: soonest.pending_protocol_share_eth_wei,
        current_locked_protocol_share_eth_wei: soonest.current_locked_protocol_share_eth_wei,
        projected_protocol_share_at_unlock_wei: soonest.projected_protocol_share_at_unlock_wei,
        current_breakeven_base_fee_gwei_x1000: soonest.current_breakeven_base_fee_gwei_x1000,
        recommended_poll_interval_s: soonest.recommended_poll_interval_s,
      };
    }
  }
  const expNextPollTs = prov.beacon_head_timestamp_s + expNextPollS;
  const expNextPollUtc = formatUtcTimestampFromSec(expNextPollTs);

  const sched = section.schedule;
  if (
    !hasExactKeys(sched, saturnCalScheduleKeys) ||
    sched.global_alert_level !== expGlobalAlert ||
    sched.recommended_next_poll_seconds !== expNextPollS ||
    sched.recommended_next_poll_timestamp_s !== expNextPollTs ||
    typeof sched.recommended_next_poll_utc !== "string" ||
    sched.recommended_next_poll_utc !== expNextPollUtc
  ) {
    return false;
  }
  if (expNextWin === null) {
    if (sched.next_unlock_window !== null) return false;
  } else {
    const nw = sched.next_unlock_window;
    if (
      !hasExactKeys(nw, saturnCalNextWindowKeys) ||
      saturnCalNextWindowKeys.some(k => nw[k] !== expNextWin[k])
    ) {
      return false;
    }
  }

  const s = section.summary;
  if (
    !hasExactKeys(s, saturnCalSummaryKeys) ||
    s.megapools_tracked !== mps.length ||
    s.active_megapools_count !== activeCnt ||
    !hasExactKeys(s.state_counts, saturnCalLifecycleStates) ||
    saturnCalLifecycleStates.some(st => s.state_counts[st] !== stateCounts[st]) ||
    !hasExactKeys(s.alert_level_counts, saturnCalAlertLevels) ||
    saturnCalAlertLevels.some(al => s.alert_level_counts[al] !== alertCounts[al]) ||
    s.total_exiting_validators !== totEx ||
    s.total_resolved_validators !== totRes ||
    s.total_slashed_validators !== totSl ||
    s.total_validators_ready_for_final_balance !== totRd ||
    s.total_far_future_validators !== totFf ||
    s.total_pending_protocol_share_eth_wei !== totPend.toString() ||
    s.total_locked_protocol_share_eth_wei !== totLock.toString() ||
    s.total_callable_protocol_share_eth_wei !== totCall.toString() ||
    s.total_projected_additional_protocol_share_wei !== totPadd.toString() ||
    s.total_projected_protocol_share_at_unlock_wei !== totPunlk.toString() ||
    s.global_alert_level !== expGlobalAlert ||
    s.recommended_next_poll_seconds !== expNextPollS ||
    s.recommended_next_poll_utc !== expNextPollUtc
  ) {
    return false;
  }

  const tr = section.transitions;
  if (!hasPrev) return tr === null;
  if (
    !hasExactKeys(tr, saturnCalTransitionsKeys) ||
    tr.previous_calendar_sha256 !== prov.previous_calendar_sha256 ||
    tr.previous_head_slot !== prov.previous_head_slot ||
    tr.current_head_slot !== prov.beacon_head_slot ||
    tr.elapsed_slots !== prov.beacon_head_slot - prov.previous_head_slot ||
    tr.elapsed_seconds !== prov.beacon_head_timestamp_s - prov.previous_head_timestamp_s ||
    tr.elapsed_seconds !== tr.elapsed_slots * beaconCountdownSecondsPerSlot ||
    tr.elapsed_execution_blocks !==
      prov.exit_unlocks_block_number - prov.previous_exit_unlocks_block_number ||
    !isSignedIntStr(tr.total_protocol_share_delta_wei) ||
    !isSignedIntStr(tr.total_locked_protocol_share_delta_wei) ||
    typeof tr.countdown_drift_detected !== "boolean" ||
    !Array.isArray(tr.state_changes) ||
    !Array.isArray(tr.newly_ready_for_final_balance_validators) ||
    !Array.isArray(tr.newly_unlocked_megapools) ||
    !Array.isArray(tr.newly_slashed_validators) ||
    !Array.isArray(tr.added_megapools) ||
    !Array.isArray(tr.removed_megapools) ||
    !Array.isArray(tr.countdown_drifts)
  ) {
    return false;
  }

  let prevSc = null;
  const expUnlocked = [];
  const scAddrs = new Set();
  for (const sc of tr.state_changes) {
    if (
      !hasExactKeys(sc, saturnCalStateChangeKeys) ||
      typeof sc.megapool !== "string" ||
      !mpByAddr.has(sc.megapool) ||
      (prevSc !== null && !(prevSc < sc.megapool)) ||
      !saturnCalLifecycleSet.has(sc.from_state) ||
      !saturnCalLifecycleSet.has(sc.to_state) ||
      sc.from_state === sc.to_state ||
      sc.to_state !== mpByAddr.get(sc.megapool).lifecycle_state
    ) {
      return false;
    }
    if (saturnCalLockedStates.has(sc.from_state) && saturnCalUnlockedStates.has(sc.to_state)) {
      expUnlocked.push(sc.megapool);
    }
    prevSc = sc.megapool;
    scAddrs.add(sc.megapool);
  }
  if (
    tr.newly_unlocked_megapools.length !== expUnlocked.length ||
    !tr.newly_unlocked_megapools.every((a, i) => a === expUnlocked[i])
  ) {
    return false;
  }

  for (const [evList, mpCountKey] of [
    [tr.newly_ready_for_final_balance_validators, "validators_ready_for_final_balance"],
    [tr.newly_slashed_validators, "slashed_validator_count"],
  ]) {
    let prevEv = null;
    const perMp = new Map();
    for (const ev of evList) {
      if (
        !hasExactKeys(ev, saturnCalValEventKeys) ||
        typeof ev.megapool !== "string" ||
        !mpByAddr.has(ev.megapool) ||
        !isNonNegSafeInt(ev.validator_id) ||
        ev.validator_id >= mpByAddr.get(ev.megapool).validator_count ||
        typeof ev.pubkey_hex !== "string" ||
        !saturnCalLowerPubkey48Pattern.test(ev.pubkey_hex) ||
        ev.pubkey_hex === saturnCalZeroPubkey48 ||
        !isNonNegSafeInt(ev.beacon_index) ||
        typeof ev.status !== "string" ||
        !beaconCountdownValStatuses.has(ev.status) ||
        !isUintStr(ev.withdrawable_epoch)
      ) {
        return false;
      }
      const wBig = BigInt(ev.withdrawable_epoch);
      if (
        wBig > saturnCalUint64Max ||
        (wBig !== saturnCalFarFutureEpoch && wBig > BigInt(beaconCountdownMaxFiniteEpoch))
      ) {
        return false;
      }
      const evKey = [ev.megapool, ev.validator_id, ev.pubkey_hex];
      if (prevEv !== null && saturnCalCompareTuple(prevEv, evKey) >= 0) return false;
      prevEv = evKey;
      perMp.set(ev.megapool, (perMp.get(ev.megapool) ?? 0) + 1);
    }
    for (const [mpAddr, cnt] of perMp.entries()) {
      if (cnt > mpByAddr.get(mpAddr)[mpCountKey]) return false;
    }
  }

  let prevAdd = null;
  const addedSet = new Set();
  for (const addr of tr.added_megapools) {
    if (
      typeof addr !== "string" ||
      !lowerAddrPattern.test(addr) ||
      addr === depositProbeZeroAddr ||
      !mpByAddr.has(addr) ||
      scAddrs.has(addr) ||
      (prevAdd !== null && !(prevAdd < addr))
    ) {
      return false;
    }
    prevAdd = addr;
    addedSet.add(addr);
  }

  let prevRem = null;
  for (const addr of tr.removed_megapools) {
    if (
      typeof addr !== "string" ||
      !lowerAddrPattern.test(addr) ||
      addr === depositProbeZeroAddr ||
      mpByAddr.has(addr) ||
      (prevRem !== null && !(prevRem < addr))
    ) {
      return false;
    }
    prevRem = addr;
  }

  let prevDr = null;
  for (const dr of tr.countdown_drifts) {
    if (
      !hasExactKeys(dr, saturnCalDriftKeys) ||
      typeof dr.megapool !== "string" ||
      !mpByAddr.has(dr.megapool) ||
      addedSet.has(dr.megapool) ||
      (prevDr !== null && !(prevDr < dr.megapool)) ||
      mpByAddr.get(dr.megapool).exiting_validator_count === 0 ||
      (dr.previous_max_withdrawable_epoch !== null &&
        (!isNonNegSafeInt(dr.previous_max_withdrawable_epoch) ||
          dr.previous_max_withdrawable_epoch > beaconCountdownMaxFiniteEpoch)) ||
      (dr.current_max_withdrawable_epoch !== null &&
        (!isNonNegSafeInt(dr.current_max_withdrawable_epoch) ||
          dr.current_max_withdrawable_epoch > beaconCountdownMaxFiniteEpoch)) ||
      dr.previous_max_withdrawable_epoch === dr.current_max_withdrawable_epoch ||
      dr.current_max_withdrawable_epoch !== mpByAddr.get(dr.megapool).max_withdrawable_epoch
    ) {
      return false;
    }
    const expDelta =
      dr.previous_max_withdrawable_epoch === null || dr.current_max_withdrawable_epoch === null
        ? null
        : dr.current_max_withdrawable_epoch - dr.previous_max_withdrawable_epoch;
    if (dr.epoch_delta !== expDelta) return false;
    prevDr = dr.megapool;
  }

  return tr.countdown_drift_detected === (tr.countdown_drifts.length > 0);
}

function isValidOrderedTriplet(lo, med, hi, n) {
  if (!(lo <= med && med <= hi)) return false;
  if (n === 1 && !(lo === med && med === hi)) return false;
  if (n === 2 && BigInt(med) !== floorDivBigInt(BigInt(lo) + BigInt(hi), 2n)) return false;
  return true;
}

function isValidDualDeepMultiblock(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (!section.available) {
    return section.schema == null &&
      section.report_sha256 == null &&
      section.real_state_only == null &&
      section.shadow_only == null &&
      section.raw_signed_tx_redacted == null &&
      section.provenance == null &&
      section.per_block_summaries == null &&
      section.summary == null;
  }
  if (
    !hasExactKeys(section, dualDeepMbSectionKeys) ||
    section.schema !== "oasis.reth-dual-deep-multiblock-replay.v1" ||
    !isSha256(section.report_sha256) ||
    section.real_state_only !== false ||
    section.shadow_only !== true ||
    section.raw_signed_tx_redacted !== true
  ) {
    return false;
  }

  const prov = section.provenance;
  if (
    !hasExactKeys(prov, dualDeepMbProvenanceKeys) ||
    prov.chain_id !== 1 ||
    prov.source_drill_schema !== "oasis.reth-dual-deep-2tx-osaka-drill.v1" ||
    !isPosSafeInt(prov.source_drill_count) ||
    prov.source_drill_count < dualDeepMbMinBlocks ||
    prov.source_drill_count > dualDeepMbMaxBlocks ||
    !Array.isArray(prov.source_drill_sha256s) ||
    prov.source_drill_sha256s.length !== prov.source_drill_count ||
    !prov.source_drill_sha256s.every(isSha256) ||
    new Set(prov.source_drill_sha256s).size !== prov.source_drill_count ||
    (prov.source_drill_file_sha256s !== null &&
      (!Array.isArray(prov.source_drill_file_sha256s) ||
        prov.source_drill_file_sha256s.length !== prov.source_drill_count ||
        !prov.source_drill_file_sha256s.every(isSha256))) ||
    !isSha256(prov.source_drills_digest_sha256) ||
    !isStrictlyAscendingBigIntList(prov.surge_deposits_eth_wei, posUintStrPattern) ||
    prov.surge_deposits_eth_wei.length > dualDeepMbMaxSurges ||
    !isStrictlyAscendingBigIntList(prov.base_fees_wei, posUintStrPattern) ||
    !isNonNegSafeInt(prov.counterfactual_1tx_gas_estimate) ||
    prov.counterfactual_1tx_gas_estimate < whaleOsakaDrillMinTxGas ||
    prov.counterfactual_only !== true ||
    prov.median_formula !== dualDeepMbMedianFormula ||
    prov.win_rate_bps_formula !== dualDeepMbWinRateFormula
  ) {
    return false;
  }

  const nBlocks = prov.source_drill_count;
  const surgeCount = prov.surge_deposits_eth_wei.length;
  const bfCount = prov.base_fees_wei.length;
  const cellsPerBlock = surgeCount * bfCount;
  const totalCellsExpected = nBlocks * cellsPerBlock;
  const cfGas = prov.counterfactual_1tx_gas_estimate;
  const maxBf = BigInt(prov.base_fees_wei[bfCount - 1]);

  const blocks = section.per_block_summaries;
  if (!Array.isArray(blocks) || blocks.length !== nBlocks) return false;

  let prevBlk = null;
  let blkDualSum = 0;
  let blkEkSum = 0;
  let blkWsSum = 0;
  let blkNoneSum = 0;
  let blkExecSplitsSum = 0;
  let minGainAll = null;
  let maxGainAll = null;
  let maxCfAll = 0n;
  let minGasAll = null;
  let maxGasAll = null;

  for (let i = 0; i < nBlocks; i += 1) {
    const row = blocks[i];
    const expFsha =
      prov.source_drill_file_sha256s === null ? null : prov.source_drill_file_sha256s[i];
    if (
      !hasExactKeys(row, dualDeepMbBlockSummaryKeys) ||
      !isPosSafeInt(row.fork_block_number) ||
      (prevBlk !== null && row.fork_block_number <= prevBlk) ||
      typeof row.fork_block_hash !== "string" ||
      !lowerHash32Pattern.test(row.fork_block_hash) ||
      row.fork_block_hash === depositProbeZeroHash32 ||
      row.source_drill_sha256 !== prov.source_drill_sha256s[i] ||
      row.source_drill_file_sha256 !== expFsha ||
      typeof row.hardfork !== "string" ||
      !whaleOsakaDrillHardforks.has(row.hardfork) ||
      typeof row.anvil_backend !== "string" ||
      !whaleOsakaDrillBackends.has(row.anvil_backend) ||
      typeof row.exchange_rate_wad !== "string" ||
      !posUintStrPattern.test(row.exchange_rate_wad) ||
      row.surges_passed_count !== surgeCount ||
      !isPosSafeInt(row.dual_splits_executed_count) ||
      row.dual_splits_executed_count > surgeCount ||
      !isNonNegSafeInt(row.dual_2tx_wins_count) ||
      !isNonNegSafeInt(row.ekubo_1tx_wins_count) ||
      !isNonNegSafeInt(row.wsteth_1tx_wins_count) ||
      !isNonNegSafeInt(row.none_profitable_count) ||
      row.total_cells_count !== cellsPerBlock ||
      row.dual_2tx_wins_count +
        row.ekubo_1tx_wins_count +
        row.wsteth_1tx_wins_count +
        row.none_profitable_count !==
        cellsPerBlock ||
      !isBpsInt(row.dual_2tx_win_rate_bps) ||
      BigInt(row.dual_2tx_win_rate_bps) !==
        (BigInt(row.dual_2tx_wins_count) * 10_000n) / BigInt(cellsPerBlock) ||
      !isSignedIntStr(row.min_dual_2tx_gain_vs_best_single_wei) ||
      !isSignedIntStr(row.max_dual_2tx_gain_vs_best_single_wei) ||
      !isUintStr(row.max_counterfactual_1tx_gas_savings_wei) ||
      !isNonNegSafeInt(row.combined_gas_min) ||
      !isNonNegSafeInt(row.combined_gas_max) ||
      row.combined_gas_min < 2 * whaleOsakaDrillMinTxGas ||
      row.combined_gas_min > row.combined_gas_max ||
      (row.dual_splits_executed_count === 1 && row.combined_gas_min !== row.combined_gas_max)
    ) {
      return false;
    }
    const bGmin = BigInt(row.min_dual_2tx_gain_vs_best_single_wei);
    const bGmax = BigInt(row.max_dual_2tx_gain_vs_best_single_wei);
    const bCf = BigInt(row.max_counterfactual_1tx_gas_savings_wei);
    const gasDiff = BigInt(row.combined_gas_max - cfGas);
    const expBlkCf = gasDiff > 0n ? gasDiff * maxBf : 0n;
    if (bGmin > bGmax || bCf !== expBlkCf) return false;

    prevBlk = row.fork_block_number;
    blkDualSum += row.dual_2tx_wins_count;
    blkEkSum += row.ekubo_1tx_wins_count;
    blkWsSum += row.wsteth_1tx_wins_count;
    blkNoneSum += row.none_profitable_count;
    blkExecSplitsSum += row.dual_splits_executed_count;
    if (minGainAll === null || bGmin < minGainAll) minGainAll = bGmin;
    if (maxGainAll === null || bGmax > maxGainAll) maxGainAll = bGmax;
    if (bCf > maxCfAll) maxCfAll = bCf;
    if (minGasAll === null || row.combined_gas_min < minGasAll) minGasAll = row.combined_gas_min;
    if (maxGasAll === null || row.combined_gas_max > maxGasAll) maxGasAll = row.combined_gas_max;
  }

  const s = section.summary;
  const expBmin = blocks[0].fork_block_number;
  const expBmax = blocks[nBlocks - 1].fork_block_number;
  if (
    !hasExactKeys(s, dualDeepMbSummaryKeys) ||
    s.all_blocks_invariants_passed !== true ||
    s.counterfactual_only !== true ||
    s.blocks_evaluated_count !== nBlocks ||
    s.block_number_min !== expBmin ||
    s.block_number_max !== expBmax ||
    s.block_span !== expBmax - expBmin ||
    s.surge_count !== surgeCount ||
    s.base_fee_count !== bfCount ||
    s.total_cells_evaluated !== totalCellsExpected ||
    s.dual_2tx_wins_total !== blkDualSum ||
    s.ekubo_1tx_wins_total !== blkEkSum ||
    s.wsteth_1tx_wins_total !== blkWsSum ||
    s.none_profitable_total !== blkNoneSum ||
    s.dual_2tx_wins_total +
      s.ekubo_1tx_wins_total +
      s.wsteth_1tx_wins_total +
      s.none_profitable_total !==
      s.total_cells_evaluated ||
    !isBpsInt(s.dual_2tx_win_rate_bps) ||
    BigInt(s.dual_2tx_win_rate_bps) !==
      (BigInt(s.dual_2tx_wins_total) * 10_000n) / BigInt(s.total_cells_evaluated) ||
    s.combined_gas_min !== minGasAll ||
    s.combined_gas_max !== maxGasAll ||
    !isNonNegSafeInt(s.combined_gas_median) ||
    !isValidOrderedTriplet(
      s.combined_gas_min,
      s.combined_gas_median,
      s.combined_gas_max,
      blkExecSplitsSum,
    ) ||
    !isSignedIntStr(s.worst_case_dual_2tx_gain_wei) ||
    !isSignedIntStr(s.best_case_dual_2tx_gain_wei) ||
    s.counterfactual_1tx_gas_estimate !== cfGas ||
    !isUintStr(s.max_counterfactual_1tx_gas_savings_wei) ||
    typeof s.recommend_1tx_savings_threshold_wei !== "string" ||
    !posUintStrPattern.test(s.recommend_1tx_savings_threshold_wei) ||
    typeof s.recommend_new_1tx_contract_entrypoint !== "boolean" ||
    typeof s.architectural_verdict !== "string" ||
    !dualDeepMbValidVerdicts.has(s.architectural_verdict) ||
    typeof s.architectural_verdict_rationale !== "string" ||
    s.architectural_verdict_rationale.trim() === ""
  ) {
    return false;
  }

  const worstWei = BigInt(s.worst_case_dual_2tx_gain_wei);
  const bestWei = BigInt(s.best_case_dual_2tx_gain_wei);
  const maxCfWei = BigInt(s.max_counterfactual_1tx_gas_savings_wei);
  const threshWei = BigInt(s.recommend_1tx_savings_threshold_wei);
  if (
    worstWei > bestWei ||
    worstWei !== minGainAll ||
    bestWei !== maxGainAll ||
    maxCfWei !== maxCfAll
  ) {
    return false;
  }
  const expRec = maxCfWei >= threshWei;
  const expVerdict = expRec ? "review_1tx_entrypoint" : "preserve_eip170_use_2tx";
  return (
    s.recommend_new_1tx_contract_entrypoint === expRec &&
    s.architectural_verdict === expVerdict
  );
}

function isValidDualDeepShadowBundle(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (hasUnlockedNestedAuthority(section)) return false;
  if (!section.available) {
    return section.schema == null &&
      section.disclaimer == null &&
      section.report_sha256 == null &&
      section.shadow_only == null &&
      section.unsigned_only == null &&
      section.raw_signed_tx_present == null &&
      section.broadcast_attempted == null &&
      section.rpc_cost_usd_micros == null &&
      section.block_binding == null &&
      section.provenance == null &&
      section.parameters == null &&
      section.plan == null &&
      section.anti_self_bid_ledger == null &&
      section.shadow_bundle == null &&
      section.telemetry == null &&
      section.summary == null;
  }
  if (
    !hasExactKeys(section, dualDeepShadowSectionKeys) ||
    section.schema !== "oasis.reth-dual-deep-2tx-shadow-bundle.v1" ||
    typeof section.disclaimer !== "string" ||
    section.disclaimer.trim() === "" ||
    !isSha256(section.report_sha256) ||
    section.shadow_only !== true ||
    section.unsigned_only !== true ||
    section.raw_signed_tx_present !== false ||
    section.broadcast_attempted !== false ||
    section.rpc_cost_usd_micros !== 0
  ) {
    return false;
  }

  const blk = section.block_binding;
  const prov = section.provenance;
  const params = section.parameters;
  const plan = section.plan;
  const ledger = section.anti_self_bid_ledger;
  const bundle = section.shadow_bundle;
  const tel = section.telemetry;
  const s = section.summary;

  if (
    !isPlainObject(blk) ||
    blk.chain_id !== 1 ||
    !isPosSafeInt(blk.block_number) ||
    typeof blk.block_hash !== "string" ||
    !lowerHash32Pattern.test(blk.block_hash) ||
    blk.block_hash === depositProbeZeroHash32 ||
    blk.same_block_verified !== true ||
    !isNonNegIntOrUintStr(blk.effective_base_fee_wei) ||
    !isPosIntOrUintStr(blk.exchange_rate_wad) ||
    !isPosSafeInt(blk.deadline)
  ) {
    return false;
  }
  if (
    !isPlainObject(prov) ||
    typeof prov.capture_mode !== "string" ||
    !dualDeepShadowCaptureModes.has(prov.capture_mode) ||
    !isNonNegSafeInt(prov.capture_requests_used) ||
    (prov.capture_mode === "offline_snapshots" && prov.capture_requests_used !== 0) ||
    typeof prov.compute_backend !== "string" ||
    !dualDeepShadowComputeBackends.has(prov.compute_backend) ||
    typeof prov.rust_kernel_used !== "boolean" ||
    prov.rust_kernel_used !== (prov.compute_backend === "rust_compiled_ffi") ||
    typeof prov.python_parity_verified !== "boolean" ||
    !isSha256(prov.rust_result_sha256) ||
    !isSha256(prov.plan_sha256)
  ) {
    return false;
  }
  if (
    !isPlainObject(params) ||
    !isPosIntOrUintStr(params.surge_deposit_eth_wei) ||
    !isNonNegIntOrUintStr(params.base_fee_wei) ||
    BigInt(params.base_fee_wei) !== BigInt(blk.effective_base_fee_wei) ||
    !isPosIntOrUintStr(params.min_net_profit_wei)
  ) {
    return false;
  }
  if (
    !isLockedNonAuthority(plan) ||
    plan.schema !== "oasis.reth-dual-deep-2tx-plan.v1" ||
    plan.shadow_only !== true ||
    plan.anti_self_bid_passed !== true ||
    !isSha256(plan.plan_sha256) ||
    plan.plan_sha256 !== prov.plan_sha256 ||
    plan.rust_result_sha256 !== prov.rust_result_sha256 ||
    typeof plan.selected_plan !== "string" ||
    plan.selected_plan === "" ||
    !isNonNegSafeInt(plan.tx_count) ||
    plan.tx_count > 2 ||
    !isNonNegIntOrUintStr(plan.selected_net_profit_wei) ||
    !isNonNegIntOrUintStr(plan.policy_max_bribe_wei) ||
    !isNonNegIntOrUintStr(plan.ekubo_reth_wei) ||
    !isNonNegIntOrUintStr(plan.wsteth_reth_wei) ||
    !isNonNegIntOrUintStr(plan.total_reth_wei) ||
    BigInt(plan.ekubo_reth_wei) + BigInt(plan.wsteth_reth_wei) !== BigInt(plan.total_reth_wei) ||
    !isBpsInt(plan.ekubo_share_bps) ||
    !isBpsInt(plan.wsteth_share_bps) ||
    plan.ekubo_share_bps + plan.wsteth_share_bps !== (BigInt(plan.total_reth_wei) > 0n ? 10_000 : 0) ||
    typeof plan.incumbent_single_tx_route !== "string" ||
    plan.incumbent_single_tx_route === "" ||
    !isNonNegIntOrUintStr(plan.incumbent_single_tx_net_profit_wei) ||
    typeof plan.dual_2tx_feasible !== "boolean" ||
    typeof plan.dual_2tx_profitable !== "boolean" ||
    !isNonNegIntOrUintStr(plan.dual_2tx_net_profit_wei) ||
    !isSignedIntOrIntStr(plan.dual_2tx_gain_vs_incumbent_wei)
  ) {
    return false;
  }
  const incProfitable = plan.incumbent_single_tx_route !== "none_profitable";
  const incNet = BigInt(plan.incumbent_single_tx_net_profit_wei);
  const dualNet = BigInt(plan.dual_2tx_net_profit_wei);
  const selectedNet = BigInt(plan.selected_net_profit_wei);
  const expGain = dualNet - (incProfitable ? incNet : 0n);
  if (BigInt(plan.dual_2tx_gain_vs_incumbent_wei) !== expGain) return false;
  if (plan.selected_plan === "dual_deep_sequential_2tx") {
    if (!plan.dual_2tx_profitable || selectedNet !== dualNet || (incProfitable && dualNet <= incNet)) {
      return false;
    }
  } else if (plan.selected_plan === "none_profitable") {
    if (selectedNet !== 0n || incProfitable || plan.dual_2tx_profitable) return false;
  } else if (selectedNet !== incNet || (plan.dual_2tx_profitable && dualNet > incNet)) {
    return false;
  }

  if (
    !isLockedNonAuthority(ledger) ||
    ledger.disjoint_pools_verified !== true ||
    !Array.isArray(ledger.tx1_pools) ||
    ledger.tx1_pools.length !== 1 ||
    !Array.isArray(ledger.tx2_pools) ||
    ledger.tx2_pools.length !== 2 ||
    ledger.tx2_pools.includes(ledger.tx1_pools[0]) ||
    ledger.pool_intersection_count !== 0 ||
    !Array.isArray(ledger.pool_intersection) ||
    ledger.pool_intersection.length !== 0 ||
    ledger.anti_self_bid_passed !== true ||
    ledger.self_bid_collisions_admitted !== 0 ||
    !isPlainObject(ledger.disjoint_leg_admission) ||
    !isPlainObject(ledger.disjoint_leg_admission.ledger_summary) ||
    ledger.disjoint_leg_admission.ledger_summary.self_bid_collisions_admitted !== 0 ||
    !isPlainObject(ledger.incumbent_dominance_check) ||
    !isPlainObject(ledger.incumbent_dominance_check.ledger_summary) ||
    ledger.incumbent_dominance_check.ledger_summary.self_bid_collisions_admitted !== 0 ||
    ledger.incumbent_dominance_check.active_winner_route !== plan.selected_plan
  ) {
    return false;
  }

  if (
    !isLockedNonAuthority(bundle) ||
    bundle.selected_plan !== plan.selected_plan ||
    bundle.unsigned_only !== true ||
    bundle.raw_signed_tx_present !== false ||
    bundle.broadcast_attempted !== false ||
    bundle.shadow_only !== true ||
    typeof bundle.bribe_allocation_policy !== "string" ||
    !dualDeepShadowBribePolicies.has(bundle.bribe_allocation_policy) ||
    !isNonNegSafeInt(bundle.tx_count) ||
    !Array.isArray(bundle.transactions) ||
    bundle.transactions.length !== bundle.tx_count ||
    !isNonNegSafeInt(bundle.total_estimated_gas) ||
    !isNonNegSafeInt(bundle.total_calldata_bytes) ||
    !isNonNegIntOrUintStr(bundle.policy_max_bribe_wei) ||
    BigInt(bundle.policy_max_bribe_wei) !== BigInt(plan.policy_max_bribe_wei) ||
    !isNonNegIntOrUintStr(bundle.total_bribe_wei)
  ) {
    return false;
  }
  if (plan.selected_plan === "dual_deep_sequential_2tx") {
    if (bundle.tx_count !== 2 || bundle.total_calldata_bytes !== 264 || bundle.skip_reason !== null) {
      return false;
    }
  } else if (plan.selected_plan === "ekubo_direct_only") {
    if (bundle.tx_count !== 1 || bundle.total_calldata_bytes !== 100 || bundle.skip_reason !== null) {
      return false;
    }
  } else if (plan.selected_plan === "wsteth_two_hop_only") {
    if (bundle.tx_count !== 1 || bundle.total_calldata_bytes !== 164 || bundle.skip_reason !== null) {
      return false;
    }
  } else if (
    bundle.tx_count !== 0 ||
    bundle.total_calldata_bytes !== 0 ||
    bundle.bundle_calldata_sha256 !== null ||
    typeof bundle.skip_reason !== "string" ||
    bundle.skip_reason === ""
  ) {
    return false;
  }
  let txBytesSum = 0;
  let txBribeSum = 0n;
  for (const tx of bundle.transactions) {
    if (
      !isPlainObject(tx) ||
      tx.unsigned_only !== true ||
      tx.raw_signed_tx_present !== false ||
      !isPosSafeInt(tx.calldata_bytes) ||
      !isSha256(tx.calldata_sha256) ||
      !isNonNegIntOrUintStr(tx.bribe_wei)
    ) {
      return false;
    }
    txBytesSum += tx.calldata_bytes;
    txBribeSum += BigInt(tx.bribe_wei);
  }
  if (txBytesSum !== bundle.total_calldata_bytes || txBribeSum !== BigInt(bundle.total_bribe_wei)) {
    return false;
  }
  if (bundle.tx_count > 0) {
    if (
      !isSha256(bundle.bundle_calldata_sha256) ||
      BigInt(bundle.total_bribe_wei) !== BigInt(plan.policy_max_bribe_wei)
    ) {
      return false;
    }
  }

  if (
    !hasExactKeys(tel, dualDeepShadowTelemetryKeys) ||
    !isNonNegSafeInt(tel.rust_plan_us) ||
    !isNonNegSafeInt(tel.calldata_encode_us) ||
    !isNonNegSafeInt(tel.ledger_admit_us) ||
    !isNonNegSafeInt(tel.total_compute_us) ||
    tel.total_compute_us < tel.rust_plan_us + tel.calldata_encode_us + tel.ledger_admit_us
  ) {
    return false;
  }

  if (!hasExactKeys(s, dualDeepShadowSummaryKeys)) return false;
  return (
    s.chain_id === blk.chain_id &&
    s.block_number === blk.block_number &&
    s.block_hash === blk.block_hash &&
    s.same_block_verified === true &&
    isUintStr(s.effective_base_fee_wei) &&
    BigInt(s.effective_base_fee_wei) === BigInt(blk.effective_base_fee_wei) &&
    typeof s.exchange_rate_wad === "string" &&
    posUintStrPattern.test(s.exchange_rate_wad) &&
    BigInt(s.exchange_rate_wad) === BigInt(blk.exchange_rate_wad) &&
    s.deadline === blk.deadline &&
    s.capture_mode === prov.capture_mode &&
    s.capture_requests_used === prov.capture_requests_used &&
    s.rpc_cost_usd_micros === 0 &&
    s.compute_backend === prov.compute_backend &&
    s.rust_kernel_used === prov.rust_kernel_used &&
    s.python_parity_verified === prov.python_parity_verified &&
    typeof s.surge_deposit_eth_wei === "string" &&
    posUintStrPattern.test(s.surge_deposit_eth_wei) &&
    BigInt(s.surge_deposit_eth_wei) === BigInt(params.surge_deposit_eth_wei) &&
    s.selected_plan === plan.selected_plan &&
    s.tx_count === bundle.tx_count &&
    isUintStr(s.selected_net_profit_wei) &&
    BigInt(s.selected_net_profit_wei) === selectedNet &&
    isSignedIntStr(s.dual_2tx_gain_vs_incumbent_wei) &&
    BigInt(s.dual_2tx_gain_vs_incumbent_wei) === expGain &&
    s.incumbent_single_tx_route === plan.incumbent_single_tx_route &&
    s.ekubo_share_bps === plan.ekubo_share_bps &&
    s.wsteth_share_bps === plan.wsteth_share_bps &&
    isUintStr(s.policy_max_bribe_wei) &&
    BigInt(s.policy_max_bribe_wei) === BigInt(plan.policy_max_bribe_wei) &&
    s.bribe_allocation_policy === bundle.bribe_allocation_policy &&
    isUintStr(s.total_bribe_wei) &&
    BigInt(s.total_bribe_wei) === BigInt(bundle.total_bribe_wei) &&
    s.disjoint_pools_verified === true &&
    s.pool_intersection_count === 0 &&
    s.anti_self_bid_passed === true &&
    s.self_bid_collisions_admitted === 0 &&
    s.total_estimated_gas === bundle.total_estimated_gas &&
    s.total_calldata_bytes === bundle.total_calldata_bytes &&
    s.bundle_calldata_sha256 === bundle.bundle_calldata_sha256 &&
    s.skip_reason === bundle.skip_reason &&
    s.unsigned_only === true &&
    s.raw_signed_tx_present === false &&
    s.broadcast_attempted === false &&
    s.rust_plan_us === tel.rust_plan_us &&
    s.ledger_admit_us === tel.ledger_admit_us &&
    s.calldata_encode_us === tel.calldata_encode_us &&
    s.total_compute_us === tel.total_compute_us
  );
}

function isValidMonitorPercentileStats(stats) {
  return hasExactKeys(stats, dualDeepShadowMonitorPercentileKeys) &&
    isNonNegSafeInt(stats.min) &&
    isNonNegSafeInt(stats.p50) &&
    isNonNegSafeInt(stats.p95) &&
    isNonNegSafeInt(stats.max) &&
    stats.min <= stats.p50 &&
    stats.p50 <= stats.p95 &&
    stats.p95 <= stats.max;
}

function isValidMonitorLatencyBucket(bucket, expectedCount) {
  if (!hasExactKeys(bucket, dualDeepShadowMonitorLatencyBucketKeys)) return false;
  if (bucket.sample_count !== expectedCount) return false;
  for (const metric of ["rust_plan_us", "ledger_admit_us", "calldata_encode_us", "total_compute_us"]) {
    if (expectedCount === 0) {
      if (bucket[metric] !== null) return false;
    } else if (!isValidMonitorPercentileStats(bucket[metric])) {
      return false;
    }
  }
  return true;
}

function isValidDualDeepShadowMonitor(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (hasUnlockedNestedAuthority(section)) return false;
  if (!section.available) {
    return section.schema == null &&
      section.disclaimer == null &&
      section.report_sha256 == null &&
      section.shadow_only == null &&
      section.unsigned_only == null &&
      section.raw_signed_tx_present == null &&
      section.broadcast_attempted == null &&
      section.rpc_cost_usd_micros == null &&
      section.provenance == null &&
      section.window_summary == null &&
      section.drift_metrics == null &&
      section.latency_telemetry == null &&
      section.safety_invariants == null &&
      section.osaka_anvil_parity == null &&
      section.per_block_samples == null &&
      section.summary == null;
  }
  if (
    !hasExactKeys(section, dualDeepShadowMonitorSectionKeys) ||
    section.schema !== "oasis.reth-dual-deep-2tx-shadow-monitor.v1" ||
    typeof section.disclaimer !== "string" ||
    section.disclaimer.trim() === "" ||
    !isSha256(section.report_sha256) ||
    section.shadow_only !== true ||
    section.unsigned_only !== true ||
    section.raw_signed_tx_present !== false ||
    section.broadcast_attempted !== false ||
    section.rpc_cost_usd_micros !== 0
  ) {
    return false;
  }

  const prov = section.provenance;
  const ws = section.window_summary;
  const dm = section.drift_metrics;
  const lt = section.latency_telemetry;
  const si = section.safety_invariants;
  const parity = section.osaka_anvil_parity;
  const samples = section.per_block_samples;
  const s = section.summary;

  if (!Array.isArray(samples) || samples.length < 1 || samples.length > 64) return false;
  if (
    !isPlainObject(prov) ||
    prov.chain_id !== 1 ||
    typeof prov.monitor_capture_mode !== "string" ||
    !dualDeepShadowMonitorCaptureModes.has(prov.monitor_capture_mode) ||
    prov.source_bundle_schema !== "oasis.reth-dual-deep-2tx-shadow-bundle.v1" ||
    prov.source_bundle_count !== samples.length ||
    !Array.isArray(prov.source_bundle_sha256s) ||
    prov.source_bundle_sha256s.length !== samples.length ||
    !prov.source_bundle_sha256s.every(isSha256) ||
    !isSha256(prov.source_bundles_digest_sha256) ||
    !isSha256(prov.bundle_calldatas_digest_sha256) ||
    !isNonNegSafeInt(prov.source_osaka_drill_count) ||
    !isPosIntOrUintStr(prov.surge_deposit_eth_wei)
  ) {
    return false;
  }

  const surgeWei = BigInt(prov.surge_deposit_eth_wei);
  let prevBlock = 0;
  let dualCnt = 0;
  let ekCnt = 0;
  let wsCnt = 0;
  let bundleReqs = 0;
  let hotpathCnt = 0;
  let minEkShare = 10_000;
  let maxEkShare = 0;
  for (const sample of samples) {
    if (
      !isPlainObject(sample) ||
      !isPosSafeInt(sample.block_number) ||
      sample.block_number <= prevBlock ||
      typeof sample.block_hash !== "string" ||
      !lowerHash32Pattern.test(sample.block_hash) ||
      sample.block_hash === depositProbeZeroHash32 ||
      !isPosIntOrUintStr(sample.surge_deposit_eth_wei) ||
      BigInt(sample.surge_deposit_eth_wei) !== surgeWei ||
      !isNonNegSafeInt(sample.capture_requests_used) ||
      typeof sample.python_parity_verified !== "boolean" ||
      typeof sample.selected_plan !== "string" ||
      typeof sample.dual_2tx_selected !== "boolean" ||
      sample.dual_2tx_selected !== (sample.selected_plan === "dual_deep_sequential_2tx") ||
      !isBpsInt(sample.ekubo_share_bps) ||
      !isBpsInt(sample.wsteth_share_bps) ||
      sample.same_block_verified !== true ||
      sample.disjoint_pools_verified !== true ||
      sample.anti_self_bid_passed !== true ||
      sample.self_bid_collisions_admitted !== 0 ||
      sample.unsigned_only !== true ||
      sample.raw_signed_tx_present !== false ||
      sample.broadcast_attempted !== false ||
      sample.rpc_cost_usd_micros !== 0 ||
      !hasExactKeys(sample.telemetry, dualDeepShadowTelemetryKeys) ||
      !isNonNegSafeInt(sample.telemetry.rust_plan_us) ||
      !isNonNegSafeInt(sample.telemetry.ledger_admit_us) ||
      !isNonNegSafeInt(sample.telemetry.calldata_encode_us) ||
      !isNonNegSafeInt(sample.telemetry.total_compute_us) ||
      sample.telemetry.total_compute_us <
        sample.telemetry.rust_plan_us +
          sample.telemetry.ledger_admit_us +
          sample.telemetry.calldata_encode_us
    ) {
      return false;
    }
    prevBlock = sample.block_number;
    bundleReqs += sample.capture_requests_used;
    if (sample.dual_2tx_selected) dualCnt += 1;
    else if (sample.selected_plan === "ekubo_direct_only") ekCnt += 1;
    else if (sample.selected_plan === "wsteth_two_hop_only") wsCnt += 1;
    if (!sample.python_parity_verified) hotpathCnt += 1;
    if (sample.ekubo_share_bps < minEkShare) minEkShare = sample.ekubo_share_bps;
    if (sample.ekubo_share_bps > maxEkShare) maxEkShare = sample.ekubo_share_bps;
  }

  const n = samples.length;
  const minBlk = samples[0].block_number;
  const maxBlk = samples[n - 1].block_number;
  const otherCnt = n - dualCnt - ekCnt - wsCnt;
  const expWinRateBps = Number((BigInt(dualCnt) * 10_000n) / BigInt(n));
  if (
    !isLockedNonAuthority(ws) ||
    ws.shadow_only !== true ||
    ws.unsigned_only !== true ||
    ws.raw_signed_tx_present !== false ||
    ws.broadcast_attempted !== false ||
    ws.sample_count !== n ||
    ws.min_block_number !== minBlk ||
    ws.max_block_number !== maxBlk ||
    ws.block_span !== maxBlk - minBlk ||
    !isPosIntOrUintStr(ws.surge_deposit_eth_wei) ||
    BigInt(ws.surge_deposit_eth_wei) !== surgeWei ||
    ws.bundle_capture_requests_used !== bundleReqs ||
    !isNonNegSafeInt(ws.head_query_requests_used) ||
    ws.total_capture_requests_used !== bundleReqs + ws.head_query_requests_used ||
    ws.rpc_cost_usd_micros !== 0 ||
    ws.dual_2tx_selected_count !== dualCnt ||
    ws.ekubo_only_selected_count !== ekCnt ||
    ws.wsteth_only_selected_count !== wsCnt ||
    ws.other_or_none_selected_count !== otherCnt ||
    ws.dual_2tx_win_rate_bps !== expWinRateBps
  ) {
    return false;
  }

  if (
    !isPlainObject(dm) ||
    !isPlainObject(dm.net_profit_wei) ||
    !isPlainObject(dm.gain_vs_incumbent_wei) ||
    !isPlainObject(dm.ekubo_share_bps) ||
    !isPlainObject(dm.base_fee_wei) ||
    !isPlainObject(dm.exchange_rate_wad)
  ) {
    return false;
  }
  const np = dm.net_profit_wei;
  const g = dm.gain_vs_incumbent_wei;
  const ek = dm.ekubo_share_bps;
  const bf = dm.base_fee_wei;
  const er = dm.exchange_rate_wad;
  if (
    !isNonNegIntOrUintStr(np.min) ||
    !isNonNegIntOrUintStr(np.median) ||
    !isNonNegIntOrUintStr(np.max) ||
    !isNonNegIntOrUintStr(np.drift_range_wei) ||
    !isNonNegSafeInt(np.drift_bps) ||
    BigInt(np.min) > BigInt(np.median) ||
    BigInt(np.median) > BigInt(np.max) ||
    BigInt(np.drift_range_wei) !== BigInt(np.max) - BigInt(np.min) ||
    !isSignedIntOrIntStr(g.min) ||
    !isSignedIntOrIntStr(g.median) ||
    !isSignedIntOrIntStr(g.max) ||
    !isNonNegIntOrUintStr(g.drift_range_wei) ||
    BigInt(g.min) > BigInt(g.median) ||
    BigInt(g.median) > BigInt(g.max) ||
    BigInt(g.drift_range_wei) !== BigInt(g.max) - BigInt(g.min) ||
    !isBpsInt(ek.min) ||
    !isBpsInt(ek.median) ||
    !isBpsInt(ek.max) ||
    !isBpsInt(ek.drift_bps) ||
    ek.min !== minEkShare ||
    ek.max !== maxEkShare ||
    ek.min > ek.median ||
    ek.median > ek.max ||
    ek.drift_bps !== ek.max - ek.min ||
    !isNonNegIntOrUintStr(bf.min) ||
    !isNonNegIntOrUintStr(bf.median) ||
    !isNonNegIntOrUintStr(bf.max) ||
    !isNonNegIntOrUintStr(bf.drift_range_wei) ||
    BigInt(bf.min) > BigInt(bf.median) ||
    BigInt(bf.median) > BigInt(bf.max) ||
    BigInt(bf.drift_range_wei) !== BigInt(bf.max) - BigInt(bf.min) ||
    !isPosSafeInt(er.regime_count) ||
    !Array.isArray(er.distinct_exchange_rates_wad) ||
    er.distinct_exchange_rates_wad.length !== er.regime_count
  ) {
    return false;
  }

  if (
    !isPlainObject(lt) ||
    !isNonNegSafeInt(lt.parity_verified_sample_count) ||
    lt.parity_verified_sample_count !== n - hotpathCnt ||
    !isValidMonitorLatencyBucket(lt.all_samples, n) ||
    !isValidMonitorLatencyBucket(lt.hotpath_only_samples, hotpathCnt)
  ) {
    return false;
  }

  if (
    !isPlainObject(si) ||
    si.all_disjoint_pools_verified !== true ||
    si.all_anti_self_bid_passed !== true ||
    si.total_self_bid_collisions_admitted !== 0 ||
    si.all_unsigned_only !== true ||
    si.any_raw_signed_tx_present !== false ||
    si.any_broadcast_attempted !== false ||
    si.all_same_block_verified !== true ||
    si.all_rpc_cost_zero !== true ||
    si.all_safety_invariants_passed !== true
  ) {
    return false;
  }

  if (
    !isPlainObject(parity) ||
    !isNonNegSafeInt(parity.supplied_drill_count) ||
    !isNonNegSafeInt(parity.matched_block_count) ||
    !isNonNegSafeInt(parity.unmatched_drill_count) ||
    parity.supplied_drill_count !== parity.matched_block_count + parity.unmatched_drill_count ||
    parity.supplied_drill_count !== prov.source_osaka_drill_count ||
    !isBpsInt(parity.max_anvil_parity_drift_bps) ||
    typeof parity.all_matched_within_drift_threshold !== "boolean" ||
    typeof parity.parity_status !== "string" ||
    !dualDeepShadowMonitorParityStatuses.has(parity.parity_status) ||
    !Array.isArray(parity.matched_checks) ||
    parity.matched_checks.length !== parity.matched_block_count
  ) {
    return false;
  }
  if (parity.matched_block_count === 0) {
    if (
      parity.parity_status !== "not_evaluated" ||
      parity.all_matched_within_drift_threshold !== true ||
      parity.max_observed_abs_diff_wei !== null ||
      parity.max_observed_abs_diff_bps_of_surge !== null ||
      parity.max_observed_abs_diff_bps_of_evm_profit !== null
    ) {
      return false;
    }
  } else {
    const expStatus = parity.all_matched_within_drift_threshold
      ? "verified_within_threshold"
      : "drift_threshold_exceeded";
    if (
      parity.parity_status !== expStatus ||
      !isNonNegIntOrUintStr(parity.max_observed_abs_diff_wei) ||
      !isNonNegSafeInt(parity.max_observed_abs_diff_bps_of_surge) ||
      (parity.max_observed_abs_diff_bps_of_evm_profit !== null &&
        !isNonNegSafeInt(parity.max_observed_abs_diff_bps_of_evm_profit))
    ) {
      return false;
    }
  }

  if (!hasExactKeys(s, dualDeepShadowMonitorSummaryKeys)) return false;
  const hpRust = lt.hotpath_only_samples.rust_plan_us;
  const hpTot = lt.hotpath_only_samples.total_compute_us;
  const allRust = lt.all_samples.rust_plan_us;
  const allTot = lt.all_samples.total_compute_us;
  return (
    s.chain_id === prov.chain_id &&
    s.monitor_capture_mode === prov.monitor_capture_mode &&
    s.sample_count === ws.sample_count &&
    s.min_block_number === ws.min_block_number &&
    s.max_block_number === ws.max_block_number &&
    s.block_span === ws.block_span &&
    typeof s.surge_deposit_eth_wei === "string" &&
    posUintStrPattern.test(s.surge_deposit_eth_wei) &&
    BigInt(s.surge_deposit_eth_wei) === surgeWei &&
    s.bundle_capture_requests_used === ws.bundle_capture_requests_used &&
    s.head_query_requests_used === ws.head_query_requests_used &&
    s.total_capture_requests_used === ws.total_capture_requests_used &&
    s.rpc_cost_usd_micros === 0 &&
    s.dual_2tx_selected_count === ws.dual_2tx_selected_count &&
    s.ekubo_only_selected_count === ws.ekubo_only_selected_count &&
    s.wsteth_only_selected_count === ws.wsteth_only_selected_count &&
    s.other_or_none_selected_count === ws.other_or_none_selected_count &&
    s.dual_2tx_win_rate_bps === ws.dual_2tx_win_rate_bps &&
    isUintStr(s.net_profit_min_wei) &&
    BigInt(s.net_profit_min_wei) === BigInt(np.min) &&
    isUintStr(s.net_profit_median_wei) &&
    BigInt(s.net_profit_median_wei) === BigInt(np.median) &&
    isUintStr(s.net_profit_max_wei) &&
    BigInt(s.net_profit_max_wei) === BigInt(np.max) &&
    isUintStr(s.net_profit_drift_range_wei) &&
    BigInt(s.net_profit_drift_range_wei) === BigInt(np.drift_range_wei) &&
    s.net_profit_drift_bps === np.drift_bps &&
    isSignedIntStr(s.gain_vs_incumbent_min_wei) &&
    BigInt(s.gain_vs_incumbent_min_wei) === BigInt(g.min) &&
    isSignedIntStr(s.gain_vs_incumbent_median_wei) &&
    BigInt(s.gain_vs_incumbent_median_wei) === BigInt(g.median) &&
    isSignedIntStr(s.gain_vs_incumbent_max_wei) &&
    BigInt(s.gain_vs_incumbent_max_wei) === BigInt(g.max) &&
    s.ekubo_share_min_bps === ek.min &&
    s.ekubo_share_median_bps === ek.median &&
    s.ekubo_share_max_bps === ek.max &&
    s.ekubo_share_drift_bps === ek.drift_bps &&
    isUintStr(s.base_fee_min_wei) &&
    BigInt(s.base_fee_min_wei) === BigInt(bf.min) &&
    isUintStr(s.base_fee_median_wei) &&
    BigInt(s.base_fee_median_wei) === BigInt(bf.median) &&
    isUintStr(s.base_fee_max_wei) &&
    BigInt(s.base_fee_max_wei) === BigInt(bf.max) &&
    s.exchange_rate_regime_count === er.regime_count &&
    s.parity_verified_sample_count === lt.parity_verified_sample_count &&
    s.hotpath_sample_count === lt.hotpath_only_samples.sample_count &&
    s.hotpath_rust_plan_p50_us === (hpRust === null ? null : hpRust.p50) &&
    s.hotpath_rust_plan_p95_us === (hpRust === null ? null : hpRust.p95) &&
    s.hotpath_total_compute_p50_us === (hpTot === null ? null : hpTot.p50) &&
    s.hotpath_total_compute_p95_us === (hpTot === null ? null : hpTot.p95) &&
    s.all_samples_rust_plan_p50_us === allRust.p50 &&
    s.all_samples_rust_plan_p95_us === allRust.p95 &&
    s.all_samples_total_compute_p50_us === allTot.p50 &&
    s.all_samples_total_compute_p95_us === allTot.p95 &&
    s.osaka_supplied_drill_count === parity.supplied_drill_count &&
    s.osaka_matched_block_count === parity.matched_block_count &&
    s.osaka_max_anvil_parity_drift_bps === parity.max_anvil_parity_drift_bps &&
    s.osaka_parity_status === parity.parity_status &&
    s.osaka_all_matched_within_threshold === parity.all_matched_within_drift_threshold &&
    (parity.max_observed_abs_diff_wei === null
      ? s.osaka_max_abs_diff_wei === null
      : isUintStr(s.osaka_max_abs_diff_wei) &&
        BigInt(s.osaka_max_abs_diff_wei) === BigInt(parity.max_observed_abs_diff_wei)) &&
    s.osaka_max_abs_diff_bps_of_surge === parity.max_observed_abs_diff_bps_of_surge &&
    s.osaka_max_abs_diff_bps_of_evm_profit === parity.max_observed_abs_diff_bps_of_evm_profit &&
    s.all_disjoint_pools_verified === true &&
    s.all_anti_self_bid_passed === true &&
    s.total_self_bid_collisions_admitted === 0 &&
    s.all_unsigned_only === true &&
    s.any_raw_signed_tx_present === false &&
    s.any_broadcast_attempted === false &&
    s.all_same_block_verified === true &&
    s.all_rpc_cost_zero === true &&
    s.all_safety_invariants_passed === true
  );
}

function isValidSaturnUnlockWatcher(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (hasUnlockedNestedAuthority(section)) return false;
  if (!section.available) {
    return section.schema == null &&
      section.disclaimer == null &&
      section.report_sha256 == null &&
      section.shadow_only == null &&
      section.observation_only == null &&
      section.rpc_cost_usd_micros == null &&
      section.provenance == null &&
      section.calendar_snapshots == null &&
      section.parameters == null &&
      section.beacon_delta == null &&
      section.watcher_status_verdict == null &&
      section.material_change_detected == null &&
      section.next_recommended_check_seconds == null &&
      section.next_recommended_check_timestamp_s == null &&
      section.next_recommended_check_utc == null &&
      section.summary == null &&
      section.queue_diff == null &&
      section.horizon_crossings == null &&
      section.megapool_diffs == null &&
      section.imminent_unlock_clusters == null;
  }
  if (
    !hasExactKeys(section, saturnWatcherSectionKeys) ||
    section.schema !== "oasis.reth-saturn-unlock-watcher.v1" ||
    typeof section.disclaimer !== "string" ||
    section.disclaimer.trim() === "" ||
    !isSha256(section.report_sha256) ||
    section.shadow_only !== true ||
    section.observation_only !== true ||
    section.rpc_cost_usd_micros !== 0
  ) {
    return false;
  }

  const prov = section.provenance;
  const snaps = section.calendar_snapshots;
  const bd = section.beacon_delta;
  const qdiff = section.queue_diff;
  const crossings = section.horizon_crossings;
  const diffs = section.megapool_diffs;
  const clusters = section.imminent_unlock_clusters;
  const s = section.summary;

  if (
    !isPlainObject(prov) ||
    prov.chain_id !== 1 ||
    prov.rpc_cost_usd_micros !== 0 ||
    typeof prov.capture_mode !== "string" ||
    !saturnWatcherCaptureModes.has(prov.capture_mode) ||
    !isNonNegSafeInt(prov.beacon_requests_used) ||
    prov.baseline_calendar_schema !== "oasis.reth-saturn-unlock-calendar.v1" ||
    prov.current_calendar_schema !== "oasis.reth-saturn-unlock-calendar.v1" ||
    !isSha256(prov.baseline_calendar_sha256) ||
    !isSha256(prov.current_calendar_sha256) ||
    !isSha256(prov.snapshot_pair_sha256)
  ) {
    return false;
  }

  if (!isPlainObject(snaps) || !isPlainObject(snaps.baseline) || !isPlainObject(snaps.current)) {
    return false;
  }
  const baseSnap = snaps.baseline;
  const currSnap = snaps.current;
  if (
    baseSnap.report_sha256 !== prov.baseline_calendar_sha256 ||
    currSnap.report_sha256 !== prov.current_calendar_sha256 ||
    !isNonNegSafeInt(baseSnap.beacon_head_slot) ||
    !isNonNegSafeInt(currSnap.beacon_head_slot) ||
    currSnap.beacon_head_slot < baseSnap.beacon_head_slot ||
    !isNonNegSafeInt(baseSnap.beacon_head_epoch) ||
    !isNonNegSafeInt(currSnap.beacon_head_epoch) ||
    currSnap.beacon_head_epoch < baseSnap.beacon_head_epoch ||
    !isNonNegSafeInt(baseSnap.beacon_head_timestamp_s) ||
    !isNonNegSafeInt(currSnap.beacon_head_timestamp_s) ||
    currSnap.beacon_head_timestamp_s < baseSnap.beacon_head_timestamp_s ||
    !isNonNegSafeInt(baseSnap.exit_unlocks_block_number) ||
    !isNonNegSafeInt(currSnap.exit_unlocks_block_number) ||
    currSnap.exit_unlocks_block_number < baseSnap.exit_unlocks_block_number ||
    !isNonNegSafeInt(baseSnap.megapools_tracked) ||
    !isNonNegSafeInt(currSnap.megapools_tracked) ||
    !saturnCalAlertSet.has(baseSnap.global_alert_level) ||
    !saturnCalAlertSet.has(currSnap.global_alert_level) ||
    !isUintStr(baseSnap.total_pending_protocol_share_eth_wei) ||
    !isUintStr(currSnap.total_pending_protocol_share_eth_wei) ||
    !isUintStr(currSnap.total_locked_protocol_share_eth_wei) ||
    !isUintStr(currSnap.total_callable_protocol_share_eth_wei)
  ) {
    return false;
  }

  if (
    !hasExactKeys(bd, saturnWatcherBeaconDeltaKeys) ||
    bd.baseline_head_slot !== baseSnap.beacon_head_slot ||
    bd.current_head_slot !== currSnap.beacon_head_slot ||
    bd.head_slot_delta !== currSnap.beacon_head_slot - baseSnap.beacon_head_slot ||
    bd.baseline_head_epoch !== baseSnap.beacon_head_epoch ||
    bd.current_head_epoch !== currSnap.beacon_head_epoch ||
    bd.head_epoch_delta !== currSnap.beacon_head_epoch - baseSnap.beacon_head_epoch ||
    bd.baseline_head_timestamp_s !== baseSnap.beacon_head_timestamp_s ||
    bd.current_head_timestamp_s !== currSnap.beacon_head_timestamp_s ||
    bd.baseline_head_utc !== baseSnap.beacon_head_utc ||
    bd.current_head_utc !== currSnap.beacon_head_utc ||
    !isNonNegSafeInt(bd.elapsed_wall_seconds) ||
    bd.expected_slot_seconds !== bd.head_slot_delta * 12 ||
    !Number.isSafeInteger(bd.slot_clock_drift_s) ||
    bd.slot_clock_drift_s !== bd.elapsed_wall_seconds - bd.expected_slot_seconds ||
    typeof bd.wall_clock_source !== "string" ||
    !saturnWatcherWallClockSources.has(bd.wall_clock_source) ||
    (bd.wall_clock_source === "beacon_head_timestamp" &&
      bd.elapsed_wall_seconds !== currSnap.beacon_head_timestamp_s - baseSnap.beacon_head_timestamp_s) ||
    bd.baseline_execution_block_number !== baseSnap.exit_unlocks_block_number ||
    bd.current_execution_block_number !== currSnap.exit_unlocks_block_number ||
    bd.execution_block_delta !== currSnap.exit_unlocks_block_number - baseSnap.exit_unlocks_block_number
  ) {
    return false;
  }

  if (
    typeof section.watcher_status_verdict !== "string" ||
    !saturnWatcherVerdicts.has(section.watcher_status_verdict) ||
    typeof section.material_change_detected !== "boolean" ||
    !isPosSafeInt(section.next_recommended_check_seconds) ||
    !isPosSafeInt(section.next_recommended_check_timestamp_s) ||
    section.next_recommended_check_timestamp_s !==
      currSnap.beacon_head_timestamp_s + section.next_recommended_check_seconds ||
    typeof section.next_recommended_check_utc !== "string" ||
    section.next_recommended_check_utc.trim() === "" ||
    !isPlainObject(qdiff) ||
    !Array.isArray(crossings) ||
    !Array.isArray(diffs) ||
    !Array.isArray(clusters)
  ) {
    return false;
  }

  if (
    crossings.length > 0 &&
    (!section.material_change_detected || section.watcher_status_verdict === "steady_countdown")
  ) {
    return false;
  }

  for (const cr of crossings) {
    if (
      !hasExactKeys(cr, saturnWatcherCrossingKeys) ||
      typeof cr.megapool !== "string" ||
      !lowerAddrPattern.test(cr.megapool) ||
      !isNonNegSafeInt(cr.threshold_s) ||
      typeof cr.threshold_label !== "string" ||
      cr.threshold_label.trim() === "" ||
      !isNonNegSafeInt(cr.baseline_countdown_s) ||
      !isNonNegSafeInt(cr.current_countdown_s) ||
      !(cr.baseline_countdown_s > cr.threshold_s && cr.current_countdown_s <= cr.threshold_s) ||
      !saturnCalLifecycleSet.has(cr.current_lifecycle_state) ||
      !saturnCalAlertSet.has(cr.current_alert_level) ||
      !isUintStr(cr.expected_unlock_eth_wei) ||
      cr.triggers_unlocked_shadow !== (cr.threshold_s === 0)
    ) {
      return false;
    }
  }

  let prevUnlockTs = -1;
  for (const cl of clusters) {
    if (
      !hasExactKeys(cl, saturnWatcherClusterKeys) ||
      typeof cl.megapool !== "string" ||
      !lowerAddrPattern.test(cl.megapool) ||
      !saturnCalLifecycleSet.has(cl.lifecycle_state) ||
      !isNonNegSafeInt(cl.earliest_unlock_utc_timestamp_s) ||
      cl.earliest_unlock_utc_timestamp_s < prevUnlockTs ||
      typeof cl.earliest_unlock_utc !== "string" ||
      cl.earliest_unlock_utc.trim() === "" ||
      !isNonNegSafeInt(cl.seconds_until_unlock) ||
      !isNonNegSafeInt(cl.exiting_validator_count) ||
      !isNonNegSafeInt(cl.slashed_validator_count) ||
      !isUintStr(cl.expected_unlock_eth_wei) ||
      !isUintStr(cl.projected_unlock_eth_wei) ||
      !isNonNegSafeInt(cl.breakeven_base_fee_gwei_x1000) ||
      !saturnCalAlertSet.has(cl.current_alert_level) ||
      !isPosSafeInt(cl.recommended_poll_interval_s) ||
      !Array.isArray(cl.crossed_thresholds_s)
    ) {
      return false;
    }
    prevUnlockTs = cl.earliest_unlock_utc_timestamp_s;
  }

  if (!hasExactKeys(s, saturnWatcherSummaryKeys)) return false;
  const earliest = clusters.length > 0 ? clusters[0] : null;
  const baseEth = BigInt(baseSnap.total_pending_protocol_share_eth_wei);
  const currEth = BigInt(currSnap.total_pending_protocol_share_eth_wei);
  return (
    s.watcher_status_verdict === section.watcher_status_verdict &&
    s.material_change_detected === section.material_change_detected &&
    s.baseline_global_alert_level === baseSnap.global_alert_level &&
    s.current_global_alert_level === currSnap.global_alert_level &&
    s.global_alert_level_changed === (baseSnap.global_alert_level !== currSnap.global_alert_level) &&
    s.baseline_megapools_tracked === baseSnap.megapools_tracked &&
    s.current_megapools_tracked === currSnap.megapools_tracked &&
    s.horizon_crossing_count === crossings.length &&
    s.imminent_unlock_cluster_count === clusters.length &&
    isUintStr(s.total_baseline_eth_to_unlock_wei) &&
    BigInt(s.total_baseline_eth_to_unlock_wei) === baseEth &&
    isUintStr(s.total_current_eth_to_unlock_wei) &&
    BigInt(s.total_current_eth_to_unlock_wei) === currEth &&
    isSignedIntStr(s.total_eth_to_unlock_delta_wei) &&
    BigInt(s.total_eth_to_unlock_delta_wei) === currEth - baseEth &&
    s.total_current_locked_eth_wei === currSnap.total_locked_protocol_share_eth_wei &&
    s.total_current_callable_eth_wei === currSnap.total_callable_protocol_share_eth_wei &&
    s.earliest_cluster_megapool === (earliest ? earliest.megapool : null) &&
    s.earliest_cluster_unlock_utc_timestamp_s ===
      (earliest ? earliest.earliest_unlock_utc_timestamp_s : null) &&
    s.earliest_cluster_unlock_utc === (earliest ? earliest.earliest_unlock_utc : null) &&
    s.earliest_cluster_countdown_s === (earliest ? earliest.seconds_until_unlock : null) &&
    s.earliest_cluster_expected_unlock_eth_wei ===
      (earliest ? earliest.expected_unlock_eth_wei : null) &&
    s.next_recommended_check_seconds === section.next_recommended_check_seconds &&
    s.next_recommended_check_utc === section.next_recommended_check_utc
  );
}

function isValidBurnableCollateralAudit(
  audit,
  currDp,
  expectedSurge,
  surgeThresh,
  expectedResolvedAddr = null,
) {
  if (
    !hasExactKeys(audit, saturnElWatchBurnableAuditKeys) ||
    audit.rocket_storage_address !== saturnRocketStorageAddress ||
    audit.rocket_deposit_pool_key_bytes32 !== saturnRocketDepositPoolKeyBytes32 ||
    typeof audit.resolved_deposit_pool_address !== "string" ||
    !lowerAddrPattern.test(audit.resolved_deposit_pool_address) ||
    audit.resolved_deposit_pool_address === depositProbeZeroAddr ||
    (expectedResolvedAddr !== null &&
      expectedResolvedAddr !== undefined &&
      audit.resolved_deposit_pool_address !== expectedResolvedAddr) ||
    audit.legacy_deposit_pool_address !== saturnLegacyDepositPoolAddress ||
    typeof audit.deposit_pool_upgraded_from_legacy !== "boolean" ||
    audit.reth_token_address !== saturnRethTokenAddress ||
    !isUintStr(audit.deposit_pool_balance_wei) ||
    !isUintStr(audit.deposit_pool_excess_balance_wei) ||
    (audit.deposit_pool_node_balance_wei !== null &&
      !isUintStr(audit.deposit_pool_node_balance_wei)) ||
    !isUintStr(audit.queue_locked_deposit_pool_wei) ||
    !isUintStr(audit.reth_contract_eth_balance_wei) ||
    !isUintStr(audit.reth_total_collateral_wei) ||
    !isUintStr(audit.immediately_burnable_eth_wei) ||
    audit.conservation_verified !== true ||
    (audit.legacy_deposit_pool_excess_balance_wei !== null &&
      !isUintStr(audit.legacy_deposit_pool_excess_balance_wei)) ||
    (audit.legacy_excess_phantom_wei !== null && !isUintStr(audit.legacy_excess_phantom_wei)) ||
    typeof audit.legacy_stale_address_phantom_detected !== "boolean" ||
    typeof audit.deposit_pool_surge_is_queue_locked !== "boolean" ||
    typeof audit.immediate_burnable_surge_detected !== "boolean"
  ) {
    return false;
  }

  const upgraded = audit.resolved_deposit_pool_address !== audit.legacy_deposit_pool_address;
  if (audit.deposit_pool_upgraded_from_legacy !== upgraded) {
    return false;
  }

  const auditDp = BigInt(audit.deposit_pool_balance_wei);
  const auditExcess = BigInt(audit.deposit_pool_excess_balance_wei);
  const auditLocked = BigInt(audit.queue_locked_deposit_pool_wei);
  const auditRethBal = BigInt(audit.reth_contract_eth_balance_wei);
  const auditTotalColl = BigInt(audit.reth_total_collateral_wei);
  const auditImm = BigInt(audit.immediately_burnable_eth_wei);
  if (
    auditDp > saturnAuditUint256Max ||
    auditExcess > saturnAuditUint256Max ||
    auditLocked > saturnAuditUint256Max ||
    auditRethBal > saturnAuditUint256Max ||
    auditTotalColl > saturnAuditUint256Max ||
    auditImm > saturnAuditUint256Max ||
    (audit.deposit_pool_node_balance_wei !== null &&
      BigInt(audit.deposit_pool_node_balance_wei) > saturnAuditUint256Max)
  ) {
    return false;
  }

  if (
    auditDp !== currDp ||
    auditExcess > auditDp ||
    auditLocked !== auditDp - auditExcess ||
    auditTotalColl !== auditRethBal + auditExcess ||
    auditImm !== auditTotalColl
  ) {
    return false;
  }

  if (audit.legacy_deposit_pool_excess_balance_wei === null) {
    if (
      audit.legacy_excess_phantom_wei !== null ||
      audit.legacy_stale_address_phantom_detected !== false
    ) {
      return false;
    }
  } else {
    if (audit.legacy_excess_phantom_wei === null) {
      return false;
    }
    const legacyExcess = BigInt(audit.legacy_deposit_pool_excess_balance_wei);
    const legacyPhantom = BigInt(audit.legacy_excess_phantom_wei);
    if (legacyExcess > saturnAuditUint256Max || legacyPhantom > saturnAuditUint256Max) {
      return false;
    }
    if (!upgraded && legacyExcess !== auditExcess) {
      return false;
    }
    const expectedPhantom = legacyExcess > auditExcess ? legacyExcess - auditExcess : 0n;
    const expectedStalePhantom = upgraded && expectedPhantom > 0n;
    if (
      legacyPhantom !== expectedPhantom ||
      audit.legacy_stale_address_phantom_detected !== expectedStalePhantom
    ) {
      return false;
    }
  }

  return (
    audit.deposit_pool_surge_is_queue_locked ===
      (expectedSurge && auditImm < surgeThresh && auditLocked > 0n) &&
    audit.immediate_burnable_surge_detected === (auditImm >= surgeThresh)
  );
}

function isValidSaturnElBalanceWatch(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (hasUnlockedNestedAuthority(section)) return false;
  if (!section.available) {
    return section.schema == null &&
      section.disclaimer == null &&
      section.report_sha256 == null &&
      section.shadow_only == null &&
      section.observation_only == null &&
      section.rpc_cost_usd_micros == null &&
      section.provenance == null &&
      section.parameters == null &&
      section.baseline_el == null &&
      section.current_el == null &&
      section.prior_el == null &&
      section.cl_context == null &&
      section.el_delta == null &&
      section.el_watch_verdict == null &&
      section.material_activity_detected == null &&
      section.summary == null &&
      section.megapools == null &&
      section.burnable_collateral_audit == null;
  }
  const hasBurnableAudit = Object.hasOwn(section, "burnable_collateral_audit");
  if (
    !(hasBurnableAudit
      ? hasExactKeys(section, saturnElWatchSectionKeysWithAudit)
      : hasExactKeys(section, saturnElWatchSectionKeys)) ||
    section.schema !== "oasis.reth-saturn-el-balance-watch.v1" ||
    typeof section.disclaimer !== "string" ||
    section.disclaimer.trim() === "" ||
    !isSha256(section.report_sha256) ||
    section.shadow_only !== true ||
    section.observation_only !== true ||
    section.rpc_cost_usd_micros !== 0 ||
    typeof section.el_watch_verdict !== "string" ||
    !saturnElWatchVerdicts.has(section.el_watch_verdict) ||
    typeof section.material_activity_detected !== "boolean" ||
    section.material_activity_detected !== (section.el_watch_verdict !== "quiet_locked")
  ) {
    return false;
  }

  const prov = section.provenance;
  const params = section.parameters;
  const baseEl = section.baseline_el;
  const currEl = section.current_el;
  const priorEl = section.prior_el;
  const clCtx = section.cl_context;
  const elDelta = section.el_delta;
  const megapools = section.megapools;
  const s = section.summary;

  const isOptSha256 = v => v === null || isSha256(v);
  const isPosUintStr = v => typeof v === "string" && posUintStrPattern.test(v);

  if (
    !hasExactKeys(prov, saturnElWatchProvenanceKeys) ||
    prov.chain_id !== 1 ||
    prov.rpc_cost_usd_micros !== 0 ||
    typeof prov.capture_mode !== "string" ||
    !saturnElWatchCaptureModes.has(prov.capture_mode) ||
    !isNonNegSafeInt(prov.el_requests_used) ||
    prov.multicall3_address !== "0xca11bde05977b3631167028862be2a173976ca11" ||
    (hasBurnableAudit
      ? typeof prov.deposit_pool_address !== "string" ||
        !lowerAddrPattern.test(prov.deposit_pool_address) ||
        prov.deposit_pool_address === "0x0000000000000000000000000000000000000000"
      : prov.deposit_pool_address !== "0xdd3f50f8a6cafbe9b31a427582963f465e745af8") ||
    prov.reth_token_address !== "0xae78736cd615f374d3085123a210448e74fc6393" ||
    prov.baseline_exit_unlocks_schema !== "oasis.reth-saturn-exit-unlock-probe.v1" ||
    !isSha256(prov.baseline_exit_unlocks_sha256) ||
    !isOptSha256(prov.baseline_exit_unlocks_file_sha256) ||
    !isOptSha256(prov.current_el_snapshot_file_sha256) ||
    !isOptSha256(prov.cl_source_file_sha256) ||
    !isOptSha256(prov.prior_el_watch_file_sha256) ||
    !isNonNegSafeInt(prov.evidence_count) ||
    prov.evidence_count !== prov.el_requests_used ||
    !isSha256(prov.evidence_digest_sha256) ||
    !isSha256(prov.watch_binding_sha256) ||
    !Array.isArray(prov.rpc_evidence) ||
    prov.rpc_evidence.length !== prov.evidence_count
  ) {
    return false;
  }
  if (prov.capture_mode === "offline_snapshot") {
    if (prov.el_requests_used !== 0 || prov.rpc_url_redacted !== null) return false;
  } else {
    const minLiveElRequests = hasBurnableAudit ? 3 : 2;
    if (
      prov.el_requests_used < minLiveElRequests ||
      prov.el_requests_used > 6 ||
      typeof prov.rpc_url_redacted !== "string" ||
      !prov.rpc_url_redacted.startsWith("https://")
    ) {
      return false;
    }
  }
  for (let i = 0; i < prov.rpc_evidence.length; i += 1) {
    const ev = prov.rpc_evidence[i];
    if (
      !hasExactKeys(ev, saturnElWatchRpcEvidenceKeys) ||
      ev.id !== i + 1 ||
      typeof ev.stage !== "string" ||
      ev.stage.trim() === "" ||
      typeof ev.method !== "string" ||
      !saturnElWatchAllowedMethods.has(ev.method) ||
      !isNonNegSafeInt(ev.status_code) ||
      !isSha256(ev.request_sha256) ||
      !isSha256(ev.response_sha256)
    ) {
      return false;
    }
  }

  if (
    !hasExactKeys(params, saturnElWatchParametersKeys) ||
    !isPosUintStr(params.credit_alert_threshold_wei) ||
    !isPosUintStr(params.deposit_pool_surge_threshold_wei) ||
    !isPosUintStr(params.early_unlock_trigger_threshold_wei) ||
    !isNonNegSafeInt(params.cl_approaching_window_s) ||
    params.max_live_el_requests !== 6
  ) {
    return false;
  }
  const creditThresh = BigInt(params.credit_alert_threshold_wei);
  const surgeThresh = BigInt(params.deposit_pool_surge_threshold_wei);
  const triggerThresh = BigInt(params.early_unlock_trigger_threshold_wei);
  if (creditThresh > triggerThresh) return false;

  if (
    !hasExactKeys(baseEl, saturnElWatchBaselineElKeys) ||
    !hasExactKeys(currEl, saturnElWatchCurrentElKeys) ||
    !hasExactKeys(elDelta, saturnElWatchElDeltaKeys) ||
    !isNonNegSafeInt(baseEl.block_number) ||
    typeof baseEl.block_hash !== "string" ||
    !lowerHash32Pattern.test(baseEl.block_hash) ||
    !isPosSafeInt(baseEl.block_timestamp) ||
    baseEl.block_utc !== formatUtcTimestampFromSec(baseEl.block_timestamp) ||
    !isUintStr(baseEl.base_fee_wei) ||
    !isPosSafeInt(currEl.block_number) ||
    typeof currEl.block_hash !== "string" ||
    !lowerHash32Pattern.test(currEl.block_hash) ||
    (currEl.parent_hash !== null &&
      (typeof currEl.parent_hash !== "string" || !lowerHash32Pattern.test(currEl.parent_hash))) ||
    (prov.capture_mode === "live_el_probe" && currEl.parent_hash === null) ||
    !isPosSafeInt(currEl.block_timestamp) ||
    currEl.block_utc !== formatUtcTimestampFromSec(currEl.block_timestamp) ||
    !isUintStr(currEl.base_fee_wei) ||
    !isUintStr(currEl.deposit_pool_balance_wei) ||
    !isPosUintStr(currEl.reth_exchange_rate_wad) ||
    currEl.block_number < baseEl.block_number ||
    currEl.block_timestamp < baseEl.block_timestamp
  ) {
    return false;
  }

  let baseDp = null;
  if (baseEl.deposit_pool_balance_wei === null) {
    if (baseEl.deposit_pool_excess_wei !== null) return false;
  } else {
    if (!isUintStr(baseEl.deposit_pool_balance_wei)) return false;
    baseDp = BigInt(baseEl.deposit_pool_balance_wei);
    if (
      baseEl.deposit_pool_excess_wei !== null &&
      (!isUintStr(baseEl.deposit_pool_excess_wei) ||
        BigInt(baseEl.deposit_pool_excess_wei) > baseDp)
    ) {
      return false;
    }
  }
  let baseRate = null;
  if (baseEl.reth_exchange_rate_wad !== null) {
    if (!isPosUintStr(baseEl.reth_exchange_rate_wad)) return false;
    baseRate = BigInt(baseEl.reth_exchange_rate_wad);
  }
  const currDp = BigInt(currEl.deposit_pool_balance_wei);
  const currRate = BigInt(currEl.reth_exchange_rate_wad);
  if (
    currEl.deposit_pool_excess_wei !== null &&
    (!isUintStr(currEl.deposit_pool_excess_wei) || BigInt(currEl.deposit_pool_excess_wei) > currDp)
  ) {
    return false;
  }
  if (currEl.block_number === baseEl.block_number) {
    if (
      currEl.block_hash !== baseEl.block_hash ||
      currEl.block_timestamp !== baseEl.block_timestamp ||
      BigInt(currEl.base_fee_wei) !== BigInt(baseEl.base_fee_wei) ||
      (baseDp !== null && baseDp !== currDp) ||
      (baseRate !== null && baseRate !== currRate)
    ) {
      return false;
    }
  }

  const dpDelta = baseDp === null ? null : currDp - baseDp;
  const rateDelta = baseRate === null ? null : currRate - baseRate;
  if (
    elDelta.block_delta !== currEl.block_number - baseEl.block_number ||
    elDelta.elapsed_block_timestamp_s !== currEl.block_timestamp - baseEl.block_timestamp ||
    !isSignedIntStr(elDelta.base_fee_delta_wei) ||
    BigInt(elDelta.base_fee_delta_wei) !==
      BigInt(currEl.base_fee_wei) - BigInt(baseEl.base_fee_wei) ||
    (dpDelta === null
      ? elDelta.deposit_pool_delta_wei !== null
      : !isSignedIntStr(elDelta.deposit_pool_delta_wei) ||
        BigInt(elDelta.deposit_pool_delta_wei) !== dpDelta) ||
    (rateDelta === null
      ? elDelta.reth_exchange_rate_delta_wad !== null
      : !isSignedIntStr(elDelta.reth_exchange_rate_delta_wad) ||
        BigInt(elDelta.reth_exchange_rate_delta_wad) !== rateDelta)
  ) {
    return false;
  }

  let priorDpDelta = null;
  if (priorEl === null) {
    if (
      prov.prior_el_watch_schema !== null ||
      prov.prior_el_watch_sha256 !== null ||
      prov.prior_el_watch_file_sha256 !== null ||
      elDelta.prior_block_delta !== null ||
      elDelta.prior_elapsed_block_timestamp_s !== null ||
      elDelta.prior_deposit_pool_delta_wei !== null ||
      elDelta.prior_reth_exchange_rate_delta_wad !== null
    ) {
      return false;
    }
  } else {
    if (
      !hasExactKeys(priorEl, saturnElWatchPriorElKeys) ||
      prov.prior_el_watch_schema !== "oasis.reth-saturn-el-balance-watch.v1" ||
      prov.prior_el_watch_sha256 !== priorEl.report_sha256 ||
      !isSha256(priorEl.report_sha256) ||
      !isPosSafeInt(priorEl.block_number) ||
      typeof priorEl.block_hash !== "string" ||
      !lowerHash32Pattern.test(priorEl.block_hash) ||
      !isPosSafeInt(priorEl.block_timestamp) ||
      priorEl.block_utc !== formatUtcTimestampFromSec(priorEl.block_timestamp) ||
      !isUintStr(priorEl.base_fee_wei) ||
      !isUintStr(priorEl.deposit_pool_balance_wei) ||
      !isPosUintStr(priorEl.reth_exchange_rate_wad) ||
      typeof priorEl.el_watch_verdict !== "string" ||
      !saturnElWatchVerdicts.has(priorEl.el_watch_verdict) ||
      priorEl.block_number < baseEl.block_number ||
      priorEl.block_number > currEl.block_number ||
      priorEl.block_timestamp < baseEl.block_timestamp ||
      priorEl.block_timestamp > currEl.block_timestamp
    ) {
      return false;
    }
    const pDp = BigInt(priorEl.deposit_pool_balance_wei);
    const pRate = BigInt(priorEl.reth_exchange_rate_wad);
    priorDpDelta = currDp - pDp;
    if (
      elDelta.prior_block_delta !== currEl.block_number - priorEl.block_number ||
      elDelta.prior_elapsed_block_timestamp_s !==
        currEl.block_timestamp - priorEl.block_timestamp ||
      !isSignedIntStr(elDelta.prior_deposit_pool_delta_wei) ||
      BigInt(elDelta.prior_deposit_pool_delta_wei) !== priorDpDelta ||
      !isSignedIntStr(elDelta.prior_reth_exchange_rate_delta_wad) ||
      BigInt(elDelta.prior_reth_exchange_rate_delta_wad) !== currRate - pRate
    ) {
      return false;
    }
  }

  if (clCtx === null) {
    if (
      prov.cl_source_schema !== null ||
      prov.cl_source_sha256 !== null ||
      prov.cl_source_file_sha256 !== null ||
      prov.cl_strictly_linked_to_baseline !== null
    ) {
      return false;
    }
  } else {
    const isCal = clCtx.source_schema === "oasis.reth-saturn-unlock-calendar.v1";
    const isWatch = clCtx.source_schema === "oasis.reth-saturn-unlock-watcher.v1";
    if (
      !hasExactKeys(clCtx, saturnElWatchClContextKeys) ||
      (!isCal && !isWatch) ||
      !isSha256(clCtx.report_sha256) ||
      !isNonNegSafeInt(clCtx.beacon_head_slot) ||
      !isNonNegSafeInt(clCtx.beacon_head_epoch) ||
      clCtx.beacon_head_epoch !== Math.floor(clCtx.beacon_head_slot / 32) ||
      !isPosSafeInt(clCtx.beacon_head_timestamp_s) ||
      clCtx.beacon_head_utc !== formatUtcTimestampFromSec(clCtx.beacon_head_timestamp_s) ||
      !saturnCalAlertSet.has(clCtx.global_alert_level) ||
      typeof clCtx.strictly_linked_to_baseline !== "boolean" ||
      (isCal
        ? clCtx.watcher_status_verdict !== null
        : typeof clCtx.watcher_status_verdict !== "string" ||
          !saturnWatcherVerdicts.has(clCtx.watcher_status_verdict)) ||
      prov.cl_source_schema !== clCtx.source_schema ||
      prov.cl_source_sha256 !== clCtx.report_sha256 ||
      prov.cl_strictly_linked_to_baseline !== clCtx.strictly_linked_to_baseline
    ) {
      return false;
    }
  }

  if (!Array.isArray(megapools) || megapools.length > saturnExitUnlocksMaxWatched) return false;
  const seenAddrs = new Set();
  let prevSortKey = null;
  let totalBase = 0n;
  let totalCurr = 0n;
  let totalPriorDelta = priorEl === null ? null : 0n;
  let creditedCnt = 0;
  let distributedCnt = 0;
  let triggerCnt = 0;
  let preWindowCnt = 0;
  let clApproaching = false;
  let earliestCl = null;

  for (const row of megapools) {
    if (
      !hasExactKeys(row, saturnElWatchMegapoolRowKeys) ||
      typeof row.megapool !== "string" ||
      !lowerAddrPattern.test(row.megapool) ||
      seenAddrs.has(row.megapool) ||
      (row.node_address !== null &&
        (typeof row.node_address !== "string" || !lowerAddrPattern.test(row.node_address))) ||
      !saturnExitUnlocksStatuses.has(row.baseline_watch_status) ||
      !isNonNegSafeInt(row.baseline_exiting_validator_count) ||
      !isUintStr(row.baseline_eth_balance_wei) ||
      !isUintStr(row.current_eth_balance_wei) ||
      !isSignedIntStr(row.balance_delta_wei) ||
      typeof row.early_credit_detected !== "boolean" ||
      typeof row.early_distribution_detected !== "boolean" ||
      typeof row.early_unlock_credit_trigger !== "boolean" ||
      typeof row.early_pre_window_activity !== "boolean"
    ) {
      return false;
    }
    seenAddrs.add(row.megapool);
    const bBal = BigInt(row.baseline_eth_balance_wei);
    const cBal = BigInt(row.current_eth_balance_wei);
    const dBal = BigInt(row.balance_delta_wei);
    if (dBal !== cBal - bBal) return false;
    if (currEl.block_number === baseEl.block_number && cBal !== bBal) return false;

    if (priorEl === null) {
      if (row.prior_eth_balance_wei !== null || row.prior_balance_delta_wei !== null) return false;
    } else {
      if (!isUintStr(row.prior_eth_balance_wei) || !isSignedIntStr(row.prior_balance_delta_wei)) {
        return false;
      }
      const pBal = BigInt(row.prior_eth_balance_wei);
      const pDelta = BigInt(row.prior_balance_delta_wei);
      if (pDelta !== cBal - pBal) return false;
      if (currEl.block_number === priorEl.block_number && cBal !== pBal) return false;
      totalPriorDelta += pDelta;
    }

    const expCredit = dBal >= creditThresh;
    const expDist = dBal <= -creditThresh;
    const expTrig = dBal >= triggerThresh;
    if (
      row.early_credit_detected !== expCredit ||
      row.early_distribution_detected !== expDist ||
      row.early_unlock_credit_trigger !== expTrig
    ) {
      return false;
    }

    if (clCtx === null && row.cl_lifecycle_state !== null) return false;
    if (row.cl_lifecycle_state === null) {
      if (
        row.cl_earliest_unlock_utc_timestamp_s !== null ||
        row.cl_earliest_unlock_utc !== null ||
        row.cl_seconds_until_unlock !== null ||
        row.cl_expected_unlock_eth_wei !== null ||
        row.cl_alert_level !== null
      ) {
        return false;
      }
    } else {
      if (
        !saturnCalLifecycleSet.has(row.cl_lifecycle_state) ||
        !saturnCalAlertSet.has(row.cl_alert_level) ||
        !isUintStr(row.cl_expected_unlock_eth_wei) ||
        (row.cl_seconds_until_unlock !== null && !isNonNegSafeInt(row.cl_seconds_until_unlock))
      ) {
        return false;
      }
      if (row.cl_earliest_unlock_utc_timestamp_s === null) {
        if (row.cl_earliest_unlock_utc !== null) return false;
      } else if (
        !isPosSafeInt(row.cl_earliest_unlock_utc_timestamp_s) ||
        row.cl_earliest_unlock_utc !==
          formatUtcTimestampFromSec(row.cl_earliest_unlock_utc_timestamp_s)
      ) {
        return false;
      }
    }

    const expPre =
      (expCredit || expDist) &&
      row.cl_seconds_until_unlock !== null &&
      row.cl_seconds_until_unlock > 0;
    if (row.early_pre_window_activity !== expPre) return false;

    const sortBucket = row.cl_earliest_unlock_utc_timestamp_s === null ? 1 : 0;
    const sortTs =
      row.cl_earliest_unlock_utc_timestamp_s === null ? null : row.cl_earliest_unlock_utc_timestamp_s;
    if (prevSortKey !== null) {
      const [pb, pts, paddr] = prevSortKey;
      const cmp =
        sortBucket !== pb
          ? sortBucket - pb
          : sortTs !== pts
            ? (sortTs ?? 0) - (pts ?? 0)
            : row.megapool < paddr
              ? -1
              : row.megapool > paddr
                ? 1
                : 0;
      if (cmp <= 0) return false;
    }
    prevSortKey = [sortBucket, sortTs, row.megapool];

    totalBase += bBal;
    totalCurr += cBal;
    if (expCredit) creditedCnt += 1;
    if (expDist) distributedCnt += 1;
    if (expTrig) triggerCnt += 1;
    if (expPre) preWindowCnt += 1;
    if (
      saturnElWatchClApproachingStates.has(row.cl_lifecycle_state) ||
      (row.cl_seconds_until_unlock !== null &&
        row.cl_seconds_until_unlock <= params.cl_approaching_window_s)
    ) {
      clApproaching = true;
    }
    if (earliestCl === null && row.cl_earliest_unlock_utc_timestamp_s !== null) {
      earliestCl = row;
    }
  }

  const expectedSurge =
    currDp >= surgeThresh || (dpDelta !== null && dpDelta >= surgeThresh);
  let expectedVerdict = "quiet_locked";
  if (triggerCnt > 0 || (clApproaching && currDp >= triggerThresh)) {
    expectedVerdict = "early_unlock_shadow_trigger";
  } else if (distributedCnt > 0) {
    expectedVerdict = "megapool_balance_distributed";
  } else if (creditedCnt > 0) {
    expectedVerdict = "megapool_balance_credited";
  } else if (expectedSurge) {
    expectedVerdict = "deposit_pool_surge_observed";
  }
  const expectedMaterial = expectedVerdict !== "quiet_locked";
  const totalDelta = totalCurr - totalBase;

  if (hasBurnableAudit) {
    const audit = section.burnable_collateral_audit;
    if (
      !isValidBurnableCollateralAudit(
        audit,
        currDp,
        expectedSurge,
        surgeThresh,
        prov.deposit_pool_address,
      ) ||
      currEl.deposit_pool_excess_wei !== audit.deposit_pool_excess_balance_wei
    ) {
      return false;
    }
  }

  if (
    section.el_watch_verdict !== expectedVerdict ||
    section.material_activity_detected !== expectedMaterial ||
    !hasExactKeys(s, saturnElWatchSummaryKeys)
  ) {
    return false;
  }
  return (
    s.el_watch_verdict === expectedVerdict &&
    s.material_activity_detected === expectedMaterial &&
    s.tracked_megapool_count === megapools.length &&
    isUintStr(s.total_baseline_megapool_balance_wei) &&
    BigInt(s.total_baseline_megapool_balance_wei) === totalBase &&
    isUintStr(s.total_current_megapool_balance_wei) &&
    BigInt(s.total_current_megapool_balance_wei) === totalCurr &&
    isSignedIntStr(s.total_megapool_balance_delta_wei) &&
    BigInt(s.total_megapool_balance_delta_wei) === totalDelta &&
    (totalPriorDelta === null
      ? s.total_prior_megapool_balance_delta_wei === null
      : isSignedIntStr(s.total_prior_megapool_balance_delta_wei) &&
        BigInt(s.total_prior_megapool_balance_delta_wei) === totalPriorDelta) &&
    s.credited_megapool_count === creditedCnt &&
    s.distributed_megapool_count === distributedCnt &&
    s.early_unlock_credit_trigger_count === triggerCnt &&
    s.early_pre_window_activity_count === preWindowCnt &&
    isUintStr(s.deposit_pool_balance_wei) &&
    BigInt(s.deposit_pool_balance_wei) === currDp &&
    (dpDelta === null
      ? s.deposit_pool_delta_wei === null
      : isSignedIntStr(s.deposit_pool_delta_wei) &&
        BigInt(s.deposit_pool_delta_wei) === dpDelta) &&
    (priorDpDelta === null
      ? s.prior_deposit_pool_delta_wei === null
      : isSignedIntStr(s.prior_deposit_pool_delta_wei) &&
        BigInt(s.prior_deposit_pool_delta_wei) === priorDpDelta) &&
    s.deposit_pool_surge_detected === expectedSurge &&
    isPosUintStr(s.reth_exchange_rate_wad) &&
    BigInt(s.reth_exchange_rate_wad) === currRate &&
    (rateDelta === null
      ? s.reth_exchange_rate_delta_wad === null
      : isSignedIntStr(s.reth_exchange_rate_delta_wad) &&
        BigInt(s.reth_exchange_rate_delta_wad) === rateDelta) &&
    s.cl_joined === (clCtx !== null) &&
    s.cl_window_approaching_or_crossed === clApproaching &&
    s.earliest_cl_megapool === (earliestCl ? earliestCl.megapool : null) &&
    s.earliest_cl_unlock_utc_timestamp_s ===
      (earliestCl ? earliestCl.cl_earliest_unlock_utc_timestamp_s : null) &&
    s.earliest_cl_unlock_utc === (earliestCl ? earliestCl.cl_earliest_unlock_utc : null) &&
    s.earliest_cl_seconds_until_unlock ===
      (earliestCl ? earliestCl.cl_seconds_until_unlock : null)
  );
}

function isValidSaturnJointWatch(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (hasUnlockedNestedAuthority(section)) return false;
  if (!section.available) {
    return section.schema == null &&
      section.disclaimer == null &&
      section.report_sha256 == null &&
      section.shadow_only == null &&
      section.observation_only == null &&
      section.rpc_cost_usd_micros == null &&
      section.sequence_index == null &&
      section.provenance == null &&
      section.parameters == null &&
      section.cl_snapshot == null &&
      section.el_snapshot == null &&
      section.series_origin == null &&
      section.prior_joint == null &&
      section.rolling_deltas == null &&
      section.rolling_history == null &&
      section.joint_verdict == null &&
      section.material_activity_detected == null &&
      section.summary == null &&
      section.megapools == null &&
      section.burnable_collateral_audit == null;
  }
  const hasBurnableAudit = Object.hasOwn(section, "burnable_collateral_audit");
  if (
    !(hasBurnableAudit
      ? hasExactKeys(section, saturnJointWatchSectionKeysWithAudit)
      : hasExactKeys(section, saturnJointWatchSectionKeys)) ||
    section.schema !== "oasis.reth-saturn-joint-watch.v1" ||
    typeof section.disclaimer !== "string" ||
    section.disclaimer.trim() === "" ||
    !isSha256(section.report_sha256) ||
    section.shadow_only !== true ||
    section.observation_only !== true ||
    section.rpc_cost_usd_micros !== 0 ||
    !isPosSafeInt(section.sequence_index) ||
    typeof section.joint_verdict !== "string" ||
    !saturnJointWatchVerdicts.has(section.joint_verdict) ||
    typeof section.material_activity_detected !== "boolean" ||
    section.material_activity_detected !== (section.joint_verdict !== "quiet_countdown")
  ) {
    return false;
  }

  const seq = section.sequence_index;
  const prov = section.provenance;
  const params = section.parameters;
  const clSnap = section.cl_snapshot;
  const elSnap = section.el_snapshot;
  const origin = section.series_origin;
  const priorJoint = section.prior_joint;
  const deltas = section.rolling_deltas;
  const history = section.rolling_history;
  const megapools = section.megapools;
  const s = section.summary;

  const zeroHash32 = "0x" + "0".repeat(64);
  const isOptSha256 = v => v === null || isSha256(v);
  const isLowerAddr = v =>
    typeof v === "string" && lowerAddrPattern.test(v) && v !== depositProbeZeroAddr;
  const isLowerHash32 = v =>
    typeof v === "string" && lowerHash32Pattern.test(v) && v !== zeroHash32;
  const isPosUintStr = v => typeof v === "string" && posUintStrPattern.test(v);
  const isRedactedHttpsUrl = v => {
    if (typeof v !== "string" || !v.startsWith("https://") || /[\s?#@\x00-\x1f]/.test(v)) {
      return false;
    }
    try {
      const u = new URL(v);
      return u.protocol === "https:" && Boolean(u.hostname);
    } catch {
      return false;
    }
  };
  const isStrictlyDescNonNegInts = arr => {
    if (!Array.isArray(arr)) return false;
    let prev = null;
    for (const item of arr) {
      if (!isNonNegSafeInt(item)) return false;
      if (prev !== null && item >= prev) return false;
      prev = item;
    }
    return true;
  };

  if (
    !hasExactKeys(prov, saturnJointWatchProvenanceKeys) ||
    prov.chain_id !== 1 ||
    prov.rpc_cost_usd_micros !== 0 ||
    typeof prov.capture_mode !== "string" ||
    !saturnJointWatchCaptureModes.has(prov.capture_mode) ||
    !isNonNegSafeInt(prov.beacon_requests_used) ||
    !isNonNegSafeInt(prov.el_requests_used) ||
    !isNonNegSafeInt(prov.total_requests_used) ||
    prov.total_requests_used !== prov.beacon_requests_used + prov.el_requests_used ||
    typeof prov.cl_capture_mode !== "string" ||
    !saturnWatcherCaptureModes.has(prov.cl_capture_mode) ||
    typeof prov.el_capture_mode !== "string" ||
    !saturnElWatchCaptureModes.has(prov.el_capture_mode) ||
    prov.baseline_exit_unlocks_schema !== "oasis.reth-saturn-exit-unlock-probe.v1" ||
    !isSha256(prov.baseline_exit_unlocks_sha256) ||
    prov.cl_watcher_schema !== "oasis.reth-saturn-unlock-watcher.v1" ||
    !isSha256(prov.cl_watcher_sha256) ||
    !isOptSha256(prov.cl_watcher_file_sha256) ||
    prov.el_watch_schema !== "oasis.reth-saturn-el-balance-watch.v1" ||
    !isSha256(prov.el_watch_sha256) ||
    !isOptSha256(prov.el_watch_file_sha256) ||
    !isSha256(prov.joint_binding_sha256)
  ) {
    return false;
  }
  if (prov.capture_mode === "live_joint_refresh") {
    const minLiveElRequests = hasBurnableAudit ? 3 : 2;
    if (
      prov.cl_capture_mode !== "live_beacon_refresh" ||
      prov.el_capture_mode !== "live_el_probe" ||
      prov.beacon_requests_used < 1 ||
      prov.beacon_requests_used > 6 ||
      prov.el_requests_used < minLiveElRequests ||
      prov.el_requests_used > 6 ||
      !isRedactedHttpsUrl(prov.beacon_url_redacted) ||
      !isRedactedHttpsUrl(prov.el_rpc_url_redacted)
    ) {
      return false;
    }
  } else {
    if (
      prov.beacon_requests_used !== 0 ||
      prov.el_requests_used !== 0 ||
      prov.total_requests_used !== 0 ||
      (prov.beacon_url_redacted !== null && !isRedactedHttpsUrl(prov.beacon_url_redacted)) ||
      (prov.el_rpc_url_redacted !== null && !isRedactedHttpsUrl(prov.el_rpc_url_redacted))
    ) {
      return false;
    }
  }
  if (seq === 1) {
    if (
      prov.prior_joint_watch_schema !== null ||
      prov.prior_joint_watch_sha256 !== null ||
      prov.prior_joint_watch_file_sha256 !== null
    ) {
      return false;
    }
  } else if (
    prov.prior_joint_watch_schema !== "oasis.reth-saturn-joint-watch.v1" ||
    !isSha256(prov.prior_joint_watch_sha256) ||
    !isOptSha256(prov.prior_joint_watch_file_sha256)
  ) {
    return false;
  }

  if (
    !hasExactKeys(params, saturnJointWatchParametersKeys) ||
    !isPosSafeInt(params.max_history_ticks) ||
    params.max_history_ticks > 256 ||
    params.max_live_beacon_requests !== 6 ||
    params.max_live_el_requests !== 6 ||
    params.max_live_joint_total_requests !== 12 ||
    !isStrictlyDescNonNegInts(params.cl_horizon_alert_thresholds_s) ||
    !isPosUintStr(params.el_credit_alert_threshold_wei) ||
    !isPosUintStr(params.el_deposit_pool_surge_threshold_wei) ||
    !isPosUintStr(params.el_early_unlock_trigger_threshold_wei) ||
    !isNonNegSafeInt(params.el_cl_approaching_window_s)
  ) {
    return false;
  }
  const creditThresh = BigInt(params.el_credit_alert_threshold_wei);
  const surgeThresh = BigInt(params.el_deposit_pool_surge_threshold_wei);
  const triggerThresh = BigInt(params.el_early_unlock_trigger_threshold_wei);
  if (creditThresh > triggerThresh) return false;

  if (
    !hasExactKeys(clSnap, saturnJointWatchClSnapshotKeys) ||
    clSnap.report_sha256 !== prov.cl_watcher_sha256 ||
    clSnap.baseline_exit_unlocks_sha256 !== prov.baseline_exit_unlocks_sha256 ||
    !isSha256(clSnap.baseline_calendar_sha256) ||
    !isSha256(clSnap.current_calendar_sha256) ||
    !isSha256(clSnap.current_exit_unlocks_sha256) ||
    !isNonNegSafeInt(clSnap.head_slot) ||
    !isNonNegSafeInt(clSnap.head_epoch) ||
    clSnap.head_epoch !== Math.floor(clSnap.head_slot / 32) ||
    !isLowerHash32(clSnap.head_root) ||
    !isPosSafeInt(clSnap.head_timestamp_s) ||
    clSnap.head_utc !== formatUtcTimestampFromSec(clSnap.head_timestamp_s) ||
    !isNonNegSafeInt(clSnap.head_slot_delta_vs_baseline) ||
    !isNonNegSafeInt(clSnap.elapsed_wall_seconds_vs_baseline) ||
    !Number.isSafeInteger(clSnap.slot_clock_drift_s) ||
    !saturnCalAlertSet.has(clSnap.global_alert_level) ||
    !saturnWatcherVerdicts.has(clSnap.watcher_status_verdict) ||
    !isNonNegSafeInt(clSnap.horizon_crossing_count) ||
    !isNonNegSafeInt(clSnap.validator_transition_count) ||
    !isNonNegSafeInt(clSnap.newly_slashed_validator_count) ||
    !isNonNegSafeInt(clSnap.imminent_unlock_cluster_count) ||
    !isNonNegSafeInt(clSnap.source_beacon_requests_used) ||
    !isPosSafeInt(clSnap.next_recommended_check_seconds) ||
    !isPosSafeInt(clSnap.next_recommended_check_timestamp_s) ||
    clSnap.next_recommended_check_timestamp_s !==
      clSnap.head_timestamp_s + clSnap.next_recommended_check_seconds ||
    clSnap.next_recommended_check_utc !==
      formatUtcTimestampFromSec(clSnap.next_recommended_check_timestamp_s) ||
    (prov.capture_mode === "live_joint_refresh" &&
      clSnap.source_beacon_requests_used !== prov.beacon_requests_used)
  ) {
    return false;
  }

  if (
    !hasExactKeys(elSnap, saturnJointWatchElSnapshotKeys) ||
    elSnap.report_sha256 !== prov.el_watch_sha256 ||
    !isPosSafeInt(elSnap.baseline_block_number) ||
    !isLowerHash32(elSnap.baseline_block_hash) ||
    !isPosSafeInt(elSnap.block_number) ||
    !isLowerHash32(elSnap.block_hash) ||
    !isPosSafeInt(elSnap.block_timestamp) ||
    elSnap.block_utc !== formatUtcTimestampFromSec(elSnap.block_timestamp) ||
    elSnap.block_number < elSnap.baseline_block_number ||
    !isNonNegSafeInt(elSnap.block_delta_vs_baseline) ||
    elSnap.block_delta_vs_baseline !== elSnap.block_number - elSnap.baseline_block_number ||
    !isNonNegSafeInt(elSnap.elapsed_block_timestamp_s_vs_baseline) ||
    (elSnap.block_number === elSnap.baseline_block_number &&
      elSnap.block_hash !== elSnap.baseline_block_hash) ||
    (prov.el_capture_mode === "live_el_probe"
      ? !isLowerHash32(elSnap.parent_hash)
      : elSnap.parent_hash !== null && !isLowerHash32(elSnap.parent_hash)) ||
    !isUintStr(elSnap.base_fee_wei) ||
    !isUintStr(elSnap.deposit_pool_balance_wei) ||
    (elSnap.deposit_pool_delta_vs_baseline_wei !== null &&
      !isSignedIntStr(elSnap.deposit_pool_delta_vs_baseline_wei)) ||
    typeof elSnap.deposit_pool_surge_detected !== "boolean" ||
    !isPosUintStr(elSnap.reth_exchange_rate_wad) ||
    (elSnap.reth_exchange_rate_delta_vs_baseline_wad !== null &&
      !isSignedIntStr(elSnap.reth_exchange_rate_delta_vs_baseline_wad)) ||
    !saturnElWatchVerdicts.has(elSnap.el_watch_verdict) ||
    typeof elSnap.cl_window_approaching_or_crossed !== "boolean" ||
    !isNonNegSafeInt(elSnap.credited_megapool_count) ||
    !isNonNegSafeInt(elSnap.distributed_megapool_count) ||
    !isNonNegSafeInt(elSnap.early_unlock_credit_trigger_count) ||
    !isNonNegSafeInt(elSnap.early_pre_window_activity_count) ||
    !isNonNegSafeInt(elSnap.source_el_requests_used) ||
    (prov.capture_mode === "live_joint_refresh" &&
      elSnap.source_el_requests_used !== prov.el_requests_used)
  ) {
    return false;
  }

  const hasPrior = seq > 1;
  if (
    !Array.isArray(megapools) ||
    megapools.length === 0 ||
    megapools.length > saturnExitUnlocksMaxWatched
  ) {
    return false;
  }
  const seenAddrs = new Set();
  let prevSortKey = null;
  let totalBaseMp = 0n;
  let totalCurrMp = 0n;
  let totalPriorMpDelta = hasPrior ? 0n : null;
  let creditedCnt = 0;
  let distributedCnt = 0;
  let triggerCnt = 0;
  let preWindowCnt = 0;
  let clApproaching = false;
  let earliestRow = null;

  for (const row of megapools) {
    if (
      !hasExactKeys(row, saturnJointWatchMegapoolRowKeys) ||
      !isLowerAddr(row.megapool) ||
      seenAddrs.has(row.megapool) ||
      (row.node_address !== null && !isLowerAddr(row.node_address)) ||
      typeof row.cl_diff_status !== "string" ||
      !saturnJointWatchClDiffStatuses.has(row.cl_diff_status) ||
      !saturnCalLifecycleSet.has(row.lifecycle_state) ||
      typeof row.lifecycle_state_changed !== "boolean" ||
      !saturnCalAlertSet.has(row.alert_level) ||
      !isNonNegSafeInt(row.exiting_validator_count) ||
      !isNonNegSafeInt(row.slashed_validator_count) ||
      !isNonNegSafeInt(row.validator_transition_count) ||
      !isUintStr(row.expected_unlock_eth_wei) ||
      !isStrictlyDescNonNegInts(row.crossed_thresholds_s) ||
      !saturnExitUnlocksStatuses.has(row.el_baseline_watch_status)
    ) {
      return false;
    }
    seenAddrs.add(row.megapool);

    const ts = row.earliest_unlock_utc_timestamp_s;
    const utc = row.earliest_unlock_utc;
    const secs = row.seconds_until_unlock;
    if (ts === null) {
      if (utc !== null || secs !== null) return false;
    } else if (
      !isPosSafeInt(ts) ||
      utc !== formatUtcTimestampFromSec(ts) ||
      !isNonNegSafeInt(secs)
    ) {
      return false;
    }
    if (row.countdown_delta_s !== null && !Number.isSafeInteger(row.countdown_delta_s)) {
      return false;
    }

    const sortBucket = ts === null ? 1 : 0;
    const sortTs = ts === null ? Number.MAX_SAFE_INTEGER : ts;
    if (prevSortKey !== null) {
      const cmp =
        sortBucket !== prevSortKey[0]
          ? sortBucket - prevSortKey[0]
          : sortTs !== prevSortKey[1]
            ? sortTs - prevSortKey[1]
            : row.megapool < prevSortKey[2]
              ? -1
              : row.megapool > prevSortKey[2]
                ? 1
                : 0;
      if (cmp < 0) return false;
    }
    prevSortKey = [sortBucket, sortTs, row.megapool];

    if (
      !isUintStr(row.el_baseline_eth_balance_wei) ||
      !isUintStr(row.el_current_eth_balance_wei) ||
      !isSignedIntStr(row.el_balance_delta_vs_baseline_wei)
    ) {
      return false;
    }
    const baseBal = BigInt(row.el_baseline_eth_balance_wei);
    const currBal = BigInt(row.el_current_eth_balance_wei);
    const deltaBase = BigInt(row.el_balance_delta_vs_baseline_wei);
    if (deltaBase !== currBal - baseBal) return false;

    if (hasPrior) {
      if (
        !isUintStr(row.el_prior_tick_eth_balance_wei) ||
        !isSignedIntStr(row.el_balance_delta_vs_prior_tick_wei)
      ) {
        return false;
      }
      const pBal = BigInt(row.el_prior_tick_eth_balance_wei);
      const pDelta = BigInt(row.el_balance_delta_vs_prior_tick_wei);
      if (pDelta !== currBal - pBal) return false;
      totalPriorMpDelta += pDelta;
    } else if (
      row.el_prior_tick_eth_balance_wei !== null ||
      row.el_balance_delta_vs_prior_tick_wei !== null
    ) {
      return false;
    }

    const expCredit = deltaBase >= creditThresh;
    const expDist = deltaBase <= -creditThresh;
    const expTrigger = deltaBase >= triggerThresh;
    const expPreWindow = (expCredit || expDist) && secs !== null && secs > 0;
    if (
      row.el_early_credit_detected !== expCredit ||
      row.el_early_distribution_detected !== expDist ||
      row.el_early_unlock_credit_trigger !== expTrigger ||
      row.early_pre_window_activity !== expPreWindow
    ) {
      return false;
    }

    totalBaseMp += baseBal;
    totalCurrMp += currBal;
    if (expCredit) creditedCnt += 1;
    if (expDist) distributedCnt += 1;
    if (expTrigger) triggerCnt += 1;
    if (expPreWindow) preWindowCnt += 1;
    if (
      saturnElWatchClApproachingStates.has(row.lifecycle_state) ||
      (secs !== null && secs <= params.el_cl_approaching_window_s)
    ) {
      clApproaching = true;
    }
    if (earliestRow === null && ts !== null) {
      earliestRow = row;
    }
  }

  if (
    elSnap.credited_megapool_count !== creditedCnt ||
    elSnap.distributed_megapool_count !== distributedCnt ||
    elSnap.early_unlock_credit_trigger_count !== triggerCnt ||
    elSnap.early_pre_window_activity_count !== preWindowCnt ||
    elSnap.cl_window_approaching_or_crossed !== clApproaching
  ) {
    return false;
  }

  const currDp = BigInt(elSnap.deposit_pool_balance_wei);
  const currRate = BigInt(elSnap.reth_exchange_rate_wad);
  const dpDeltaBase =
    elSnap.deposit_pool_delta_vs_baseline_wei === null
      ? null
      : BigInt(elSnap.deposit_pool_delta_vs_baseline_wei);
  const expectedDpSurge =
    currDp >= surgeThresh || (dpDeltaBase !== null && dpDeltaBase >= surgeThresh);
  let expectedElVerdict = "quiet_locked";
  if (triggerCnt > 0 || (clApproaching && currDp >= triggerThresh)) {
    expectedElVerdict = "early_unlock_shadow_trigger";
  } else if (distributedCnt > 0) {
    expectedElVerdict = "megapool_balance_distributed";
  } else if (creditedCnt > 0) {
    expectedElVerdict = "megapool_balance_credited";
  } else if (expectedDpSurge) {
    expectedElVerdict = "deposit_pool_surge_observed";
  }
  if (
    elSnap.deposit_pool_surge_detected !== expectedDpSurge ||
    elSnap.el_watch_verdict !== expectedElVerdict
  ) {
    return false;
  }

  if (
    hasBurnableAudit &&
    !isValidBurnableCollateralAudit(
      section.burnable_collateral_audit,
      currDp,
      expectedDpSurge,
      surgeThresh,
      null,
    )
  ) {
    return false;
  }

  if (
    !hasExactKeys(origin, saturnJointWatchSeriesOriginKeys) ||
    !hasExactKeys(deltas, saturnJointWatchRollingDeltasKeys) ||
    origin.sequence_index !== 1 ||
    !isNonNegSafeInt(origin.head_slot) ||
    !isNonNegSafeInt(origin.head_epoch) ||
    origin.head_epoch !== Math.floor(origin.head_slot / 32) ||
    !isPosSafeInt(origin.head_timestamp_s) ||
    origin.head_utc !== formatUtcTimestampFromSec(origin.head_timestamp_s) ||
    !isPosSafeInt(origin.el_block_number) ||
    !isLowerHash32(origin.el_block_hash) ||
    !isPosSafeInt(origin.el_block_timestamp) ||
    origin.el_block_utc !== formatUtcTimestampFromSec(origin.el_block_timestamp) ||
    !isUintStr(origin.deposit_pool_balance_wei) ||
    !isUintStr(origin.total_megapool_balance_wei) ||
    !isPosUintStr(origin.reth_exchange_rate_wad) ||
    !isSha256(origin.cl_watcher_sha256) ||
    !isSha256(origin.el_watch_sha256)
  ) {
    return false;
  }

  if (
    clSnap.head_slot < origin.head_slot ||
    clSnap.head_timestamp_s < origin.head_timestamp_s ||
    elSnap.block_number < origin.el_block_number ||
    elSnap.block_timestamp < origin.el_block_timestamp
  ) {
    return false;
  }

  const cumDpDelta = currDp - BigInt(origin.deposit_pool_balance_wei);
  const cumMpDelta = totalCurrMp - BigInt(origin.total_megapool_balance_wei);
  const cumRateDelta = currRate - BigInt(origin.reth_exchange_rate_wad);
  if (
    !isNonNegSafeInt(deltas.cumulative_head_slot_delta) ||
    deltas.cumulative_head_slot_delta !== clSnap.head_slot - origin.head_slot ||
    !isNonNegSafeInt(deltas.cumulative_el_block_delta) ||
    deltas.cumulative_el_block_delta !== elSnap.block_number - origin.el_block_number ||
    !isNonNegSafeInt(deltas.cumulative_elapsed_cl_seconds) ||
    deltas.cumulative_elapsed_cl_seconds !== clSnap.head_timestamp_s - origin.head_timestamp_s ||
    !isNonNegSafeInt(deltas.cumulative_elapsed_el_seconds) ||
    deltas.cumulative_elapsed_el_seconds !== elSnap.block_timestamp - origin.el_block_timestamp ||
    !isSignedIntStr(deltas.cumulative_deposit_pool_delta_wei) ||
    BigInt(deltas.cumulative_deposit_pool_delta_wei) !== cumDpDelta ||
    !isSignedIntStr(deltas.cumulative_megapool_balance_delta_wei) ||
    BigInt(deltas.cumulative_megapool_balance_delta_wei) !== cumMpDelta ||
    !isSignedIntStr(deltas.cumulative_reth_exchange_rate_delta_wad) ||
    BigInt(deltas.cumulative_reth_exchange_rate_delta_wad) !== cumRateDelta
  ) {
    return false;
  }

  if (seq === 1) {
    if (
      priorJoint !== null ||
      origin.head_slot !== clSnap.head_slot ||
      origin.head_timestamp_s !== clSnap.head_timestamp_s ||
      origin.el_block_number !== elSnap.block_number ||
      origin.el_block_hash !== elSnap.block_hash ||
      origin.el_block_timestamp !== elSnap.block_timestamp ||
      origin.deposit_pool_balance_wei !== elSnap.deposit_pool_balance_wei ||
      origin.total_megapool_balance_wei !== totalCurrMp.toString() ||
      origin.reth_exchange_rate_wad !== elSnap.reth_exchange_rate_wad ||
      origin.cl_watcher_sha256 !== prov.cl_watcher_sha256 ||
      origin.el_watch_sha256 !== prov.el_watch_sha256 ||
      deltas.tick_head_slot_delta !== null ||
      deltas.tick_el_block_delta !== null ||
      deltas.tick_elapsed_cl_seconds !== null ||
      deltas.tick_elapsed_el_seconds !== null ||
      deltas.tick_deposit_pool_delta_wei !== null ||
      deltas.tick_megapool_balance_delta_wei !== null ||
      deltas.tick_reth_exchange_rate_delta_wad !== null
    ) {
      return false;
    }
  } else {
    if (
      !hasExactKeys(priorJoint, saturnJointWatchPriorJointKeys) ||
      priorJoint.report_sha256 !== prov.prior_joint_watch_sha256 ||
      !isPosSafeInt(priorJoint.sequence_index) ||
      priorJoint.sequence_index !== seq - 1 ||
      !isNonNegSafeInt(priorJoint.head_slot) ||
      !isNonNegSafeInt(priorJoint.head_epoch) ||
      priorJoint.head_epoch !== Math.floor(priorJoint.head_slot / 32) ||
      !isLowerHash32(priorJoint.head_root) ||
      !isPosSafeInt(priorJoint.head_timestamp_s) ||
      priorJoint.head_utc !== formatUtcTimestampFromSec(priorJoint.head_timestamp_s) ||
      !isPosSafeInt(priorJoint.el_block_number) ||
      !isLowerHash32(priorJoint.el_block_hash) ||
      !isPosSafeInt(priorJoint.el_block_timestamp) ||
      priorJoint.el_block_utc !== formatUtcTimestampFromSec(priorJoint.el_block_timestamp) ||
      !isUintStr(priorJoint.deposit_pool_balance_wei) ||
      !isUintStr(priorJoint.total_megapool_balance_wei) ||
      !isPosUintStr(priorJoint.reth_exchange_rate_wad) ||
      !saturnJointWatchVerdicts.has(priorJoint.joint_verdict) ||
      !isSha256(priorJoint.cl_watcher_sha256) ||
      !isSha256(priorJoint.el_watch_sha256) ||
      clSnap.head_slot < priorJoint.head_slot ||
      clSnap.head_timestamp_s < priorJoint.head_timestamp_s ||
      elSnap.block_number < priorJoint.el_block_number ||
      elSnap.block_timestamp < priorJoint.el_block_timestamp ||
      priorJoint.head_slot < origin.head_slot ||
      priorJoint.el_block_number < origin.el_block_number
    ) {
      return false;
    }
    if (
      clSnap.head_slot === priorJoint.head_slot &&
      (clSnap.head_root !== priorJoint.head_root ||
        clSnap.head_timestamp_s !== priorJoint.head_timestamp_s)
    ) {
      return false;
    }
    if (
      elSnap.block_number === priorJoint.el_block_number &&
      (elSnap.block_hash !== priorJoint.el_block_hash ||
        elSnap.block_timestamp !== priorJoint.el_block_timestamp)
    ) {
      return false;
    }
    if (
      !isNonNegSafeInt(deltas.tick_head_slot_delta) ||
      deltas.tick_head_slot_delta !== clSnap.head_slot - priorJoint.head_slot ||
      !isNonNegSafeInt(deltas.tick_el_block_delta) ||
      deltas.tick_el_block_delta !== elSnap.block_number - priorJoint.el_block_number ||
      !isNonNegSafeInt(deltas.tick_elapsed_cl_seconds) ||
      deltas.tick_elapsed_cl_seconds !== clSnap.head_timestamp_s - priorJoint.head_timestamp_s ||
      !isNonNegSafeInt(deltas.tick_elapsed_el_seconds) ||
      deltas.tick_elapsed_el_seconds !== elSnap.block_timestamp - priorJoint.el_block_timestamp ||
      !isSignedIntStr(deltas.tick_deposit_pool_delta_wei) ||
      BigInt(deltas.tick_deposit_pool_delta_wei) !==
        currDp - BigInt(priorJoint.deposit_pool_balance_wei) ||
      !isSignedIntStr(deltas.tick_megapool_balance_delta_wei) ||
      BigInt(deltas.tick_megapool_balance_delta_wei) !==
        totalCurrMp - BigInt(priorJoint.total_megapool_balance_wei) ||
      BigInt(deltas.tick_megapool_balance_delta_wei) !== totalPriorMpDelta ||
      !isSignedIntStr(deltas.tick_reth_exchange_rate_delta_wad) ||
      BigInt(deltas.tick_reth_exchange_rate_delta_wad) !==
        currRate - BigInt(priorJoint.reth_exchange_rate_wad)
    ) {
      return false;
    }
  }

  let expectedJointVerdict = "quiet_countdown";
  if (
    clSnap.watcher_status_verdict === "unlocked_shadow_trigger" ||
    elSnap.el_watch_verdict === "early_unlock_shadow_trigger"
  ) {
    expectedJointVerdict = "unlocked_shadow_trigger";
  } else if (clSnap.watcher_status_verdict === "imminent_unlock_window") {
    expectedJointVerdict = "imminent_unlock_window";
  } else if (
    elSnap.el_watch_verdict === "megapool_balance_credited" ||
    elSnap.el_watch_verdict === "megapool_balance_distributed" ||
    creditedCnt > 0 ||
    distributedCnt > 0
  ) {
    expectedJointVerdict = "megapool_balance_activity";
  } else if (
    clSnap.watcher_status_verdict === "validator_state_changed" ||
    clSnap.watcher_status_verdict === "queue_composition_changed"
  ) {
    expectedJointVerdict = "validator_state_changed";
  } else if (
    elSnap.deposit_pool_surge_detected ||
    elSnap.el_watch_verdict === "deposit_pool_surge_observed"
  ) {
    expectedJointVerdict = "deposit_pool_surge_observed";
  } else if (
    clSnap.watcher_status_verdict === "horizon_crossed" ||
    clSnap.horizon_crossing_count > 0
  ) {
    expectedJointVerdict = "horizon_crossed";
  }
  const expectedMaterial = expectedJointVerdict !== "quiet_countdown";
  if (
    section.joint_verdict !== expectedJointVerdict ||
    section.material_activity_detected !== expectedMaterial
  ) {
    return false;
  }

  const earliestMp = earliestRow ? earliestRow.megapool : null;
  const earliestTs = earliestRow ? earliestRow.earliest_unlock_utc_timestamp_s : null;
  const earliestUtc = earliestRow ? earliestRow.earliest_unlock_utc : null;
  const earliestCd = earliestRow ? earliestRow.seconds_until_unlock : null;

  const expectedHistLen = Math.min(seq, params.max_history_ticks);
  if (!Array.isArray(history) || history.length !== expectedHistLen) return false;
  const expectedStartSeq = seq - expectedHistLen + 1;
  let prevHistSlot = null;
  let prevHistBlk = null;
  for (let i = 0; i < history.length; i += 1) {
    const entry = history[i];
    if (
      !hasExactKeys(entry, saturnJointWatchHistoryTickKeys) ||
      !isPosSafeInt(entry.sequence_index) ||
      entry.sequence_index !== expectedStartSeq + i ||
      !isNonNegSafeInt(entry.head_slot) ||
      typeof entry.head_utc !== "string" ||
      entry.head_utc.length !== 20 ||
      !entry.head_utc.endsWith("Z") ||
      !isPosSafeInt(entry.el_block_number) ||
      !isUintStr(entry.deposit_pool_balance_wei) ||
      !isUintStr(entry.total_megapool_balance_wei) ||
      (entry.earliest_countdown_s !== null && !isNonNegSafeInt(entry.earliest_countdown_s)) ||
      !saturnJointWatchVerdicts.has(entry.joint_verdict) ||
      !isSha256(entry.cl_watcher_sha256) ||
      !isSha256(entry.el_watch_sha256)
    ) {
      return false;
    }
    if (prevHistSlot !== null && entry.head_slot < prevHistSlot) return false;
    if (prevHistBlk !== null && entry.el_block_number < prevHistBlk) return false;
    prevHistSlot = entry.head_slot;
    prevHistBlk = entry.el_block_number;
  }
  const lastHist = history[history.length - 1];
  if (
    lastHist.sequence_index !== seq ||
    lastHist.head_slot !== clSnap.head_slot ||
    lastHist.head_utc !== clSnap.head_utc ||
    lastHist.el_block_number !== elSnap.block_number ||
    lastHist.deposit_pool_balance_wei !== elSnap.deposit_pool_balance_wei ||
    lastHist.total_megapool_balance_wei !== totalCurrMp.toString() ||
    lastHist.earliest_countdown_s !== earliestCd ||
    lastHist.joint_verdict !== expectedJointVerdict ||
    lastHist.cl_watcher_sha256 !== prov.cl_watcher_sha256 ||
    lastHist.el_watch_sha256 !== prov.el_watch_sha256
  ) {
    return false;
  }
  if (priorJoint !== null && history.length >= 2) {
    const prevHist = history[history.length - 2];
    if (
      prevHist.sequence_index !== priorJoint.sequence_index ||
      prevHist.head_slot !== priorJoint.head_slot ||
      prevHist.head_utc !== priorJoint.head_utc ||
      prevHist.el_block_number !== priorJoint.el_block_number ||
      prevHist.deposit_pool_balance_wei !== priorJoint.deposit_pool_balance_wei ||
      prevHist.total_megapool_balance_wei !== priorJoint.total_megapool_balance_wei ||
      prevHist.joint_verdict !== priorJoint.joint_verdict ||
      prevHist.cl_watcher_sha256 !== priorJoint.cl_watcher_sha256 ||
      prevHist.el_watch_sha256 !== priorJoint.el_watch_sha256
    ) {
      return false;
    }
  }
  if (expectedStartSeq === 1) {
    const firstHist = history[0];
    if (
      firstHist.sequence_index !== 1 ||
      firstHist.head_slot !== origin.head_slot ||
      firstHist.head_utc !== origin.head_utc ||
      firstHist.el_block_number !== origin.el_block_number ||
      firstHist.deposit_pool_balance_wei !== origin.deposit_pool_balance_wei ||
      firstHist.total_megapool_balance_wei !== origin.total_megapool_balance_wei ||
      firstHist.cl_watcher_sha256 !== origin.cl_watcher_sha256 ||
      firstHist.el_watch_sha256 !== origin.el_watch_sha256
    ) {
      return false;
    }
  }

  if (!hasExactKeys(s, saturnJointWatchSummaryKeys)) return false;
  return (
    s.joint_verdict === expectedJointVerdict &&
    s.material_activity_detected === expectedMaterial &&
    s.sequence_index === seq &&
    s.rolling_history_count === history.length &&
    s.tracked_megapool_count === megapools.length &&
    s.cl_watcher_verdict === clSnap.watcher_status_verdict &&
    s.el_watch_verdict === elSnap.el_watch_verdict &&
    isUintStr(s.deposit_pool_balance_wei) &&
    BigInt(s.deposit_pool_balance_wei) === currDp &&
    s.deposit_pool_surge_detected === expectedDpSurge &&
    isUintStr(s.total_baseline_megapool_balance_wei) &&
    BigInt(s.total_baseline_megapool_balance_wei) === totalBaseMp &&
    isUintStr(s.total_current_megapool_balance_wei) &&
    BigInt(s.total_current_megapool_balance_wei) === totalCurrMp &&
    isSignedIntStr(s.total_megapool_balance_delta_vs_baseline_wei) &&
    BigInt(s.total_megapool_balance_delta_vs_baseline_wei) === totalCurrMp - totalBaseMp &&
    s.tick_deposit_pool_delta_wei === deltas.tick_deposit_pool_delta_wei &&
    s.tick_megapool_balance_delta_wei === deltas.tick_megapool_balance_delta_wei &&
    s.cumulative_head_slot_delta === deltas.cumulative_head_slot_delta &&
    s.cumulative_el_block_delta === deltas.cumulative_el_block_delta &&
    isSignedIntStr(s.cumulative_deposit_pool_delta_wei) &&
    BigInt(s.cumulative_deposit_pool_delta_wei) === cumDpDelta &&
    isSignedIntStr(s.cumulative_megapool_balance_delta_wei) &&
    BigInt(s.cumulative_megapool_balance_delta_wei) === cumMpDelta &&
    s.credited_megapool_count === creditedCnt &&
    s.distributed_megapool_count === distributedCnt &&
    s.early_unlock_credit_trigger_count === triggerCnt &&
    s.early_pre_window_activity_count === preWindowCnt &&
    s.horizon_crossing_count === clSnap.horizon_crossing_count &&
    s.validator_transition_count === clSnap.validator_transition_count &&
    s.earliest_megapool === earliestMp &&
    s.earliest_unlock_utc_timestamp_s === earliestTs &&
    s.earliest_unlock_utc === earliestUtc &&
    s.earliest_countdown_s === earliestCd &&
    s.next_recommended_check_seconds === clSnap.next_recommended_check_seconds &&
    s.next_recommended_check_utc === clSnap.next_recommended_check_utc
  );
}

function classifyLiveDepositRegimeActionability(liveDp, maxBurn, liveWinner) {
  if (liveDp === 0n || maxBurn === 0n) return "zero_deposit_pool";
  if (liveWinner === "none_profitable") return "unprofitable_at_live_base_fee";
  if (liveWinner === "ekubo_direct_only") return "profitable_single_tx_ekubo";
  if (liveWinner === "wsteth_two_hop_only") return "profitable_single_tx_wsteth";
  if (liveWinner === "dual_deep_sequential_2tx") return "profitable_dual_deep_2tx";
  return null;
}

function isValidLiveDepositRegime(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (hasUnlockedNestedAuthority(section)) return false;
  if (
    section.execution_eligible !== false ||
    section.release_permitted !== false ||
    section.promotion_evaluated !== false ||
    section.counts_toward_direct_5bps_gate !== false
  ) {
    return false;
  }
  if (!section.available) {
    return (
      liveDepositRegimeEmptyNonAuthFields.every(
        key => section[key] === null || section[key] === undefined,
      ) &&
      (section.min_dual_leg_reth_wei === null || section.min_dual_leg_reth_wei === undefined)
    );
  }
  const hasMinDualLeg = Object.hasOwn(section, "min_dual_leg_reth_wei");
  if (
    !hasExactKeys(
      section,
      hasMinDualLeg ? liveDepositRegimeSectionKeysWithMinDualLeg : liveDepositRegimeSectionKeys,
    )
  ) {
    return false;
  }
  let minDualLeg = null;
  if (hasMinDualLeg) {
    if (
      typeof section.min_dual_leg_reth_wei !== "string" ||
      !posUintStrPattern.test(section.min_dual_leg_reth_wei)
    ) {
      return false;
    }
    minDualLeg = BigInt(section.min_dual_leg_reth_wei);
    if (minDualLeg < 1n || minDualLeg > maxMinDualLegRethWei) {
      return false;
    }
  }
  if (
    section.schema !== liveDepositRegimeSchema ||
    typeof section.report_sha256 !== "string" ||
    !sha256Pattern.test(section.report_sha256) ||
    section.shadow_only !== true ||
    section.observation_only !== true ||
    section.rpc_cost_usd_micros !== 0
  ) {
    return false;
  }
  if (
    typeof section.capture_mode !== "string" ||
    !liveDepositRegimeCaptureModes.has(section.capture_mode) ||
    typeof section.compute_backend !== "string" ||
    !liveDepositRegimeComputeBackends.has(section.compute_backend) ||
    typeof section.python_parity_verified !== "boolean" ||
    typeof section.deposit_pool_source !== "string" ||
    !liveDepositRegimeDepositPoolSources.has(section.deposit_pool_source) ||
    section.deposit_pool_address !== liveDepositRegimeDepositPoolAddress ||
    !isNonNegSafeInt(section.capture_requests_used)
  ) {
    return false;
  }
  if (section.capture_mode === "offline_snapshots") {
    if (section.capture_requests_used !== 0) return false;
  } else if (section.capture_requests_used < 1) {
    return false;
  }
  if (
    !isPosSafeInt(section.block_number) ||
    typeof section.block_hash !== "string" ||
    !liveDepositRegimeLowerHash32Pattern.test(section.block_hash) ||
    section.block_hash === liveDepositRegimeZeroHash32 ||
    (section.block_timestamp !== null && !isPosSafeInt(section.block_timestamp)) ||
    section.same_block_verified !== true ||
    !isUintStr(section.effective_base_fee_wei) ||
    (section.pinned_base_fee_wei !== null && !isUintStr(section.pinned_base_fee_wei)) ||
    typeof section.exchange_rate_wad !== "string" ||
    !posUintStrPattern.test(section.exchange_rate_wad)
  ) {
    return false;
  }
  const effBf = BigInt(section.effective_base_fee_wei);
  const pinnedBf = section.pinned_base_fee_wei === null ? null : BigInt(section.pinned_base_fee_wei);
  const exRate = BigInt(section.exchange_rate_wad);
  if (
    effBf > liveDepositRegimeUint256Max ||
    (pinnedBf !== null && pinnedBf > liveDepositRegimeUint256Max) ||
    exRate > liveDepositRegimeUint256Max
  ) {
    return false;
  }
  if (
    typeof section.dynamic_tick_gas_enabled !== "boolean" ||
    !isNonNegSafeInt(section.ekubo_per_crossed_tick_gas) ||
    section.ekubo_per_crossed_tick_gas > 200_000 ||
    !isNonNegSafeInt(section.wsteth_per_crossed_tick_gas) ||
    section.wsteth_per_crossed_tick_gas > 200_000 ||
    section.dynamic_tick_gas_enabled !==
      (section.ekubo_per_crossed_tick_gas > 0 || section.wsteth_per_crossed_tick_gas > 0) ||
    !isPosSafeInt(section.ekubo_0d_gas) ||
    section.ekubo_0d_gas < 21_000 ||
    !isPosSafeInt(section.wsteth_two_hop_0d_gas) ||
    section.wsteth_two_hop_0d_gas < 21_000 ||
    !isPosSafeInt(section.sequential_2tx_gas) ||
    section.sequential_2tx_gas < 42_000
  ) {
    return false;
  }
  if (
    !isUintStr(section.live_deposit_pool_wei) ||
    !isUintStr(section.max_burnable_reth_wei) ||
    typeof section.live_actionability !== "string" ||
    !liveDepositRegimeActionabilities.has(section.live_actionability) ||
    typeof section.live_winner !== "string" ||
    !liveDepositRegimeDeployableWinners.has(section.live_winner) ||
    typeof section.best_single_tx_route !== "string" ||
    !liveDepositRegimeSingleRoutes.has(section.best_single_tx_route) ||
    !isUintStr(section.live_net_profit_wei) ||
    !isUintStr(section.best_single_tx_net_profit_wei) ||
    !isSignedIntStr(section.dual_2tx_net_profit_wei) ||
    !isSignedIntStr(section.dual_2tx_gain_vs_best_single_wei) ||
    !isUintStr(section.ekubo_breakeven_base_fee_wei) ||
    !isUintStr(section.wsteth_breakeven_base_fee_wei) ||
    !isUintStr(section.dual_2tx_breakeven_base_fee_wei) ||
    !isUintStr(section.breakeven_base_fee_wei)
  ) {
    return false;
  }
  const liveDp = BigInt(section.live_deposit_pool_wei);
  const maxBurn = BigInt(section.max_burnable_reth_wei);
  if (liveDp > liveDepositRegimeUint256Max || maxBurn > liveDepositRegimeUint256Max) return false;
  if (maxBurn !== (liveDp * liveDepositRegimeWad) / exRate) return false;
  if (
    minDualLeg !== null &&
    section.live_winner === "dual_deep_sequential_2tx" &&
    maxBurn < 2n * minDualLeg
  ) {
    return false;
  }
  const expAct = classifyLiveDepositRegimeActionability(liveDp, maxBurn, section.live_winner);
  if (section.live_actionability !== expAct) return false;

  const liveNet = BigInt(section.live_net_profit_wei);
  const bsNet = BigInt(section.best_single_tx_net_profit_wei);
  const dualNet = BigInt(section.dual_2tx_net_profit_wei);
  const dualGain = BigInt(section.dual_2tx_gain_vs_best_single_wei);
  if (section.best_single_tx_route === "none_profitable" && bsNet !== 0n) return false;
  if (section.live_winner === "none_profitable") {
    if (
      section.best_single_tx_route !== "none_profitable" ||
      liveNet !== 0n ||
      bsNet !== 0n ||
      dualGain !== 0n
    ) {
      return false;
    }
  } else if (section.live_winner === "dual_deep_sequential_2tx") {
    if (
      liveNet !== dualNet ||
      dualGain !== dualNet - bsNet ||
      (section.best_single_tx_route !== "none_profitable" && dualGain <= 0n)
    ) {
      return false;
    }
  } else {
    if (
      section.best_single_tx_route !== section.live_winner ||
      liveNet !== bsNet ||
      dualNet > bsNet ||
      (dualNet < 0n && dualGain !== -bsNet) ||
      (dualNet >= 0n && dualGain !== dualNet - bsNet && dualGain !== -bsNet)
    ) {
      return false;
    }
  }

  const ekBe = BigInt(section.ekubo_breakeven_base_fee_wei);
  const wsBe = BigInt(section.wsteth_breakeven_base_fee_wei);
  const dualBe = BigInt(section.dual_2tx_breakeven_base_fee_wei);
  const overallBe = BigInt(section.breakeven_base_fee_wei);
  const maxBe = (ekBe >= wsBe ? ekBe : wsBe) >= dualBe
    ? (ekBe >= wsBe ? ekBe : wsBe)
    : dualBe;
  if (overallBe !== maxBe || overallBe > liveDepositRegimeUint256Max) return false;

  const crossRef = section.crossover_reference_single_route;
  if (
    crossRef !== null &&
    (typeof crossRef !== "string" || !liveDepositRegimeCrossoverRoutes.has(crossRef))
  ) {
    return false;
  }
  if (
    liveDepositRegimeCrossoverRoutes.has(section.best_single_tx_route) &&
    crossRef !== section.best_single_tx_route
  ) {
    return false;
  }
  const crossBfStr = section.dual_vs_single_crossover_base_fee_wei;
  if (crossBfStr !== null) {
    if (crossRef === null || !isUintStr(crossBfStr) || BigInt(crossBfStr) > liveDepositRegimeUint256Max) {
      return false;
    }
  }
  if (
    maxBurn === 0n &&
    (section.live_winner !== "none_profitable" ||
      dualNet !== 0n ||
      overallBe !== 0n ||
      crossRef !== null ||
      crossBfStr !== null)
  ) {
    return false;
  }

  const smallProf = section.smallest_profitable_reference_deposit_wei;
  const smallDual = section.smallest_dual_2tx_winning_reference_deposit_wei;
  if (
    smallProf !== null &&
    (typeof smallProf !== "string" ||
      !posUintStrPattern.test(smallProf) ||
      BigInt(smallProf) > liveDepositRegimeUint256Max)
  ) {
    return false;
  }
  if (smallDual !== null) {
    if (
      typeof smallDual !== "string" ||
      !posUintStrPattern.test(smallDual) ||
      BigInt(smallDual) > liveDepositRegimeUint256Max ||
      smallProf === null ||
      BigInt(smallProf) > BigInt(smallDual)
    ) {
      return false;
    }
  }

  if (
    !isPosSafeInt(section.deposit_size_count) ||
    !isPosSafeInt(section.reference_deposit_count) ||
    !isPosSafeInt(section.base_fee_count) ||
    !isPosSafeInt(section.frontier_cell_count) ||
    !isNonNegSafeInt(section.dual_2tx_winning_frontier_cell_count) ||
    !isNonNegSafeInt(section.ekubo_winning_frontier_cell_count) ||
    !isNonNegSafeInt(section.wsteth_winning_frontier_cell_count) ||
    !isNonNegSafeInt(section.unprofitable_frontier_cell_count) ||
    !isNonNegSafeInt(section.rust_eval_elapsed_us)
  ) {
    return false;
  }
  const maxDepCount = maxBurn === 0n ? 33 : 32;
  if (
    section.deposit_size_count < section.reference_deposit_count ||
    section.deposit_size_count > section.reference_deposit_count + 1 ||
    section.deposit_size_count > maxDepCount ||
    section.base_fee_count > 16 ||
    section.frontier_cell_count !== section.deposit_size_count * section.base_fee_count ||
    section.dual_2tx_winning_frontier_cell_count +
      section.ekubo_winning_frontier_cell_count +
      section.wsteth_winning_frontier_cell_count +
      section.unprofitable_frontier_cell_count !== section.frontier_cell_count
  ) {
    return false;
  }
  return !(
    (section.live_winner === "dual_deep_sequential_2tx" &&
      section.dual_2tx_winning_frontier_cell_count < 1) ||
    (section.live_winner === "ekubo_direct_only" &&
      section.ekubo_winning_frontier_cell_count < 1) ||
    (section.live_winner === "wsteth_two_hop_only" &&
      section.wsteth_winning_frontier_cell_count < 1) ||
    (section.live_winner === "none_profitable" &&
      section.unprofitable_frontier_cell_count < 1) ||
    (maxBurn === 0n && section.unprofitable_frontier_cell_count < section.base_fee_count) ||
    (smallDual !== null && section.dual_2tx_winning_frontier_cell_count < 1) ||
    (smallProf !== null &&
      section.dual_2tx_winning_frontier_cell_count +
        section.ekubo_winning_frontier_cell_count +
        section.wsteth_winning_frontier_cell_count < 1)
  );
}

function classifyBurnableCollateralActionability(immBurn, maxBurn, liveWinner) {
  if (immBurn === 0n || maxBurn === 0n) return "zero_burnable_collateral";
  if (liveWinner === "none_profitable") return "unprofitable_at_live_base_fee";
  if (liveWinner === "ekubo_direct_only") return "profitable_single_tx_ekubo";
  if (liveWinner === "wsteth_two_hop_only") return "profitable_single_tx_wsteth";
  if (liveWinner === "dual_deep_sequential_2tx") return "profitable_dual_deep_2tx";
  return null;
}

function isValidBurnableCollateralRegime(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (hasUnlockedNestedAuthority(section)) return false;
  if (
    section.execution_eligible !== false ||
    section.release_permitted !== false ||
    section.promotion_evaluated !== false ||
    section.counts_toward_direct_5bps_gate !== false
  ) {
    return false;
  }
  if (!section.available) {
    return (
      burnableCollateralRegimeEmptyNonAuthFields.every(
        key => section[key] === null || section[key] === undefined,
      ) &&
      (section.min_dual_leg_reth_wei === null || section.min_dual_leg_reth_wei === undefined)
    );
  }
  const hasMinDualLeg = Object.hasOwn(section, "min_dual_leg_reth_wei");
  if (
    !hasExactKeys(
      section,
      hasMinDualLeg
        ? burnableCollateralRegimeSectionKeysWithMinDualLeg
        : burnableCollateralRegimeSectionKeys,
    )
  ) {
    return false;
  }
  let minDualLeg = null;
  if (hasMinDualLeg) {
    if (
      typeof section.min_dual_leg_reth_wei !== "string" ||
      !posUintStrPattern.test(section.min_dual_leg_reth_wei)
    ) {
      return false;
    }
    minDualLeg = BigInt(section.min_dual_leg_reth_wei);
    if (minDualLeg < 1n || minDualLeg > maxMinDualLegRethWei) {
      return false;
    }
  }
  if (
    section.schema !== burnableCollateralRegimeSchema ||
    typeof section.report_sha256 !== "string" ||
    !sha256Pattern.test(section.report_sha256) ||
    section.shadow_only !== true ||
    section.observation_only !== true ||
    section.rpc_cost_usd_micros !== 0
  ) {
    return false;
  }
  if (
    typeof section.capture_mode !== "string" ||
    !liveDepositRegimeCaptureModes.has(section.capture_mode) ||
    typeof section.compute_backend !== "string" ||
    !liveDepositRegimeComputeBackends.has(section.compute_backend) ||
    typeof section.python_parity_verified !== "boolean" ||
    typeof section.collateral_source !== "string" ||
    !burnableCollateralSources.has(section.collateral_source) ||
    !isNonNegSafeInt(section.capture_requests_used)
  ) {
    return false;
  }
  if (section.capture_mode === "offline_snapshots") {
    if (section.capture_requests_used !== 0) return false;
  } else if (section.capture_requests_used < 1) {
    return false;
  }
  if (
    !isPosSafeInt(section.block_number) ||
    typeof section.block_hash !== "string" ||
    !liveDepositRegimeLowerHash32Pattern.test(section.block_hash) ||
    section.block_hash === liveDepositRegimeZeroHash32 ||
    (section.block_timestamp !== null && !isPosSafeInt(section.block_timestamp)) ||
    section.same_block_verified !== true ||
    !isUintStr(section.effective_base_fee_wei) ||
    (section.pinned_base_fee_wei !== null && !isUintStr(section.pinned_base_fee_wei)) ||
    typeof section.exchange_rate_wad !== "string" ||
    !posUintStrPattern.test(section.exchange_rate_wad)
  ) {
    return false;
  }
  const effBf = BigInt(section.effective_base_fee_wei);
  const pinnedBf = section.pinned_base_fee_wei === null ? null : BigInt(section.pinned_base_fee_wei);
  const exRate = BigInt(section.exchange_rate_wad);
  if (
    effBf > liveDepositRegimeUint256Max ||
    (pinnedBf !== null && pinnedBf > liveDepositRegimeUint256Max) ||
    exRate > liveDepositRegimeUint256Max
  ) {
    return false;
  }
  if (
    typeof section.dynamic_tick_gas_enabled !== "boolean" ||
    !isNonNegSafeInt(section.ekubo_per_crossed_tick_gas) ||
    section.ekubo_per_crossed_tick_gas > 200_000 ||
    !isNonNegSafeInt(section.wsteth_per_crossed_tick_gas) ||
    section.wsteth_per_crossed_tick_gas > 200_000 ||
    section.dynamic_tick_gas_enabled !==
      (section.ekubo_per_crossed_tick_gas > 0 || section.wsteth_per_crossed_tick_gas > 0) ||
    !isPosSafeInt(section.ekubo_0d_gas) ||
    section.ekubo_0d_gas < 21_000 ||
    !isPosSafeInt(section.wsteth_two_hop_0d_gas) ||
    section.wsteth_two_hop_0d_gas < 21_000 ||
    !isPosSafeInt(section.sequential_2tx_gas) ||
    section.sequential_2tx_gas < 42_000
  ) {
    return false;
  }
  if (
    section.rocket_storage_address !== burnableCollateralRocketStorageAddress ||
    typeof section.resolved_deposit_pool_address !== "string" ||
    !burnableCollateralLowerAddrPattern.test(section.resolved_deposit_pool_address) ||
    section.resolved_deposit_pool_address === burnableCollateralZeroAddress ||
    section.legacy_deposit_pool_address !== burnableCollateralLegacyDepositPoolAddress ||
    typeof section.deposit_pool_upgraded_from_legacy !== "boolean" ||
    section.deposit_pool_upgraded_from_legacy !==
      (section.resolved_deposit_pool_address !== section.legacy_deposit_pool_address) ||
    section.reth_token_address !== burnableCollateralRethTokenAddress ||
    !isUintStr(section.reth_contract_eth_balance_wei) ||
    !isUintStr(section.deposit_pool_balance_wei) ||
    !isUintStr(section.deposit_pool_excess_balance_wei) ||
    (section.deposit_pool_node_balance_wei !== null &&
      !isUintStr(section.deposit_pool_node_balance_wei)) ||
    !isUintStr(section.reth_total_collateral_wei) ||
    section.conservation_verified !== true ||
    !isUintStr(section.queue_locked_deposit_pool_wei) ||
    !isUintStr(section.immediately_burnable_eth_wei) ||
    (section.legacy_deposit_pool_excess_balance_wei !== null &&
      !isUintStr(section.legacy_deposit_pool_excess_balance_wei)) ||
    (section.legacy_excess_phantom_wei !== null &&
      !isUintStr(section.legacy_excess_phantom_wei))
  ) {
    return false;
  }
  const rethEth = BigInt(section.reth_contract_eth_balance_wei);
  const dpBal = BigInt(section.deposit_pool_balance_wei);
  const dpExcess = BigInt(section.deposit_pool_excess_balance_wei);
  const dpNode =
    section.deposit_pool_node_balance_wei === null
      ? null
      : BigInt(section.deposit_pool_node_balance_wei);
  const totalColl = BigInt(section.reth_total_collateral_wei);
  const queueLocked = BigInt(section.queue_locked_deposit_pool_wei);
  const immBurn = BigInt(section.immediately_burnable_eth_wei);
  const legacyExcess =
    section.legacy_deposit_pool_excess_balance_wei === null
      ? null
      : BigInt(section.legacy_deposit_pool_excess_balance_wei);
  const legacyPhantom =
    section.legacy_excess_phantom_wei === null ? null : BigInt(section.legacy_excess_phantom_wei);
  if (
    rethEth > liveDepositRegimeUint256Max ||
    dpBal > liveDepositRegimeUint256Max ||
    dpExcess > liveDepositRegimeUint256Max ||
    (dpNode !== null && dpNode > liveDepositRegimeUint256Max) ||
    totalColl > liveDepositRegimeUint256Max ||
    queueLocked > liveDepositRegimeUint256Max ||
    immBurn > liveDepositRegimeUint256Max ||
    (legacyExcess !== null && legacyExcess > liveDepositRegimeUint256Max) ||
    (legacyPhantom !== null && legacyPhantom > liveDepositRegimeUint256Max)
  ) {
    return false;
  }
  if (
    dpExcess > dpBal ||
    totalColl !== rethEth + dpExcess ||
    queueLocked !== dpBal - dpExcess ||
    immBurn !== totalColl
  ) {
    return false;
  }
  if (legacyExcess === null) {
    if (legacyPhantom !== null) return false;
  } else {
    if (legacyPhantom === null) return false;
    if (!section.deposit_pool_upgraded_from_legacy && legacyExcess !== dpExcess) return false;
    const expectedLegacyPhantom = legacyExcess > dpExcess ? legacyExcess - dpExcess : 0n;
    if (legacyPhantom !== expectedLegacyPhantom) return false;
  }

  if (
    !isUintStr(section.max_burnable_reth_wei) ||
    typeof section.immediate_actionability !== "string" ||
    !burnableCollateralActionabilities.has(section.immediate_actionability) ||
    typeof section.live_winner !== "string" ||
    !liveDepositRegimeDeployableWinners.has(section.live_winner) ||
    typeof section.best_single_tx_route !== "string" ||
    !liveDepositRegimeSingleRoutes.has(section.best_single_tx_route) ||
    !isUintStr(section.live_net_profit_wei) ||
    !isUintStr(section.best_single_tx_net_profit_wei) ||
    !isSignedIntStr(section.dual_2tx_net_profit_wei) ||
    !isSignedIntStr(section.dual_2tx_gain_vs_best_single_wei) ||
    !isUintStr(section.ekubo_breakeven_base_fee_wei) ||
    !isUintStr(section.wsteth_breakeven_base_fee_wei) ||
    !isUintStr(section.dual_2tx_breakeven_base_fee_wei) ||
    !isUintStr(section.breakeven_base_fee_wei)
  ) {
    return false;
  }
  const maxBurn = BigInt(section.max_burnable_reth_wei);
  if (maxBurn > liveDepositRegimeUint256Max) return false;
  if (maxBurn !== (immBurn * liveDepositRegimeWad) / exRate) return false;
  if (
    minDualLeg !== null &&
    section.live_winner === "dual_deep_sequential_2tx" &&
    maxBurn < 2n * minDualLeg
  ) {
    return false;
  }
  const expAct = classifyBurnableCollateralActionability(immBurn, maxBurn, section.live_winner);
  if (section.immediate_actionability !== expAct) return false;

  const liveNet = BigInt(section.live_net_profit_wei);
  const bsNet = BigInt(section.best_single_tx_net_profit_wei);
  const dualNet = BigInt(section.dual_2tx_net_profit_wei);
  const dualGain = BigInt(section.dual_2tx_gain_vs_best_single_wei);
  if (liveNet > liveDepositRegimeUint256Max || bsNet > liveDepositRegimeUint256Max) return false;
  if (section.best_single_tx_route === "none_profitable" && bsNet !== 0n) return false;
  if (section.live_winner === "none_profitable") {
    if (
      section.best_single_tx_route !== "none_profitable" ||
      liveNet !== 0n ||
      bsNet !== 0n ||
      dualGain !== 0n
    ) {
      return false;
    }
  } else if (section.live_winner === "dual_deep_sequential_2tx") {
    if (
      liveNet !== dualNet ||
      dualGain !== dualNet - bsNet ||
      (section.best_single_tx_route !== "none_profitable" && dualGain <= 0n)
    ) {
      return false;
    }
  } else {
    if (
      section.best_single_tx_route !== section.live_winner ||
      liveNet !== bsNet ||
      dualNet > bsNet ||
      (dualNet < 0n && dualGain !== -bsNet) ||
      (dualNet >= 0n && dualGain !== dualNet - bsNet && dualGain !== -bsNet)
    ) {
      return false;
    }
  }

  const ekBe = BigInt(section.ekubo_breakeven_base_fee_wei);
  const wsBe = BigInt(section.wsteth_breakeven_base_fee_wei);
  const dualBe = BigInt(section.dual_2tx_breakeven_base_fee_wei);
  const overallBe = BigInt(section.breakeven_base_fee_wei);
  const maxBe = (ekBe >= wsBe ? ekBe : wsBe) >= dualBe
    ? (ekBe >= wsBe ? ekBe : wsBe)
    : dualBe;
  if (overallBe !== maxBe || overallBe > liveDepositRegimeUint256Max) return false;

  const crossRef = section.crossover_reference_single_route;
  if (
    crossRef !== null &&
    (typeof crossRef !== "string" || !liveDepositRegimeCrossoverRoutes.has(crossRef))
  ) {
    return false;
  }
  if (
    liveDepositRegimeCrossoverRoutes.has(section.best_single_tx_route) &&
    crossRef !== section.best_single_tx_route
  ) {
    return false;
  }
  const crossBfStr = section.dual_vs_single_crossover_base_fee_wei;
  if (crossBfStr !== null) {
    if (crossRef === null || !isUintStr(crossBfStr) || BigInt(crossBfStr) > liveDepositRegimeUint256Max) {
      return false;
    }
  }
  if (
    maxBurn === 0n &&
    (section.live_winner !== "none_profitable" ||
      dualNet !== 0n ||
      overallBe !== 0n ||
      crossRef !== null ||
      crossBfStr !== null)
  ) {
    return false;
  }

  const smallProf = section.smallest_profitable_megapool_inflow_wei;
  const smallDual = section.smallest_dual_2tx_winning_megapool_inflow_wei;
  if (
    smallProf !== null &&
    (typeof smallProf !== "string" ||
      !posUintStrPattern.test(smallProf) ||
      BigInt(smallProf) > liveDepositRegimeUint256Max)
  ) {
    return false;
  }
  if (smallDual !== null) {
    if (
      typeof smallDual !== "string" ||
      !posUintStrPattern.test(smallDual) ||
      BigInt(smallDual) > liveDepositRegimeUint256Max ||
      smallProf === null ||
      BigInt(smallProf) > BigInt(smallDual)
    ) {
      return false;
    }
  }

  if (
    typeof section.phantom_liquidity_trap_detected !== "boolean" ||
    !isUintStr(section.phantom_profit_overstatement_wei) ||
    typeof section.legacy_stale_address_phantom_detected !== "boolean" ||
    typeof section.naive_deposit_pool_winner !== "string" ||
    !liveDepositRegimeDeployableWinners.has(section.naive_deposit_pool_winner) ||
    !isUintStr(section.naive_deposit_pool_net_profit_wei) ||
    !isUintStr(section.naive_deposit_pool_breakeven_base_fee_wei) ||
    (section.naive_deposit_pool_dual_vs_single_crossover_base_fee_wei !== null &&
      !isUintStr(section.naive_deposit_pool_dual_vs_single_crossover_base_fee_wei))
  ) {
    return false;
  }
  const phantomOverstatement = BigInt(section.phantom_profit_overstatement_wei);
  const naiveNet = BigInt(section.naive_deposit_pool_net_profit_wei);
  const naiveBe = BigInt(section.naive_deposit_pool_breakeven_base_fee_wei);
  const naiveCrossBfStr = section.naive_deposit_pool_dual_vs_single_crossover_base_fee_wei;
  if (
    phantomOverstatement > liveDepositRegimeUint256Max ||
    naiveNet > liveDepositRegimeUint256Max ||
    naiveBe > liveDepositRegimeUint256Max ||
    (naiveCrossBfStr !== null && BigInt(naiveCrossBfStr) > liveDepositRegimeUint256Max)
  ) {
    return false;
  }
  if (section.naive_deposit_pool_winner === "none_profitable" && naiveNet !== 0n) return false;
  const naiveMaxBurn = (dpBal * liveDepositRegimeWad) / exRate;
  if (
    minDualLeg !== null &&
    section.naive_deposit_pool_winner === "dual_deep_sequential_2tx" &&
    naiveMaxBurn < 2n * minDualLeg
  ) {
    return false;
  }
  if (
    naiveMaxBurn === 0n &&
    (section.naive_deposit_pool_winner !== "none_profitable" ||
      naiveNet !== 0n ||
      naiveBe !== 0n ||
      naiveCrossBfStr !== null)
  ) {
    return false;
  }
  if (
    dpBal === immBurn &&
    (section.naive_deposit_pool_winner !== section.live_winner ||
      naiveNet !== liveNet ||
      naiveBe !== overallBe ||
      naiveCrossBfStr !== crossBfStr)
  ) {
    return false;
  }
  const expOverstatement = naiveNet > liveNet ? naiveNet - liveNet : 0n;
  if (phantomOverstatement !== expOverstatement) return false;
  const expPhantomTrap =
    queueLocked > 0n &&
    (naiveNet > liveNet ||
      (section.naive_deposit_pool_winner !== "none_profitable" &&
        section.live_winner === "none_profitable"));
  if (section.phantom_liquidity_trap_detected !== expPhantomTrap) return false;
  const expLegacyStale =
    section.deposit_pool_upgraded_from_legacy && legacyPhantom !== null && legacyPhantom > 0n;
  if (section.legacy_stale_address_phantom_detected !== expLegacyStale) return false;

  if (
    !isPosSafeInt(section.size_count) ||
    !isPosSafeInt(section.reference_megapool_inflow_count) ||
    !isPosSafeInt(section.base_fee_count) ||
    !isPosSafeInt(section.frontier_cell_count) ||
    !isNonNegSafeInt(section.dual_2tx_winning_frontier_cell_count) ||
    !isNonNegSafeInt(section.ekubo_winning_frontier_cell_count) ||
    !isNonNegSafeInt(section.wsteth_winning_frontier_cell_count) ||
    !isNonNegSafeInt(section.unprofitable_frontier_cell_count) ||
    !isNonNegSafeInt(section.rust_eval_elapsed_us)
  ) {
    return false;
  }
  const zeroBurnSizes = (maxBurn === 0n ? 1 : 0) + (naiveMaxBurn === 0n && dpBal !== immBurn ? 1 : 0);
  const maxDistinctAdded = immBurn === dpBal ? 1 : 2;
  const maxSizeCount = 32 + zeroBurnSizes;
  if (
    section.size_count < section.reference_megapool_inflow_count + zeroBurnSizes ||
    section.size_count > section.reference_megapool_inflow_count + maxDistinctAdded ||
    section.size_count > maxSizeCount ||
    section.base_fee_count > 16 ||
    section.frontier_cell_count !== section.size_count * section.base_fee_count ||
    section.dual_2tx_winning_frontier_cell_count +
      section.ekubo_winning_frontier_cell_count +
      section.wsteth_winning_frontier_cell_count +
      section.unprofitable_frontier_cell_count !== section.frontier_cell_count
  ) {
    return false;
  }
  return !(
    ((section.live_winner === "dual_deep_sequential_2tx" ||
      section.naive_deposit_pool_winner === "dual_deep_sequential_2tx") &&
      section.dual_2tx_winning_frontier_cell_count < 1) ||
    ((section.live_winner === "ekubo_direct_only" ||
      section.naive_deposit_pool_winner === "ekubo_direct_only") &&
      section.ekubo_winning_frontier_cell_count < 1) ||
    ((section.live_winner === "wsteth_two_hop_only" ||
      section.naive_deposit_pool_winner === "wsteth_two_hop_only") &&
      section.wsteth_winning_frontier_cell_count < 1) ||
    ((section.live_winner === "none_profitable" ||
      section.naive_deposit_pool_winner === "none_profitable") &&
      section.unprofitable_frontier_cell_count < 1) ||
    (zeroBurnSizes > 0 &&
      section.unprofitable_frontier_cell_count < zeroBurnSizes * section.base_fee_count) ||
    (smallDual !== null && section.dual_2tx_winning_frontier_cell_count < 1) ||
    (smallProf !== null &&
      section.dual_2tx_winning_frontier_cell_count +
        section.ekubo_winning_frontier_cell_count +
        section.wsteth_winning_frontier_cell_count < 1)
  );
}

function isValidSaturnExitSettlementForecast(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (hasUnlockedNestedAuthority(section)) return false;
  if (
    section.execution_eligible !== false ||
    section.release_permitted !== false ||
    section.promotion_evaluated !== false ||
    section.counts_toward_direct_5bps_gate !== false
  ) {
    return false;
  }
  if (!section.available) {
    return (
      Object.keys(section).every(key => saturnExitSettlementForecastSectionKeySet.has(key)) &&
      saturnExitSettlementForecastEmptyNonAuthFields.every(
        key => section[key] === null || section[key] === undefined,
      )
    );
  }
  if (!hasExactKeys(section, saturnExitSettlementForecastSectionKeys)) return false;
  if (
    section.schema !== saturnExitSettlementForecastSchema ||
    typeof section.report_sha256 !== "string" ||
    !sha256Pattern.test(section.report_sha256) ||
    typeof section.forecast_binding_sha256 !== "string" ||
    !sha256Pattern.test(section.forecast_binding_sha256) ||
    section.shadow_only !== true ||
    section.observation_only !== true ||
    section.rpc_cost_usd_micros !== 0
  ) {
    return false;
  }
  if (
    typeof section.capture_mode !== "string" ||
    !saturnExitSettlementForecastCaptureModes.has(section.capture_mode) ||
    !isNonNegSafeInt(section.el_requests_used) ||
    !isPosSafeInt(section.block_number) ||
    typeof section.block_hash !== "string" ||
    !liveDepositRegimeLowerHash32Pattern.test(section.block_hash) ||
    section.block_hash === liveDepositRegimeZeroHash32 ||
    typeof section.abi_version !== "string" ||
    !saturnExitSettlementForecastAbiVersions.has(section.abi_version)
  ) {
    return false;
  }
  if (section.capture_mode === "offline_snapshot") {
    if (section.el_requests_used !== 0) return false;
  } else if (section.el_requests_used !== saturnExitSettlementForecastLiveRequests) {
    return false;
  }

  if (
    !isUintStr(section.target_collateral_rate_wad) ||
    !isUintStr(section.target_collateral_eth_wei) ||
    !isUintStr(section.reth_contract_eth_balance_wei) ||
    !isUintStr(section.deposit_pool_excess_balance_wei) ||
    !isUintStr(section.immediately_burnable_eth_wei) ||
    !isUintStr(section.collateral_shortfall_eth_wei) ||
    section.reth_total_collateral_conservation_verified !== true ||
    typeof section.buffer_accepts_direct_retention !== "boolean"
  ) {
    return false;
  }
  const targetRate = BigInt(section.target_collateral_rate_wad);
  const targetEth = BigInt(section.target_collateral_eth_wei);
  const rethBal = BigInt(section.reth_contract_eth_balance_wei);
  const dpExcess = BigInt(section.deposit_pool_excess_balance_wei);
  const immBurn = BigInt(section.immediately_burnable_eth_wei);
  const shortfall = BigInt(section.collateral_shortfall_eth_wei);
  if (
    targetRate > liveDepositRegimeWad ||
    targetEth > liveDepositRegimeUint256Max ||
    rethBal > liveDepositRegimeUint256Max ||
    dpExcess > liveDepositRegimeUint256Max ||
    immBurn > liveDepositRegimeUint256Max ||
    shortfall > liveDepositRegimeUint256Max
  ) {
    return false;
  }
  if (targetRate === 0n && targetEth !== 0n) return false;
  const expectedShortfall = targetEth > rethBal ? targetEth - rethBal : 0n;
  if (
    immBurn !== rethBal + dpExcess ||
    shortfall !== expectedShortfall ||
    section.buffer_accepts_direct_retention !== (shortfall > 0n)
  ) {
    return false;
  }

  if (
    !isUintStr(section.deposit_pool_balance_wei) ||
    (section.deposit_pool_node_balance_wei !== null &&
      !isUintStr(section.deposit_pool_node_balance_wei)) ||
    !isUintStr(section.minipool_queue_effective_capacity_wei) ||
    !isUintStr(section.requested_total_wei) ||
    !isUintStr(section.queue_total_demand_wei) ||
    !isUintStr(section.queue_deficit_to_excess_wei) ||
    section.deposit_pool_excess_identity_verified !== true ||
    typeof section.deposit_pool_is_queue_locked !== "boolean"
  ) {
    return false;
  }
  const dpBal = BigInt(section.deposit_pool_balance_wei);
  const dpNode =
    section.deposit_pool_node_balance_wei === null
      ? null
      : BigInt(section.deposit_pool_node_balance_wei);
  const mqCap = BigInt(section.minipool_queue_effective_capacity_wei);
  const reqTotal = BigInt(section.requested_total_wei);
  const qDemand = BigInt(section.queue_total_demand_wei);
  const qDeficit = BigInt(section.queue_deficit_to_excess_wei);
  if (
    dpBal > liveDepositRegimeUint256Max ||
    (dpNode !== null && dpNode > liveDepositRegimeUint256Max) ||
    mqCap > liveDepositRegimeUint256Max ||
    reqTotal > liveDepositRegimeUint256Max ||
    qDemand > liveDepositRegimeUint256Max ||
    qDeficit > liveDepositRegimeUint256Max
  ) {
    return false;
  }
  const expectedDpExcess = dpBal > qDemand ? dpBal - qDemand : 0n;
  const expectedQDeficit = qDemand > dpBal ? qDemand - dpBal : 0n;
  if (
    qDemand !== mqCap + reqTotal ||
    dpExcess !== expectedDpExcess ||
    qDeficit !== expectedQDeficit ||
    section.deposit_pool_is_queue_locked !== (dpExcess === 0n && qDemand > 0n)
  ) {
    return false;
  }

  if (
    !isNonNegSafeInt(section.tracked_megapool_count) ||
    section.tracked_megapool_count > saturnExitSettlementForecastMaxMegapools ||
    !isNonNegSafeInt(section.megapools_with_exiting_validators) ||
    section.megapools_with_exiting_validators > section.tracked_megapool_count ||
    !isNonNegSafeInt(section.total_active_validator_count) ||
    section.total_active_validator_count >
      section.tracked_megapool_count * saturnExitSettlementForecastMaxValidatorsPerMp ||
    !isNonNegSafeInt(section.total_exiting_validator_count) ||
    section.total_exiting_validator_count > section.total_active_validator_count ||
    !isNonNegSafeInt(section.total_locked_validator_count) ||
    section.total_locked_validator_count > section.total_active_validator_count ||
    (section.megapools_with_exiting_validators > 0) !==
      (section.total_exiting_validator_count > 0) ||
    section.total_exiting_validator_count < section.megapools_with_exiting_validators
  ) {
    return false;
  }

  if (
    !isUintStr(section.total_exiting_to_user_eth_wei) ||
    !isUintStr(section.total_exiting_to_node_eth_wei) ||
    !isUintStr(section.total_exiting_debt_repaid_eth_wei) ||
    !isUintStr(section.aggregate_retained_burnable_eth_wei) ||
    !isUintStr(section.aggregate_swept_to_deposit_pool_eth_wei) ||
    !isUintStr(section.remaining_collateral_shortfall_after_exits_wei) ||
    typeof section.aggregate_bypasses_deposit_pool_queue !== "boolean"
  ) {
    return false;
  }
  const toUser = BigInt(section.total_exiting_to_user_eth_wei);
  const toNode = BigInt(section.total_exiting_to_node_eth_wei);
  const debtRepaid = BigInt(section.total_exiting_debt_repaid_eth_wei);
  const aggRetained = BigInt(section.aggregate_retained_burnable_eth_wei);
  const aggSwept = BigInt(section.aggregate_swept_to_deposit_pool_eth_wei);
  const remShortfall = BigInt(section.remaining_collateral_shortfall_after_exits_wei);
  if (
    toUser > liveDepositRegimeUint256Max ||
    toNode > liveDepositRegimeUint256Max ||
    debtRepaid > liveDepositRegimeUint256Max ||
    aggRetained > liveDepositRegimeUint256Max ||
    aggSwept > liveDepositRegimeUint256Max ||
    remShortfall > liveDepositRegimeUint256Max
  ) {
    return false;
  }
  const expectedRetained = toUser < shortfall ? toUser : shortfall;
  if (
    toUser + toNode !==
      BigInt(section.total_exiting_validator_count) * saturnExitSettlementForecastValDepositWei ||
    debtRepaid > toUser ||
    aggRetained + aggSwept !== toUser ||
    aggRetained !== expectedRetained ||
    remShortfall !== shortfall - aggRetained ||
    section.aggregate_bypasses_deposit_pool_queue !== (aggSwept === 0n && toUser > 0n)
  ) {
    return false;
  }

  if (
    !isNonNegSafeInt(section.dual_deep_2tx_zone_megapool_count) ||
    !isNonNegSafeInt(section.ekubo_direct_zone_megapool_count) ||
    !isNonNegSafeInt(section.below_min_profitable_megapool_count) ||
    section.dual_deep_2tx_zone_megapool_count +
      section.ekubo_direct_zone_megapool_count +
      section.below_min_profitable_megapool_count !== section.tracked_megapool_count
  ) {
    return false;
  }

  if (
    !isNonNegSafeInt(section.no_exclusive_window_epochs) ||
    section.no_exclusive_window_epochs > saturnExitSettlementForecastMaxDelayEpochs ||
    !isNonNegSafeInt(section.no_exclusive_window_seconds) ||
    section.no_exclusive_window_seconds !==
      section.no_exclusive_window_epochs * saturnExitSettlementForecastEpochSeconds ||
    !isNonNegSafeInt(section.shortfall_delay_epochs) ||
    section.shortfall_delay_epochs > saturnExitSettlementForecastMaxDelayEpochs ||
    !isNonNegSafeInt(section.time_before_dissolve_seconds) ||
    section.time_before_dissolve_seconds > saturnExitSettlementForecastMaxDissolveSeconds
  ) {
    return false;
  }

  if (section.earliest_cl_megapool === null) {
    if (
      section.earliest_cl_unlock_utc !== null ||
      section.earliest_cl_seconds_until_unlock !== null
    ) {
      return false;
    }
  } else if (
    section.tracked_megapool_count < 1 ||
    typeof section.earliest_cl_megapool !== "string" ||
    !burnableCollateralLowerAddrPattern.test(section.earliest_cl_megapool) ||
    section.earliest_cl_megapool === burnableCollateralZeroAddress ||
    !isCanonicalUtcStr(section.earliest_cl_unlock_utc) ||
    !isNonNegSafeInt(section.earliest_cl_seconds_until_unlock)
  ) {
    return false;
  }
  return true;
}

function expectedCurveAdapterVerdict(qualifyingPoolKeys) {
  const hasDirect = qualifyingPoolKeys.some(k => curveVenuesProbeDirectPoolKeys.has(k));
  const hasWsteth = qualifyingPoolKeys.some(k => curveVenuesProbeWstethPoolKeys.has(k));
  if (hasDirect && hasWsteth) return "evaluate_both_curve_adapters";
  if (hasDirect) return "evaluate_curve_direct_adapter";
  if (hasWsteth) return "evaluate_curve_wsteth_second_leg_adapter";
  return "keep_ekubo_univ4_only";
}

function isValidCurveVenuesProbe(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (hasUnlockedNestedAuthority(section)) return false;
  if (
    section.execution_eligible !== false ||
    section.release_permitted !== false ||
    section.promotion_evaluated !== false ||
    section.counts_toward_direct_5bps_gate !== false
  ) {
    return false;
  }
  if (!section.available) {
    return (
      Object.keys(section).every(key => curveVenuesProbeSectionKeySet.has(key)) &&
      curveVenuesProbeEmptyNonAuthFields.every(
        key => section[key] === null || section[key] === undefined,
      )
    );
  }
  if (!hasExactKeys(section, curveVenuesProbeSectionKeys)) return false;
  if (
    section.status !== "verified" ||
    section.schema !== curveVenuesProbeSchema ||
    typeof section.report_sha256 !== "string" ||
    !sha256Pattern.test(section.report_sha256) ||
    typeof section.source_file_sha256 !== "string" ||
    !sha256Pattern.test(section.source_file_sha256) ||
    section.shadow_only !== true ||
    section.observation_only !== true ||
    section.rpc_cost_usd_micros !== 0
  ) {
    return false;
  }
  if (
    !isPosSafeInt(section.block_number) ||
    typeof section.block_hash !== "string" ||
    !liveDepositRegimeLowerHash32Pattern.test(section.block_hash) ||
    section.block_hash === liveDepositRegimeZeroHash32 ||
    typeof section.probe_mode !== "string" ||
    !curveVenuesProbeModes.has(section.probe_mode) ||
    !isNonNegSafeInt(section.rpc_requests_used)
  ) {
    return false;
  }
  if (section.probe_mode === "offline_snapshot") {
    if (section.rpc_requests_used !== 0) return false;
  } else if (section.rpc_requests_used !== 2 && section.rpc_requests_used !== 3) {
    return false;
  }
  if (
    section.pool_count !== curveVenuesProbePoolCount ||
    section.verified_pool_count !== curveVenuesProbePoolCount ||
    !isUintStr(section.total_reth_reserve_wei) ||
    (section.total_tvl_eth_wei !== null && !isUintStr(section.total_tvl_eth_wei))
  ) {
    return false;
  }
  const totalReth = BigInt(section.total_reth_reserve_wei);
  const totalTvl =
    section.total_tvl_eth_wei === null ? null : BigInt(section.total_tvl_eth_wei);
  if (
    totalReth > liveDepositRegimeUint256Max ||
    (totalTvl !== null && totalTvl > liveDepositRegimeUint256Max)
  ) {
    return false;
  }
  if (
    typeof section.adapter_verdict !== "string" ||
    !curveVenuesProbeVerdicts.has(section.adapter_verdict) ||
    !Array.isArray(section.qualifying_pool_keys)
  ) {
    return false;
  }
  let prevOrder = -1;
  for (const key of section.qualifying_pool_keys) {
    if (typeof key !== "string" || !Object.hasOwn(curveVenuesProbeCanonicalOrder, key)) {
      return false;
    }
    const ord = curveVenuesProbeCanonicalOrder[key];
    if (ord <= prevOrder) return false;
    prevOrder = ord;
  }
  if (section.adapter_verdict !== expectedCurveAdapterVerdict(section.qualifying_pool_keys)) {
    return false;
  }
  if (section.qualifying_pool_keys.length > 0 && totalReth === 0n) return false;

  if (section.best_direct_pool_key === null) {
    if (section.best_direct_edge_bps !== null) return false;
  } else if (
    typeof section.best_direct_pool_key !== "string" ||
    !curveVenuesProbeDirectPoolKeys.has(section.best_direct_pool_key) ||
    !Number.isSafeInteger(section.best_direct_edge_bps) ||
    section.best_direct_edge_bps < curveVenuesProbeEdgeBpsMin ||
    section.best_direct_edge_bps > curveVenuesProbeEdgeBpsMax
  ) {
    return false;
  }

  if (section.best_wsteth_pool_key === null) {
    if (section.best_wsteth_edge_bps !== null) return false;
  } else if (
    typeof section.best_wsteth_pool_key !== "string" ||
    !curveVenuesProbeWstethPoolKeys.has(section.best_wsteth_pool_key) ||
    !Number.isSafeInteger(section.best_wsteth_edge_bps) ||
    section.best_wsteth_edge_bps < curveVenuesProbeEdgeBpsMin ||
    section.best_wsteth_edge_bps > curveVenuesProbeEdgeBpsMax
  ) {
    return false;
  }

  return section.eip170_remaining_bytes === curveVenuesProbeEip170MarginBytes;
}

function isValidDualDeepCrossoverSweep(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (hasUnlockedNestedAuthority(section)) return false;
  if (
    section.execution_eligible !== false ||
    section.release_permitted !== false ||
    section.promotion_evaluated !== false ||
    section.counts_toward_direct_5bps_gate !== false
  ) {
    return false;
  }
  if (!section.available) {
    return (
      Object.keys(section).every(key => dualDeepCrossoverSweepSectionKeySet.has(key)) &&
      dualDeepCrossoverSweepEmptyNonAuthFields.every(
        key => section[key] === null || section[key] === undefined,
      )
    );
  }
  if (!hasExactKeys(section, dualDeepCrossoverSweepSectionKeys)) return false;
  if (
    section.status !== "verified" ||
    section.schema !== dualDeepCrossoverSweepSchema ||
    typeof section.report_sha256 !== "string" ||
    !sha256Pattern.test(section.report_sha256) ||
    typeof section.source_file_sha256 !== "string" ||
    !sha256Pattern.test(section.source_file_sha256) ||
    section.shadow_only !== true ||
    section.unsigned_only !== true ||
    section.raw_signed_tx_present !== false ||
    section.broadcast_attempted !== false ||
    section.all_safety_invariants_passed !== true ||
    section.rpc_cost_usd_micros !== 0
  ) {
    return false;
  }
  if (
    !isPosSafeInt(section.block_number) ||
    typeof section.block_hash !== "string" ||
    !liveDepositRegimeLowerHash32Pattern.test(section.block_hash) ||
    section.block_hash === liveDepositRegimeZeroHash32 ||
    typeof section.sweep_capture_mode !== "string" ||
    !dualDeepCrossoverSweepCaptureModes.has(section.sweep_capture_mode) ||
    !isNonNegSafeInt(section.total_rpc_requests_used)
  ) {
    return false;
  }
  if (section.sweep_capture_mode === "offline_snapshots" && section.total_rpc_requests_used !== 0) {
    return false;
  }
  if (
    !isPosSafeInt(section.surge_count) ||
    section.surge_count < dualDeepCrossoverSweepMinSurges ||
    section.surge_count > dualDeepCrossoverSweepMaxSurges ||
    !isPosUintStr(section.min_surge_eth_wei) ||
    !isPosUintStr(section.max_surge_eth_wei) ||
    !isUintStr(section.effective_base_fee_wei) ||
    typeof section.concentrate_bribe_on_final_tx !== "boolean" ||
    typeof section.crossover_detected !== "boolean" ||
    typeof section.monotonic_crossover !== "boolean"
  ) {
    return false;
  }
  const minSurge = BigInt(section.min_surge_eth_wei);
  const maxSurge = BigInt(section.max_surge_eth_wei);
  const baseFee = BigInt(section.effective_base_fee_wei);
  if (
    minSurge > liveDepositRegimeUint256Max ||
    maxSurge > liveDepositRegimeUint256Max ||
    baseFee > liveDepositRegimeUint256Max ||
    minSurge >= maxSurge
  ) {
    return false;
  }
  let highSingle = null;
  if (section.highest_single_tx_surge_eth_wei !== null) {
    if (!isPosUintStr(section.highest_single_tx_surge_eth_wei)) return false;
    highSingle = BigInt(section.highest_single_tx_surge_eth_wei);
    if (highSingle < minSurge || highSingle > maxSurge) return false;
  }
  let lowDual = null;
  if (section.lowest_dual_2tx_surge_eth_wei !== null) {
    if (!isPosUintStr(section.lowest_dual_2tx_surge_eth_wei)) return false;
    lowDual = BigInt(section.lowest_dual_2tx_surge_eth_wei);
    if (lowDual < minSurge || lowDual > maxSurge) return false;
  }
  const expectedCrossover = highSingle !== null && lowDual !== null;
  if (section.crossover_detected !== expectedCrossover) return false;
  if (expectedCrossover) {
    if (highSingle === lowDual || section.monotonic_crossover !== (highSingle < lowDual)) {
      return false;
    }
  } else if (section.monotonic_crossover !== true) {
    return false;
  }
  if (!isSignedIntStr(section.max_dual_2tx_gain_wei)) return false;
  const maxGain = BigInt(section.max_dual_2tx_gain_wei);
  const absMaxGain = maxGain < 0n ? -maxGain : maxGain;
  if (absMaxGain > liveDepositRegimeUint256Max) return false;

  if (
    !isNonNegSafeInt(section.max_final_tx_bribe_share_bps) ||
    section.max_final_tx_bribe_share_bps > 10_000 ||
    typeof section.osaka_parity_evaluated !== "boolean" ||
    (section.osaka_drill_invocations !== 0 && section.osaka_drill_invocations !== 1) ||
    section.osaka_parity_evaluated !== (section.osaka_drill_invocations === 1)
  ) {
    return false;
  }
  if (!section.osaka_parity_evaluated) {
    if (section.all_osaka_winner_agreed !== null || section.max_osaka_drift_bps !== null) {
      return false;
    }
  } else if (
    typeof section.all_osaka_winner_agreed !== "boolean" ||
    !isNonNegSafeInt(section.max_osaka_drift_bps)
  ) {
    return false;
  }
  return true;
}

function isValidTriDeepCurveEval(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (hasUnlockedNestedAuthority(section)) return false;
  if (
    section.execution_eligible !== false ||
    section.release_permitted !== false ||
    section.promotion_evaluated !== false ||
    section.counts_toward_direct_5bps_gate !== false
  ) {
    return false;
  }
  if (!section.available) {
    return (
      Object.keys(section).every(key => triDeepCurveEvalSectionKeySet.has(key)) &&
      triDeepCurveEvalEmptyNonAuthFields.every(
        key => section[key] === null || section[key] === undefined,
      )
    );
  }
  if (!hasExactKeys(section, triDeepCurveEvalSectionKeys)) return false;
  if (
    section.status !== "verified" ||
    section.schema !== triDeepCurveEvalSchema ||
    typeof section.report_sha256 !== "string" ||
    !sha256Pattern.test(section.report_sha256) ||
    typeof section.eval_binding_sha256 !== "string" ||
    !sha256Pattern.test(section.eval_binding_sha256) ||
    typeof section.source_file_sha256 !== "string" ||
    !sha256Pattern.test(section.source_file_sha256) ||
    section.shadow_only !== true ||
    section.observation_only !== true ||
    section.rpc_cost_usd_micros !== 0
  ) {
    return false;
  }
  if (
    !isPosSafeInt(section.cl_probe_block_number) ||
    !isPosSafeInt(section.wsteth_pools_block_number) ||
    !isPosSafeInt(section.curve_venues_block_number) ||
    typeof section.same_block_all_three !== "boolean" ||
    !Number.isSafeInteger(section.block_drift_curve_vs_cl)
  ) {
    return false;
  }
  const sameBlockExpected =
    section.cl_probe_block_number === section.wsteth_pools_block_number &&
    section.cl_probe_block_number === section.curve_venues_block_number;
  if (section.same_block_all_three !== sameBlockExpected) return false;
  if (
    BigInt(section.block_drift_curve_vs_cl) !==
    BigInt(section.curve_venues_block_number) - BigInt(section.cl_probe_block_number)
  ) {
    return false;
  }
  if (
    typeof section.target_curve_pool_key !== "string" ||
    !curveVenuesProbeWstethPoolKeys.has(section.target_curve_pool_key)
  ) {
    return false;
  }
  if (
    !isPosSafeInt(section.total_cells) ||
    !isNonNegSafeInt(section.incumbent_win_count) ||
    !isNonNegSafeInt(section.candidate_b_win_count) ||
    !isNonNegSafeInt(section.candidate_c_win_count) ||
    !isNonNegSafeInt(section.none_profitable_count) ||
    !isNonNegSafeInt(section.cells_any_curve_beats_incumbent)
  ) {
    return false;
  }
  const winSum =
    BigInt(section.incumbent_win_count) +
    BigInt(section.candidate_b_win_count) +
    BigInt(section.candidate_c_win_count) +
    BigInt(section.none_profitable_count);
  if (winSum !== BigInt(section.total_cells)) return false;
  if (
    section.cells_any_curve_beats_incumbent > section.total_cells ||
    BigInt(section.cells_any_curve_beats_incumbent) >
      BigInt(section.candidate_b_win_count) + BigInt(section.candidate_c_win_count)
  ) {
    return false;
  }
  if (
    !isSignedIntStr(section.max_best_curve_gain_vs_incumbent_wei) ||
    !isSignedIntStr(section.max_shared_first_hop_marginal_slippage_wei) ||
    !isSignedIntStr(section.qualifying_max_c_unshared_potential_wei)
  ) {
    return false;
  }
  const maxGain = BigInt(section.max_best_curve_gain_vs_incumbent_wei);
  const absMaxGain = maxGain < 0n ? -maxGain : maxGain;
  const maxSlip = BigInt(section.max_shared_first_hop_marginal_slippage_wei);
  const absMaxSlip = maxSlip < 0n ? -maxSlip : maxSlip;
  const maxUnshared = BigInt(section.qualifying_max_c_unshared_potential_wei);
  const absMaxUnshared = maxUnshared < 0n ? -maxUnshared : maxUnshared;
  if (
    absMaxGain > liveDepositRegimeUint256Max ||
    absMaxSlip > liveDepositRegimeUint256Max ||
    absMaxUnshared > liveDepositRegimeUint256Max
  ) {
    return false;
  }
  if ((maxGain > 0n) !== (section.cells_any_curve_beats_incumbent > 0)) return false;

  if (section.max_best_curve_gain_bps_of_incumbent !== null) {
    if (
      !Number.isSafeInteger(section.max_best_curve_gain_bps_of_incumbent) ||
      section.max_best_curve_gain_bps_of_incumbent < -10_000
    ) {
      return false;
    }
    if (
      section.max_best_curve_gain_bps_of_incumbent > 0 &&
      section.cells_any_curve_beats_incumbent === 0
    ) {
      return false;
    }
  }

  if (
    typeof section.curve_adapter_contract_verdict !== "string" ||
    !triDeepCurveEvalVerdicts.has(section.curve_adapter_contract_verdict) ||
    !isNonNegSafeInt(section.eip170_executor_remaining_bytes) ||
    section.eip170_executor_remaining_bytes > triDeepCurveEvalEip170MaxBytes ||
    !Number.isSafeInteger(section.projected_post_adapter_margin_bytes) ||
    section.projected_post_adapter_margin_bytes >= section.eip170_executor_remaining_bytes ||
    section.eip170_executor_remaining_bytes - section.projected_post_adapter_margin_bytes >
      triDeepCurveEvalEip170MaxBytes
  ) {
    return false;
  }
  if (
    section.projected_post_adapter_margin_bytes < 0 &&
    section.curve_adapter_contract_verdict !== "keep_ekubo_univ4_2tx_only"
  ) {
    return false;
  }
  return true;
}

function isValidFluidWstethProbe(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (hasUnlockedNestedAuthority(section)) return false;
  if (
    section.execution_eligible !== false ||
    section.release_permitted !== false ||
    section.promotion_evaluated !== false ||
    section.counts_toward_direct_5bps_gate !== false
  ) {
    return false;
  }
  if (!section.available) {
    return (
      Object.keys(section).every(key => fluidWstethProbeSectionKeySet.has(key)) &&
      fluidWstethProbeEmptyNonAuthFields.every(
        key => section[key] === null || section[key] === undefined,
      )
    );
  }
  if (!hasExactKeys(section, fluidWstethProbeSectionKeys)) return false;
  if (
    section.status !== "verified" ||
    section.schema !== fluidWstethProbeSchema ||
    typeof section.report_sha256 !== "string" ||
    !sha256Pattern.test(section.report_sha256) ||
    typeof section.probe_binding_sha256 !== "string" ||
    !sha256Pattern.test(section.probe_binding_sha256) ||
    typeof section.source_file_sha256 !== "string" ||
    !sha256Pattern.test(section.source_file_sha256) ||
    section.shadow_only !== true ||
    section.observation_only !== true ||
    section.rpc_cost_usd_micros !== 0
  ) {
    return false;
  }
  if (
    !isPosSafeInt(section.block_number) ||
    typeof section.block_hash !== "string" ||
    !liveDepositRegimeLowerHash32Pattern.test(section.block_hash) ||
    section.block_hash === liveDepositRegimeZeroHash32 ||
    typeof section.capture_mode !== "string" ||
    !fluidWstethProbeCaptureModes.has(section.capture_mode) ||
    !isNonNegSafeInt(section.el_requests_used)
  ) {
    return false;
  }
  if (section.capture_mode === "offline_snapshot") {
    if (section.el_requests_used !== 0) return false;
  } else if (section.el_requests_used !== 2) {
    return false;
  }
  if (
    section.pool_key !== fluidWstethProbePoolKey ||
    section.pool_address !== fluidWstethProbePoolAddress ||
    !isNonNegSafeInt(section.fee_pips) ||
    section.fee_pips >= fluidWstethProbePipsScale ||
    !isUintStr(section.total_available_wsteth_wei) ||
    !isUintStr(section.total_available_eth_wei)
  ) {
    return false;
  }
  const totalWsteth = BigInt(section.total_available_wsteth_wei);
  const totalEth = BigInt(section.total_available_eth_wei);
  if (totalWsteth > liveDepositRegimeUint256Max || totalEth > liveDepositRegimeUint256Max) {
    return false;
  }
  if (
    !isPosSafeInt(section.ladder_count) ||
    section.ladder_count < fluidWstethProbeMinLadder ||
    section.ladder_count > fluidWstethProbeMaxLadder ||
    !isNonNegSafeInt(section.fluid_quotable_count) ||
    section.fluid_quotable_count > section.ladder_count ||
    typeof section.ekubo_baseline_available !== "boolean"
  ) {
    return false;
  }
  if (
    section.crossover_size_eth !== null &&
    (!isPosSafeInt(section.crossover_size_eth) ||
      section.crossover_size_eth > fluidWstethProbeMaxSizeEth)
  ) {
    return false;
  }
  if (
    section.crossover_size_gross_eth !== null &&
    (!isPosSafeInt(section.crossover_size_gross_eth) ||
      section.crossover_size_gross_eth > fluidWstethProbeMaxSizeEth)
  ) {
    return false;
  }
  if (!Array.isArray(section.ekubo_depth_cliff_sizes_eth)) return false;
  let prevCliff = 0;
  for (const item of section.ekubo_depth_cliff_sizes_eth) {
    if (!isPosSafeInt(item) || item > fluidWstethProbeMaxSizeEth || item <= prevCliff) {
      return false;
    }
    prevCliff = item;
  }
  if (section.ekubo_depth_cliff_sizes_eth.length > section.fluid_quotable_count) return false;

  if (
    section.max_size_fluid_price_impact_vs_1eth_millibps !== null &&
    (!Number.isSafeInteger(section.max_size_fluid_price_impact_vs_1eth_millibps) ||
      section.max_size_fluid_price_impact_vs_1eth_millibps < fluidWstethProbeImpactMin ||
      section.max_size_fluid_price_impact_vs_1eth_millibps > fluidWstethProbeImpactMax)
  ) {
    return false;
  }
  if (
    typeof section.first_hop_adapter_verdict !== "string" ||
    !fluidWstethProbeVerdicts.has(section.first_hop_adapter_verdict) ||
    section.eip170_executor_remaining_bytes !== fluidWstethProbeEip170MarginBytes
  ) {
    return false;
  }
  if (
    section.fluid_quotable_count === 0 &&
    (section.max_size_fluid_price_impact_vs_1eth_millibps !== null ||
      section.crossover_size_eth !== null ||
      section.crossover_size_gross_eth !== null ||
      section.ekubo_depth_cliff_sizes_eth.length > 0 ||
      section.first_hop_adapter_verdict !== "keep_ekubo_first_hop_only")
  ) {
    return false;
  }
  if (
    !section.ekubo_baseline_available &&
    (section.crossover_size_eth !== null ||
      section.crossover_size_gross_eth !== null ||
      section.ekubo_depth_cliff_sizes_eth.length > 0 ||
      section.first_hop_adapter_verdict !== "keep_ekubo_first_hop_only")
  ) {
    return false;
  }
  if (
    section.crossover_size_eth !== null &&
    (section.crossover_size_gross_eth === null ||
      section.crossover_size_gross_eth > section.crossover_size_eth)
  ) {
    return false;
  }
  if (
    section.ekubo_depth_cliff_sizes_eth.length > 0 &&
    (section.crossover_size_gross_eth === null ||
      section.crossover_size_gross_eth > section.ekubo_depth_cliff_sizes_eth[0])
  ) {
    return false;
  }
  if (
    section.crossover_size_eth === null &&
    section.first_hop_adapter_verdict !== "keep_ekubo_first_hop_only"
  ) {
    return false;
  }
  if (
    section.first_hop_adapter_verdict !== "keep_ekubo_first_hop_only" &&
    totalWsteth === 0n
  ) {
    return false;
  }
  return true;
}

function isValidTriDeepFluidDisjoint(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (hasUnlockedNestedAuthority(section)) return false;
  if (
    section.execution_eligible !== false ||
    section.release_permitted !== false ||
    section.promotion_evaluated !== false ||
    section.counts_toward_direct_5bps_gate !== false
  ) {
    return false;
  }
  if (!section.available) {
    return (
      Object.keys(section).every(key => triDeepFluidDisjointSectionKeySet.has(key)) &&
      triDeepFluidDisjointEmptyNonAuthFields.every(
        key => section[key] === null || section[key] === undefined,
      )
    );
  }
  if (!hasExactKeys(section, triDeepFluidDisjointSectionKeys)) return false;
  if (
    section.status !== "verified" ||
    section.schema !== triDeepFluidDisjointSchema ||
    typeof section.report_sha256 !== "string" ||
    !sha256Pattern.test(section.report_sha256) ||
    typeof section.eval_binding_sha256 !== "string" ||
    !sha256Pattern.test(section.eval_binding_sha256) ||
    typeof section.source_file_sha256 !== "string" ||
    !sha256Pattern.test(section.source_file_sha256) ||
    section.shadow_only !== true ||
    section.observation_only !== true ||
    section.rpc_cost_usd_micros !== 0
  ) {
    return false;
  }
  if (
    typeof section.capture_mode !== "string" ||
    !triDeepFluidDisjointCaptureModes.has(section.capture_mode) ||
    !isNonNegSafeInt(section.rpc_requests_used) ||
    !isPosSafeInt(section.cl_probe_block_number) ||
    typeof section.same_block_all_four !== "boolean" ||
    !isNonNegSafeInt(section.max_block_drift)
  ) {
    return false;
  }
  if (section.capture_mode === "offline_four_artifacts") {
    if (section.rpc_requests_used !== 0) return false;
  } else {
    if (
      section.rpc_requests_used < 1 ||
      section.same_block_all_four !== true ||
      section.max_block_drift !== 0
    ) {
      return false;
    }
  }
  if (section.same_block_all_four !== (section.max_block_drift === 0)) return false;
  if (
    section.candidate_d_disjoint_pools_verified !== true ||
    section.candidate_d_unique_pool_count !== 5 ||
    section.candidate_d_shared_pool_count !== 0
  ) {
    return false;
  }
  if (
    !isPosSafeInt(section.total_cells) ||
    !isNonNegSafeInt(section.incumbent_win_count) ||
    !isNonNegSafeInt(section.candidate_b_win_count) ||
    !isNonNegSafeInt(section.candidate_c_win_count) ||
    !isNonNegSafeInt(section.candidate_d_win_count) ||
    !isNonNegSafeInt(section.none_profitable_count) ||
    !isNonNegSafeInt(section.cells_candidate_d_beats_incumbent) ||
    !isNonNegSafeInt(section.cells_candidate_d_beats_candidate_c)
  ) {
    return false;
  }
  const winSum =
    BigInt(section.incumbent_win_count) +
    BigInt(section.candidate_b_win_count) +
    BigInt(section.candidate_c_win_count) +
    BigInt(section.candidate_d_win_count) +
    BigInt(section.none_profitable_count);
  if (winSum !== BigInt(section.total_cells)) return false;
  if (
    BigInt(section.cells_candidate_d_beats_incumbent) >
      BigInt(section.candidate_b_win_count) +
        BigInt(section.candidate_c_win_count) +
        BigInt(section.candidate_d_win_count) ||
    BigInt(section.cells_candidate_d_beats_candidate_c) >
      BigInt(section.incumbent_win_count) +
        BigInt(section.candidate_b_win_count) +
        BigInt(section.candidate_d_win_count)
  ) {
    return false;
  }
  if (
    !isSignedIntStr(section.max_candidate_d_gain_vs_incumbent_wei) ||
    !isSignedIntStr(section.max_candidate_d_gain_vs_candidate_c_wei) ||
    !isSignedIntStr(section.max_shared_first_hop_slippage_wei)
  ) {
    return false;
  }
  const maxDInc = BigInt(section.max_candidate_d_gain_vs_incumbent_wei);
  const absMaxDInc = maxDInc < 0n ? -maxDInc : maxDInc;
  const maxDC = BigInt(section.max_candidate_d_gain_vs_candidate_c_wei);
  const absMaxDC = maxDC < 0n ? -maxDC : maxDC;
  const maxSlip = BigInt(section.max_shared_first_hop_slippage_wei);
  const absMaxSlip = maxSlip < 0n ? -maxSlip : maxSlip;
  if (
    absMaxDInc > liveDepositRegimeUint256Max ||
    absMaxDC > liveDepositRegimeUint256Max ||
    absMaxSlip > liveDepositRegimeUint256Max
  ) {
    return false;
  }
  if ((maxDInc > 0n) !== (section.cells_candidate_d_beats_incumbent > 0)) return false;
  if ((maxDC > 0n) !== (section.cells_candidate_d_beats_candidate_c > 0)) return false;
  if (section.candidate_d_win_count > 0 && (maxDInc < 0n || maxDC < 0n)) return false;

  if (section.max_candidate_d_gain_vs_incumbent_bps !== null) {
    if (
      !Number.isSafeInteger(section.max_candidate_d_gain_vs_incumbent_bps) ||
      section.max_candidate_d_gain_vs_incumbent_bps < -10_000
    ) {
      return false;
    }
    if (
      section.max_candidate_d_gain_vs_incumbent_bps > 0 &&
      section.cells_candidate_d_beats_incumbent === 0
    ) {
      return false;
    }
  }

  if (
    typeof section.eip170_architecture_verdict !== "string" ||
    !triDeepFluidDisjointVerdicts.has(section.eip170_architecture_verdict) ||
    !Number.isSafeInteger(section.monolithic_post_margin_bytes) ||
    section.monolithic_post_margin_bytes < -2 * triDeepFluidDisjointEip170MaxBytes ||
    section.monolithic_post_margin_bytes > triDeepFluidDisjointEip170MaxBytes - 2 ||
    !Number.isSafeInteger(section.companion_post_margin_bytes) ||
    section.companion_post_margin_bytes < 1 - triDeepFluidDisjointEip170MaxBytes ||
    section.companion_post_margin_bytes > triDeepFluidDisjointEip170MaxBytes - 1
  ) {
    return false;
  }
  if (
    section.monolithic_post_margin_bytes < 0 &&
    section.eip170_architecture_verdict === "evaluate_monolithic_if_margin_expanded"
  ) {
    return false;
  }
  if (
    section.companion_post_margin_bytes < 0 &&
    section.eip170_architecture_verdict === "evaluate_companion_tx3_fluid_curve_executor"
  ) {
    return false;
  }
  if (
    section.eip170_architecture_verdict === "evaluate_monolithic_if_margin_expanded" &&
    (section.cells_candidate_d_beats_candidate_c === 0 ||
      section.cells_candidate_d_beats_incumbent === 0)
  ) {
    return false;
  }
  if (
    section.none_profitable_count === section.total_cells &&
    section.eip170_architecture_verdict !== "keep_dual_deep_2tx_only"
  ) {
    return false;
  }
  return true;
}

function isValidTriDeep3TxShadowBundle(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (hasUnlockedNestedAuthority(section)) return false;
  if (
    section.execution_eligible !== false ||
    section.release_permitted !== false ||
    section.promotion_evaluated !== false ||
    section.counts_toward_direct_5bps_gate !== false
  ) {
    return false;
  }
  if (!section.available) {
    return (
      Object.keys(section).every(key => triDeep3TxShadowBundleSectionKeySet.has(key)) &&
      triDeep3TxShadowBundleEmptyNonAuthFields.every(
        key => section[key] === null || section[key] === undefined,
      )
    );
  }
  if (!hasExactKeys(section, triDeep3TxShadowBundleSectionKeys)) return false;
  if (
    section.status !== "verified" ||
    section.schema !== triDeep3TxShadowBundleSchema ||
    typeof section.report_sha256 !== "string" ||
    !sha256Pattern.test(section.report_sha256) ||
    typeof section.spec_sha256 !== "string" ||
    !sha256Pattern.test(section.spec_sha256) ||
    typeof section.source_file_sha256 !== "string" ||
    !sha256Pattern.test(section.source_file_sha256) ||
    section.shadow_only !== true ||
    section.observation_only !== true ||
    section.unsigned_only !== true ||
    section.raw_signed_tx_present !== false ||
    section.broadcast_attempted !== false ||
    section.rpc_cost_usd_micros !== 0
  ) {
    return false;
  }
  if (
    typeof section.architecture_mode !== "string" ||
    !triDeep3TxArchModes.has(section.architecture_mode) ||
    typeof section.bribe_policy !== "string" ||
    !triDeep3TxBribePolicies.has(section.bribe_policy) ||
    !isPosSafeInt(section.builder_count) ||
    section.builder_count > triDeep3TxMaxBuilders ||
    section.tx_count !== 3 ||
    typeof section.all_legs_pool_disjoint !== "boolean" ||
    !isNonNegSafeInt(section.unique_pool_count) ||
    !isNonNegSafeInt(section.pool_overlap_count) ||
    section.self_bid_collisions_admitted !== 0 ||
    section.sequential_depletion_accounted !== true
  ) {
    return false;
  }
  if (section.architecture_mode === "tri_deep_fluid_disjoint_3tx") {
    if (
      section.all_legs_pool_disjoint !== true ||
      section.unique_pool_count !== 5 ||
      section.pool_overlap_count !== 0 ||
      !isSignedIntStr(section.fluid_disjoint_net_gain_vs_shared_wei)
    ) {
      return false;
    }
    const fg = BigInt(section.fluid_disjoint_net_gain_vs_shared_wei);
    const absFg = fg < 0n ? -fg : fg;
    if (absFg > liveDepositRegimeUint256Max) return false;
  } else {
    if (
      section.all_legs_pool_disjoint !== false ||
      section.unique_pool_count !== 4 ||
      section.pool_overlap_count !== 1 ||
      section.fluid_disjoint_net_gain_vs_shared_wei !== null
    ) {
      return false;
    }
  }
  if (
    !isUintStr(section.combined_net_before_bribe_wei) ||
    !isUintStr(section.total_policy_bribe_wei) ||
    !isUintStr(section.combined_net_profit_after_bribe_wei)
  ) {
    return false;
  }
  const netPre = BigInt(section.combined_net_before_bribe_wei);
  const bribeWei = BigInt(section.total_policy_bribe_wei);
  const netPost = BigInt(section.combined_net_profit_after_bribe_wei);
  if (
    netPre > liveDepositRegimeUint256Max ||
    bribeWei > liveDepositRegimeUint256Max ||
    netPost > liveDepositRegimeUint256Max ||
    netPre !== bribeWei + netPost
  ) {
    return false;
  }
  if (
    !isNonNegSafeInt(section.final_tx3_bribe_share_bps) ||
    section.final_tx3_bribe_share_bps > 10_000 ||
    !isNonNegSafeInt(section.bribe_concentration_lift_bps) ||
    section.bribe_concentration_lift_bps > 10_000
  ) {
    return false;
  }
  if (
    bribeWei === 0n &&
    (section.final_tx3_bribe_share_bps !== 0 || section.bribe_concentration_lift_bps !== 0)
  ) {
    return false;
  }
  if (
    section.bribe_policy === "reverse_waterfall_final_tx" &&
    section.final_tx3_bribe_share_bps < section.bribe_concentration_lift_bps
  ) {
    return false;
  }
  if (
    section.bribe_policy === "proportional_net_profit" &&
    section.final_tx3_bribe_share_bps + section.bribe_concentration_lift_bps > 10_000
  ) {
    return false;
  }
  if (!isPosSafeInt(section.total_gas_used) || section.total_gas_used < 3) {
    return false;
  }
  return true;
}

function isValidTriDeepFluidMonitor(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (hasUnlockedNestedAuthority(section)) return false;
  if (
    section.execution_eligible !== false ||
    section.release_permitted !== false ||
    section.promotion_evaluated !== false ||
    section.counts_toward_direct_5bps_gate !== false
  ) {
    return false;
  }
  if (!section.available) {
    return (
      Object.keys(section).every(key => triDeepFluidMonitorSectionKeySet.has(key)) &&
      triDeepFluidMonitorEmptyNonAuthFields.every(
        key => section[key] === null || section[key] === undefined,
      )
    );
  }
  if (!hasExactKeys(section, triDeepFluidMonitorSectionKeys)) return false;
  if (
    section.status !== "verified" ||
    section.schema !== triDeepFluidMonitorSchema ||
    typeof section.report_sha256 !== "string" ||
    !sha256Pattern.test(section.report_sha256) ||
    typeof section.monitor_binding_sha256 !== "string" ||
    !sha256Pattern.test(section.monitor_binding_sha256) ||
    typeof section.source_file_sha256 !== "string" ||
    !sha256Pattern.test(section.source_file_sha256) ||
    section.shadow_only !== true ||
    section.observation_only !== true ||
    section.rpc_cost_usd_micros !== 0
  ) {
    return false;
  }
  if (
    typeof section.monitor_capture_mode !== "string" ||
    !triDeepFluidMonitorCaptureModes.has(section.monitor_capture_mode) ||
    !isNonNegSafeInt(section.total_monitor_rpc_requests_used) ||
    !isPosSafeInt(section.sample_count) ||
    section.sample_count < triDeepFluidMonitorMinSamples ||
    section.sample_count > triDeepFluidMonitorMaxSamples ||
    !isNonNegSafeInt(section.same_block_sample_count) ||
    !isNonNegSafeInt(section.cross_block_sample_count) ||
    BigInt(section.same_block_sample_count) + BigInt(section.cross_block_sample_count) !==
      BigInt(section.sample_count)
  ) {
    return false;
  }
  if (
    !isPosSafeInt(section.first_block_number) ||
    !isPosSafeInt(section.last_block_number) ||
    !isNonNegSafeInt(section.block_span) ||
    BigInt(section.last_block_number) < BigInt(section.first_block_number) ||
    BigInt(section.last_block_number) - BigInt(section.first_block_number) !==
      BigInt(section.block_span) ||
    !isNonNegSafeInt(section.max_observed_block_drift) ||
    typeof section.all_same_block_all_four !== "boolean"
  ) {
    return false;
  }
  if (section.cross_block_sample_count === 0 && section.max_observed_block_drift !== 0) {
    return false;
  }
  if (
    section.all_same_block_all_four !==
    (section.cross_block_sample_count === 0 && section.max_observed_block_drift === 0)
  ) {
    return false;
  }
  if (section.monitor_capture_mode === "offline_eval_reports") {
    if (section.total_monitor_rpc_requests_used !== 0) return false;
  } else if (section.monitor_capture_mode === "live_multi_block") {
    if (
      section.total_monitor_rpc_requests_used < 1 ||
      section.cross_block_sample_count !== 0 ||
      section.max_observed_block_drift !== 0 ||
      section.all_same_block_all_four !== true ||
      BigInt(section.block_span) < BigInt(section.sample_count - 1)
    ) {
      return false;
    }
  } else if (section.monitor_capture_mode === "mixed_offline_and_live") {
    if (
      section.total_monitor_rpc_requests_used < 1 ||
      section.sample_count < 2 ||
      section.same_block_sample_count < 1
    ) {
      return false;
    }
  }
  if (
    !isNonNegSafeInt(section.monolithic_curve_only_same_block_count) ||
    !isNonNegSafeInt(section.monolithic_curve_only_same_block_rate_bps) ||
    section.monolithic_curve_only_same_block_rate_bps > 10_000 ||
    !isNonNegSafeInt(section.companion_tx3_same_block_count) ||
    !isNonNegSafeInt(section.companion_tx3_same_block_rate_bps) ||
    section.companion_tx3_same_block_rate_bps > 10_000 ||
    !isNonNegSafeInt(section.ekubo_hit_tick_cap_same_block_count) ||
    !isNonNegSafeInt(section.ekubo_hit_tick_cap_same_block_rate_bps) ||
    section.ekubo_hit_tick_cap_same_block_rate_bps > 10_000 ||
    !isNonNegSafeInt(section.samples_candidate_d_beats_c_count) ||
    !isNonNegSafeInt(section.samples_candidate_d_beats_c_rate_bps) ||
    section.samples_candidate_d_beats_c_rate_bps > 10_000
  ) {
    return false;
  }
  if (
    BigInt(section.monolithic_curve_only_same_block_count) +
      BigInt(section.companion_tx3_same_block_count) >
      BigInt(section.same_block_sample_count) ||
    section.ekubo_hit_tick_cap_same_block_count > section.same_block_sample_count ||
    section.samples_candidate_d_beats_c_count > section.sample_count
  ) {
    return false;
  }
  const rateBps = (count, denom) =>
    denom === 0 ? 0n : (BigInt(count) * 10_000n) / BigInt(denom);
  if (
    BigInt(section.monolithic_curve_only_same_block_rate_bps) !==
      rateBps(section.monolithic_curve_only_same_block_count, section.same_block_sample_count) ||
    BigInt(section.companion_tx3_same_block_rate_bps) !==
      rateBps(section.companion_tx3_same_block_count, section.same_block_sample_count) ||
    BigInt(section.ekubo_hit_tick_cap_same_block_rate_bps) !==
      rateBps(section.ekubo_hit_tick_cap_same_block_count, section.same_block_sample_count) ||
    BigInt(section.samples_candidate_d_beats_c_rate_bps) !==
      rateBps(section.samples_candidate_d_beats_c_count, section.sample_count)
  ) {
    return false;
  }
  if (
    typeof section.rolling_architecture_recommendation !== "string" ||
    !triDeepFluidMonitorRecommendations.has(section.rolling_architecture_recommendation)
  ) {
    return false;
  }
  const rec = section.rolling_architecture_recommendation;
  if (
    section.same_block_sample_count === 0 &&
    rec !== "insufficient_samples_continue_shadow"
  ) {
    return false;
  }
  if (
    rec === "prioritize_companion_tx3_fluid_curve_executor" &&
    section.companion_tx3_same_block_count === 0 &&
    section.ekubo_hit_tick_cap_same_block_count === 0
  ) {
    return false;
  }
  if (
    rec === "prioritize_monolithic_curve_only_first" &&
    section.monolithic_curve_only_same_block_count + section.companion_tx3_same_block_count === 0
  ) {
    return false;
  }
  if (
    (section.companion_tx3_same_block_rate_bps === 10_000 ||
      section.ekubo_hit_tick_cap_same_block_rate_bps === 10_000) &&
    rec !== "insufficient_samples_continue_shadow" &&
    rec !== "prioritize_companion_tx3_fluid_curve_executor"
  ) {
    return false;
  }
  if (
    section.monolithic_curve_only_same_block_rate_bps +
      section.companion_tx3_same_block_rate_bps >=
      10_000 &&
    rec === "hold_dual_deep_2tx_incumbent"
  ) {
    return false;
  }
  if (
    !isUintStr(section.ekubo_capacity_median_wsteth_wei) ||
    !isUintStr(section.fluid_available_median_wsteth_wei) ||
    !isUintStr(section.curve_reth_reserve_median_wei) ||
    !isSignedIntStr(section.candidate_c_gain_median_wei) ||
    !isSignedIntStr(section.candidate_d_gain_median_wei) ||
    !isSignedIntStr(section.candidate_d_vs_c_gain_median_wei)
  ) {
    return false;
  }
  const ekMed = BigInt(section.ekubo_capacity_median_wsteth_wei);
  const flMed = BigInt(section.fluid_available_median_wsteth_wei);
  const cvMed = BigInt(section.curve_reth_reserve_median_wei);
  const cMed = BigInt(section.candidate_c_gain_median_wei);
  const dMed = BigInt(section.candidate_d_gain_median_wei);
  const dVsCMed = BigInt(section.candidate_d_vs_c_gain_median_wei);
  const absC = cMed < 0n ? -cMed : cMed;
  const absD = dMed < 0n ? -dMed : dMed;
  const absDVsC = dVsCMed < 0n ? -dVsCMed : dVsCMed;
  if (
    ekMed > liveDepositRegimeUint256Max ||
    flMed > liveDepositRegimeUint256Max ||
    cvMed > liveDepositRegimeUint256Max ||
    absC > liveDepositRegimeUint256Max ||
    absD > liveDepositRegimeUint256Max ||
    absDVsC > liveDepositRegimeUint256Max
  ) {
    return false;
  }
  const neededForPosMedian = BigInt(section.sample_count) / 2n + 1n;
  if ((dVsCMed > 0n) !== (BigInt(section.samples_candidate_d_beats_c_count) >= neededForPosMedian)) {
    return false;
  }
  return true;
}

function isValidCurveOsakaGasDrill(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (hasUnlockedNestedAuthority(section)) return false;
  if (
    section.execution_eligible !== false ||
    section.release_permitted !== false ||
    section.promotion_evaluated !== false ||
    section.counts_toward_direct_5bps_gate !== false
  ) {
    return false;
  }
  if (!section.available) {
    return (
      Object.keys(section).every(key => curveOsakaGasDrillSectionKeySet.has(key)) &&
      curveOsakaGasDrillEmptyNonAuthFields.every(
        key => section[key] === null || section[key] === undefined,
      )
    );
  }
  if (!hasExactKeys(section, curveOsakaGasDrillSectionKeys)) return false;
  if (
    section.status !== "verified" ||
    section.schema !== curveOsakaGasDrillSchema ||
    typeof section.report_sha256 !== "string" ||
    !sha256Pattern.test(section.report_sha256) ||
    typeof section.source_file_sha256 !== "string" ||
    !sha256Pattern.test(section.source_file_sha256) ||
    section.shadow_only !== true ||
    section.observation_only !== true ||
    section.local_fork_only !== true ||
    section.rpc_cost_usd_micros !== 0
  ) {
    return false;
  }
  if (
    typeof section.capture_mode !== "string" ||
    !curveOsakaGasDrillCaptureModes.has(section.capture_mode) ||
    !isPosSafeInt(section.fork_block_number) ||
    typeof section.fork_block_hash !== "string" ||
    !lowerHash32Pattern.test(section.fork_block_hash) ||
    section.fork_block_hash === curveOsakaGasDrillZeroHash32 ||
    typeof section.hardfork !== "string" ||
    !curveOsakaGasDrillHardforks.has(section.hardfork)
  ) {
    return false;
  }
  if (
    !isPosSafeInt(section.size_count) ||
    section.size_count < curveOsakaGasDrillMinSizes ||
    section.size_count > curveOsakaGasDrillMaxSizes ||
    !isPosSafeInt(section.executed_size_count) ||
    !isNonNegSafeInt(section.failed_size_count) ||
    BigInt(section.executed_size_count) + BigInt(section.failed_size_count) !==
      BigInt(section.size_count) ||
    typeof section.all_sizes_executed !== "boolean" ||
    section.all_sizes_executed !==
      (section.failed_size_count === 0 && section.executed_size_count === section.size_count)
  ) {
    return false;
  }
  if (
    typeof section.all_exact_0wei_parity !== "boolean" ||
    typeof section.all_within_1bps_parity !== "boolean" ||
    typeof section.all_burn_eth_parity_0wei !== "boolean" ||
    (section.all_probe_get_dy_match_0wei !== null &&
      typeof section.all_probe_get_dy_match_0wei !== "boolean") ||
    (section.all_offline_lower_bound_conservative !== null &&
      typeof section.all_offline_lower_bound_conservative !== "boolean")
  ) {
    return false;
  }
  if (
    !isUintStr(section.max_abs_evm_vs_get_dy_drift_wei) ||
    !isNonNegSafeInt(section.max_evm_vs_get_dy_drift_bps)
  ) {
    return false;
  }
  const maxDriftWei = BigInt(section.max_abs_evm_vs_get_dy_drift_wei);
  const maxDriftBps = BigInt(section.max_evm_vs_get_dy_drift_bps);
  if (maxDriftWei > liveDepositRegimeUint256Max) return false;
  if ((maxDriftWei === 0n) !== (maxDriftBps === 0n)) return false;
  if (section.all_exact_0wei_parity !== (maxDriftWei === 0n && maxDriftBps === 0n)) return false;
  if (section.all_within_1bps_parity !== (maxDriftBps <= curveOsakaGasDrillParityTolBps)) {
    return false;
  }
  if (
    !isPosSafeInt(section.median_curve_exchange_gas) ||
    !isPosSafeInt(section.max_curve_exchange_gas) ||
    !isPosSafeInt(section.median_reth_burn_gas) ||
    !isNonNegSafeInt(section.ekubo_first_hop_overhead_gas) ||
    !isPosSafeInt(section.median_calibrated_curve_tx_total_gas) ||
    !isPosSafeInt(section.max_calibrated_curve_tx_total_gas) ||
    !isPosSafeInt(section.conservative_baseline_gas) ||
    !isPosSafeInt(section.recommended_calibrated_curve_tx_base_gas) ||
    !Number.isSafeInteger(section.delta_vs_470k_gas)
  ) {
    return false;
  }
  const medEx = BigInt(section.median_curve_exchange_gas);
  const maxEx = BigInt(section.max_curve_exchange_gas);
  const medBurn = BigInt(section.median_reth_burn_gas);
  const overhead = BigInt(section.ekubo_first_hop_overhead_gas);
  const medCal = BigInt(section.median_calibrated_curve_tx_total_gas);
  const maxCal = BigInt(section.max_calibrated_curve_tx_total_gas);
  const baseline = BigInt(section.conservative_baseline_gas);
  const recGas = BigInt(section.recommended_calibrated_curve_tx_base_gas);
  const deltaGas = BigInt(section.delta_vs_470k_gas);
  if (
    medEx < curveOsakaGasDrillMinReceiptGas ||
    medEx > curveOsakaGasDrillMaxReceiptGas ||
    maxEx < medEx ||
    maxEx > curveOsakaGasDrillMaxReceiptGas ||
    medBurn < curveOsakaGasDrillMinReceiptGas ||
    medBurn > curveOsakaGasDrillMaxReceiptGas ||
    overhead > curveOsakaGasDrillMaxOverheadGas
  ) {
    return false;
  }
  const minCalPossible = overhead + 2n * curveOsakaGasDrillMinReceiptGas;
  const minMaxCal = overhead + maxEx + curveOsakaGasDrillMinReceiptGas;
  const maxMaxCal = overhead + maxEx + curveOsakaGasDrillMaxReceiptGas;
  if (medCal < minCalPossible || maxCal < medCal || maxCal < minMaxCal || maxCal > maxMaxCal) {
    return false;
  }
  if (
    section.executed_size_count === 1 &&
    (maxEx !== medEx || maxCal !== medCal || maxCal !== overhead + medEx + medBurn)
  ) {
    return false;
  }
  if (baseline !== curveOsakaGasDrillBaselineGas) return false;
  const expRecGas =
    ((maxCal + curveOsakaGasDrillBufferStep - 1n) / curveOsakaGasDrillBufferStep) *
    curveOsakaGasDrillBufferStep;
  if (recGas !== expRecGas) return false;
  if (deltaGas !== recGas - baseline) return false;
  const expVerdict =
    recGas < baseline
      ? "conservative_470k_has_headroom"
      : recGas === baseline
        ? "conservative_470k_calibrated_exact"
        : "raise_gas_assumption_above_470k";
  if (
    typeof section.gas_calibration_verdict !== "string" ||
    !curveOsakaGasDrillVerdicts.has(section.gas_calibration_verdict) ||
    section.gas_calibration_verdict !== expVerdict
  ) {
    return false;
  }
  return true;
}

function isValidCurveAdapterEip170Audit(section) {
  if (!isWaveNonAuthority(section) || hasNonIntegerNumber(section)) return false;
  if (hasUnlockedNestedAuthority(section)) return false;
  if (
    section.execution_eligible !== false ||
    section.release_permitted !== false ||
    section.promotion_evaluated !== false ||
    section.counts_toward_direct_5bps_gate !== false
  ) {
    return false;
  }
  if (!section.available) {
    return (
      Object.keys(section).every(key => curveAdapterEip170AuditSectionKeySet.has(key)) &&
      curveAdapterEip170AuditEmptyNonAuthFields.every(
        key => section[key] === null || section[key] === undefined,
      )
    );
  }
  if (!hasExactKeys(section, curveAdapterEip170AuditSectionKeys)) return false;
  if (
    section.status !== "verified" ||
    section.schema !== curveAdapterEip170AuditSchema ||
    typeof section.report_sha256 !== "string" ||
    !sha256Pattern.test(section.report_sha256) ||
    typeof section.source_file_sha256 !== "string" ||
    !sha256Pattern.test(section.source_file_sha256) ||
    section.contract_modified !== false ||
    section.rpc_requests_used !== 0 ||
    section.rpc_cost_usd_micros !== 0 ||
    section.shadow_only !== true ||
    section.observation_only !== true
  ) {
    return false;
  }
  if (
    !isPosSafeInt(section.runtime_bytecode_bytes) ||
    !isPosSafeInt(section.eip170_limit_bytes) ||
    !Number.isSafeInteger(section.remaining_eip170_margin_bytes) ||
    typeof section.within_eip170_limit !== "boolean" ||
    !isPosSafeInt(section.creation_bytecode_bytes) ||
    !isPosSafeInt(section.eip3860_initcode_limit_bytes) ||
    !Number.isSafeInteger(section.remaining_eip3860_margin_bytes) ||
    typeof section.within_eip3860_limit !== "boolean" ||
    typeof section.runtime_bytecode_keccak256 !== "string" ||
    !lowerHash32Pattern.test(section.runtime_bytecode_keccak256)
  ) {
    return false;
  }
  const rtBytes = BigInt(section.runtime_bytecode_bytes);
  const lim170 = BigInt(section.eip170_limit_bytes);
  const rem170 = BigInt(section.remaining_eip170_margin_bytes);
  const crBytes = BigInt(section.creation_bytecode_bytes);
  const lim3860 = BigInt(section.eip3860_initcode_limit_bytes);
  const rem3860 = BigInt(section.remaining_eip3860_margin_bytes);
  if (
    lim170 !== curveAdapterEip170LimitBytes ||
    rem170 !== lim170 - rtBytes ||
    section.within_eip170_limit !== (rem170 >= 0n) ||
    lim3860 !== curveAdapterEip3860LimitBytes ||
    rem3860 !== lim3860 - crBytes ||
    section.within_eip3860_limit !== (rem3860 >= 0n)
  ) {
    return false;
  }
  if (
    !isPosSafeInt(section.estimated_curve_adapter_bytes) ||
    !isNonNegSafeInt(section.safe_margin_floor_bytes) ||
    !isPosSafeInt(section.projected_runtime_bytes) ||
    !Number.isSafeInteger(section.projected_remaining_margin_bytes) ||
    typeof section.fits_within_eip170_safely !== "boolean"
  ) {
    return false;
  }
  const estAdapter = BigInt(section.estimated_curve_adapter_bytes);
  const safeFloor = BigInt(section.safe_margin_floor_bytes);
  const projRt = BigInt(section.projected_runtime_bytes);
  const projRem = BigInt(section.projected_remaining_margin_bytes);
  if (
    estAdapter < curveAdapterMinComponentBytes ||
    estAdapter > curveAdapterMaxBudgetBytes ||
    safeFloor > curveAdapterEip170LimitBytes ||
    projRt !== rtBytes + estAdapter ||
    projRem !== lim170 - projRt ||
    section.fits_within_eip170_safely !== (projRem >= safeFloor)
  ) {
    return false;
  }
  if (
    section.selector_hex !== curveAdapterSelectorHex ||
    !isPosSafeInt(section.packed_calldata_bytes) ||
    BigInt(section.packed_calldata_bytes) !== curveAdapterPackedCalldataBytes ||
    !isPosSafeInt(section.calldata_bytes_saved_vs_standard_abi) ||
    BigInt(section.calldata_bytes_saved_vs_standard_abi) !== curveAdapterCalldataBytesSaved ||
    section.selector_non_collision_verified !== true ||
    !isPosSafeInt(section.eip2028_calldata_gas) ||
    !isPosSafeInt(section.eip7623_calldata_floor_gas)
  ) {
    return false;
  }
  const eip2028Gas = BigInt(section.eip2028_calldata_gas);
  const eip7623Floor = BigInt(section.eip7623_calldata_floor_gas);
  if (eip2028Gas % 4n !== 0n) return false;
  const tokens = eip2028Gas / 4n;
  if (
    tokens < curveAdapterPackedCalldataBytes ||
    tokens > curveAdapterPackedCalldataBytes * 4n ||
    (tokens - curveAdapterPackedCalldataBytes) % 3n !== 0n ||
    eip7623Floor !== tokens * 10n
  ) {
    return false;
  }
  if (
    typeof section.monitor_provided !== "boolean" ||
    typeof section.monitor_verified !== "boolean" ||
    section.monitor_verified !== section.monitor_provided
  ) {
    return false;
  }
  if (section.monitor_provided) {
    if (
      typeof section.monitor_report_sha256 !== "string" ||
      !sha256Pattern.test(section.monitor_report_sha256)
    ) {
      return false;
    }
  } else if (section.monitor_report_sha256 !== null) {
    return false;
  }
  if (section.safety_invariants_all_passed !== true) return false;
  const readiness = section.contract_prototype_readiness;
  const reason = section.readiness_reason;
  if (
    typeof readiness !== "string" ||
    !curveAdapterValidReadiness.has(readiness) ||
    typeof reason !== "string" ||
    !curveAdapterValidReasons.has(reason)
  ) {
    return false;
  }
  if (!section.fits_within_eip170_safely) {
    if (
      readiness !== "defer_to_companion_tx3_design" ||
      reason !== "eip170_safe_margin_floor_breached"
    ) {
      return false;
    }
  } else if (!section.monitor_provided) {
    if (
      readiness !== "hold_pending_multiblock_evidence" ||
      reason !== "monitor_report_absent"
    ) {
      return false;
    }
  } else if (readiness === "ready_for_isolated_anvil_prototype") {
    if (reason !== "eip170_safe_headroom_and_multiblock_monolithic_curve_consensus") {
      return false;
    }
  } else if (readiness === "defer_to_companion_tx3_design") {
    if (reason !== "monitor_recommends_companion_tx3_fluid_curve_executor") {
      return false;
    }
  } else if (!curveAdapterHoldMonitorReasons.has(reason)) {
    return false;
  }
  return true;
}

function waveSectionsAgree(summary, engines, rethBurn) {
  const specs = [
    ["reth_minipool_oracle", isValidMinipoolOracle],
    ["reth_wsteth_forward", isValidWstethForward],
    ["reth_route_arbiter", isValidRouteArbiter],
    ["opportunity_lifecycle", isValidOpportunityLifecycle],
    ["reth_campaign_attribution", isValidCampaignAttribution],
    ["reth_campaign_closeout", isValidCampaignCloseout],
    ["reth_inflow_backtest", isValidInflowBacktest],
    ["reth_deposit_probe", isValidDepositProbe],
    ["reth_minipool_scan", isValidMinipoolScan],
    ["reth_eip4895_probe", isValidEip4895Probe],
    ["reth_inflow_taxonomy", isValidInflowTaxonomy],
    ["reth_saturn_scan", isValidSaturnInflowScan],
    ["reth_whale_exit_split", isValidWhaleExitSplit],
    ["reth_saturn_exit_unlocks", isValidSaturnExitUnlocks],
    ["reth_whale_osaka_drill", isValidWhaleOsakaDrill],
    ["reth_beacon_countdown", isValidBeaconCountdown],
    ["reth_dual_deep_whale", isValidDualDeepWhale],
    ["reth_dual_deep_2tx_drill", isValidDualDeep2txDrill],
    ["reth_wsteth_pools_snapshot", isValidWstethPoolsSnapshot],
    ["reth_saturn_unlock_calendar", isValidSaturnUnlockCalendar],
    ["reth_dual_deep_multiblock", isValidDualDeepMultiblock],
    ["reth_dual_deep_shadow_bundle", isValidDualDeepShadowBundle],
    ["reth_dual_deep_shadow_monitor", isValidDualDeepShadowMonitor],
    ["reth_saturn_unlock_watcher", isValidSaturnUnlockWatcher],
    ["reth_saturn_el_balance_watch", isValidSaturnElBalanceWatch],
    ["reth_saturn_joint_watch", isValidSaturnJointWatch],
    ["reth_live_deposit_regime", isValidLiveDepositRegime],
    ["reth_burnable_collateral_regime", isValidBurnableCollateralRegime],
    ["reth_saturn_exit_settlement_forecast", isValidSaturnExitSettlementForecast],
    ["reth_curve_venues_probe", isValidCurveVenuesProbe],
    ["reth_dual_deep_crossover_sweep", isValidDualDeepCrossoverSweep],
    ["reth_tri_deep_curve_eval", isValidTriDeepCurveEval],
    ["reth_fluid_wsteth_probe", isValidFluidWstethProbe],
    ["reth_tri_deep_fluid_disjoint", isValidTriDeepFluidDisjoint],
    ["reth_tri_deep_3tx_shadow_bundle", isValidTriDeep3TxShadowBundle],
    ["reth_tri_deep_fluid_monitor", isValidTriDeepFluidMonitor],
    ["reth_curve_osaka_gas_drill", isValidCurveOsakaGasDrill],
    ["reth_curve_adapter_eip170_audit", isValidCurveAdapterEip170Audit],
  ];
  for (const [key, validate] of specs) {
    const inSummary = Object.hasOwn(summary, key);
    const inEngines = Object.hasOwn(engines.engines, key);
    const inRethBurn = Object.hasOwn(rethBurn, key);
    if (!inSummary && !inEngines && !inRethBurn) continue;
    if (!(inSummary && inEngines && inRethBurn)) return false;
    const sSec = summary[key];
    const eSec = engines.engines[key];
    const rSec = rethBurn[key];
    if (!validate(sSec) || !validate(eSec) || !validate(rSec)) return false;
    const canonical = JSON.stringify(eSec);
    if (JSON.stringify(sSec) !== canonical || JSON.stringify(rSec) !== canonical) {
      return false;
    }
  }
  return true;
}

function digestHtml(sha) {
  if (typeof sha !== "string" || !sha) return esc("Unknown");
  return `<span class="digest" title="${esc(sha)}">${esc(short(sha, 12))}</span>`;
}

function formatRatioBps(ratio) {
  if (!isPlainObject(ratio)) return "Unknown";
  return ratio.denominator === "1"
    ? `${fmtInt(ratio.numerator)} bps`
    : `${fmtInt(ratio.numerator)}/${fmtInt(ratio.denominator)} bps`;
}

function formatCrossoverMedians(crossovers) {
  const canonicalPairs = [
    ["direct vs 2-hop", ["direct_single__vs__wsteth_two_hop", "wsteth_two_hop__vs__direct_single"]],
    ["inv vs 2-hop", ["light_inventory__vs__wsteth_two_hop", "wsteth_two_hop__vs__light_inventory"]],
    ["inv vs direct", ["direct_single__vs__light_inventory", "light_inventory__vs__direct_single"]],
  ];
  const seen = new Set();
  const parts = [];
  for (const [label, keys] of canonicalPairs) {
    const matched = keys.find(key => Object.hasOwn(crossovers, key));
    if (matched) {
      seen.add(matched);
      parts.push(`${label}: ${crossovers[matched]} gwei`);
    } else {
      parts.push(`${label}: Unknown`);
    }
  }
  for (const key of Object.keys(crossovers).sort()) {
    if (!seen.has(key)) parts.push(`${key}: ${crossovers[key]} gwei`);
  }
  return parts.join(" · ");
}

function clearRadar(message) {
  clearTimeout(expiryTimer);
  $("radar-status").textContent = message;
  $("radar-capacity").textContent = "";
  $("radar-reth-status").textContent = "";
  $("radar-reth-detail").textContent = "";
  $("radar-catalyst-status").textContent = "";
  $("radar-portfolio").textContent = "";
  $("radar-engines").textContent = "";
  renderStats("radar-stats", []);
  renderStats("radar-reth-stats", []);
  renderTable("radar-reth-gates", rethGateColumns, [], "暂无可用门禁");
  renderTable("radar-catalysts", columns, [], "暂无可用事件");
}

function catalystRow(item) {
  const symbols = Array.isArray(item.symbols) ? item.symbols.join(" / ") : item.symbol;
  return [
    item.id ?? item.item_id ?? "–",
    symbols || "–",
    item.kind ?? "–",
    item.direction ?? "–",
    fmtInt(item.confidence_bps),
    item.risk_freeze === true ? "冻结" : item.risk_freeze === false ? "否" : "未知",
  ].map(esc);
}

function rethGateRow([name, gate]) {
  const badge = gate.passed === true ? badgeHtml("pass") : gate.passed === false ? badgeHtml("fail") : esc("未知");
  const detail = gate.detail ?? (gate.value != null ? fmtInt(gate.value) : gate.status ?? "–");
  return [esc(name), badge, esc(detail)];
}

// Each route reopens the bundle. A change between reads invalidates the entire view.
function verifySnapshot(summary, catalysts, engines, portfolio, capacity, rethBurn) {
  const digest = summary.radar_report_sha256;
  const { integrity, freshness } = capacity;
  const verified = typeof digest === "string" && /^[0-9a-f]{64}$/.test(digest) &&
    [summary, catalysts, engines, portfolio, capacity, rethBurn].every(part =>
      isPlainObject(part) && part.execution_eligible === false && part.radar_report_sha256 === digest) &&
    capacity.release_permitted === false && rethBurn.release_permitted === false &&
    rethBurn.promotion_evaluated === false &&
    isPlainObject(integrity) && integrity.status === "verified" &&
    integrity.manifest_verified === true && integrity.radar_report_sha256 === digest;
  const compatible = ["synthetic", "public-shadow"].includes(summary.mode) &&
    ["oasis-opportunity-radar-v1", "oasis-opportunity-radar-v2"].includes(summary.schema_version) &&
    engines.schema_version === summary.schema_version &&
    capacity.schema_version === summary.schema_version &&
    rethBurn.schema_version === summary.schema_version &&
    capacity.mode === summary.mode && rethBurn.mode === summary.mode &&
    Number.isSafeInteger(summary.observed_at_ms) && summary.observed_at_ms > 0 &&
    summary.observed_at_ms === capacity.observed_at_ms &&
    summary.observed_at_ms === freshness.observed_at_ms &&
    summary.observed_at_ms === rethBurn.observed_at_ms;
  const rethValid = typeof rethBurn.available === "boolean" &&
    isPlainObject(rethBurn.campaign) && typeof rethBurn.campaign.available === "boolean" &&
    rethBurn.campaign.promotion_evaluated === false &&
    isPlainObject(rethBurn.campaign.gates) &&
    Object.values(rethBurn.campaign.gates).every(
      gate => isPlainObject(gate) && typeof gate.passed === "boolean"
    ) &&
    isPlainObject(rethBurn.direct_quote_validation) &&
    typeof rethBurn.direct_quote_validation.available === "boolean" &&
    (!rethBurn.direct_quote_validation.available ||
      ["within_threshold", "outside_threshold", "insufficient_evidence"].includes(
        rethBurn.direct_quote_validation.status
      )) &&
    Array.isArray(rethBurn.direct_quote_validation.fixed_size_blockers) &&
    rethBurn.direct_quote_validation.fixed_size_blockers.every(item => typeof item === "string") &&
    isPlainObject(rethBurn.split_routing) &&
    typeof rethBurn.split_routing.available === "boolean" &&
    rethBurn.available === (
      rethBurn.campaign.available ||
      rethBurn.direct_quote_validation.available ||
      rethBurn.split_routing.available
    ) &&
    (!rethBurn.available || (isPlainObject(engines.engines) && Object.hasOwn(engines.engines, "reth_burn_research")));
  const complete = isPlainObject(freshness) && typeof freshness.stale === "boolean" &&
    Array.isArray(catalysts.items) &&
    Number.isSafeInteger(catalysts.matching_count) && catalysts.matching_count >= catalysts.items.length &&
    catalysts.truncated === (catalysts.matching_count > catalysts.items.length) &&
    isPlainObject(engines.engines) &&
    summary.engine_count === Object.keys(engines.engines).length &&
    summary.portfolio_available === portfolio.available &&
    portfolio.available === (portfolio.portfolio !== null) &&
    rethValid &&
    waveSectionsAgree(summary, engines, rethBurn);
  if (!verified || !compatible || !complete) {
    throw new Error("inconsistent radar snapshot");
  }
}

function expireAt(deadline) {
  const remaining = deadline - Date.now();
  if (remaining <= 0) clearRadar(expired);
  else expiryTimer = setTimeout(() => expireAt(deadline), Math.min(remaining, 2_147_483_647));
}

function formatNaturalV4Summary(nat) {
  if (!isPlainObject(nat)) return "Insufficient evidence";
  if (nat.timely_paired_buys <= 0) {
    return `${fmtInt(nat.timely_paired_buys)}/${fmtInt(nat.total_natural_buys)} buys (Insufficient evidence)`;
  }
  return `${fmtInt(nat.timely_paired_buys)}/${fmtInt(nat.total_natural_buys)} buys · median ${formatRatioBps(nat.median_leg2_error_bps)}`;
}

function formatRouteWins(routeWinCounts) {
  const entries = Object.entries(routeWinCounts).sort(([a], [b]) => a.localeCompare(b));
  return entries.length
    ? entries.map(([family, count]) => `${family}=${fmtInt(count)}`).join(", ")
    : "none";
}

function formatOptBps(value) {
  return value == null ? "Unknown" : `${fmtInt(value)} bps`;
}

function formatBpsPct(bps) {
  if (bps == null || !Number.isSafeInteger(bps)) return "Unknown";
  const sign = bps < 0 ? "-" : "";
  const abs = Math.abs(bps);
  const whole = Math.floor(abs / 100);
  const frac = String(abs % 100).padStart(2, "0");
  return `${sign}${fmtInt(whole)}.${frac}%`;
}

function formatSignedBpsPct(bps) {
  if (bps == null || !Number.isSafeInteger(bps)) return "Unknown";
  const prefix = bps > 0 ? "+" : "";
  return `${prefix}${formatBpsPct(bps)}`;
}

function formatTierCounts(tierCounts) {
  return lifecycleTiers.map(tier => `${tier}=${fmtInt(tierCounts[tier])}`).join(", ");
}

function formatSpeedupRatio(ratio) {
  if (!isPlainObject(ratio)) return "Unknown";
  return `${fmtInt(ratio.numerator)}/${fmtInt(ratio.denominator)}x`;
}

function formatRouteArbiterParityText(rp) {
  const parts = [`total_mismatches=${fmtInt(rp.total_mismatches)}`];
  if (rp.direct) {
    const dr = rp.direct;
    parts.push(
      `direct_zero_wei=${fmtInt(dr.blocks_exact_zero_wei)}/${fmtInt(dr.blocks_compared)} ` +
      `(pools=${fmtInt(dr.total_pools_compared)}, ${fmtInt(dr.total_mismatches)} mismatches, ` +
      `max_diff=${fmtInt(dr.max_abs_diff_wei)} wei, median py=${fmtInt(dr.median_python_us)} µs / rust=${fmtInt(dr.median_rust_us)} µs, speedup=${formatSpeedupRatio(dr.speedup_ratio)})`
    );
  }
  if (rp.two_hop) {
    const th = rp.two_hop;
    parts.push(
      `two_hop_zero_wei=${fmtInt(th.blocks_exact_zero_wei)}/${fmtInt(th.blocks_compared)} ` +
      `(${fmtInt(th.total_mismatches)} mismatches, median py=${fmtInt(th.median_python_us)} µs / rust=${fmtInt(th.median_rust_us)} µs, speedup=${formatSpeedupRatio(th.speedup_ratio)})`
    );
  }
  if (rp.arbiter) {
    const ar = rp.arbiter;
    parts.push(
      `arbiter_exact_sha256=${fmtInt(ar.blocks_exact_sha256_matched)}/${fmtInt(ar.blocks_compared)} ` +
      `(${fmtInt(ar.total_mismatches)} mismatches, median py=${fmtInt(ar.median_python_us)} µs / rust=${fmtInt(ar.median_rust_us)} µs, speedup=${formatSpeedupRatio(ar.speedup_ratio)})`
    );
  }
  if (rp.joint_block) {
    const jb = rp.joint_block;
    parts.push(
      `single_ffi_joint_block=${fmtInt(jb.blocks_all_exact)}/${fmtInt(jb.blocks_compared)} ` +
      `(pools=${fmtInt(jb.total_direct_pools_compared)}, rungs=${fmtInt(jb.total_two_hop_rungs_compared)}, ` +
      `stress=${fmtInt(jb.total_stress_regimes_compared)}, crossovers=${fmtInt(jb.total_crossovers_compared)}, ` +
      `${fmtInt(jb.total_mismatches)} mismatches, ` +
      `median py=${fmtInt(jb.median_python_us)} µs / rust=${fmtInt(jb.median_rust_us)} µs, speedup=${formatSpeedupRatio(jb.speedup_ratio)})`
    );
  }
  if (rp.joint_verdict) {
    const jv = rp.joint_verdict;
    parts.push(
      `single_ffi_joint_verdict=${fmtInt(jv.blocks_all_exact)}/${fmtInt(jv.blocks_compared)} ` +
      `(stress_verdicts=${fmtInt(jv.total_stress_verdicts_compared)}, ` +
      `crossovers=${fmtInt(jv.total_crossovers_compared)}, ` +
      `${fmtInt(jv.total_mismatches)} mismatches, ` +
      `median py=${fmtInt(jv.median_python_us)} µs / rust=${fmtInt(jv.median_rust_us)} µs, speedup=${formatSpeedupRatio(jv.speedup_ratio)})`
    );
  }
  if (rp.size_sweep) {
    const ss = rp.size_sweep;
    const capSuffix = Object.hasOwn(ss, "capacity_mode")
      ? `, capacity_mode=${ss.capacity_mode}, ` +
        `reverts_prevented=${fmtInt(ss.blocks_unbounded_would_revert)}, ` +
        `capacity_exhausted=${fmtInt(ss.blocks_capacity_exhausted)}, ` +
        `q_cap_injected=${fmtInt(ss.capacity_cap_sizes_injected)}, ` +
        `sizes_filtered=${fmtInt(ss.total_sizes_filtered_by_capacity)}`
      : "";
    parts.push(
      `single_ffi_size_sweep=${fmtInt(ss.blocks_all_exact)}/${fmtInt(ss.blocks_compared)} ` +
      `(sizes=${fmtInt(ss.total_sizes_compared)}, ` +
      `beats_fixed=${fmtInt(ss.optimal_size_beats_fixed_probe_blocks)}, ` +
      `eip4895_injected=${fmtInt(ss.eip4895_predicted_sizes_injected)}` +
      `${capSuffix}, ` +
      `${fmtInt(ss.total_mismatches)} mismatches, ` +
      `median py=${fmtInt(ss.median_python_us)} µs / rust=${fmtInt(ss.median_rust_us)} µs, speedup=${formatSpeedupRatio(ss.speedup_ratio)})`
    );
  }
  return parts.join(" · ");
}

function formatRouteArbiterParityCardLabel(rp) {
  if (rp.size_sweep) {
    if (rp.direct && rp.two_hop && rp.arbiter && rp.joint_block && rp.joint_verdict) {
      return "Hexa-Rust Arbiter Parity";
    }
    if (!rp.direct && !rp.two_hop && !rp.arbiter && !rp.joint_block && !rp.joint_verdict) {
      return "1-FFI Size Sweep (7-size)";
    }
    return "Rust + 1-FFI Size Sweep Arbiter Parity";
  }
  if (rp.joint_verdict) {
    if (rp.direct && rp.two_hop && rp.arbiter && rp.joint_block) return "Penta-Rust Arbiter Parity";
    if (!rp.direct && !rp.two_hop && !rp.arbiter && !rp.joint_block) {
      return "1-FFI Verdict Parity (sub-100us)";
    }
    return "Rust + 1-FFI Verdict Arbiter Parity";
  }
  if (rp.joint_block) {
    if (rp.direct && rp.two_hop && rp.arbiter) return "Tri-Rust + Single-FFI Arbiter Parity";
    if (!rp.direct && !rp.two_hop && !rp.arbiter) return "Single-FFI Joint-Block Parity";
    return "Rust + Single-FFI Arbiter Parity";
  }
  if (rp.direct && rp.two_hop && rp.arbiter) return "Tri-Rust Arbiter Parity";
  if (rp.direct) return "Rust Arbiter Parity (Direct)";
  return "Dual-Rust Arbiter Parity";
}

function formatRouteArbiterParityCardValue(rp) {
  const latParts = [];
  if (rp.direct) latParts.push(`direct ${fmtInt(rp.direct.median_rust_us)} µs`);
  if (rp.two_hop) latParts.push(`2-hop ${fmtInt(rp.two_hop.median_rust_us)} µs`);
  if (rp.arbiter) latParts.push(`arbiter ${fmtInt(rp.arbiter.median_rust_us)} µs`);
  if (rp.joint_block) latParts.push(`single-ffi ${fmtInt(rp.joint_block.median_rust_us)} µs`);
  if (rp.joint_verdict) latParts.push(`1-ffi-verdict ${fmtInt(rp.joint_verdict.median_rust_us)} µs`);
  if (rp.size_sweep) latParts.push(`1-ffi-sweep ${fmtInt(rp.size_sweep.median_rust_us)} µs`);
  const status = rp.all_matched
    ? "0 mismatches · exact SHA-256/0-wei"
    : `${fmtInt(rp.total_mismatches)} mismatches`;
  return `${status} · ${latParts.join(" / ")}`;
}

function formatRouteArbiterParityBadges(rp) {
  const badges = [
    rp.all_matched
      ? `${badgeHtml("pass")} ${badgeHtml("0 mismatches")}`
      : `${badgeHtml("fail")} ${badgeHtml(`${fmtInt(rp.total_mismatches)} mismatches`)}`,
  ];
  if (
    rp.direct && rp.two_hop && rp.arbiter &&
    rp.joint_block && rp.joint_verdict && rp.size_sweep
  ) {
    badges.push(badgeHtml("Hexa-Rust"));
  } else if (rp.direct && rp.two_hop && rp.arbiter && rp.joint_block && rp.joint_verdict) {
    badges.push(badgeHtml("Penta-Rust"));
  } else if (rp.direct && rp.two_hop && rp.arbiter) {
    badges.push(badgeHtml("Tri-Rust"));
  }
  if (rp.direct) {
    const dr = rp.direct;
    badges.push(badgeHtml(
      dr.all_zero_wei_matched
        ? `Direct Rust: 0-wei (${fmtInt(dr.median_rust_us)} µs)`
        : `Direct Rust: ${fmtInt(dr.total_mismatches)} mismatches`
    ));
  }
  if (rp.two_hop) {
    const th = rp.two_hop;
    badges.push(badgeHtml(
      th.all_zero_wei_matched
        ? `2-hop Rust: 0-wei (${fmtInt(th.median_rust_us)} µs)`
        : `2-hop Rust: ${fmtInt(th.total_mismatches)} mismatches`
    ));
  }
  if (rp.arbiter) {
    const ar = rp.arbiter;
    badges.push(badgeHtml(
      ar.all_exact_sha256_matched
        ? `arbiter Rust: exact SHA-256 (${fmtInt(ar.median_rust_us)} µs)`
        : `arbiter Rust: ${fmtInt(ar.total_mismatches)} mismatches`
    ));
  }
  if (rp.joint_block) {
    const jb = rp.joint_block;
    badges.push(badgeHtml(
      jb.all_exact_matched
        ? `Single-FFI: exact (${fmtInt(jb.median_rust_us)} µs)`
        : `Single-FFI: ${fmtInt(jb.total_mismatches)} mismatches`
    ));
  }
  if (rp.joint_verdict) {
    const jv = rp.joint_verdict;
    const verdictTag = jv.median_rust_us < 100 ? "1-FFI Verdict (sub-100us)" : "1-FFI Verdict";
    badges.push(badgeHtml(
      jv.all_exact_matched
        ? `${verdictTag}: exact (${fmtInt(jv.median_rust_us)} µs)`
        : `1-FFI Verdict: ${fmtInt(jv.total_mismatches)} mismatches`
    ));
  }
  if (rp.size_sweep) {
    const ss = rp.size_sweep;
    badges.push(badgeHtml(
      ss.all_exact_matched
        ? `1-FFI Size Sweep (7-size): exact (${fmtInt(ss.median_rust_us)} µs)`
        : `1-FFI Size Sweep (7-size): ${fmtInt(ss.total_mismatches)} mismatches`
    ));
    if (Object.hasOwn(ss, "capacity_mode")) {
      badges.push(badgeHtml(`Capacity Mode: ${ss.capacity_mode}`));
    }
  }
  return badges.join(" ");
}

function formatLifecycleParityText(lp) {
  const rustShaText = lp.rust_model_sha256 ? short(lp.rust_model_sha256, 12) : "Unknown";
  return [
    `exact_sha256=${lp.exact_model_sha256_matched}`,
    `exact_dict=${lp.exact_dict_matched}`,
    `mismatches=${fmtInt(lp.mismatches_count)}`,
    `py=${fmtInt(lp.python_lifecycle_us)} µs / rust=${fmtInt(lp.rust_lifecycle_us)} µs`,
    `speedup=${formatSpeedupRatio(lp.speedup_ratio)}`,
    `rust_model_sha256=${rustShaText}`,
  ].join(", ");
}

function formatAttributionBucketDetail(bucket) {
  const classes = attributionRouteClasses
    .map(rc => `${rc}=${fmtInt(bucket.route_class_counts[rc])} (${fmtInt(bucket.route_class_share_bps[rc])} bps)`)
    .join(", ");
  return `receipts=${fmtInt(bucket.total_receipts)} · reth_burned_wei=${fmtInt(bucket.total_reth_burned_wei)} · ${classes}`;
}

function formatBurnableCollateralAuditText(audit) {
  const parts = [
    `RocketStorage dp=${short(audit.resolved_deposit_pool_address, 10)} (upgraded=${audit.deposit_pool_upgraded_from_legacy})`,
    `burnable=${formatWeiExactOrEth6(audit.immediately_burnable_eth_wei)} (0-wei conservation=${audit.conservation_verified})`,
    `queue_locked=${formatWeiExactOrEth6(audit.queue_locked_deposit_pool_wei)} / ${formatWeiExactOrEth6(audit.deposit_pool_balance_wei)} (excess=${formatWeiExactOrEth6(audit.deposit_pool_excess_balance_wei)})`,
  ];
  if (audit.deposit_pool_node_balance_wei !== null) {
    parts.push(`node_queue=${formatWeiExactOrEth6(audit.deposit_pool_node_balance_wei)}`);
  }
  if (audit.legacy_excess_phantom_wei !== null) {
    parts.push(`legacy_phantom=${formatWeiExactOrEth6(audit.legacy_excess_phantom_wei)}`);
  }
  const flags = [];
  if (audit.deposit_pool_surge_is_queue_locked) flags.push("WARN: queue_locked_surge");
  if (audit.immediate_burnable_surge_detected) flags.push("OK: immediate_burnable_surge");
  if (audit.legacy_stale_address_phantom_detected) flags.push("WARN: legacy_stale_phantom");
  if (flags.length > 0) {
    parts.push(flags.join(" · "));
  } else {
    parts.push("queue_locked_surge=false · immediate_burnable_surge=false");
  }
  return parts.join(" · ");
}

function formatBurnableCollateralAuditBadges(audit) {
  const badges = [
    badgeHtml(`RocketStorage=${short(audit.resolved_deposit_pool_address, 10)}`),
  ];
  if (audit.deposit_pool_upgraded_from_legacy) {
    badges.push(badgeHtml("dp_upgraded=true"));
  }
  badges.push(badgeHtml(`burnable=${formatWeiExactOrEth6(audit.immediately_burnable_eth_wei)}`));
  badges.push(badgeHtml(`queue_locked=${formatWeiExactOrEth6(audit.queue_locked_deposit_pool_wei)}`));
  if (audit.deposit_pool_node_balance_wei !== null) {
    badges.push(badgeHtml(`node_queue=${formatWeiExactOrEth6(audit.deposit_pool_node_balance_wei)}`));
  }
  if (audit.deposit_pool_surge_is_queue_locked) {
    badges.push(badgeHtml("WARN: queue_locked_surge"));
  }
  if (audit.immediate_burnable_surge_detected) {
    badges.push(badgeHtml("OK: immediate_burnable_surge"));
  }
  if (audit.legacy_stale_address_phantom_detected) {
    badges.push(badgeHtml("WARN: legacy_stale_phantom"));
  }
  badges.push(badgeHtml(`0-wei conservation=${audit.conservation_verified}`));
  return badges;
}

function renderRethBurn(rethBurn) {
  const mp = rethBurn.reth_minipool_oracle ?? null;
  const wf = rethBurn.reth_wsteth_forward ?? null;
  const ra = rethBurn.reth_route_arbiter ?? null;
  const ol = rethBurn.opportunity_lifecycle ?? null;
  const ca = rethBurn.reth_campaign_attribution ?? null;
  const cc = rethBurn.reth_campaign_closeout ?? null;
  const ib = rethBurn.reth_inflow_backtest ?? null;
  const dp = rethBurn.reth_deposit_probe ?? null;
  const ms = rethBurn.reth_minipool_scan ?? null;
  const ep = rethBurn.reth_eip4895_probe ?? null;
  const it = rethBurn.reth_inflow_taxonomy ?? null;
  const sat = rethBurn.reth_saturn_scan ?? null;
  const wes = rethBurn.reth_whale_exit_split ?? null;
  const seu = rethBurn.reth_saturn_exit_unlocks ?? null;
  const wod = rethBurn.reth_whale_osaka_drill ?? null;
  const bcd = rethBurn.reth_beacon_countdown ?? null;
  const ddw = rethBurn.reth_dual_deep_whale ?? null;
  const dd2 = rethBurn.reth_dual_deep_2tx_drill ?? null;
  const wps = rethBurn.reth_wsteth_pools_snapshot ?? null;
  const suc = rethBurn.reth_saturn_unlock_calendar ?? null;
  const ddmb = rethBurn.reth_dual_deep_multiblock ?? null;
  const ddsb = rethBurn.reth_dual_deep_shadow_bundle ?? null;
  const ddsm = rethBurn.reth_dual_deep_shadow_monitor ?? null;
  const suw = rethBurn.reth_saturn_unlock_watcher ?? null;
  const sebw = rethBurn.reth_saturn_el_balance_watch ?? null;
  const sjw = rethBurn.reth_saturn_joint_watch ?? null;
  const ldr = rethBurn.reth_live_deposit_regime ?? null;
  const bcr = rethBurn.reth_burnable_collateral_regime ?? null;
  const esf = rethBurn.reth_saturn_exit_settlement_forecast ?? null;
  const cvp = rethBurn.reth_curve_venues_probe ?? null;
  const ddcs = rethBurn.reth_dual_deep_crossover_sweep ?? null;
  const tdce = rethBurn.reth_tri_deep_curve_eval ?? null;
  const fwp = rethBurn.reth_fluid_wsteth_probe ?? null;
  const tdfd = rethBurn.reth_tri_deep_fluid_disjoint ?? null;
  const td3b = rethBurn.reth_tri_deep_3tx_shadow_bundle ?? null;
  const tdfm = rethBurn.reth_tri_deep_fluid_monitor ?? null;
  const cogd = rethBurn.reth_curve_osaka_gas_drill ?? null;
  const cae = rethBurn.reth_curve_adapter_eip170_audit ?? null;
  const hasWaveSections = Boolean(
    mp?.available ||
    wf?.available ||
    ra?.available ||
    ol?.available ||
    ca?.available ||
    cc?.available ||
    ib?.available ||
    dp?.available ||
    ms?.available ||
    ep?.available ||
    it?.available ||
    sat?.available ||
    wes?.available ||
    seu?.available ||
    wod?.available ||
    bcd?.available ||
    ddw?.available ||
    dd2?.available ||
    wps?.available ||
    suc?.available ||
    ddmb?.available ||
    ddsb?.available ||
    ddsm?.available ||
    suw?.available ||
    sebw?.available ||
    sjw?.available ||
    ldr?.available ||
    bcr?.available ||
    esf?.available ||
    cvp?.available ||
    ddcs?.available ||
    tdce?.available ||
    fwp?.available ||
    tdfd?.available ||
    td3b?.available ||
    tdfm?.available ||
    cogd?.available ||
    cae?.available
  );
  if (!rethBurn.available && !hasWaveSections) {
    $("radar-reth-status").textContent = "当前快照未包含 rETH Burn 研究遥测（只读，无执行权限）。";
    $("radar-reth-detail").textContent = "";
    renderStats("radar-reth-stats", []);
    renderTable("radar-reth-gates", rethGateColumns, [], "快照未包含 rETH Burn 门禁明细");
    return;
  }
  const { campaign, direct_quote_validation: dq, split_routing: sp } = rethBurn;
  const statusParts = ["只读研究 · execution_eligible=false · promotion_evaluated=false"];
  if (hasWaveSections) {
    statusParts.push("counts_toward_direct_5bps_gate=false");
  }
  if (campaign.available) {
    statusParts.push(
      `区块 ${fmtInt(campaign.from_block)}–${fmtInt(campaign.to_block)}（跨度 ${fmtInt(campaign.block_span)}，分片 ${fmtInt(campaign.input_slices)}，请求 ${fmtInt(campaign.requests_used)}）`
    );
    if (campaign.dashboard_sha256) statusParts.push(`仪表盘 SHA-256 ${campaign.dashboard_sha256}`);
  } else {
    statusParts.push("活动面板未提供");
  }
  $("radar-reth-status").textContent = statusParts.join(" · ");

  const statsCards = [];
  if (rethBurn.available) {
    statsCards.push(
      {
        label: "Phase 1 门禁",
        value: campaign.available && campaign.phase1_gates_passed != null && campaign.phase1_gates_total != null
          ? `${fmtInt(campaign.phase1_gates_passed)} / ${fmtInt(campaign.phase1_gates_total)}`
          : "未知",
      },
      {
        label: "Burns / 收据",
        value: campaign.available ? `${fmtInt(campaign.burns)} / ${fmtInt(campaign.receipts)}` : "未知",
      },
      {
        label: "直接报价验证",
        value: dq.available ? (dq.status ?? "未知") : "未知",
      },
      {
        label: "拆分路由节省 (wei)",
        value: sp.available ? fmtInt(sp.savings_vs_best_single_wei) : "未知",
      },
    );
  }
  if (mp?.available) {
    const within1Suffix = mp.within_1_bps_hits != null ? ` (<=1bps: ${fmtInt(mp.within_1_bps_hits)})` : "";
    statsCards.push({
      label: "Minipool Oracle (Exact / Tx)",
      value: `${fmtInt(mp.any_candidate_exact_hits)} / ${fmtInt(mp.transactions)}${within1Suffix}`,
    });
  }
  if (wf?.available) {
    statsCards.push({
      label: "wstETH 2-Hop (Timely / Blk)",
      value: `${fmtInt(wf.timely_publication_confirmed_pairs)} / ${fmtInt(wf.blocks_verified)}`,
    });
  }
  if (ra?.available) {
    statsCards.push({
      label: "Route Arbiter (Overlap / Blk)",
      value: `${fmtInt(ra.overlap_blocks_count)} / ${fmtInt(ra.blocks_evaluated)}`,
    });
    if (ra.rust_parity) {
      statsCards.push({
        label: formatRouteArbiterParityCardLabel(ra.rust_parity),
        value: formatRouteArbiterParityCardValue(ra.rust_parity),
      });
      if (ra.rust_parity.size_sweep && Object.hasOwn(ra.rust_parity.size_sweep, "capacity_mode")) {
        const ss = ra.rust_parity.size_sweep;
        statsCards.push(
          {
            label: "Capacity Mode",
            value: `${ss.capacity_mode} (filtered: ${fmtInt(ss.total_sizes_filtered_by_capacity)}/${fmtInt(ss.total_sizes_compared)})`,
          },
          {
            label: "Reverts Prevented (Unbounded > Cap)",
            value: `${fmtInt(ss.blocks_unbounded_would_revert)} / ${fmtInt(ss.blocks_compared)}`,
          },
          {
            label: "Capacity-Exhausted Blocks",
            value: `${fmtInt(ss.blocks_capacity_exhausted)} / ${fmtInt(ss.blocks_compared)}`,
          },
          {
            label: "Boundary q_cap Injected",
            value: `${fmtInt(ss.capacity_cap_sizes_injected)} / ${fmtInt(ss.blocks_compared)}`,
          },
        );
      }
    }
  }
  if (ol?.available) {
    statsCards.push({
      label: "Opportunity Lifecycle (Pools / Blk)",
      value: `${fmtInt(ol.pool_count)} / ${fmtInt(ol.merged_blocks_count)} (flips: ${fmtInt(ol.slow_to_fast_flips)})`,
    });
    if (ol.rust_parity) {
      const lp = ol.rust_parity;
      const lpOk = lp.exact_model_sha256_matched && lp.exact_dict_matched && lp.mismatches_count === 0;
      statsCards.push({
        label: "Rust Lifecycle Parity",
        value: lpOk
          ? `0 mismatches · exact SHA-256 · ${fmtInt(lp.rust_lifecycle_us)} µs`
          : `${fmtInt(lp.mismatches_count)} mismatches · ${fmtInt(lp.rust_lifecycle_us)} µs`,
      });
      if (
        ra?.available &&
        ra.rust_parity?.direct &&
        ra.rust_parity?.two_hop &&
        ra.rust_parity?.arbiter &&
        ra.rust_parity?.joint_block &&
        ra.rust_parity?.joint_verdict &&
        ra.rust_parity?.size_sweep
      ) {
        const allSevenMatched = ra.rust_parity.all_matched && lpOk;
        const totalSevenMismatches = ra.rust_parity.total_mismatches + lp.mismatches_count;
        statsCards.push({
          label: "7/7 Rust Parity (Hexa + Lifecycle)",
          value: allSevenMatched
            ? `7/7 matched · 0 mismatches · 1-ffi-sweep ${fmtInt(ra.rust_parity.size_sweep.median_rust_us)} µs`
            : `${fmtInt(totalSevenMismatches)} mismatches across 7 kernels`,
        });
      } else if (
        ra?.available &&
        ra.rust_parity?.direct &&
        ra.rust_parity?.two_hop &&
        ra.rust_parity?.arbiter &&
        ra.rust_parity?.joint_block &&
        ra.rust_parity?.joint_verdict
      ) {
        const allSixMatched = ra.rust_parity.all_matched && lpOk;
        const totalSixMismatches = ra.rust_parity.total_mismatches + lp.mismatches_count;
        statsCards.push({
          label: "6/6 Rust Parity (Penta + Lifecycle)",
          value: allSixMatched
            ? `6/6 matched · 0 mismatches · 1-ffi-verdict ${fmtInt(ra.rust_parity.joint_verdict.median_rust_us)} µs`
            : `${fmtInt(totalSixMismatches)} mismatches across 6 kernels`,
        });
      }
    }
  }
  if (ca?.available) {
    statsCards.push({
      label: "Campaign Attribution (Receipts / Runs)",
      value: `${fmtInt(ca.unique_receipts)} / ${fmtInt(ca.runs_scanned)} (raw logs: ${fmtInt(ca.raw_logs_verified_runs)})`,
    });
    if (ca.bidding_channel_matrix) {
      let totalZero = 0;
      let totalKnown = 0;
      for (const rc of attributionRouteClasses) {
        totalZero += ca.bidding_channel_matrix[rc].zero_priority_fee_count;
        totalKnown += ca.bidding_channel_matrix[rc].known_priority_fee_count;
      }
      const zeroShareBps = totalKnown > 0 ? Math.floor((totalZero * 10_000) / totalKnown) : 0;
      statsCards.push({
        label: "Zero-Priority Bidding (coinbase.transfer proxy)",
        value: `${fmtInt(totalZero)} / ${fmtInt(totalKnown)} (${fmtInt(zeroShareBps)} bps)`,
      });
    }
  }
  if (cc?.available) {
    const cp = cc.campaign_progress;
    const pctText = formatBpsPct(cp.completion_bps);
    statsCards.push({
      label: "7-Day Campaign Closeout (Runs / Target)",
      value: `${fmtInt(cp.runs_completed)} / ${fmtInt(cp.target_runs)} (${pctText})${cp.campaign_complete ? " · COMPLETE" : ""}`,
    });
    if (Object.hasOwn(cp, "seven_day_window_satisfied")) {
      const spanCardText = cp.forward_event_span_seconds == null
        ? "span N/A"
        : `${fmtInt(cp.forward_event_span_seconds)} s`;
      statsCards.push({
        label: "7.00-Day Window Certified",
        value: cp.seven_day_window_satisfied
          ? `YES (${spanCardText} · ${fmtInt(cp.runs_completed)}/${fmtInt(cp.target_runs)} runs · 0 gaps)`
          : `IN_PROGRESS (${spanCardText} · ${fmtInt(cp.runs_completed)}/${fmtInt(cp.target_runs)} runs)`,
      });
    }
    const pbsCard = cc.executor_gas_benchmarks.pbs_drill_summary;
    if (pbsCard && Object.hasOwn(pbsCard, "all_three_paths_executed_onchain")) {
      const invGasText = pbsCard.executed_inventory_gas_used === null
        ? "N/A"
        : `${fmtInt(pbsCard.executed_inventory_gas_used)} gas`;
      statsCards.push({
        label: "Osaka 3-Path Execution (All 3 / Inventory Gas)",
        value: `${pbsCard.all_three_paths_executed_onchain ? "3/3 ON-CHAIN" : "PARTIAL"} · inv ${invGasText}`,
      });
    }
  }
  if (ib?.available) {
    const dom = ib.inflow_dominance;
    const edgeTot = ib.counterfactual_packed_gas_edge["0d_to_2d_total"];
    const domBucket = dom.dominant_minipool_bucket;
    const domBucketText = domBucket === null
      ? "N/A"
      : `${domBucket} (${fmtInt(ib.inflow_buckets[domBucket].receipts_count)} · ${formatBpsPct(ib.inflow_buckets[domBucket].share_bps)})`;
    statsCards.push(
      {
        label: "Bundled Minipool Dominance (1d+)",
        value: `${fmtInt(dom.bundled_minipool_receipts)} / ${fmtInt(dom.total_receipts)} (${formatBpsPct(dom.bundled_minipool_share_bps)})`,
      },
      {
        label: "0d / 1d / 2d Packed Coverage",
        value: `${fmtInt(dom.packed_0d_1d_2d_coverage_receipts)} / ${fmtInt(dom.total_receipts)} (${formatBpsPct(dom.packed_0d_1d_2d_coverage_bps)}) · 0d+1d: ${formatBpsPct(dom.packed_0d_1d_coverage_bps)}`,
      },
      {
        label: "Dominant Bucket",
        value: domBucketText,
      },
      {
        label: "0d-2d Gas Beats Observed Winners",
        value: `${fmtInt(edgeTot.gas_beats_observed_count)} / ${fmtInt(edgeTot.receipts_evaluated)} (${formatBpsPct(edgeTot.gas_beats_observed_share_bps)}) · median delta ${fmtSignedInt(edgeTot.median_gas_delta)} gas`,
      },
      {
        label: "7-Day Counterfactual BaseFee Gas Savings",
        value: `${formatWeiToEth6(edgeTot.total_base_fee_savings_wei)} ETH (eff: ${formatWeiToEth6(edgeTot.total_effective_fee_savings_wei)} ETH · >=0.3g: ${formatWeiToEth6(edgeTot.elevated_base_fee_ge_0_3_gwei_savings_wei)} ETH)`,
      },
    );
    const gm = ib.gas_model;
    if (gm && Object.hasOwn(gm, "additional_minipool_gas_increment")) {
      statsCards.push({
        label: "Dual-Tier Minipool Gas (1st / 2nd+)",
        value: `+${fmtInt(gm.minipool_gas_increment)} (${gm.minipool_gas_increment_source}) / +${fmtInt(gm.additional_minipool_gas_increment)} (${gm.additional_minipool_gas_increment_source}) gas`,
      });
    }
  }
  if (dp?.available) {
    const prov = dp.provenance;
    const cs = dp.current_state;
    const ds = dp.deposit_summary;
    const lag = dp.capture_lag_summary;
    statsCards.push(
      {
        label: "0d Deposit Pool (Live Resolved)",
        value: `${short(prov.deposit_pool_address, 14)} · bal ${formatWeiToEth6(cs.deposit_pool_balance_wei)} ETH (excess ${formatWeiToEth6(cs.deposit_pool_excess_balance_wei)} ETH)`,
      },
      {
        label: "Deposits Observed (Whale >= 1 ETH)",
        value: `${fmtInt(ds.total_deposits)} (whale: ${fmtInt(ds.whale_deposits_ge_threshold)} · ${formatWeiToEth6(ds.total_deposit_eth_wei)} ETH)`,
      },
      {
        label: "Same-Block H+0 Backrun Share",
        value: `${fmtInt(lag.paired_same_block_h0)} / ${fmtInt(ds.total_deposits)} (${formatBpsPct(lag.same_block_backrun_share_bps)}) · whale H+0: ${fmtInt(lag.whale_paired_same_block_h0)}/${fmtInt(ds.whale_deposits_ge_threshold)} (${formatBpsPct(lag.whale_same_block_share_bps)})`,
      },
      {
        label: "Within H+1 Capture Share",
        value: `${fmtInt(lag.paired_within_1_block)} / ${fmtInt(ds.total_deposits)} (${formatBpsPct(lag.within_1_block_capture_share_bps)}) · H+5: ${formatBpsPct(lag.within_5_block_capture_share_bps)}`,
      },
      {
        label: "Current Burnable Collateral",
        value: `${formatWeiToEth6(cs.reth_total_collateral_wei)} ETH (${formatWeiToEth6(cs.max_burnable_reth_wei)} rETH)`,
      },
    );
  }
  if (ms?.available) {
    const ss = ms.scan_summary;
    statsCards.push(
      {
        label: "Active Minipool Scan (Sampled / Eligible)",
        value: `${fmtInt(ss.minipools_sampled)} sampled · ${fmtInt(ss.eligible_rewards_only_count)} eligible (staking: ${fmtInt(ss.non_finalised_staking_sampled)} · fail: ${fmtInt(ss.multicall_failures)})`,
      },
      {
        label: "Top-1 / Top-8 Distributable Protocol ETH",
        value: `top1 ${formatWeiToEth6(ss.top_1_protocol_share_eth_wei)} ETH · top8 ${formatWeiToEth6(ss.top_8_protocol_share_eth_wei)} ETH (+${formatWeiToEth6(ss.top_8_max_additional_burnable_reth_wei)} rETH)`,
      },
      {
        label: "Refund-Only & >=8 ETH Exclusions",
        value: `refund-only: ${fmtInt(ss.excluded_refund_only_count)} · >=8 ETH: ${fmtInt(ss.excluded_above_8eth_count)} (nonzero bal: ${fmtInt(ss.with_nonzero_eth_balance)})`,
      },
      {
        label: "Empirical Minipool Gas (51.5k / 44.9k)",
        value: `51.5k/44.9k (${fmtInt(ss.empirical_first_minipool_gas)}/${fmtInt(ss.empirical_additional_minipool_gas)} gas) · >=100bps BE: ${fmtInt(ss.candidates_above_1st_mp_gas_breakeven_100bps)}/${fmtInt(ss.eligible_rewards_only_count)} (>=${formatWeiToEth6(ss.min_protocol_share_to_cover_1st_mp_gas_at_100bps_wei)} ETH)`,
      },
    );
  }
  if (ep?.available) {
    const prov = ep.provenance;
    const ws = ep.withdrawal_summary;
    const co = ep.cooccurrence_summary;
    const lag = ep.capture_lag_summary;
    statsCards.push(
      {
        label: "EIP-4895 Withdrawal Probe (Blocks / RP Sweeps)",
        value: `${fmtInt(prov.block_count)} blks · ${fmtInt(ws.rp_rewards_sweep_count)} RP sweeps (${fmtInt(ws.rp_minipool_withdrawals)}/${fmtInt(ws.total_eip4895_withdrawals)} withdrawals · ${formatBpsPct(ws.rp_withdrawal_share_bps)})`,
      },
      {
        label: "RP Rewards Sweep Volume & Full Exits",
        value: `${formatWeiToEth6(ws.rp_rewards_sweep_eth_wei)} ETH (max ${formatWeiToEth6(ws.max_rp_rewards_sweep_eth_wei)} ETH · full exits >=8 ETH: ${fmtInt(ws.rp_full_exit_ge_8eth_count)})`,
      },
      {
        label: "Multi-Sweep Co-Occurrence (k>=2 Blocks)",
        value: `${fmtInt(co.multi_sweep_blocks_ge_2)}/${fmtInt(prov.block_count)} blks (0:${fmtInt(co.blocks_with_0_rp_sweeps)} · 1:${fmtInt(co.blocks_with_1_rp_sweep)} · 2:${fmtInt(co.blocks_with_2_rp_sweeps)} · 3:${fmtInt(co.blocks_with_3_rp_sweeps)} · 4+:${fmtInt(co.blocks_with_4plus_rp_sweeps)} · max/blk:${fmtInt(co.max_rp_sweeps_in_single_block)})`,
      },
      {
        label: "EIP-4895 Causal Deposit+Burn Capture (H+0 / H+1)",
        value: `H+0 ${formatBpsPct(lag.same_block_capture_share_bps)} · H+1 ${formatBpsPct(lag.within_1_block_capture_share_bps)} · H+5 ${formatBpsPct(lag.within_5_block_capture_share_bps)} (paired ${fmtInt(lag.paired_rewards_sweeps)}/${fmtInt(ws.rp_rewards_sweep_count)} · same-tx burn ${fmtInt(lag.same_tx_burn_paired_count)})`,
      },
    );
  }
  if (it?.available) {
    const prov = it.provenance;
    const s = it.summary;
    const byCls = it.by_source_class;
    const domEvent = s.dominant_event_source ?? "N/A";
    const domEth = s.dominant_eth_source ?? "N/A";
    statsCards.push(
      {
        label: "Inflow Taxonomy (EtherDeposited / Burn Bundle)",
        value: `${fmtInt(s.total_ether_deposited_events)} events · ${fmtInt(s.total_unique_senders)} senders · ${formatWeiToEth6(s.total_deposited_eth_wei)} ETH (same-tx burn ${formatBpsPct(s.same_tx_burn_bundled_share_bps)} · same-blk ${formatBpsPct(s.same_block_burn_share_bps)} · ${fmtInt(prov.block_span)} blks)`,
      },
      {
        label: "Saturn-1 distribute() Share (Megapool + NodeDist)",
        value: `${fmtInt(s.distribute_noarg_events)}/${fmtInt(s.total_ether_deposited_events)} events (${formatBpsPct(s.distribute_noarg_event_share_bps)}) · ${formatWeiToEth6(s.distribute_noarg_eth_wei)} ETH (${formatBpsPct(s.distribute_noarg_eth_share_bps)}) · dom=${domEvent}/${domEth}`,
      },
      {
        label: "Inflow Per-Class Breakdown (7 Classes)",
        value: inflowTaxonomySourceClasses
          .map(cls => `${cls}:${fmtInt(byCls[cls].events_count)} (${formatBpsPct(byCls[cls].event_share_bps)})`)
          .join(" · "),
      },
    );
  }
  if (sat?.available) {
    const prov = sat.provenance;
    const ps = sat.protocol_state;
    const s = sat.summary;
    const top0 = sat.candidates[0] ?? null;
    const topLocked = sat.exit_locked_megapools[0] ?? null;
    const topText = top0
      ? `${top0.source_kind} ${short(top0.address, 12)} · ${formatWeiToEth6(top0.protocol_share_eth_wei)} ETH @ ${fmtInt(top0.gas_cost)} gas (BE ${formatWeiToGwei3(top0.breakeven_base_fee_wei)} gwei)`
      : "None";
    const lockText = topLocked
      ? `${fmtInt(s.megapools_exit_locked)} MPs · ${formatWeiToEth6(s.megapool_exit_locked_protocol_share_eth_wei)} ETH rETH (${formatWeiToEth6(s.megapool_exit_locked_distributable_eth_wei)} ETH dist) · top ${short(topLocked.address, 12)} (${fmtInt(topLocked.exiting_validator_count)} exiting)`
      : "0 locked MPs · 0.000000 ETH";
    statsCards.push(
      {
        label: "Saturn-1 Live Scan (Nodes / Megapools / NodeDist)",
        value: `${fmtInt(ps.nodes_scanned)}/${fmtInt(ps.total_nodes_onchain)} nodes (${prov.scan_mode}) · ${fmtInt(s.megapools_deployed)} MPs (${fmtInt(s.megapools_active_validators_total)} vals, ${fmtInt(s.megapools_distributable)} dist, ${fmtInt(s.megapools_exit_locked)} exit-locked) · ${fmtInt(s.node_distributors_initialised)} NDs (${fmtInt(s.node_distributors_distributable)} dist)`,
      },
      {
        label: "Saturn-1 Distributable rETH Share & 100 bps BE",
        value: `${fmtInt(s.total_distributable_candidates)} cands · ${formatWeiToEth6(s.total_protocol_share_eth_wei)} ETH (MP ${formatWeiToEth6(s.megapool_protocol_share_eth_wei)} · ND ${formatWeiToEth6(s.node_distributor_protocol_share_eth_wei)}) · >=100bps BE: ${fmtInt(s.candidates_exceeding_100bps_breakeven)}/${fmtInt(s.total_distributable_candidates)}`,
      },
      {
        label: "Saturn-1 Exit-Locked Unlock Watchlist",
        value: lockText,
      },
      {
        label: "Saturn-1 Top Rational Candidate (ETH / Gas)",
        value: topText,
      },
    );
  }
  if (wes?.available) {
    const s = wes.summary;
    statsCards.push(
      {
        label: "Whale 0d Exit Split (Events / Collateral)",
        value: `${fmtInt(s.events_modeled)} events · ${formatWeiToEth6(s.total_eth_collateral_modeled_wei)} ETH (${formatWeiToEth6(s.total_max_burnable_reth_wei)} rETH max burn) · wstETH=${s.wsteth_two_hop_enabled ? "ON" : "OFF"}`,
      },
      {
        label: "Multi-Venue Split vs Single & Inv Dominance",
        value: `split>single ${fmtInt(s.multivenue_split_beats_single_cells)}/${fmtInt(s.total_regime_cells)} cells (max +${formatWeiToEth6(s.max_multivenue_split_gain_vs_single_wei)} ETH) · inv wins ${fmtInt(s.inventory_dominates_cells)}/${fmtInt(s.total_regime_cells)}`,
      },
      {
        label: "Whale Optimal Cap & Hybrid Gain",
        value: `opt_cap ${formatWeiToEth6(s.optimal_winner_inventory_cap_reth_wei)} rETH · max hybrid gain ${formatSignedWeiToEth6(s.max_hybrid_gain_vs_inventory_only_wei)} ETH`,
      },
    );
  }
  if (seu?.available) {
    const s = seu.summary;
    const top = seu.top_imminent_unlock;
    const topText = top
      ? `${top.status} ${short(top.address, 12)} · ${fmtInt(top.exiting_validator_count)} exiting · ${formatWeiToEth6(top.protocol_share_eth_wei)} ETH`
      : "None";
    statsCards.push(
      {
        label: "Saturn-1 Exit Unlocks (Watched / Locked / Unlocked)",
        value: `${fmtInt(s.watched_count)} watched · ${fmtInt(s.still_exit_locked_count)} exit-locked · ${fmtInt(s.unlocked_callable_count)} callable · ${fmtInt(s.unlocked_swept_count)} swept · ${fmtInt(s.total_exiting_validators)} exiting (${fmtInt(s.total_pubkeys_captured)} pubkeys)`,
      },
      {
        label: "Saturn-1 Unlock Value & Baseline Delta",
        value: `locked ${formatWeiToEth6(s.total_locked_protocol_share_eth_wei)} ETH · callable ${formatWeiToEth6(s.total_callable_protocol_share_eth_wei)} ETH · delta ${formatSignedWeiToEth6(s.total_protocol_share_delta_wei)} ETH · unlock events ${fmtInt(s.unlock_deposit_events_observed)}`,
      },
      {
        label: "Saturn-1 Top Imminent Unlock",
        value: topText,
      },
    );
  }
  if (wod?.available) {
    const prov = wod.provenance;
    const s = wod.summary;
    const winnerSummary = Object.entries(s.winners_by_base_fee_wei)
      .map(([bf, w]) => `${formatWeiToGwei3(bf)}g:${w}`)
      .join(", ");
    statsCards.push(
      {
        label: "Whale 24-ETH Osaka Drill (Strategies / Residuals)",
        value: `blk ${fmtInt(prov.fork_block_number)} (${prov.hardfork}) · ${fmtInt(s.strategies_passed_count)}/${fmtInt(s.strategies_executed_count)} passed · zero_wei_residuals=${s.all_zero_wei_residuals} · real_state_only=${wod.real_state_only}`,
      },
      {
        label: "Osaka Drill Tri-Split & Collateral",
        value: `${formatWeiToEth6(prov.synthetic_whale_deposit_eth_wei)} ETH (${formatWeiToEth6(prov.max_burnable_reth_wei)} rETH max burn) · ${s.tri_split_active_entrypoint} · beats_light=${s.tri_split_beats_inventory_light_all_base_fees}`,
      },
      {
        label: "Osaka Drill Winners by Base Fee",
        value: winnerSummary,
      },
    );
  }
  if (bcd?.available) {
    const prov = bcd.provenance;
    const s = bcd.summary;
    const nxt = bcd.next_unlock;
    const nextText = nxt
      ? `${nxt.unlock_readiness} ${short(nxt.address, 12)} · ${formatCountdownSeconds(nxt.seconds_until_unlock)} (ep ${nxt.epochs_until_unlock === null ? "N/A" : fmtInt(nxt.epochs_until_unlock)}, slashed ${fmtInt(nxt.slashed_count)}) · ${formatWeiToEth6(nxt.protocol_share_eth_wei)} ETH`
      : "None";
    statsCards.push(
      {
        label: "Beacon Unlock Countdown (Head / Validators)",
        value: `slot ${fmtInt(prov.head_slot)} (epoch ${fmtInt(prov.head_epoch)}) · ${fmtInt(s.megapools_tracked)} MPs · ${fmtInt(s.validators_resolved)}/${fmtInt(s.validators_requested)} vals · ready_fb=${fmtInt(s.ready_for_final_balance_total)} · slashed=${fmtInt(s.slashed_validators_total)}`,
      },
      {
        label: "Beacon Unlock Readiness & Value",
        value: `ready_now ${fmtInt(s.megapools_ready_now)} (${formatWeiToEth6(s.ready_now_protocol_share_eth_wei)} ETH) · <24h ${fmtInt(s.megapools_imminent_lt_24h)} · locked ${formatWeiToEth6(s.total_locked_protocol_share_eth_wei)} ETH`,
      },
      {
        label: "Beacon Next Megapool Unlock",
        value: nextText,
      },
    );
  }
  if (ddw?.available) {
    const prov = ddw.provenance;
    const s = ddw.summary;
    statsCards.push(
      {
        label: "Dual-Deep Whale Split (2-tx / 1-tx Wins)",
        value: `blk ${fmtInt(prov.cl_probe_block_number)} · 2-tx ${fmtInt(s.dual_2tx_wins_count)}/${fmtInt(s.total_cells)} · 1-tx CF ${fmtInt(s.dual_1tx_wins_count)}/${fmtInt(s.total_cells)} · flips=${fmtInt(s.counterfactual_1tx_winner_flip_count)}`,
      },
      {
        label: "Dual-Deep Whale Gain & 1-tx Entrypoint",
        value: `max_2tx_gain=+${formatWeiToEth6(s.max_dual_2tx_gain_vs_single_wei)} ETH · max_1tx_save=${formatWeiToEth6(s.max_atomic_1tx_gas_savings_wei)} ETH · recommend_1tx=${s.recommend_new_1tx_contract_entrypoint}`,
      },
    );
  }
  if (dd2?.available) {
    const prov = dd2.provenance;
    const s = dd2.summary;
    statsCards.push(
      {
        label: "Dual-Deep 2-tx Osaka Drill (Surges / Disjoint)",
        value: `blk ${fmtInt(prov.fork_block_number)} (${prov.hardfork}) · ${fmtInt(s.surges_passed_count)}/${fmtInt(s.surge_count)} surges · 2-tx exec=${fmtInt(s.dual_splits_executed_count)} · wins=${fmtInt(s.dual_2tx_wins_count)}/${fmtInt(s.total_cells)} · disjoint=${s.all_pool_disjointness_verified}`,
      },
      {
        label: "Dual-Deep 2-tx Osaka Gain & CF 1-tx Bound",
        value: `max_2tx_gain=+${formatWeiToEth6(s.max_dual_2tx_gain_vs_best_single_wei)} ETH · cf_1tx_save_max=${formatWeiToEth6(s.max_counterfactual_1tx_gas_savings_wei)} ETH (counterfactual_only=${s.counterfactual_only}) · real_state_only=${dd2.real_state_only}`,
      },
    );
  }
  if (wps?.available) {
    const prov = wps.provenance;
    const s = wps.summary;
    const maxQuotedText =
      s.max_sample_quoted_reth_wei === null
        ? "none"
        : `${formatWeiToEth6(s.max_sample_quoted_reth_wei)} rETH`;
    statsCards.push(
      {
        label: "wstETH Multi-Tick Pool Snapshot (Block / Ticks)",
        value: `blk ${fmtInt(wps.block_number)} · Ekubo ${fmtInt(s.ekubo_initialized_ticks_found)}/${fmtInt(s.ekubo_ticks_probed)} init · UniV4 ${fmtInt(s.total_univ4_ticks_fetched)}/${fmtInt(s.total_univ4_initialized_ticks_discovered)} fetched (${fmtInt(s.univ4_usable_pool_count)} pools)`,
      },
      {
        label: "wstETH Multi-Tick Pool Snapshot (Ladder / RPC)",
        value: `quoted ${fmtInt(s.sample_ladder_quoted_count)}/${fmtInt(s.sample_quote_sizes_reth_wei.length)} · max=${maxQuotedText} · ${fmtInt(prov.requests_used)} reqs · USD 0 RPC`,
      },
    );
  }
  if (suc?.available) {
    const sched = suc.schedule;
    const s = suc.summary;
    const nw = sched.next_unlock_window;
    const tr = suc.transitions;
    const nextText = nw
      ? `${short(nw.address, 12)} (${nw.lifecycle_state}, ${formatCountdownSeconds(nw.seconds_until_unlock)})`
      : "none";
    const transitionText = tr
      ? `Δslots=${fmtInt(tr.elapsed_slots)} · changes=${fmtInt(tr.state_changes.length)} · unlocked=${fmtInt(tr.newly_unlocked_megapools.length)} · drift=${tr.countdown_drift_detected}`
      : "initial snapshot (no prior calendar)";
    statsCards.push(
      {
        label: "Saturn-1 Unlock Calendar (Alert / Poll Cadence)",
        value: `alert=${sched.global_alert_level} · poll ${formatCountdownSeconds(sched.recommended_next_poll_seconds)} (${sched.recommended_next_poll_utc}) · ${fmtInt(s.active_megapools_count)}/${fmtInt(s.megapools_tracked)} active MPs`,
      },
      {
        label: "Saturn-1 Unlock Calendar (Next Window / Value)",
        value: `next ${nextText} · locked ${formatWeiToEth6(s.total_locked_protocol_share_eth_wei)} ETH · proj ${formatWeiToEth6(s.total_projected_protocol_share_at_unlock_wei)} ETH (projection_only)`,
      },
      {
        label: "Saturn-1 Unlock Calendar (Transitions)",
        value: transitionText,
      },
    );
  }
  if (ddmb?.available) {
    const s = ddmb.summary;
    statsCards.push(
      {
        label: "Dual-Deep 2-tx Multi-Block (Blocks / Win Rate)",
        value: `${fmtInt(s.blocks_evaluated_count)} blks (span ${fmtInt(s.block_span)}: ${fmtInt(s.block_number_min)}..${fmtInt(s.block_number_max)}) · 2-tx ${fmtInt(s.dual_2tx_wins_total)}/${fmtInt(s.total_cells_evaluated)} (${formatBpsPct(s.dual_2tx_win_rate_bps)}) · verdict=${s.architectural_verdict}`,
      },
      {
        label: "Dual-Deep 2-tx Multi-Block (Tail Gain / Gas / CF 1-tx)",
        value: `tail ${formatSignedWeiToEth6(s.worst_case_dual_2tx_gain_wei)}..${formatSignedWeiToEth6(s.best_case_dual_2tx_gain_wei)} ETH · gas ${fmtInt(s.combined_gas_min)}/${fmtInt(s.combined_gas_median)}/${fmtInt(s.combined_gas_max)} · cf_1tx_max=${formatWeiToEth6(s.max_counterfactual_1tx_gas_savings_wei)} ETH (counterfactual_only=${s.counterfactual_only})`,
      },
    );
  }
  if (ddsb?.available) {
    const s = ddsb.summary;
    const calldataShaText = s.bundle_calldata_sha256 ? short(s.bundle_calldata_sha256, 12) : "none";
    statsCards.push(
      {
        label: "Dual-Deep 2-tx Shadow Bundle (Block / Plan / Profit)",
        value: `blk ${fmtInt(s.block_number)} (${short(s.block_hash, 12)}) · ${s.capture_mode} (${fmtInt(s.capture_requests_used)} RPCs, USD 0) · plan=${s.selected_plan} (${fmtInt(s.tx_count)} tx) · net=${formatWeiToEth6(s.selected_net_profit_wei)} ETH (gain vs ${s.incumbent_single_tx_route}=${formatSignedWeiToEth6(s.dual_2tx_gain_vs_incumbent_wei)} ETH)`,
      },
      {
        label: "Dual-Deep 2-tx Shadow Bundle (Split / Ledger / Calldata)",
        value: `split ${formatBpsPct(s.ekubo_share_bps)} Ekubo / ${formatBpsPct(s.wsteth_share_bps)} wstETH · AntiSelfBidLedger disjoint=${s.disjoint_pools_verified} (collisions=${fmtInt(s.self_bid_collisions_admitted)}) · ${fmtInt(s.total_calldata_bytes)} B unsigned (hash=${calldataShaText}, unsigned_only=${s.unsigned_only}, raw_signed_tx_present=${s.raw_signed_tx_present}, broadcast_attempted=${s.broadcast_attempted})`,
      },
      {
        label: "Dual-Deep 2-tx Shadow Bundle (Hot-Path Compute)",
        value: `${s.compute_backend} · total=${fmtInt(s.total_compute_us)} µs (rust_plan_us=${fmtInt(s.rust_plan_us)}, ledger_admit_us=${fmtInt(s.ledger_admit_us)}, calldata_encode_us=${fmtInt(s.calldata_encode_us)}) · bribe=${formatWeiToEth6(s.total_bribe_wei)} ETH (${s.bribe_allocation_policy})`,
      },
    );
  }
  if (ddsm?.available) {
    const s = ddsm.summary;
    const latencyValue = s.hotpath_sample_count > 0
      ? `hotpath (${fmtInt(s.hotpath_sample_count)}/${fmtInt(s.sample_count)}): rust_plan_us p50=${fmtInt(s.hotpath_rust_plan_p50_us)} / p95=${fmtInt(s.hotpath_rust_plan_p95_us)} µs · total_compute_us p50=${fmtInt(s.hotpath_total_compute_p50_us)} / p95=${fmtInt(s.hotpath_total_compute_p95_us)} µs`
      : `hotpath (0/${fmtInt(s.sample_count)}, all parity-verified): all rust_plan_us p50=${fmtInt(s.all_samples_rust_plan_p50_us)} / p95=${fmtInt(s.all_samples_rust_plan_p95_us)} µs · total_compute_us p50=${fmtInt(s.all_samples_total_compute_p50_us)} / p95=${fmtInt(s.all_samples_total_compute_p95_us)} µs`;
    const osakaDiffText = s.osaka_max_abs_diff_wei !== null
      ? `max_diff=${fmtInt(s.osaka_max_abs_diff_wei)} wei (${fmtInt(s.osaka_max_abs_diff_bps_of_surge)} bps surge / ${s.osaka_max_abs_diff_bps_of_evm_profit === null ? "N/A" : `${fmtInt(s.osaka_max_abs_diff_bps_of_evm_profit)} bps EVM`})`
      : "no matched drills";
    statsCards.push(
      {
        label: "Dual-Deep 2-tx Shadow Drift Monitor (Window / Win Rate / Drift)",
        value: `blks ${fmtInt(s.min_block_number)}..${fmtInt(s.max_block_number)} (span ${fmtInt(s.block_span)}, ${fmtInt(s.sample_count)} samples) · 2-tx ${fmtInt(s.dual_2tx_selected_count)}/${fmtInt(s.sample_count)} (${formatBpsPct(s.dual_2tx_win_rate_bps)}) · Ekubo drift=${fmtInt(s.ekubo_share_drift_bps)} bps (${formatBpsPct(s.ekubo_share_min_bps)}..${formatBpsPct(s.ekubo_share_max_bps)}) · gain vs incumbent med=${formatSignedWeiToEth6(s.gain_vs_incumbent_median_wei)} / max=${formatSignedWeiToEth6(s.gain_vs_incumbent_max_wei)} ETH`,
      },
      {
        label: "Dual-Deep 2-tx Shadow Drift Monitor (Hot-Path Latency)",
        value: latencyValue,
      },
      {
        label: "Dual-Deep 2-tx Shadow Drift Monitor (Osaka Parity / Safety)",
        value: `Osaka parity=${s.osaka_parity_status} (${fmtInt(s.osaka_matched_block_count)}/${fmtInt(s.osaka_supplied_drill_count)} matched, ${osakaDiffText}) · collisions=${fmtInt(s.total_self_bid_collisions_admitted)} · unsigned_only=${ddsm.unsigned_only} · raw_signed_tx=${ddsm.raw_signed_tx_present} · broadcast=${ddsm.broadcast_attempted} · USD 0`,
      },
    );
  }
  if (suw?.available) {
    const bd = suw.beacon_delta;
    const s = suw.summary;
    const crossingsValue = suw.horizon_crossings.length > 0
      ? `${fmtInt(s.horizon_crossing_count)} crossings: ${suw.horizon_crossings
          .map(
            c =>
              `${short(c.megapool, 12)} ${formatHorizonLabel(c.threshold_label)} (${formatCountdownSeconds(c.baseline_countdown_s)} -> ${formatCountdownSeconds(c.current_countdown_s)})`,
          )
          .join("; ")}`
      : `0 crossings · alert ${s.baseline_global_alert_level} -> ${s.current_global_alert_level} · MPs ${fmtInt(s.baseline_megapools_tracked)} -> ${fmtInt(s.current_megapools_tracked)}`;
    const earliestText = s.earliest_cluster_megapool
      ? `${short(s.earliest_cluster_megapool, 12)} @ ${s.earliest_cluster_unlock_utc} (${formatCountdownSeconds(s.earliest_cluster_countdown_s)}, ${formatWeiToEth6(s.earliest_cluster_expected_unlock_eth_wei)} ETH)`
      : "none";
    statsCards.push(
      {
        label: "Saturn-1 Exit-Queue Unlock Watcher (Beacon Delta / Verdict)",
        value: `slot ${fmtInt(bd.baseline_head_slot)} -> ${fmtInt(bd.current_head_slot)} (+${fmtInt(bd.head_slot_delta)} slots, ${fmtInt(bd.elapsed_wall_seconds)} s / ${formatCountdownSeconds(bd.elapsed_wall_seconds)}, slot_clock_drift_s=${fmtInt(bd.slot_clock_drift_s)}) · verdict=${suw.watcher_status_verdict} · material_change_detected=${suw.material_change_detected}`,
      },
      {
        label: "Saturn-1 Exit-Queue Unlock Watcher (Horizon Crossings)",
        value: crossingsValue,
      },
      {
        label: "Saturn-1 Exit-Queue Unlock Watcher (Earliest Cluster / Next Check)",
        value: `earliest ${earliestText} · next_check=${suw.next_recommended_check_utc} (${formatCountdownSeconds(suw.next_recommended_check_seconds)}) · USD 0 · observation_only=${suw.observation_only}`,
      },
    );
  }
  if (sebw?.available) {
    const baseEl = sebw.baseline_el;
    const currEl = sebw.current_el;
    const ed = sebw.el_delta;
    const prov = sebw.provenance;
    const s = sebw.summary;
    const dpDeltaText = s.deposit_pool_delta_wei !== null
      ? `delta=${formatSignedWeiToEth6(s.deposit_pool_delta_wei)} ETH`
      : "delta=n/a";
    const clJoinText = s.cl_joined
      ? (s.earliest_cl_megapool
        ? `earliest ${short(s.earliest_cl_megapool, 12)} @ ${s.earliest_cl_unlock_utc} (${formatCountdownSeconds(s.earliest_cl_seconds_until_unlock)})`
        : "joined (no scheduled unlock)")
      : "not joined";
    statsCards.push(
      {
        label: "Saturn-1 EL Balance & DepositPool Watch (EL Block / Verdict)",
        value: `blk ${fmtInt(baseEl.block_number)} -> ${fmtInt(currEl.block_number)} (+${fmtInt(ed.block_delta)} blks, ${formatCountdownSeconds(ed.elapsed_block_timestamp_s)}) · verdict=${sebw.el_watch_verdict} · material_activity_detected=${sebw.material_activity_detected}`,
      },
      {
        label: "Saturn-1 EL Balance & DepositPool Watch (DepositPool & Megapools)",
        value: `RocketDepositPool ${formatWeiToEth6(s.deposit_pool_balance_wei)} ETH (${dpDeltaText}, surge=${s.deposit_pool_surge_detected}) · MPs (${fmtInt(s.tracked_megapool_count)}) ${formatWeiToEth6(s.total_current_megapool_balance_wei)} ETH (delta=${formatSignedWeiToEth6(s.total_megapool_balance_delta_wei)} ETH, credited=${fmtInt(s.credited_megapool_count)}, distributed=${fmtInt(s.distributed_megapool_count)}, pre_window=${fmtInt(s.early_pre_window_activity_count)})`,
      },
      {
        label: "Saturn-1 EL Balance & DepositPool Watch (CL Join / Safety)",
        value: `CL ${clJoinText} · el_requests_used=${fmtInt(prov.el_requests_used)} (${prov.capture_mode}) · USD 0 · observation_only=${sebw.observation_only}`,
      },
    );
    if (Object.hasOwn(sebw, "burnable_collateral_audit") && sebw.burnable_collateral_audit) {
      statsCards.push({
        label: "Saturn-1 EL Balance & DepositPool Watch (RocketStorage / Burnable Audit)",
        value: formatBurnableCollateralAuditText(sebw.burnable_collateral_audit),
      });
    }
  }
  if (sjw?.available) {
    const prov = sjw.provenance;
    const params = sjw.parameters;
    const cl = sjw.cl_snapshot;
    const el = sjw.el_snapshot;
    const s = sjw.summary;
    const tickDpText = s.tick_deposit_pool_delta_wei !== null
      ? `${formatSignedWeiToEth6(s.tick_deposit_pool_delta_wei)} ETH`
      : "n/a";
    const tickMpText = s.tick_megapool_balance_delta_wei !== null
      ? `${formatSignedWeiToEth6(s.tick_megapool_balance_delta_wei)} ETH`
      : "n/a";
    const earliestText = s.earliest_megapool
      ? `${short(s.earliest_megapool, 12)} @ ${s.earliest_unlock_utc} (${formatCountdownSeconds(s.earliest_countdown_s)})`
      : "none";
    statsCards.push(
      {
        label: "Saturn-1 CL+EL Joint Rolling Watch (Tick / CL+EL / Verdict)",
        value: `tick #${fmtInt(s.sequence_index)} (history ${fmtInt(s.rolling_history_count)}/${fmtInt(params.max_history_ticks)}) · slot ${fmtInt(cl.head_slot)} (+${fmtInt(s.cumulative_head_slot_delta)}) · blk ${fmtInt(el.block_number)} (+${fmtInt(s.cumulative_el_block_delta)}) · verdict=${sjw.joint_verdict} · material_activity_detected=${sjw.material_activity_detected}`,
      },
      {
        label: "Saturn-1 CL+EL Joint Rolling Watch (DepositPool & Megapools)",
        value: `RocketDepositPool ${formatWeiToEth6(s.deposit_pool_balance_wei)} ETH (tick=${tickDpText}, cum=${formatSignedWeiToEth6(s.cumulative_deposit_pool_delta_wei)} ETH, surge=${s.deposit_pool_surge_detected}) · MPs (${fmtInt(s.tracked_megapool_count)}) ${formatWeiToEth6(s.total_current_megapool_balance_wei)} ETH (base_delta=${formatSignedWeiToEth6(s.total_megapool_balance_delta_vs_baseline_wei)} ETH, tick=${tickMpText}, cum=${formatSignedWeiToEth6(s.cumulative_megapool_balance_delta_wei)} ETH, credited=${fmtInt(s.credited_megapool_count)}, distributed=${fmtInt(s.distributed_megapool_count)}, pre_window=${fmtInt(s.early_pre_window_activity_count)})`,
      },
      {
        label: "Saturn-1 CL+EL Joint Rolling Watch (Earliest Unlock / Budget / Safety)",
        value: `earliest ${earliestText} · next_check=${s.next_recommended_check_utc} (${formatCountdownSeconds(s.next_recommended_check_seconds)}) · total_requests_used=${fmtInt(prov.total_requests_used)} (${fmtInt(prov.beacon_requests_used)} CL + ${fmtInt(prov.el_requests_used)} EL, ${prov.capture_mode}) · USD 0 · observation_only=${sjw.observation_only}`,
      },
    );
    if (Object.hasOwn(sjw, "burnable_collateral_audit") && sjw.burnable_collateral_audit) {
      statsCards.push({
        label: "Saturn-1 CL+EL Joint Rolling Watch (RocketStorage / Burnable Audit)",
        value: formatBurnableCollateralAuditText(sjw.burnable_collateral_audit),
      });
    }
  }
  if (ldr?.available) {
    const crossoverText = ldr.dual_vs_single_crossover_base_fee_wei !== null
      ? `${formatWeiToGwei3(ldr.dual_vs_single_crossover_base_fee_wei)} Gwei (ref=${ldr.crossover_reference_single_route})`
      : `n/a (ref=${ldr.crossover_reference_single_route ?? "none"})`;
    const smallProfText = ldr.smallest_profitable_reference_deposit_wei !== null
      ? `${formatWeiToEth6(ldr.smallest_profitable_reference_deposit_wei)} ETH`
      : "n/a";
    const smallDualText = ldr.smallest_dual_2tx_winning_reference_deposit_wei !== null
      ? `${formatWeiToEth6(ldr.smallest_dual_2tx_winning_reference_deposit_wei)} ETH`
      : "n/a";
    const tickGasText = ldr.dynamic_tick_gas_enabled
      ? `ON (${fmtInt(ldr.ekubo_per_crossed_tick_gas)}/${fmtInt(ldr.wsteth_per_crossed_tick_gas)} gas/tick)`
      : "OFF (0/0 gas/tick)";
    const ldrMinLegCardSuffix = Object.hasOwn(ldr, "min_dual_leg_reth_wei")
      ? ` · min_leg=${formatWeiExactOrReth6(ldr.min_dual_leg_reth_wei)}`
      : "";
    statsCards.push(
      {
        label: "Live DepositPool Regime (Block / Balance / Actionability)",
        value: `RocketDepositPool ${formatWeiToEth6(ldr.live_deposit_pool_wei)} ETH (${formatWeiToEth6(ldr.max_burnable_reth_wei)} rETH) · blk ${fmtInt(ldr.block_number)} @ ${formatWeiToGwei3(ldr.effective_base_fee_wei)} Gwei · actionability=${ldr.live_actionability} · winner=${ldr.live_winner} (${formatSignedWeiToEth6(ldr.live_net_profit_wei)} ETH)`,
      },
      {
        label: "Live DepositPool Regime (Breakevens / 2-Tx Crossover / Floors)",
        value: `BE overall=${formatWeiToGwei3(ldr.breakeven_base_fee_wei)} / Ekubo=${formatWeiToGwei3(ldr.ekubo_breakeven_base_fee_wei)} / wstETH=${formatWeiToGwei3(ldr.wsteth_breakeven_base_fee_wei)} / 2-tx=${formatWeiToGwei3(ldr.dual_2tx_breakeven_base_fee_wei)} Gwei · crossover=${crossoverText} · 2-tx gain=${formatSignedWeiToEth6(ldr.dual_2tx_gain_vs_best_single_wei)} ETH · min_prof_ref=${smallProfText} · min_2tx_ref=${smallDualText}${ldrMinLegCardSuffix}`,
      },
      {
        label: "Live DepositPool Regime (Tick-Gas / Frontier / Rust / Safety)",
        value: `tick_gas=${tickGasText} · 0d=${fmtInt(ldr.ekubo_0d_gas)}/${fmtInt(ldr.wsteth_two_hop_0d_gas)}/${fmtInt(ldr.sequential_2tx_gas)} · frontier=${fmtInt(ldr.deposit_size_count)}x${fmtInt(ldr.base_fee_count)}=${fmtInt(ldr.frontier_cell_count)} (2tx=${fmtInt(ldr.dual_2tx_winning_frontier_cell_count)}, ek=${fmtInt(ldr.ekubo_winning_frontier_cell_count)}, ws=${fmtInt(ldr.wsteth_winning_frontier_cell_count)}, none=${fmtInt(ldr.unprofitable_frontier_cell_count)}) · ${ldr.compute_backend} ${fmtInt(ldr.rust_eval_elapsed_us)} µs (parity=${ldr.python_parity_verified}) · USD 0 · observation_only=${ldr.observation_only}`,
      },
    );
  }
  if (bcr?.available) {
    const nodeQueueText = bcr.deposit_pool_node_balance_wei !== null
      ? `${formatWeiToEth6(bcr.deposit_pool_node_balance_wei)} ETH`
      : "n/a";
    const legacyPhantomText = bcr.legacy_excess_phantom_wei !== null
      ? `${formatWeiToEth6(bcr.legacy_excess_phantom_wei)} ETH`
      : "n/a";
    const crossoverText = bcr.dual_vs_single_crossover_base_fee_wei !== null
      ? `${formatWeiToGwei3(bcr.dual_vs_single_crossover_base_fee_wei)} Gwei (ref=${bcr.crossover_reference_single_route})`
      : `n/a (ref=${bcr.crossover_reference_single_route ?? "none"})`;
    const smallProfText = bcr.smallest_profitable_megapool_inflow_wei !== null
      ? `${formatWeiToEth6(bcr.smallest_profitable_megapool_inflow_wei)} ETH`
      : "n/a";
    const smallDualText = bcr.smallest_dual_2tx_winning_megapool_inflow_wei !== null
      ? `${formatWeiToEth6(bcr.smallest_dual_2tx_winning_megapool_inflow_wei)} ETH`
      : "n/a";
    const tickGasText = bcr.dynamic_tick_gas_enabled
      ? `ON (${fmtInt(bcr.ekubo_per_crossed_tick_gas)}/${fmtInt(bcr.wsteth_per_crossed_tick_gas)} gas/tick)`
      : "OFF (0/0 gas/tick)";
    const bcrMinLegCardSuffix = Object.hasOwn(bcr, "min_dual_leg_reth_wei")
      ? ` · min_leg=${formatWeiExactOrReth6(bcr.min_dual_leg_reth_wei)}`
      : "";
    statsCards.push(
      {
        label: "Burnable Collateral Regime (RocketStorage / 0-Wei Conservation / Queue-Lock)",
        value: `RocketStorage dp=${short(bcr.resolved_deposit_pool_address, 10)} vs legacy=${short(bcr.legacy_deposit_pool_address, 10)} (upgraded=${bcr.deposit_pool_upgraded_from_legacy}) · getTotalCollateral=${formatWeiToEth6(bcr.immediately_burnable_eth_wei)} ETH (${formatWeiToEth6(bcr.max_burnable_reth_wei)} rETH, 0-wei conservation=${bcr.conservation_verified}) · queue_locked=${formatWeiToEth6(bcr.queue_locked_deposit_pool_wei)}/${formatWeiToEth6(bcr.deposit_pool_balance_wei)} ETH (excess=${formatWeiToEth6(bcr.deposit_pool_excess_balance_wei)} ETH, node_queue=${nodeQueueText})`,
      },
      {
        label: "Burnable Collateral Regime (Phantom Liquidity Trap / Legacy Stale / Actionability)",
        value: `phantom_trap=${bcr.phantom_liquidity_trap_detected} (overstatement=+${formatWeiToEth6(bcr.phantom_profit_overstatement_wei)} ETH, naive=${bcr.naive_deposit_pool_winner} ${formatSignedWeiToEth6(bcr.naive_deposit_pool_net_profit_wei)} ETH) · legacy_stale_phantom=${bcr.legacy_stale_address_phantom_detected} (${legacyPhantomText}) · blk ${fmtInt(bcr.block_number)} @ ${formatWeiToGwei3(bcr.effective_base_fee_wei)} Gwei · actionability=${bcr.immediate_actionability} · winner=${bcr.live_winner} (${formatSignedWeiToEth6(bcr.live_net_profit_wei)} ETH)`,
      },
      {
        label: "Burnable Collateral Regime (Breakevens / Crossover / Megapool Inflow Floors)",
        value: `BE overall=${formatWeiToGwei3(bcr.breakeven_base_fee_wei)} / Ekubo=${formatWeiToGwei3(bcr.ekubo_breakeven_base_fee_wei)} / wstETH=${formatWeiToGwei3(bcr.wsteth_breakeven_base_fee_wei)} / 2-tx=${formatWeiToGwei3(bcr.dual_2tx_breakeven_base_fee_wei)} Gwei · crossover=${crossoverText} · 2-tx gain=${formatSignedWeiToEth6(bcr.dual_2tx_gain_vs_best_single_wei)} ETH · min_prof_mp=${smallProfText} · min_2tx_mp=${smallDualText}${bcrMinLegCardSuffix}`,
      },
      {
        label: "Burnable Collateral Regime (Tick-Gas / Frontier / Rust / Safety)",
        value: `tick_gas=${tickGasText} · 0d=${fmtInt(bcr.ekubo_0d_gas)}/${fmtInt(bcr.wsteth_two_hop_0d_gas)}/${fmtInt(bcr.sequential_2tx_gas)} · frontier=${fmtInt(bcr.size_count)}x${fmtInt(bcr.base_fee_count)}=${fmtInt(bcr.frontier_cell_count)} (2tx=${fmtInt(bcr.dual_2tx_winning_frontier_cell_count)}, ek=${fmtInt(bcr.ekubo_winning_frontier_cell_count)}, ws=${fmtInt(bcr.wsteth_winning_frontier_cell_count)}, none=${fmtInt(bcr.unprofitable_frontier_cell_count)}) · ${bcr.compute_backend} ${fmtInt(bcr.rust_eval_elapsed_us)} µs (parity=${bcr.python_parity_verified}) · USD 0 · observation_only=${bcr.observation_only}`,
      },
    );
  }
  if (esf?.available) {
    const esfAbiLabel = esf.abi_version === "v1.4_6arg"
      ? "v1.4 6-arg"
      : "UPGRADED v1.4.1 Gloas CHECK";
    const esfQueueStatus = esf.aggregate_bypasses_deposit_pool_queue
      ? "QUEUE BYPASSED"
      : BigInt(esf.aggregate_swept_to_deposit_pool_eth_wei) > 0n
        ? "QUEUE SWEEP"
        : "NO EXITING PRINCIPAL";
    const esfNoExDuration = formatNoExclusiveDuration(esf.no_exclusive_window_seconds);
    const esfEarliestUnlock = esf.earliest_cl_megapool !== null
      ? `${short(esf.earliest_cl_megapool, 12)} @ ${esf.earliest_cl_unlock_utc} (${formatCountdownSeconds(esf.earliest_cl_seconds_until_unlock)})`
      : "none (EL-only)";
    statsCards.push(
      {
        label: "Saturn-1 Exit-Settlement Forecast (Exiting Principal / Validators / 2-Tx Zone)",
        value: `${formatWeiToEth6Grouped(esf.total_exiting_to_user_eth_wei)} ETH toUser (${formatWeiToEth6Grouped(esf.total_exiting_to_node_eth_wei)} ETH toNode, debt_repaid=${formatWeiExactOrEth6(esf.total_exiting_debt_repaid_eth_wei)}) · ${fmtInt(esf.total_exiting_validator_count)} exiting / ${fmtInt(esf.total_active_validator_count)} active across ${fmtInt(esf.megapools_with_exiting_validators)}/${fmtInt(esf.tracked_megapool_count)} Megapools · ${fmtInt(esf.dual_deep_2tx_zone_megapool_count)}/${fmtInt(esf.tracked_megapool_count)} 2-tx zone (ekubo=${fmtInt(esf.ekubo_direct_zone_megapool_count)}, below=${fmtInt(esf.below_min_profitable_megapool_count)})`,
      },
      {
        label: "Saturn-1 Exit-Settlement Forecast (Target Collateral Buffer vs DepositPool Queue)",
        value: `shortfall=${formatWeiToEth6Grouped(esf.collateral_shortfall_eth_wei)} ETH (target ${formatWadPct2(esf.target_collateral_rate_wad)}=${formatWeiToEth6Grouped(esf.target_collateral_eth_wei)} ETH, rem_after_exits=${formatWeiToEth6Grouped(esf.remaining_collateral_shortfall_after_exits_wei)} ETH, retained=${formatWeiToEth6Grouped(esf.aggregate_retained_burnable_eth_wei)} ETH, swept=${formatWeiToEth6Grouped(esf.aggregate_swept_to_deposit_pool_eth_wei)} ETH) vs queue_demand=${formatWeiToEth6Grouped(esf.queue_total_demand_wei)} ETH (${esfQueueStatus}, dp_bal=${formatWeiToEth6Grouped(esf.deposit_pool_balance_wei)} ETH, deficit=${formatWeiToEth6Grouped(esf.queue_deficit_to_excess_wei)} ETH, queue_locked=${esf.deposit_pool_is_queue_locked}) · burnable_now=${formatWeiExactOrEth6(esf.immediately_burnable_eth_wei)}`,
      },
      {
        label: "Saturn-1 Exit-Settlement Forecast (ABI / NO-Exclusive Window / CL Unlock / Safety)",
        value: `ABI=${esfAbiLabel} · NO-exclusive=${fmtInt(esf.no_exclusive_window_epochs)} epochs / ${esfNoExDuration} (shortfall_delay=${fmtInt(esf.shortfall_delay_epochs)} epochs) · earliest_unlock=${esfEarliestUnlock} · blk ${fmtInt(esf.block_number)} · reqs=${fmtInt(esf.el_requests_used)} (${esf.capture_mode}) · USD 0 · observation_only=${esf.observation_only}`,
      },
    );
  }
  if (cvp?.available) {
    const cvpVerdictLabel = formatCurveAdapterVerdictLabel(cvp.adapter_verdict);
    const cvpTotalReth = `${formatWeiToEth6Grouped(cvp.total_reth_reserve_wei)} rETH`;
    const cvpTotalTvl =
      cvp.total_tvl_eth_wei !== null ? `${formatWeiToEth6Grouped(cvp.total_tvl_eth_wei)} ETH` : "n/a";
    const cvpDirectBest =
      cvp.best_direct_pool_key !== null
        ? `${cvp.best_direct_pool_key} (${formatSignedBps(cvp.best_direct_edge_bps)})`
        : "none";
    const cvpWstethBest =
      cvp.best_wsteth_pool_key !== null
        ? `${cvp.best_wsteth_pool_key} (${formatSignedBps(cvp.best_wsteth_edge_bps)})`
        : "none";
    const cvpQualifying =
      cvp.qualifying_pool_keys.length > 0 ? cvp.qualifying_pool_keys.join(", ") : "none";
    statsCards.push(
      {
        label: "Curve 4-Pool Venues Probe (Depth / Reserves / EIP-170 Verdict)",
        value: `verdict=${cvp.adapter_verdict} (${cvpVerdictLabel}) · pools=${fmtInt(cvp.verified_pool_count)}/${fmtInt(cvp.pool_count)} verified · reserves=${cvpTotalReth} (TVL=${cvpTotalTvl}) · qualifying=[${cvpQualifying}] · EIP-170 margin=${fmtInt(cvp.eip170_remaining_bytes)} B`,
      },
      {
        label: "Curve 4-Pool Venues Probe (Best Direct & wstETH Edges / Provenance)",
        value: `best_direct=${cvpDirectBest} · best_wsteth=${cvpWstethBest} · blk ${fmtInt(cvp.block_number)} · reqs=${fmtInt(cvp.rpc_requests_used)} (${cvp.probe_mode}) · status=${cvp.status} · USD 0 · observation_only=${cvp.observation_only}`,
      },
    );
  }
  if (ddcs?.available) {
    const ddcsRange = `${formatSurgeWeiToEth(ddcs.min_surge_eth_wei)}..${formatSurgeWeiToEth(ddcs.max_surge_eth_wei)} (${fmtInt(ddcs.surge_count)} surges)`;
    const ddcsHighSingle =
      ddcs.highest_single_tx_surge_eth_wei !== null
        ? formatSurgeWeiToEth(ddcs.highest_single_tx_surge_eth_wei)
        : "none";
    const ddcsLowDual =
      ddcs.lowest_dual_2tx_surge_eth_wei !== null
        ? formatSurgeWeiToEth(ddcs.lowest_dual_2tx_surge_eth_wei)
        : "none";
    const ddcsCrossoverLabel = ddcs.crossover_detected
      ? (ddcs.monotonic_crossover ? "MONOTONIC CROSSOVER" : "NON-MONOTONIC CROSSOVER")
      : "NO CROSSOVER";
    const ddcsOsakaLabel = !ddcs.osaka_parity_evaluated
      ? "OSAKA PARITY NOT EVALUATED"
      : ddcs.all_osaka_winner_agreed
        ? `OSAKA PARITY AGREED (${fmtInt(ddcs.max_osaka_drift_bps)} bps)`
        : `OSAKA WINNER DISAGREED (${fmtInt(ddcs.max_osaka_drift_bps)} bps)`;
    statsCards.push(
      {
        label: "Dual-Deep 2-Tx Crossover Sweep (Range / Boundary / Gain)",
        value: `range=${ddcsRange} · crossover=${ddcsHighSingle} -> ${ddcsLowDual} (${ddcsCrossoverLabel}, detected=${ddcs.crossover_detected}, monotonic=${ddcs.monotonic_crossover}) · max_2tx_gain=${formatSignedWeiToEth6(ddcs.max_dual_2tx_gain_wei)} ETH · base_fee=${formatWeiToGwei3(ddcs.effective_base_fee_wei)} Gwei`,
      },
      {
        label: "Dual-Deep 2-Tx Crossover Sweep (Final-Tx Bribe / Osaka Parity / Safety)",
        value: `concentrate_final_tx=${ddcs.concentrate_bribe_on_final_tx} (max_final_bribe=${formatBpsPct2(ddcs.max_final_tx_bribe_share_bps)} / ${fmtInt(ddcs.max_final_tx_bribe_share_bps)} bps) · ${ddcsOsakaLabel} (drills=${fmtInt(ddcs.osaka_drill_invocations)}) · blk ${fmtInt(ddcs.block_number)} · reqs=${fmtInt(ddcs.total_rpc_requests_used)} (${ddcs.sweep_capture_mode}) · safety=${ddcs.all_safety_invariants_passed} · unsigned_only=${ddcs.unsigned_only} · USD 0`,
      },
    );
  }
  if (tdce?.available) {
    const tdceVerdictLabel = formatTriDeepCurveVerdictLabel(tdce.curve_adapter_contract_verdict);
    const tdceDriftText = tdce.same_block_all_three
      ? `same_block=${fmtInt(tdce.cl_probe_block_number)}`
      : `CL=${fmtInt(tdce.cl_probe_block_number)} / wstETH=${fmtInt(tdce.wsteth_pools_block_number)} / Curve=${fmtInt(tdce.curve_venues_block_number)} (drift=${tdce.block_drift_curve_vs_cl > 0 ? `+${fmtInt(tdce.block_drift_curve_vs_cl)}` : fmtInt(tdce.block_drift_curve_vs_cl)})`;
    statsCards.push(
      {
        label: "Tri-Deep Curve 2nd-Leg Eval (Gain / Winners / EIP-170 Verdict)",
        value: `verdict=${tdce.curve_adapter_contract_verdict} (${tdceVerdictLabel}) · max_curve_gain=${formatSignedWeiToEth6(tdce.max_best_curve_gain_vs_incumbent_wei)} ETH (${formatSignedBps(tdce.max_best_curve_gain_bps_of_incumbent)}) · curve_beats=${fmtInt(tdce.cells_any_curve_beats_incumbent)}/${fmtInt(tdce.total_cells)} · wins A=${fmtInt(tdce.incumbent_win_count)} B=${fmtInt(tdce.candidate_b_win_count)} C=${fmtInt(tdce.candidate_c_win_count)} none=${fmtInt(tdce.none_profitable_count)} · EIP-170=${fmtInt(tdce.eip170_executor_remaining_bytes)} B -> ${fmtInt(tdce.projected_post_adapter_margin_bytes)} B`,
      },
      {
        label: "Tri-Deep Curve 2nd-Leg Eval (Shared 1st-Hop Slippage / Blocks / Provenance)",
        value: `shared_1st_hop_slip=${formatSignedWeiToEth6(tdce.max_shared_first_hop_marginal_slippage_wei)} ETH · unshared_C_potential=${formatSignedWeiToEth6(tdce.qualifying_max_c_unshared_potential_wei)} ETH · pool=${tdce.target_curve_pool_key} · ${tdceDriftText} · 0 RPC · USD 0 · observation_only=${tdce.observation_only}`,
      },
    );
  }
  if (fwp?.available) {
    const fwpVerdictLabel = formatFluidFirstHopVerdictLabel(fwp.first_hop_adapter_verdict);
    const fwpDepthWsteth = `${formatWeiToEth2Grouped(fwp.total_available_wsteth_wei)} wstETH`;
    const fwpDepthEth = `${formatWeiToEth2Grouped(fwp.total_available_eth_wei)} ETH`;
    const fwpCrossNet = fwp.crossover_size_eth !== null ? `${fmtInt(fwp.crossover_size_eth)} ETH` : "none";
    const fwpCrossGross = fwp.crossover_size_gross_eth !== null ? `${fmtInt(fwp.crossover_size_gross_eth)} ETH` : "none";
    const fwpCliffs =
      fwp.ekubo_depth_cliff_sizes_eth.length > 0
        ? fwp.ekubo_depth_cliff_sizes_eth.map(s => `${fmtInt(s)} ETH`).join(", ")
        : "none";
    statsCards.push(
      {
        label: "Fluid DEX Pool #1 wstETH/ETH Probe (Depth / Crossover / Ekubo Cliff)",
        value: `depth=${fwpDepthWsteth} / ${fwpDepthEth} · crossover=${fwpCrossNet} net (${fwpCrossGross} gross) · ekubo_cliff=[${fwpCliffs}] · verdict=${fwp.first_hop_adapter_verdict} (${fwpVerdictLabel}) · EIP-170=${fmtInt(fwp.eip170_executor_remaining_bytes)} B`,
      },
      {
        label: "Fluid DEX Pool #1 wstETH/ETH Probe (Impact / Fee / Provenance)",
        value: `max_impact=${formatSignedMillibps(fwp.max_size_fluid_price_impact_vs_1eth_millibps)} · fee=${formatFeePipsToBps2(fwp.fee_pips)} (${fmtInt(fwp.fee_pips)} pips) · quotable=${fmtInt(fwp.fluid_quotable_count)}/${fmtInt(fwp.ladder_count)} · ekubo_baseline=${fwp.ekubo_baseline_available} · blk ${fmtInt(fwp.block_number)} · reqs=${fmtInt(fwp.el_requests_used)} (${fwp.capture_mode}) · USD 0 · observation_only=${fwp.observation_only}`,
      },
    );
  }
  if (tdfd?.available) {
    const tdfdVerdictLabel = formatTriDeepFluidDisjointVerdictLabel(
      tdfd.eip170_architecture_verdict,
    );
    const tdfdBlockText = tdfd.same_block_all_four
      ? `same_block_all_four=true (blk ${fmtInt(tdfd.cl_probe_block_number)}, drift=0)`
      : `same_block_all_four=false (CL blk ${fmtInt(tdfd.cl_probe_block_number)}, max_drift=${fmtInt(tdfd.max_block_drift)})`;
    statsCards.push(
      {
        label: "Tri-Deep 4-Strategy Fluid+Curve Disjoint Eval (5-Pool / D vs C / EIP-170 Verdict)",
        value: `5-pool disjoint=${tdfd.candidate_d_disjoint_pools_verified} (${fmtInt(tdfd.candidate_d_unique_pool_count)} unique, ${fmtInt(tdfd.candidate_d_shared_pool_count)} shared) · verdict=${tdfd.eip170_architecture_verdict} (${tdfdVerdictLabel}) · D_vs_inc=${formatSignedWeiToEth6(tdfd.max_candidate_d_gain_vs_incumbent_wei)} ETH (${formatSignedBps(tdfd.max_candidate_d_gain_vs_incumbent_bps)}) · D_vs_C=${formatSignedWeiToEth6(tdfd.max_candidate_d_gain_vs_candidate_c_wei)} ETH · beats inc=${fmtInt(tdfd.cells_candidate_d_beats_incumbent)}/${fmtInt(tdfd.total_cells)} C=${fmtInt(tdfd.cells_candidate_d_beats_candidate_c)}/${fmtInt(tdfd.total_cells)} · wins A=${fmtInt(tdfd.incumbent_win_count)} B=${fmtInt(tdfd.candidate_b_win_count)} C=${fmtInt(tdfd.candidate_c_win_count)} D=${fmtInt(tdfd.candidate_d_win_count)} none=${fmtInt(tdfd.none_profitable_count)}`,
      },
      {
        label: "Tri-Deep 4-Strategy Fluid+Curve Disjoint Eval (Monolithic vs Companion-Tx3 / Same-Block)",
        value: `Monolithic margin=${fmtInt(tdfd.monolithic_post_margin_bytes)} B · Companion-Tx3 margin=${fmtInt(tdfd.companion_post_margin_bytes)} B · shared_1st_hop_slip=${formatSignedWeiToEth6(tdfd.max_shared_first_hop_slippage_wei)} ETH · ${tdfdBlockText} · reqs=${fmtInt(tdfd.rpc_requests_used)} (${tdfd.capture_mode}) · USD 0 · observation_only=${tdfd.observation_only}`,
      },
    );
  }
  if (td3b?.available) {
    const td3bArchLabel = formatTriDeep3TxArchModeLabel(td3b.architecture_mode);
    const td3bBribeLabel = formatTriDeep3TxBribePolicyLabel(td3b.bribe_policy);
    const td3bFluidGainText =
      td3b.fluid_disjoint_net_gain_vs_shared_wei === null
        ? "n/a (shared_ekubo)"
        : `${formatSignedWeiToEth6(td3b.fluid_disjoint_net_gain_vs_shared_wei)} ETH`;
    statsCards.push(
      {
        label: "3-Tx Non-Splitting PBS Shadow Bundle Spec (5-Pool Disjoint / Builders / Conservation)",
        value: `mode=${td3b.architecture_mode} (${td3bArchLabel}) · tx=${fmtInt(td3b.tx_count)} · builders=${fmtInt(td3b.builder_count)}/${fmtInt(triDeep3TxMaxBuilders)} · pools=${fmtInt(td3b.unique_pool_count)} unique / ${fmtInt(td3b.pool_overlap_count)} overlap (disjoint=${td3b.all_legs_pool_disjoint}, collisions=${fmtInt(td3b.self_bid_collisions_admitted)}, seq_depletion=${td3b.sequential_depletion_accounted}) · net_pre=${formatWeiToEth6(td3b.combined_net_before_bribe_wei)} ETH · bribe=${formatWeiToEth6(td3b.total_policy_bribe_wei)} ETH · net_post=${formatWeiToEth6(td3b.combined_net_profit_after_bribe_wei)} ETH`,
      },
      {
        label: "3-Tx Non-Splitting PBS Shadow Bundle Spec (Reverse-Waterfall Tx3 Lift / Fluid Gain)",
        value: `bribe_policy=${td3b.bribe_policy} (${td3bBribeLabel}) · tx3_share=${fmtInt(td3b.final_tx3_bribe_share_bps)} bps (${formatBpsPct(td3b.final_tx3_bribe_share_bps)}) · lift=+${fmtInt(td3b.bribe_concentration_lift_bps)} bps · fluid_gain_vs_shared=${td3bFluidGainText} · gas=${fmtInt(td3b.total_gas_used)} · unsigned_only=${td3b.unsigned_only} · raw_signed=${td3b.raw_signed_tx_present} · broadcast=${td3b.broadcast_attempted} · 0 RPC · USD 0`,
      },
    );
  }
  if (tdfm?.available) {
    const tdfmRecLabel = formatTriDeepFluidMonitorRecLabel(
      tdfm.rolling_architecture_recommendation,
    );
    const tdfmCohortText = tdfm.all_same_block_all_four
      ? `same_block=${fmtInt(tdfm.same_block_sample_count)}/${fmtInt(tdfm.sample_count)} (all_same_block=true, drift=0)`
      : `same_block=${fmtInt(tdfm.same_block_sample_count)}/${fmtInt(tdfm.sample_count)} (cross_block=${fmtInt(tdfm.cross_block_sample_count)}, max_drift=${fmtInt(tdfm.max_observed_block_drift)})`;
    statsCards.push(
      {
        label: "Multi-Block Rolling 4-Protocol Fluid+Curve Monitor (Span / Cohort / EIP-170 Regime)",
        value: `blocks=${fmtInt(tdfm.first_block_number)}..${fmtInt(tdfm.last_block_number)} (span=${fmtInt(tdfm.block_span)}) · ${tdfmCohortText} · rec=${tdfm.rolling_architecture_recommendation} (${tdfmRecLabel}) · mono=${fmtInt(tdfm.monolithic_curve_only_same_block_count)}/${fmtInt(tdfm.same_block_sample_count)} (${formatBpsPct2(tdfm.monolithic_curve_only_same_block_rate_bps)}) · companion_tx3=${fmtInt(tdfm.companion_tx3_same_block_count)}/${fmtInt(tdfm.same_block_sample_count)} (${formatBpsPct2(tdfm.companion_tx3_same_block_rate_bps)}) · tick_cap=${fmtInt(tdfm.ekubo_hit_tick_cap_same_block_count)}/${fmtInt(tdfm.same_block_sample_count)} (${formatBpsPct2(tdfm.ekubo_hit_tick_cap_same_block_rate_bps)}) · D>C=${fmtInt(tdfm.samples_candidate_d_beats_c_count)}/${fmtInt(tdfm.sample_count)} (${formatBpsPct2(tdfm.samples_candidate_d_beats_c_rate_bps)})`,
      },
      {
        label: "Multi-Block Rolling 4-Protocol Fluid+Curve Monitor (Median Depths & Cand C / D Gains)",
        value: `med_ekubo=${formatWeiToEth2Grouped(tdfm.ekubo_capacity_median_wsteth_wei)} wstETH · med_fluid=${formatWeiToEth2Grouped(tdfm.fluid_available_median_wsteth_wei)} wstETH · med_curve=${formatWeiToEth2Grouped(tdfm.curve_reth_reserve_median_wei)} rETH · med_C=${formatSignedWeiToEth6(tdfm.candidate_c_gain_median_wei)} ETH · med_D=${formatSignedWeiToEth6(tdfm.candidate_d_gain_median_wei)} ETH · med_D_vs_C=${formatSignedWeiToEth6(tdfm.candidate_d_vs_c_gain_median_wei)} ETH · reqs=${fmtInt(tdfm.total_monitor_rpc_requests_used)} (${tdfm.monitor_capture_mode}) · USD 0 · observation_only=${tdfm.observation_only}`,
      },
    );
  }
  if (cogd?.available) {
    const cogdVerdictLabel = formatCurveOsakaGasVerdictLabel(cogd.gas_calibration_verdict);
    const cogdProbeText =
      cogd.all_probe_get_dy_match_0wei === null
        ? "probe_0wei=n/a"
        : `probe_0wei=${cogd.all_probe_get_dy_match_0wei}`;
    const cogdLbText =
      cogd.all_offline_lower_bound_conservative === null
        ? "offline_lb_safe=n/a"
        : `offline_lb_safe=${cogd.all_offline_lower_bound_conservative}`;
    statsCards.push(
      {
        label: "Curve CryptoSwap + rETH.burn Osaka Gas & 0-Wei Parity Drill (Fork / Parity)",
        value: `fork=${fmtInt(cogd.fork_block_number)} (${cogd.hardfork}, ${cogd.capture_mode}) · executed=${fmtInt(cogd.executed_size_count)}/${fmtInt(cogd.size_count)} (all=${cogd.all_sizes_executed}) · 0wei_parity=${cogd.all_exact_0wei_parity} (within_1bps=${cogd.all_within_1bps_parity}, max_drift=${cogd.max_abs_evm_vs_get_dy_drift_wei} wei / ${fmtInt(cogd.max_evm_vs_get_dy_drift_bps)} bps) · burn_0wei=${cogd.all_burn_eth_parity_0wei} · ${cogdProbeText} · ${cogdLbText}`,
      },
      {
        label: "Curve CryptoSwap + rETH.burn Osaka Gas Calibration (Measured vs 470k Baseline)",
        value: `ex_gas=med ${fmtInt(cogd.median_curve_exchange_gas)} / max ${fmtInt(cogd.max_curve_exchange_gas)} · burn_gas=med ${fmtInt(cogd.median_reth_burn_gas)} · ekubo_oh=${fmtInt(cogd.ekubo_first_hop_overhead_gas)} · cal_total=med ${fmtInt(cogd.median_calibrated_curve_tx_total_gas)} / max ${fmtInt(cogd.max_calibrated_curve_tx_total_gas)} vs ${fmtInt(cogd.conservative_baseline_gas)} -> rec=${fmtInt(cogd.recommended_calibrated_curve_tx_base_gas)} (${formatSignedInt(cogd.delta_vs_470k_gas)}) · verdict=${cogd.gas_calibration_verdict} (${cogdVerdictLabel}) · local_fork_only=${cogd.local_fork_only} · USD 0`,
      },
    );
  }
  if (cae?.available) {
    const caeReadinessLabel = formatCurveAdapterReadinessLabel(cae.contract_prototype_readiness);
    const caeMonText = cae.monitor_provided
      ? `monitor=verified (${short(cae.monitor_report_sha256, 12)})`
      : "monitor=absent";
    statsCards.push(
      {
        label: "Pre-Contract Curve Adapter EIP-170 Bytecode Audit (Runtime / Margin Projection)",
        value: `runtime=${fmtInt(cae.runtime_bytecode_bytes)}/${fmtInt(cae.eip170_limit_bytes)} B (rem=${formatSignedInt(cae.remaining_eip170_margin_bytes)} B) · budget=+${fmtInt(cae.estimated_curve_adapter_bytes)} B -> proj=${fmtInt(cae.projected_runtime_bytes)} B (proj_rem=${formatSignedInt(cae.projected_remaining_margin_bytes)} B vs floor=${fmtInt(cae.safe_margin_floor_bytes)} B, fits=${cae.fits_within_eip170_safely}) · initcode=${fmtInt(cae.creation_bytecode_bytes)}/${fmtInt(cae.eip3860_initcode_limit_bytes)} B (rem=${formatSignedInt(cae.remaining_eip3860_margin_bytes)} B)`,
      },
      {
        label: "Pre-Contract Curve Adapter 146 B Packed Codec & Monitor-Gated Readiness",
        value: `codec=${cae.selector_hex} (${fmtInt(cae.packed_calldata_bytes)} B, saved=${fmtInt(cae.calldata_bytes_saved_vs_standard_abi)} B vs ABI, non_colliding=${cae.selector_non_collision_verified}) · gas_2028=${fmtInt(cae.eip2028_calldata_gas)} / floor_7623=${fmtInt(cae.eip7623_calldata_floor_gas)} · ${caeMonText} · readiness=${cae.contract_prototype_readiness} (${caeReadinessLabel}) · contract_modified=${cae.contract_modified} · 0 RPC · USD 0`,
      },
    );
  }
  renderStats("radar-reth-stats", statsCards);

  const detailLines = [];
  if (rethBurn.available) {
    if (dq.available) {
      const pin = dq.plan_pin_matched === true
        ? "计划钉扎匹配"
        : dq.plan_pin_matched === false
          ? "计划钉扎未匹配"
          : "计划钉扎未知";
      const blockers = dq.fixed_size_blockers.length
        ? `阻塞项 ${dq.fixed_size_blockers.join(", ")}`
        : "无固定规格阻塞项";
      detailLines.push([
        `直接报价验证：${dq.status ?? "未知"}`,
        pin,
        `精确档位 ${fmtInt(dq.level_matches)} / 曲线配对 ${fmtInt(dq.curve_pairs)} / 已配对 ${fmtInt(dq.paired_transactions)} / 已知直连 ${fmtInt(dq.known_direct_transactions)}`,
        `配对占比 ${fmtInt(dq.paired_share_of_known_direct_bps)} bps`,
        `合并中位绝对误差 ${fmtInt(dq.pooled_median_abs_error_bps)} bps`,
        blockers,
      ].join(" · "));
    } else {
      detailLines.push("直接报价验证：未提供");
    }
    if (sp.available) {
      detailLines.push([
        `拆分路由回测：评估 ${fmtInt(sp.burns_evaluated)} 笔`,
        `多档可行 ${fmtInt(sp.multitick_feasible)} / 单档可行 ${fmtInt(sp.single_tick_feasible)}`,
        `挽救大额 Burn ${fmtInt(sp.mega_burns_rescued)}`,
        `拆分胜出 ${fmtInt(sp.split_wins_count)}`,
        `三路 Gas ${fmtInt(sp.tri_split_3leg_gas)}`,
        `相对最佳单路节省 ${fmtInt(sp.savings_vs_best_single_wei)} wei`,
        `Rust 校验差异 ${fmtInt(sp.rust_parity_mismatches)}`,
      ].join(" · "));
    } else {
      detailLines.push("拆分路由回测：未提供");
    }
  }

  const tableRows = campaign.available ? Object.entries(campaign.gates).map(rethGateRow) : [];
  if (hasWaveSections) {
    if (mp?.available) {
      const within1Text = mp.within_1_bps_hits != null ? fmtInt(mp.within_1_bps_hits) : "Unknown";
      const mpDetail = [
        `share_source=${mp.share_source}`,
        `strictly_causal_onchain_verified=${mp.strictly_causal_onchain_verified}`,
        `exact floor=${fmtInt(mp.floor_exact_hits)} / any=${fmtInt(mp.any_candidate_exact_hits)} / nat32=${fmtInt(mp.natural_32_exact_hits)} (tx=${fmtInt(mp.transactions)})`,
        `within_1_bps=${within1Text}`,
      ].join(" · ");
      detailLines.push(`Minipool Oracle [${shadowNonDirectBadge}] · ${mpDetail} · sha256=${short(mp.report_sha256, 12)}`);
      const causalBadge = badgeHtml(
        mp.strictly_causal_onchain_verified ? "causal_verified" : "diagnostic_only"
      );
      tableRows.push([
        esc("Minipool Oracle"),
        `${badgeHtml(shadowNonDirectBadge)} ${causalBadge}`,
        `${esc(mpDetail)} · ${digestHtml(mp.report_sha256)}`,
      ]);
    } else {
      detailLines.push("Minipool Oracle: Not loaded");
      tableRows.push([esc("Minipool Oracle"), badgeHtml("Not loaded"), esc("Not loaded")]);
    }

    if (wf?.available) {
      const natText = formatNaturalV4Summary(wf.natural_v4_swap_validation);
      const wfDetail = [
        `blocks=${fmtInt(wf.blocks_verified)}`,
        `timely_pairs=${fmtInt(wf.timely_publication_confirmed_pairs)}`,
        `two_hop_fills=${fmtInt(wf.total_two_hop_fills)} (parent_exact=${fmtInt(wf.parent_predicted_exact_hits)})`,
        `natural_v4=${natText}`,
      ].join(" · ");
      detailLines.push(`wstETH 2-Hop Forward [${shadowNonDirectBadge}] · ${wfDetail} · sha256=${short(wf.report_sha256, 12)}`);
      tableRows.push([
        esc("wstETH 2-Hop Forward"),
        badgeHtml(shadowNonDirectBadge),
        `${esc(wfDetail)} · ${digestHtml(wf.report_sha256)}`,
      ]);
    } else {
      detailLines.push("wstETH 2-Hop Forward: Not loaded");
      tableRows.push([esc("wstETH 2-Hop Forward"), badgeHtml("Not loaded"), esc("Not loaded")]);
    }

    if (ra?.available) {
      const winsText = formatRouteWins(ra.route_win_counts);
      const crossoversText = formatCrossoverMedians(ra.crossover_medians_gwei);
      const raParts = [
        `blocks=${fmtInt(ra.blocks_evaluated)}`,
        `overlap=${fmtInt(ra.overlap_blocks_count)}`,
        `wins=[${winsText}]`,
        `self_bid_collisions_admitted=${fmtInt(ra.self_bid_collisions_admitted)}`,
        `crossovers(${crossoversText})`,
      ];
      if (ra.rust_parity) {
        raParts.push(`rust_parity=[${formatRouteArbiterParityText(ra.rust_parity)}]`);
      }
      const raDetail = raParts.join(" · ");
      detailLines.push(`Route Arbiter [${shadowNonDirectBadge}] · ${raDetail} · sha256=${short(ra.report_sha256, 12)}`);
      const collisionBadge = ra.self_bid_collisions_admitted === 0
        ? badgeHtml("0 collisions")
        : badgeHtml("fail");
      const raBadges = ra.rust_parity
        ? `${badgeHtml(shadowNonDirectBadge)} ${collisionBadge} ${formatRouteArbiterParityBadges(ra.rust_parity)}`
        : `${badgeHtml(shadowNonDirectBadge)} ${collisionBadge}`;
      tableRows.push([
        esc("Route Arbiter"),
        raBadges,
        `${esc(raDetail)} · ${digestHtml(ra.report_sha256)}`,
      ]);
      if (ra.rust_parity?.joint_verdict) {
        const jv = ra.rust_parity.joint_verdict;
        const verdictLabel = jv.median_rust_us < 100
          ? "1-FFI Verdict (sub-100us)"
          : "1-FFI Verdict";
        const jvBadge = jv.all_exact_matched
          ? `${badgeHtml("pass")} ${badgeHtml("0 mismatches")} ${badgeHtml(`${fmtInt(jv.median_rust_us)} µs`)}`
          : `${badgeHtml("fail")} ${badgeHtml(`${fmtInt(jv.total_mismatches)} mismatches`)}`;
        const jvDetail = [
          `blocks=${fmtInt(jv.blocks_all_exact)}/${fmtInt(jv.blocks_compared)}`,
          `stress_verdicts=${fmtInt(jv.total_stress_verdicts_compared)}`,
          `crossovers=${fmtInt(jv.total_crossovers_compared)}`,
          `mismatches=${fmtInt(jv.total_mismatches)}`,
          `median py=${fmtInt(jv.median_python_us)} µs / rust=${fmtInt(jv.median_rust_us)} µs`,
          `speedup=${formatSpeedupRatio(jv.speedup_ratio)}`,
        ].join(" · ");
        tableRows.push([
          esc(`Route Arbiter · ${verdictLabel}`),
          `${badgeHtml(shadowNonDirectBadge)} ${jvBadge}`,
          esc(jvDetail),
        ]);
      }
      if (ra.rust_parity?.size_sweep) {
        const ss = ra.rust_parity.size_sweep;
        const capBadge = Object.hasOwn(ss, "capacity_mode")
          ? ` ${badgeHtml(`cap:${ss.capacity_mode}`)}`
          : "";
        const ssBadge = (ss.all_exact_matched
          ? `${badgeHtml("pass")} ${badgeHtml("0 mismatches")} ${badgeHtml(`${fmtInt(ss.median_rust_us)} µs`)}`
          : `${badgeHtml("fail")} ${badgeHtml(`${fmtInt(ss.total_mismatches)} mismatches`)}`) + capBadge;
        const ssWinsText = formatRouteWins(ss.optimal_route_win_counts);
        const ssDetailParts = [
          `blocks=${fmtInt(ss.blocks_all_exact)}/${fmtInt(ss.blocks_compared)}`,
          `sizes=${fmtInt(ss.total_sizes_compared)}`,
          `wins=[${ssWinsText}]`,
          `beats_fixed=${fmtInt(ss.optimal_size_beats_fixed_probe_blocks)}`,
          `eip4895_injected=${fmtInt(ss.eip4895_predicted_sizes_injected)}`,
        ];
        if (Object.hasOwn(ss, "capacity_mode")) {
          ssDetailParts.push(
            `capacity_mode=${ss.capacity_mode}`,
            `reverts_prevented=${fmtInt(ss.blocks_unbounded_would_revert)}/${fmtInt(ss.blocks_compared)}`,
            `capacity_exhausted=${fmtInt(ss.blocks_capacity_exhausted)}/${fmtInt(ss.blocks_compared)}`,
            `q_cap_injected=${fmtInt(ss.capacity_cap_sizes_injected)}`,
            `sizes_filtered=${fmtInt(ss.total_sizes_filtered_by_capacity)}/${fmtInt(ss.total_sizes_compared)}`,
          );
        }
        ssDetailParts.push(
          `mismatches=${fmtInt(ss.total_mismatches)}`,
          `median py=${fmtInt(ss.median_python_us)} µs / rust=${fmtInt(ss.median_rust_us)} µs`,
          `speedup=${formatSpeedupRatio(ss.speedup_ratio)}`,
        );
        tableRows.push([
          esc("Route Arbiter · 1-FFI Size Sweep (7-size)"),
          `${badgeHtml(shadowNonDirectBadge)} ${ssBadge}`,
          esc(ssDetailParts.join(" · ")),
        ]);
      }
    } else {
      detailLines.push("Route Arbiter: Not loaded");
      tableRows.push([esc("Route Arbiter"), badgeHtml("Not loaded"), esc("Not loaded")]);
    }

    if (ol?.available) {
      const tiersText = formatTierCounts(ol.tier_counts);
      const olParts = [
        `blocks=${fmtInt(ol.merged_blocks_count)}`,
        `pools=${fmtInt(ol.pool_count)}`,
        `tiers=[${tiersText}]`,
        `slow_to_fast_flips=${fmtInt(ol.slow_to_fast_flips)}`,
      ];
      if (ol.rust_parity) {
        olParts.push(`rust_parity=[${formatLifecycleParityText(ol.rust_parity)}]`);
      }
      const olDetail = olParts.join(" · ");
      detailLines.push(
        `Opportunity Lifecycle [${shadowNonDirectBadge}] · ${olDetail} · report_sha256=${short(ol.report_sha256, 12)} · model_sha256=${short(ol.model_sha256, 12)}`
      );
      let olBadges = `${badgeHtml(shadowNonDirectBadge)} ${badgeHtml(`flips=${fmtInt(ol.slow_to_fast_flips)}`)}`;
      let olDigestCell = `${esc(olDetail)} · report ${digestHtml(ol.report_sha256)} · model ${digestHtml(ol.model_sha256)}`;
      if (ol.rust_parity) {
        const lp = ol.rust_parity;
        const lpOk = lp.exact_model_sha256_matched && lp.exact_dict_matched && lp.mismatches_count === 0;
        const lpBadge = lpOk
          ? `${badgeHtml("pass")} ${badgeHtml("0 mismatches")} ${badgeHtml(`exact SHA-256 (${fmtInt(lp.rust_lifecycle_us)} µs)`)}`
          : `${badgeHtml("fail")} ${badgeHtml(`${fmtInt(lp.mismatches_count)} mismatches`)}`;
        olBadges = `${olBadges} ${lpBadge}`;
        olDigestCell = `${olDigestCell} · rust_model ${digestHtml(lp.rust_model_sha256)}`;
      }
      tableRows.push([
        esc("Opportunity Lifecycle"),
        olBadges,
        olDigestCell,
      ]);
      for (const [poolId, pool] of Object.entries(ol.pools_summary).sort(([a], [b]) => a.localeCompare(b))) {
        const poolLabel = `${esc(pool.venue)} (<span class="digest" title="${esc(poolId)}">${esc(short(poolId, 14))}</span>)`;
        const poolDetail = [
          `obs=${fmtInt(pool.observations_count)}`,
          `price_churn=${formatOptBps(pool.price_change_rate_bps)}`,
          `liq_churn=${formatOptBps(pool.liquidity_change_rate_bps)}`,
          `burn_comp=${formatOptBps(pool.burn_competition_rate_bps)}`,
          `lag1_surv=${formatOptBps(pool.lag1_survival_net_rate_bps)}`,
          `lag5_surv=${formatOptBps(pool.lag5_survival_net_rate_bps)}`,
        ].join(" · ");
        tableRows.push([
          poolLabel,
          `${badgeHtml(shadowNonDirectBadge)} ${badgeHtml(pool.scheduling_tier)}`,
          esc(poolDetail),
        ]);
      }
    } else {
      detailLines.push("Opportunity Lifecycle: Not loaded");
      tableRows.push([esc("Opportunity Lifecycle"), badgeHtml("Not loaded"), esc("Not loaded")]);
    }

    if (ca?.available) {
      const blockRange = ca.from_block !== null && ca.to_block !== null
        ? `${fmtInt(ca.from_block)}–${fmtInt(ca.to_block)}`
        : "Unknown";
      const caSummaryParts = [
        `runs=${fmtInt(ca.runs_scanned)} (raw_logs=${fmtInt(ca.raw_logs_verified_runs)})`,
        `blocks=${blockRange}`,
        `receipts=${fmtInt(ca.unique_receipts)} (conservation_verified=${fmtInt(ca.conservation_verified_count)})`,
        `burned=${fmtInt(ca.total_reth_burned_wei)} wei`,
        `redeemed=${fmtInt(ca.total_eth_redeemed_wei)} wei`,
        `unknown_size=${fmtInt(ca.unknown_burn_size_count)}`,
      ];
      if (ca.true_base_fee_regime_matrix) {
        caSummaryParts.push(`unknown_base_fee=${fmtInt(ca.unknown_base_fee_count)}`);
      }
      const caSummary = caSummaryParts.join(" · ");
      detailLines.push(
        `Campaign Attribution [${shadowNonDirectBadge}] · ${caSummary} · sha256=${short(ca.report_sha256, 12)}`
      );
      const rcSummary = attributionRouteClasses
        .map(rc => `${rc}=${fmtInt(ca.route_class_counts[rc])} (${fmtInt(ca.route_class_share_bps[rc])} bps, ${fmtInt(ca.route_class_reth_burned_wei[rc])} wei)`)
        .join(" · ");
      detailLines.push(`Campaign Attribution Route Classes: ${rcSummary}`);
      const bfSummary = attributionBaseFeeBuckets
        .map(key => {
          const b = ca.base_fee_regime_matrix[key];
          return `${key}=${fmtInt(b.total_receipts)} (direct=${fmtInt(b.route_class_share_bps.direct_eth_reth)} bps, 2hop=${fmtInt(b.route_class_share_bps.wsteth_two_hop)} bps, inv=${fmtInt(b.route_class_share_bps.inventory_only)} bps)`;
        })
        .join(" · ");
      detailLines.push(`Campaign Attribution Base-Fee Regimes: ${bfSummary}`);
      if (ca.true_base_fee_regime_matrix) {
        const tbfSummary = attributionBaseFeeBuckets
          .map(key => {
            const b = ca.true_base_fee_regime_matrix[key];
            return `${key}=${fmtInt(b.total_receipts)} (direct=${fmtInt(b.route_class_share_bps.direct_eth_reth)} bps, 2hop=${fmtInt(b.route_class_share_bps.wsteth_two_hop)} bps, inv=${fmtInt(b.route_class_share_bps.inventory_only)} bps)`;
          })
          .join(" · ");
        detailLines.push(
          `Campaign Attribution True baseFeePerGas Regimes (unknown=${fmtInt(ca.unknown_base_fee_count)}): ${tbfSummary}`
        );
      }
      if (ca.bidding_channel_matrix) {
        const bcSummary = attributionRouteClasses
          .map(rc => {
            const bc = ca.bidding_channel_matrix[rc];
            const medTip = bc.median_priority_fee_wei == null
              ? "Unknown"
              : `${fmtInt(bc.median_priority_fee_wei)} wei`;
            return `${rc}: zero_priority=${fmtInt(bc.zero_priority_fee_count)}/${fmtInt(bc.known_priority_fee_count)} (${fmtInt(bc.zero_priority_share_bps)} bps), eip1559_tip=${fmtInt(bc.positive_priority_fee_count)}, unk=${fmtInt(bc.unknown_priority_fee_count)}, tip_paid=${fmtInt(bc.priority_fee_paid_sum_wei)} wei, med_tip=${medTip}`;
          })
          .join(" · ");
        detailLines.push(
          `Campaign Attribution Bidding Channel (zero_priority coinbase.transfer proxy vs EIP-1559 tip): ${bcSummary}`
        );
      }
      if (ca.gas_used_by_route_class) {
        const guSummary = attributionRouteClasses
          .map(rc => {
            const gu = ca.gas_used_by_route_class[rc];
            return gu.n === 0
              ? `${rc}: n=0 (Unknown)`
              : `${rc}: n=${fmtInt(gu.n)} min=${fmtInt(gu.min)} p25=${fmtInt(gu.p25)} median=${fmtInt(gu.median)} p75=${fmtInt(gu.p75)} max=${fmtInt(gu.max)}`;
          })
          .join(" · ");
        detailLines.push(`Campaign Attribution Gas Used Quantiles: ${guSummary}`);
      }
      const burnersSummary = ca.top_burners.length
        ? ca.top_burners
            .map(b => `${b.address} (${fmtInt(b.receipt_count)} rcpts, ${fmtInt(b.share_bps)} bps, ${fmtInt(b.total_reth_burned_wei)} wei)`)
            .join(", ")
        : "none";
      detailLines.push(`Campaign Attribution Top Burners: ${burnersSummary}`);

      tableRows.push([
        esc("Campaign Attribution"),
        `${badgeHtml(shadowNonDirectBadge)} ${badgeHtml(`runs=${fmtInt(ca.runs_scanned)}`)}`,
        `${esc(caSummary)} · ${digestHtml(ca.report_sha256)}`,
      ]);
      for (const rc of attributionRouteClasses) {
        tableRows.push([
          esc(`Route Class · ${rc}`),
          `${badgeHtml(shadowNonDirectBadge)} ${badgeHtml(`${fmtInt(ca.route_class_share_bps[rc])} bps`)}`,
          esc(
            `receipts=${fmtInt(ca.route_class_counts[rc])} · ` +
            `share=${fmtInt(ca.route_class_share_bps[rc])} bps · ` +
            `reth_burned_wei=${fmtInt(ca.route_class_reth_burned_wei[rc])}`
          ),
        ]);
      }
      for (const key of attributionBaseFeeBuckets) {
        const bucket = ca.base_fee_regime_matrix[key];
        tableRows.push([
          esc(`Base-Fee Regime · ${key}`),
          `${badgeHtml(shadowNonDirectBadge)} ${badgeHtml(`rcpts=${fmtInt(bucket.total_receipts)}`)}`,
          esc(formatAttributionBucketDetail(bucket)),
        ]);
      }
      if (ca.true_base_fee_regime_matrix) {
        for (const key of attributionBaseFeeBuckets) {
          const bucket = ca.true_base_fee_regime_matrix[key];
          tableRows.push([
            esc(`True baseFeePerGas · ${key}`),
            `${badgeHtml(shadowNonDirectBadge)} ${badgeHtml(`rcpts=${fmtInt(bucket.total_receipts)}`)}`,
            esc(formatAttributionBucketDetail(bucket)),
          ]);
        }
      }
      if (ca.bidding_channel_matrix) {
        for (const rc of attributionRouteClasses) {
          const bc = ca.bidding_channel_matrix[rc];
          const medTip = bc.median_priority_fee_wei == null
            ? "Unknown"
            : `${fmtInt(bc.median_priority_fee_wei)} wei`;
          tableRows.push([
            esc(`Bidding Channel · ${rc}`),
            `${badgeHtml(shadowNonDirectBadge)} ${badgeHtml(`zero_prio=${fmtInt(bc.zero_priority_share_bps)} bps`)}`,
            esc(
              `zero_priority(coinbase.transfer proxy)=${fmtInt(bc.zero_priority_fee_count)} · ` +
              `eip1559_tip=${fmtInt(bc.positive_priority_fee_count)} · ` +
              `known=${fmtInt(bc.known_priority_fee_count)} · ` +
              `unknown=${fmtInt(bc.unknown_priority_fee_count)} · ` +
              `tip_paid=${fmtInt(bc.priority_fee_paid_sum_wei)} wei · ` +
              `median_tip=${medTip}`
            ),
          ]);
        }
      }
      if (ca.gas_used_by_route_class) {
        for (const rc of attributionRouteClasses) {
          const gu = ca.gas_used_by_route_class[rc];
          const guBadge = gu.n > 0 ? `med_gas=${fmtInt(gu.median)}` : "n=0";
          const guDetail = gu.n > 0
            ? `n=${fmtInt(gu.n)} · min=${fmtInt(gu.min)} · p25=${fmtInt(gu.p25)} · median=${fmtInt(gu.median)} · p75=${fmtInt(gu.p75)} · max=${fmtInt(gu.max)}`
            : "n=0 · gas_used=Unknown";
          tableRows.push([
            esc(`Gas Used · ${rc}`),
            `${badgeHtml(shadowNonDirectBadge)} ${badgeHtml(guBadge)}`,
            esc(guDetail),
          ]);
        }
      }
      for (const burner of ca.top_burners) {
        const burnerLabel = `Top Burner (<span class="digest" title="${esc(burner.address)}">${esc(short(burner.address, 14))}</span>)`;
        const burnerRcEntries = isPlainObject(burner.route_class_counts)
          ? attributionRouteClasses
              .filter(rc => (burner.route_class_counts[rc] ?? 0) > 0)
              .map(rc => `${rc}=${fmtInt(burner.route_class_counts[rc])}`)
          : [];
        const burnerDetail = [
          `receipts=${fmtInt(burner.receipt_count)}`,
          `reth_burned_wei=${fmtInt(burner.total_reth_burned_wei)}`,
          ...(burnerRcEntries.length ? [`routes=[${burnerRcEntries.join(", ")}]`] : []),
        ].join(" · ");
        tableRows.push([
          burnerLabel,
          `${badgeHtml(shadowNonDirectBadge)} ${badgeHtml(`${fmtInt(burner.share_bps)} bps`)}`,
          esc(burnerDetail),
        ]);
      }
    } else {
      detailLines.push("Campaign Attribution: Not loaded");
      tableRows.push([esc("Campaign Attribution"), badgeHtml("Not loaded"), esc("Not loaded")]);
    }

    if (cc?.available) {
      const cp = cc.campaign_progress;
      const ev = cc.empirical_regime_validation;
      const gb = cc.executor_gas_benchmarks;
      const pctText = formatBpsPct(cp.completion_bps);
      const invRisesText = ev.inventory_share_rises_with_base_fee === null
        ? "Unknown"
        : String(ev.inventory_share_rises_with_base_fee);
      const wstElimText = ev.wsteth_eliminated_above_0_6_gwei === null
        ? "Unknown"
        : String(ev.wsteth_eliminated_above_0_6_gwei);
      const ccSummaryParts = [
        `runs=${fmtInt(cp.runs_completed)}/${fmtInt(cp.target_runs)} (${pctText}, complete=${cp.campaign_complete})`,
        `blocks=${fmtInt(cp.from_block)}–${fmtInt(cp.to_block)} (span=${fmtInt(cp.blocks_span)}, zero_gap=${cp.zero_gap_verified})`,
        `receipts=${fmtInt(cp.unique_receipts)} (conservation=${fmtInt(cp.conservation_verified_count)})`,
        `gate=${cc.safety_and_gate_status.static_three_pool_5bps_gate_status}`,
      ];
      if (Object.hasOwn(cp, "seven_day_window_satisfied")) {
        ccSummaryParts.push(
          `forward_event_span_seconds=${cp.forward_event_span_seconds == null ? "Unknown" : fmtInt(cp.forward_event_span_seconds)}`,
          `seven_day_window_satisfied=${cp.seven_day_window_satisfied}`,
        );
      }
      const ccSummary = ccSummaryParts.join(" · ");
      detailLines.push(
        `7-Day Campaign Closeout [${shadowNonDirectBadge}] · ${ccSummary} · sha256=${short(cc.report_sha256, 12)}`
      );
      detailLines.push(
        `Campaign Closeout Regime Validation: ` +
        `inventory_share_rises_with_base_fee=${invRisesText} ` +
        `(low=${formatOptBps(ev.low_base_fee_inventory_share_bps)}, elevated=${formatOptBps(ev.elevated_base_fee_inventory_share_bps)}) · ` +
        `wsteth_eliminated_above_0_6_gwei=${wstElimText} ` +
        `(above_0_6_wsteth=${fmtInt(ev.high_base_fee_wsteth_receipts)}/${fmtInt(ev.above_0_6_gwei_total_receipts)}) · ` +
        `unknown_base_fee=${fmtInt(ev.unknown_base_fee_count)}`
      );
      const ccRowBadges = [
        badgeHtml(shadowNonDirectBadge),
        badgeHtml(`${fmtInt(cp.runs_completed)}/${fmtInt(cp.target_runs)} (${pctText})`),
        ...(Object.hasOwn(cp, "seven_day_window_satisfied")
          ? [
              badgeHtml(
                cp.seven_day_window_satisfied
                  ? "7.00-Day Window Certified"
                  : "7.00-Day Window IN_PROGRESS"
              ),
            ]
          : []),
        badgeHtml(`inventory_share_rises_with_base_fee=${invRisesText}`),
        badgeHtml(`wsteth_eliminated_above_0_6_gwei=${wstElimText}`),
      ];
      if (gb.pbs_drill_summary && Object.hasOwn(gb.pbs_drill_summary, "all_three_paths_executed_onchain")) {
        ccRowBadges.push(
          badgeHtml(`all_three_paths_executed_onchain=${gb.pbs_drill_summary.all_three_paths_executed_onchain}`)
        );
      }
      tableRows.push([
        esc("7-Day Campaign Closeout"),
        ccRowBadges.join(" "),
        `${esc(ccSummary)} · ${digestHtml(cc.report_sha256)}`,
      ]);
      if (gb.pbs_drill_summary && gb.osaka_anvil_vs_mainnet) {
        const pbs = gb.pbs_drill_summary;
        const gasSummaryParts = [];
        for (const mode of closeoutExecutorModes) {
          const cmp = gb.osaka_anvil_vs_mainnet[mode];
          if (!cmp) continue;
          const beatsText = cmp.beats_mainnet_min === null ? "Unknown" : String(cmp.beats_mainnet_min);
          const vsMedPct = formatSignedBpsPct(cmp.savings_vs_median_bps);
          const vsMinPct = formatSignedBpsPct(cmp.savings_vs_min_bps);
          gasSummaryParts.push(
            `${cmp.executor_mode}=${fmtInt(cmp.executed_gas_used)} gas vs ${cmp.mainnet_route_class} ` +
            `(vs_median=${vsMedPct}, vs_min=${vsMinPct}, beats_mainnet_min=${beatsText})`
          );
          const cmpBadges = [
            badgeHtml(shadowNonDirectBadge),
            ...(mode === "inventory" ? [badgeHtml("OasisInventoryBurnExecutor")] : []),
            badgeHtml(`beats_mainnet_min=${beatsText}`),
          ];
          if (cmp.savings_vs_median_bps !== null) {
            cmpBadges.push(badgeHtml(`vs_median=${vsMedPct}`));
          }
          const cmpDetail = [
            `hardfork=${pbs.hardfork}`,
            `executed_gas=${fmtInt(cmp.executed_gas_used)}`,
            `mainnet(n=${fmtInt(cmp.mainnet_sample_count)}, min=${cmp.mainnet_min_gas == null ? "Unknown" : fmtInt(cmp.mainnet_min_gas)}, p25=${cmp.mainnet_p25_gas == null ? "Unknown" : fmtInt(cmp.mainnet_p25_gas)}, median=${cmp.mainnet_median_gas == null ? "Unknown" : fmtInt(cmp.mainnet_median_gas)})`,
            `vs_median=${vsMedPct} (${cmp.delta_vs_median_gas == null ? "Unknown" : fmtInt(cmp.delta_vs_median_gas)} gas)`,
            `vs_min=${vsMinPct} (${cmp.delta_vs_min_gas == null ? "Unknown" : fmtInt(cmp.delta_vs_min_gas)} gas)`,
            `beats_mainnet_min=${beatsText}`,
            `scenarios=[${cmp.executed_scenarios.join(", ")}]`,
          ].join(" · ");
          tableRows.push([
            esc(`Osaka Anvil vs Mainnet · ${cmp.executor_mode} (${cmp.mainnet_route_class})`),
            cmpBadges.join(" "),
            esc(cmpDetail),
          ]);
        }
        const summaryItems = [...gasSummaryParts];
        if (Object.hasOwn(pbs, "all_three_paths_executed_onchain")) {
          summaryItems.push(
            `all_three_paths_executed_onchain=${pbs.all_three_paths_executed_onchain}`,
            `executed_inventory_gas_used=${pbs.executed_inventory_gas_used === null ? "Unknown" : fmtInt(pbs.executed_inventory_gas_used)}`
          );
        }
        if (summaryItems.length) {
          detailLines.push(
            `Campaign Closeout Osaka Anvil vs Mainnet (${pbs.hardfork} blk ${fmtInt(pbs.fork_block_number)}): ${summaryItems.join(" · ")}`
          );
        }
      }
    } else {
      detailLines.push("Campaign Closeout: Not loaded");
      tableRows.push([esc("Campaign Closeout"), badgeHtml("Not loaded"), esc("Not loaded")]);
    }

    if (ib?.available) {
      const dom = ib.inflow_dominance;
      const cl = ib.burn_clustering;
      const cf = ib.counterfactual_packed_gas_edge;
      const edgeTot = cf["0d_to_2d_total"];
      const domBucketLabel = dom.dominant_minipool_bucket ?? "N/A";
      const ibSummary = [
        `blocks=${fmtInt(ib.from_block)}–${fmtInt(ib.to_block)} (span=${fmtInt(ib.block_span)})`,
        `receipts=${fmtInt(dom.total_receipts)}`,
        `bundled_1d_plus=${fmtInt(dom.bundled_minipool_receipts)} (${formatBpsPct(dom.bundled_minipool_share_bps)})`,
        `packed_0d_1d_2d=${fmtInt(dom.packed_0d_1d_2d_coverage_receipts)} (${formatBpsPct(dom.packed_0d_1d_2d_coverage_bps)})`,
        `dominant=${domBucketLabel}`,
        `burns=${fmtInt(cl.total_burns)} (unique_blks=${fmtInt(cl.unique_burn_blocks)}, multi_blks=${fmtInt(cl.multi_burn_blocks)}, tx0=${fmtInt(cl.tx_index_0_count)})`,
      ].join(" · ");
      detailLines.push(
        `Inflow Event Backtest (0d-4+d) [${shadowNonDirectBadge}] · ${ibSummary} · sha256=${short(ib.report_sha256, 12)}`
      );
      const bucketBreakdown = inflowPackedBuckets
        .map(bName => {
          const e = cf.by_bucket[bName];
          return `${bName}:${fmtInt(e.gas_beats_observed_count)}/${fmtInt(e.receipts_evaluated)} (${formatBpsPct(e.gas_beats_observed_share_bps)}, delta=${fmtSignedInt(e.median_gas_delta)})`;
        })
        .join(", ");
      const gmDetail = ib.gas_model;
      const cfParts = [
        `counterfactual_only=true`,
        `executable_profit_guarantee=false`,
        `beats=${fmtInt(edgeTot.gas_beats_observed_count)}/${fmtInt(edgeTot.receipts_evaluated)} (${formatBpsPct(edgeTot.gas_beats_observed_share_bps)})`,
        `median_delta=${fmtSignedInt(edgeTot.median_gas_delta)} gas`,
        `base_fee_savings=${formatWeiToEth6(edgeTot.total_base_fee_savings_wei)} ETH`,
        `eff_fee_savings=${formatWeiToEth6(edgeTot.total_effective_fee_savings_wei)} ETH`,
        `elevated_ge_0_3_gwei=${formatWeiToEth6(edgeTot.elevated_base_fee_ge_0_3_gwei_savings_wei)} ETH`,
        `buckets=[${bucketBreakdown}]`,
      ];
      if (gmDetail && Object.hasOwn(gmDetail, "additional_minipool_gas_increment")) {
        cfParts.push(
          `dual_tier_gas=1st:+${fmtInt(gmDetail.minipool_gas_increment)}(${gmDetail.minipool_gas_increment_source}),2nd+:+${fmtInt(gmDetail.additional_minipool_gas_increment)}(${gmDetail.additional_minipool_gas_increment_source})`
        );
      }
      const cfSummary = cfParts.join(" · ");
      detailLines.push(`Inflow Event Counterfactual Gas Edge (0d-2d): ${cfSummary}`);
      tableRows.push(
        [
          esc("Inflow Event Backtest (0d-4+d)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`dominant=${domBucketLabel}`),
            badgeHtml(`1d+=${formatBpsPct(dom.bundled_minipool_share_bps)}`),
            badgeHtml(`0d-2d=${formatBpsPct(dom.packed_0d_1d_2d_coverage_bps)}`),
          ].join(" "),
          `${esc(ibSummary)} · ${digestHtml(ib.report_sha256)}`,
        ],
        [
          esc("Inflow Event Counterfactual Gas Edge (0d-2d)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml("counterfactual_only"),
            badgeHtml(`beats=${fmtInt(edgeTot.gas_beats_observed_count)}/${fmtInt(edgeTot.receipts_evaluated)}`),
          ].join(" "),
          esc(cfSummary),
        ],
      );
    } else if (ib !== null) {
      detailLines.push("Inflow Event Backtest: Not loaded");
      tableRows.push([esc("Inflow Event Backtest"), badgeHtml("Not loaded"), esc("Not loaded")]);
    }

    if (dp?.available) {
      const prov = dp.provenance;
      const cs = dp.current_state;
      const ds = dp.deposit_summary;
      const lag = dp.capture_lag_summary;
      const st = lag.lag_blocks_stats;
      const lagStatsText = st.n === 0
        ? "n=0"
        : `n=${fmtInt(st.n)} (min=${fmtInt(st.min)}, p25=${fmtInt(st.p25)}, med=${fmtInt(st.median)}, p75=${fmtInt(st.p75)}, max=${fmtInt(st.max)})`;
      const dpSummary = [
        `pool=${prov.deposit_pool_address}`,
        `blocks=${fmtInt(prov.from_block)}–${fmtInt(prov.to_block)} (span=${fmtInt(prov.block_span)})`,
        `deposits=${fmtInt(ds.total_deposits)} (whale=${fmtInt(ds.whale_deposits_ge_threshold)}, vol=${formatWeiToEth6(ds.total_deposit_eth_wei)} ETH)`,
        `burns=${fmtInt(ds.total_burns_in_window)} (${formatWeiToEth6(ds.total_burn_eth_wei)} ETH)`,
        `collateral=${formatWeiToEth6(cs.reth_total_collateral_wei)} ETH (max_burnable=${formatWeiToEth6(cs.max_burnable_reth_wei)} rETH)`,
        `rpc_reqs=${fmtInt(prov.requests_used)} (cost=${fmtInt(prov.rpc_cost_usd_micros)} micros)`,
      ].join(" · ");
      const lagSummary = [
        `horizon=${fmtInt(lag.max_lag_blocks)} blks`,
        `paired=${fmtInt(lag.paired_deposits)}/${fmtInt(ds.total_deposits)} (unpaired=${fmtInt(lag.unpaired_beyond_horizon)})`,
        `H+0=${fmtInt(lag.paired_same_block_h0)} (${formatBpsPct(lag.same_block_backrun_share_bps)})`,
        `H+1=${fmtInt(lag.paired_within_1_block)} (${formatBpsPct(lag.within_1_block_capture_share_bps)})`,
        `H+5=${fmtInt(lag.paired_within_5_blocks)} (${formatBpsPct(lag.within_5_block_capture_share_bps)})`,
        `whale_H+0=${fmtInt(lag.whale_paired_same_block_h0)}/${fmtInt(ds.whale_deposits_ge_threshold)} (${formatBpsPct(lag.whale_same_block_share_bps)})`,
        `lag=${lagStatsText}`,
      ].join(" · ");
      detailLines.push(
        `0d Deposit Pool (Live Resolved) [${shadowNonDirectBadge}] · ${dpSummary} · sha256=${short(dp.report_sha256, 12)}`
      );
      detailLines.push(`0d Deposit Capture Lag & Survival: ${lagSummary}`);
      tableRows.push(
        [
          esc("0d Deposit Pool (Live Resolved)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`deposits=${fmtInt(ds.total_deposits)}`),
            badgeHtml(`whale=${fmtInt(ds.whale_deposits_ge_threshold)}`),
            badgeHtml(`H+0=${formatBpsPct(lag.same_block_backrun_share_bps)}`),
          ].join(" "),
          `${esc(dpSummary)} · ${digestHtml(dp.report_sha256)}`,
        ],
        [
          esc("0d Deposit Capture Lag & Survival"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`H+1=${formatBpsPct(lag.within_1_block_capture_share_bps)}`),
            badgeHtml(`H+5=${formatBpsPct(lag.within_5_block_capture_share_bps)}`),
            badgeHtml(`whale_H+0=${formatBpsPct(lag.whale_same_block_share_bps)}`),
          ].join(" "),
          esc(lagSummary),
        ],
      );
    } else if (dp !== null) {
      detailLines.push("0d Deposit Pool Probe: Not loaded");
      tableRows.push([esc("0d Deposit Pool Probe"), badgeHtml("Not loaded"), esc("Not loaded")]);
    }

    if (ms?.available) {
      const prov = ms.provenance;
      const ns = ms.network_state;
      const ss = ms.scan_summary;
      const msSummary = [
        `mgr=${prov.minipool_manager_address}`,
        `blk=${fmtInt(prov.block_number)}`,
        `mode=${prov.scan_mode}`,
        `sampled=${fmtInt(ss.minipools_sampled)}/${fmtInt(ns.total_minipools_on_chain)} (staking_onchain=${fmtInt(ns.staking_minipools_on_chain)}, fail=${fmtInt(ss.multicall_failures)})`,
        `eligible=${fmtInt(ss.eligible_rewards_only_count)} (refund_only=${fmtInt(ss.excluded_refund_only_count)}, >=8eth=${fmtInt(ss.excluded_above_8eth_count)})`,
        `rpc_reqs=${fmtInt(prov.requests_used)} (cost=${fmtInt(prov.rpc_cost_usd_micros)} micros)`,
      ].join(" · ");
      const msEcon = [
        `top1=${formatWeiToEth6(ss.top_1_protocol_share_eth_wei)} ETH`,
        `top2=${formatWeiToEth6(ss.top_2_protocol_share_eth_wei)} ETH`,
        `top8=${formatWeiToEth6(ss.top_8_protocol_share_eth_wei)} ETH (+${formatWeiToEth6(ss.top_8_max_additional_burnable_reth_wei)} rETH)`,
        `total_proto=${formatWeiToEth6(ss.total_protocol_share_eth_wei)} ETH`,
        `gas_ref=51.5k/44.9k (${fmtInt(ss.empirical_first_minipool_gas)}/${fmtInt(ss.empirical_additional_minipool_gas)} gas)`,
        `be_100bps=${fmtInt(ss.candidates_above_1st_mp_gas_breakeven_100bps)}/${fmtInt(ss.eligible_rewards_only_count)} (>=${formatWeiToEth6(ss.min_protocol_share_to_cover_1st_mp_gas_at_100bps_wei)} ETH)`,
      ].join(" · ");
      detailLines.push(
        `Active Minipool Scan [${shadowNonDirectBadge}] · ${msSummary} · sha256=${short(ms.report_sha256, 12)}`
      );
      detailLines.push(`Active Minipool Economics (51.5k/44.9k Gas Ref): ${msEcon}`);
      tableRows.push(
        [
          esc("Active Minipool Scan (Live Multicall3)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`eligible=${fmtInt(ss.eligible_rewards_only_count)}/${fmtInt(ss.minipools_sampled)}`),
            badgeHtml(`refund_only=${fmtInt(ss.excluded_refund_only_count)}`),
          ].join(" "),
          `${esc(msSummary)} · ${digestHtml(ms.report_sha256)}`,
        ],
        [
          esc("Active Minipool Economics (51.5k/44.9k)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`top8=${formatWeiToEth6(ss.top_8_protocol_share_eth_wei)} ETH`),
            badgeHtml(`BE=${fmtInt(ss.candidates_above_1st_mp_gas_breakeven_100bps)}/${fmtInt(ss.eligible_rewards_only_count)}`),
          ].join(" "),
          esc(msEcon),
        ],
      );
    } else if (ms !== null) {
      detailLines.push("Active Minipool Scan: Not loaded");
      tableRows.push([esc("Active Minipool Scan"), badgeHtml("Not loaded"), esc("Not loaded")]);
    }

    if (ep?.available) {
      const prov = ep.provenance;
      const ws = ep.withdrawal_summary;
      const co = ep.cooccurrence_summary;
      const lag = ep.capture_lag_summary;
      const st = lag.lag_blocks_stats;
      const lagStatsText = st.n === 0
        ? "n=0"
        : `n=${fmtInt(st.n)} (min=${fmtInt(st.min)}, p25=${fmtInt(st.p25)}, med=${fmtInt(st.median)}, p75=${fmtInt(st.p75)}, max=${fmtInt(st.max)})`;
      const epSummary = [
        `mgr=${prov.minipool_manager_address}`,
        `blocks=${fmtInt(prov.from_block)}–${fmtInt(prov.to_block)} (${fmtInt(prov.block_count)} blks)`,
        `rp_sweeps=${fmtInt(ws.rp_rewards_sweep_count)} (full_exits=${fmtInt(ws.rp_full_exit_ge_8eth_count)}, rp_share=${formatBpsPct(ws.rp_withdrawal_share_bps)})`,
        `sweep_vol=${formatWeiToEth6(ws.rp_rewards_sweep_eth_wei)} ETH (max=${formatWeiToEth6(ws.max_rp_rewards_sweep_eth_wei)} ETH)`,
        `k>=2=${fmtInt(co.multi_sweep_blocks_ge_2)}/${fmtInt(prov.block_count)} (max_blk=${fmtInt(co.max_rp_sweeps_in_single_block)})`,
        `rpc_reqs=${fmtInt(prov.requests_used)} (cost=${fmtInt(prov.rpc_cost_usd_micros)} micros)`,
      ].join(" · ");
      const epCapture = [
        `horizon=${fmtInt(lag.max_lag_blocks)} blks`,
        `paired=${fmtInt(lag.paired_rewards_sweeps)}/${fmtInt(ws.rp_rewards_sweep_count)} (unpaired=${fmtInt(lag.unpaired_rewards_sweeps)})`,
        `same_tx_burn=${fmtInt(lag.same_tx_burn_paired_count)}`,
        `H+0=${fmtInt(lag.paired_same_block_h0)} (${formatBpsPct(lag.same_block_capture_share_bps)})`,
        `H+1=${fmtInt(lag.paired_within_1_block)} (${formatBpsPct(lag.within_1_block_capture_share_bps)})`,
        `H+5=${fmtInt(lag.paired_within_5_blocks)} (${formatBpsPct(lag.within_5_block_capture_share_bps)})`,
        `lag=${lagStatsText}`,
      ].join(" · ");
      detailLines.push(
        `EIP-4895 Withdrawal Probe [${shadowNonDirectBadge}] · ${epSummary} · sha256=${short(ep.report_sha256, 12)}`
      );
      detailLines.push(`EIP-4895 Causal Deposit+Burn Capture: ${epCapture}`);
      tableRows.push(
        [
          esc("EIP-4895 Withdrawal Probe (Live Mainnet)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`blks=${fmtInt(prov.block_count)}`),
            badgeHtml(`sweeps=${fmtInt(ws.rp_rewards_sweep_count)}`),
            badgeHtml(`k>=2=${fmtInt(co.multi_sweep_blocks_ge_2)}`),
          ].join(" "),
          `${esc(epSummary)} · ${digestHtml(ep.report_sha256)}`,
        ],
        [
          esc("EIP-4895 Causal Deposit+Burn Capture"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`H+0=${formatBpsPct(lag.same_block_capture_share_bps)}`),
            badgeHtml(`H+1=${formatBpsPct(lag.within_1_block_capture_share_bps)}`),
            badgeHtml(`burn=${fmtInt(lag.same_tx_burn_paired_count)}`),
          ].join(" "),
          esc(epCapture),
        ],
      );
    } else if (ep !== null) {
      detailLines.push("EIP-4895 Withdrawal Probe: Not loaded");
      tableRows.push([esc("EIP-4895 Withdrawal Probe"), badgeHtml("Not loaded"), esc("Not loaded")]);
    }

    if (it?.available) {
      const prov = it.provenance;
      const s = it.summary;
      const byCls = it.by_source_class;
      const domEvent = s.dominant_event_source ?? "N/A";
      const domEth = s.dominant_eth_source ?? "N/A";
      const itSummary = [
        `blocks=${fmtInt(prov.from_block)}–${fmtInt(prov.to_block)} (${fmtInt(prov.block_span)} blks)`,
        `deposited=${fmtInt(s.total_ether_deposited_events)} (${fmtInt(s.total_unique_senders)} senders, ${formatWeiToEth6(s.total_deposited_eth_wei)} ETH)`,
        `burned=${fmtInt(s.total_tokens_burned_events)} (${formatWeiToEth6(s.total_burned_eth_wei)} ETH)`,
        `same_tx_burn=${fmtInt(s.same_tx_burn_bundled_events)} (${formatBpsPct(s.same_tx_burn_bundled_share_bps)})`,
        `same_blk_burn=${fmtInt(s.same_block_burn_events)} (${formatBpsPct(s.same_block_burn_share_bps)})`,
        `rpc_reqs=${fmtInt(prov.requests_used)} (cost=${fmtInt(prov.rpc_cost_usd_micros)} micros)`,
      ].join(" · ");
      const itClasses = [
        `saturn1_distribute=${fmtInt(s.distribute_noarg_events)} (${formatBpsPct(s.distribute_noarg_event_share_bps)} ev / ${formatBpsPct(s.distribute_noarg_eth_share_bps)} ETH)`,
        `dom_event=${domEvent}`,
        `dom_eth=${domEth}`,
        ...inflowTaxonomySourceClasses.map(
          cls =>
            `${cls}=${fmtInt(byCls[cls].events_count)}/${formatWeiToEth6(byCls[cls].total_eth_wei)}ETH`
        ),
      ].join(" · ");
      detailLines.push(
        `Inflow Taxonomy Probe [${shadowNonDirectBadge}] · ${itSummary} · sha256=${short(it.report_sha256, 12)}`
      );
      detailLines.push(`Saturn-1 distribute() & Source Classes: ${itClasses}`);
      tableRows.push(
        [
          esc("Inflow Taxonomy Probe (Live Mainnet)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`events=${fmtInt(s.total_ether_deposited_events)}`),
            badgeHtml(`senders=${fmtInt(s.total_unique_senders)}`),
            badgeHtml(`dom=${domEvent}`),
          ].join(" "),
          `${esc(itSummary)} · ${digestHtml(it.report_sha256)}`,
        ],
        [
          esc("Saturn-1 distribute() & Source Classes"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`noarg=${formatBpsPct(s.distribute_noarg_event_share_bps)}`),
            badgeHtml(`eth=${formatBpsPct(s.distribute_noarg_eth_share_bps)}`),
            badgeHtml(`tx_burn=${formatBpsPct(s.same_tx_burn_bundled_share_bps)}`),
          ].join(" "),
          esc(itClasses),
        ],
      );
    } else if (it !== null) {
      detailLines.push("Inflow Taxonomy Probe: Not loaded");
      tableRows.push([esc("Inflow Taxonomy Probe"), badgeHtml("Not loaded"), esc("Not loaded")]);
    }

    if (sat?.available) {
      const prov = sat.provenance;
      const ps = sat.protocol_state;
      const s = sat.summary;
      const top0 = sat.candidates[0] ?? null;
      const topLocked = sat.exit_locked_megapools[0] ?? null;
      const satSummary = [
        `block=${fmtInt(prov.block_number)} (${prov.scan_mode})`,
        `nodes=${fmtInt(ps.nodes_scanned)}/${fmtInt(ps.total_nodes_onchain)}`,
        `megapools=${fmtInt(s.megapools_deployed)} (vals=${fmtInt(s.megapools_active_validators_total)}, bal=${fmtInt(s.megapools_with_balance)}, refund_only=${fmtInt(s.megapools_refund_only)}, dist=${fmtInt(s.megapools_distributable)}, exit_locked=${fmtInt(s.megapools_exit_locked)})`,
        `node_dist=${fmtInt(s.node_distributors_initialised)} (bal=${fmtInt(s.node_distributors_with_balance)}, dist=${fmtInt(s.node_distributors_distributable)})`,
        `rpc_reqs=${fmtInt(prov.requests_used)} (cost=${fmtInt(prov.rpc_cost_usd_micros)} micros)`,
      ].join(" · ");
      const satEcon = [
        `total_proto=${formatWeiToEth6(s.total_protocol_share_eth_wei)} ETH`,
        `mp_proto=${formatWeiToEth6(s.megapool_protocol_share_eth_wei)} ETH (refund=${formatWeiToEth6(s.megapool_refund_balance_eth_wei)} ETH)`,
        `nd_proto=${formatWeiToEth6(s.node_distributor_protocol_share_eth_wei)} ETH`,
        `exit_locked=${fmtInt(s.megapools_exit_locked)} (${formatWeiToEth6(s.megapool_exit_locked_protocol_share_eth_wei)} ETH rETH / ${formatWeiToEth6(s.megapool_exit_locked_distributable_eth_wei)} ETH dist)`,
        `gas=${fmtInt(prov.megapool_gas_cost)}/${fmtInt(prov.node_distributor_gas_cost)}`,
        `be_100bps=${fmtInt(s.candidates_exceeding_100bps_breakeven)}/${fmtInt(s.total_distributable_candidates)} (base_fee=${formatWeiToGwei3(prov.base_fee_per_gas_wei)} gwei)`,
        top0
          ? `top1=${top0.source_kind}:${short(top0.address, 12)} (${formatWeiToEth6(top0.protocol_share_eth_wei)} ETH, BE ${formatWeiToGwei3(top0.breakeven_base_fee_wei)} gwei)`
          : "top1=none",
        topLocked
          ? `top_locked=${short(topLocked.address, 12)} (${formatWeiToEth6(topLocked.protocol_share_eth_wei)} ETH, exiting=${fmtInt(topLocked.exiting_validator_count)})`
          : "top_locked=none",
      ].join(" · ");
      detailLines.push(
        `Saturn-1 Pending-Rewards Scan [${shadowNonDirectBadge}] · ${satSummary} · sha256=${short(sat.report_sha256, 12)}`
      );
      detailLines.push(`Saturn-1 Distributable Economics & Breakeven: ${satEcon}`);
      tableRows.push(
        [
          esc("Saturn-1 Pending-Rewards Scan (Live Mainnet)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`MP=${fmtInt(s.megapools_distributable)}/${fmtInt(s.megapools_deployed)}`),
            badgeHtml(`lock=${fmtInt(s.megapools_exit_locked)}`),
            badgeHtml(`ND=${fmtInt(s.node_distributors_distributable)}/${fmtInt(s.node_distributors_initialised)}`),
            badgeHtml(`cands=${fmtInt(s.total_distributable_candidates)}`),
          ].join(" "),
          `${esc(satSummary)} · ${digestHtml(sat.report_sha256)}`,
        ],
        [
          esc("Saturn-1 Distributable Economics & Breakeven"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`proto=${formatWeiToEth6(s.total_protocol_share_eth_wei)} ETH`),
            badgeHtml(`lock=${formatWeiToEth6(s.megapool_exit_locked_protocol_share_eth_wei)} ETH`),
            badgeHtml(`BE=${fmtInt(s.candidates_exceeding_100bps_breakeven)}/${fmtInt(s.total_distributable_candidates)}`),
          ].join(" "),
          esc(satEcon),
        ],
      );
    } else if (sat !== null) {
      detailLines.push("Saturn-1 Pending-Rewards Scan: Not loaded");
      tableRows.push([esc("Saturn-1 Pending-Rewards Scan"), badgeHtml("Not loaded"), esc("Not loaded")]);
    }

    if (wes?.available) {
      const prov = wes.provenance;
      const s = wes.summary;
      const wesSummary = [
        `cl_blk=${fmtInt(prov.cl_probe_block_number)}`,
        `mode=${prov.exit_input_mode}`,
        `events=${fmtInt(s.events_modeled)}`,
        `collateral=${formatWeiToEth6(s.total_eth_collateral_modeled_wei)} ETH`,
        `max_burn=${formatWeiToEth6(s.total_max_burnable_reth_wei)} rETH`,
        `wsteth=${s.wsteth_two_hop_enabled}`,
        `rpc_cost=${fmtInt(prov.rpc_cost_usd_micros)} micros`,
      ].join(" · ");
      const wesEcon = [
        `split_beats_single=${fmtInt(s.multivenue_split_beats_single_cells)}/${fmtInt(s.total_regime_cells)}`,
        `inv_dominates=${fmtInt(s.inventory_dominates_cells)}/${fmtInt(s.total_regime_cells)}`,
        `opt_cap=${formatWeiToEth6(s.optimal_winner_inventory_cap_reth_wei)} rETH`,
        `max_split_gain=+${formatWeiToEth6(s.max_multivenue_split_gain_vs_single_wei)} ETH`,
        `max_hybrid_gain=${formatSignedWeiToEth6(s.max_hybrid_gain_vs_inventory_only_wei)} ETH`,
        `avg_util=${formatBpsPct(s.average_optimal_burn_utilization_bps)}`,
      ].join(" · ");
      detailLines.push(
        `Whale 0d Exit Split Analysis [${shadowNonDirectBadge}] · ${wesSummary} · sha256=${short(wes.report_sha256, 12)}`
      );
      detailLines.push(`Whale 0d Split Regime & Capital Efficiency: ${wesEcon}`);
      tableRows.push(
        [
          esc("Whale 0d Exit Split Analysis (CL Counterfactual)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`events=${fmtInt(s.events_modeled)}`),
            badgeHtml(`split=${fmtInt(s.multivenue_split_beats_single_cells)}/${fmtInt(s.total_regime_cells)}`),
            badgeHtml(`wstETH=${s.wsteth_two_hop_enabled ? "ON" : "OFF"}`),
          ].join(" "),
          `${esc(wesSummary)} · ${digestHtml(wes.report_sha256)}`,
        ],
        [
          esc("Whale 0d Split Regime & Capital Efficiency"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`inv=${fmtInt(s.inventory_dominates_cells)}/${fmtInt(s.total_regime_cells)}`),
            badgeHtml(`cap=${formatWeiToEth6(s.optimal_winner_inventory_cap_reth_wei)} rETH`),
          ].join(" "),
          esc(wesEcon),
        ],
      );
    } else if (wes !== null) {
      detailLines.push("Whale 0d Exit Split Analysis: Not loaded");
      tableRows.push([esc("Whale 0d Exit Split Analysis"), badgeHtml("Not loaded"), esc("Not loaded")]);
    }

    if (seu?.available) {
      const prov = seu.provenance;
      const s = seu.summary;
      const top = seu.top_imminent_unlock;
      const seuSummary = [
        `block=${fmtInt(prov.block_number)}`,
        `watched=${fmtInt(s.watched_count)} (locked=${fmtInt(s.still_exit_locked_count)}, callable=${fmtInt(s.unlocked_callable_count)}, swept=${fmtInt(s.unlocked_swept_count)})`,
        `exiting_vals=${fmtInt(s.total_exiting_validators)} (pubkeys=${fmtInt(s.total_pubkeys_captured)})`,
        `log_span=${fmtInt(prov.log_scan_blocks)} blks`,
        `rpc_reqs=${fmtInt(prov.requests_used)} (cost=${fmtInt(prov.rpc_cost_usd_micros)} micros)`,
      ].join(" · ");
      const seuEcon = [
        `locked_proto=${formatWeiToEth6(s.total_locked_protocol_share_eth_wei)} ETH`,
        `callable_proto=${formatWeiToEth6(s.total_callable_protocol_share_eth_wei)} ETH`,
        `delta=${formatSignedWeiToEth6(s.total_protocol_share_delta_wei)} ETH`,
        `unlock_events=${fmtInt(s.unlock_deposit_events_observed)} (bundled_burns=${fmtInt(s.unlock_same_tx_bundled_burns_observed)})`,
        top
          ? `top_imminent=${top.status}:${short(top.address, 12)} (${fmtInt(top.exiting_validator_count)} exiting, ${formatWeiToEth6(top.protocol_share_eth_wei)} ETH)`
          : "top_imminent=none",
      ].join(" · ");
      detailLines.push(
        `Saturn-1 Exit Unlock Monitor [${shadowNonDirectBadge}] · ${seuSummary} · sha256=${short(seu.report_sha256, 12)}`
      );
      detailLines.push(`Saturn-1 Unlock Value, Pubkeys & Top Imminent: ${seuEcon}`);
      tableRows.push(
        [
          esc("Saturn-1 Exit Unlock Monitor (Live Mainnet)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`locked=${fmtInt(s.still_exit_locked_count)}/${fmtInt(s.watched_count)}`),
            badgeHtml(`callable=${fmtInt(s.unlocked_callable_count)}`),
            badgeHtml(`pubkeys=${fmtInt(s.total_pubkeys_captured)}`),
          ].join(" "),
          `${esc(seuSummary)} · ${digestHtml(seu.report_sha256)}`,
        ],
        [
          esc("Saturn-1 Unlock Value, Pubkeys & Top Imminent"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`locked=${formatWeiToEth6(s.total_locked_protocol_share_eth_wei)} ETH`),
            badgeHtml(`events=${fmtInt(s.unlock_deposit_events_observed)}`),
          ].join(" "),
          esc(seuEcon),
        ],
      );
    } else if (seu !== null) {
      detailLines.push("Saturn-1 Exit Unlock Monitor: Not loaded");
      tableRows.push([esc("Saturn-1 Exit Unlock Monitor"), badgeHtml("Not loaded"), esc("Not loaded")]);
    }

    if (wod?.available) {
      const prov = wod.provenance;
      const s = wod.summary;
      const wodSummary = [
        `fork_blk=${fmtInt(prov.fork_block_number)}`,
        `hardfork=${prov.hardfork}`,
        `deposit=${formatWeiToEth6(prov.synthetic_whale_deposit_eth_wei)} ETH`,
        `max_burn=${formatWeiToEth6(prov.max_burnable_reth_wei)} rETH`,
        `passed=${fmtInt(s.strategies_passed_count)}/${fmtInt(s.strategies_executed_count)}`,
        `zero_residuals=${s.all_zero_wei_residuals}`,
        `real_state_only=${wod.real_state_only}`,
      ].join(" · ");
      const gasSummary = Object.entries(s.gas_used_by_strategy)
        .map(([k, v]) => `${k}=${fmtInt(v)}`)
        .join(", ");
      const wodEcon = [
        `tri_entrypoint=${s.tri_split_active_entrypoint}`,
        `tri_beats_light_all=${s.tri_split_beats_inventory_light_all_base_fees}`,
        `gas=[${gasSummary}]`,
      ].join(" · ");
      detailLines.push(
        `Whale 24-ETH Osaka Fork Drill [${shadowNonDirectBadge}] · ${wodSummary} · sha256=${short(wod.report_sha256, 12)}`
      );
      detailLines.push(`Osaka Drill Tri-Split & Gas Profile: ${wodEcon}`);
      tableRows.push(
        [
          esc("Whale 24-ETH Osaka Fork Drill (Synthetic)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`real_state_only=${wod.real_state_only}`),
            badgeHtml(`passed=${fmtInt(s.strategies_passed_count)}/${fmtInt(s.strategies_executed_count)}`),
            badgeHtml(`zero_res=${s.all_zero_wei_residuals}`),
          ].join(" "),
          `${esc(wodSummary)} · ${digestHtml(wod.report_sha256)}`,
        ],
        [
          esc("Osaka Drill Tri-Split & Gas Profile"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(s.tri_split_active_entrypoint),
            badgeHtml(`beats_light=${s.tri_split_beats_inventory_light_all_base_fees}`),
          ].join(" "),
          esc(wodEcon),
        ],
      );
    } else if (wod !== null) {
      detailLines.push("Whale 24-ETH Osaka Fork Drill: Not loaded");
      tableRows.push([esc("Whale 24-ETH Osaka Fork Drill"), badgeHtml("Not loaded"), esc("Not loaded")]);
    }

    if (bcd?.available) {
      const prov = bcd.provenance;
      const s = bcd.summary;
      const nxt = bcd.next_unlock;
      const bcdSummary = [
        `head_slot=${fmtInt(prov.head_slot)}`,
        `head_epoch=${fmtInt(prov.head_epoch)}`,
        `state=${prov.state_id}`,
        `mps=${fmtInt(s.megapools_tracked)}`,
        `vals=${fmtInt(s.validators_resolved)}/${fmtInt(s.validators_requested)}`,
        `slashed=${fmtInt(s.slashed_validators_total)}`,
        `ready_fb=${fmtInt(s.ready_for_final_balance_total)}`,
        `rpc_reqs=${fmtInt(prov.requests_used)}`,
      ].join(" · ");
      const bcdEcon = [
        `ready_now=${fmtInt(s.megapools_ready_now)} (${formatWeiToEth6(s.ready_now_protocol_share_eth_wei)} ETH)`,
        `imminent_24h=${fmtInt(s.megapools_imminent_lt_24h)} (${formatWeiToEth6(s.imminent_24h_protocol_share_eth_wei)} ETH)`,
        `locked=${formatWeiToEth6(s.total_locked_protocol_share_eth_wei)} ETH`,
        nxt
          ? `next=${nxt.unlock_readiness}:${short(nxt.address, 12)} (${formatCountdownSeconds(nxt.seconds_until_unlock)}, max_ep=${nxt.max_withdrawable_epoch === null ? "N/A" : fmtInt(nxt.max_withdrawable_epoch)})`
          : "next=none",
      ].join(" · ");
      detailLines.push(
        `Beacon Unlock Countdown [${shadowNonDirectBadge}] · ${bcdSummary} · sha256=${short(bcd.report_sha256, 12)}`
      );
      detailLines.push(`Beacon Readiness & Next Unlock Horizon: ${bcdEcon}`);
      tableRows.push(
        [
          esc("Beacon Unlock Countdown (Eth2 REST API)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`epoch=${fmtInt(prov.head_epoch)}`),
            badgeHtml(`ready_now=${fmtInt(s.megapools_ready_now)}`),
            badgeHtml(`slashed=${fmtInt(s.slashed_validators_total)}`),
          ].join(" "),
          `${esc(bcdSummary)} · ${digestHtml(bcd.report_sha256)}`,
        ],
        [
          esc("Beacon Readiness & Next Unlock Horizon"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`<24h=${fmtInt(s.megapools_imminent_lt_24h)}`),
            badgeHtml(`locked=${formatWeiToEth6(s.total_locked_protocol_share_eth_wei)} ETH`),
          ].join(" "),
          esc(bcdEcon),
        ],
      );
    } else if (bcd !== null) {
      detailLines.push("Beacon Unlock Countdown: Not loaded");
      tableRows.push([esc("Beacon Unlock Countdown"), badgeHtml("Not loaded"), esc("Not loaded")]);
    }

    if (ddw?.available) {
      const prov = ddw.provenance;
      const cap = ddw.capacity_diagnostics;
      const s = ddw.summary;
      const ddwSummary = [
        `cl_blk=${fmtInt(prov.cl_probe_block_number)}`,
        `curve=${prov.wsteth_curve_source}`,
        `2tx_wins=${fmtInt(s.dual_2tx_wins_count)}/${fmtInt(s.total_cells)}`,
        `1tx_cf_wins=${fmtInt(s.dual_1tx_wins_count)}/${fmtInt(s.total_cells)}`,
        `flips=${fmtInt(s.counterfactual_1tx_winner_flip_count)}`,
        `recommend_1tx=${s.recommend_new_1tx_contract_entrypoint}`,
      ].join(" · ");
      const ddwEcon = [
        `max_fillable=${formatWeiToEth6(cap.combined_disjoint_max_fillable_reth_wei)} rETH`,
        `max_2tx_gain=+${formatWeiToEth6(s.max_dual_2tx_gain_vs_single_wei)} ETH`,
        `max_1tx_save=${formatWeiToEth6(s.max_atomic_1tx_gas_savings_wei)} ETH`,
      ].join(" · ");
      detailLines.push(
        `Dual-Deep Whale Split Analysis [${shadowNonDirectBadge}] · ${ddwSummary} · sha256=${short(ddw.report_sha256, 12)}`
      );
      detailLines.push(`Dual-Deep Whale Split Economics: ${ddwEcon}`);
      tableRows.push(
        [
          esc("Dual-Deep Whale Split (Zero-RPC)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`2tx_wins=${fmtInt(s.dual_2tx_wins_count)}/${fmtInt(s.total_cells)}`),
            badgeHtml(`recommend_1tx=${s.recommend_new_1tx_contract_entrypoint}`),
          ].join(" "),
          `${esc(ddwSummary)} · ${digestHtml(ddw.report_sha256)}`,
        ],
        [
          esc("Dual-Deep Whale Capacity & 1-tx Savings"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`flips=${fmtInt(s.counterfactual_1tx_winner_flip_count)}`),
          ].join(" "),
          esc(ddwEcon),
        ],
      );
    } else if (ddw !== null) {
      detailLines.push("Dual-Deep Whale Split Analysis: Not loaded");
      tableRows.push([esc("Dual-Deep Whale Split Analysis"), badgeHtml("Not loaded"), esc("Not loaded")]);
    }

    if (dd2?.available) {
      const prov = dd2.provenance;
      const s = dd2.summary;
      const dd2Summary = [
        `fork_blk=${fmtInt(prov.fork_block_number)}`,
        `hardfork=${prov.hardfork}`,
        `surges=${fmtInt(s.surges_passed_count)}/${fmtInt(s.surge_count)}`,
        `2tx_exec=${fmtInt(s.dual_splits_executed_count)}`,
        `2tx_wins=${fmtInt(s.dual_2tx_wins_count)}/${fmtInt(s.total_cells)}`,
        `same_blk=${s.all_same_block_verified}`,
        `two_burns=${s.all_two_tokens_burned_verified}`,
        `real_state_only=${dd2.real_state_only}`,
      ].join(" · ");
      const dd2Gas = s.measured_gas_by_surge
        .map(g => `${g.surge_id}:${fmtInt(g.dual_2tx_combined_gas_used)}`)
        .join(", ");
      const dd2Econ = [
        `max_2tx_gain=+${formatWeiToEth6(s.max_dual_2tx_gain_vs_best_single_wei)} ETH`,
        `cf_1tx_save_max=${formatWeiToEth6(s.max_counterfactual_1tx_gas_savings_wei)} ETH`,
        `gas_2tx=[${dd2Gas}]`,
      ].join(" · ");
      detailLines.push(
        `Dual-Deep 2-tx Osaka Drill [${shadowNonDirectBadge}] · ${dd2Summary} · sha256=${short(dd2.report_sha256, 12)}`
      );
      detailLines.push(`Dual-Deep 2-tx Osaka Gas & Economics: ${dd2Econ}`);
      tableRows.push(
        [
          esc("Dual-Deep 2-tx Osaka Drill (Synthetic)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`real_state_only=${dd2.real_state_only}`),
            badgeHtml(`surges=${fmtInt(s.surges_passed_count)}/${fmtInt(s.surge_count)}`),
            badgeHtml(`disjoint=${s.all_pool_disjointness_verified}`),
          ].join(" "),
          `${esc(dd2Summary)} · ${digestHtml(dd2.report_sha256)}`,
        ],
        [
          esc("Dual-Deep 2-tx Gas & Counterfactual 1-tx Bound"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`counterfactual_only=${s.counterfactual_only}`),
            badgeHtml(`2tx_wins=${fmtInt(s.dual_2tx_wins_count)}/${fmtInt(s.total_cells)}`),
          ].join(" "),
          esc(dd2Econ),
        ],
      );
    } else if (dd2 !== null) {
      detailLines.push("Dual-Deep 2-tx Osaka Drill: Not loaded");
      tableRows.push([esc("Dual-Deep 2-tx Osaka Drill"), badgeHtml("Not loaded"), esc("Not loaded")]);
    }

    if (wps?.available) {
      const prov = wps.provenance;
      const s = wps.summary;
      const maxQuotedText =
        s.max_sample_quoted_reth_wei === null
          ? "none"
          : `${formatWeiToEth6(s.max_sample_quoted_reth_wei)} rETH`;
      const wpsSummary = [
        `blk=${fmtInt(wps.block_number)}`,
        `ekubo_init=${fmtInt(s.ekubo_initialized_ticks_found)}/${fmtInt(s.ekubo_ticks_probed)}`,
        `univ4_ticks=${fmtInt(s.total_univ4_ticks_fetched)}/${fmtInt(s.total_univ4_initialized_ticks_discovered)}`,
        `univ4_usable=${fmtInt(s.univ4_usable_pool_count)}`,
        `reqs=${fmtInt(prov.requests_used)}`,
        "USD 0 RPC",
      ].join(" · ");
      const wpsEcon = [
        `rate=${formatWeiToEth6(prov.exchange_rate_wad)} ETH/rETH`,
        `base_fee=${formatWeiToGwei3(prov.base_fee_per_gas_wei)} gwei`,
        `ladder_quoted=${fmtInt(s.sample_ladder_quoted_count)}/${fmtInt(s.sample_quote_sizes_reth_wei.length)}`,
        `max_quoted=${maxQuotedText}`,
      ].join(" · ");
      detailLines.push(
        `wstETH Multi-Tick Pool Snapshot [${shadowNonDirectBadge}] · ${wpsSummary} · sha256=${short(wps.report_sha256, 12)}`
      );
      detailLines.push(`wstETH Multi-Tick Pool Snapshot Ladder: ${wpsEcon}`);
      tableRows.push(
        [
          esc("wstETH Multi-Tick Pool Snapshot (4-Call Multicall3)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`ekubo=${fmtInt(s.ekubo_initialized_ticks_found)}/${fmtInt(s.ekubo_ticks_probed)}`),
            badgeHtml(`univ4=${fmtInt(s.total_univ4_ticks_fetched)}/${fmtInt(s.total_univ4_initialized_ticks_discovered)}`),
            badgeHtml("USD 0 RPC"),
          ].join(" "),
          `${esc(wpsSummary)} · ${digestHtml(wps.report_sha256)}`,
        ],
        [
          esc("wstETH Multi-Tick Sample Quote Ladder"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`quoted=${fmtInt(s.sample_ladder_quoted_count)}/${fmtInt(s.sample_quote_sizes_reth_wei.length)}`),
            badgeHtml(`max=${maxQuotedText}`),
          ].join(" "),
          esc(wpsEcon),
        ],
      );
    } else if (wps !== null) {
      detailLines.push("wstETH Multi-Tick Pool Snapshot: Not loaded");
      tableRows.push([
        esc("wstETH Multi-Tick Pool Snapshot"),
        badgeHtml("Not loaded"),
        esc("Not loaded"),
      ]);
    }

    if (suc?.available) {
      const sched = suc.schedule;
      const s = suc.summary;
      const nw = sched.next_unlock_window;
      const tr = suc.transitions;
      const nextSummary = nw
        ? `${short(nw.address, 12)} (${nw.lifecycle_state}, ${formatCountdownSeconds(nw.seconds_until_unlock)}, utc=${nw.earliest_unlock_utc ?? "N/A"})`
        : "none";
      const sucSummary = [
        `alert=${sched.global_alert_level}`,
        `next_poll=${formatCountdownSeconds(sched.recommended_next_poll_seconds)} (${sched.recommended_next_poll_utc})`,
        `active=${fmtInt(s.active_megapools_count)}/${fmtInt(s.megapools_tracked)}`,
        `next=${nextSummary}`,
        "USD 0 RPC",
      ].join(" · ");
      const trSummary = tr
        ? `transitions: Δslots=${fmtInt(tr.elapsed_slots)} · state_changes=${fmtInt(tr.state_changes.length)} · newly_unlocked=${fmtInt(tr.newly_unlocked_megapools.length)} · drift=${tr.countdown_drift_detected}`
        : "transitions: initial_snapshot";
      const sucValue = [
        `locked=${formatWeiToEth6(s.total_locked_protocol_share_eth_wei)} ETH`,
        `callable=${formatWeiToEth6(s.total_callable_protocol_share_eth_wei)} ETH`,
        `projected_at_unlock=${formatWeiToEth6(s.total_projected_protocol_share_at_unlock_wei)} ETH (projection_only)`,
        trSummary,
      ].join(" · ");
      detailLines.push(
        `Saturn-1 Unlock Calendar [${shadowNonDirectBadge}] · ${sucSummary} · sha256=${short(suc.report_sha256, 12)}`
      );
      detailLines.push(`Saturn-1 Unlock Calendar Value & Transitions: ${sucValue}`);
      tableRows.push(
        [
          esc("Saturn-1 Unlock Calendar (Zero-RPC)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`alert=${sched.global_alert_level}`),
            badgeHtml(`poll=${formatCountdownSeconds(sched.recommended_next_poll_seconds)}`),
            badgeHtml("USD 0 RPC"),
          ].join(" "),
          `${esc(sucSummary)} · ${digestHtml(suc.report_sha256)}`,
        ],
        [
          esc("Saturn-1 Unlock Calendar Value & Transitions"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml("projection_only"),
            badgeHtml(
              tr
                ? `changes=${fmtInt(tr.state_changes.length)} drift=${tr.countdown_drift_detected}`
                : "initial_snapshot"
            ),
          ].join(" "),
          esc(sucValue),
        ],
      );
    } else if (suc !== null) {
      detailLines.push("Saturn-1 Unlock Calendar: Not loaded");
      tableRows.push([esc("Saturn-1 Unlock Calendar"), badgeHtml("Not loaded"), esc("Not loaded")]);
    }

    if (ddmb?.available) {
      const s = ddmb.summary;
      const ddmbSummary = [
        `blocks=${fmtInt(s.blocks_evaluated_count)} (${fmtInt(s.block_number_min)}..${fmtInt(s.block_number_max)}, span=${fmtInt(s.block_span)})`,
        `grid=${fmtInt(s.surge_count)}x${fmtInt(s.base_fee_count)}=${fmtInt(s.total_cells_evaluated)} cells`,
        `2tx_wins=${fmtInt(s.dual_2tx_wins_total)}/${fmtInt(s.total_cells_evaluated)} (${formatBpsPct(s.dual_2tx_win_rate_bps)})`,
        `ekubo=${fmtInt(s.ekubo_1tx_wins_total)}, wsteth=${fmtInt(s.wsteth_1tx_wins_total)}, none=${fmtInt(s.none_profitable_total)}`,
        `verdict=${s.architectural_verdict} (recommend_1tx=${s.recommend_new_1tx_contract_entrypoint})`,
        `real_state_only=${ddmb.real_state_only}`,
      ].join(" · ");
      const ddmbEcon = [
        `worst_2tx_gain=${formatSignedWeiToEth6(s.worst_case_dual_2tx_gain_wei)} ETH`,
        `best_2tx_gain=${formatSignedWeiToEth6(s.best_case_dual_2tx_gain_wei)} ETH`,
        `combined_gas_min_med_max=${fmtInt(s.combined_gas_min)}/${fmtInt(s.combined_gas_median)}/${fmtInt(s.combined_gas_max)}`,
        `cf_1tx_save_max=${formatWeiToEth6(s.max_counterfactual_1tx_gas_savings_wei)} ETH (threshold=${formatWeiToEth6(s.recommend_1tx_savings_threshold_wei)} ETH, counterfactual_only=${s.counterfactual_only})`,
      ].join(" · ");
      detailLines.push(
        `Dual-Deep 2-tx Multi-Block Replay [${shadowNonDirectBadge}] · ${ddmbSummary} · sha256=${short(ddmb.report_sha256, 12)}`
      );
      detailLines.push(`Dual-Deep 2-tx Multi-Block Tail, Gas & EIP-170 Verdict: ${ddmbEcon}`);
      tableRows.push(
        [
          esc("Dual-Deep 2-tx Multi-Block Replay (Synthetic)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`blocks=${fmtInt(s.blocks_evaluated_count)}`),
            badgeHtml(`2tx=${fmtInt(s.dual_2tx_wins_total)}/${fmtInt(s.total_cells_evaluated)}`),
            badgeHtml(s.architectural_verdict),
          ].join(" "),
          `${esc(ddmbSummary)} · ${digestHtml(ddmb.report_sha256)}`,
        ],
        [
          esc("Dual-Deep 2-tx Multi-Block Tail Gain, Gas & CF 1-tx"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`counterfactual_only=${s.counterfactual_only}`),
            badgeHtml(`real_state_only=${ddmb.real_state_only}`),
          ].join(" "),
          esc(ddmbEcon),
        ],
      );
    } else if (ddmb !== null) {
      detailLines.push("Dual-Deep 2-tx Multi-Block Replay: Not loaded");
      tableRows.push([
        esc("Dual-Deep 2-tx Multi-Block Replay"),
        badgeHtml("Not loaded"),
        esc("Not loaded"),
      ]);
    }

    if (ddsb?.available) {
      const s = ddsb.summary;
      const calldataShaText = s.bundle_calldata_sha256 ? short(s.bundle_calldata_sha256, 12) : "none";
      const ddsbPlanText = [
        `block=${fmtInt(s.block_number)} (${short(s.block_hash, 12)})`,
        `capture=${s.capture_mode} (${fmtInt(s.capture_requests_used)} RPCs, USD 0)`,
        `plan=${s.selected_plan} (${fmtInt(s.tx_count)} tx)`,
        `net=${formatWeiToEth6(s.selected_net_profit_wei)} ETH`,
        `gain_vs_${s.incumbent_single_tx_route}=${formatSignedWeiToEth6(s.dual_2tx_gain_vs_incumbent_wei)} ETH`,
        `split=${formatBpsPct(s.ekubo_share_bps)} Ekubo / ${formatBpsPct(s.wsteth_share_bps)} wstETH`,
      ].join(" · ");
      const ddsbAuditText = [
        `AntiSelfBidLedger disjoint_pools_verified=${s.disjoint_pools_verified}`,
        `self_bid_collisions_admitted=${fmtInt(s.self_bid_collisions_admitted)}`,
        `calldata=${fmtInt(s.total_calldata_bytes)} B (sha256=${calldataShaText})`,
        `unsigned_only=${s.unsigned_only}`,
        `raw_signed_tx_present=${s.raw_signed_tx_present}`,
        `broadcast_attempted=${s.broadcast_attempted}`,
        `compute_us: rust_plan_us=${fmtInt(s.rust_plan_us)}, ledger_admit_us=${fmtInt(s.ledger_admit_us)}, calldata_encode_us=${fmtInt(s.calldata_encode_us)}, total_compute_us=${fmtInt(s.total_compute_us)}`,
      ].join(" · ");
      detailLines.push(
        `Dual-Deep 2-tx Shadow Bundle [${shadowNonDirectBadge}] · ${ddsbPlanText} · sha256=${short(ddsb.report_sha256, 12)}`
      );
      detailLines.push(`Dual-Deep 2-tx Shadow Bundle Calldata, Ledger & Compute: ${ddsbAuditText}`);
      tableRows.push(
        [
          esc("Dual-Deep 2-tx Shadow Bundle (Block / Plan / Profit)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(s.capture_mode),
            badgeHtml(s.selected_plan),
            badgeHtml(`unsigned_only=${s.unsigned_only}`),
          ].join(" "),
          `${esc(ddsbPlanText)} · ${digestHtml(ddsb.report_sha256)}`,
        ],
        [
          esc("Dual-Deep 2-tx Shadow Bundle (Calldata / AntiSelfBidLedger / Compute)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`${fmtInt(s.total_calldata_bytes)} B unsigned`),
            badgeHtml(`collisions=${fmtInt(s.self_bid_collisions_admitted)}`),
            badgeHtml(`${fmtInt(s.total_compute_us)} µs`),
          ].join(" "),
          s.bundle_calldata_sha256
            ? `${esc(ddsbAuditText)} · ${digestHtml(s.bundle_calldata_sha256)}`
            : esc(ddsbAuditText),
        ],
      );
    } else if (ddsb !== null) {
      detailLines.push("Dual-Deep 2-tx Shadow Bundle: Not loaded");
      tableRows.push([
        esc("Dual-Deep 2-tx Shadow Bundle"),
        badgeHtml("Not loaded"),
        esc("Not loaded"),
      ]);
    }

    if (ddsm?.available) {
      const s = ddsm.summary;
      const hotpathText = s.hotpath_sample_count > 0
        ? `hotpath(${fmtInt(s.hotpath_sample_count)}/${fmtInt(s.sample_count)}) rust_plan_us p50=${fmtInt(s.hotpath_rust_plan_p50_us)}/p95=${fmtInt(s.hotpath_rust_plan_p95_us)} µs, total_compute_us p50=${fmtInt(s.hotpath_total_compute_p50_us)}/p95=${fmtInt(s.hotpath_total_compute_p95_us)} µs`
        : `hotpath(0/${fmtInt(s.sample_count)}) all_samples rust_plan_us p50=${fmtInt(s.all_samples_rust_plan_p50_us)}/p95=${fmtInt(s.all_samples_rust_plan_p95_us)} µs, total_compute_us p50=${fmtInt(s.all_samples_total_compute_p50_us)}/p95=${fmtInt(s.all_samples_total_compute_p95_us)} µs`;
      const osakaDiffText = s.osaka_max_abs_diff_wei !== null
        ? `max_abs_diff=${fmtInt(s.osaka_max_abs_diff_wei)} wei (${fmtInt(s.osaka_max_abs_diff_bps_of_surge)} bps surge / ${s.osaka_max_abs_diff_bps_of_evm_profit === null ? "N/A" : `${fmtInt(s.osaka_max_abs_diff_bps_of_evm_profit)} bps EVM`})`
        : "max_abs_diff=N/A";
      const ddsmWindowText = [
        `window=${fmtInt(s.min_block_number)}..${fmtInt(s.max_block_number)} (span ${fmtInt(s.block_span)}, ${fmtInt(s.sample_count)} samples)`,
        `mode=${s.monitor_capture_mode} (${fmtInt(s.total_capture_requests_used)} RPCs, USD 0)`,
        `2tx_win=${fmtInt(s.dual_2tx_selected_count)}/${fmtInt(s.sample_count)} (${formatBpsPct(s.dual_2tx_win_rate_bps)})`,
        `ekubo_drift=${fmtInt(s.ekubo_share_drift_bps)} bps`,
        `gain_med=${formatSignedWeiToEth6(s.gain_vs_incumbent_median_wei)} ETH`,
        `gain_max=${formatSignedWeiToEth6(s.gain_vs_incumbent_max_wei)} ETH`,
      ].join(" · ");
      const ddsmParityText = [
        hotpathText,
        `osaka_parity=${s.osaka_parity_status} (${fmtInt(s.osaka_matched_block_count)}/${fmtInt(s.osaka_supplied_drill_count)})`,
        osakaDiffText,
        `self_bid_collisions=${fmtInt(s.total_self_bid_collisions_admitted)}`,
        `unsigned_only=${ddsm.unsigned_only}`,
      ].join(" · ");
      detailLines.push(
        `Dual-Deep 2-tx Shadow Drift Monitor [${shadowNonDirectBadge}] · ${ddsmWindowText} · sha256=${short(ddsm.report_sha256, 12)}`
      );
      detailLines.push(`Dual-Deep 2-tx Shadow Drift Monitor Latency & Osaka Parity: ${ddsmParityText}`);
      tableRows.push(
        [
          esc("Dual-Deep 2-tx Shadow Drift Monitor (Window / Win Rate / Drift)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(s.monitor_capture_mode),
            badgeHtml(`2tx=${fmtInt(s.dual_2tx_selected_count)}/${fmtInt(s.sample_count)}`),
            badgeHtml(`unsigned_only=${ddsm.unsigned_only}`),
          ].join(" "),
          `${esc(ddsmWindowText)} · ${digestHtml(ddsm.report_sha256)}`,
        ],
        [
          esc("Dual-Deep 2-tx Shadow Drift Monitor (Hot-Path Latency / Osaka Parity)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(s.osaka_parity_status),
            badgeHtml(`collisions=${fmtInt(s.total_self_bid_collisions_admitted)}`),
            badgeHtml("USD 0"),
          ].join(" "),
          esc(ddsmParityText),
        ],
      );
    } else if (ddsm !== null) {
      detailLines.push("Dual-Deep 2-tx Shadow Drift Monitor: Not loaded");
      tableRows.push([
        esc("Dual-Deep 2-tx Shadow Drift Monitor"),
        badgeHtml("Not loaded"),
        esc("Not loaded"),
      ]);
    }

    if (suw?.available) {
      const bd = suw.beacon_delta;
      const s = suw.summary;
      const crossingsList = suw.horizon_crossings.length > 0
        ? suw.horizon_crossings
            .map(
              c =>
                `${short(c.megapool, 12)} ${formatHorizonLabel(c.threshold_label)} (${formatCountdownSeconds(c.baseline_countdown_s)} -> ${formatCountdownSeconds(c.current_countdown_s)})`,
            )
            .join("; ")
        : "none";
      const earliestDetail = s.earliest_cluster_megapool
        ? `${short(s.earliest_cluster_megapool, 12)} @ ${s.earliest_cluster_unlock_utc} (${formatCountdownSeconds(s.earliest_cluster_countdown_s)}, ${formatWeiToEth6(s.earliest_cluster_expected_unlock_eth_wei)} ETH)`
        : "none";
      const suwDeltaText = [
        `slot=${fmtInt(bd.baseline_head_slot)} -> ${fmtInt(bd.current_head_slot)} (+${fmtInt(bd.head_slot_delta)} slots)`,
        `elapsed=${fmtInt(bd.elapsed_wall_seconds)} s (${formatCountdownSeconds(bd.elapsed_wall_seconds)})`,
        `slot_clock_drift_s=${fmtInt(bd.slot_clock_drift_s)}`,
        `verdict=${suw.watcher_status_verdict}`,
        `material_change_detected=${suw.material_change_detected}`,
      ].join(" · ");
      const suwWatchText = [
        `horizon_crossings=${fmtInt(s.horizon_crossing_count)} (${crossingsList})`,
        `earliest_cluster=${earliestDetail}`,
        `next_check=${suw.next_recommended_check_utc} (${formatCountdownSeconds(suw.next_recommended_check_seconds)})`,
        "USD 0",
        `observation_only=${suw.observation_only}`,
      ].join(" · ");
      detailLines.push(
        `Saturn-1 Exit-Queue Unlock Watcher [${shadowNonDirectBadge}] · ${suwDeltaText} · sha256=${short(suw.report_sha256, 12)}`
      );
      detailLines.push(`Saturn-1 Exit-Queue Unlock Watcher Crossings & Schedule: ${suwWatchText}`);
      tableRows.push(
        [
          esc("Saturn-1 Exit-Queue Unlock Watcher (Beacon Delta / Verdict)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(suw.watcher_status_verdict),
            badgeHtml(`material_change=${suw.material_change_detected}`),
            badgeHtml(`observation_only=${suw.observation_only}`),
          ].join(" "),
          `${esc(suwDeltaText)} · ${digestHtml(suw.report_sha256)}`,
        ],
        [
          esc("Saturn-1 Exit-Queue Unlock Watcher (Crossings / Earliest Cluster / Schedule)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`crossings=${fmtInt(s.horizon_crossing_count)}`),
            badgeHtml(`clusters=${fmtInt(s.imminent_unlock_cluster_count)}`),
            badgeHtml("USD 0"),
          ].join(" "),
          esc(suwWatchText),
        ],
      );
    } else if (suw !== null) {
      detailLines.push("Saturn-1 Exit-Queue Unlock Watcher: Not loaded");
      tableRows.push([
        esc("Saturn-1 Exit-Queue Unlock Watcher"),
        badgeHtml("Not loaded"),
        esc("Not loaded"),
      ]);
    }

    if (sebw?.available) {
      const baseEl = sebw.baseline_el;
      const currEl = sebw.current_el;
      const ed = sebw.el_delta;
      const prov = sebw.provenance;
      const s = sebw.summary;
      const dpDeltaDetail = s.deposit_pool_delta_wei !== null
        ? `delta=${formatSignedWeiToEth6(s.deposit_pool_delta_wei)} ETH`
        : "delta=n/a";
      const clDetail = s.cl_joined
        ? (s.earliest_cl_megapool
          ? `${short(s.earliest_cl_megapool, 12)} @ ${s.earliest_cl_unlock_utc} (${formatCountdownSeconds(s.earliest_cl_seconds_until_unlock)})`
          : "joined (no scheduled unlock)")
        : "not joined";
      const sebwBlockText = [
        `blk=${fmtInt(baseEl.block_number)} -> ${fmtInt(currEl.block_number)} (+${fmtInt(ed.block_delta)} blks)`,
        `elapsed=${fmtInt(ed.elapsed_block_timestamp_s)} s (${formatCountdownSeconds(ed.elapsed_block_timestamp_s)})`,
        `verdict=${sebw.el_watch_verdict}`,
        `material_activity_detected=${sebw.material_activity_detected}`,
      ].join(" · ");
      const sebwBalText = [
        `RocketDepositPool=${formatWeiToEth6(s.deposit_pool_balance_wei)} ETH (${dpDeltaDetail}, surge=${s.deposit_pool_surge_detected})`,
        `megapools=${fmtInt(s.tracked_megapool_count)} (${formatWeiToEth6(s.total_current_megapool_balance_wei)} ETH, total_megapool_balance_delta_wei=${s.total_megapool_balance_delta_wei} / ${formatSignedWeiToEth6(s.total_megapool_balance_delta_wei)} ETH)`,
        `credited=${fmtInt(s.credited_megapool_count)}`,
        `distributed=${fmtInt(s.distributed_megapool_count)}`,
        `early_pre_window_activity=${fmtInt(s.early_pre_window_activity_count)}`,
        `CL=${clDetail}`,
        `el_requests_used=${fmtInt(prov.el_requests_used)}`,
        "USD 0",
        `observation_only=${sebw.observation_only}`,
      ].join(" · ");
      detailLines.push(
        `Saturn-1 EL Balance & DepositPool Watch [${shadowNonDirectBadge}] · ${sebwBlockText} · sha256=${short(sebw.report_sha256, 12)}`
      );
      detailLines.push(`Saturn-1 EL Balance & DepositPool Watch Balances & CL: ${sebwBalText}`);
      tableRows.push(
        [
          esc("Saturn-1 EL Balance & DepositPool Watch (EL Block / Verdict)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(sebw.el_watch_verdict),
            badgeHtml(`surge=${s.deposit_pool_surge_detected}`),
            badgeHtml(`observation_only=${sebw.observation_only}`),
          ].join(" "),
          `${esc(sebwBlockText)} · ${digestHtml(sebw.report_sha256)}`,
        ],
        [
          esc("Saturn-1 EL Balance & DepositPool Watch (DepositPool / Megapools / CL)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`credited=${fmtInt(s.credited_megapool_count)}`),
            badgeHtml(`distributed=${fmtInt(s.distributed_megapool_count)}`),
            badgeHtml(`pre_window=${fmtInt(s.early_pre_window_activity_count)}`),
            badgeHtml(`reqs=${fmtInt(prov.el_requests_used)}`),
            badgeHtml("USD 0"),
          ].join(" "),
          esc(sebwBalText),
        ],
      );
      if (Object.hasOwn(sebw, "burnable_collateral_audit") && sebw.burnable_collateral_audit) {
        const auditText = formatBurnableCollateralAuditText(sebw.burnable_collateral_audit);
        detailLines.push(`Saturn-1 EL Balance & DepositPool Watch Burnable Audit: ${auditText}`);
        tableRows.push([
          esc("Saturn-1 EL Balance & DepositPool Watch (RocketStorage / Burnable Audit)"),
          [
            badgeHtml(shadowNonDirectBadge),
            ...formatBurnableCollateralAuditBadges(sebw.burnable_collateral_audit),
          ].join(" "),
          esc(auditText),
        ]);
      }
    } else if (sebw !== null) {
      detailLines.push("Saturn-1 EL Balance & DepositPool Watch: Not loaded");
      tableRows.push([
        esc("Saturn-1 EL Balance & DepositPool Watch"),
        badgeHtml("Not loaded"),
        esc("Not loaded"),
      ]);
    }

    if (sjw?.available) {
      const prov = sjw.provenance;
      const params = sjw.parameters;
      const cl = sjw.cl_snapshot;
      const el = sjw.el_snapshot;
      const s = sjw.summary;
      const tickDpDetail = s.tick_deposit_pool_delta_wei !== null
        ? `tick=${formatSignedWeiToEth6(s.tick_deposit_pool_delta_wei)} ETH`
        : "tick=n/a";
      const tickMpDetail = s.tick_megapool_balance_delta_wei !== null
        ? `tick=${formatSignedWeiToEth6(s.tick_megapool_balance_delta_wei)} ETH`
        : "tick=n/a";
      const earliestDetail = s.earliest_megapool
        ? `${short(s.earliest_megapool, 12)} @ ${s.earliest_unlock_utc} (${formatCountdownSeconds(s.earliest_countdown_s)})`
        : "none";
      const sjwTickText = [
        `tick=#${fmtInt(s.sequence_index)} (history=${fmtInt(s.rolling_history_count)}/${fmtInt(params.max_history_ticks)})`,
        `head_slot=${fmtInt(cl.head_slot)} (+${fmtInt(s.cumulative_head_slot_delta)})`,
        `el_block_number=${fmtInt(el.block_number)} (+${fmtInt(s.cumulative_el_block_delta)})`,
        `joint_verdict=${sjw.joint_verdict}`,
        `cl=${s.cl_watcher_verdict}`,
        `el=${s.el_watch_verdict}`,
        `material_activity_detected=${sjw.material_activity_detected}`,
      ].join(" · ");
      const sjwBalText = [
        `RocketDepositPool=${formatWeiToEth6(s.deposit_pool_balance_wei)} ETH (${tickDpDetail}, cum=${formatSignedWeiToEth6(s.cumulative_deposit_pool_delta_wei)} ETH, surge=${s.deposit_pool_surge_detected})`,
        `megapools=${fmtInt(s.tracked_megapool_count)} (${formatWeiToEth6(s.total_current_megapool_balance_wei)} ETH, base_delta=${s.total_megapool_balance_delta_vs_baseline_wei} / ${formatSignedWeiToEth6(s.total_megapool_balance_delta_vs_baseline_wei)} ETH, ${tickMpDetail}, cum=${formatSignedWeiToEth6(s.cumulative_megapool_balance_delta_wei)} ETH)`,
        `credited=${fmtInt(s.credited_megapool_count)}`,
        `distributed=${fmtInt(s.distributed_megapool_count)}`,
        `pre_window=${fmtInt(s.early_pre_window_activity_count)}`,
        `earliest=${earliestDetail}`,
        `total_requests_used=${fmtInt(prov.total_requests_used)} (${fmtInt(prov.beacon_requests_used)}+${fmtInt(prov.el_requests_used)})`,
        "USD 0",
        `observation_only=${sjw.observation_only}`,
      ].join(" · ");
      detailLines.push(
        `Saturn-1 CL+EL Joint Rolling Watch [${shadowNonDirectBadge}] · ${sjwTickText} · sha256=${short(sjw.report_sha256, 12)}`
      );
      detailLines.push(`Saturn-1 CL+EL Joint Rolling Watch Balances & Unlock: ${sjwBalText}`);
      tableRows.push(
        [
          esc("Saturn-1 CL+EL Joint Rolling Watch (Tick / CL+EL / Verdict)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(sjw.joint_verdict),
            badgeHtml(`tick=#${fmtInt(s.sequence_index)}`),
            badgeHtml(`history=${fmtInt(s.rolling_history_count)}`),
            badgeHtml(`observation_only=${sjw.observation_only}`),
          ].join(" "),
          `${esc(sjwTickText)} · ${digestHtml(sjw.report_sha256)}`,
        ],
        [
          esc("Saturn-1 CL+EL Joint Rolling Watch (DepositPool / Megapools / Unlock)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`surge=${s.deposit_pool_surge_detected}`),
            badgeHtml(`credited=${fmtInt(s.credited_megapool_count)}`),
            badgeHtml(`pre_window=${fmtInt(s.early_pre_window_activity_count)}`),
            badgeHtml(`reqs=${fmtInt(prov.total_requests_used)}`),
            badgeHtml("USD 0"),
          ].join(" "),
          esc(sjwBalText),
        ],
      );
      if (Object.hasOwn(sjw, "burnable_collateral_audit") && sjw.burnable_collateral_audit) {
        const auditText = formatBurnableCollateralAuditText(sjw.burnable_collateral_audit);
        detailLines.push(`Saturn-1 CL+EL Joint Rolling Watch Burnable Audit: ${auditText}`);
        tableRows.push([
          esc("Saturn-1 CL+EL Joint Rolling Watch (RocketStorage / Burnable Audit)"),
          [
            badgeHtml(shadowNonDirectBadge),
            ...formatBurnableCollateralAuditBadges(sjw.burnable_collateral_audit),
          ].join(" "),
          esc(auditText),
        ]);
      }
    } else if (sjw !== null) {
      detailLines.push("Saturn-1 CL+EL Joint Rolling Watch: Not loaded");
      tableRows.push([
        esc("Saturn-1 CL+EL Joint Rolling Watch"),
        badgeHtml("Not loaded"),
        esc("Not loaded"),
      ]);
    }

    if (ldr?.available) {
      const crossoverDetail = ldr.dual_vs_single_crossover_base_fee_wei !== null
        ? `${formatWeiToGwei3(ldr.dual_vs_single_crossover_base_fee_wei)} Gwei (ref=${ldr.crossover_reference_single_route})`
        : `n/a (ref=${ldr.crossover_reference_single_route ?? "none"})`;
      const smallProfDetail = ldr.smallest_profitable_reference_deposit_wei !== null
        ? `${formatWeiToEth6(ldr.smallest_profitable_reference_deposit_wei)} ETH`
        : "n/a";
      const smallDualDetail = ldr.smallest_dual_2tx_winning_reference_deposit_wei !== null
        ? `${formatWeiToEth6(ldr.smallest_dual_2tx_winning_reference_deposit_wei)} ETH`
        : "n/a";
      const ldrLiveText = [
        `blk=${fmtInt(ldr.block_number)}`,
        `baseFee=${formatWeiToGwei3(ldr.effective_base_fee_wei)} Gwei`,
        `RocketDepositPool=${formatWeiToEth6(ldr.live_deposit_pool_wei)} ETH (${formatWeiToEth6(ldr.max_burnable_reth_wei)} rETH, src=${ldr.deposit_pool_source})`,
        `actionability=${ldr.live_actionability}`,
        `winner=${ldr.live_winner} (${formatSignedWeiToEth6(ldr.live_net_profit_wei)} ETH)`,
        `best_single=${ldr.best_single_tx_route} (${formatSignedWeiToEth6(ldr.best_single_tx_net_profit_wei)} ETH)`,
        `dual_2tx=${formatSignedWeiToEth6(ldr.dual_2tx_net_profit_wei)} ETH (gain=${formatSignedWeiToEth6(ldr.dual_2tx_gain_vs_best_single_wei)} ETH)`,
      ].join(" · ");
      const ldrMinLegText = Object.hasOwn(ldr, "min_dual_leg_reth_wei")
        ? `min_leg=${formatWeiExactOrReth6(ldr.min_dual_leg_reth_wei)}`
        : null;
      const ldrFrontierText = [
        `BE(overall/ek/ws/2tx)=${formatWeiToGwei3(ldr.breakeven_base_fee_wei)}/${formatWeiToGwei3(ldr.ekubo_breakeven_base_fee_wei)}/${formatWeiToGwei3(ldr.wsteth_breakeven_base_fee_wei)}/${formatWeiToGwei3(ldr.dual_2tx_breakeven_base_fee_wei)} Gwei`,
        `crossover=${crossoverDetail}`,
        `min_prof_ref=${smallProfDetail}`,
        `min_2tx_ref=${smallDualDetail}`,
        ...(ldrMinLegText !== null ? [ldrMinLegText] : []),
        `tick_gas=${ldr.dynamic_tick_gas_enabled} (${fmtInt(ldr.ekubo_per_crossed_tick_gas)}/${fmtInt(ldr.wsteth_per_crossed_tick_gas)} gas/tick)`,
        `frontier=${fmtInt(ldr.deposit_size_count)}x${fmtInt(ldr.base_fee_count)}=${fmtInt(ldr.frontier_cell_count)} (2tx=${fmtInt(ldr.dual_2tx_winning_frontier_cell_count)}, ek=${fmtInt(ldr.ekubo_winning_frontier_cell_count)}, ws=${fmtInt(ldr.wsteth_winning_frontier_cell_count)}, none=${fmtInt(ldr.unprofitable_frontier_cell_count)})`,
        `rust=${fmtInt(ldr.rust_eval_elapsed_us)} µs (${ldr.compute_backend}, parity=${ldr.python_parity_verified})`,
        `reqs=${fmtInt(ldr.capture_requests_used)} (${ldr.capture_mode})`,
        "USD 0",
        `observation_only=${ldr.observation_only}`,
      ].join(" · ");
      detailLines.push(
        `Live DepositPool Exact-Size Regime [${shadowNonDirectBadge}] · ${ldrLiveText} · sha256=${short(ldr.report_sha256, 12)}`
      );
      detailLines.push(`Live DepositPool Exact-Size Regime Frontier & Tick-Gas: ${ldrFrontierText}`);
      tableRows.push(
        [
          esc("Live DepositPool Regime (Live Assessment / Actionability)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(ldr.live_actionability),
            badgeHtml(ldr.live_winner),
            badgeHtml(`observation_only=${ldr.observation_only}`),
          ].join(" "),
          `${esc(ldrLiveText)} · ${digestHtml(ldr.report_sha256)}`,
        ],
        [
          esc("Live DepositPool Regime (Breakevens / Crossover / Tick-Gas)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`tick_gas=${ldr.dynamic_tick_gas_enabled}`),
            ...(ldrMinLegText !== null ? [badgeHtml(ldrMinLegText)] : []),
            badgeHtml(`2tx_cells=${fmtInt(ldr.dual_2tx_winning_frontier_cell_count)}/${fmtInt(ldr.frontier_cell_count)}`),
            badgeHtml(`${fmtInt(ldr.rust_eval_elapsed_us)} µs`),
            badgeHtml("USD 0"),
          ].join(" "),
          esc(ldrFrontierText),
        ],
      );
    } else if (ldr !== null) {
      detailLines.push("Live DepositPool Exact-Size Regime: Not loaded");
      tableRows.push([
        esc("Live DepositPool Regime"),
        badgeHtml("Not loaded"),
        esc("Not loaded"),
      ]);
    }

    if (bcr?.available) {
      const nodeQueueDetail = bcr.deposit_pool_node_balance_wei !== null
        ? `${formatWeiToEth6(bcr.deposit_pool_node_balance_wei)} ETH`
        : "n/a";
      const legacyExcessDetail = bcr.legacy_deposit_pool_excess_balance_wei !== null
        ? `${formatWeiToEth6(bcr.legacy_deposit_pool_excess_balance_wei)} ETH (phantom=${formatWeiToEth6(bcr.legacy_excess_phantom_wei)} ETH)`
        : "n/a";
      const crossoverDetail = bcr.dual_vs_single_crossover_base_fee_wei !== null
        ? `${formatWeiToGwei3(bcr.dual_vs_single_crossover_base_fee_wei)} Gwei (ref=${bcr.crossover_reference_single_route})`
        : `n/a (ref=${bcr.crossover_reference_single_route ?? "none"})`;
      const naiveCrossoverDetail = bcr.naive_deposit_pool_dual_vs_single_crossover_base_fee_wei !== null
        ? `${formatWeiToGwei3(bcr.naive_deposit_pool_dual_vs_single_crossover_base_fee_wei)} Gwei`
        : "n/a";
      const smallProfDetail = bcr.smallest_profitable_megapool_inflow_wei !== null
        ? `${formatWeiToEth6(bcr.smallest_profitable_megapool_inflow_wei)} ETH`
        : "n/a";
      const smallDualDetail = bcr.smallest_dual_2tx_winning_megapool_inflow_wei !== null
        ? `${formatWeiToEth6(bcr.smallest_dual_2tx_winning_megapool_inflow_wei)} ETH`
        : "n/a";
      const bcrCollText = [
        `blk=${fmtInt(bcr.block_number)}`,
        `baseFee=${formatWeiToGwei3(bcr.effective_base_fee_wei)} Gwei`,
        `RocketStorage(${short(bcr.rocket_storage_address, 10)})->dp=${short(bcr.resolved_deposit_pool_address, 10)} (legacy=${short(bcr.legacy_deposit_pool_address, 10)}, upgraded=${bcr.deposit_pool_upgraded_from_legacy})`,
        `getTotalCollateral=${formatWeiToEth6(bcr.immediately_burnable_eth_wei)} ETH (${formatWeiToEth6(bcr.max_burnable_reth_wei)} rETH, rETH_eth=${formatWeiToEth6(bcr.reth_contract_eth_balance_wei)} ETH, dp_excess=${formatWeiToEth6(bcr.deposit_pool_excess_balance_wei)} ETH, 0-wei conservation=${bcr.conservation_verified})`,
        `dp_bal=${formatWeiToEth6(bcr.deposit_pool_balance_wei)} ETH (queue_locked=${formatWeiToEth6(bcr.queue_locked_deposit_pool_wei)} ETH, node_queue=${nodeQueueDetail}, src=${bcr.collateral_source})`,
      ].join(" · ");
      const bcrPhantomText = [
        `actionability=${bcr.immediate_actionability}`,
        `winner=${bcr.live_winner} (${formatSignedWeiToEth6(bcr.live_net_profit_wei)} ETH)`,
        `best_single=${bcr.best_single_tx_route} (${formatSignedWeiToEth6(bcr.best_single_tx_net_profit_wei)} ETH)`,
        `dual_2tx=${formatSignedWeiToEth6(bcr.dual_2tx_net_profit_wei)} ETH (gain=${formatSignedWeiToEth6(bcr.dual_2tx_gain_vs_best_single_wei)} ETH)`,
        `phantom_trap=${bcr.phantom_liquidity_trap_detected} (overstatement=+${formatWeiToEth6(bcr.phantom_profit_overstatement_wei)} ETH, naive=${bcr.naive_deposit_pool_winner} ${formatSignedWeiToEth6(bcr.naive_deposit_pool_net_profit_wei)} ETH, naive_BE=${formatWeiToGwei3(bcr.naive_deposit_pool_breakeven_base_fee_wei)} Gwei, naive_xover=${naiveCrossoverDetail})`,
        `legacy_stale_phantom=${bcr.legacy_stale_address_phantom_detected} (legacy_excess=${legacyExcessDetail})`,
      ].join(" · ");
      const bcrMinLegText = Object.hasOwn(bcr, "min_dual_leg_reth_wei")
        ? `min_leg=${formatWeiExactOrReth6(bcr.min_dual_leg_reth_wei)}`
        : null;
      const bcrFrontierText = [
        `BE(overall/ek/ws/2tx)=${formatWeiToGwei3(bcr.breakeven_base_fee_wei)}/${formatWeiToGwei3(bcr.ekubo_breakeven_base_fee_wei)}/${formatWeiToGwei3(bcr.wsteth_breakeven_base_fee_wei)}/${formatWeiToGwei3(bcr.dual_2tx_breakeven_base_fee_wei)} Gwei`,
        `crossover=${crossoverDetail}`,
        `min_prof_mp=${smallProfDetail}`,
        `min_2tx_mp=${smallDualDetail}`,
        ...(bcrMinLegText !== null ? [bcrMinLegText] : []),
        `tick_gas=${bcr.dynamic_tick_gas_enabled} (${fmtInt(bcr.ekubo_per_crossed_tick_gas)}/${fmtInt(bcr.wsteth_per_crossed_tick_gas)} gas/tick)`,
        `frontier=${fmtInt(bcr.size_count)}x${fmtInt(bcr.base_fee_count)}=${fmtInt(bcr.frontier_cell_count)} (2tx=${fmtInt(bcr.dual_2tx_winning_frontier_cell_count)}, ek=${fmtInt(bcr.ekubo_winning_frontier_cell_count)}, ws=${fmtInt(bcr.wsteth_winning_frontier_cell_count)}, none=${fmtInt(bcr.unprofitable_frontier_cell_count)})`,
        `rust=${fmtInt(bcr.rust_eval_elapsed_us)} µs (${bcr.compute_backend}, parity=${bcr.python_parity_verified})`,
        `reqs=${fmtInt(bcr.capture_requests_used)} (${bcr.capture_mode})`,
        "USD 0",
        `observation_only=${bcr.observation_only}`,
      ].join(" · ");
      detailLines.push(
        `Saturn-1 Burnable Collateral Regime [${shadowNonDirectBadge}] · ${bcrCollText} · sha256=${short(bcr.report_sha256, 12)}`
      );
      detailLines.push(`Saturn-1 Burnable Collateral Phantom & Actionability: ${bcrPhantomText}`);
      detailLines.push(`Saturn-1 Burnable Collateral Frontier & Tick-Gas: ${bcrFrontierText}`);
      tableRows.push(
        [
          esc("Burnable Collateral Regime (RocketStorage / 0-Wei Conservation)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`0-wei conservation=${bcr.conservation_verified}`),
            badgeHtml(`dp_upgraded=${bcr.deposit_pool_upgraded_from_legacy}`),
            badgeHtml(bcr.immediate_actionability),
            badgeHtml(`observation_only=${bcr.observation_only}`),
          ].join(" "),
          `${esc(bcrCollText)} · ${digestHtml(bcr.report_sha256)}`,
        ],
        [
          esc("Burnable Collateral Regime (Phantom Liquidity / Legacy Stale Trap)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(
              bcr.phantom_liquidity_trap_detected
                ? "WARN: phantom_liquidity_trap"
                : "phantom_trap=false"
            ),
            badgeHtml(
              bcr.legacy_stale_address_phantom_detected
                ? "WARN: legacy_stale_phantom"
                : "legacy_stale_phantom=false"
            ),
            badgeHtml(`overstatement=+${formatWeiToEth6(bcr.phantom_profit_overstatement_wei)} ETH`),
            badgeHtml(`naive=${bcr.naive_deposit_pool_winner}`),
          ].join(" "),
          esc(bcrPhantomText),
        ],
        [
          esc("Burnable Collateral Regime (Megapool Inflow Frontier / Tick-Gas)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`tick_gas=${bcr.dynamic_tick_gas_enabled}`),
            ...(bcrMinLegText !== null ? [badgeHtml(bcrMinLegText)] : []),
            badgeHtml(`2tx_cells=${fmtInt(bcr.dual_2tx_winning_frontier_cell_count)}/${fmtInt(bcr.frontier_cell_count)}`),
            badgeHtml(`${fmtInt(bcr.rust_eval_elapsed_us)} µs`),
            badgeHtml("USD 0"),
          ].join(" "),
          esc(bcrFrontierText),
        ],
      );
    } else if (bcr !== null) {
      detailLines.push("Saturn-1 Burnable Collateral Regime: Not loaded");
      tableRows.push([
        esc("Burnable Collateral Regime"),
        badgeHtml("Not loaded"),
        esc("Not loaded"),
      ]);
    }

    if (esf?.available) {
      const esfAbiLabel = esf.abi_version === "v1.4_6arg"
        ? "v1.4 6-arg"
        : "UPGRADED v1.4.1 Gloas CHECK";
      const esfQueueBadge = esf.aggregate_bypasses_deposit_pool_queue
        ? "QUEUE BYPASSED"
        : BigInt(esf.aggregate_swept_to_deposit_pool_eth_wei) > 0n
          ? "QUEUE SWEEP"
          : "NO EXITING PRINCIPAL";
      const esfNoExDuration = formatNoExclusiveDuration(esf.no_exclusive_window_seconds);
      const esfNodeBalDetail = esf.deposit_pool_node_balance_wei !== null
        ? `${formatWeiToEth6Grouped(esf.deposit_pool_node_balance_wei)} ETH`
        : "n/a";
      const esfEarliestUnlockDetail = esf.earliest_cl_megapool !== null
        ? `${short(esf.earliest_cl_megapool, 12)} @ ${esf.earliest_cl_unlock_utc} (${formatCountdownSeconds(esf.earliest_cl_seconds_until_unlock)})`
        : "none (EL-only)";
      const esfPrincipalText = [
        `blk=${fmtInt(esf.block_number)}`,
        `ABI=${esfAbiLabel}`,
        `exiting_toUser=${formatWeiToEth6Grouped(esf.total_exiting_to_user_eth_wei)} ETH (${fmtInt(esf.total_exiting_validator_count)} exiting / ${fmtInt(esf.total_active_validator_count)} active across ${fmtInt(esf.megapools_with_exiting_validators)}/${fmtInt(esf.tracked_megapool_count)} Megapools, ${fmtInt(esf.dual_deep_2tx_zone_megapool_count)}/${fmtInt(esf.tracked_megapool_count)} 2-tx zone)`,
        `retained=${formatWeiToEth6Grouped(esf.aggregate_retained_burnable_eth_wei)} ETH`,
        `swept=${formatWeiToEth6Grouped(esf.aggregate_swept_to_deposit_pool_eth_wei)} ETH`,
        `shortfall=${formatWeiToEth6Grouped(esf.collateral_shortfall_eth_wei)} ETH -> rem=${formatWeiToEth6Grouped(esf.remaining_collateral_shortfall_after_exits_wei)} ETH (target=${formatWadPct2(esf.target_collateral_rate_wad)} / ${formatWeiToEth6Grouped(esf.target_collateral_eth_wei)} ETH)`,
        `burnable_now=${formatWeiExactOrEth6(esf.immediately_burnable_eth_wei)} (0-wei conservation=${esf.reth_total_collateral_conservation_verified})`,
      ].join(" · ");
      const esfQueueTimingText = [
        `queue_demand=${formatWeiToEth6Grouped(esf.queue_total_demand_wei)} ETH (mq=${formatWeiToEth6Grouped(esf.minipool_queue_effective_capacity_wei)} ETH, req=${formatWeiToEth6Grouped(esf.requested_total_wei)} ETH)`,
        `dp_bal=${formatWeiToEth6Grouped(esf.deposit_pool_balance_wei)} ETH (excess=${formatWeiExactOrEth6(esf.deposit_pool_excess_balance_wei)}, node=${esfNodeBalDetail}, deficit=${formatWeiToEth6Grouped(esf.queue_deficit_to_excess_wei)} ETH, queue_locked=${esf.deposit_pool_is_queue_locked}, dp_excess_id=${esf.deposit_pool_excess_identity_verified})`,
        `NO-exclusive=${fmtInt(esf.no_exclusive_window_epochs)} epochs / ${esfNoExDuration} (shortfall_delay=${fmtInt(esf.shortfall_delay_epochs)} epochs, dissolve=${formatNoExclusiveDuration(esf.time_before_dissolve_seconds)})`,
        `earliest_unlock=${esfEarliestUnlockDetail}`,
        `reqs=${fmtInt(esf.el_requests_used)} (${esf.capture_mode})`,
        "USD 0",
        `observation_only=${esf.observation_only}`,
      ].join(" · ");
      detailLines.push(
        `Saturn-1 Exit-Settlement Forecast [${shadowNonDirectBadge}] · ${esfPrincipalText} · sha256=${short(esf.report_sha256, 12)}`
      );
      detailLines.push(
        `Saturn-1 Exit-Settlement Queue & Timing: ${esfQueueTimingText} · binding=${short(esf.forecast_binding_sha256, 12)}`
      );
      tableRows.push(
        [
          esc("Saturn-1 Exit-Settlement Forecast (Principal / Target Buffer / ABI)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(esfAbiLabel),
            badgeHtml(esfQueueBadge),
            badgeHtml(`0-wei conservation=${esf.reth_total_collateral_conservation_verified}`),
            badgeHtml(`burnable=${formatWeiExactOrEth6(esf.immediately_burnable_eth_wei)}`),
          ].join(" "),
          `${esc(esfPrincipalText)} · ${digestHtml(esf.report_sha256)}`,
        ],
        [
          esc("Saturn-1 Exit-Settlement Forecast (DepositPool Queue / NO-Exclusive Timing)"),
          [
            badgeHtml(shadowNonDirectBadge),
            badgeHtml(`2-tx=${fmtInt(esf.dual_deep_2tx_zone_megapool_count)}/${fmtInt(esf.tracked_megapool_count)}`),
            badgeHtml(`NO-excl=${fmtInt(esf.no_exclusive_window_epochs)} epochs / ${esfNoExDuration}`),
            badgeHtml(`queue_locked=${esf.deposit_pool_is_queue_locked}`),
            badgeHtml("USD 0"),
          ].join(" "),
          `${esc(esfQueueTimingText)} · binding ${digestHtml(esf.forecast_binding_sha256)}`,
        ],
      );
    } else if (esf !== null) {
      detailLines.push("Saturn-1 Exit-Settlement Forecast: Not loaded");
      tableRows.push([
        esc("Saturn-1 Exit-Settlement Forecast"),
        badgeHtml("Not loaded"),
        esc("Not loaded"),
      ]);
    }

    if (cvp?.available) {
      const cvpVerdictLabel = formatCurveAdapterVerdictLabel(cvp.adapter_verdict);
      const cvpTotalReth = `${formatWeiToEth6Grouped(cvp.total_reth_reserve_wei)} rETH`;
      const cvpTotalTvl =
        cvp.total_tvl_eth_wei !== null
          ? `${formatWeiToEth6Grouped(cvp.total_tvl_eth_wei)} ETH`
          : "n/a";
      const cvpDirectBest =
        cvp.best_direct_pool_key !== null
          ? `${cvp.best_direct_pool_key} (${formatSignedBps(cvp.best_direct_edge_bps)})`
          : "none";
      const cvpWstethBest =
        cvp.best_wsteth_pool_key !== null
          ? `${cvp.best_wsteth_pool_key} (${formatSignedBps(cvp.best_wsteth_edge_bps)})`
          : "none";
      const cvpQualifying =
        cvp.qualifying_pool_keys.length > 0 ? cvp.qualifying_pool_keys.join(", ") : "none";
      const cvpText = [
        `blk=${fmtInt(cvp.block_number)}`,
        `verdict=${cvp.adapter_verdict} (${cvpVerdictLabel})`,
        `pools=${fmtInt(cvp.verified_pool_count)}/${fmtInt(cvp.pool_count)}`,
        `total_reth=${cvpTotalReth}`,
        `total_tvl=${cvpTotalTvl}`,
        `best_direct=${cvpDirectBest}`,
        `best_wsteth=${cvpWstethBest}`,
        `qualifying=[${cvpQualifying}]`,
        `EIP-170=${fmtInt(cvp.eip170_remaining_bytes)} B`,
        `reqs=${fmtInt(cvp.rpc_requests_used)} (${cvp.probe_mode})`,
        "USD 0",
        `observation_only=${cvp.observation_only}`,
      ].join(" · ");
      detailLines.push(
        `Curve 4-Pool Venues Probe [${shadowNonDirectBadge}] · ${cvpText} · sha256=${short(cvp.report_sha256, 12)} · file=${short(cvp.source_file_sha256, 12)}`
      );
      tableRows.push([
        esc("Curve 4-Pool Venues Probe (Depth & EIP-170 Verdict)"),
        [
          badgeHtml(shadowNonDirectBadge),
          badgeHtml(cvpVerdictLabel),
          badgeHtml(`pools=${fmtInt(cvp.verified_pool_count)}/${fmtInt(cvp.pool_count)}`),
          badgeHtml(`EIP-170=${fmtInt(cvp.eip170_remaining_bytes)} B`),
          badgeHtml("USD 0"),
        ].join(" "),
        `${esc(cvpText)} · ${digestHtml(cvp.report_sha256)} · file ${digestHtml(cvp.source_file_sha256)}`,
      ]);
    } else if (cvp !== null) {
      detailLines.push("Curve 4-Pool Venues Probe: Not loaded");
      tableRows.push([
        esc("Curve 4-Pool Venues Probe"),
        badgeHtml("Not loaded"),
        esc("Not loaded"),
      ]);
    }

    if (ddcs?.available) {
      const ddcsRange = `${formatSurgeWeiToEth(ddcs.min_surge_eth_wei)}..${formatSurgeWeiToEth(ddcs.max_surge_eth_wei)} (${fmtInt(ddcs.surge_count)} surges)`;
      const ddcsHighSingle =
        ddcs.highest_single_tx_surge_eth_wei !== null
          ? formatSurgeWeiToEth(ddcs.highest_single_tx_surge_eth_wei)
          : "none";
      const ddcsLowDual =
        ddcs.lowest_dual_2tx_surge_eth_wei !== null
          ? formatSurgeWeiToEth(ddcs.lowest_dual_2tx_surge_eth_wei)
          : "none";
      const ddcsCrossoverBadge = ddcs.crossover_detected
        ? (ddcs.monotonic_crossover ? "MONOTONIC CROSSOVER" : "NON-MONOTONIC CROSSOVER")
        : "NO CROSSOVER";
      const ddcsBribeBadge = ddcs.concentrate_bribe_on_final_tx
        ? `FINAL-TX BRIBE ${formatBpsPct2(ddcs.max_final_tx_bribe_share_bps)}`
        : `STANDARD BRIBE ${formatBpsPct2(ddcs.max_final_tx_bribe_share_bps)}`;
      const ddcsOsakaBadge = !ddcs.osaka_parity_evaluated
        ? "OSAKA PARITY NOT EVALUATED"
        : ddcs.all_osaka_winner_agreed
          ? `OSAKA PARITY AGREED (${fmtInt(ddcs.max_osaka_drift_bps)} bps)`
          : `OSAKA WINNER DISAGREED (${fmtInt(ddcs.max_osaka_drift_bps)} bps)`;
      const ddcsText = [
        `blk=${fmtInt(ddcs.block_number)}`,
        `range=${ddcsRange}`,
        `crossover=${ddcsHighSingle} -> ${ddcsLowDual} (${ddcsCrossoverBadge})`,
        `max_2tx_gain=${formatSignedWeiToEth6(ddcs.max_dual_2tx_gain_wei)} ETH`,
        `final_tx_bribe=${formatBpsPct2(ddcs.max_final_tx_bribe_share_bps)} (concentrate=${ddcs.concentrate_bribe_on_final_tx})`,
        `${ddcsOsakaBadge} (drills=${fmtInt(ddcs.osaka_drill_invocations)})`,
        `base_fee=${formatWeiToGwei3(ddcs.effective_base_fee_wei)} Gwei`,
        `reqs=${fmtInt(ddcs.total_rpc_requests_used)} (${ddcs.sweep_capture_mode})`,
        `safety=${ddcs.all_safety_invariants_passed}`,
        "USD 0",
      ].join(" · ");
      detailLines.push(
        `Dual-Deep 2-Tx Crossover Sweep [${shadowNonDirectBadge}] · ${ddcsText} · sha256=${short(ddcs.report_sha256, 12)} · file=${short(ddcs.source_file_sha256, 12)}`
      );
      tableRows.push([
        esc("Dual-Deep 2-Tx Crossover Sweep (Boundary / Final-Tx Bribe / Osaka Parity)"),
        [
          badgeHtml(shadowNonDirectBadge),
          badgeHtml(ddcsCrossoverBadge),
          badgeHtml(ddcsBribeBadge),
          badgeHtml(ddcsOsakaBadge),
          badgeHtml("USD 0"),
        ].join(" "),
        `${esc(ddcsText)} · ${digestHtml(ddcs.report_sha256)} · file ${digestHtml(ddcs.source_file_sha256)}`,
      ]);
    } else if (ddcs !== null) {
      detailLines.push("Dual-Deep 2-Tx Crossover Sweep: Not loaded");
      tableRows.push([
        esc("Dual-Deep 2-Tx Crossover Sweep"),
        badgeHtml("Not loaded"),
        esc("Not loaded"),
      ]);
    }

    if (tdce?.available) {
      const tdceVerdictLabel = formatTriDeepCurveVerdictLabel(tdce.curve_adapter_contract_verdict);
      const tdceDriftBadge = tdce.same_block_all_three
        ? `SAME-BLOCK ${fmtInt(tdce.cl_probe_block_number)}`
        : `CROSS-BLOCK DRIFT ${tdce.block_drift_curve_vs_cl > 0 ? `+${fmtInt(tdce.block_drift_curve_vs_cl)}` : fmtInt(tdce.block_drift_curve_vs_cl)}`;
      const tdceText = [
        `blocks=CL:${fmtInt(tdce.cl_probe_block_number)}/wstETH:${fmtInt(tdce.wsteth_pools_block_number)}/Curve:${fmtInt(tdce.curve_venues_block_number)} (${tdceDriftBadge})`,
        `pool=${tdce.target_curve_pool_key}`,
        `verdict=${tdce.curve_adapter_contract_verdict} (${tdceVerdictLabel})`,
        `max_curve_gain=${formatSignedWeiToEth6(tdce.max_best_curve_gain_vs_incumbent_wei)} ETH (${formatSignedBps(tdce.max_best_curve_gain_bps_of_incumbent)})`,
        `shared_1st_hop_slip=${formatSignedWeiToEth6(tdce.max_shared_first_hop_marginal_slippage_wei)} ETH`,
        `unshared_C_potential=${formatSignedWeiToEth6(tdce.qualifying_max_c_unshared_potential_wei)} ETH`,
        `wins=A:${fmtInt(tdce.incumbent_win_count)}/B:${fmtInt(tdce.candidate_b_win_count)}/C:${fmtInt(tdce.candidate_c_win_count)}/none:${fmtInt(tdce.none_profitable_count)} (beats=${fmtInt(tdce.cells_any_curve_beats_incumbent)}/${fmtInt(tdce.total_cells)})`,
        `EIP-170=${fmtInt(tdce.eip170_executor_remaining_bytes)} B -> ${fmtInt(tdce.projected_post_adapter_margin_bytes)} B`,
        "0 RPC · USD 0",
        `observation_only=${tdce.observation_only}`,
      ].join(" · ");
      detailLines.push(
        `Tri-Deep Curve 2nd-Leg Eval [${shadowNonDirectBadge}] · ${tdceText} · sha256=${short(tdce.report_sha256, 12)} · binding=${short(tdce.eval_binding_sha256, 12)} · file=${short(tdce.source_file_sha256, 12)}`
      );
      tableRows.push([
        esc("Tri-Deep Curve 2nd-Leg Eval (Shared 1st-Hop Slippage & EIP-170 Verdict)"),
        [
          badgeHtml(shadowNonDirectBadge),
          badgeHtml(tdceVerdictLabel),
          badgeHtml(tdceDriftBadge),
          badgeHtml(`EIP-170=${fmtInt(tdce.eip170_executor_remaining_bytes)}->${fmtInt(tdce.projected_post_adapter_margin_bytes)} B`),
          badgeHtml("0 RPC / USD 0"),
        ].join(" "),
        `${esc(tdceText)} · ${digestHtml(tdce.report_sha256)} · binding ${digestHtml(tdce.eval_binding_sha256)} · file ${digestHtml(tdce.source_file_sha256)}`,
      ]);
    } else if (tdce !== null) {
      detailLines.push("Tri-Deep Curve 2nd-Leg Eval: Not loaded");
      tableRows.push([
        esc("Tri-Deep Curve 2nd-Leg Eval"),
        badgeHtml("Not loaded"),
        esc("Not loaded"),
      ]);
    }

    if (fwp?.available) {
      const fwpVerdictLabel = formatFluidFirstHopVerdictLabel(fwp.first_hop_adapter_verdict);
      const fwpDepthWsteth = `${formatWeiToEth2Grouped(fwp.total_available_wsteth_wei)} wstETH`;
      const fwpDepthEth = `${formatWeiToEth2Grouped(fwp.total_available_eth_wei)} ETH`;
      const fwpCrossNet = fwp.crossover_size_eth !== null ? `${fmtInt(fwp.crossover_size_eth)} ETH` : "none";
      const fwpCrossGross = fwp.crossover_size_gross_eth !== null ? `${fmtInt(fwp.crossover_size_gross_eth)} ETH` : "none";
      const fwpCliffs =
        fwp.ekubo_depth_cliff_sizes_eth.length > 0
          ? fwp.ekubo_depth_cliff_sizes_eth.map(s => `${fmtInt(s)} ETH`).join(", ")
          : "none";
      const fwpCrossBadge =
        fwp.crossover_size_eth !== null
          ? `CROSSOVER ${fmtInt(fwp.crossover_size_eth)} ETH`
          : "NO CROSSOVER";
      const fwpCliffBadge =
        fwp.ekubo_depth_cliff_sizes_eth.length > 0
          ? `EKUBO CLIFF ${fwpCliffs}`
          : "NO EKUBO CLIFF";
      const fwpText = [
        `blk=${fmtInt(fwp.block_number)}`,
        `pool=${fwp.pool_key} (${short(fwp.pool_address, 12)})`,
        `depth=${fwpDepthWsteth} / ${fwpDepthEth}`,
        `fee=${formatFeePipsToBps2(fwp.fee_pips)} (${fmtInt(fwp.fee_pips)} pips)`,
        `quotable=${fmtInt(fwp.fluid_quotable_count)}/${fmtInt(fwp.ladder_count)}`,
        `max_impact=${formatSignedMillibps(fwp.max_size_fluid_price_impact_vs_1eth_millibps)}`,
        `ekubo_baseline=${fwp.ekubo_baseline_available}`,
        `crossover=${fwpCrossNet} net (${fwpCrossGross} gross)`,
        `ekubo_cliff=[${fwpCliffs}]`,
        `verdict=${fwp.first_hop_adapter_verdict} (${fwpVerdictLabel})`,
        `EIP-170=${fmtInt(fwp.eip170_executor_remaining_bytes)} B`,
        `reqs=${fmtInt(fwp.el_requests_used)} (${fwp.capture_mode})`,
        "USD 0",
        `observation_only=${fwp.observation_only}`,
      ].join(" · ");
      detailLines.push(
        `Fluid DEX Pool #1 wstETH/ETH Probe [${shadowNonDirectBadge}] · ${fwpText} · sha256=${short(fwp.report_sha256, 12)} · binding=${short(fwp.probe_binding_sha256, 12)} · file=${short(fwp.source_file_sha256, 12)}`
      );
      tableRows.push([
        esc("Fluid DEX Pool #1 wstETH/ETH First-Hop & Ekubo Probe"),
        [
          badgeHtml(shadowNonDirectBadge),
          badgeHtml(fwpVerdictLabel),
          badgeHtml(fwpCrossBadge),
          badgeHtml(fwpCliffBadge),
          badgeHtml(`EIP-170=${fmtInt(fwp.eip170_executor_remaining_bytes)} B`),
          badgeHtml("USD 0"),
        ].join(" "),
        `${esc(fwpText)} · ${digestHtml(fwp.report_sha256)} · binding ${digestHtml(fwp.probe_binding_sha256)} · file ${digestHtml(fwp.source_file_sha256)}`,
      ]);
    } else if (fwp !== null) {
      detailLines.push("Fluid DEX Pool #1 wstETH/ETH Probe: Not loaded");
      tableRows.push([
        esc("Fluid DEX Pool #1 wstETH/ETH Probe"),
        badgeHtml("Not loaded"),
        esc("Not loaded"),
      ]);
    }

    if (tdfd?.available) {
      const tdfdVerdictLabel = formatTriDeepFluidDisjointVerdictLabel(
        tdfd.eip170_architecture_verdict,
      );
      const tdfdBlockBadge = tdfd.same_block_all_four
        ? `SAME-BLOCK 4/4 (${fmtInt(tdfd.cl_probe_block_number)})`
        : `MAX BLOCK DRIFT +${fmtInt(tdfd.max_block_drift)}`;
      const tdfdPoolBadge = `${fmtInt(tdfd.candidate_d_unique_pool_count)}-POOL DISJOINT (${fmtInt(tdfd.candidate_d_shared_pool_count)} SHARED)`;
      const tdfdText = [
        `blk=${fmtInt(tdfd.cl_probe_block_number)} (${tdfdBlockBadge})`,
        `pools=${fmtInt(tdfd.candidate_d_unique_pool_count)} unique / ${fmtInt(tdfd.candidate_d_shared_pool_count)} shared (verified=${tdfd.candidate_d_disjoint_pools_verified})`,
        `verdict=${tdfd.eip170_architecture_verdict} (${tdfdVerdictLabel})`,
        `D_vs_inc=${formatSignedWeiToEth6(tdfd.max_candidate_d_gain_vs_incumbent_wei)} ETH (${formatSignedBps(tdfd.max_candidate_d_gain_vs_incumbent_bps)})`,
        `D_vs_C=${formatSignedWeiToEth6(tdfd.max_candidate_d_gain_vs_candidate_c_wei)} ETH`,
        `shared_1st_hop_slip=${formatSignedWeiToEth6(tdfd.max_shared_first_hop_slippage_wei)} ETH`,
        `wins=A:${fmtInt(tdfd.incumbent_win_count)}/B:${fmtInt(tdfd.candidate_b_win_count)}/C:${fmtInt(tdfd.candidate_c_win_count)}/D:${fmtInt(tdfd.candidate_d_win_count)}/none:${fmtInt(tdfd.none_profitable_count)} (D>inc=${fmtInt(tdfd.cells_candidate_d_beats_incumbent)}/${fmtInt(tdfd.total_cells)}, D>C=${fmtInt(tdfd.cells_candidate_d_beats_candidate_c)}/${fmtInt(tdfd.total_cells)})`,
        `EIP-170 Mono=${fmtInt(tdfd.monolithic_post_margin_bytes)} B / Companion-Tx3=${fmtInt(tdfd.companion_post_margin_bytes)} B`,
        `reqs=${fmtInt(tdfd.rpc_requests_used)} (${tdfd.capture_mode})`,
        "USD 0",
        `observation_only=${tdfd.observation_only}`,
      ].join(" · ");
      detailLines.push(
        `Tri-Deep 4-Strategy Fluid+Curve Disjoint Eval [${shadowNonDirectBadge}] · ${tdfdText} · sha256=${short(tdfd.report_sha256, 12)} · binding=${short(tdfd.eval_binding_sha256, 12)} · file=${short(tdfd.source_file_sha256, 12)}`,
      );
      tableRows.push([
        esc("Tri-Deep 4-Strategy Fluid+Curve Disjoint Eval (5-Pool & Monolithic vs Companion-Tx3)"),
        [
          badgeHtml(shadowNonDirectBadge),
          badgeHtml(tdfdVerdictLabel),
          badgeHtml(tdfdPoolBadge),
          badgeHtml(tdfdBlockBadge),
          badgeHtml(`Mono=${fmtInt(tdfd.monolithic_post_margin_bytes)} B / Comp=${fmtInt(tdfd.companion_post_margin_bytes)} B`),
          badgeHtml("USD 0"),
        ].join(" "),
        `${esc(tdfdText)} · ${digestHtml(tdfd.report_sha256)} · binding ${digestHtml(tdfd.eval_binding_sha256)} · file ${digestHtml(tdfd.source_file_sha256)}`,
      ]);
    } else if (tdfd !== null) {
      detailLines.push("Tri-Deep 4-Strategy Fluid+Curve Disjoint Eval: Not loaded");
      tableRows.push([
        esc("Tri-Deep 4-Strategy Fluid+Curve Disjoint Eval"),
        badgeHtml("Not loaded"),
        esc("Not loaded"),
      ]);
    }

    if (td3b?.available) {
      const td3bArchLabel = formatTriDeep3TxArchModeLabel(td3b.architecture_mode);
      const td3bBribeLabel = formatTriDeep3TxBribePolicyLabel(td3b.bribe_policy);
      const td3bFluidGainText =
        td3b.fluid_disjoint_net_gain_vs_shared_wei === null
          ? "n/a (shared_ekubo)"
          : `${formatSignedWeiToEth6(td3b.fluid_disjoint_net_gain_vs_shared_wei)} ETH`;
      const td3bBuilderBadge = `BUILDERS ${fmtInt(td3b.builder_count)}/${fmtInt(triDeep3TxMaxBuilders)}`;
      const td3bLiftBadge = `TX3 LIFT +${fmtInt(td3b.bribe_concentration_lift_bps)} BPS`;
      const td3bText = [
        `mode=${td3b.architecture_mode} (${td3bArchLabel})`,
        `tx=${fmtInt(td3b.tx_count)}`,
        `builders=${fmtInt(td3b.builder_count)}/${fmtInt(triDeep3TxMaxBuilders)}`,
        `pools=${fmtInt(td3b.unique_pool_count)} unique / ${fmtInt(td3b.pool_overlap_count)} overlap (disjoint=${td3b.all_legs_pool_disjoint}, collisions=${fmtInt(td3b.self_bid_collisions_admitted)}, seq_depletion=${td3b.sequential_depletion_accounted})`,
        `net_pre=${formatWeiToEth6(td3b.combined_net_before_bribe_wei)} ETH`,
        `bribe=${formatWeiToEth6(td3b.total_policy_bribe_wei)} ETH`,
        `net_post=${formatWeiToEth6(td3b.combined_net_profit_after_bribe_wei)} ETH`,
        `bribe_policy=${td3b.bribe_policy} (${td3bBribeLabel})`,
        `tx3_share=${fmtInt(td3b.final_tx3_bribe_share_bps)} bps (${formatBpsPct(td3b.final_tx3_bribe_share_bps)})`,
        `lift=+${fmtInt(td3b.bribe_concentration_lift_bps)} bps`,
        `fluid_gain_vs_shared=${td3bFluidGainText}`,
        `gas=${fmtInt(td3b.total_gas_used)}`,
        `unsigned_only=${td3b.unsigned_only}`,
        `raw_signed=${td3b.raw_signed_tx_present}`,
        `broadcast=${td3b.broadcast_attempted}`,
        "0 RPC · USD 0",
      ].join(" · ");
      detailLines.push(
        `3-Tx Non-Splitting PBS Shadow Bundle Spec [${shadowNonDirectBadge}] · ${td3bText} · sha256=${short(td3b.report_sha256, 12)} · spec=${short(td3b.spec_sha256, 12)} · file=${short(td3b.source_file_sha256, 12)}`,
      );
      tableRows.push([
        esc("3-Tx Non-Splitting PBS Shadow Bundle Spec (5-Pool Disjoint & Reverse-Waterfall Tx3 Lift)"),
        [
          badgeHtml(shadowNonDirectBadge),
          badgeHtml(td3bArchLabel),
          badgeHtml(td3bBribeLabel),
          badgeHtml(td3bBuilderBadge),
          badgeHtml(td3bLiftBadge),
          badgeHtml("UNSIGNED / 0 RPC / USD 0"),
        ].join(" "),
        `${esc(td3bText)} · ${digestHtml(td3b.report_sha256)} · spec ${digestHtml(td3b.spec_sha256)} · file ${digestHtml(td3b.source_file_sha256)}`,
      ]);
    } else if (td3b !== null) {
      detailLines.push("3-Tx Non-Splitting PBS Shadow Bundle Spec: Not loaded");
      tableRows.push([
        esc("3-Tx Non-Splitting PBS Shadow Bundle Spec"),
        badgeHtml("Not loaded"),
        esc("Not loaded"),
      ]);
    }

    if (tdfm?.available) {
      const tdfmRecLabel = formatTriDeepFluidMonitorRecLabel(
        tdfm.rolling_architecture_recommendation,
      );
      const tdfmSpanBadge = `SPAN ${fmtInt(tdfm.first_block_number)}..${fmtInt(tdfm.last_block_number)} (${fmtInt(tdfm.same_block_sample_count)}/${fmtInt(tdfm.sample_count)} SAME-BLOCK)`;
      const tdfmRatesBadge = `MONO ${formatBpsPct2(tdfm.monolithic_curve_only_same_block_rate_bps)} / COMP ${formatBpsPct2(tdfm.companion_tx3_same_block_rate_bps)}`;
      const tdfmDriftBadge = tdfm.all_same_block_all_four
        ? "ALL SAME-BLOCK 4/4 (DRIFT 0)"
        : `CROSS-BLOCK ${fmtInt(tdfm.cross_block_sample_count)} (DRIFT +${fmtInt(tdfm.max_observed_block_drift)})`;
      const tdfmText = [
        `blocks=${fmtInt(tdfm.first_block_number)}..${fmtInt(tdfm.last_block_number)} (span=${fmtInt(tdfm.block_span)})`,
        `cohort=${fmtInt(tdfm.same_block_sample_count)}/${fmtInt(tdfm.sample_count)} same-block (${fmtInt(tdfm.cross_block_sample_count)} cross-block, max_drift=${fmtInt(tdfm.max_observed_block_drift)}, all_same_block=${tdfm.all_same_block_all_four})`,
        `rec=${tdfm.rolling_architecture_recommendation} (${tdfmRecLabel})`,
        `mono=${fmtInt(tdfm.monolithic_curve_only_same_block_count)}/${fmtInt(tdfm.same_block_sample_count)} (${fmtInt(tdfm.monolithic_curve_only_same_block_rate_bps)} bps / ${formatBpsPct2(tdfm.monolithic_curve_only_same_block_rate_bps)})`,
        `companion_tx3=${fmtInt(tdfm.companion_tx3_same_block_count)}/${fmtInt(tdfm.same_block_sample_count)} (${fmtInt(tdfm.companion_tx3_same_block_rate_bps)} bps / ${formatBpsPct2(tdfm.companion_tx3_same_block_rate_bps)})`,
        `tick_cap=${fmtInt(tdfm.ekubo_hit_tick_cap_same_block_count)}/${fmtInt(tdfm.same_block_sample_count)} (${fmtInt(tdfm.ekubo_hit_tick_cap_same_block_rate_bps)} bps)`,
        `D>C=${fmtInt(tdfm.samples_candidate_d_beats_c_count)}/${fmtInt(tdfm.sample_count)} (${fmtInt(tdfm.samples_candidate_d_beats_c_rate_bps)} bps)`,
        `med_ekubo=${formatWeiToEth2Grouped(tdfm.ekubo_capacity_median_wsteth_wei)} wstETH`,
        `med_fluid=${formatWeiToEth2Grouped(tdfm.fluid_available_median_wsteth_wei)} wstETH`,
        `med_curve=${formatWeiToEth2Grouped(tdfm.curve_reth_reserve_median_wei)} rETH`,
        `med_C=${formatSignedWeiToEth6(tdfm.candidate_c_gain_median_wei)} ETH`,
        `med_D=${formatSignedWeiToEth6(tdfm.candidate_d_gain_median_wei)} ETH`,
        `med_D_vs_C=${formatSignedWeiToEth6(tdfm.candidate_d_vs_c_gain_median_wei)} ETH`,
        `reqs=${fmtInt(tdfm.total_monitor_rpc_requests_used)} (${tdfm.monitor_capture_mode})`,
        "USD 0",
        `observation_only=${tdfm.observation_only}`,
      ].join(" · ");
      detailLines.push(
        `Multi-Block Rolling 4-Protocol Fluid+Curve Monitor [${shadowNonDirectBadge}] · ${tdfmText} · sha256=${short(tdfm.report_sha256, 12)} · binding=${short(tdfm.monitor_binding_sha256, 12)} · file=${short(tdfm.source_file_sha256, 12)}`,
      );
      tableRows.push([
        esc("Multi-Block Rolling 4-Protocol Fluid+Curve Monitor (Depth & EIP-170 Regime)"),
        [
          badgeHtml(shadowNonDirectBadge),
          badgeHtml(tdfmRecLabel),
          badgeHtml(tdfmSpanBadge),
          badgeHtml(tdfmRatesBadge),
          badgeHtml(tdfmDriftBadge),
          badgeHtml("USD 0"),
        ].join(" "),
        `${esc(tdfmText)} · ${digestHtml(tdfm.report_sha256)} · binding ${digestHtml(tdfm.monitor_binding_sha256)} · file ${digestHtml(tdfm.source_file_sha256)}`,
      ]);
    } else if (tdfm !== null) {
      detailLines.push("Multi-Block Rolling 4-Protocol Fluid+Curve Monitor: Not loaded");
      tableRows.push([
        esc("Multi-Block Rolling 4-Protocol Fluid+Curve Monitor"),
        badgeHtml("Not loaded"),
        esc("Not loaded"),
      ]);
    }

    if (cogd?.available) {
      const cogdVerdictLabel = formatCurveOsakaGasVerdictLabel(cogd.gas_calibration_verdict);
      const cogdForkBadge = `FORK #${fmtInt(cogd.fork_block_number)} (${cogd.hardfork.toUpperCase()})`;
      const cogdParityBadge = cogd.all_exact_0wei_parity
        ? `0-WEI PARITY (${fmtInt(cogd.executed_size_count)}/${fmtInt(cogd.size_count)})`
        : `DRIFT ${fmtInt(cogd.max_evm_vs_get_dy_drift_bps)} BPS (${fmtInt(cogd.executed_size_count)}/${fmtInt(cogd.size_count)})`;
      const cogdGasBadge = `REC ${fmtInt(cogd.recommended_calibrated_curve_tx_base_gas)} (${formatSignedInt(cogd.delta_vs_470k_gas)} vs 470K)`;
      const cogdProbeText =
        cogd.all_probe_get_dy_match_0wei === null
          ? "probe_0wei=n/a"
          : `probe_0wei=${cogd.all_probe_get_dy_match_0wei}`;
      const cogdLbText =
        cogd.all_offline_lower_bound_conservative === null
          ? "offline_lb_safe=n/a"
          : `offline_lb_safe=${cogd.all_offline_lower_bound_conservative}`;
      const cogdText = [
        `fork=${fmtInt(cogd.fork_block_number)} (${short(cogd.fork_block_hash, 12)}, ${cogd.hardfork}, ${cogd.capture_mode})`,
        `executed=${fmtInt(cogd.executed_size_count)}/${fmtInt(cogd.size_count)} (failed=${fmtInt(cogd.failed_size_count)}, all=${cogd.all_sizes_executed})`,
        `0wei_parity=${cogd.all_exact_0wei_parity} (within_1bps=${cogd.all_within_1bps_parity}, max_drift=${cogd.max_abs_evm_vs_get_dy_drift_wei} wei / ${fmtInt(cogd.max_evm_vs_get_dy_drift_bps)} bps)`,
        `burn_0wei=${cogd.all_burn_eth_parity_0wei}`,
        cogdProbeText,
        cogdLbText,
        `ex_gas=med ${fmtInt(cogd.median_curve_exchange_gas)} / max ${fmtInt(cogd.max_curve_exchange_gas)}`,
        `burn_gas=med ${fmtInt(cogd.median_reth_burn_gas)}`,
        `ekubo_oh=${fmtInt(cogd.ekubo_first_hop_overhead_gas)}`,
        `cal_total=med ${fmtInt(cogd.median_calibrated_curve_tx_total_gas)} / max ${fmtInt(cogd.max_calibrated_curve_tx_total_gas)}`,
        `baseline=${fmtInt(cogd.conservative_baseline_gas)} -> rec=${fmtInt(cogd.recommended_calibrated_curve_tx_base_gas)} (${formatSignedInt(cogd.delta_vs_470k_gas)})`,
        `verdict=${cogd.gas_calibration_verdict} (${cogdVerdictLabel})`,
        `local_fork_only=${cogd.local_fork_only}`,
        "USD 0",
      ].join(" · ");
      detailLines.push(
        `Curve CryptoSwap + rETH.burn Osaka Gas Drill [${shadowNonDirectBadge}] · ${cogdText} · sha256=${short(cogd.report_sha256, 12)} · file=${short(cogd.source_file_sha256, 12)}`,
      );
      tableRows.push([
        esc("Curve CryptoSwap + rETH.burn Osaka Gas & 0-Wei Parity Drill"),
        [
          badgeHtml(shadowNonDirectBadge),
          badgeHtml(cogdVerdictLabel),
          badgeHtml(cogdForkBadge),
          badgeHtml(cogdParityBadge),
          badgeHtml(cogdGasBadge),
          badgeHtml("LOCAL-FORK ONLY"),
          badgeHtml("USD 0"),
        ].join(" "),
        `${esc(cogdText)} · ${digestHtml(cogd.report_sha256)} · file ${digestHtml(cogd.source_file_sha256)}`,
      ]);
    } else if (cogd !== null) {
      detailLines.push("Curve CryptoSwap + rETH.burn Osaka Gas Drill: Not loaded");
      tableRows.push([
        esc("Curve CryptoSwap + rETH.burn Osaka Gas Drill"),
        badgeHtml("Not loaded"),
        esc("Not loaded"),
      ]);
    }

    if (cae?.available) {
      const caeReadinessLabel = formatCurveAdapterReadinessLabel(cae.contract_prototype_readiness);
      const caeMarginBadge = `EIP-170 ${fmtInt(cae.runtime_bytecode_bytes)}->${fmtInt(cae.projected_runtime_bytes)} B (REM ${formatSignedInt(cae.projected_remaining_margin_bytes)} B vs ${fmtInt(cae.safe_margin_floor_bytes)} B)`;
      const caeCodecBadge = `PACKED ${fmtInt(cae.packed_calldata_bytes)} B (${cae.selector_hex})`;
      const caeContractBadge = "CONTRACT_MODIFIED=FALSE";
      const caeMonText = cae.monitor_provided
        ? `monitor=verified (${short(cae.monitor_report_sha256, 12)})`
        : "monitor=absent";
      const caeText = [
        `runtime=${fmtInt(cae.runtime_bytecode_bytes)}/${fmtInt(cae.eip170_limit_bytes)} B (rem=${formatSignedInt(cae.remaining_eip170_margin_bytes)} B, within=${cae.within_eip170_limit})`,
        `budget=+${fmtInt(cae.estimated_curve_adapter_bytes)} B -> proj=${fmtInt(cae.projected_runtime_bytes)} B (proj_rem=${formatSignedInt(cae.projected_remaining_margin_bytes)} B vs floor=${fmtInt(cae.safe_margin_floor_bytes)} B, fits=${cae.fits_within_eip170_safely})`,
        `initcode=${fmtInt(cae.creation_bytecode_bytes)}/${fmtInt(cae.eip3860_initcode_limit_bytes)} B (rem=${formatSignedInt(cae.remaining_eip3860_margin_bytes)} B, within=${cae.within_eip3860_limit})`,
        `keccak=${short(cae.runtime_bytecode_keccak256, 12)}`,
        `codec=${cae.selector_hex} (${fmtInt(cae.packed_calldata_bytes)} B, saved=${fmtInt(cae.calldata_bytes_saved_vs_standard_abi)} B vs ABI, non_colliding=${cae.selector_non_collision_verified})`,
        `gas_2028=${fmtInt(cae.eip2028_calldata_gas)} / floor_7623=${fmtInt(cae.eip7623_calldata_floor_gas)}`,
        caeMonText,
        `readiness=${cae.contract_prototype_readiness} (${caeReadinessLabel}, reason=${cae.readiness_reason})`,
        `safety_all_passed=${cae.safety_invariants_all_passed}`,
        `contract_modified=${cae.contract_modified}`,
        "0 RPC",
        "USD 0",
      ].join(" · ");
      const caeDigestTail = cae.monitor_report_sha256
        ? `${digestHtml(cae.report_sha256)} · monitor ${digestHtml(cae.monitor_report_sha256)} · file ${digestHtml(cae.source_file_sha256)}`
        : `${digestHtml(cae.report_sha256)} · file ${digestHtml(cae.source_file_sha256)}`;
      detailLines.push(
        `Pre-Contract Curve Adapter EIP-170 Audit [${shadowNonDirectBadge}] · ${caeText} · sha256=${short(cae.report_sha256, 12)} · file=${short(cae.source_file_sha256, 12)}`,
      );
      tableRows.push([
        esc("Pre-Contract Curve Adapter EIP-170 Audit & 146 B Packed Codec"),
        [
          badgeHtml(shadowNonDirectBadge),
          badgeHtml(caeReadinessLabel),
          badgeHtml(caeMarginBadge),
          badgeHtml(caeCodecBadge),
          badgeHtml(caeContractBadge),
          badgeHtml("0 RPC · USD 0"),
        ].join(" "),
        `${esc(caeText)} · ${caeDigestTail}`,
      ]);
    } else if (cae !== null) {
      detailLines.push("Pre-Contract Curve Adapter EIP-170 Audit: Not loaded");
      tableRows.push([
        esc("Pre-Contract Curve Adapter EIP-170 Audit"),
        badgeHtml("Not loaded"),
        esc("Not loaded"),
      ]);
    }
  }
  $("radar-reth-detail").textContent = detailLines.join("\n");

  renderTable(
    "radar-reth-gates",
    rethGateColumns,
    tableRows,
    "快照未包含 rETH Burn 门禁明细"
  );
}

function renderRadar(summary, catalysts, engines, portfolio, capacity, rethBurn) {
  const { freshness, headroom, oos_telemetry: oos, pair_capacities: pairs } = capacity;
  const mode = summary.mode === "synthetic" ? "合成样本" : "公开影子观测（含合成演练）";
  const when = new Date(summary.observed_at_ms).toISOString();
  const ageLimit = freshness.max_age_seconds;
  const now = Date.now();
  if (summary.observed_at_ms > now ||
      (ageLimit !== null && (!Number.isSafeInteger(ageLimit) || ageLimit < 0))) {
    throw new Error("invalid radar clock");
  }
  const deadline = ageLimit === null ? Infinity : summary.observed_at_ms + ageLimit * 1000;
  if (freshness.stale || ["stale", "expired"].includes(freshness.status) || deadline <= now) {
    clearRadar(expired);
    return;
  }
  clearTimeout(expiryTimer);
  const allocation = portfolio.portfolio;
  $("radar-status").textContent = [
    mode, when, ageLimit === null ? "时效未知" : `时限 ${fmtInt(ageLimit)} 秒`,
    `报告 SHA-256 ${summary.radar_report_sha256}`,
  ].join(" · ");
  renderStats("radar-stats", [
    { label: "报告引擎", value: fmtInt(summary.engine_count) },
    { label: "来源事件", value: fmtInt(catalysts.item_count) },
    { label: "风险冻结事件", value: fmtInt(catalysts.risk_freeze_count) },
    { label: "模拟分配 (微美元)", value: fmtInt(allocation?.allocated_total_usd_micros ?? allocation?.allocated_usd_micros) },
  ]);
  $("radar-capacity").textContent = [
    headroom.available ? `报告名义额 ${fmtInt(headroom.deployable_notional_usd_micros)} 微美元` : "名义额未知",
    pairs.available ? `容量记录 ${fmtInt(pairs.pair_count)} 对` : "交易对容量未知",
    oos.available ? `样本外交易 ${fmtInt(oos.oos_trades_count)} 笔，净优势下界 ${oos.oos_lcb_net_edge_bps ?? "–"} bps` : "样本外数据未知",
  ].join(" · ");
  renderRethBurn(rethBurn);
  $("radar-catalyst-status").textContent =
    `EQN ${catalysts.status ?? "未知"} · 重点事件 ${fmtInt(catalysts.items.length)} / ${fmtInt(catalysts.matching_count)}` +
    (catalysts.truncated ? "（其余条目见引擎明细）" : "");
  renderTable("radar-catalysts", columns, catalysts.items.map(catalystRow), "快照未包含事件明细");
  $("radar-portfolio").textContent = JSON.stringify({ portfolio: allocation, capacity }, null, 2);
  $("radar-engines").textContent = JSON.stringify(engines.engines, null, 2);
  // Expire the retained view even when polling is paused.
  if (Number.isFinite(deadline)) expireAt(deadline);
}

export async function loadRadar() {
  const request = ++generation;
  $("radar-status").textContent = "正在核验雷达快照…";
  let summary;
  try {
    summary = await read("/api/v1/radar/summary");
    if (request !== generation) return;
    const [catalysts, engines, portfolio, capacity, rethBurn] = await Promise.all([
      read("/api/v1/radar/catalysts"),
      read("/api/v1/radar/engines"),
      read("/api/v1/radar/portfolio"),
      read("/api/v1/radar/capacity"),
      read("/api/v1/radar/reth-burn"),
    ]);
    if (request !== generation) return;
    verifySnapshot(summary, catalysts, engines, portfolio, capacity, rethBurn);
    renderRadar(summary, catalysts, engines, portfolio, capacity, rethBurn);
  } catch (error) {
    if (request !== generation) return;
    clearRadar(!summary && error.status === 404
      ? "未配置机会雷达目录（databases.radar_run）。"
      : "雷达读取失败或快照校验异常，旧数据已清除。");
  }
}
