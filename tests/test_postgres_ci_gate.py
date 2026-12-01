"""C-6 regression tests for the PostgreSQL CI enforcement gate.

Proves the gate rejects missing dependencies, unavailable PostgreSQL,
empty selections and unexpected skips — and accepts only a genuine
successful execution. Behavioural tests run ``tools/postgres_ci_gate.py``
as a real subprocess against hermetic temporary test files; no live
GitHub, no credentials, and no fake proof of real PostgreSQL execution
(the real embedded-server proof is the gate's own CI run).
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GATE_PATH = ROOT / "tools" / "postgres_ci_gate.py"

_spec = importlib.util.spec_from_file_location("postgres_ci_gate", GATE_PATH)
assert _spec is not None and _spec.loader is not None
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)


def _run_gate(args: list[str]) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    # Behavioural tests target selection/skip/failure rules, not the
    # dependency import; keep them runnable on machines without the
    # embedded binary (local development must not require PostgreSQL).
    env[gate.SKIP_DEPS_ENV] = "1"
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    return subprocess.run(
        [sys.executable, str(GATE_PATH), *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(ROOT),
        timeout=180,
    )


def _write_test(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 1. Missing PostgreSQL dependency fails the gate
# ---------------------------------------------------------------------------


def test_missing_postgresql_dependency_fails_gate(monkeypatch):
    monkeypatch.delenv(gate.SKIP_DEPS_ENV, raising=False)

    def broken_importer(name: str):
        raise ModuleNotFoundError(f"blocked for test: {name}")

    with pytest.raises(gate.GateError, match="embedded_postgres"):
        gate.check_dependencies(importer=broken_importer)

    # main() must fail fast with a non-zero exit before running any tests.
    rc = gate.main(["--path", str(gate.DEFAULT_SELECTION)], importer=broken_importer)
    assert rc == 1


def test_missing_psql_driver_also_fails_gate(monkeypatch):
    monkeypatch.delenv(gate.SKIP_DEPS_ENV, raising=False)

    def importer(name: str):
        if name == "psycopg":
            raise ModuleNotFoundError("blocked for test")
        return object()

    with pytest.raises(gate.GateError, match="psycopg"):
        gate.check_dependencies(importer=importer)


# ---------------------------------------------------------------------------
# 2. PostgreSQL unavailable / not ready fails the gate
# ---------------------------------------------------------------------------


def test_postgres_not_ready_fails_gate(tmp_path: Path):
    # Mirrors the real fixture: a server that cannot start raises during
    # setup. The gate must propagate that as a hard failure.
    test_file = _write_test(
        tmp_path / "test_not_ready.py",
        "import pytest\n"
        "@pytest.fixture\n"
        "def postgres_dsn():\n"
        "    raise RuntimeError('server did not start: connection refused')\n"
        "def test_needs_server(postgres_dsn):\n"
        "    assert postgres_dsn\n",
    )
    result = _run_gate(["--path", str(test_file)])
    assert result.returncode != 0, result.stdout + result.stderr
    combined = result.stdout + result.stderr
    assert "gate failed" in combined.lower() or "POSTGRES GATE: FAIL" in combined


# ---------------------------------------------------------------------------
# 3. Zero collected integration tests fail the gate
# ---------------------------------------------------------------------------


def test_nonexistent_integration_selection_fails_gate(tmp_path: Path):
    result = _run_gate(["--path", str(tmp_path / "does_not_exist.py")])
    assert result.returncode != 0
    assert "not found" in (result.stdout + result.stderr)


def test_empty_integration_selection_fails_gate(tmp_path: Path):
    test_file = _write_test(tmp_path / "test_empty.py", "# no tests here\n")
    result = _run_gate(["--path", str(test_file)])
    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "collected 0 tests" in combined or "no tests ran" in combined.lower()


def test_enforce_rejects_zero_collection():
    plugin = gate._GatePlugin()
    with pytest.raises(gate.GateError, match="collected 0 tests"):
        gate.enforce(0, plugin)


# ---------------------------------------------------------------------------
# 4. Unexpected integration-test skips fail the gate
# ---------------------------------------------------------------------------


def test_unexpected_skip_fails_gate(tmp_path: Path):
    test_file = _write_test(
        tmp_path / "test_skippy.py",
        "import pytest\n"
        "def test_skipped():\n"
        "    pytest.skip('embedded postgres unavailable')\n",
    )
    result = _run_gate(["--path", str(test_file)])
    # pytest alone would exit 0 on a skipped test — the gate must not.
    combined = result.stdout + result.stderr
    assert result.returncode != 0, combined
    assert "skip" in combined.lower()
    assert "gate failed" in combined.lower() or "POSTGRES GATE: FAIL" in combined


def test_enforce_rejects_skips_even_with_zero_exit():
    plugin = gate._GatePlugin()
    plugin.collected = 1
    plugin.passed = 0
    plugin.skipped = ["tests/test_postgres_coordinator.py::test_x"]
    with pytest.raises(gate.GateError, match="unexpected skip"):
        gate.enforce(0, plugin)


def test_enforce_rejects_nonzero_pytest_exit():
    plugin = gate._GatePlugin()
    plugin.collected = 2
    plugin.passed = 1
    with pytest.raises(gate.GateError, match="exited with code 1"):
        gate.enforce(1, plugin)


# ---------------------------------------------------------------------------
# 5. A genuine successful execution passes
# ---------------------------------------------------------------------------


def test_genuine_successful_execution_passes_gate(tmp_path: Path):
    test_file = _write_test(
        tmp_path / "test_real_pass.py",
        "def test_one():\n"
        "    assert 1 + 1 == 2\n"
        "def test_two():\n"
        "    assert 'a' in 'abc'\n",
    )
    result = _run_gate(["--path", str(test_file)])
    assert result.returncode == 0, result.stdout + result.stderr
    assert "gate PASSED" in result.stdout
    assert "skipped=0" in result.stdout
    assert "collected=2" in result.stdout
    assert "passed=2" in result.stdout


# ---------------------------------------------------------------------------
# 6. Unit tests and the workflow remain unaffected / properly separated
# ---------------------------------------------------------------------------


def test_gate_module_import_has_no_side_effects():
    # Loading the module must not run pytest, touch the network, or require
    # gate environment variables.
    assert callable(gate.main)
    assert gate.DEFAULT_SELECTION.name == "test_postgres_coordinator.py"


def test_default_selection_is_the_real_coordinator_suite():
    # Tripwire: if the integration file is renamed or removed, both this
    # test and the CI gate fail rather than silently dropping coverage.
    assert gate.DEFAULT_SELECTION.is_file(), gate.DEFAULT_SELECTION
    assert gate.DEFAULT_SELECTION == ROOT / "tests" / "test_postgres_coordinator.py"


def test_enforce_accepts_genuine_success_without_any_environment(monkeypatch):
    monkeypatch.delenv(gate.SKIP_DEPS_ENV, raising=False)
    plugin = gate._GatePlugin()
    plugin.collected = 38
    plugin.passed = 38
    evidence = gate.enforce(0, plugin)
    assert "collected=38" in evidence
    assert "skipped=0" in evidence
    # Dependency check passes when the real packages are installed.
    if importlib.util.find_spec("embedded_postgres") is not None:
        gate.check_dependencies()


def test_ci_workflow_separates_unit_tests_from_postgresql_gate():
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    # Unit step excludes the integration file; the gate runs it exclusively.
    assert "pytest -q --ignore=tests/test_postgres_coordinator.py" in text
    assert "python tools/postgres_ci_gate.py" in text
    assert "PostgreSQL integration gate" in text
    # Dependency hard-fail exists both in Install and inside the gate step.
    assert text.count("import embedded_postgres, psycopg") >= 2
    # The old single flat step (which could pass via silent skips) is gone.
    assert "Test (including isolated real PostgreSQL coordinator)" not in text
    # Existing workflow contract invariants stay intact.
    assert "pytest -q" in text
    lowered = text.lower()
    assert "deploy" not in lowered
    assert "merge" not in lowered
