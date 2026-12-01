"""Hard CI gate proving the PostgreSQL integration suite really executed.

C-6/C-6.1: a green CI badge is not evidence. This gate fails unless ALL
of the following hold in the process that runs it:

1. ``embedded_postgres`` and ``psycopg`` are importable. Verification is
   unconditional — there is no environment variable, flag, or other
   runtime bypass. Tests inject a fake importer or dependency-check
   function directly into ``check_dependencies``/``main``; the production
   entry point (``python tools/postgres_ci_gate.py``) always verifies.
2. The integration selection exists and collects at least one test.
3. Every expected node ID in ``EXPECTED_NODE_IDS`` (the reviewed
   manifest) is collected AND executed successfully. Deleting, renaming
   or deselecting a required test fails the gate; adding new tests is
   free and does not weaken the contract for existing entries.
4. The integration run exits 0 (no failures, no errors).
5. Zero tests were skipped — ``importorskip``/``skip`` can never satisfy
   this gate silently.

The gate is intentionally independent of the unit-test step: the workflow
runs unit tests with ``--ignore=tests/test_postgres_coordinator.py`` and
runs this script as a separate step. Local development never sets any
gate environment and does not require PostgreSQL unless this script is
invoked directly.

Manifest maintenance: update ``EXPECTED_NODE_IDS`` deliberately when a
required test is added, removed or renamed. Generate the current list
with ``pytest --collect-only -q tests/test_postgres_coordinator.py``.

Exit codes: 0 = gate passed; non-zero = gate failed (with a reason on
stderr/stdout). No network, no credentials, no database service other
than the isolated embedded server the suite itself starts.
"""
from __future__ import annotations

import argparse
import importlib
import sys
from pathlib import Path
from typing import Any, Callable, Iterable

import pytest

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SELECTION = ROOT / "tests" / "test_postgres_coordinator.py"
REQUIRED_DEPENDENCIES = ("embedded_postgres", "psycopg")

# ---------------------------------------------------------------------------
# Expected PostgreSQL coordinator test manifest (C-6.1).
#
# Every entry below must be collected AND pass for the gate to go green.
# Update this list deliberately when tests are added, removed or renamed —
# the diff is the review artifact. New tests may be added freely: the gate
# only requires that these entries exist (subset check), so adding a test
# never breaks CI, while deleting or renaming one without updating this
# manifest always does.
#
# Generate/refresh with:
#   pytest --collect-only -q tests/test_postgres_coordinator.py
# ---------------------------------------------------------------------------
EXPECTED_NODE_IDS: tuple[str, ...] = (
    "tests/test_postgres_coordinator.py::test_schema_probe_is_read_only_and_hosted_gate_stays_closed",
    "tests/test_postgres_coordinator.py::test_schema_probe_rejects_runtime_role_missing_table_grants",
    "tests/test_postgres_coordinator.py::test_schema_probe_rejects_superuser_runtime_role",
    "tests/test_postgres_coordinator.py::test_runtime_role_has_no_ddl_delete_or_audit_rewrite_privilege",
    "tests/test_postgres_coordinator.py::test_missing_schema_never_migrates_itself",
    "tests/test_postgres_coordinator.py::test_duplicate_submission_is_one_atomic_mission_and_queue_row",
    "tests/test_postgres_coordinator.py::test_approval_proposal_can_be_created_atomically_with_submission",
    "tests/test_postgres_coordinator.py::test_competing_workers_claim_each_item_once_with_fenced_generation",
    "tests/test_postgres_coordinator.py::test_crash_rollback_releases_row_lock_without_unconditional_delete",
    "tests/test_postgres_coordinator.py::test_reaper_fences_stale_worker_but_never_requeues_automatically",
    "tests/test_postgres_coordinator.py::test_approval_requires_pending_decision_token_and_atomic_one_time_activation",
    "tests/test_postgres_coordinator.py::test_expired_or_rejected_approval_cannot_activate",
    "tests/test_postgres_coordinator.py::test_checkpoints_are_claim_fenced_attempt_scoped_and_monotonic",
    "tests/test_postgres_coordinator.py::test_postgres_checkpoint_store_matches_execution_engine_contract",
    "tests/test_postgres_coordinator.py::test_postgres_execution_audit_store_is_hash_chained_and_claim_fenced",
    "tests/test_postgres_coordinator.py::test_postgres_mission_runner_executes_read_only_flow_end_to_end",
    "tests/test_postgres_coordinator.py::test_postgres_mission_runner_heartbeats_during_long_execution",
    "tests/test_postgres_coordinator.py::test_postgres_mission_runner_does_not_commit_after_heartbeat_loss",
    "tests/test_postgres_coordinator.py::test_postgres_mission_runner_rejects_network_and_write_plans_before_submission",
    "tests/test_postgres_coordinator.py::test_postgres_mission_runner_idempotency_key_cannot_change_task",
    "tests/test_postgres_coordinator.py::test_failed_local_read_never_creates_verified_memory",
    "tests/test_postgres_coordinator.py::test_postgres_mission_runner_refuses_hosted_runtime_without_mutating_state",
    "tests/test_postgres_coordinator.py::test_run_journal_is_claim_fenced_idempotent_and_readable",
    "tests/test_postgres_coordinator.py::test_output_memory_and_terminal_audit_are_atomic_on_real_postgres",
    "tests/test_postgres_coordinator.py::test_verified_read_requires_evidence_and_memory_is_attempt_scoped",
    "tests/test_postgres_coordinator.py::test_audit_event_idempotency_chain_and_namespace_isolation",
    "tests/test_postgres_coordinator.py::test_lost_commit_ack_reconciles_by_stable_identity_without_replay",
    "tests/test_postgres_coordinator.py::test_concurrent_audit_appends_have_one_verifiable_order",
    "tests/test_postgres_coordinator.py::test_lost_queue_claim_ack_never_grants_a_second_worker",
    "tests/test_postgres_coordinator.py::test_database_disconnect_before_commit_rolls_back_no_local_fallback",
    "tests/test_postgres_coordinator.py::test_uncertain_approval_commit_still_enqueues_once",
    "tests/test_postgres_coordinator.py::test_coordinator_list_returns_durable_mission_metadata",
    "tests/test_postgres_coordinator.py::test_cancel_pending_mission_updates_queue_mission_and_audit_atomically",
    "tests/test_postgres_coordinator.py::test_running_mission_cannot_be_cancelled_as_if_worker_stopped",
    "tests/test_postgres_coordinator.py::test_pending_approval_list_and_rejection_use_database_state",
    "tests/test_postgres_coordinator.py::test_hosted_postgres_facade_runs_read_only_mission_via_database",
    "tests/test_postgres_coordinator.py::test_hosted_postgres_facade_rejects_non_read_only_plan",
    "tests/test_postgres_coordinator.py::test_hosted_postgres_http_routes_use_only_coordinated_state",
)


class GateError(RuntimeError):
    """A gate condition was not met."""


def check_dependencies(importer: Callable[[str], Any] = importlib.import_module) -> None:
    """Fail when a required PostgreSQL dependency cannot be imported.

    A missing dependency must fail the gate — never skip the suite.
    Verification is unconditional: no environment variable or runtime
    flag can disable it. Tests substitute the importer directly.
    """
    for module_name in REQUIRED_DEPENDENCIES:
        try:
            importer(module_name)
        except Exception as exc:  # noqa: BLE001 - any import failure is fatal
            raise GateError(
                f"missing PostgreSQL dependency {module_name!r}: {type(exc).__name__}: {exc}"
            ) from exc


def check_selection(path: Path) -> None:
    """Fail when the integration selection does not exist."""
    if not path.is_file():
        raise GateError(f"PostgreSQL integration selection not found: {path}")


class _GatePlugin:
    """Collects per-test outcomes from an in-process pytest run."""

    def __init__(self) -> None:
        self.collected = 0
        self.passed = 0
        self.skipped: list[str] = []
        self.node_ids: list[str] = []
        self.passed_ids: set[str] = set()

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.node_ids = [item.nodeid for item in session.items]
        self.collected = len(self.node_ids)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item: pytest.Item, call: pytest.CallInfo):
        outcome = yield
        report = outcome.get_result()
        if report.skipped:
            self.skipped.append(item.nodeid)
        elif report.when == "call" and report.passed:
            self.passed += 1
            self.passed_ids.add(item.nodeid)


def run_integration(path: Path) -> tuple[int, _GatePlugin]:
    """Run the integration selection in-process and return (exit_code, plugin)."""
    plugin = _GatePlugin()
    exit_code = pytest.main(
        [
            str(path),
            "-q",
            "--tb=short",
            "-p",
            "no:cacheprovider",
        ],
        plugins=[plugin],
    )
    return int(exit_code), plugin


def enforce(
    exit_code: int,
    plugin: _GatePlugin,
    expected_node_ids: Iterable[str] = (),
) -> str:
    """Apply the gate rules; return an evidence line or raise GateError."""
    expected = tuple(expected_node_ids)
    collected_set = set(plugin.node_ids)
    missing = [nid for nid in expected if nid not in collected_set]
    not_passed = [
        nid for nid in expected if nid in collected_set and nid not in plugin.passed_ids
    ]
    problems: list[str] = []
    if plugin.collected == 0:
        problems.append("integration suite collected 0 tests")
    if missing:
        shown = ", ".join(missing[:5])
        problems.append(f"{len(missing)} required test(s) not collected: {shown}")
    if plugin.skipped:
        shown = ", ".join(plugin.skipped[:10])
        problems.append(f"{len(plugin.skipped)} unexpected skip(s): {shown}")
    if not_passed:
        shown = ", ".join(not_passed[:5])
        problems.append(
            f"{len(not_passed)} required test(s) collected but not passed: {shown}"
        )
    if exit_code != 0:
        problems.append(f"pytest exited with code {exit_code}")
    if problems:
        raise GateError("PostgreSQL integration gate failed — " + "; ".join(problems))
    if plugin.passed == 0:
        raise GateError("PostgreSQL integration gate failed — 0 tests passed")
    evidence = (
        "PostgreSQL integration gate PASSED: "
        f"collected={plugin.collected} passed={plugin.passed} skipped=0 exit={exit_code}"
    )
    if expected:
        evidence += f" required={len(expected)}/{len(expected)}"
    return evidence


def main(
    argv: list[str] | None = None,
    importer: Callable[[str], Any] = importlib.import_module,
    expected_node_ids: tuple[str, ...] | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_SELECTION,
        help="integration test selection (default: the real coordinator suite)",
    )
    args = parser.parse_args(argv)
    # ``None`` (the production path) always enforces the reviewed manifest.
    # Tests pass an explicit tuple — the sanctioned injection seam.
    expected: tuple[str, ...] = (
        EXPECTED_NODE_IDS if expected_node_ids is None else tuple(expected_node_ids)
    )
    try:
        check_dependencies(importer)
        path = args.path if args.path.is_absolute() else (ROOT / args.path)
        check_selection(path)
        exit_code, plugin = run_integration(path)
        evidence = enforce(exit_code, plugin, expected)
    except GateError as exc:
        print(f"POSTGRES GATE: FAIL — {exc}", file=sys.stderr)
        return 1
    print(evidence)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
