"""MD08C4-B: network=none synthetic harness contract (T1–T14).

Cloud agents typically cannot claim Docker/cgroup PASS. Cases that require a
real Docker daemon or host cgroup accounting are marked N/A → C4-C MiniPC.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Mapping

from app.md08_c4b_oneshot import (
    MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED,
    POLICY_VERSION,
)
from app.md08_https_adapter import MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED
from app.md08_process_isolation import (
    C3_CGROUP_CONTAINMENT_VERIFIED_IN_CLOUD,
    PDEATHSIG_SETUP_FAILED_EXIT,
)

HARNESS_POLICY = "MD08C4B_HARNESS_T1_T14_V1"
HarnessVerdict = Literal["PASS", "FAIL", "N_A_C4C"]


@dataclass(frozen=True, slots=True)
class HarnessCase:
    case_id: str
    title: str
    cloud_verdict: HarnessVerdict
    notes: str


# T1–T14 from containment activation design §8.2.
HARNESS_CASES: tuple[HarnessCase, ...] = (
    HarnessCase(
        "T1",
        "Parent-death in-ns",
        "N_A_C4C",
        "Requires dedicated container cgroup + kill PID1; Cloud cgroup unverified",
    ),
    HarnessCase(
        "T2",
        "docker stop mid-worker",
        "N_A_C4C",
        "Requires Docker daemon stop/rm on oneshot container",
    ),
    HarnessCase(
        "T3",
        "Host CLI kill / client SIGHUP",
        "N_A_C4C",
        "Requires real docker run client lifecycle on MiniPC",
    ),
    HarnessCase(
        "T4",
        "Inner hard timeout TERM→KILL",
        "PASS",
        "Covered by existing md08_process_isolation unit tests (reuse C3)",
    ),
    HarnessCase(
        "T5",
        "Nested descendant group kill",
        "PASS",
        "Covered by existing process isolation descendant tests (reuse C3)",
    ),
    HarnessCase(
        "T6",
        "Cgroup accounting empty after stop",
        "N_A_C4C",
        f"C3_CGROUP_CONTAINMENT_VERIFIED_IN_CLOUD={C3_CGROUP_CONTAINMENT_VERIFIED_IN_CLOUD}",
    ),
    HarnessCase(
        "T7",
        "Shared md06-collector.lock fail-closed",
        "PASS",
        "Execution-safety / flock unit tests; C4-B path contracts preserve lock root",
    ),
    HarnessCase(
        "T8",
        "MD08 progress flock reclaim",
        "PASS",
        "Progress store recovery tests remain authoritative",
    ),
    HarnessCase(
        "T9",
        "HTTP intent durability after kill",
        "PASS",
        "C1/C2 intent/recover contracts unchanged",
    ),
    HarnessCase(
        "T10",
        "Timeout does not verify coverage; intent preserved",
        "PASS",
        "C2/C3 timeout vs intent unit coverage",
    ),
    HarnessCase(
        "T11",
        "Restart forbidden (oneshot recreate)",
        "PASS",
        "Launch plan restart=no; compose restart: \"no\"; constant-checked in tests",
    ),
    HarnessCase(
        "T12",
        "Path contract negative refuse start",
        "PASS",
        "C4-B validate_mount_plan / forbidden path unit tests",
    ),
    HarnessCase(
        "T13",
        "network=none egress + LIVE_HTTPS blocked",
        "PASS",
        "Plan network_mode=none; MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED=False",
    ),
    HarnessCase(
        "T14",
        "PDEATHSIG setup fail-closed",
        "PASS",
        f"Exit {PDEATHSIG_SETUP_FAILED_EXIT} / MD08_C3_PDEATHSIG_SETUP_FAILED (C3)",
    ),
)


def harness_matrix() -> Mapping[str, HarnessCase]:
    return {case.case_id: case for case in HARNESS_CASES}


def cloud_pass_case_ids() -> tuple[str, ...]:
    return tuple(c.case_id for c in HARNESS_CASES if c.cloud_verdict == "PASS")


def cloud_na_case_ids() -> tuple[str, ...]:
    return tuple(c.case_id for c in HARNESS_CASES if c.cloud_verdict == "N_A_C4C")


def assert_harness_invariants() -> None:
    assert len(HARNESS_CASES) == 14
    assert MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED is False
    assert MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED is True
    assert C3_CGROUP_CONTAINMENT_VERIFIED_IN_CLOUD is False
    ids = [c.case_id for c in HARNESS_CASES]
    assert ids == [f"T{i}" for i in range(1, 15)]
    # Containment PASS gate (design §8.4) cannot be claimed in Cloud.
    assert "T1" in cloud_na_case_ids()
    assert "T6" in cloud_na_case_ids()


def mini_pc_procedure_lines() -> tuple[str, ...]:
    """Owner-run MiniPC procedure outline (not executed by this PR)."""
    return (
        "1. Build/load collector image offline; pin sha256 in private schedule.",
        "2. Prepare scratch dirs (0700) for kis-state/md06-ro/md08-progress; never production mounts for destructive lock tests.",
        "3. Publish RO projection + linked observation into scratch; write ops-link.",
        "4. docker run --network=none with C4-B mount plan (unique --name + labels).",
        "5. Execute T1–T14; refuse containment PASS until T1–T6 and T7–T11 PASS.",
        "6. Confirm container absent (docker ps -a) and no orphan PIDs before PASS.",
        "7. Keep MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED until C4-C activation PR.",
        f"policy={HARNESS_POLICY} oneshot={POLICY_VERSION}",
    )


__all__ = (
    "HARNESS_CASES",
    "HARNESS_POLICY",
    "HarnessCase",
    "assert_harness_invariants",
    "cloud_na_case_ids",
    "cloud_pass_case_ids",
    "harness_matrix",
    "mini_pc_procedure_lines",
)
