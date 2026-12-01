"""C-6/C-6.1 regression tests for the PostgreSQL CI enforcement gate.

Proves the gate rejects missing dependencies (with no environment bypass),
unavailable PostgreSQL, empty selections, unexpected skips, and deletion
or renaming of required tests from the expected-test manifest — and
accepts only a genuine successful execution including every required
test. Behavioural tests run ``tools/postgres_ci_gate.py``'s ``main`` as a
real subprocess against hermetic temporary test files, injecting a fake
importer directly (the sanctioned test seam; production always verifies
real dependencies). No live GitHub, no credentials, and no fake proof of
real PostgreSQL execution (the real embedded-server proof is the gate's
own CI run and the direct gate verification).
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


def _run_gate(
    args: list[str],
    *,
    expected: tuple[str, ...] | None = (),
    fake_deps: bool = True,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    """Run the gate in a subprocess.

    ``fake_deps=True`` injects a stub importer directly into ``main`` —
    the sanctioned test seam. The production CLI (``fake_deps=False``)
    always verifies real dependencies. ``expected=None`` exercises the
    production default (the module manifest); ``expected=()`` disables
    manifest requirements for behaviour-only fixtures.
    """
    env = dict(os.environ)
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    if extra_env:
        env.update(extra_env)
    if fake_deps:
        code = (
            "import importlib.util, sys\n"
            f"spec = importlib.util.spec_from_file_location('postgres_ci_gate', {str(GATE_PATH)!r})\n"
            "gate = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(gate)\n"
            "def _fake_importer(name):\n"
            "    return object()\n"
            f"sys.exit(gate.main({args!r}, importer=_fake_importer, expected_node_ids={expected!r}))\n"
        )
        cmd = [sys.executable, "-c", code]
    else:
        cmd = [sys.executable, str(GATE_PATH), *args]
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        env=env,
        cwd=str(ROOT),
        timeout=180,
    )


def _write_test(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    return path


def _collect_ids(path: Path) -> tuple[str, ...]:
    """Return the exact node IDs pytest collects for a test file."""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            str(path),
            "-p",
            "no:cacheprovider",
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        cwd=str(ROOT),
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return tuple(
        line.strip() for line in result.stdout.splitlines() if "::" in line
    )


# ---------------------------------------------------------------------------
# 1. Missing PostgreSQL dependency fails the gate (no bypass)
# ---------------------------------------------------------------------------


def test_missing_postgresql_dependency_fails_gate():
    def broken_importer(name: str):
        raise ModuleNotFoundError(f"blocked for test: {name}")

    with pytest.raises(gate.GateError, match="embedded_postgres"):
        gate.check_dependencies(importer=broken_importer)

    # main() must fail fast with a non-zero exit before running any tests.
    rc = gate.main(["--path", str(gate.DEFAULT_SELECTION)], importer=broken_importer)
    assert rc == 1


def test_missing_psql_driver_also_fails_gate():
    def importer(name: str):
        if name == "psycopg":
            raise ModuleNotFoundError("blocked for test")
        return object()

    with pytest.raises(gate.GateError, match="psycopg"):
        gate.check_dependencies(importer=importer)


def test_old_environment_variable_cannot_bypass_dependency_checks(monkeypatch):
    """C-6.1: SCOUT_PG_GATE_SKIP_DEPS must be gone and ineffective."""
    monkeypatch.setenv("SCOUT_PG_GATE_SKIP_DEPS", "1")

    def broken_importer(name: str):
        raise ModuleNotFoundError("blocked for test")

    # Even with the old variable set, an injected broken importer fails.
    with pytest.raises(gate.GateError, match="embedded_postgres"):
        gate.check_dependencies(importer=broken_importer)
    rc = gate.main(["--path", str(gate.DEFAULT_SELECTION)], importer=broken_importer)
    assert rc == 1

    # And the gate source contains no environment-based dependency bypass.
    source = GATE_PATH.read_text(encoding="utf-8")
    assert "SCOUT_PG_GATE_SKIP_DEPS" not in source
    assert "SKIP_DEPS" not in source
    assert "getenv" not in source


def test_cli_entrypoint_always_verifies_real_dependencies(tmp_path: Path):
    """Production CLI (no injection) fails when embedded_postgres is missing.

    Uses a PYTHONPATH shadow that raises on import — works whether or not
    the real package is installed, and touches no production infrastructure.
    """
    shadow = tmp_path / "shadow"
    shadow.mkdir()
    (shadow / "embedded_postgres.py").write_text(
        'raise ImportError("deliberately unavailable for gate test")\n',
        encoding="utf-8",
    )
    result = _run_gate(
        [],
        fake_deps=False,
        extra_env={"PYTHONPATH": str(shadow)},
    )
    assert result.returncode != 0, result.stdout + result.stderr
    combined = result.stdout + result.stderr
    assert "missing PostgreSQL dependency" in combined
    assert "embedded_postgres" in combined


def test_production_main_defaults_to_reviewed_manifest():
    """main() called without expected_node_ids enforces the module manifest."""
    # Inject a manifest entry that the selection cannot contain and call
    # main() the way production does (no expected_node_ids argument).
    code = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('postgres_ci_gate', {str(GATE_PATH)!r})\n"
        "gate = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(gate)\n"
        "def _fake_importer(name):\n"
        "    return object()\n"
        "gate.EXPECTED_NODE_IDS = ('nonexistent.py::test_ghost',)\n"
        "sys.exit(gate.main([], importer=_fake_importer))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        cwd=str(ROOT),
        timeout=180,
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "required test(s) not collected" in (result.stdout + result.stderr)
    assert "test_ghost" in (result.stdout + result.stderr)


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
# 6. Expected-test manifest (C-6.1): deletion / rename / addition
# ---------------------------------------------------------------------------


def _passing_suite(path: Path) -> Path:
    return _write_test(
        path,
        "def test_alpha():\n"
        "    assert True\n"
        "def test_beta():\n"
        "    assert True\n",
    )


def test_removing_required_test_fails_gate(tmp_path: Path):
    full = _passing_suite(tmp_path / "test_manifest_demo.py")
    required = _collect_ids(full)  # alpha + beta
    assert len(required) == 2

    # Delete one required test.
    _write_test(
        tmp_path / "test_manifest_demo.py",
        "def test_alpha():\n"
        "    assert True\n",
    )
    result = _run_gate(["--path", str(full)], expected=required)
    combined = result.stdout + result.stderr
    assert result.returncode != 0, combined
    assert "required test(s) not collected" in combined
    assert "test_beta" in combined


def test_renaming_required_test_without_manifest_update_fails_gate(tmp_path: Path):
    full = _passing_suite(tmp_path / "test_rename_demo.py")
    required = _collect_ids(full)
    assert len(required) == 2

    # Rename beta -> beta_renamed without touching the manifest.
    _write_test(
        tmp_path / "test_rename_demo.py",
        "def test_alpha():\n"
        "    assert True\n"
        "def test_beta_renamed():\n"
        "    assert True\n",
    )
    result = _run_gate(["--path", str(full)], expected=required)
    combined = result.stdout + result.stderr
    assert result.returncode != 0, combined
    assert "required test(s) not collected" in combined
    assert "test_beta" in combined


def test_adding_new_test_does_not_fail_gate(tmp_path: Path):
    test_file = _write_test(
        tmp_path / "test_add_demo.py",
        "def test_alpha():\n"
        "    assert True\n"
        "def test_beta():\n"
        "    assert True\n"
        "def test_newly_added():\n"
        "    assert True\n",
    )
    required = tuple(nid for nid in _collect_ids(test_file) if "alpha" in nid)
    assert len(required) == 1
    # Manifest requires only alpha; beta + newly_added run as free additions.
    result = _run_gate(["--path", str(test_file)], expected=required)
    combined = result.stdout + result.stderr
    assert result.returncode == 0, combined
    assert "gate PASSED" in result.stdout
    assert "required=1/1" in result.stdout


def test_all_expected_tests_collected_and_executed_pass(tmp_path: Path):
    test_file = _passing_suite(tmp_path / "test_all_expected.py")
    required = _collect_ids(test_file)
    assert len(required) == 2
    result = _run_gate(["--path", str(test_file)], expected=required)
    combined = result.stdout + result.stderr
    assert result.returncode == 0, combined
    assert "required=2/2" in result.stdout
    assert "collected=2" in result.stdout
    assert "passed=2" in result.stdout


def test_manifest_is_unique_and_well_formed():
    ids = gate.EXPECTED_NODE_IDS
    assert len(ids) > 0
    assert len(ids) == len(set(ids)), "duplicate manifest entries"
    prefix = "tests/test_postgres_coordinator.py::test_"
    for node_id in ids:
        assert node_id.startswith(prefix), node_id


def test_manifest_entries_all_exist_in_collection():
    """Static tripwire: every manifest entry still exists in the real suite.

    Catches deletion/rename drift without needing a PostgreSQL server.
    Adding new tests is allowed (subset check, not equality).
    """
    collected = set(_collect_ids(gate.DEFAULT_SELECTION))
    missing = set(gate.EXPECTED_NODE_IDS) - collected
    assert not missing, f"manifest entries missing from collection: {sorted(missing)}"


# ---------------------------------------------------------------------------
# 7. Unit tests and the workflow remain unaffected / properly separated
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


def test_enforce_accepts_genuine_success_without_any_environment():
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
