"""C-5 regression tests: audit cursor crash recovery (at-least-once semantics).

The durable rotation cursor must never advance past unfinished work. A crash
mid-batch or a failed repository audit leaves the cursor on the unfinished
repository so the next run retries it. Duplicate audits after a crash between
completion and cursor save are acceptable; silently skipped audits are not.

All GitHub API calls are mocked; cursor/profile/state paths are redirected to
tmp_path. No live tokens or network.
"""
from __future__ import annotations

import json
import pathlib

from autonomous_agent import github_audit


def _projects(count: int) -> dict:
    return {
        f"Pappu246/project-{index}": {
            "full_name": f"Pappu246/project-{index}",
            "fingerprint": f"fingerprint-{index}",
            "archived": False,
            "fork": False,
        }
        for index in range(count)
    }


def _setup(monkeypatch, tmp_path, projects, *, max_audits: int, cursor_raw: str | None = None, cursor_value: int | None = None):
    """Redirect all state paths, stub discovery, and prepare the cursor file."""
    registry_path = tmp_path / "registry.json"
    profiles_path = tmp_path / "profiles.json"
    intelligence_path = tmp_path / "intelligence.json"
    cursor_path = tmp_path / "cursor.json"
    # C-7: keep the failure ledger hermetic too — without this, entries from
    # earlier tests leak through the default state/ path into later tests.
    ledger_path = tmp_path / "failures.json"

    registry_path.write_text(json.dumps(projects), encoding="utf-8")
    # Pre-populate every profile so the profile-refresh candidate set is empty
    # and no profile-building code runs in these tests.
    profiles_path.write_text(json.dumps({name: {"fingerprint": "existing"} for name in projects}), encoding="utf-8")
    intelligence_path.write_text("{}", encoding="utf-8")
    if cursor_raw is not None:
        cursor_path.write_text(cursor_raw, encoding="utf-8")
    elif cursor_value is not None:
        cursor_path.write_text(json.dumps(cursor_value) + "\n", encoding="utf-8")

    monkeypatch.setattr(github_audit, "PROJECT_REGISTRY_PATH", registry_path)
    monkeypatch.setattr(github_audit, "PROJECT_PROFILES_PATH", profiles_path)
    monkeypatch.setattr(github_audit, "PROJECT_INTELLIGENCE_PATH", intelligence_path)
    monkeypatch.setattr(github_audit, "PROJECT_AUDIT_CURSOR_PATH", cursor_path)
    monkeypatch.setattr(github_audit, "PROJECT_AUDIT_FAILURES_PATH", ledger_path)
    monkeypatch.setenv("SCOUT_MAX_REPOSITORY_AUDITS", str(max_audits))
    monkeypatch.setattr(
        github_audit,
        "build_project_registry",
        lambda owner, old: (
            projects,
            {"new": [], "changed": [], "removed": [], "discovery_status": "complete"},
        ),
    )
    return cursor_path


def _read_cursor(cursor_path) -> int:
    return json.loads(cursor_path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1-2. Normal bounded rotation and wrap-around across consecutive runs
# ---------------------------------------------------------------------------


def test_normal_bounded_rotation_advances_cursor_per_success(monkeypatch, tmp_path):
    cursor_path = _setup(monkeypatch, tmp_path, _projects(5), max_audits=2, cursor_value=0)
    audited = []
    monkeypatch.setattr(github_audit, "audit_repository", lambda name: audited.append(name) or [])

    github_audit.audit_owner("Pappu246")
    assert audited == ["Pappu246/project-0", "Pappu246/project-1"]
    assert _read_cursor(cursor_path) == 2

    github_audit.audit_owner("Pappu246")
    assert audited[-2:] == ["Pappu246/project-2", "Pappu246/project-3"]
    assert _read_cursor(cursor_path) == 4


def test_rotation_wraps_across_four_consecutive_runs(monkeypatch, tmp_path):
    cursor_path = _setup(monkeypatch, tmp_path, _projects(5), max_audits=2, cursor_value=0)
    audited = []
    monkeypatch.setattr(github_audit, "audit_repository", lambda name: audited.append(name) or [])

    for _ in range(4):
        github_audit.audit_owner("Pappu246")

    # Two full passes over 5 projects with batches of 2: every repository is
    # audited in the first three runs, then the rotation wraps.
    assert audited == [
        "Pappu246/project-0", "Pappu246/project-1",
        "Pappu246/project-2", "Pappu246/project-3",
        "Pappu246/project-4", "Pappu246/project-0",
        "Pappu246/project-1", "Pappu246/project-2",
    ]
    assert _read_cursor(cursor_path) == 3
    assert 0 <= _read_cursor(cursor_path) < 5


# ---------------------------------------------------------------------------
# 3-4. Crash during the first / second selected repository
# ---------------------------------------------------------------------------


def test_crash_during_first_selected_repository_keeps_cursor(monkeypatch, tmp_path):
    cursor_path = _setup(monkeypatch, tmp_path, _projects(3), max_audits=2, cursor_value=0)

    def crashing_audit(name):
        raise RuntimeError("simulated crash during first audit")

    monkeypatch.setattr(github_audit, "audit_repository", crashing_audit)

    findings = github_audit.audit_owner("Pappu246")

    # The cursor must not move: the first repository never completed.
    assert _read_cursor(cursor_path) == 0
    assert any(f["title"] == "Repository audit failed" for f in findings)


def test_crash_during_second_selected_repository_persists_first_success(monkeypatch, tmp_path):
    cursor_path = _setup(monkeypatch, tmp_path, _projects(3), max_audits=3, cursor_value=0)
    calls = []

    def crashing_audit(name):
        calls.append(name)
        if len(calls) == 2:
            raise RuntimeError("simulated crash during second audit")
        return []

    monkeypatch.setattr(github_audit, "audit_repository", crashing_audit)

    findings = github_audit.audit_owner("Pappu246")

    # First success is persisted; the crashed repository is not passed.
    assert calls == ["Pappu246/project-0", "Pappu246/project-1"]
    assert _read_cursor(cursor_path) == 1
    assert any(f["title"] == "Repository audit failed" for f in findings)


# ---------------------------------------------------------------------------
# 5-6. Failed audits are not marked complete; successes are not lost
# ---------------------------------------------------------------------------


def test_failed_repository_audit_does_not_get_marked_complete(monkeypatch, tmp_path):
    cursor_path = _setup(monkeypatch, tmp_path, _projects(3), max_audits=3, cursor_value=0)

    def failing_audit(name):
        if name == "Pappu246/project-1":
            # Mirrors audit_repository's read-failure output.
            return [{
                "severity": "warning",
                "title": "Repository could not be read",
                "detail": name,
                "recommendation": "Check repository visibility/token access.",
                "audit_failed": True,
            }]
        return []

    monkeypatch.setattr(github_audit, "audit_repository", failing_audit)

    findings = github_audit.audit_owner("Pappu246")

    # The failed audit's warning is visible and the cursor stops on it:
    # a failure converted to a warning never counts as a success.
    assert any(f["title"] == "Repository could not be read" for f in findings)
    assert _read_cursor(cursor_path) == 1


def test_successful_audits_before_failure_are_not_lost(monkeypatch, tmp_path):
    cursor_path = _setup(monkeypatch, tmp_path, _projects(4), max_audits=4, cursor_value=0)
    calls = []

    def failing_audit(name):
        calls.append(name)
        if len(calls) == 3:
            raise RuntimeError("boom at third repository")
        return []

    monkeypatch.setattr(github_audit, "audit_repository", failing_audit)

    github_audit.audit_owner("Pappu246")

    # Repositories 0 and 1 completed and their progress is durable.
    assert _read_cursor(cursor_path) == 2
    assert calls == ["Pappu246/project-0", "Pappu246/project-1", "Pappu246/project-2"]


# ---------------------------------------------------------------------------
# 7-8. Discovery unavailable / empty inventory leave the cursor valid
# ---------------------------------------------------------------------------


def test_discovery_unavailable_leaves_cursor_unchanged(monkeypatch, tmp_path):
    cursor_path = _setup(monkeypatch, tmp_path, _projects(3), max_audits=2, cursor_value=3)
    audited = []
    monkeypatch.setattr(github_audit, "audit_repository", lambda name: audited.append(name) or [])
    monkeypatch.setattr(
        github_audit,
        "build_project_registry",
        lambda owner, old: (
            _projects(3),
            {"new": [], "changed": [], "removed": [], "discovery_status": "unavailable"},
        ),
    )

    github_audit.audit_owner("Pappu246")

    assert audited == []
    assert _read_cursor(cursor_path) == 3


def test_empty_inventory_leaves_cursor_valid(monkeypatch, tmp_path):
    cursor_path = _setup(monkeypatch, tmp_path, {}, max_audits=2, cursor_value=3)

    github_audit.audit_owner("Pappu246")

    # Cursor artifact still exists and stays a valid non-negative integer.
    assert cursor_path.exists()
    value = _read_cursor(cursor_path)
    assert isinstance(value, int) and value >= 0
    assert value == 3


# ---------------------------------------------------------------------------
# 9-10. Corrupt cursor and cursor beyond inventory length
# ---------------------------------------------------------------------------


def test_corrupt_cursor_file_is_handled_safely(monkeypatch, tmp_path):
    cursor_path = _setup(monkeypatch, tmp_path, _projects(3), max_audits=2, cursor_raw="{not valid json")
    audited = []
    monkeypatch.setattr(github_audit, "audit_repository", lambda name: audited.append(name) or [])

    github_audit.audit_owner("Pappu246")

    # Corrupt cursor falls back to 0; the run succeeds and repairs the file.
    assert audited[0] == "Pappu246/project-0"
    value = _read_cursor(cursor_path)
    assert isinstance(value, int) and 0 <= value < 3


def test_cursor_beyond_inventory_length_is_normalized(monkeypatch, tmp_path):
    cursor_path = _setup(monkeypatch, tmp_path, _projects(5), max_audits=1, cursor_value=7)
    audited = []
    monkeypatch.setattr(github_audit, "audit_repository", lambda name: audited.append(name) or [])

    github_audit.audit_owner("Pappu246")

    # 7 % 5 == 2: rotation resumes at the normalized index...
    assert audited == ["Pappu246/project-2"]
    # ...and the persisted cursor is normalized below the inventory length.
    assert _read_cursor(cursor_path) == 3


# ---------------------------------------------------------------------------
# 11. Fork/archived/excluded repositories do not shift rotation indexes
# ---------------------------------------------------------------------------


def test_fork_archived_excluded_do_not_affect_rotation(monkeypatch, tmp_path):
    projects = _projects(5)
    projects["Pappu246/project-1"]["fork"] = True
    projects["Pappu246/project-2"]["archived"] = True
    cursor_path = _setup(monkeypatch, tmp_path, projects, max_audits=1, cursor_value=0)
    audited = []
    monkeypatch.setattr(github_audit, "audit_repository", lambda name: audited.append(name) or [])

    # Eligible is [project-0, project-4]; project-3 is excluded by the caller.
    github_audit.audit_owner("Pappu246", exclude={"Pappu246/project-3"})
    github_audit.audit_owner("Pappu246", exclude={"Pappu246/project-3"})
    github_audit.audit_owner("Pappu246", exclude={"Pappu246/project-3"})

    assert audited == [
        "Pappu246/project-0",
        "Pappu246/project-4",
        "Pappu246/project-0",
    ]
    assert "Pappu246/project-1" not in audited  # fork
    assert "Pappu246/project-2" not in audited  # archived
    assert "Pappu246/project-3" not in audited  # excluded
    # Rotation indexes only the eligible list [project-0, project-4]:
    # three runs of batch 1 cycle 0 -> 1 -> 0 -> 1.
    assert _read_cursor(cursor_path) == 1


# ---------------------------------------------------------------------------
# 12. A subsequent run retries unfinished work
# ---------------------------------------------------------------------------


def test_subsequent_run_retries_unfinished_work(monkeypatch, tmp_path):
    cursor_path = _setup(monkeypatch, tmp_path, _projects(4), max_audits=2, cursor_value=0)
    first_run_calls = []

    def flaky_audit(name):
        first_run_calls.append(name)
        if len(first_run_calls) == 2:
            raise RuntimeError("transient failure on second repository")
        return []

    monkeypatch.setattr(github_audit, "audit_repository", flaky_audit)
    github_audit.audit_owner("Pappu246")
    assert _read_cursor(cursor_path) == 1

    # Second run: audits recover; rotation resumes at the unfinished repository.
    second_run_calls = []
    monkeypatch.setattr(
        github_audit, "audit_repository", lambda name: second_run_calls.append(name) or []
    )
    github_audit.audit_owner("Pappu246")

    assert second_run_calls[0] == "Pappu246/project-1"
    assert second_run_calls == ["Pappu246/project-1", "Pappu246/project-2"]
    assert _read_cursor(cursor_path) == 3


# ---------------------------------------------------------------------------
# 13. Cursor persistence is atomic (write-to-temp, then replace)
# ---------------------------------------------------------------------------


def test_cursor_persistence_is_atomic(monkeypatch, tmp_path):
    cursor_path = _setup(monkeypatch, tmp_path, _projects(3), max_audits=1, cursor_value=0)
    monkeypatch.setattr(github_audit, "audit_repository", lambda name: [])

    replacements = []
    original_replace = pathlib.Path.replace

    def spying_replace(self, target):
        replacements.append((pathlib.Path(self).name, pathlib.Path(target).name))
        return original_replace(self, target)

    monkeypatch.setattr(pathlib.Path, "replace", spying_replace)

    github_audit.audit_owner("Pappu246")

    # The cursor is published via a same-directory temp file + atomic replace.
    assert any(
        src.endswith(".tmp") and dst == cursor_path.name
        for src, dst in replacements
    ), f"cursor not written via atomic replace: {replacements}"
    # No temp residue remains and the final file is a valid integer.
    assert not cursor_path.with_suffix(".tmp").exists()
    value = _read_cursor(cursor_path)
    assert isinstance(value, int) and value == 1
