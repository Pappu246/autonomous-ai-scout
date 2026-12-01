"""Regression tests for hourly Scout state read-back (C-1).

The hourly workflow must load previous persisted state from the
autonomous-scout-state branch, not from stale main state files.

All tests are hermetic: no live GitHub API calls. Workflow contract tests
assert on the YAML text (same pattern as test_workflow_security_contract.py);
behavioral tests simulate hydration with tmp_path fixtures and verify the
Scout code paths load the hydrated state.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from autonomous_agent import github_audit
from autonomous_agent.opportunity_history import load_history, update_history
from autonomous_agent.project_registry import build_project_registry
from autonomous_agent.state import StateStore

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "hourly-scout.yml"

# Explicit previous-state artifacts hydrated from the state branch.
HYDRATED_FILES = [
    "state/scout_state.json",
    "state/project_registry.json",
    "state/project_profiles.json",
    "state/project_intelligence.json",
    "state/opportunity_history.json",
    "state/project_audit_cursor.json",
    "state/project_audit_failures.json",
]

# Artifacts uploaded by the scout job and published to the state branch.
PERSISTED_FILES = [
    "state/latest_report.md",
    "state/scout_state.json",
    "state/project_registry.json",
    "state/project_profiles.json",
    "state/project_intelligence.json",
    "state/opportunity_history.json",
    "state/project_audit_cursor.json",
    "state/project_audit_failures.json",
]


def _workflow() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def _hydrate(state_branch_dir: Path, work_dir: Path) -> None:
    """Simulate the workflow hydration step (explicit copy, skip missing)."""
    for rel in HYDRATED_FILES:
        src = state_branch_dir / rel
        dst = work_dir / rel
        if src.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())


def _validate_hydrated_json(work_dir: Path) -> None:
    """Simulate the workflow JSON validation (must fail on malformed JSON)."""
    required = [
        "state/scout_state.json",
        "state/project_registry.json",
        "state/project_profiles.json",
        "state/project_intelligence.json",
        "state/opportunity_history.json",
    ]
    code = (
        "import json; "
        "[json.load(open(f)) for f in "
        f"{required!r}]"
    )
    subprocess.run([sys.executable, "-c", code], cwd=str(work_dir), check=True)


# ---------------------------------------------------------------------------
# Workflow contract: reads previous state from the state branch (bug repro)
# ---------------------------------------------------------------------------


def test_workflow_hydrates_previous_state_from_state_branch() -> None:
    """Reproduces C-1: old workflow had no state-branch hydration in scout job."""
    workflow = _workflow()
    assert "Checkout previous state branch" in workflow
    assert "ref: autonomous-scout-state" in workflow
    assert "path: scout-state-branch" in workflow
    assert "Hydrate previous state from state branch" in workflow
    for rel in HYDRATED_FILES:
        assert rel in workflow
    # Hydration must run before the Scout executes.
    assert workflow.index("Hydrate previous state from state branch") < workflow.index(
        "Run scout"
    )


def test_workflow_preserves_source_checkout_and_permissions() -> None:
    workflow = _workflow()
    # Source checkout stays on the execution SHA (not switched to state branch).
    assert 'expected="${{ github.sha }}"' in workflow
    assert 'test "$(git rev-parse HEAD)" = "$expected"' in workflow
    # Least-privilege + concurrency preserved.
    assert "permissions:\n  contents: read" in workflow
    assert "timeout-minutes: 15" in workflow
    assert "group: autonomous-ai-scout" in workflow
    assert "cancel-in-progress: false" in workflow
    # State-branch checkout must not persist credentials.
    assert workflow.count("persist-credentials: false") >= 2


def test_workflow_persists_opportunity_history() -> None:
    workflow = _workflow()
    # Upload + publish lists must include opportunity history so it accumulates.
    assert workflow.count("state/opportunity_history.json") >= 3
    # latest_report.md is output-only and must not be hydrated as previous state.
    hydrate_block = workflow.split("Hydrate previous state from state branch")[1].split(
        "Set up Python"
    )[0]
    assert "state/latest_report.md" not in hydrate_block


def test_workflow_validates_hydrated_json() -> None:
    workflow = _workflow()
    assert "json.load(open(f))" in workflow
    assert "malformed" in workflow.lower()


# ---------------------------------------------------------------------------
# Behavioral: hydrated state is what the Scout loads
# ---------------------------------------------------------------------------


def test_non_empty_registry_on_state_branch_is_loaded(tmp_path: Path) -> None:
    state_branch = tmp_path / "scout-state-branch"
    work = tmp_path / "work"
    registry = {
        "Pappu246/demo": {
            "full_name": "Pappu246/demo",
            "fingerprint": "known-good",
        }
    }
    (state_branch / "state").mkdir(parents=True)
    (state_branch / "state" / "project_registry.json").write_text(
        json.dumps(registry), encoding="utf-8"
    )
    # Stale main state (what the old workflow loaded).
    (work / "state").mkdir(parents=True)
    (work / "state" / "project_registry.json").write_text("{}", encoding="utf-8")

    _hydrate(state_branch, work)

    loaded = github_audit._load_state(work / "state" / "project_registry.json")
    assert loaded == registry


def test_previous_fingerprint_used_for_meaningful_change(tmp_path: Path) -> None:
    state_branch = tmp_path / "scout-state-branch"
    work = tmp_path / "work"
    (state_branch / "state").mkdir(parents=True)
    (state_branch / "state" / "scout_state.json").write_text(
        json.dumps({"fingerprint": "prev-fingerprint", "last_run": "2026-11-30T00:00:00+00:00"}),
        encoding="utf-8",
    )
    (work / "state").mkdir(parents=True)
    (work / "state" / "scout_state.json").write_text(
        json.dumps({"fingerprint": "stale-main-fingerprint"}), encoding="utf-8"
    )

    _hydrate(state_branch, work)

    previous = StateStore(work / "state" / "scout_state.json").load()
    assert previous["fingerprint"] == "prev-fingerprint"


def test_existing_opportunity_history_preserved_and_loaded(tmp_path: Path) -> None:
    state_branch = tmp_path / "scout-state-branch"
    work = tmp_path / "work"
    history = [
        {
            "timestamp": "2026-11-30T00:00:00+00:00",
            "opportunities": [{"title": "Build a free-model AI toolkit", "score": 45, "score_delta": 0}],
        }
    ]
    (state_branch / "state").mkdir(parents=True)
    (state_branch / "state" / "opportunity_history.json").write_text(
        json.dumps(history), encoding="utf-8"
    )
    (work / "state").mkdir(parents=True)
    (work / "state" / "opportunity_history.json").write_text("[]", encoding="utf-8")

    _hydrate(state_branch, work)

    loaded = load_history(work / "state" / "opportunity_history.json")
    assert loaded == history
    # Appending a new snapshot must keep the previous entry (accumulation).
    from autonomous_agent.models import Opportunity

    updated = update_history(
        work / "state" / "opportunity_history.json",
        [
            Opportunity(
                title="Build a free-model AI toolkit",
                description="test",
                score=50,
                next_step="test",
            )
        ],
    )
    assert len(updated) == 2
    assert updated[0]["timestamp"] == "2026-11-30T00:00:00+00:00"


def test_discovery_failure_preserves_hydrated_registry(
    monkeypatch, tmp_path: Path
) -> None:
    state_branch = tmp_path / "scout-state-branch"
    work = tmp_path / "work"
    registry = {
        "Pappu246/demo": {"full_name": "Pappu246/demo", "fingerprint": "known-good"}
    }
    (state_branch / "state").mkdir(parents=True)
    (state_branch / "state" / "project_registry.json").write_text(
        json.dumps(registry), encoding="utf-8"
    )
    (work / "state").mkdir(parents=True)
    (work / "state" / "project_registry.json").write_text("{}", encoding="utf-8")

    _hydrate(state_branch, work)

    monkeypatch.setattr(
        "autonomous_agent.project_registry.gh_get", lambda path, params=None: None
    )
    monkeypatch.delenv("SCOUT_GITHUB_READ_TOKEN", raising=False)
    previous = github_audit._load_state(work / "state" / "project_registry.json")
    projects, changes = build_project_registry("Pappu246", previous)
    assert projects == registry
    assert changes["new"] == [] and changes["changed"] == [] and changes["removed"] == []
    assert changes.get("discovery_status") in (None, "unavailable")


def test_missing_optional_state_files_do_not_crash(tmp_path: Path) -> None:
    state_branch = tmp_path / "scout-state-branch"
    work = tmp_path / "work"
    (state_branch / "state").mkdir(parents=True)
    # Only scout_state present; registry/profiles/intelligence/history/cursor missing.
    (state_branch / "state" / "scout_state.json").write_text(
        json.dumps({"fingerprint": "only-state"}), encoding="utf-8"
    )
    (work / "state").mkdir(parents=True)
    for name in [
        "scout_state.json",
        "project_registry.json",
        "project_profiles.json",
        "project_intelligence.json",
        "opportunity_history.json",
    ]:
        (work / "state" / name).write_text("{}", encoding="utf-8")

    _hydrate(state_branch, work)  # must not raise
    _validate_hydrated_json(work)  # must not raise (source versions remain valid)

    assert StateStore(work / "state" / "scout_state.json").load()["fingerprint"] == "only-state"
    assert github_audit._load_state(work / "state" / "project_registry.json") == {}


def test_malformed_hydrated_json_fails_visibly(tmp_path: Path) -> None:
    state_branch = tmp_path / "scout-state-branch"
    work = tmp_path / "work"
    (state_branch / "state").mkdir(parents=True)
    (state_branch / "state" / "project_registry.json").write_text(
        "{not valid json", encoding="utf-8"
    )
    (work / "state").mkdir(parents=True)
    for name in [
        "scout_state.json",
        "project_registry.json",
        "project_profiles.json",
        "project_intelligence.json",
        "opportunity_history.json",
    ]:
        (work / "state" / name).write_text("{}", encoding="utf-8")

    _hydrate(state_branch, work)

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json; json.load(open('state/project_registry.json'))",
        ],
        cwd=str(work),
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0


def test_newly_generated_state_files_are_persisted() -> None:
    workflow = _workflow()
    for rel in PERSISTED_FILES:
        assert rel in workflow
    # Publish loop copies from the artifact and pushes to the state branch.
    assert "refs/heads/autonomous-scout-state" in workflow
    assert "chore: update autonomous scout state" in workflow
