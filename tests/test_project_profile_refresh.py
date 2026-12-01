from __future__ import annotations

import json

from autonomous_agent import github_audit


def test_incomplete_profile_refresh_preserves_previous_baseline(monkeypatch, tmp_path):
    registry_path = tmp_path / "registry.json"
    profiles_path = tmp_path / "profiles.json"
    intelligence_path = tmp_path / "intelligence.json"
    # C-7: redirect cursor + failure ledger so test runs never rewrite real
    # local state files.
    ledger_path = tmp_path / "failures.json"
    cursor_path = tmp_path / "cursor.json"
    previous = {
        "Pappu246/demo": {
            "full_name": "Pappu246/demo",
            "fingerprint": "known-good",
            "has_readme": True,
        }
    }
    profiles_path.write_text(json.dumps(previous), encoding="utf-8")
    monkeypatch.setattr(github_audit, "PROJECT_REGISTRY_PATH", registry_path)
    monkeypatch.setattr(github_audit, "PROJECT_PROFILES_PATH", profiles_path)
    monkeypatch.setattr(github_audit, "PROJECT_INTELLIGENCE_PATH", intelligence_path)
    monkeypatch.setattr(github_audit, "PROJECT_AUDIT_FAILURES_PATH", ledger_path)
    monkeypatch.setattr(github_audit, "PROJECT_AUDIT_CURSOR_PATH", cursor_path)
    monkeypatch.setattr(github_audit, "build_project_registry", lambda owner, old: ({"Pappu246/demo": {"private": False}}, {"new": [], "changed": ["Pappu246/demo"], "removed": []}))
    monkeypatch.setattr(github_audit, "build_project_profile", lambda name, metadata: {"full_name": name, "incomplete": True})
    monkeypatch.setattr(github_audit, "audit_repository", lambda name: [])

    findings = github_audit.audit_owner("Pappu246")
    saved = json.loads(profiles_path.read_text(encoding="utf-8"))

    assert saved == previous
    assert any(f["title"] == "Project technical profile refresh incomplete" for f in findings)



def test_project_audit_prefers_dedicated_owner_read_token(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "repository-scoped-token")
    monkeypatch.setenv("SCOUT_GITHUB_READ_TOKEN", "owner-read-token")

    headers = github_audit._headers()

    assert headers["Authorization"] == "Bearer owner-read-token"



def test_repository_audits_are_bounded_and_rotate(monkeypatch, tmp_path):
    registry_path = tmp_path / "registry.json"
    profiles_path = tmp_path / "profiles.json"
    intelligence_path = tmp_path / "intelligence.json"
    cursor_path = tmp_path / "cursor.json"
    ledger_path = tmp_path / "failures.json"
    projects = {
        f"Pappu246/project-{index}": {
            "full_name": f"Pappu246/project-{index}",
            "fingerprint": f"fingerprint-{index}",
            "archived": False,
            "fork": False,
        }
        for index in range(5)
    }
    registry_path.write_text(json.dumps(projects), encoding="utf-8")
    profiles_path.write_text(json.dumps({name: {"fingerprint": "existing"} for name in projects}), encoding="utf-8")
    intelligence_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(github_audit, "PROJECT_REGISTRY_PATH", registry_path)
    monkeypatch.setattr(github_audit, "PROJECT_PROFILES_PATH", profiles_path)
    monkeypatch.setattr(github_audit, "PROJECT_INTELLIGENCE_PATH", intelligence_path)
    monkeypatch.setattr(github_audit, "PROJECT_AUDIT_CURSOR_PATH", cursor_path)
    monkeypatch.setattr(github_audit, "PROJECT_AUDIT_FAILURES_PATH", ledger_path)
    monkeypatch.setenv("SCOUT_MAX_REPOSITORY_AUDITS", "2")
    monkeypatch.setattr(
        github_audit,
        "build_project_registry",
        lambda owner, old: (projects, {"new": [], "changed": [], "removed": [], "discovery_status": "complete"}),
    )
    audited = []
    monkeypatch.setattr(github_audit, "audit_repository", lambda name: audited.append(name) or [])

    github_audit.audit_owner("Pappu246")
    github_audit.audit_owner("Pappu246")

    assert audited == [
        "Pappu246/project-0", "Pappu246/project-1",
        "Pappu246/project-2", "Pappu246/project-3",
    ]
    assert json.loads(cursor_path.read_text(encoding="utf-8")) == 4
