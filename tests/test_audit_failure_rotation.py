"""C-7 regression tests: failure-aware fair audit rotation.

A persistently failing repository must never starve the rest of the
rotation (the original bug), must never be recorded as successfully
audited, and must receive bounded exponential backoff instead of being
retried every run. All GitHub API calls are mocked; state paths are
redirected to tmp_path; clocks are injected. No live tokens or network.

The file also reproduces the original starvation bug against a pinned
copy of the pre-C-7 selection logic (legacy semantics), proving the new
implementation fixes it.
"""
from __future__ import annotations

import json
import pathlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

from autonomous_agent import github_audit

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "hourly-scout.yml"
FAILURES_REL = "state/project_audit_failures.json"

NOW = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)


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


def _setup(
    monkeypatch,
    tmp_path,
    projects,
    *,
    max_audits: int = 50,
    cursor_value: int = 0,
    ledger_raw: str | None = None,
):
    """Redirect all state paths, stub discovery, prepare cursor/ledger files."""
    registry_path = tmp_path / "registry.json"
    profiles_path = tmp_path / "profiles.json"
    intelligence_path = tmp_path / "intelligence.json"
    cursor_path = tmp_path / "cursor.json"
    ledger_path = tmp_path / "failures.json"

    registry_path.write_text(json.dumps(projects), encoding="utf-8")
    profiles_path.write_text(
        json.dumps({name: {"fingerprint": "existing"} for name in projects}),
        encoding="utf-8",
    )
    intelligence_path.write_text("{}", encoding="utf-8")
    cursor_path.write_text(json.dumps(cursor_value) + "\n", encoding="utf-8")
    if ledger_raw is not None:
        ledger_path.write_text(ledger_raw, encoding="utf-8")

    monkeypatch.setattr(github_audit, "PROJECT_REGISTRY_PATH", registry_path)
    monkeypatch.setattr(github_audit, "PROJECT_PROFILES_PATH", profiles_path)
    monkeypatch.setattr(github_audit, "PROJECT_INTELLIGENCE_PATH", intelligence_path)
    monkeypatch.setattr(github_audit, "PROJECT_AUDIT_CURSOR_PATH", cursor_path)
    monkeypatch.setattr(github_audit, "PROJECT_AUDIT_FAILURES_PATH", ledger_path)
    monkeypatch.setenv("SCOUT_MAX_REPOSITORY_AUDITS", str(max_audits))
    monkeypatch.delenv("SCOUT_AUDIT_FAILURE_BACKOFF_THRESHOLD", raising=False)
    monkeypatch.delenv("SCOUT_AUDIT_BACKOFF_BASE_SECONDS", raising=False)
    monkeypatch.delenv("SCOUT_AUDIT_BACKOFF_MAX_SECONDS", raising=False)
    monkeypatch.setattr(
        github_audit,
        "build_project_registry",
        lambda owner, old: (
            projects,
            {"new": [], "changed": [], "removed": [], "discovery_status": "complete"},
        ),
    )
    return {"cursor": cursor_path, "ledger": ledger_path, "registry": registry_path}


def _read_cursor(path) -> int:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_ledger(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _ledger_repo(path, name) -> dict | None:
    return _read_ledger(path)["repositories"].get(name)


def _audit_stub(monkeypatch, fail: set[str] | None = None, raise_exc: set[str] | None = None):
    """Record audit attempts; fail = read-failure finding; raise = exception."""
    fail = fail or set()
    raise_exc = raise_exc or set()
    calls: list[str] = []

    def stub(name: str):
        calls.append(name)
        if name in raise_exc:
            raise RuntimeError(f"simulated crash during audit of {name}")
        if name in fail:
            return [{
                "severity": "warning",
                "title": "Repository could not be read",
                "detail": name,
                "recommendation": "Check repository visibility/token access.",
                "audit_failed": True,
            }]
        return []

    monkeypatch.setattr(github_audit, "audit_repository", stub)
    return calls


# ---------------------------------------------------------------------------
# 1. Normal successful bounded rotation (no ledger churn)
# ---------------------------------------------------------------------------


def test_normal_successful_bounded_rotation(monkeypatch, tmp_path):
    paths = _setup(monkeypatch, tmp_path, _projects(5), max_audits=2, cursor_value=0)
    calls = _audit_stub(monkeypatch)

    github_audit.audit_owner("Pappu246", now=NOW)
    assert calls == ["Pappu246/project-0", "Pappu246/project-1"]
    assert _read_cursor(paths["cursor"]) == 2

    github_audit.audit_owner("Pappu246", now=NOW)
    assert calls[-2:] == ["Pappu246/project-2", "Pappu246/project-3"]
    assert _read_cursor(paths["cursor"]) == 4

    # No failures: the ledger is never gratuitously created.
    assert not paths["ledger"].exists()


# ---------------------------------------------------------------------------
# 2. The original starvation bug: legacy repro + fixed behaviour
# ---------------------------------------------------------------------------


def _legacy_rotation(eligible, *, cursor, max_audits, audit_fn):
    """Pre-C-7 selection logic (C-5-era), pinned verbatim for the repro.

    Stop at the first failure; the cursor never advances past it — so a
    persistently failing repository at the cursor position starves every
    repository after it in the rotation forever.
    """
    start = cursor % len(eligible)
    count = min(max_audits, len(eligible))
    selected = [eligible[(start + offset) % len(eligible)] for offset in range(count)]
    cursor_state = cursor
    succeeded: list[str] = []
    for offset, name in enumerate(selected):
        try:
            findings = audit_fn(name)
        except Exception:  # noqa: BLE001 - legacy behaviour: stop
            break
        if any(f.get("audit_failed") for f in findings):
            break
        succeeded.append(name)
        cursor_state = (start + offset + 1) % len(eligible)
    return succeeded, cursor_state


def test_original_starvation_bug_reproduced_against_legacy_selection():
    eligible = [f"Pappu246/project-{i}" for i in range(5)]

    def always_failing_audit(name: str):
        if name == "Pappu246/project-0":
            raise RuntimeError("persistent failure")
        return []

    # Legacy: 10 runs, project-0 always fails first -> everyone else starves.
    cursor = 0
    legacy_audited: list[str] = []
    for _ in range(10):
        succeeded, cursor = _legacy_rotation(
            eligible, cursor=cursor, max_audits=5, audit_fn=always_failing_audit
        )
        legacy_audited.extend(succeeded)
    assert legacy_audited == [], (
        "legacy implementation should starve every repository after the failing one"
    )
    assert "Pappu246/project-4" not in legacy_audited

    # The fixed behaviour against the same scenario is proven by
    # test_persistently_failing_repository_does_not_starve_others below.


def test_persistently_failing_repository_does_not_starve_others(monkeypatch, tmp_path):
    paths = _setup(monkeypatch, tmp_path, _projects(5), max_audits=50, cursor_value=0)
    calls = _audit_stub(monkeypatch, raise_exc={"Pappu246/project-0"})

    # Run 1: first failure stops the rotation (C-5 semantics).
    github_audit.audit_owner("Pappu246", now=NOW)
    assert calls == ["Pappu246/project-0"]
    assert _read_cursor(paths["cursor"]) == 0
    entry = _ledger_repo(paths["ledger"], "Pappu246/project-0")
    assert entry["consecutive_failures"] == 1
    assert entry["next_retry_at"] is None  # below threshold: no backoff yet

    # Run 2: second failure activates backoff and the walk CONTINUES —
    # every other repository is audited in this very run.
    calls.clear()
    github_audit.audit_owner("Pappu246", now=NOW)
    assert "Pappu246/project-0" in calls  # honest retry while not in backoff
    for index in range(1, 5):
        assert f"Pappu246/project-{index}" in calls, "starvation not fixed"
    entry = _ledger_repo(paths["ledger"], "Pappu246/project-0")
    assert entry["consecutive_failures"] == 2
    assert entry["next_retry_at"] == (NOW + timedelta(seconds=3600)).isoformat()

    # Run 3 (still before next_retry_at): the failing repo is skipped and
    # the others keep rotating.
    calls.clear()
    github_audit.audit_owner("Pappu246", now=NOW)
    assert "Pappu246/project-0" not in calls
    assert calls == [
        "Pappu246/project-1",
        "Pappu246/project-2",
        "Pappu246/project-3",
        "Pappu246/project-4",
    ]
    # Never marked successful: the failure entry is intact.
    entry = _ledger_repo(paths["ledger"], "Pappu246/project-0")
    assert entry["consecutive_failures"] == 2
    assert entry["failure_category"] == "exception"


# ---------------------------------------------------------------------------
# 3. Transient failure followed by successful retry
# ---------------------------------------------------------------------------


def test_transient_failure_then_successful_retry(monkeypatch, tmp_path):
    paths = _setup(monkeypatch, tmp_path, _projects(4), max_audits=4, cursor_value=0)
    calls = _audit_stub(monkeypatch, raise_exc={"Pappu246/project-1"})

    github_audit.audit_owner("Pappu246", now=NOW)
    assert _read_cursor(paths["cursor"]) == 1  # stopped on the failure
    assert _ledger_repo(paths["ledger"], "Pappu246/project-1")["consecutive_failures"] == 1

    # Next run: the failed repo is retried FIRST (no backoff below threshold)
    # and succeeds -> failure state cleared but honest history kept.
    monkeypatch.setattr(github_audit, "audit_repository", lambda name: calls.append(name) or [])
    calls.clear()
    github_audit.audit_owner("Pappu246", now=NOW)
    assert calls[0] == "Pappu246/project-1"
    entry = _ledger_repo(paths["ledger"], "Pappu246/project-1")
    assert entry["consecutive_failures"] == 0
    assert entry["next_retry_at"] is None
    assert entry["failure_category"] is None
    assert entry["failure_message"] is None
    assert entry["last_success_at"] == NOW.isoformat()
    # Full circle from start=1 over 4 positions wraps the cursor: (1+3+1) % 4.
    assert _read_cursor(paths["cursor"]) == 1


# ---------------------------------------------------------------------------
# 4. Exponential backoff calculation and maximum delay
# ---------------------------------------------------------------------------


def test_exponential_backoff_calculation_and_maximum_delay():
    threshold, base, maximum = 2, 3600, 86400
    # failures == threshold -> one base unit.
    assert github_audit._backoff_delay_seconds(2, threshold, base, maximum) == 3600
    assert github_audit._backoff_delay_seconds(3, threshold, base, maximum) == 7200
    assert github_audit._backoff_delay_seconds(4, threshold, base, maximum) == 14400
    assert github_audit._backoff_delay_seconds(5, threshold, base, maximum) == 28800
    # Last uncapped step, then capped at the configured maximum no matter
    # how large the failure count grows.
    assert github_audit._backoff_delay_seconds(6, threshold, base, maximum) == 57600
    assert github_audit._backoff_delay_seconds(7, threshold, base, maximum) == 86400
    assert github_audit._backoff_delay_seconds(8, threshold, base, maximum) == 86400
    assert github_audit._backoff_delay_seconds(100, threshold, base, maximum) == 86400
    # Below threshold the caller does not schedule a retry at all.
    assert github_audit._backoff_delay_seconds(1, threshold, base, maximum) == 3600


def test_backoff_config_env_parsing_and_clamps(monkeypatch):
    # C-7.1: values below the safety floor clamp to 2 (was 1 — the bug).
    monkeypatch.setenv("SCOUT_AUDIT_FAILURE_BACKOFF_THRESHOLD", "0")
    assert github_audit._audit_failure_backoff_threshold() == 2
    monkeypatch.setenv("SCOUT_AUDIT_FAILURE_BACKOFF_THRESHOLD", "not-a-number")
    assert github_audit._audit_failure_backoff_threshold() == 2
    monkeypatch.setenv("SCOUT_AUDIT_BACKOFF_BASE_SECONDS", "999999999")
    assert github_audit._audit_backoff_base_seconds() == 604800
    monkeypatch.setenv("SCOUT_AUDIT_BACKOFF_MAX_SECONDS", "abc")
    assert github_audit._audit_backoff_max_seconds() == 86400


# ---------------------------------------------------------------------------
# C-7.1: configuration cannot weaken the first-failure (C-5) invariant
# ---------------------------------------------------------------------------


def test_threshold_env_cannot_lower_below_two(monkeypatch):
    for hostile in ("1", "0", "-5", "-999999", " 0 ", "+1"):
        monkeypatch.setenv("SCOUT_AUDIT_FAILURE_BACKOFF_THRESHOLD", hostile)
        assert github_audit._audit_failure_backoff_threshold() == 2, hostile
    # Invalid text safely falls back to the default floor.
    for invalid in ("not-a-number", "", "   ", "2.5", "NaN", "None"):
        monkeypatch.setenv("SCOUT_AUDIT_FAILURE_BACKOFF_THRESHOLD", invalid)
        assert github_audit._audit_failure_backoff_threshold() == 2, invalid
    # Unset keeps the default.
    monkeypatch.delenv("SCOUT_AUDIT_FAILURE_BACKOFF_THRESHOLD", raising=False)
    assert github_audit._audit_failure_backoff_threshold() == 2


def test_very_large_threshold_and_delays_stay_bounded(monkeypatch):
    monkeypatch.setenv("SCOUT_AUDIT_FAILURE_BACKOFF_THRESHOLD", "999999999")
    assert github_audit._audit_failure_backoff_threshold() == 50
    # Exponent and result stay bounded for absurd failure counts.
    delay = github_audit._backoff_delay_seconds(10**9, 50, 604800, 2592000)
    assert isinstance(delay, int)
    assert 1 <= delay <= 2592000
    assert github_audit._backoff_delay_seconds(10**9, 2, 3600, 86400) == 86400
    # With threshold=50 the first 49 failures never schedule a retry.
    moment = NOW
    entry = github_audit._record_failure(
        None, "exception", "boom", moment, 50, 3600, 86400
    )
    assert entry["consecutive_failures"] == 1
    assert entry["next_retry_at"] is None


def test_base_max_combinations_remain_bounded(monkeypatch):
    # Base greater than maximum: delay is capped at the maximum.
    assert github_audit._backoff_delay_seconds(3, 2, 604800, 100) == 100
    assert github_audit._backoff_delay_seconds(40, 2, 604800, 100) == 100
    # Zero/negative config values clamp to >= 1 (no zero-division, no <0).
    for hostile in ("0", "-1", "-99999"):
        monkeypatch.setenv("SCOUT_AUDIT_BACKOFF_BASE_SECONDS", hostile)
        assert github_audit._audit_backoff_base_seconds() == 1, hostile
        monkeypatch.setenv("SCOUT_AUDIT_BACKOFF_MAX_SECONDS", hostile)
        assert github_audit._audit_backoff_max_seconds() == 1, hostile
    assert github_audit._backoff_delay_seconds(5, 2, 1, 1) == 1
    # Defaults are preserved when unset: base 1h, max 24h.
    monkeypatch.delenv("SCOUT_AUDIT_BACKOFF_BASE_SECONDS", raising=False)
    monkeypatch.delenv("SCOUT_AUDIT_BACKOFF_MAX_SECONDS", raising=False)
    assert github_audit._audit_backoff_base_seconds() == 3600
    assert github_audit._audit_backoff_max_seconds() == 86400


def test_threshold_one_env_cannot_change_first_failure_behaviour(monkeypatch, tmp_path):
    """Hostile SCOUT_AUDIT_FAILURE_BACKOFF_THRESHOLD=1 must be a no-op.

    Run 1: first failure still stops the rotation on that repository with
    no backoff scheduled (C-5). Run 2: it is retried first; only the
    second consecutive failure activates backoff and fair continuation.
    """
    paths = _setup(monkeypatch, tmp_path, _projects(4), max_audits=4, cursor_value=0)
    # Set the hostile value AFTER _setup (which clears backoff env vars) so
    # every audit_owner call below runs with threshold env = "1".
    monkeypatch.setenv("SCOUT_AUDIT_FAILURE_BACKOFF_THRESHOLD", "1")
    assert github_audit._audit_failure_backoff_threshold() == 2
    calls = _audit_stub(monkeypatch, raise_exc={"Pappu246/project-0"})

    # Run 1 — first failure: honest record, stop, cursor stays, NO backoff.
    github_audit.audit_owner("Pappu246", now=NOW)
    assert calls == ["Pappu246/project-0"]
    assert _read_cursor(paths["cursor"]) == 0
    entry = _ledger_repo(paths["ledger"], "Pappu246/project-0")
    assert entry["consecutive_failures"] == 1
    assert entry["next_retry_at"] is None, "backoff must not activate on first failure"

    # Run 2 — retried FIRST (C-5 recovery), fails again -> backoff activates
    # and the walk continues so the others are served.
    calls.clear()
    github_audit.audit_owner("Pappu246", now=NOW)
    assert calls[0] == "Pappu246/project-0", "first failure must be retried first"
    for index in range(1, 4):
        assert f"Pappu246/project-{index}" in calls
    entry = _ledger_repo(paths["ledger"], "Pappu246/project-0")
    assert entry["consecutive_failures"] == 2
    assert entry["next_retry_at"] == (NOW + timedelta(seconds=3600)).isoformat()

    # Run 3 — deferred while in backoff; others keep rotating.
    calls.clear()
    github_audit.audit_owner("Pappu246", now=NOW)
    assert "Pappu246/project-0" not in calls
    assert len(calls) == 3


def test_record_failure_rejects_sub_two_threshold_directly():
    """Structural guard: even a direct caller cannot bypass the invariant."""
    moment = NOW
    first = github_audit._record_failure(
        None, "exception", "boom", moment, 1, 3600, 86400
    )
    assert first["consecutive_failures"] == 1
    assert first["next_retry_at"] is None, "threshold=1 passed directly must be raised to 2"
    second = github_audit._record_failure(
        first, "exception", "boom", moment, 0, 3600, 86400
    )
    assert second["consecutive_failures"] == 2
    assert second["next_retry_at"] == (moment + timedelta(seconds=3600)).isoformat()


# ---------------------------------------------------------------------------
# 5-6. Retry timing: not before due, retried when due
# ---------------------------------------------------------------------------


def test_repository_not_retried_before_next_retry_time(monkeypatch, tmp_path):
    paths = _setup(monkeypatch, tmp_path, _projects(3), max_audits=3, cursor_value=0)
    calls = _audit_stub(monkeypatch, raise_exc={"Pappu246/project-0"})

    github_audit.audit_owner("Pappu246", now=NOW)  # failure 1
    github_audit.audit_owner("Pappu246", now=NOW)  # failure 2 -> backoff 1h
    entry = _ledger_repo(paths["ledger"], "Pappu246/project-0")
    assert entry["next_retry_at"] == (NOW + timedelta(seconds=3600)).isoformat()

    calls.clear()
    github_audit.audit_owner("Pappu246", now=NOW)  # still one hour early
    assert "Pappu246/project-0" not in calls
    assert set(calls) == {"Pappu246/project-1", "Pappu246/project-2"}


def test_repository_retried_when_retry_time_arrives(monkeypatch, tmp_path):
    paths = _setup(monkeypatch, tmp_path, _projects(3), max_audits=3, cursor_value=0)
    calls = _audit_stub(monkeypatch, raise_exc={"Pappu246/project-0"})

    github_audit.audit_owner("Pappu246", now=NOW)  # failure 1
    github_audit.audit_owner("Pappu246", now=NOW)  # failure 2 -> due NOW+1h

    due = NOW + timedelta(seconds=3600)  # exactly at next_retry_at
    calls.clear()
    github_audit.audit_owner("Pappu246", now=due)
    assert "Pappu246/project-0" in calls, "due repository must be retried"


# ---------------------------------------------------------------------------
# 7. Successful retry clears/resets failure state
# ---------------------------------------------------------------------------


def test_successful_retry_clears_failure_state(monkeypatch, tmp_path):
    paths = _setup(monkeypatch, tmp_path, _projects(2), max_audits=2, cursor_value=0)
    _audit_stub(monkeypatch, raise_exc={"Pappu246/project-0"})

    github_audit.audit_owner("Pappu246", now=NOW)  # failure 1
    github_audit.audit_owner("Pappu246", now=NOW)  # failure 2 -> backoff

    later = NOW + timedelta(seconds=3600)
    monkeypatch.setattr(github_audit, "audit_repository", lambda name: [])
    github_audit.audit_owner("Pappu246", now=later)

    entry = _ledger_repo(paths["ledger"], "Pappu246/project-0")
    assert entry["consecutive_failures"] == 0
    assert entry["next_retry_at"] is None
    assert entry["failure_category"] is None
    assert entry["failure_message"] is None
    assert entry["last_success_at"] == later.isoformat()
    # Immediately eligible again (no residual backoff).
    assert not github_audit._is_in_backoff(entry, later)


# ---------------------------------------------------------------------------
# 8. Multiple repositories failing independently
# ---------------------------------------------------------------------------


def test_multiple_repositories_fail_independently(monkeypatch, tmp_path):
    paths = _setup(monkeypatch, tmp_path, _projects(5), max_audits=50, cursor_value=0)
    # p1 and p2 both fail when reached; run 1 stops at p1 before p2.
    calls = _audit_stub(
        monkeypatch, raise_exc={"Pappu246/project-1", "Pappu246/project-2"}
    )

    github_audit.audit_owner("Pappu246", now=NOW)  # p0 ok, p1 failure 1 -> stop
    assert calls == ["Pappu246/project-0", "Pappu246/project-1"]
    assert _ledger_repo(paths["ledger"], "Pappu246/project-1")["consecutive_failures"] == 1

    # p1 fails again (backoff), then p2 fails its first time -> stop.
    calls.clear()
    github_audit.audit_owner("Pappu246", now=NOW)
    assert calls[0] == "Pappu246/project-1"
    assert "Pappu246/project-2" in calls
    assert "Pappu246/project-3" not in calls

    p1 = _ledger_repo(paths["ledger"], "Pappu246/project-1")
    p2 = _ledger_repo(paths["ledger"], "Pappu246/project-2")
    assert p1["consecutive_failures"] == 2 and p1["next_retry_at"] is not None
    assert p2["consecutive_failures"] == 1 and p2["next_retry_at"] is None

    # Third run: p1 is in backoff (skipped, untouched), p2 fails again and
    # gets its own backoff — counts and retry times stay independent.
    calls.clear()
    github_audit.audit_owner("Pappu246", now=NOW)
    assert "Pappu246/project-1" not in calls
    p1_after = _ledger_repo(paths["ledger"], "Pappu246/project-1")
    assert p1_after == p1  # untouched while deferred
    p2_after = _ledger_repo(paths["ledger"], "Pappu246/project-2")
    assert p2_after["consecutive_failures"] == 2
    assert p2_after["next_retry_at"] == (NOW + timedelta(seconds=3600)).isoformat()
    # The rest of the rotation kept moving.
    assert "Pappu246/project-4" in calls


# ---------------------------------------------------------------------------
# 9. Crash during first and subsequent repository audits (ledger recording)
# ---------------------------------------------------------------------------


def test_crash_during_first_audit_is_recorded_in_ledger(monkeypatch, tmp_path):
    paths = _setup(monkeypatch, tmp_path, _projects(3), max_audits=3, cursor_value=0)
    _audit_stub(monkeypatch, raise_exc={"Pappu246/project-0"})

    findings = github_audit.audit_owner("Pappu246", now=NOW)

    assert _read_cursor(paths["cursor"]) == 0  # cursor did not move
    entry = _ledger_repo(paths["ledger"], "Pappu246/project-0")
    assert entry["consecutive_failures"] == 1
    assert entry["failure_category"] == "exception"
    assert "simulated crash" in entry["failure_message"]
    assert entry["last_failure_at"] == NOW.isoformat()
    assert any(f["title"] == "Repository audit failed" for f in findings)


def test_crash_during_subsequent_audit_records_only_that_repository(monkeypatch, tmp_path):
    paths = _setup(monkeypatch, tmp_path, _projects(3), max_audits=3, cursor_value=0)
    _audit_stub(monkeypatch, raise_exc={"Pappu246/project-1"})

    github_audit.audit_owner("Pappu246", now=NOW)

    assert _read_cursor(paths["cursor"]) == 1  # first success persisted
    ledger = _read_ledger(paths["ledger"])["repositories"]
    assert ledger["Pappu246/project-1"]["consecutive_failures"] == 1
    assert "Pappu246/project-0" not in ledger  # success without history -> no entry
    assert "Pappu246/project-2" not in ledger


# ---------------------------------------------------------------------------
# 10. Crash during failure-state persistence
# ---------------------------------------------------------------------------


def test_crash_during_failure_state_persistence_keeps_state_valid(monkeypatch, tmp_path):
    paths = _setup(monkeypatch, tmp_path, _projects(3), max_audits=3, cursor_value=0)
    seeded = json.dumps({"version": 1, "repositories": {}}) + "\n"
    paths["ledger"].write_text(seeded, encoding="utf-8")
    calls = _audit_stub(monkeypatch, raise_exc={"Pappu246/project-1"})

    original_replace = pathlib.Path.replace

    def boom(self, target):
        if pathlib.Path(target).name == paths["ledger"].name:
            raise OSError("simulated ledger persistence crash")
        return original_replace(self, target)

    monkeypatch.setattr(pathlib.Path, "replace", boom)
    findings = github_audit.audit_owner("Pappu246", now=NOW)

    # The run completes honestly: warning emitted, cursor valid, ledger
    # file never partially written, no temp residue.
    assert any(f["title"] == "Audit failure ledger could not be persisted" for f in findings)
    assert _read_cursor(paths["cursor"]) == 1
    assert paths["ledger"].read_text(encoding="utf-8") == seeded
    assert not paths["ledger"].with_suffix(".tmp").exists()
    assert calls == ["Pappu246/project-0", "Pappu246/project-1"]


# ---------------------------------------------------------------------------
# 11-12. Corrupt / missing failure ledger
# ---------------------------------------------------------------------------


def test_corrupt_failure_ledger_is_recovered_with_warning(monkeypatch, tmp_path):
    paths = _setup(
        monkeypatch, tmp_path, _projects(3), max_audits=3,
        cursor_value=0, ledger_raw="{not valid json",
    )
    _audit_stub(monkeypatch)

    findings = github_audit.audit_owner("Pappu246", now=NOW)

    assert any(f["title"] == "Audit failure ledger reset" for f in findings)
    # Repaired to a valid empty ledger; audits still ran.
    repaired = _read_ledger(paths["ledger"])
    assert repaired == {"version": 1, "repositories": {}}
    cursor = _read_cursor(paths["cursor"])
    assert isinstance(cursor, int) and 0 <= cursor < 3


def test_missing_failure_ledger_is_backward_compatible(monkeypatch, tmp_path):
    paths = _setup(monkeypatch, tmp_path, _projects(3), max_audits=3, cursor_value=0)
    calls = _audit_stub(monkeypatch)

    # All-success runs never create the file (backwards compatible).
    github_audit.audit_owner("Pappu246", now=NOW)
    github_audit.audit_owner("Pappu246", now=NOW)
    assert not paths["ledger"].exists()
    assert len(calls) == 6

    # The first failure creates it with a well-formed entry.
    def crash_on_zero(name: str):
        if name == "Pappu246/project-0":
            raise RuntimeError("boom")
        return []

    monkeypatch.setattr(github_audit, "audit_repository", crash_on_zero)
    github_audit.audit_owner("Pappu246", now=NOW)
    assert paths["ledger"].exists()
    assert _ledger_repo(paths["ledger"], "Pappu246/project-0")["consecutive_failures"] == 1


# ---------------------------------------------------------------------------
# 13. Discovery unavailable leaves cursor and failure ledger unchanged
# ---------------------------------------------------------------------------


def test_discovery_unavailable_leaves_cursor_and_ledger_unchanged(monkeypatch, tmp_path):
    seeded_ledger = json.dumps(
        {"version": 1, "repositories": {"Pappu246/project-0": {
            "consecutive_failures": 4, "last_failure_at": NOW.isoformat(),
            "next_retry_at": (NOW + timedelta(seconds=3600)).isoformat(),
            "failure_category": "exception", "failure_message": "old",
            "last_success_at": None,
        }}}, indent=2, sort_keys=True,
    ) + "\n"
    paths = _setup(
        monkeypatch, tmp_path, _projects(3), max_audits=2,
        cursor_value=3, ledger_raw=seeded_ledger,
    )
    calls = _audit_stub(monkeypatch)
    monkeypatch.setattr(
        github_audit,
        "build_project_registry",
        lambda owner, old: (
            _projects(3),
            {"new": [], "changed": [], "removed": [], "discovery_status": "unavailable"},
        ),
    )

    github_audit.audit_owner("Pappu246", now=NOW)

    assert calls == []
    assert _read_cursor(paths["cursor"]) == 3
    assert paths["ledger"].read_text(encoding="utf-8") == seeded_ledger


# ---------------------------------------------------------------------------
# 14. Removed repository cleanup
# ---------------------------------------------------------------------------


def test_removed_repository_is_pruned_from_ledger(monkeypatch, tmp_path):
    projects = _projects(3)
    seeded = {
        "version": 1,
        "repositories": {
            "Pappu246/gone": {
                "consecutive_failures": 3, "last_failure_at": NOW.isoformat(),
                "next_retry_at": None, "failure_category": "read_failure",
                "failure_message": "deleted repo", "last_success_at": None,
            },
            "Pappu246/project-0": {
                "consecutive_failures": 1, "last_failure_at": NOW.isoformat(),
                "next_retry_at": None, "failure_category": "exception",
                "failure_message": "old crash", "last_success_at": None,
            },
        },
    }
    paths = _setup(
        monkeypatch, tmp_path, projects, max_audits=3,
        cursor_value=0, ledger_raw=json.dumps(seeded) + "\n",
    )
    _audit_stub(monkeypatch)

    github_audit.audit_owner("Pappu246", now=NOW)

    repos = _read_ledger(paths["ledger"])["repositories"]
    assert "Pappu246/gone" not in repos  # removed from discovery -> cleaned up
    # Surviving repo keeps its (now cleared) honest history.
    assert repos["Pappu246/project-0"]["consecutive_failures"] == 0
    assert set(repos) <= set(projects)


# ---------------------------------------------------------------------------
# 15. Fork/archived/excluded repositories never enter retry scheduling
# ---------------------------------------------------------------------------


def test_fork_archived_excluded_never_enter_retry_scheduling(monkeypatch, tmp_path):
    projects = _projects(4)
    projects["Pappu246/project-1"]["fork"] = True
    projects["Pappu246/project-2"]["archived"] = True
    seeded_entries = {
        name: {
            "consecutive_failures": 5, "last_failure_at": NOW.isoformat(),
            "next_retry_at": (NOW + timedelta(hours=24)).isoformat(),
            "failure_category": "exception", "failure_message": "x",
            "last_success_at": None,
        }
        for name in ("Pappu246/project-1", "Pappu246/project-2", "Pappu246/project-3")
    }
    paths = _setup(
        monkeypatch, tmp_path, projects, max_audits=10,
        cursor_value=0, ledger_raw=json.dumps({"version": 1, "repositories": seeded_entries}) + "\n",
    )
    calls = _audit_stub(monkeypatch)

    github_audit.audit_owner("Pappu246", exclude={"Pappu246/project-3"}, now=NOW)

    # Only the eligible repository is ever audited.
    assert calls == ["Pappu246/project-0"]
    # Their ledger entries are untouched — never scheduled, never incremented.
    repos = _read_ledger(paths["ledger"])["repositories"]
    for name in ("Pappu246/project-1", "Pappu246/project-2", "Pappu246/project-3"):
        assert repos[name] == seeded_entries[name]


# ---------------------------------------------------------------------------
# 16. Eligible inventory changing between runs
# ---------------------------------------------------------------------------


def test_eligible_inventory_changes_between_runs(monkeypatch, tmp_path):
    paths = _setup(monkeypatch, tmp_path, _projects(5), max_audits=2, cursor_value=0)
    calls = _audit_stub(monkeypatch)

    github_audit.audit_owner("Pappu246", now=NOW)
    assert _read_cursor(paths["cursor"]) == 2

    # Inventory shrinks to 3 repositories.
    smaller = _projects(3)
    paths["registry"].write_text(json.dumps(smaller), encoding="utf-8")
    monkeypatch.setattr(
        github_audit,
        "build_project_registry",
        lambda owner, old: (
            smaller,
            {"new": [], "changed": [], "removed": [], "discovery_status": "complete"},
        ),
    )
    calls.clear()
    github_audit.audit_owner("Pappu246", now=NOW)

    # Rotation resumes normalized inside the new inventory.
    assert calls and all(name in smaller for name in calls)
    cursor = _read_cursor(paths["cursor"])
    assert 0 <= cursor < 3


# ---------------------------------------------------------------------------
# 17. Bounded audit count never exceeded (with backoff skips)
# ---------------------------------------------------------------------------


def test_bounded_audit_count_never_exceeded_with_backoff(monkeypatch, tmp_path):
    projects = _projects(8)
    deferred = {
        name: {
            "consecutive_failures": 3, "last_failure_at": NOW.isoformat(),
            "next_retry_at": (NOW + timedelta(hours=12)).isoformat(),
            "failure_category": "exception", "failure_message": "x",
            "last_success_at": None,
        }
        for name in ("Pappu246/project-0", "Pappu246/project-1", "Pappu246/project-2")
    }
    paths = _setup(
        monkeypatch, tmp_path, projects, max_audits=2,
        cursor_value=0, ledger_raw=json.dumps({"version": 1, "repositories": deferred}) + "\n",
    )
    calls = _audit_stub(monkeypatch)

    for _ in range(5):
        calls.clear()
        github_audit.audit_owner("Pappu246", now=NOW)
        # Deferred repos are skipped and skipped repos do not consume the
        # budget — but the budget itself is never exceeded.
        assert len(calls) <= 2
        assert not {"Pappu246/project-0", "Pappu246/project-1", "Pappu246/project-2"} & set(calls)


# ---------------------------------------------------------------------------
# 18. Cursor wrap-around and fairness across repeated runs
# ---------------------------------------------------------------------------


def test_cursor_wraparound_and_fairness_with_deferred_repository(monkeypatch, tmp_path):
    deferred = {
        "Pappu246/project-0": {
            "consecutive_failures": 2, "last_failure_at": NOW.isoformat(),
            "next_retry_at": (NOW + timedelta(seconds=3600)).isoformat(),
            "failure_category": "exception", "failure_message": "x",
            "last_success_at": None,
        }
    }
    paths = _setup(
        monkeypatch, tmp_path, _projects(4), max_audits=2,
        cursor_value=0, ledger_raw=json.dumps({"version": 1, "repositories": deferred}) + "\n",
    )
    calls = _audit_stub(monkeypatch)

    # Several runs while project-0 is deferred: the others keep rotating.
    for _ in range(4):
        github_audit.audit_owner("Pappu246", now=NOW)
        assert 0 <= _read_cursor(paths["cursor"]) < 4
    assert "Pappu246/project-0" not in calls
    for index in range(1, 4):
        assert f"Pappu246/project-{index}" in calls, "fairness broken for others"

    # Once due, the deferred repository joins the rotation again.
    due = NOW + timedelta(seconds=3600)
    calls.clear()
    github_audit.audit_owner("Pappu246", now=due)
    assert "Pappu246/project-0" in calls


# ---------------------------------------------------------------------------
# 19-20. Workflow hydration and publishing include the new file
# ---------------------------------------------------------------------------


def _workflow_text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def test_workflow_hydrates_and_validates_failure_ledger():
    text = _workflow_text()
    hydrate_block = text.split("Hydrate previous state from state branch")[1].split(
        "Set up Python"
    )[0]
    # Hydration copies the file when present on the state branch...
    assert FAILURES_REL in hydrate_block
    # ...and validates it when present (malformed JSON fails visibly).
    assert f'if [ -f {FAILURES_REL} ]' in hydrate_block
    assert f"json.load(open('{FAILURES_REL}'))" in hydrate_block
    # Hydration happens before the Scout runs.
    assert text.index("Hydrate previous state from state branch") < text.index("Run scout")
    # Behavioral: hydration simulation copies the ledger.
    import shutil
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        state_branch = Path(tmp) / "scout-state-branch"
        work = Path(tmp) / "work"
        (state_branch / "state").mkdir(parents=True)
        (work / "state").mkdir(parents=True)
        payload = '{"version": 1, "repositories": {}}\n'
        (state_branch / "state" / "project_audit_failures.json").write_text(payload, encoding="utf-8")
        for rel in [
            "state/scout_state.json",
            "state/project_registry.json",
            "state/project_profiles.json",
            "state/project_intelligence.json",
            "state/opportunity_history.json",
            "state/project_audit_cursor.json",
            FAILURES_REL,
        ]:
            src = state_branch / rel
            if src.exists():
                shutil.copy(src, work / rel)
        assert (work / FAILURES_REL).read_text(encoding="utf-8") == payload


def test_workflow_publishes_failure_ledger_without_losing_other_state():
    text = _workflow_text()
    # Artifact upload list, publish copy loop, and git add list all include it.
    upload_block = text.split("Upload generated state")[1].split("publish:")[0]
    assert FAILURES_REL in upload_block
    publish_block = text.split("Publish state and report")[1]
    assert FAILURES_REL in publish_block
    assert f"git add " in publish_block and FAILURES_REL in publish_block
    # The other persisted files remain listed too (nothing dropped).
    for rel in [
        "state/latest_report.md",
        "state/scout_state.json",
        "state/project_registry.json",
        "state/project_profiles.json",
        "state/project_intelligence.json",
        "state/project_audit_cursor.json",
        "state/opportunity_history.json",
    ]:
        assert rel in publish_block, f"{rel} missing from publish"

    # Behavioral: simulate the publish copy loop from a downloaded artifact.
    import shutil
    import tempfile
    files = [
        "state/latest_report.md",
        "state/scout_state.json",
        "state/project_registry.json",
        "state/project_profiles.json",
        "state/project_intelligence.json",
        "state/project_audit_cursor.json",
        FAILURES_REL,
        "state/opportunity_history.json",
    ]
    with tempfile.TemporaryDirectory() as tmp:
        artifact = Path(tmp) / "scout-state"
        target = Path(tmp) / "state-branch"
        artifact.mkdir()
        target.mkdir()
        for rel in files:
            (artifact / Path(rel).name).write_text(f"payload for {rel}\n", encoding="utf-8")
            (target / rel).parent.mkdir(parents=True, exist_ok=True)
        for rel in files:
            shutil.copy(artifact / Path(rel).name, target / rel)
        for rel in files:
            assert (target / rel).read_text(encoding="utf-8") == f"payload for {rel}\n"
