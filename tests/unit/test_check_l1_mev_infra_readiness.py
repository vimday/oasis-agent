"""Offline unit tests for scripts/check_l1_mev_infra_readiness.py."""

import json
import socket
import ssl
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from oasis_agent.models.common import canonical_json, sha256_hex
from scripts import check_l1_mev_infra_readiness as mod


def _assert_no_floats(value: object, path: str = "$") -> None:
    assert not isinstance(value, float), f"found prohibited float at {path}: {value!r}"
    if isinstance(value, dict):
        for key, item in value.items():
            _assert_no_floats(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{idx}]")


def _make_toolchain(
    present_versions: dict[str, str | None],
) -> tuple[mod.ToolchainEntry, ...]:
    entries: list[mod.ToolchainEntry] = []
    for name in mod.TOOLCHAIN_BINARIES:
        if name in present_versions:
            entries.append(
                mod.ToolchainEntry(
                    name=name,
                    present=True,
                    version=present_versions[name],
                    path=f"/usr/local/bin/{name}",
                )
            )
        else:
            entries.append(mod.ToolchainEntry(name=name, present=False, version=None, path=None))
    return tuple(entries)


def _aleph_host_info() -> mod.HostInfo:
    """Aleph-like profile: 12C/24T, 23 GiB RAM, 731 GiB free, WSL2, no EL/CL."""
    return mod.HostInfo(
        hostname="Oasis",
        os_name="Linux",
        arch="x86_64",
        kernel_release="6.18.58.1-microsoft-standard-WSL2",
        proc_version="Linux version 6.18.58.1-microsoft-standard-WSL2 (root@build)",
        logical_cores=24,
        physical_cores=12,
        memory_mib=23_552,
        storage_path="/home/user/oasis-agent",
        storage_total_gib=1_006,
        storage_free_gib=731,
        toolchain=_make_toolchain(
            {
                "rustc": "rustc 1.94.0",
                "cargo": "cargo 1.94.0",
                "forge": "forge Version: 1.1.0",
                "docker": "Docker version 28.0.1",
            }
        ),
    )


def _hetzner_ax41_host_info() -> mod.HostInfo:
    """Hetzner AX41 bare-metal profile: 6C/12T, 64 GiB RAM, 1,800 GiB free, Linux."""
    return mod.HostInfo(
        hostname="eth-l1-fra-01",
        os_name="Linux",
        arch="x86_64",
        kernel_release="6.8.0-51-generic",
        proc_version="Linux version 6.8.0-51-generic (buildd@lcy02-amd64)",
        logical_cores=12,
        physical_cores=6,
        memory_mib=65_536,
        storage_path="/var/lib/reth",
        storage_total_gib=1_900,
        storage_free_gib=1_800,
        toolchain=_make_toolchain(
            {
                "rustc": "rustc 1.94.0",
                "cargo": "cargo 1.94.0",
                "forge": "forge Version: 1.1.0",
                "docker": "Docker version 28.0.1",
                "reth": "reth Version: 2.5.1",
                "lighthouse": "Lighthouse v7.0.0",
            }
        ),
    )


def _colocated_eu_probes() -> tuple[mod.NetworkProbeResult, ...]:
    return (
        mod.NetworkProbeResult(
            host="rpc.titanbuilder.xyz",
            port=443,
            category="pbs_builder",
            ok=True,
            tcp_connect_us=8_200,
            tls_handshake_us=14_100,
            total_handshake_us=22_300,
            tls_version="TLSv1.3",
        ),
        mod.NetworkProbeResult(
            host="rpc.beaverbuild.org",
            port=443,
            category="pbs_builder",
            ok=True,
            tcp_connect_us=9_500,
            tls_handshake_us=15_400,
            total_handshake_us=24_900,
            tls_version="TLSv1.3",
        ),
        mod.NetworkProbeResult(
            host="relay.flashbots.net",
            port=443,
            category="pbs_builder",
            ok=True,
            tcp_connect_us=18_700,
            tls_handshake_us=27_300,
            total_handshake_us=46_000,
            tls_version="TLSv1.3",
        ),
        mod.NetworkProbeResult(
            host="eth.drpc.org",
            port=443,
            category="public_rpc",
            ok=True,
            tcp_connect_us=11_000,
            tls_handshake_us=18_000,
            total_handshake_us=29_000,
            tls_version="TLSv1.3",
        ),
        mod.NetworkProbeResult(
            host="ethereum-rpc.publicnode.com",
            port=443,
            category="public_rpc",
            ok=True,
            tcp_connect_us=13_500,
            tls_handshake_us=21_500,
            total_handshake_us=35_000,
            tls_version="TLSv1.3",
        ),
    )


def test_aleph_profile_triggers_upgrade_and_wsl2_research_only() -> None:
    report = mod.evaluate_infra_readiness(_aleph_host_info(), None)
    _assert_no_floats(report)

    assert report["schema"] == "oasis.l1-mev-infra-readiness.v1"
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False

    body_without_hash = {k: v for k, v in report.items() if k != "report_sha256"}
    assert report["report_sha256"] == sha256_hex(canonical_json(body_without_hash))

    gates = report["gates"]
    assert isinstance(gates, dict)
    assert gates["cpu_cores"]["status"] == "PASS"
    assert gates["memory_mib"]["status"] == "UPGRADE_REQUIRED"
    assert gates["memory_mib"]["deficit_mib"] == 32_768 - 23_552
    assert gates["storage_free_gib"]["status"] == "WARN_BELOW_1TB"
    assert gates["storage_free_gib"]["minimal_floor_status"] == "PASS_MINIMAL"
    assert gates["native_linux_kernel"]["status"] == "WARN_WSL2_RESEARCH_ONLY"
    assert gates["native_linux_kernel"]["is_wsl2"] is True
    assert gates["toolchain"]["status"] == "WARN_MISSING_L1_CLIENTS"
    assert gates["builder_rtt"]["status"] == "SKIPPED_OFFLINE"

    summary = report["summary"]
    assert isinstance(summary, dict)
    assert summary["overall_status"] == "UPGRADE_REQUIRED"
    assert summary["research_shadow_capable"] is True
    assert summary["production_l1_node_ready"] is False


def test_hetzner_ax41_profile_passes_all_six_gates_while_staying_ineligible() -> None:
    report = mod.evaluate_infra_readiness(_hetzner_ax41_host_info(), _colocated_eu_probes())
    _assert_no_floats(report)

    assert report["schema"] == "oasis.l1-mev-infra-readiness.v1"
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False

    gates = report["gates"]
    assert isinstance(gates, dict)
    assert gates["cpu_cores"]["status"] == "PASS"
    assert gates["memory_mib"]["status"] == "PASS"
    assert gates["memory_mib"]["recommended_met"] is True
    assert gates["storage_free_gib"]["status"] == "PASS_RECOMMENDED"
    assert gates["storage_free_gib"]["minimal_floor_status"] == "PASS_MINIMAL"
    assert gates["native_linux_kernel"]["status"] == "PASS"
    assert gates["native_linux_kernel"]["bare_metal_linux"] is True
    assert gates["toolchain"]["status"] == "PASS"
    assert gates["toolchain"]["reth_minimal_2_5_met"] is True
    assert gates["builder_rtt"]["status"] == "PASS_COLOCATED"
    assert gates["builder_rtt"]["builder_tcp_p50_us"] == 9_500
    assert gates["builder_rtt"]["public_rpc_tcp_p50_us"] == 12_250

    summary = report["summary"]
    assert isinstance(summary, dict)
    assert summary["overall_status"] == "PRODUCTION_INFRA_READY"
    assert summary["production_l1_node_ready"] is True
    assert summary["production_ready_gate_count"] == 6


def test_hetzner_ax41_offline_reports_host_ready_network_unprobed() -> None:
    report = mod.evaluate_infra_readiness(_hetzner_ax41_host_info(), None)
    _assert_no_floats(report)
    summary = report["summary"]
    assert isinstance(summary, dict)
    assert summary["overall_status"] == "HOST_READY_NETWORK_UNPROBED"
    assert summary["host_production_ready"] is True
    assert summary["production_l1_node_ready"] is False


def test_deterministic_report_hash_on_identical_inputs() -> None:
    first = mod.evaluate_infra_readiness(
        _hetzner_ax41_host_info(),
        _colocated_eu_probes(),
        evaluated_at_utc="2026-12-23T08:00:00+00:00",
    )
    second = mod.evaluate_infra_readiness(
        _hetzner_ax41_host_info(),
        _colocated_eu_probes(),
        evaluated_at_utc="2026-12-23T08:00:00+00:00",
    )
    assert first == second
    assert first["report_sha256"] == second["report_sha256"]


@pytest.mark.parametrize(
    ("logical", "physical", "expected"),
    [
        (2, 2, "FAIL"),
        (3, None, "FAIL"),
        (4, None, "PASS"),
        (4, 2, "WARN_LOGICAL_ONLY"),
        (12, 6, "PASS"),
    ],
)
def test_cpu_gate_boundaries(logical: int, physical: int | None, expected: str) -> None:
    host = replace(_hetzner_ax41_host_info(), logical_cores=logical, physical_cores=physical)
    report = mod.evaluate_infra_readiness(host, None)
    _assert_no_floats(report)
    gates = report["gates"]
    assert isinstance(gates, dict)
    assert gates["cpu_cores"]["status"] == expected


@pytest.mark.parametrize(
    ("memory_mib", "expected"),
    [
        (32_767, "UPGRADE_REQUIRED"),
        (32_768, "PASS"),
        (65_536, "PASS"),
    ],
)
def test_memory_gate_boundaries(memory_mib: int, expected: str) -> None:
    host = replace(_hetzner_ax41_host_info(), memory_mib=memory_mib)
    report = mod.evaluate_infra_readiness(host, None)
    _assert_no_floats(report)
    gates = report["gates"]
    assert isinstance(gates, dict)
    assert gates["memory_mib"]["status"] == expected


@pytest.mark.parametrize(
    ("free_gib", "expected_status", "expected_minimal"),
    [
        (0, "FAIL_BELOW_300GB", "FAIL_BELOW_300GB"),
        (299, "FAIL_BELOW_300GB", "FAIL_BELOW_300GB"),
        (300, "WARN_BELOW_1TB", "PASS_MINIMAL"),
        (1_023, "WARN_BELOW_1TB", "PASS_MINIMAL"),
        (1_024, "PASS_RECOMMENDED", "PASS_MINIMAL"),
    ],
)
def test_storage_gate_boundaries(
    free_gib: int,
    expected_status: str,
    expected_minimal: str,
) -> None:
    host = replace(_hetzner_ax41_host_info(), storage_free_gib=free_gib)
    report = mod.evaluate_infra_readiness(host, None)
    _assert_no_floats(report)
    gates = report["gates"]
    assert isinstance(gates, dict)
    assert gates["storage_free_gib"]["status"] == expected_status
    assert gates["storage_free_gib"]["minimal_floor_status"] == expected_minimal


@pytest.mark.parametrize(
    ("os_name", "release", "proc_version", "expected"),
    [
        ("Linux", "6.8.0-generic", "Linux version 6.8.0-generic", "PASS"),
        ("Linux", "6.8.0-generic", "Linux version 6.8.0 (Microsoft)", "WARN_WSL2_RESEARCH_ONLY"),
        ("Linux", "5.15.153.1-microsoft-standard-WSL2", None, "WARN_WSL2_RESEARCH_ONLY"),
        ("Darwin", "25.0.0", None, "WARN_NON_LINUX_RESEARCH_ONLY"),
    ],
)
def test_kernel_gate_variants(
    os_name: str,
    release: str,
    proc_version: str | None,
    expected: str,
) -> None:
    host = replace(
        _hetzner_ax41_host_info(),
        os_name=os_name,
        kernel_release=release,
        proc_version=proc_version,
    )
    report = mod.evaluate_infra_readiness(host, None)
    _assert_no_floats(report)
    gates = report["gates"]
    assert isinstance(gates, dict)
    assert gates["native_linux_kernel"]["status"] == expected


def test_toolchain_reth_version_and_missing_core_detection() -> None:
    base = _hetzner_ax41_host_info()

    old_reth = replace(
        base,
        toolchain=_make_toolchain(
            {
                "rustc": "rustc 1.94.0",
                "cargo": "cargo 1.94.0",
                "forge": "forge 1.1.0",
                "docker": "Docker 28.0.1",
                "reth": "reth Version: 2.4.9",
                "lighthouse": "Lighthouse v7.0.0",
            }
        ),
    )
    old_report = mod.evaluate_infra_readiness(old_reth, None)
    assert old_report["gates"]["toolchain"]["status"] == "WARN_RETH_BELOW_2_5"
    assert old_report["gates"]["toolchain"]["reth_minimal_2_5_met"] is False

    reth_2_10 = replace(
        base,
        toolchain=_make_toolchain(
            {
                "rustc": "rustc 1.94.0",
                "cargo": "cargo 1.94.0",
                "forge": "forge 1.1.0",
                "docker": "Docker 28.0.1",
                "reth": "reth Version: 2.10.0",
                "lighthouse": "Lighthouse v7.0.0",
            }
        ),
    )
    modern_report = mod.evaluate_infra_readiness(reth_2_10, None)
    assert modern_report["gates"]["toolchain"]["status"] == "PASS"
    assert modern_report["gates"]["toolchain"]["reth_minimal_2_5_met"] is True

    missing_core = replace(
        base,
        toolchain=_make_toolchain({"docker": "Docker 28.0.1"}),
    )
    missing_report = mod.evaluate_infra_readiness(missing_core, None)
    assert missing_report["gates"]["toolchain"]["status"] == "FAIL_MISSING_CORE_TOOLCHAIN"
    assert missing_report["summary"]["research_shadow_capable"] is False


def test_builder_rtt_tiers_partial_and_unreachable() -> None:
    base = _hetzner_ax41_host_info()

    regional_probes = (
        mod.NetworkProbeResult("rpc.titanbuilder.xyz", 443, "pbs_builder", True, 50_000, 70_000),
        mod.NetworkProbeResult("rpc.beaverbuild.org", 443, "pbs_builder", True, 110_000, 140_000),
        mod.NetworkProbeResult("relay.flashbots.net", 443, "pbs_builder", True, 149_999, 190_000),
    )
    regional_report = mod.evaluate_infra_readiness(base, regional_probes)
    _assert_no_floats(regional_report)
    assert regional_report["gates"]["builder_rtt"]["status"] == "PASS_REGIONAL_VIABLE"
    assert regional_report["gates"]["builder_rtt"]["builder_tcp_p50_us"] == 110_000
    for ep in regional_report["gates"]["builder_rtt"]["endpoints"]:
        assert ep["rtt_tier"] == "REGIONAL_L1_VIABLE"

    high_rtt_probes = (
        mod.NetworkProbeResult("rpc.titanbuilder.xyz", 443, "pbs_builder", True, 150_000, 200_000),
        mod.NetworkProbeResult("rpc.beaverbuild.org", 443, "pbs_builder", True, 240_000, 310_000),
    )
    high_report = mod.evaluate_infra_readiness(base, high_rtt_probes)
    _assert_no_floats(high_report)
    assert high_report["gates"]["builder_rtt"]["status"] == "WARN_HIGH_RTT"
    assert high_report["gates"]["builder_rtt"]["builder_tcp_p50_us"] == 195_000

    partial_colocated = (
        mod.NetworkProbeResult("rpc.titanbuilder.xyz", 443, "pbs_builder", True, 12_000, 20_000),
        mod.NetworkProbeResult("rpc.beaverbuild.org", 443, "pbs_builder", True, 15_000, 22_000),
        mod.NetworkProbeResult(
            "relay.flashbots.net", 443, "pbs_builder", False, error="TimeoutError"
        ),
    )
    partial_report = mod.evaluate_infra_readiness(base, partial_colocated)
    _assert_no_floats(partial_report)
    assert partial_report["gates"]["builder_rtt"]["status"] == "WARN_PARTIAL_COLOCATED"
    assert partial_report["gates"]["builder_rtt"]["builder_tcp_p50_us"] == 13_500

    unreachable_probes = (
        mod.NetworkProbeResult(
            "rpc.titanbuilder.xyz", 443, "pbs_builder", False, error="TimeoutError"
        ),
        mod.NetworkProbeResult("rpc.beaverbuild.org", 443, "pbs_builder", False, error="OSError"),
    )
    fail_report = mod.evaluate_infra_readiness(base, unreachable_probes)
    _assert_no_floats(fail_report)
    assert fail_report["gates"]["builder_rtt"]["status"] == "FAIL_UNREACHABLE"


def test_probe_all_endpoints_uses_read_only_tcp_tls_once_per_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, int, int]] = []
    ns_ticks = iter(
        [
            1_000_000,
            11_000_000,
            26_000_000,  # titan: 10,000 us tcp / 15,000 us tls
            30_000_000,  # beaver: fails
            40_000_000,
            52_000_000,
            70_000_000,  # flashbots
            80_000_000,
            95_000_000,
            115_000_000,  # drpc
            120_000_000,
            131_000_000,
            150_000_000,  # publicnode
        ]
    )

    def fake_monotonic_ns() -> int:
        return next(ns_ticks)

    def fake_create_connection(
        address: tuple[str, int],
        timeout: int = 5,
    ) -> MagicMock:
        host, port = address
        calls.append((host, port, timeout))
        if host == "rpc.beaverbuild.org":
            raise TimeoutError("timed out")
        sock = MagicMock(spec=socket.socket)
        return sock

    fake_ctx = MagicMock(spec=ssl.SSLContext)

    def fake_wrap(sock: MagicMock, server_hostname: str) -> MagicMock:
        tls_sock = MagicMock(spec=ssl.SSLSocket)
        tls_sock.version.return_value = "TLSv1.3"
        return tls_sock

    fake_ctx.wrap_socket.side_effect = fake_wrap

    monkeypatch.setattr(mod.time, "monotonic_ns", fake_monotonic_ns)
    monkeypatch.setattr(mod.socket, "create_connection", fake_create_connection)
    monkeypatch.setattr(mod.ssl, "create_default_context", lambda: fake_ctx)

    results = mod.probe_all_endpoints(timeout_s=5)
    assert len(results) == 5
    assert [c[0] for c in calls] == [
        "rpc.titanbuilder.xyz",
        "rpc.beaverbuild.org",
        "relay.flashbots.net",
        "eth.drpc.org",
        "ethereum-rpc.publicnode.com",
    ]
    assert all(port == 443 and timeout == 5 for _, port, timeout in calls)
    assert results[0].ok is True
    assert results[0].tcp_connect_us == 10_000
    assert results[0].tls_handshake_us == 15_000
    assert results[0].total_handshake_us == 25_000
    assert results[1].ok is False
    assert results[1].error == "TimeoutError"


def test_cli_offline_default_writes_report_without_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_if_probed(**_kwargs: object) -> tuple[mod.NetworkProbeResult, ...]:
        raise AssertionError("network probe must not run when --probe-network is unset")

    monkeypatch.setattr(mod, "collect_host_info", lambda storage_path: _aleph_host_info())
    monkeypatch.setattr(mod, "probe_all_endpoints", fail_if_probed)

    out_path = tmp_path / "l1_readiness.json"
    rc = mod.main(["--out", str(out_path)])
    assert rc == 0
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    _assert_no_floats(payload)
    assert payload["schema"] == "oasis.l1-mev-infra-readiness.v1"
    assert payload["execution_eligible"] is False
    assert payload["release_permitted"] is False
    assert payload["gates"]["builder_rtt"]["status"] == "SKIPPED_OFFLINE"
    body = {k: v for k, v in payload.items() if k != "report_sha256"}
    assert payload["report_sha256"] == sha256_hex(canonical_json(body))


def test_cli_with_probe_network_and_input_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mod, "collect_host_info", lambda storage_path: _hetzner_ax41_host_info())
    monkeypatch.setattr(mod, "probe_all_endpoints", lambda timeout_s: _colocated_eu_probes())

    out_path = tmp_path / "probed.json"
    rc = mod.main(["--out", str(out_path), "--probe-network", "--timeout-s", "3"])
    assert rc == 0
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    _assert_no_floats(payload)
    assert payload["summary"]["overall_status"] == "PRODUCTION_INFRA_READY"
    assert payload["gates"]["builder_rtt"]["probed"] is True
    assert payload["execution_eligible"] is False
    assert payload["release_permitted"] is False

    # Reject symlink output path and out-of-range timeout
    target_file = tmp_path / "target.json"
    target_file.write_text("{}", encoding="utf-8")
    symlink_path = tmp_path / "link.json"
    symlink_path.symlink_to(target_file)
    assert mod.main(["--out", str(symlink_path)]) == 2
    assert mod.main(["--timeout-s", "0"]) == 2
    assert mod.main(["--timeout-s", "6"]) == 2
