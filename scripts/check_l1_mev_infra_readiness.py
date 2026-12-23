"""Pure-integer Ethereum L1 MEV infrastructure readiness auditor.

Evaluates whether a host (and optionally its network path to Ethereum PBS
builders and public reference RPCs) meets the ``Reth minimal 2.5+ + Lighthouse``
bare-metal baseline synthesized from @mev15_eth's L1 MEV infrastructure guide
and Oasis Agent's Waves 1-8 empirical mainnet measurements.

Safety invariants:
- Offline by default (``--probe-network`` defaults to False).
- When ``--probe-network`` is enabled, performs strictly read-only TCP connect
  and TLS handshake RTT measurements (1 probe per host, bounded timeout <= 5s,
  no HTTP requests, no signed transactions, no auth headers).
- Zero private keys, zero signing, never reads ``.env``.
- Subprocess calls are limited to fixed local read-only ``--version`` and
  ``sysctl`` queries (no shell).
- All numeric metrics in output JSON are pure integers (no floats).
- Output report always carries ``execution_eligible: false`` and
  ``release_permitted: false``.
"""

import argparse
import contextlib
import json
import os
import platform
import re
import shutil
import socket
import ssl
import subprocess  # nosec B404
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from oasis_agent.models.common import canonical_json, sha256_hex

SCHEMA_VERSION = "oasis.l1-mev-infra-readiness.v1"

MIN_CPU_CORES = 4
MIN_MEMORY_MIB = 32_768
RECOMMENDED_MEMORY_MIB = 65_536
MIN_STORAGE_FREE_GIB = 300
RECOMMENDED_STORAGE_FREE_GIB = 1_024
MIN_RETH_VERSION_TUPLE = (2, 5)

RTT_COLOCATED_MAX_US = 50_000
RTT_REGIONAL_MAX_US = 150_000
DEFAULT_PROBE_TIMEOUT_S = 5
MAX_PROBE_TIMEOUT_S = 5
SUBPROCESS_TIMEOUT_S = 5
MAX_VERSION_LINE_LEN = 160

TOOLCHAIN_BINARIES: tuple[str, ...] = (
    "rustc",
    "cargo",
    "forge",
    "docker",
    "reth",
    "lighthouse",
)
CORE_BUILD_BINARIES: tuple[str, ...] = ("rustc", "cargo", "forge")
L1_CLIENT_BINARIES: tuple[str, ...] = ("reth", "lighthouse")

_SEMVER_RE = re.compile(r"\b(\d+)\.(\d+)(?:\.(\d+))?\b")


class EndpointCategory(StrEnum):
    """Category for read-only TCP/TLS RTT probe targets."""

    PBS_BUILDER = "pbs_builder"
    PUBLIC_RPC = "public_rpc"


@dataclass(frozen=True, slots=True)
class NetworkEndpoint:
    """Immutable definition of one read-only TCP/TLS probe target."""

    host: str
    port: int
    category: EndpointCategory


DEFAULT_NETWORK_ENDPOINTS: tuple[NetworkEndpoint, ...] = (
    NetworkEndpoint("rpc.titanbuilder.xyz", 443, EndpointCategory.PBS_BUILDER),
    NetworkEndpoint("rpc.beaverbuild.org", 443, EndpointCategory.PBS_BUILDER),
    NetworkEndpoint("relay.flashbots.net", 443, EndpointCategory.PBS_BUILDER),
    NetworkEndpoint("eth.drpc.org", 443, EndpointCategory.PUBLIC_RPC),
    NetworkEndpoint("ethereum-rpc.publicnode.com", 443, EndpointCategory.PUBLIC_RPC),
)


@dataclass(frozen=True, slots=True)
class ToolchainEntry:
    """Observed availability and version string for one local CLI binary."""

    name: str
    present: bool
    version: str | None = None
    path: str | None = None


@dataclass(frozen=True, slots=True)
class HostInfo:
    """Snapshot of local host hardware, kernel, storage, and toolchain state."""

    hostname: str
    os_name: str
    arch: str
    kernel_release: str
    proc_version: str | None
    logical_cores: int
    physical_cores: int | None
    memory_mib: int
    storage_path: str
    storage_total_gib: int
    storage_free_gib: int
    toolchain: tuple[ToolchainEntry, ...]


@dataclass(frozen=True, slots=True)
class NetworkProbeResult:
    """Result of a single read-only TCP connect + TLS handshake RTT probe."""

    host: str
    port: int
    category: str
    ok: bool
    tcp_connect_us: int | None = None
    tls_handshake_us: int | None = None
    total_handshake_us: int | None = None
    tls_version: str | None = None
    error: str | None = None


def _assert_no_floats(value: object, path: str = "$") -> None:
    """Fail closed if any float appears anywhere in a report structure."""
    if isinstance(value, float):
        raise TypeError(f"float value prohibited in pure-integer report at {path}: {value!r}")
    if isinstance(value, dict):
        for key, item in value.items():
            _assert_no_floats(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{idx}]")


def _integer_median(values: Sequence[int]) -> int | None:
    """Return exact integer floor median (no floats) or None when empty."""
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) // 2


def parse_semver_major_minor(version_text: str | None) -> tuple[int, int] | None:
    """Extract integer (major, minor) from a CLI ``--version`` line."""
    if not version_text:
        return None
    match = _SEMVER_RE.search(version_text)
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)))


def classify_rtt_us(tcp_connect_us: int | None, ok: bool) -> str:
    """Classify integer TCP RTT into L1 MEV geographical tiers."""
    if not ok or tcp_connect_us is None:
        return "UNREACHABLE"
    if tcp_connect_us < RTT_COLOCATED_MAX_US:
        return "COLOCATED_EU_US_EAST"
    if tcp_connect_us < RTT_REGIONAL_MAX_US:
        return "REGIONAL_L1_VIABLE"
    return "HIGH_RTT"


def _detect_wsl2(os_name: str, kernel_release: str, proc_version: str | None) -> bool:
    """Return True when kernel metadata indicates Microsoft WSL/WSL2."""
    if os_name.lower() != "linux":
        return False
    combined = f"{kernel_release} {proc_version or ''}".lower()
    return "microsoft" in combined or "wsl" in combined


def _evaluate_cpu_gate(host_info: HostInfo) -> dict[str, object]:
    """Gate 1: physical/logical CPU cores >= 4."""
    logical = max(0, int(host_info.logical_cores))
    physical = None if host_info.physical_cores is None else max(0, int(host_info.physical_cores))
    effective = physical if physical is not None else logical

    if effective >= MIN_CPU_CORES:
        status = "PASS"
        passed = True
        detail = f"effective_cores={effective} meets >= {MIN_CPU_CORES} core floor"
    elif logical >= MIN_CPU_CORES:
        status = "WARN_LOGICAL_ONLY"
        passed = True
        detail = (
            f"logical_cores={logical} meets >= {MIN_CPU_CORES} via SMT, "
            f"but physical_cores={physical} is below {MIN_CPU_CORES}"
        )
    else:
        status = "FAIL"
        passed = False
        detail = f"cores={logical} is below {MIN_CPU_CORES} core floor for Reth + Lighthouse"

    return {
        "gate": "cpu_cores",
        "status": status,
        "passed": passed,
        "production_ready": status == "PASS",
        "threshold_min_cores": MIN_CPU_CORES,
        "logical_cores": logical,
        "physical_cores": physical,
        "effective_cores": effective,
        "detail": detail,
    }


def _evaluate_memory_gate(host_info: HostInfo) -> dict[str, object]:
    """Gate 2: total RAM >= 32,768 MiB (32 GiB floor)."""
    memory_mib = max(0, int(host_info.memory_mib))
    deficit_mib = max(0, MIN_MEMORY_MIB - memory_mib)
    recommended_met = memory_mib >= RECOMMENDED_MEMORY_MIB

    if memory_mib >= MIN_MEMORY_MIB:
        status = "PASS"
        passed = True
        detail = (
            f"memory_mib={memory_mib} meets >= {MIN_MEMORY_MIB} MiB (32 GiB) floor "
            f"for Reth minimal + Lighthouse + Rust searcher"
        )
    else:
        status = "UPGRADE_REQUIRED"
        passed = False
        detail = (
            f"memory_mib={memory_mib} is {deficit_mib} MiB below {MIN_MEMORY_MIB} MiB "
            "(32 GiB) floor for Reth minimal + Lighthouse + Rust searcher"
        )

    return {
        "gate": "memory_mib",
        "status": status,
        "passed": passed,
        "production_ready": passed,
        "threshold_min_mib": MIN_MEMORY_MIB,
        "recommended_mib": RECOMMENDED_MEMORY_MIB,
        "recommended_met": recommended_met,
        "memory_mib": memory_mib,
        "memory_gib": memory_mib // 1024,
        "deficit_mib": deficit_mib,
        "detail": detail,
    }


def _evaluate_storage_gate(host_info: HostInfo) -> dict[str, object]:
    """Gate 3: free disk >= 300 GiB minimal sync floor and >= 1,024 GiB recommended."""
    free_gib = max(0, int(host_info.storage_free_gib))
    total_gib = max(0, int(host_info.storage_total_gib))

    if free_gib >= RECOMMENDED_STORAGE_FREE_GIB:
        status = "PASS_RECOMMENDED"
        minimal_floor_status = "PASS_MINIMAL"
        minimal_ready = True
        production_ready = True
        detail = (
            f"storage_free_gib={free_gib} meets >= {RECOMMENDED_STORAGE_FREE_GIB} GiB "
            "(1 TiB) production NVMe headroom floor"
        )
    elif free_gib >= MIN_STORAGE_FREE_GIB:
        status = "WARN_BELOW_1TB"
        minimal_floor_status = "PASS_MINIMAL"
        minimal_ready = True
        production_ready = False
        detail = (
            f"storage_free_gib={free_gib} passes minimal {MIN_STORAGE_FREE_GIB} GiB "
            f"Reth+Lighthouse sync floor (PASS_MINIMAL) but is below "
            f"{RECOMMENDED_STORAGE_FREE_GIB} GiB production floor"
        )
    else:
        status = "FAIL_BELOW_300GB"
        minimal_floor_status = "FAIL_BELOW_300GB"
        minimal_ready = False
        production_ready = False
        detail = (
            f"storage_free_gib={free_gib} is below minimal {MIN_STORAGE_FREE_GIB} GiB "
            "Reth minimal + Lighthouse sync floor"
        )

    return {
        "gate": "storage_free_gib",
        "status": status,
        "minimal_floor_status": minimal_floor_status,
        "passed": minimal_ready,
        "minimal_sync_ready": minimal_ready,
        "production_ready": production_ready,
        "threshold_minimal_gib": MIN_STORAGE_FREE_GIB,
        "threshold_recommended_gib": RECOMMENDED_STORAGE_FREE_GIB,
        "storage_path": host_info.storage_path,
        "storage_total_gib": total_gib,
        "storage_free_gib": free_gib,
        "deficit_minimal_gib": max(0, MIN_STORAGE_FREE_GIB - free_gib),
        "deficit_recommended_gib": max(0, RECOMMENDED_STORAGE_FREE_GIB - free_gib),
        "detail": detail,
    }


def _evaluate_kernel_gate(host_info: HostInfo) -> dict[str, object]:
    """Gate 4: native bare-metal Linux kernel vs WSL2 / non-Linux research host."""
    is_linux = host_info.os_name.lower() == "linux"
    is_wsl2 = _detect_wsl2(host_info.os_name, host_info.kernel_release, host_info.proc_version)

    if is_linux and not is_wsl2:
        status = "PASS"
        bare_metal_linux = True
        detail = f"native Linux kernel ({host_info.kernel_release}) suitable for bare-metal EL+CL"
    elif is_wsl2:
        status = "WARN_WSL2_RESEARCH_ONLY"
        bare_metal_linux = False
        detail = (
            f"WSL2 virtualized kernel ({host_info.kernel_release}) detected: well suited for "
            "research, shadow monitoring, and Anvil fork replays; production Reth+Lighthouse "
            "belongs on bare-metal Linux"
        )
    else:
        status = "WARN_NON_LINUX_RESEARCH_ONLY"
        bare_metal_linux = False
        detail = (
            f"non-Linux host ({host_info.os_name} {host_info.kernel_release}) is suited for "
            "local development and verification, not production bare-metal L1 EL+CL"
        )

    return {
        "gate": "native_linux_kernel",
        "status": status,
        "passed": bare_metal_linux,
        "production_ready": bare_metal_linux,
        "os_name": host_info.os_name,
        "arch": host_info.arch,
        "kernel_release": host_info.kernel_release,
        "is_wsl2": is_wsl2,
        "bare_metal_linux": bare_metal_linux,
        "detail": detail,
    }


def _evaluate_toolchain_gate(host_info: HostInfo) -> dict[str, object]:
    """Gate 5: presence and versions of rustc, cargo, forge, docker, reth, lighthouse."""
    by_name: dict[str, ToolchainEntry] = {entry.name: entry for entry in host_info.toolchain}
    tools_payload: dict[str, dict[str, object]] = {}
    present_tools: list[str] = []
    missing_tools: list[str] = []

    for name in TOOLCHAIN_BINARIES:
        entry = by_name.get(name, ToolchainEntry(name=name, present=False))
        tools_payload[name] = {
            "present": entry.present,
            "version": entry.version,
            "path": entry.path,
        }
        if entry.present:
            present_tools.append(name)
        else:
            missing_tools.append(name)

    missing_core = [name for name in CORE_BUILD_BINARIES if name not in present_tools]
    missing_clients = [name for name in L1_CLIENT_BINARIES if name not in present_tools]

    reth_entry = by_name.get("reth")
    reth_semver = (
        parse_semver_major_minor(reth_entry.version)
        if reth_entry is not None and reth_entry.present
        else None
    )
    reth_minimal_2_5_met: bool | None = (
        None if reth_semver is None else (reth_semver >= MIN_RETH_VERSION_TUPLE)
    )

    if not missing_tools and reth_minimal_2_5_met is not False:
        status = "PASS"
        production_ready = True
        detail = "all 6 required toolchain binaries present (including Reth 2.5+ and Lighthouse)"
    elif not missing_tools and reth_minimal_2_5_met is False:
        status = "WARN_RETH_BELOW_2_5"
        production_ready = False
        detail = (
            f"all 6 binaries present, but reth version {reth_semver} is below "
            f"minimal {MIN_RETH_VERSION_TUPLE} baseline"
        )
    elif missing_core:
        status = "FAIL_MISSING_CORE_TOOLCHAIN"
        production_ready = False
        detail = f"missing core build toolchain binaries: {', '.join(missing_core)}"
    elif missing_clients:
        status = "WARN_MISSING_L1_CLIENTS"
        production_ready = False
        detail = (
            f"core build toolchain present; missing L1 EL/CL client binaries: "
            f"{', '.join(missing_clients)}"
        )
    else:
        status = "WARN_MISSING_DOCKER"
        production_ready = False
        detail = "core build and L1 client binaries present; docker not found"

    return {
        "gate": "toolchain",
        "status": status,
        "passed": status == "PASS",
        "production_ready": production_ready,
        "core_build_ready": not missing_core,
        "l1_clients_ready": (not missing_clients) and (reth_minimal_2_5_met is not False),
        "present_count": len(present_tools),
        "total_count": len(TOOLCHAIN_BINARIES),
        "present_tools": present_tools,
        "missing_tools": missing_tools,
        "reth_version_major": None if reth_semver is None else reth_semver[0],
        "reth_version_minor": None if reth_semver is None else reth_semver[1],
        "reth_minimal_2_5_met": reth_minimal_2_5_met,
        "tools": tools_payload,
        "detail": detail,
    }


def _evaluate_builder_rtt_gate(
    network_probes: Sequence[NetworkProbeResult] | None,
) -> dict[str, object]:
    """Gate 6: read-only TCP/TLS RTT classification to PBS builders and public RPCs."""
    if network_probes is None:
        return {
            "gate": "builder_rtt",
            "status": "SKIPPED_OFFLINE",
            "passed": True,
            "production_ready": False,
            "probed": False,
            "classification_basis": "tcp_connect_us",
            "threshold_colocated_us": RTT_COLOCATED_MAX_US,
            "threshold_regional_us": RTT_REGIONAL_MAX_US,
            "reachable_builders": 0,
            "total_builders": 0,
            "reachable_public_rpcs": 0,
            "total_public_rpcs": 0,
            "builder_tcp_p50_us": None,
            "builder_tls_p50_us": None,
            "public_rpc_tcp_p50_us": None,
            "public_rpc_tls_p50_us": None,
            "endpoints": [],
            "detail": "offline mode (--probe-network not set); zero network sockets opened",
        }

    endpoints_payload: list[dict[str, object]] = []
    builder_tcp_us: list[int] = []
    builder_tls_us: list[int] = []
    rpc_tcp_us: list[int] = []
    rpc_tls_us: list[int] = []
    total_builders = 0
    total_rpcs = 0

    for probe in network_probes:
        rtt_tier = classify_rtt_us(probe.tcp_connect_us, probe.ok)
        endpoints_payload.append(
            {
                "host": probe.host,
                "port": int(probe.port),
                "category": probe.category,
                "ok": probe.ok,
                "tcp_connect_us": (
                    None if probe.tcp_connect_us is None else max(0, int(probe.tcp_connect_us))
                ),
                "tls_handshake_us": (
                    None if probe.tls_handshake_us is None else max(0, int(probe.tls_handshake_us))
                ),
                "total_handshake_us": (
                    None
                    if probe.total_handshake_us is None
                    else max(0, int(probe.total_handshake_us))
                ),
                "tls_version": probe.tls_version,
                "rtt_tier": rtt_tier,
                "error": probe.error,
            }
        )
        if probe.category == EndpointCategory.PBS_BUILDER:
            total_builders += 1
            if probe.ok and probe.tcp_connect_us is not None:
                builder_tcp_us.append(max(0, int(probe.tcp_connect_us)))
                if probe.tls_handshake_us is not None:
                    builder_tls_us.append(max(0, int(probe.tls_handshake_us)))
        else:
            total_rpcs += 1
            if probe.ok and probe.tcp_connect_us is not None:
                rpc_tcp_us.append(max(0, int(probe.tcp_connect_us)))
                if probe.tls_handshake_us is not None:
                    rpc_tls_us.append(max(0, int(probe.tls_handshake_us)))

    builder_tcp_p50 = _integer_median(builder_tcp_us)
    builder_tls_p50 = _integer_median(builder_tls_us)
    rpc_tcp_p50 = _integer_median(rpc_tcp_us)
    rpc_tls_p50 = _integer_median(rpc_tls_us)
    reachable_builders = len(builder_tcp_us)
    all_builders_ok = total_builders > 0 and reachable_builders == total_builders

    if reachable_builders == 0:
        status = "FAIL_UNREACHABLE"
        passed = False
        production_ready = False
        detail = f"0/{total_builders} Ethereum PBS builder endpoints reachable over TCP+TLS"
    elif builder_tcp_p50 is not None and builder_tcp_p50 < RTT_COLOCATED_MAX_US:
        status = "PASS_COLOCATED" if all_builders_ok else "WARN_PARTIAL_COLOCATED"
        passed = True
        production_ready = all_builders_ok
        detail = (
            f"builder TCP p50={builder_tcp_p50} us (< {RTT_COLOCATED_MAX_US} us EU/US-East "
            f"co-located tier; {reachable_builders}/{total_builders} builders reachable)"
        )
    elif builder_tcp_p50 is not None and builder_tcp_p50 < RTT_REGIONAL_MAX_US:
        status = "PASS_REGIONAL_VIABLE" if all_builders_ok else "WARN_PARTIAL_REGIONAL"
        passed = True
        production_ready = all_builders_ok
        detail = (
            f"builder TCP p50={builder_tcp_p50} us (< {RTT_REGIONAL_MAX_US} us regional "
            f"12s L1 slot viable tier; {reachable_builders}/{total_builders} builders reachable)"
        )
    else:
        status = "WARN_HIGH_RTT"
        passed = False
        production_ready = False
        detail = (
            f"builder TCP p50={builder_tcp_p50} us (>= {RTT_REGIONAL_MAX_US} us high RTT tier; "
            "co-located EU/US-East bare-metal node recommended)"
        )

    return {
        "gate": "builder_rtt",
        "status": status,
        "passed": passed,
        "production_ready": production_ready,
        "probed": True,
        "classification_basis": "tcp_connect_us",
        "threshold_colocated_us": RTT_COLOCATED_MAX_US,
        "threshold_regional_us": RTT_REGIONAL_MAX_US,
        "reachable_builders": reachable_builders,
        "total_builders": total_builders,
        "reachable_public_rpcs": len(rpc_tcp_us),
        "total_public_rpcs": total_rpcs,
        "builder_tcp_p50_us": builder_tcp_p50,
        "builder_tls_p50_us": builder_tls_p50,
        "public_rpc_tcp_p50_us": rpc_tcp_p50,
        "public_rpc_tls_p50_us": rpc_tls_p50,
        "endpoints": endpoints_payload,
        "detail": detail,
    }


def evaluate_infra_readiness(
    host_info: HostInfo,
    network_probes: Sequence[NetworkProbeResult] | None = None,
    *,
    evaluated_at_utc: str | None = None,
) -> dict[str, object]:
    """Pure-function core evaluating all 6 L1 MEV readiness gates deterministically."""
    cpu_gate = _evaluate_cpu_gate(host_info)
    mem_gate = _evaluate_memory_gate(host_info)
    storage_gate = _evaluate_storage_gate(host_info)
    kernel_gate = _evaluate_kernel_gate(host_info)
    toolchain_gate = _evaluate_toolchain_gate(host_info)
    rtt_gate = _evaluate_builder_rtt_gate(network_probes)

    gates: dict[str, dict[str, object]] = {
        "cpu_cores": cpu_gate,
        "memory_mib": mem_gate,
        "storage_free_gib": storage_gate,
        "native_linux_kernel": kernel_gate,
        "toolchain": toolchain_gate,
        "builder_rtt": rtt_gate,
    }

    host_production_ready = all(
        bool(gates[name]["production_ready"])
        for name in (
            "cpu_cores",
            "memory_mib",
            "storage_free_gib",
            "native_linux_kernel",
            "toolchain",
        )
    )
    network_probed = bool(rtt_gate["probed"])
    network_production_ready = bool(rtt_gate["production_ready"])
    production_l1_node_ready = host_production_ready and network_production_ready

    hardware_upgrade_required = (
        cpu_gate["status"] == "FAIL"
        or mem_gate["status"] == "UPGRADE_REQUIRED"
        or storage_gate["status"] == "FAIL_BELOW_300GB"
    )
    research_shadow_capable = bool(cpu_gate["passed"]) and bool(toolchain_gate["core_build_ready"])

    if production_l1_node_ready:
        overall_status = "PRODUCTION_INFRA_READY"
    elif host_production_ready and not network_probed:
        overall_status = "HOST_READY_NETWORK_UNPROBED"
    elif hardware_upgrade_required:
        overall_status = "UPGRADE_REQUIRED"
    else:
        overall_status = "RESEARCH_AND_SHADOW_ONLY"

    recommendations: list[str] = []
    if mem_gate["status"] == "UPGRADE_REQUIRED":
        recommendations.append(
            "Host RAM is below 32,768 MiB (32 GiB); keep this host for shadow/fork research "
            "and provision >= 64 GiB RAM bare metal (e.g. Hetzner AX41 or OVH RISE-S) for "
            "Reth minimal 2.5+ + Lighthouse."
        )
    if storage_gate["status"] == "FAIL_BELOW_300GB":
        recommendations.append(
            "Free disk is below 300 GiB minimal Reth+Lighthouse sync floor; "
            "provision >= 1 TiB NVMe."
        )
    elif storage_gate["status"] == "WARN_BELOW_1TB":
        recommendations.append(
            "Free disk passes 300 GiB minimal floor but is below 1,024 GiB production floor; "
            "provision >= 1 TiB NVMe before running long-lived Reth minimal + Lighthouse."
        )
    if kernel_gate["status"] != "PASS":
        recommendations.append(
            "Non-bare-metal kernel detected; keep research/shadow/Anvil forks here and run "
            "production EL+CL on native bare-metal Linux."
        )
    if toolchain_gate["status"] != "PASS":
        recommendations.append(
            f"Toolchain gate status is {toolchain_gate['status']}; ensure rustc, cargo, forge, "
            "docker, reth (>= 2.5), and lighthouse are installed on the target L1 host."
        )
    if rtt_gate["status"] == "SKIPPED_OFFLINE":
        recommendations.append(
            "Run with --probe-network on the target bare-metal host to verify TCP/TLS RTT "
            "to Titan, Beaverbuild, and Flashbots (< 50,000 us EU/US-East target)."
        )
    elif not network_production_ready:
        recommendations.append(
            f"Builder RTT gate status is {rtt_gate['status']}; verify EU/US-East bare-metal "
            "placement and outbound port 443 reachability to PBS builders."
        )

    passed_gates = [name for name, gate in gates.items() if bool(gate["passed"])]
    production_ready_gates = [
        name for name, gate in gates.items() if bool(gate["production_ready"])
    ]

    body: dict[str, object] = {
        "schema": SCHEMA_VERSION,
        "execution_eligible": False,
        "release_permitted": False,
        "evaluated_at_utc": evaluated_at_utc,
        "baseline": {
            "reference": "@mev15_eth Ethereum L1 MEV Infrastructure Guide (2026-10-02)",
            "el_cl_stack": "Reth minimal 2.5+ + Lighthouse",
            "target_bare_metal": "EU/US-East Hetzner AX41 or OVH RISE-S (~EUR 60/mo)",
            "min_cpu_cores": MIN_CPU_CORES,
            "min_memory_mib": MIN_MEMORY_MIB,
            "recommended_memory_mib": RECOMMENDED_MEMORY_MIB,
            "min_storage_free_gib": MIN_STORAGE_FREE_GIB,
            "recommended_storage_free_gib": RECOMMENDED_STORAGE_FREE_GIB,
            "rtt_colocated_max_us": RTT_COLOCATED_MAX_US,
            "rtt_regional_max_us": RTT_REGIONAL_MAX_US,
        },
        "host": {
            "hostname": host_info.hostname,
            "os_name": host_info.os_name,
            "arch": host_info.arch,
            "kernel_release": host_info.kernel_release,
            "logical_cores": max(0, int(host_info.logical_cores)),
            "physical_cores": (
                None if host_info.physical_cores is None else max(0, int(host_info.physical_cores))
            ),
            "memory_mib": max(0, int(host_info.memory_mib)),
            "storage_path": host_info.storage_path,
            "storage_total_gib": max(0, int(host_info.storage_total_gib)),
            "storage_free_gib": max(0, int(host_info.storage_free_gib)),
        },
        "gates": gates,
        "summary": {
            "overall_status": overall_status,
            "production_l1_node_ready": production_l1_node_ready,
            "host_production_ready": host_production_ready,
            "research_shadow_capable": research_shadow_capable,
            "network_probed": network_probed,
            "passed_gate_count": len(passed_gates),
            "production_ready_gate_count": len(production_ready_gates),
            "total_gate_count": len(gates),
            "passed_gates": passed_gates,
            "production_ready_gates": production_ready_gates,
            "recommendations": recommendations,
        },
    }
    _assert_no_floats(body)
    report_sha256 = sha256_hex(canonical_json(body))
    return {**body, "report_sha256": report_sha256}


def _read_linux_proc_version() -> str | None:
    """Read /proc/version when present on Linux hosts."""
    proc_path = Path("/proc/version")
    if not proc_path.is_file():
        return None
    try:
        return proc_path.read_text(encoding="utf-8", errors="replace")[:512].strip()
    except OSError:
        return None


def _detect_physical_cores(os_name: str) -> int | None:
    """Best-effort physical CPU core count without external dependencies."""
    if os_name.lower() == "linux":
        cpuinfo = Path("/proc/cpuinfo")
        if cpuinfo.is_file():
            try:
                text = cpuinfo.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return None
            pairs: set[tuple[str, str]] = set()
            phys_id: str | None = None
            core_id: str | None = None
            for raw_line in text.splitlines():
                line = raw_line.strip()
                if not line:
                    if phys_id is not None and core_id is not None:
                        pairs.add((phys_id, core_id))
                    phys_id = None
                    core_id = None
                    continue
                if ":" not in line:
                    continue
                key, _, val = line.partition(":")
                key_clean = key.strip().lower()
                val_clean = val.strip()
                if key_clean == "physical id":
                    phys_id = val_clean
                elif key_clean == "core id":
                    core_id = val_clean
            if phys_id is not None and core_id is not None:
                pairs.add((phys_id, core_id))
            return len(pairs) if pairs else None
        return None

    if os_name.lower() == "darwin":
        sysctl_bin = Path("/usr/sbin/sysctl")
        if sysctl_bin.is_file():
            try:
                # Fixed local sysctl query; no shell or untrusted input.
                proc = subprocess.run(  # nosec B603
                    [str(sysctl_bin), "-n", "hw.physicalcpu"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=SUBPROCESS_TIMEOUT_S,
                )
            except OSError, subprocess.SubprocessError:
                return None
            if proc.returncode == 0 and proc.stdout.strip().isdigit():
                return int(proc.stdout.strip())
    return None


def _detect_memory_mib(os_name: str) -> int:
    """Detect total physical memory in integer MiB without external packages."""
    if os_name.lower() == "linux":
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            try:
                for line in meminfo.read_text(encoding="utf-8", errors="replace").splitlines():
                    if line.startswith("MemTotal:"):
                        parts = line.split()
                        if len(parts) >= 2 and parts[1].isdigit():
                            return int(parts[1]) // 1024
            except OSError:
                pass

    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
        if isinstance(pages, int) and isinstance(page_size, int) and pages > 0 and page_size > 0:
            return (pages * page_size) // (1024 * 1024)
    except AttributeError, OSError, ValueError:
        pass

    if os_name.lower() == "darwin":
        sysctl_bin = Path("/usr/sbin/sysctl")
        if sysctl_bin.is_file():
            try:
                # Fixed local sysctl query; no shell or untrusted input.
                proc = subprocess.run(  # nosec B603
                    [str(sysctl_bin), "-n", "hw.memsize"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=SUBPROCESS_TIMEOUT_S,
                )
            except OSError, subprocess.SubprocessError:
                return 0
            if proc.returncode == 0 and proc.stdout.strip().isdigit():
                return int(proc.stdout.strip()) // (1024 * 1024)
    return 0


def _probe_binary_version(binary_name: str) -> ToolchainEntry:
    """Check one fixed binary name via PATH lookup and ``--version``."""
    resolved = shutil.which(binary_name)
    if resolved is None:
        return ToolchainEntry(name=binary_name, present=False, version=None, path=None)

    version_line: str | None = None
    try:
        # Fixed resolved binary with --version flag; no shell or user input.
        proc = subprocess.run(  # nosec B603
            [resolved, "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=SUBPROCESS_TIMEOUT_S,
        )
        raw_output = proc.stdout.strip() or proc.stderr.strip()
        if raw_output:
            first_line = raw_output.splitlines()[0].strip()
            version_line = first_line[:MAX_VERSION_LINE_LEN]
    except OSError, subprocess.SubprocessError:
        version_line = None

    return ToolchainEntry(
        name=binary_name,
        present=True,
        version=version_line,
        path=resolved,
    )


def collect_host_info(storage_path: Path = Path(".")) -> HostInfo:
    """Collect local host hardware, kernel, disk, and toolchain telemetry offline."""
    os_name = platform.system()
    resolved_storage = storage_path.resolve()
    usage = shutil.disk_usage(resolved_storage)
    toolchain = tuple(_probe_binary_version(name) for name in TOOLCHAIN_BINARIES)
    return HostInfo(
        hostname=platform.node(),
        os_name=os_name,
        arch=platform.machine(),
        kernel_release=platform.release(),
        proc_version=_read_linux_proc_version(),
        logical_cores=os.cpu_count() or 0,
        physical_cores=_detect_physical_cores(os_name),
        memory_mib=_detect_memory_mib(os_name),
        storage_path=str(resolved_storage),
        storage_total_gib=usage.total // (1024**3),
        storage_free_gib=usage.free // (1024**3),
        toolchain=toolchain,
    )


def probe_tcp_tls_endpoint(
    endpoint: NetworkEndpoint,
    *,
    timeout_s: int = DEFAULT_PROBE_TIMEOUT_S,
) -> NetworkProbeResult:
    """Run one strictly read-only TCP connect + TLS handshake probe (no HTTP/tx)."""
    bounded_timeout = max(1, min(MAX_PROBE_TIMEOUT_S, int(timeout_s)))
    ssl_ctx = ssl.create_default_context()
    raw_sock: socket.socket | None = None
    tls_sock: ssl.SSLSocket | None = None
    try:
        t0 = time.monotonic_ns()
        raw_sock = socket.create_connection((endpoint.host, endpoint.port), timeout=bounded_timeout)
        t1 = time.monotonic_ns()
        tls_sock = ssl_ctx.wrap_socket(raw_sock, server_hostname=endpoint.host)
        t2 = time.monotonic_ns()
        tcp_us = max(0, (t1 - t0) // 1000)
        tls_us = max(0, (t2 - t1) // 1000)
        total_us = max(0, (t2 - t0) // 1000)
        tls_version = tls_sock.version()
        return NetworkProbeResult(
            host=endpoint.host,
            port=endpoint.port,
            category=str(endpoint.category),
            ok=True,
            tcp_connect_us=tcp_us,
            tls_handshake_us=tls_us,
            total_handshake_us=total_us,
            tls_version=tls_version,
            error=None,
        )
    except (OSError, ssl.SSLError, TimeoutError) as exc:
        return NetworkProbeResult(
            host=endpoint.host,
            port=endpoint.port,
            category=str(endpoint.category),
            ok=False,
            tcp_connect_us=None,
            tls_handshake_us=None,
            total_handshake_us=None,
            tls_version=None,
            error=type(exc).__name__,
        )
    finally:
        if tls_sock is not None:
            with contextlib.suppress(OSError):
                tls_sock.close()
        elif raw_sock is not None:
            with contextlib.suppress(OSError):
                raw_sock.close()


def probe_all_endpoints(
    endpoints: Sequence[NetworkEndpoint] = DEFAULT_NETWORK_ENDPOINTS,
    *,
    timeout_s: int = DEFAULT_PROBE_TIMEOUT_S,
) -> tuple[NetworkProbeResult, ...]:
    """Run exactly one read-only TCP+TLS probe per configured endpoint."""
    return tuple(probe_tcp_tls_endpoint(ep, timeout_s=timeout_s) for ep in endpoints)


def build_parser() -> argparse.ArgumentParser:
    """Construct CLI parser for L1 MEV infrastructure readiness audit."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Optional output JSON report path (refuses symlinks)",
    )
    parser.add_argument(
        "--probe-network",
        action="store_true",
        default=False,
        help=(
            "Run strictly read-only TCP connect + TLS handshake RTT probes to "
            "Ethereum PBS builders and public reference RPCs (default: False, offline)"
        ),
    )
    parser.add_argument(
        "--storage-path",
        type=Path,
        default=Path("."),
        help="Filesystem path to audit free/total storage GiB (default: current directory)",
    )
    parser.add_argument(
        "--timeout-s",
        type=int,
        default=DEFAULT_PROBE_TIMEOUT_S,
        help=f"Per-host TCP+TLS timeout in seconds (1..{MAX_PROBE_TIMEOUT_S}, default: 5)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Execute L1 MEV infrastructure readiness audit and emit pure-integer JSON."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.timeout_s < 1 or args.timeout_s > MAX_PROBE_TIMEOUT_S:
        print(
            f"invalid --timeout-s: must be integer in 1..{MAX_PROBE_TIMEOUT_S}",
            file=sys.stderr,
        )
        return 2
    if args.out is not None and args.out.is_symlink():
        print(f"refusing symlink output path: {args.out}", file=sys.stderr)
        return 2
    if not args.storage_path.exists():
        print(f"storage path does not exist: {args.storage_path}", file=sys.stderr)
        return 2

    host_info = collect_host_info(storage_path=args.storage_path)
    network_probes = probe_all_endpoints(timeout_s=args.timeout_s) if args.probe_network else None
    report = evaluate_infra_readiness(
        host_info,
        network_probes,
        evaluated_at_utc=datetime.now(UTC).isoformat(),
    )

    rendered = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
