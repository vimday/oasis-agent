"""Offline unit tests for scripts/probe_base_cl_quote_exactness.py."""

import gzip
import json
from pathlib import Path

import pytest
from eth_abi.abi import encode

import scripts.probe_base_cl_quote_exactness as probe
from oasis_agent.fastpath import multichain_shadow as shadow
from oasis_agent.fastpath.block_snapshot import SnapshotCoverage
from oasis_agent.fastpath.bridge import FastpathCallError
from oasis_agent.fastpath.pool_graph import PoolKind, PoolNode
from oasis_agent.fastpath.venue_fees import VenueFeeSpec
from oasis_agent.models.common import canonical_json, sha256_hex

REPO = Path(__file__).resolve().parents[2]
FIXTURE = REPO / "docs/verification/fixtures/base_cl_quote_exactness_20261212.json"

WETH = "0x4200000000000000000000000000000000000006"
USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
CL_POOL = "0x" + "11" * 20
V3_POOL = "0x" + "22" * 20
BLOCK_HASH = "0x" + "ab" * 32
PARENT_HASH = "0x" + "cd" * 32
STATE_ROOT = "0x" + "ef" * 32


class _FakeLane:
    def __init__(
        self,
        *,
        chain_id: int = 8453,
        block_hash: str = BLOCK_HASH,
        cl_fee: int = 80,
        quote_overrides: dict[str, int] | None = None,
    ) -> None:
        self.chain_id = chain_id
        self.block_hash = block_hash
        self.cl_fee = cl_fee
        self.quote_overrides = quote_overrides or {}

    def call(self, method: str, params: list[object]) -> object:
        if method == "eth_chainId":
            return hex(self.chain_id)
        if method in ("eth_getBlockByNumber", "eth_getBlockByHash"):
            return {
                "number": hex(66_000_000),
                "hash": self.block_hash,
                "parentHash": PARENT_HASH,
                "stateRoot": STATE_ROOT,
                "baseFeePerGas": hex(1_000_000),
            }
        if method == "eth_getCode":
            return "0x60006000"
        raise AssertionError(f"unexpected call {method}")

    def multicall(
        self, calls: list[tuple[str, bool, bytes]], block_hash: str
    ) -> tuple[list[tuple[bool, bytes]], str]:
        replies: list[tuple[bool, bytes]] = []
        for target, _allow, data in calls:
            sel4 = data[:4]
            if sel4 == shadow.sel("fee()")[:4]:
                replies.append((True, encode(["uint24"], [self.cl_fee])))
            else:
                out = self.quote_overrides.get(target, 1_234_567)
                replies.append(
                    (True, encode(["uint256", "uint160", "uint32", "uint256"], [out, 1, 1, 90_000]))
                )
        return replies, ""


def _fake_specs_and_nodes() -> tuple[list[shadow.Spec], dict[str, PoolNode], SnapshotCoverage]:
    cl_spec = shadow.Spec(
        pool_id=CL_POOL,
        kind=PoolKind.V3,
        venue="aerodrome_cl",
        token0=WETH,
        token1=USDC,
        fee_pips=100,
        spacing=1,
        fee_spec=VenueFeeSpec(
            chain_id=8453,
            venue="aerodrome_cl",
            pool_kind=PoolKind.V3,
            fee_source="pool_fee_uint24",
            unit="pips",
        ),
    )
    v3_spec = shadow.Spec(
        pool_id=V3_POOL,
        kind=PoolKind.V3,
        venue="uniswap_v3",
        token0=WETH,
        token1=USDC,
        fee_pips=500,
        spacing=10,
        fee_spec=VenueFeeSpec(
            chain_id=8453,
            venue="uniswap_v3",
            pool_kind=PoolKind.V3,
            fee_source="v3_static_tier",
            unit="pips",
        ),
    )
    nodes = {
        CL_POOL: PoolNode(8453, CL_POOL, PoolKind.V3, WETH, USDC, 18, 6, 80, 66_000_000),
        V3_POOL: PoolNode(8453, V3_POOL, PoolKind.V3, WETH, USDC, 18, 6, 500, 66_000_000),
    }
    cov = SnapshotCoverage(
        pages_expected=6,
        pages_read=6,
        ticks_expected=10,
        ticks_read=10,
        fee_read=True,
        source_conflict=False,
        note="synthetic",
    )
    return [cl_spec, v3_spec], nodes, cov


def test_run_probe_measures_post_fix_cl_and_leaves_error_bounds_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    specs, nodes, cov = _fake_specs_and_nodes()
    monkeypatch.setattr(shadow, "discover", lambda lane, chain, bh: specs)
    monkeypatch.setattr(
        shadow, "read_state_with_coverage", lambda lane, chain, sp, bh, h: (nodes, "0x", [], cov)
    )

    class _Q:
        def __init__(self, out: int) -> None:
            self.amount_out = out

    monkeypatch.setattr(probe, "quote_pool", lambda node, token_in, amt: _Q(1_234_567))

    report = probe.run_probe(
        main_lane=_FakeLane(cl_fee=80),
        quoter_lane=_FakeLane(cl_fee=80),
        main_source="https://base-rpc.publicnode.com",
        quoter_source="https://base.drpc.org",
        test_amounts={WETH: (10**15,), USDC: (2 * 10**6,)},
    )
    assert report["schema"] == probe.PROBE_SCHEMA
    assert report["execution_eligible"] is False
    assert report["edge_claim"] == "not_supported"
    assert report["fee_reads"]["aerodrome_cl_fee_calls_issued"] == 1
    assert report["fee_reads"]["aerodrome_cl_two_source_fee_confirmed"] == 1
    assert report["classes"]["aerodrome_cl"]["observations"] == 2
    assert report["classes"]["aerodrome_cl"]["exact"] == 2
    assert report["classes"]["aerodrome_cl"]["ticks_crossed_exact"] == 2
    assert report["classes"]["aerodrome_cl"]["error_bound_pips"] is None
    assert report["classes"]["uniswap_v3"]["exact"] == 2


def test_run_probe_refuses_block_or_fee_disagreement(monkeypatch: pytest.MonkeyPatch) -> None:
    specs, nodes, cov = _fake_specs_and_nodes()
    monkeypatch.setattr(shadow, "discover", lambda lane, chain, bh: specs)
    monkeypatch.setattr(
        shadow, "read_state_with_coverage", lambda lane, chain, sp, bh, h: (nodes, "0x", [], cov)
    )

    with pytest.raises(ValueError, match="block identity"):
        probe.run_probe(
            main_lane=_FakeLane(block_hash=BLOCK_HASH),
            quoter_lane=_FakeLane(block_hash="0x" + "99" * 32),
            main_source="main",
            quoter_source="quoter",
        )

    with pytest.raises(ValueError, match="two-source fee"):
        probe.run_probe(
            main_lane=_FakeLane(cl_fee=80),
            quoter_lane=_FakeLane(cl_fee=500),
            main_source="main",
            quoter_source="quoter",
        )


def test_run_probe_records_fastpath_call_error_as_model_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    specs, nodes, cov = _fake_specs_and_nodes()
    monkeypatch.setattr(shadow, "discover", lambda lane, chain, bh: specs)
    monkeypatch.setattr(
        shadow, "read_state_with_coverage", lambda lane, chain, sp, bh, h: (nodes, "0x", [], cov)
    )

    def _boom(_node: PoolNode, _token_in: str, _amt: int) -> object:
        raise FastpathCallError("pool math error: insufficient pool liquidity")

    monkeypatch.setattr(probe, "quote_pool", _boom)
    report = probe.run_probe(
        main_lane=_FakeLane(cl_fee=80),
        quoter_lane=_FakeLane(cl_fee=80),
        main_source="main",
        quoter_source="quoter",
        test_amounts={WETH: (10**15,)},
    )
    assert report["classes"]["aerodrome_cl"]["model_failed"] == 1
    assert report["classes"]["aerodrome_cl"]["observations"] == 0
    assert report["rows"][0]["outcome"] == "model_failed"


def test_replay_wire_lane_enforces_exact_sequence(tmp_path: Path) -> None:
    wire = tmp_path / "wire-main.jsonl.gz"
    frame = {
        "n": 1,
        "status": 200,
        "request": json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []}),
        "response": json.dumps({"jsonrpc": "2.0", "id": 1, "result": "0x2105"}),
    }
    with gzip.open(wire, "wt") as handle:
        handle.write(json.dumps(frame) + "\n")
    lane = probe.ReplayWireLane(wire)
    assert lane.call("eth_chainId", []) == "0x2105"
    assert lane.consumed_all is True
    with pytest.raises(ValueError, match="exhausted"):
        lane.call("eth_chainId", [])


def test_committed_base_cl_exactness_fixture_is_self_consistent_and_clean() -> None:
    raw = FIXTURE.read_bytes()
    doc = json.loads(raw)
    assert doc["schema"] == probe.PROBE_SCHEMA
    assert doc["execution_eligible"] is False
    assert doc["edge_claim"] == "not_supported"
    assert doc["usd"] == 0
    assert doc["block"]["two_source_confirmed"] is True
    assert doc["fee_reads"]["aerodrome_cl_two_source_fee_confirmed"] == 12
    assert doc["classes"]["aerodrome_cl"]["observations"] == 35
    assert doc["classes"]["aerodrome_cl"]["exact"] == 35
    assert doc["classes"]["aerodrome_cl"]["max_abs_delta_pips"] == 0
    assert all(entry["error_bound_pips"] is None for entry in doc["classes"].values())
    declared = doc["report_sha256"]
    body = {k: v for k, v in doc.items() if k != "report_sha256"}
    assert declared == sha256_hex(canonical_json(body))
    text = raw.decode("utf-8").lower()
    for secret in ("api_key", "bearer ", "authorization", "private_key", "mnemonic"):
        assert secret not in text
