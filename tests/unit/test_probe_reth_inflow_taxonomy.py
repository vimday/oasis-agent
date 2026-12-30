"""Unit tests for the bounded read-only Ethereum Mainnet rETH inflow taxonomy probe."""

import ast
import copy
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import decode, encode
from eth_hash.auto import keccak

from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts import probe_reth_inflow_taxonomy as probe

MINIPOOL_MANAGER_ADDR = "0xe54b8c6437f78979d4b587966f0c11b08e333c9e"
DEPOSIT_POOL_ADDR = "0xdd3f50f8a6cafbe9b31a427582963f465e745af8"
SMOOTHING_POOL_ADDR = "0xd4e96ef8eee8678dbff4d535e033ed1a4f7605b7"
MEGAPOOL_MANAGER_ADDR = "0x7777777777777777777777777777777777777777"

HEAD_BLOCK = 26_744_012
TO_BLOCK = 26_744_000
ETH = 10**18


def _assert_no_floats(value: object, path: str = "$") -> None:
    assert not isinstance(value, float), f"float found at {path}"
    if isinstance(value, Mapping):
        for k, v in value.items():
            assert not isinstance(k, float), f"float key at {path}"
            _assert_no_floats(v, f"{path}.{k}")
    elif isinstance(value, list | tuple):
        for idx, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{idx}]")


def _addr(n: int) -> str:
    return f"0x{n:040x}"


def _addr_word32_hex(address: str) -> str:
    return "0x" + "0" * 24 + address.lower().removeprefix("0x")


def _addr_word32_bytes(address: str) -> bytes:
    return (b"\x00" * 12) + bytes.fromhex(address.lower().removeprefix("0x"))


def _word_uint256_bytes(val: int) -> bytes:
    return val.to_bytes(32, "big")


def _word_bool_bytes(val: bool) -> bytes:
    return (b"\x00" * 31) + (b"\x01" if val else b"\x00")


def _block_hash(block_number: int) -> str:
    return "0x" + sha256_hex(f"inflow-tax-block-{block_number}".encode())


def _tx_hash(label: str) -> str:
    return "0x" + sha256_hex(f"inflow-tax-tx-{label}".encode())


def _make_ether_deposited_log(
    *,
    block_number: int,
    tx_index: int,
    log_index: int,
    from_addr: str,
    amount_eth_wei: int,
    event_time: int = 1_795_200_000,
    block_hash: str | None = None,
    tx_hash: str | None = None,
    removed: bool = False,
) -> dict[str, Any]:
    return {
        "address": probe.RETH_TOKEN_ADDRESS,
        "topics": [probe.ETHER_DEPOSITED_TOPIC0, _addr_word32_hex(from_addr)],
        "data": "0x" + f"{amount_eth_wei:064x}{event_time:064x}",
        "blockNumber": hex(block_number),
        "blockHash": block_hash or _block_hash(block_number),
        "transactionHash": tx_hash or _tx_hash(f"dep-{block_number}-{tx_index}-{log_index}"),
        "transactionIndex": hex(tx_index),
        "logIndex": hex(log_index),
        "removed": removed,
    }


def _make_tokens_burned_log(
    *,
    block_number: int,
    tx_index: int,
    log_index: int,
    burner: str,
    reth_wei: int,
    eth_wei: int,
    event_time: int = 1_795_200_000,
    block_hash: str | None = None,
    tx_hash: str | None = None,
    removed: bool = False,
) -> dict[str, Any]:
    return {
        "address": probe.RETH_TOKEN_ADDRESS,
        "topics": [probe.TOKENS_BURNED_TOPIC0, _addr_word32_hex(burner)],
        "data": "0x" + f"{reth_wei:064x}{eth_wei:064x}{event_time:064x}",
        "blockNumber": hex(block_number),
        "blockHash": block_hash or _block_hash(block_number),
        "transactionHash": tx_hash or _tx_hash(f"burn-{block_number}-{tx_index}-{log_index}"),
        "transactionIndex": hex(tx_index),
        "logIndex": hex(log_index),
        "removed": removed,
    }


class _MockMainnetRpc:
    """Deterministic in-memory Mainnet JSON-RPC responder with Multicall3 decoding."""

    def __init__(
        self,
        *,
        chain_id: int = 1,
        head_block: int = HEAD_BLOCK,
        registry: Mapping[str, str] | None = None,
        deposit_logs: list[dict[str, Any]] | None = None,
        burn_logs: list[dict[str, Any]] | None = None,
        minipools: set[str] | None = None,
        megapools: set[str] | None = None,
        node_distributors: set[str] | None = None,
        custom_probes: Mapping[
            str, tuple[tuple[bool, bytes], tuple[bool, bytes], tuple[bool, bytes]]
        ]
        | None = None,
        fail_on_call: int | None = None,
        fail_status: int = 429,
        raw_override_on_call: tuple[int, bytes] | None = None,
    ) -> None:
        self.chain_id = chain_id
        self.head_block = head_block
        self.registry: dict[str, str] = (
            dict(registry)
            if registry is not None
            else {
                probe.MINIPOOL_MANAGER_STORAGE_KEY: MINIPOOL_MANAGER_ADDR,
                probe.DEPOSIT_POOL_STORAGE_KEY: DEPOSIT_POOL_ADDR,
                probe.SMOOTHING_POOL_STORAGE_KEY: SMOOTHING_POOL_ADDR,
                probe.MEGAPOOL_MANAGER_STORAGE_KEY: MEGAPOOL_MANAGER_ADDR,
            }
        )
        self.deposit_logs = list(deposit_logs or [])
        self.burn_logs = list(burn_logs or [])
        self.minipools = {a.lower() for a in (minipools or set())}
        self.megapools = {a.lower() for a in (megapools or set())}
        self.node_distributors = {a.lower() for a in (node_distributors or set())}
        self.custom_probes = {k.lower(): v for k, v in (custom_probes or {}).items()}
        self.fail_on_call = fail_on_call
        self.fail_status = fail_status
        self.raw_override_on_call = raw_override_on_call
        self.calls: list[dict[str, Any]] = []
        self.multicall_classify_targets: list[str] = []

    def _encode_aggregate3_return(self, items: list[tuple[bool, bytes]]) -> str:
        return "0x" + encode(["(bool,bytes)[]"], [items]).hex()

    def _handle_multicall3(self, data_hex: str) -> str:
        assert data_hex.startswith(probe.SEL_AGGREGATE3)
        raw = bytes.fromhex(data_hex[len(probe.SEL_AGGREGATE3) :])
        (subcalls,) = decode(["(address,bool,bytes)[]"], raw, strict=True)
        out: list[tuple[bool, bytes]] = []
        mm_addr = self.registry[probe.MINIPOOL_MANAGER_STORAGE_KEY]

        for target_raw, _allow_failure, subdata in subcalls:
            target = target_raw.lower()
            sel = "0x" + subdata[:4].hex()
            if target == probe.ROCKET_STORAGE_ADDRESS and sel == probe.SEL_GET_ADDRESS:
                storage_key = "0x" + subdata[4:36].hex()
                resolved = self.registry.get(storage_key, probe.ZERO_ADDRESS)
                out.append((True, _addr_word32_bytes(resolved)))
            elif target == mm_addr and sel == probe.SEL_GET_MINIPOOL_EXISTS:
                cand = "0x" + subdata[16:36].hex()
                self.multicall_classify_targets.append(cand)
                if cand in self.custom_probes:
                    out.append(self.custom_probes[cand][0])
                else:
                    out.append((True, _word_bool_bytes(cand in self.minipools)))
            elif sel == probe.SEL_GET_ACTIVE_VALIDATOR_COUNT:
                if target in self.custom_probes:
                    out.append(self.custom_probes[target][1])
                elif target in self.megapools:
                    out.append((True, _word_uint256_bytes(3)))
                else:
                    out.append((False, b""))
            elif sel == probe.SEL_GET_NODE_SHARE:
                if target in self.custom_probes:
                    out.append(self.custom_probes[target][2])
                elif target in self.node_distributors:
                    out.append((True, _word_uint256_bytes(10**17)))
                else:
                    out.append((False, b""))
            else:
                out.append((False, b""))
        return self._encode_aggregate3_return(out)

    def __call__(self, url: str, body: bytes) -> tuple[int, bytes]:
        req = json.loads(body.decode("utf-8"))
        self.calls.append(req)
        idx = len(self.calls)
        if self.fail_on_call is not None and idx == self.fail_on_call:
            return self.fail_status, b'{"error":"rate limited"}'
        if self.raw_override_on_call is not None and idx == self.raw_override_on_call[0]:
            return 200, self.raw_override_on_call[1]

        call_id = req["id"]
        method = req["method"]
        params = req["params"]

        if method == "eth_chainId":
            result: object = hex(self.chain_id)
        elif method == "eth_getBlockByNumber":
            tag = params[0]
            blk_num = self.head_block if tag == "latest" else int(tag, 16)
            result = {
                "number": hex(blk_num),
                "hash": _block_hash(blk_num),
                "timestamp": hex(1_795_200_000 + (blk_num - TO_BLOCK) * 12),
            }
        elif method == "eth_call":
            call_obj = params[0]
            assert call_obj["to"].lower() == probe.MULTICALL3_ADDRESS
            result = self._handle_multicall3(call_obj["data"])
        elif method == "eth_getLogs":
            flt = params[0]
            lo = int(flt["fromBlock"], 16)
            hi = int(flt["toBlock"], 16)
            topic0 = flt["topics"][0]
            pool = self.deposit_logs if topic0 == probe.ETHER_DEPOSITED_TOPIC0 else self.burn_logs
            result = [log for log in pool if lo <= int(log["blockNumber"], 16) <= hi]
        else:
            raise AssertionError(f"unexpected method: {method}")

        return 200, canonical_json({"jsonrpc": "2.0", "id": call_id, "result": result})


def test_selectors_topics_and_ast_zero_assert_zero_float() -> None:
    """Verified live Mainnet selectors/topics match keccak256 and source has zero assert/float."""
    assert probe.SEL_AGGREGATE3 == "0x82ad56cb"
    assert probe.SEL_GET_MINIPOOL_EXISTS == "0x606bb62e"
    assert probe.SEL_GET_ACTIVE_VALIDATOR_COUNT == "0x37deea70"
    assert probe.SEL_GET_NODE_SHARE == "0x372d054b"
    expected_dep_topic = "0x" + keccak(b"EtherDeposited(address,uint256,uint256)").hex()
    expected_burn_topic = "0x" + keccak(b"TokensBurned(address,uint256,uint256,uint256)").hex()
    assert expected_dep_topic == probe.ETHER_DEPOSITED_TOPIC0
    assert expected_burn_topic == probe.TOKENS_BURNED_TOPIC0
    assert probe.SOURCE_CLASSES == (
        "megapool",
        "node_distributor",
        "minipool_rewards_sweep",
        "minipool_full_exit",
        "deposit_pool",
        "smoothing_pool",
        "other",
    )

    src_path = Path(probe.__file__).resolve()
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    assert not any(isinstance(node, ast.Assert) for node in ast.walk(tree))
    assert not any(
        isinstance(node, ast.Constant) and isinstance(node.value, float) for node in ast.walk(tree)
    )


def test_full_seven_class_inflow_taxonomy_multicall_chunking_and_markdown(tmp_path: Path) -> None:
    """Full happy-path probe across all 7 classes, EOA fallback, dual minipool & burn match."""
    mp_megapool_1 = _addr(0x101)
    mp_megapool_2 = _addr(0x102)
    node_dist_1 = _addr(0x201)
    minipool_sweep_only = _addr(0x301)
    minipool_dual = _addr(0x302)  # has BOTH < 8 ETH and >= 8 ETH events!
    eoa_other = _addr(0x401)  # returns (True, b"") for both probes -> "other"
    ambig_other = _addr(0x402)  # returns (True, 32B) for BOTH probes -> "other"
    revert_other = _addr(0x403)  # returns (False, b"") for both -> "other"
    short_other = _addr(0x404)  # returns (True, b"\x01\x02") non-32B -> "other"

    tx_megapool_burn = _tx_hash("mega-bundled")
    tx_nodedist_burn = _tx_hash("nd-bundled")
    tx_same_block_other_tx = _tx_hash("same-block-separate-burn")
    tx_minipool_exit_burn = _tx_hash("mp-exit-bundled")

    # Window: [26_742_001 .. 26_744_000] (lookback_blocks=2000, chunk_blocks=1000 -> 2 chunks)
    dep_logs = [
        # Chunk 1 (26_742_001 .. 26_743_000)
        _make_ether_deposited_log(
            block_number=26_742_100,
            tx_index=1,
            log_index=0,
            from_addr=mp_megapool_1,
            amount_eth_wei=3 * ETH // 10,  # 0.3 ETH, same-tx burn
            tx_hash=tx_megapool_burn,
        ),
        _make_ether_deposited_log(
            block_number=26_742_100,
            tx_index=5,
            log_index=2,
            from_addr=mp_megapool_1,
            amount_eth_wei=2 * ETH // 10,  # 0.2 ETH, same-block burn (different tx!)
        ),
        _make_ether_deposited_log(
            block_number=26_742_200,
            tx_index=2,
            log_index=0,
            from_addr=mp_megapool_2,
            amount_eth_wei=4 * ETH // 10,  # 0.4 ETH, no burn
        ),
        _make_ether_deposited_log(
            block_number=26_742_300,
            tx_index=0,
            log_index=0,
            from_addr=node_dist_1,
            amount_eth_wei=5 * ETH // 10,  # 0.5 ETH, same-tx burn
            tx_hash=tx_nodedist_burn,
        ),
        _make_ether_deposited_log(
            block_number=26_742_400,
            tx_index=1,
            log_index=0,
            from_addr=minipool_sweep_only,
            amount_eth_wei=8 * ETH - 1,  # exact < 8 ETH boundary -> minipool_rewards_sweep!
        ),
        # Chunk 2 (26_743_001 .. 26_744_000)
        _make_ether_deposited_log(
            block_number=26_743_100,
            tx_index=0,
            log_index=0,
            from_addr=minipool_dual,
            amount_eth_wei=1 * ETH // 10,  # 0.1 ETH -> minipool_rewards_sweep
        ),
        _make_ether_deposited_log(
            block_number=26_743_200,
            tx_index=0,
            log_index=0,
            from_addr=minipool_dual,
            amount_eth_wei=8 * ETH,  # exact == 8 ETH -> minipool_full_exit!
            tx_hash=tx_minipool_exit_burn,
        ),
        _make_ether_deposited_log(
            block_number=26_743_300,
            tx_index=0,
            log_index=0,
            from_addr=DEPOSIT_POOL_ADDR,
            amount_eth_wei=2 * ETH,  # 2.0 ETH -> deposit_pool (NOT sent to Multicall3!)
        ),
        _make_ether_deposited_log(
            block_number=26_743_400,
            tx_index=0,
            log_index=0,
            from_addr=SMOOTHING_POOL_ADDR,
            amount_eth_wei=15 * ETH // 10,  # 1.5 ETH -> smoothing_pool (NOT sent to Multicall3!)
        ),
        _make_ether_deposited_log(
            block_number=26_743_500,
            tx_index=0,
            log_index=0,
            from_addr=eoa_other,
            amount_eth_wei=1 * ETH // 100,  # 0.01 ETH -> other (EOA)
        ),
        _make_ether_deposited_log(
            block_number=26_743_600,
            tx_index=0,
            log_index=0,
            from_addr=ambig_other,
            amount_eth_wei=2 * ETH // 100,  # 0.02 ETH -> other (both succeeded)
        ),
        _make_ether_deposited_log(
            block_number=26_743_700,
            tx_index=0,
            log_index=0,
            from_addr=revert_other,
            amount_eth_wei=3 * ETH // 100,  # 0.03 ETH -> other (both reverted)
        ),
        _make_ether_deposited_log(
            block_number=26_743_800,
            tx_index=0,
            log_index=0,
            from_addr=short_other,
            amount_eth_wei=4 * ETH // 100,  # 0.04 ETH -> other (non-32B)
        ),
    ]
    burn_logs = [
        _make_tokens_burned_log(
            block_number=26_742_100,
            tx_index=1,
            log_index=5,
            burner=_addr(0x999),
            reth_wei=25 * ETH // 100,
            eth_wei=29 * ETH // 100,
            tx_hash=tx_megapool_burn,
        ),
        _make_tokens_burned_log(
            block_number=26_742_300,
            tx_index=0,
            log_index=4,
            burner=_addr(0x999),
            reth_wei=40 * ETH // 100,
            eth_wei=48 * ETH // 100,
            tx_hash=tx_nodedist_burn,
        ),
        _make_tokens_burned_log(
            block_number=26_743_200,
            tx_index=0,
            log_index=7,
            burner=_addr(0x999),
            reth_wei=7 * ETH,
            eth_wei=8 * ETH,
            tx_hash=tx_minipool_exit_burn,
        ),
        _make_tokens_burned_log(
            block_number=26_743_300,
            tx_index=9,
            log_index=1,
            burner=_addr(0x998),
            reth_wei=1 * ETH,
            eth_wei=11 * ETH // 10,
            tx_hash=tx_same_block_other_tx,  # same block as deposit_pool event, different tx!
        ),
    ]

    mock = _MockMainnetRpc(
        deposit_logs=dep_logs,
        burn_logs=burn_logs,
        minipools={minipool_sweep_only, minipool_dual},
        megapools={mp_megapool_1, mp_megapool_2},
        node_distributors={node_dist_1},
        custom_probes={
            eoa_other: ((True, _word_bool_bytes(False)), (True, b""), (True, b"")),
            ambig_other: (
                (True, _word_bool_bytes(False)),
                (True, _word_uint256_bytes(1)),
                (True, _word_uint256_bytes(1)),
            ),
            revert_other: ((True, _word_bool_bytes(False)), (False, b""), (False, b"")),
            short_other: (
                (True, _word_bool_bytes(False)),
                (True, b"\x01\x02"),
                (False, b""),
            ),
        },
    )

    ledger = tmp_path / "ledger.sqlite3"
    # batch_size=5 splits 9 unknown senders * 3 probes = 27 subcalls across 6 Multicall3 chunks.
    report = probe.run_inflow_taxonomy_probe(
        ledger_db=ledger,
        rpc_url="https://ethereum-rpc.publicnode.com/secret-token-should-redact",
        lookback_blocks=2_000,
        chunk_blocks=1_000,
        confirmations=12,
        batch_size=5,
        max_requests=80,
        min_interval_ms=0,
        http_post=mock,
        clock=lambda: 1_795_200_000_000,
        sleep_ms=lambda _: None,
    )

    assert probe.verify_inflow_taxonomy_probe_report(report)
    _assert_no_floats(report)

    # deposit_pool and smoothing_pool must NEVER be probed via unknown-sender Multicall3!
    assert DEPOSIT_POOL_ADDR not in mock.multicall_classify_targets
    assert SMOOTHING_POOL_ADDR not in mock.multicall_classify_targets
    assert len(mock.multicall_classify_targets) == 9

    prov = report["provenance"]
    assert prov["chain_id"] == 1
    assert prov["rpc_url_redacted"] == "https://ethereum-rpc.publicnode.com/<redacted>"
    assert prov["minipool_manager_address"] == MINIPOOL_MANAGER_ADDR
    assert prov["deposit_pool_address"] == DEPOSIT_POOL_ADDR
    assert prov["smoothing_pool_address"] == SMOOTHING_POOL_ADDR
    assert prov["megapool_manager_address"] == MEGAPOOL_MANAGER_ADDR
    assert prov["from_block"] == 26_742_001
    assert prov["to_block"] == TO_BLOCK
    assert prov["block_span"] == 2_000
    # 1 chainId + 2 blocks + 1 resolve + 4 logs + ceil(27/5)=6 classify Multicall3 = 14
    assert prov["requests_used"] == 14
    assert prov["rpc_cost_usd_micros"] == 0
    assert prov["evidence_count"] == 14

    s = report["summary"]
    assert s["total_ether_deposited_events"] == 13
    # 9 unknown + deposit_pool + smoothing_pool = 11 unique senders (minipool_dual counted once!)
    assert s["total_unique_senders"] == 11
    assert s["total_tokens_burned_events"] == 4
    assert s["same_tx_burn_bundled_events"] == 3
    assert (
        s["same_block_burn_events"] == 5
    )  # 3 same-tx + megapool_1 blk 26742100 + deposit_pool blk 26743300
    assert s["distribute_noarg_events"] == 4  # 3 megapool + 1 node_distributor
    assert s["distribute_noarg_event_share_bps"] == (4 * 10_000) // 13
    assert s["distribute_noarg_eth_wei"] == str(14 * ETH // 10)  # 0.9 + 0.5 = 1.4 ETH
    assert s["dominant_event_source"] == "other"  # 4 events vs 3 megapool
    assert s["dominant_eth_source"] == "minipool_rewards_sweep"  # 8.1 ETH - 1 wei vs 8.0 ETH exit!

    by_cls = report["by_source_class"]
    assert by_cls["megapool"]["events_count"] == 3
    assert by_cls["megapool"]["unique_senders"] == 2
    assert by_cls["megapool"]["same_tx_burn_bundled_count"] == 1
    assert by_cls["megapool"]["same_block_burn_count"] == 2
    assert by_cls["node_distributor"]["events_count"] == 1
    assert by_cls["minipool_rewards_sweep"]["events_count"] == 2
    assert by_cls["minipool_rewards_sweep"]["unique_senders"] == 2
    assert by_cls["minipool_full_exit"]["events_count"] == 1
    assert by_cls["minipool_full_exit"]["unique_senders"] == 1
    assert by_cls["deposit_pool"]["events_count"] == 1
    assert by_cls["deposit_pool"]["same_tx_burn_bundled_count"] == 0
    assert by_cls["deposit_pool"]["same_block_burn_count"] == 1
    assert by_cls["smoothing_pool"]["events_count"] == 1
    assert by_cls["other"]["events_count"] == 4
    assert by_cls["other"]["unique_senders"] == 4

    # Dual-event minipool_dual has 0.1 + 8.0 = 8.1 ETH -> #1 in top_senders as minipool_full_exit.
    top = report["top_senders"]
    assert len(top) == 11
    assert top[0]["address"] == minipool_dual
    assert top[0]["source_class"] == "minipool_full_exit"
    assert top[0]["events_count"] == 2
    assert top[0]["total_eth_wei"] == str(81 * ETH // 10)
    assert top[0]["same_tx_burn_bundled_count"] == 1
    assert top[1]["address"] == minipool_sweep_only
    assert top[1]["source_class"] == "minipool_rewards_sweep"

    # Markdown renders cleanly with zero floats
    md = probe.render_inflow_taxonomy_probe_markdown(report)
    assert "oasis.reth-inflow-taxonomy-probe.v1" in md
    assert "Saturn-1 `distribute()`" in md
    assert "`megapool`" in md
    assert "`node_distributor`" in md


def test_empty_window_and_top_20_truncation(tmp_path: Path) -> None:
    """Empty window makes 0 classification calls; >20 senders truncates top_senders cleanly."""
    mock_empty = _MockMainnetRpc(deposit_logs=[], burn_logs=[])
    report_empty = probe.run_inflow_taxonomy_probe(
        ledger_db=tmp_path / "empty.sqlite3",
        lookback_blocks=500,
        chunk_blocks=500,
        confirmations=0,
        max_requests=20,
        min_interval_ms=0,
        http_post=mock_empty,
        clock=lambda: 1_795_200_000_000,
        sleep_ms=lambda _: None,
    )
    assert probe.verify_inflow_taxonomy_probe_report(report_empty)
    assert report_empty["provenance"]["requests_used"] == 5  # chainId + latest + resolve + 2 logs
    assert report_empty["summary"]["total_ether_deposited_events"] == 0
    assert report_empty["summary"]["dominant_event_source"] is None
    assert report_empty["summary"]["dominant_eth_source"] is None
    assert report_empty["top_senders"] == []
    assert "N/A" in probe.render_inflow_taxonomy_probe_markdown(report_empty)

    # 25 unique megapool senders with tie-breaking on equal ETH & events -> exact 20 in top_senders.
    senders = [_addr(0x1000 + i) for i in range(25)]
    dep_logs = [
        _make_ether_deposited_log(
            block_number=TO_BLOCK - i,
            tx_index=0,
            log_index=0,
            from_addr=addr,
            amount_eth_wei=(10 + (i // 5)) * ETH // 100,
        )
        for i, addr in enumerate(senders)
    ]
    mock_25 = _MockMainnetRpc(deposit_logs=dep_logs, megapools=set(senders))
    report_25 = probe.run_inflow_taxonomy_probe(
        ledger_db=tmp_path / "top25.sqlite3",
        lookback_blocks=100,
        chunk_blocks=100,
        confirmations=12,
        batch_size=128,
        max_requests=20,
        min_interval_ms=0,
        http_post=mock_25,
        clock=lambda: 1_795_200_000_000,
        sleep_ms=lambda _: None,
    )
    assert probe.verify_inflow_taxonomy_probe_report(report_25)
    assert report_25["summary"]["total_unique_senders"] == 25
    assert len(report_25["top_senders"]) == 20
    # 75 subcalls <= batch_size 128 -> 1 single Multicall3 classification call!
    assert report_25["provenance"]["requests_used"] == 7


def test_budget_preflight_classification_quota_and_zero_retry_429(tmp_path: Path) -> None:
    """Budget preflight refuses before I/O, before Multicall3 chunks, and stops on first 429."""
    # 1. Preflight refusal before ANY I/O when max_requests < base_needed.
    mock = _MockMainnetRpc()
    with pytest.raises(probe.ProbeFault) as exc_info:
        probe.run_inflow_taxonomy_probe(
            ledger_db=tmp_path / "preflight.sqlite3",
            lookback_blocks=10_000,
            chunk_blocks=1_000,  # 10 chunks -> 1 + 2 + 1 + 20 = 24 base requests
            confirmations=12,
            max_requests=20,
            min_interval_ms=0,
            http_post=mock,
        )
    assert exc_info.value.stage == "preflight"
    assert exc_info.value.error_type == "BudgetRefused"
    assert mock.calls == []

    # 2. Classification Multicall3 quota check BEFORE sending any classification chunks.
    senders = [_addr(0x5000 + i) for i in range(6)]  # 18 subcalls, batch_size=3 -> 6 chunks needed
    dep_logs = [
        _make_ether_deposited_log(
            block_number=TO_BLOCK - i,
            tx_index=0,
            log_index=0,
            from_addr=s,
            amount_eth_wei=10**17,
        )
        for i, s in enumerate(senders)
    ]
    mock_classify_cap = _MockMainnetRpc(deposit_logs=dep_logs, megapools=set(senders))
    ledger_cap = tmp_path / "classify_cap.sqlite3"
    # Base calls = 1 + 2 + 1 + 2 = 6; max_requests = 10 leaves only 4 < 6 chunks needed!
    with pytest.raises(probe.ProbeFault) as exc_cap:
        probe.run_inflow_taxonomy_probe(
            ledger_db=ledger_cap,
            lookback_blocks=100,
            chunk_blocks=100,
            confirmations=12,
            batch_size=3,
            max_requests=10,
            min_interval_ms=0,
            http_post=mock_classify_cap,
            clock=lambda: 1_795_200_000_000,
            sleep_ms=lambda _: None,
        )
    assert exc_cap.value.stage == "classify_senders"
    assert exc_cap.value.error_type == "BudgetRefused"
    assert len(mock_classify_cap.calls) == 6
    assert mock_classify_cap.multicall_classify_targets == []

    # 3. Single-shot stop on HTTP 429 (ZERO retries) & ledger preserves spent count.
    mock_429 = _MockMainnetRpc(fail_on_call=2, fail_status=429)
    ledger_429 = tmp_path / "ledger_429.sqlite3"
    with pytest.raises(probe.ProbeFault) as exc_429:
        probe.run_inflow_taxonomy_probe(
            ledger_db=ledger_429,
            lookback_blocks=100,
            chunk_blocks=100,
            max_requests=20,
            min_interval_ms=0,
            http_post=mock_429,
            clock=lambda: 1_795_200_000_000,
            sleep_ms=lambda _: None,
        )
    assert exc_429.value.error_type == "RateLimited"
    assert len(mock_429.calls) == 2
    policy = BudgetPolicy(probe.SOURCE_ALIAS, 20, 0)
    with RpcBudget(ledger_429, (policy,), read_only=True) as budget:
        assert budget.counts()[probe.SOURCE_ALIAS] == 2


@pytest.mark.parametrize(
    "fault_case",
    [
        "chain_id_mismatch",
        "unconfirmed_to_block",
        "removed_log",
        "out_of_range_log",
        "reorg_block_hash_conflict",
        "minipool_exists_reverted",
        "zero_registry_address",
        "equal_dp_sp_address",
        "float_json_response",
        "duplicate_json_key",
    ],
)
def test_fail_closed_rpc_and_log_faults(tmp_path: Path, fault_case: str) -> None:
    kwargs: dict[str, Any] = {}
    probe_kwargs: dict[str, Any] = {}

    if fault_case == "chain_id_mismatch":
        kwargs["chain_id"] = 8453
    elif fault_case == "unconfirmed_to_block":
        probe_kwargs["to_block"] = HEAD_BLOCK - 5  # exceeds HEAD_BLOCK - 12
    elif fault_case == "removed_log":
        kwargs["deposit_logs"] = [
            _make_ether_deposited_log(
                block_number=TO_BLOCK,
                tx_index=0,
                log_index=0,
                from_addr=_addr(0x6001),
                amount_eth_wei=10**17,
                removed=True,
            )
        ]
    elif fault_case == "out_of_range_log":
        # Force mock to return an out-of-range log on eth_getLogs
        class _BadRangeMock(_MockMainnetRpc):
            def __call__(self, url: str, body: bytes) -> tuple[int, bytes]:
                req = json.loads(body.decode("utf-8"))
                if req["method"] == "eth_getLogs":
                    self.calls.append(req)
                    bad_log = _make_ether_deposited_log(
                        block_number=TO_BLOCK + 5,
                        tx_index=0,
                        log_index=0,
                        from_addr=_addr(0x6001),
                        amount_eth_wei=10**17,
                    )
                    return 200, canonical_json(
                        {"jsonrpc": "2.0", "id": req["id"], "result": [bad_log]}
                    )
                return super().__call__(url, body)

        mock: _MockMainnetRpc = _BadRangeMock()
        with pytest.raises(probe.ProbeFault):
            probe.run_inflow_taxonomy_probe(
                ledger_db=tmp_path / f"{fault_case}.sqlite3",
                lookback_blocks=100,
                chunk_blocks=100,
                max_requests=20,
                min_interval_ms=0,
                http_post=mock,
                clock=lambda: 1_795_200_000_000,
                sleep_ms=lambda _: None,
            )
        return
    elif fault_case == "reorg_block_hash_conflict":
        kwargs["deposit_logs"] = [
            _make_ether_deposited_log(
                block_number=TO_BLOCK,
                tx_index=0,
                log_index=0,
                from_addr=DEPOSIT_POOL_ADDR,
                amount_eth_wei=10**17,
                block_hash="0x" + "ab" * 32,  # conflicts with pinned to_block_hash!
            )
        ]
    elif fault_case == "minipool_exists_reverted":
        bad_sender = _addr(0x6002)
        kwargs["deposit_logs"] = [
            _make_ether_deposited_log(
                block_number=TO_BLOCK,
                tx_index=0,
                log_index=0,
                from_addr=bad_sender,
                amount_eth_wei=10**17,
            )
        ]
        kwargs["custom_probes"] = {bad_sender: ((False, b""), (False, b""), (False, b""))}
    elif fault_case == "zero_registry_address":
        kwargs["registry"] = {
            probe.MINIPOOL_MANAGER_STORAGE_KEY: MINIPOOL_MANAGER_ADDR,
            probe.DEPOSIT_POOL_STORAGE_KEY: DEPOSIT_POOL_ADDR,
            probe.SMOOTHING_POOL_STORAGE_KEY: SMOOTHING_POOL_ADDR,
            probe.MEGAPOOL_MANAGER_STORAGE_KEY: probe.ZERO_ADDRESS,
        }
    elif fault_case == "equal_dp_sp_address":
        kwargs["registry"] = {
            probe.MINIPOOL_MANAGER_STORAGE_KEY: MINIPOOL_MANAGER_ADDR,
            probe.DEPOSIT_POOL_STORAGE_KEY: DEPOSIT_POOL_ADDR,
            probe.SMOOTHING_POOL_STORAGE_KEY: DEPOSIT_POOL_ADDR,
            probe.MEGAPOOL_MANAGER_STORAGE_KEY: MEGAPOOL_MANAGER_ADDR,
        }
    elif fault_case == "float_json_response":
        kwargs["raw_override_on_call"] = (1, b'{"jsonrpc":"2.0","id":1,"result":1.5}')
    elif fault_case == "duplicate_json_key":
        kwargs["raw_override_on_call"] = (
            1,
            b'{"jsonrpc":"2.0","id":1,"result":"0x1","result":"0x1"}',
        )

    mock = _MockMainnetRpc(**kwargs)
    with pytest.raises(probe.ProbeFault):
        probe.run_inflow_taxonomy_probe(
            ledger_db=tmp_path / f"{fault_case}.sqlite3",
            lookback_blocks=100,
            chunk_blocks=100,
            max_requests=20,
            min_interval_ms=0,
            http_post=mock,
            clock=lambda: 1_795_200_000_000,
            sleep_ms=lambda _: None,
            **probe_kwargs,
        )


def test_cli_exclusive_outputs_and_symlink_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI writes canonical JSON + Markdown atomically and refuses overwrites & symlinks."""
    mock = _MockMainnetRpc(
        deposit_logs=[
            _make_ether_deposited_log(
                block_number=TO_BLOCK,
                tx_index=0,
                log_index=0,
                from_addr=_addr(0x101),
                amount_eth_wei=5 * ETH // 10,
            )
        ],
        megapools={_addr(0x101)},
    )
    ledger = tmp_path / "cli_ledger.sqlite3"
    out_json = tmp_path / "taxonomy.json"
    out_md = tmp_path / "taxonomy.md"

    rc = probe.main(
        [
            "--ledger-db",
            str(ledger),
            "--out",
            str(out_json),
            "--markdown-out",
            str(out_md),
            "--lookback-blocks",
            "100",
            "--chunk-blocks",
            "100",
            "--max-requests",
            "30",
            "--min-interval-ms",
            "0",
        ],
        http_post=mock,
        clock=lambda: 1_795_200_000_000,
        sleep_ms=lambda _: None,
    )
    assert rc == 0
    stdout_doc = json.loads(capsys.readouterr().out)
    assert stdout_doc["schema"] == probe.PROBE_SCHEMA
    assert stdout_doc["execution_eligible"] is False
    assert stdout_doc["counts_toward_direct_5bps_gate"] is False
    assert stdout_doc["dominant_event_source"] == "megapool"

    loaded = json.loads(out_json.read_text(encoding="utf-8"))
    assert probe.verify_inflow_taxonomy_probe_report(loaded)
    assert out_md.read_text(encoding="utf-8").startswith("# Ethereum Mainnet rETH EtherDeposited")

    # Overwrite refusal
    rc_overwrite = probe.main(
        ["--ledger-db", str(ledger), "--out", str(out_json), "--lookback-blocks", "100"],
        http_post=mock,
    )
    assert rc_overwrite == 2

    # Symlink refusal
    sym_out = tmp_path / "symlink_out.json"
    sym_out.symlink_to(tmp_path / "nonexistent.json")
    rc_sym = probe.main(
        ["--ledger-db", str(ledger), "--out", str(sym_out), "--lookback-blocks", "100"],
        http_post=mock,
    )
    assert rc_sym == 2


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_direct_gate",
        "float_value",
        "nonzero_rpc_cost",
        "bad_evidence_digest",
        "equal_dp_sp",
        "bad_noarg_events",
        "bad_noarg_eth",
        "bad_dominant_event",
        "bad_dominant_eth",
        "bad_event_share_bps",
        "bad_eth_share_bps",
        "sweep_ge_8eth",
        "exit_lt_8eth",
        "bad_top_order",
        "dp_addr_class_mismatch",
        "same_tx_exceeds_same_block",
    ],
)
def test_verify_report_rejects_tampering(tmp_path: Path, tamper_case: str) -> None:
    mp1 = _addr(0x101)
    nd1 = _addr(0x201)
    m_sw = _addr(0x301)
    m_ex = _addr(0x302)
    tx_b = _tx_hash("tamper-burn")
    mock = _MockMainnetRpc(
        deposit_logs=[
            _make_ether_deposited_log(
                block_number=TO_BLOCK - 3,
                tx_index=0,
                log_index=0,
                from_addr=mp1,
                amount_eth_wei=3 * ETH // 10,
                tx_hash=tx_b,
            ),
            _make_ether_deposited_log(
                block_number=TO_BLOCK - 2,
                tx_index=0,
                log_index=0,
                from_addr=nd1,
                amount_eth_wei=2 * ETH // 10,
            ),
            _make_ether_deposited_log(
                block_number=TO_BLOCK - 1,
                tx_index=0,
                log_index=0,
                from_addr=m_sw,
                amount_eth_wei=1 * ETH // 10,
            ),
            _make_ether_deposited_log(
                block_number=TO_BLOCK,
                tx_index=0,
                log_index=0,
                from_addr=m_ex,
                amount_eth_wei=8 * ETH,
            ),
            _make_ether_deposited_log(
                block_number=TO_BLOCK,
                tx_index=1,
                log_index=0,
                from_addr=DEPOSIT_POOL_ADDR,
                amount_eth_wei=1 * ETH,
            ),
        ],
        burn_logs=[
            _make_tokens_burned_log(
                block_number=TO_BLOCK - 3,
                tx_index=0,
                log_index=1,
                burner=_addr(0x999),
                reth_wei=2 * ETH // 10,
                eth_wei=25 * ETH // 100,
                tx_hash=tx_b,
            )
        ],
        megapools={mp1},
        node_distributors={nd1},
        minipools={m_sw, m_ex},
    )
    report = probe.run_inflow_taxonomy_probe(
        ledger_db=tmp_path / f"v_{tamper_case}.sqlite3",
        lookback_blocks=100,
        chunk_blocks=100,
        max_requests=20,
        min_interval_ms=0,
        http_post=mock,
        clock=lambda: 1_795_200_000_000,
        sleep_ms=lambda _: None,
    )
    assert probe.verify_inflow_taxonomy_probe_report(report)

    mut = copy.deepcopy(report)
    if tamper_case == "bad_sha256":
        mut["report_sha256"] = "0" * 64
        assert not probe.verify_inflow_taxonomy_probe_report(mut)
        return
    if tamper_case == "float_value":
        mut["provenance"]["requests_used"] = 7.0
        assert not probe.verify_inflow_taxonomy_probe_report(mut)
        return

    if tamper_case == "bad_schema":
        mut["schema"] = "oasis.reth-inflow-taxonomy-probe.v99"
    elif tamper_case == "unlock_execution_eligible":
        mut["execution_eligible"] = True
    elif tamper_case == "unlock_direct_gate":
        mut["counts_toward_direct_5bps_gate"] = True
    elif tamper_case == "nonzero_rpc_cost":
        mut["provenance"]["rpc_cost_usd_micros"] = 1
    elif tamper_case == "bad_evidence_digest":
        mut["provenance"]["evidence_digest_sha256"] = "f" * 64
    elif tamper_case == "equal_dp_sp":
        mut["provenance"]["smoothing_pool_address"] = mut["provenance"]["deposit_pool_address"]
    elif tamper_case == "bad_noarg_events":
        mut["summary"]["distribute_noarg_events"] = 1
    elif tamper_case == "bad_noarg_eth":
        mut["summary"]["distribute_noarg_eth_wei"] = "0"
    elif tamper_case == "bad_dominant_event":
        mut["summary"]["dominant_event_source"] = "other"
    elif tamper_case == "bad_dominant_eth":
        mut["summary"]["dominant_eth_source"] = "megapool"
    elif tamper_case == "bad_event_share_bps":
        mut["by_source_class"]["megapool"]["event_share_bps"] = 9_999
    elif tamper_case == "bad_eth_share_bps":
        mut["by_source_class"]["megapool"]["eth_share_bps"] = 9_999
    elif tamper_case == "sweep_ge_8eth":
        mut["by_source_class"]["minipool_rewards_sweep"]["max_event_eth_wei"] = str(8 * ETH)
    elif tamper_case == "exit_lt_8eth":
        mut["by_source_class"]["minipool_full_exit"]["max_event_eth_wei"] = str(7 * ETH)
    elif tamper_case == "bad_top_order":
        mut["top_senders"][0], mut["top_senders"][1] = mut["top_senders"][1], mut["top_senders"][0]
    elif tamper_case == "dp_addr_class_mismatch":
        for row in mut["top_senders"]:
            if row["source_class"] == "deposit_pool":
                row["source_class"] = "other"
    elif tamper_case == "same_tx_exceeds_same_block":
        mut["summary"]["same_block_burn_events"] = 0

    resealed = probe.seal_probe_report(mut)
    assert not probe.verify_inflow_taxonomy_probe_report(resealed)
