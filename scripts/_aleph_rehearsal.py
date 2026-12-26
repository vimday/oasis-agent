"""Isolated, rehearsal-only Aleph drill authority."""

import json
import stat
import sys
from pathlib import Path

from oasis_agent.live.atomic_authority import AtomicExecutionPolicy
from oasis_agent.live.atomic_authority_socket import (
    ProfitSigningAuthorityServer,
    make_local_key_signer,
)
from oasis_agent.risk.revert_budget import (
    RollingRevertBudgetPolicy,
    RollingRevertBudgetTracker,
)


def main() -> None:
    cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    key_path = Path(cfg["key_path"])
    info = key_path.lstat()
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
        raise RuntimeError("ephemeral operator key file must be mode 0600")
    key_bytes = bytes.fromhex(key_path.read_text(encoding="ascii").strip())

    policy = AtomicExecutionPolicy(
        chain_id=cfg["chain_id"],
        operator_account=cfg["operator_account"],
        executor_address=cfg["executor_address"],
        executor_code_hash=cfg["executor_code_hash"],
        intent_vault_address=cfg["intent_vault_address"],
        intent_vault_code_hash=cfg["intent_vault_code_hash"],
        batch_executor_address=cfg["batch_executor_address"],
        batch_executor_code_hash=cfg["batch_executor_code_hash"],
        allowed_pools=frozenset(cfg["allowed_pools"]),
        allowed_routers=frozenset(),
        allowed_reactors=frozenset(),
        allowed_profit_tokens=frozenset(cfg["allowed_profit_tokens"]),
        max_capital_usd_micros=500_000_000,
        max_daily_loss_usd_micros=200_000_000,
        max_cumulative_loss_usd_micros=500_000_000,
        max_gas_limit=2_000_000,
        max_fee_per_gas_wei=10_000_000_000,
        max_priority_fee_wei=1_000_000_000,
        max_deadline_horizon_s=600,
        release_gate_open=False,
        rehearsal_only=True,
    )
    rb_policy = RollingRevertBudgetPolicy(
        max_hourly_gas_burn_usd_micros=5_000_000,
        max_deep_reverts_per_hour=2,
        max_early_abort_gas=65_000,
        window_seconds=3_600,
    )
    signer = make_local_key_signer(key_bytes, cfg["operator_account"])
    server = ProfitSigningAuthorityServer(
        policy=policy,
        state_dir=Path(cfg["state_dir"]),
        endpoint=Path(cfg["endpoint"]),
        key_signer=signer,
        revert_tracker=RollingRevertBudgetTracker(rb_policy),
        max_signatures=12,
        ttl_seconds=300,
        allow_rehearsal_loopback_anvil=True,
        require_existing_state=bool(cfg["require_existing_state"]),
    )
    with server:
        server.bind()
        sys.stdout.write("READY\n")
        sys.stdout.flush()
        server.serve(max_requests=200)


if __name__ == "__main__":
    main()
