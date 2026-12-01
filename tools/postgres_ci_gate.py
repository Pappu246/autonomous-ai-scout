"""Hard CI gate proving the PostgreSQL integration suite really executed.

C-6: a green CI badge is not evidence. This gate fails unless ALL of the
following hold in the process that runs it:

1. ``embedded_postgres`` and ``psycopg`` are importable (missing dependency
   is a failure, never a skip).
2. The integration selection exists and collects at least one test.
3. The integration run exits 0 (no failures, no errors, no collection errors).
4. Zero tests were skipped — ``importorskip``/``skip`` can never satisfy
   this gate silently.

The gate is intentionally independent of the unit-test step: the workflow
runs unit tests with ``--ignore=tests/test_postgres_coordinator.py`` and
runs this script as a separate step. Local development never sets any
gate environment and does not require PostgreSQL unless this script is
invoked directly.

Exit codes: 0 = gate passed; non-zero = gate failed (with a reason on
stderr/stdout). No network, no credentials, no database service other than
the isolated embedded server the suite itself starts.
"""
from __future__ import annotations

import argparse
import importlib
import os
import sys
from pathlib import Path
from typing import Any, Callable

import pytest

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SELECTION = ROOT / "tests" / "test_postgres_coordinator.py"
REQUIRED_DEPENDENCIES = ("embedded_postgres", "psycopg")
# Test-only escape hatch so this script's own regression tests can exercise
# selection/skip/failure behaviour on machines without the embedded binary.
# CI never sets it; the workflow additionally hard-fails on the imports.
SKIP_DEPS_ENV = "SCOUT_PG_GATE_SKIP_DEPS"


class GateError(RuntimeError):
    """A gate condition was not met."""


def check_dependencies(importer: Callable[[str], Any] = importlib.import_module) -> None:
    """Fail when a required PostgreSQL dependency cannot be imported.

    A missing dependency must fail the gate — never skip the suite.
    """
    if os.getenv(SKIP_DEPS_ENV) == "1":
        return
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

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.collected = len(session.items)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item: pytest.Item, call: pytest.CallInfo):
        outcome = yield
        report = outcome.get_result()
        if report.skipped:
            self.skipped.append(item.nodeid)
        elif report.when == "call" and report.passed:
            self.passed += 1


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


def enforce(exit_code: int, plugin: _GatePlugin) -> str:
    """Apply the gate rules; return an evidence line or raise GateError."""
    problems: list[str] = []
    if plugin.collected == 0:
        problems.append("integration suite collected 0 tests")
    if plugin.skipped:
        shown = ", ".join(plugin.skipped[:10])
        problems.append(f"{len(plugin.skipped)} unexpected skip(s): {shown}")
    if exit_code != 0:
        problems.append(f"pytest exited with code {exit_code}")
    if problems:
        raise GateError("PostgreSQL integration gate failed — " + "; ".join(problems))
    if plugin.passed == 0:
        raise GateError("PostgreSQL integration gate failed — 0 tests passed")
    return (
        "PostgreSQL integration gate PASSED: "
        f"collected={plugin.collected} passed={plugin.passed} skipped=0 exit={exit_code}"
    )


def main(argv: list[str] | None = None, importer: Callable[[str], Any] = importlib.import_module) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_SELECTION,
        help="integration test selection (default: the real coordinator suite)",
    )
    args = parser.parse_args(argv)
    try:
        check_dependencies(importer)
        path = args.path if args.path.is_absolute() else (ROOT / args.path)
        check_selection(path)
        exit_code, plugin = run_integration(path)
        evidence = enforce(exit_code, plugin)
    except GateError as exc:
        print(f"POSTGRES GATE: FAIL — {exc}", file=sys.stderr)
        return 1
    print(evidence)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
