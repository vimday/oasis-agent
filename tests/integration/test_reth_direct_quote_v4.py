"""Differential test of direct ETH/rETH quotes against the locked v4-core libraries."""

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from eth_abi.abi import encode

from oasis_agent.fastpath.cl_depth_quote import calculate_univ4_swap_fee
from oasis_agent.fastpath.reth_direct_quotes import direct_quotes_for_size
from oasis_agent.fastpath.reth_quote_ladder import build_ladder, curve_quote, ladder_plan
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick
from tests.unit.test_reth_direct_quotes import _pools

_ROOT = Path(__file__).resolve().parents[2]
_CORE = _ROOT / "contracts/node_modules/@uniswap/v4-core"
_FIXTURE = _ROOT / "tests/fixtures/RethDirectQuote.t.sol"
_Q96 = 1 << 96


def _quote(pool: dict[str, Any], out: int) -> dict[str, Any]:
    rows = direct_quotes_for_size([pool], out)
    return next(r for r in rows if r["pool_id"] == pool["pool_id"])


def _cases() -> bytes:
    rows = []
    for original in _pools()[2:4]:
        spacing, lp = original["tick_spacing"], original["lp_fee_pips"]
        for i in range(256):
            # Asymmetric fees catch applying the reverse direction's protocol fee.
            protocol = (0, 1, 125, 1000, 999, 472, 11, 562)[i % 8]
            packed = protocol + ((1000 - protocol) << 12)
            fee = calculate_univ4_swap_fee(lp, packed, zero_for_one=True)
            tick = -8500 + (i * 257) % 15000
            low = tick // spacing * spacing
            a, b = sqrt_price_at_tick(tick), sqrt_price_at_tick(tick + 1)
            p = a + max(1, (b - a) * (1 + (i * 59) % 509) // 510)
            bits = (68, 75, 90, 96, 100, 110, 119, 124)[(i // 8) % 8]
            liq = (1 << bits) + i * 10**9 + 1
            pool = dict(
                original,
                liquidity=liq,
                tick=tick,
                sqrt_price_x96=p,
                protocol_fee=packed,
                swap_fee_pips=fee,
            )
            distance = p - sqrt_price_at_tick(low)
            cap = liq * distance // _Q96
            # For L > Q96, even cap - 1 can round all the way to the boundary.
            safe = min(cap - 1, liq * (distance - 1) // _Q96)
            # Only the low level can execute. Independently verify the discovered
            # upper endpoint and its six interior quotes against Solidity.
            ladder = build_ladder([pool], ladder_plan(1, (1, cap + 1)))
            boundary = ladder["curves"][pool["pool_id"]]["depth_limit"]
            assert int(boundary["reth_out_wei"]) == safe
            assert int(boundary["next_reth_out_wei"]) == safe + 1
            for out in (1, 2, 10**6, 10**9, cap // 17, cap // 2, safe - 1, safe):
                quote = _quote(pool, out)
                assert quote["status"] == "quoted"
                if out != 1:
                    curve = curve_quote(ladder, pool["pool_id"], out)
                    assert curve["status"] == "quoted"
                    assert curve["upper_kind"] == "depth_limit"
                    assert curve["eth_in_wei"] == quote["eth_in_wei"]
                rows.append((p, low, liq, out, packed, lp, int(quote["eth_in_wei"])))
            for out in (safe + 1, cap, cap + 1):
                assert _quote(pool, out)["status"] == "active_tick_boundary"
    return encode(["(uint160,int24,uint128,int256,uint24,uint24,uint256)[]"], [rows])


def test_exact_output_costs_match_v4_core(tmp_path: Path) -> None:
    # CI provisions Forge and pinned Solidity fixtures before the Python gate.
    assert json.loads((_CORE / "package.json").read_bytes())["version"] == "1.0.2"
    shutil.copytree(_CORE / "src/libraries", tmp_path / "src/libraries")
    (tmp_path / "test").mkdir()
    shutil.copyfile(_FIXTURE, tmp_path / "test" / _FIXTURE.name)
    (tmp_path / "cases.bin").write_bytes(_cases())
    (tmp_path / "foundry.toml").write_text(
        '[profile.default]\nsrc="empty"\nsolc_version="0.8.26"\nevm_version="cancun"\n'
        'optimizer=true\noptimizer_runs=200\nfs_permissions=[{access="read",path="./cases.bin"}]\n'
    )
    result = subprocess.run(
        [
            "forge",
            "test",
            "--offline",
            "--color",
            "never",
            "--match-contract",
            "RethDirectQuoteTest",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[PASS] test_4096DirectQuotes()" in result.stdout
