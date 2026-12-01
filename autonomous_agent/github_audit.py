from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx

from .project_profile import build_project_profile
from .project_registry import build_project_registry
from .universal_project_intelligence import build_universal_intelligence

API = "https://api.github.com"
TIMEOUT = httpx.Timeout(15.0, connect=8.0)
PROJECT_REGISTRY_PATH = Path(os.getenv("SCOUT_PROJECT_REGISTRY_PATH", "state/project_registry.json"))
PROJECT_PROFILES_PATH = Path(os.getenv("SCOUT_PROJECT_PROFILES_PATH", "state/project_profiles.json"))
PROJECT_INTELLIGENCE_PATH = Path(os.getenv("SCOUT_PROJECT_INTELLIGENCE_PATH", "state/project_intelligence.json"))
DEFAULT_MAX_PROJECT_PROFILES = 50
DEFAULT_MAX_REPOSITORY_AUDITS = 50
PROJECT_AUDIT_CURSOR_PATH = Path(os.getenv("SCOUT_PROJECT_AUDIT_CURSOR_PATH", "state/project_audit_cursor.json"))


def _headers() -> dict[str, str]:
    token = os.getenv("SCOUT_GITHUB_READ_TOKEN", "").strip() or os.getenv("GITHUB_TOKEN", "").strip()
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "autonomous-ai-scout/0.2"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def gh_get(path: str, params: dict[str, Any] | None = None) -> Any:
    try:
        r = httpx.get(API + path, headers=_headers(), params=params, timeout=TIMEOUT, follow_redirects=True)
        r.raise_for_status()
        return r.json()
    except (httpx.HTTPError, ValueError):
        return None


def inventory_repositories(owner: str) -> list[dict[str, Any]]:
    data = gh_get(f"/users/{owner}/repos", {"per_page": 100, "sort": "updated"}) or []
    if not isinstance(data, list):
        return []
    return [r for r in data if not r.get("fork") and not r.get("archived")]


def audit_repository(full_name: str) -> list[dict[str, Any]]:
    repo = gh_get(f"/repos/{full_name}") or {}
    if not repo:
        # audit_failed is a structured signal for audit_owner: a read failure
        # is a failed audit and must never advance the rotation cursor past it.
        return [{"severity": "warning", "title": "Repository could not be read", "detail": full_name, "recommendation": "Check repository visibility/token access.", "audit_failed": True}]
    findings: list[dict[str, Any]] = []
    if not repo.get("has_issues"):
        findings.append({"severity": "info", "title": "GitHub Issues disabled", "detail": "Issue tracking is disabled for this repository.", "recommendation": "Enable Issues if this project benefits from structured engineering tasks."})
    if not repo.get("has_wiki"):
        findings.append({"severity": "info", "title": "Wiki disabled", "detail": "The repository has no GitHub Wiki enabled.", "recommendation": "Keep disabled unless project documentation needs a separate wiki."})
    if not repo.get("license"):
        findings.append({"severity": "medium", "title": "No detected license", "detail": "GitHub does not detect a repository license.", "recommendation": "Add an explicit license if the project is intended for public reuse."})
    if repo.get("open_issues_count", 0) > 10:
        findings.append({"severity": "medium", "title": "Large open-issue backlog", "detail": f"{repo.get('open_issues_count')} open issues are visible.", "recommendation": "Prioritize, label, close stale items, and turn high-value issues into milestones."})
    if repo.get("default_branch"):
        branch = gh_get(f"/repos/{full_name}/branches/{repo['default_branch']}") or {}
        if branch and not branch.get("protected"):
            findings.append({"severity": "low", "title": "Default branch is not protected", "detail": f"{repo['default_branch']} is not reported as protected.", "recommendation": "Consider branch protection and required CI checks before production work."})
    issues = gh_get(f"/repos/{full_name}/issues", {"state": "open", "per_page": 10, "sort": "updated"}) or []
    if isinstance(issues, list):
        bug_count = sum(1 for i in issues if "bug" in " ".join([x.get("name", "") for x in i.get("labels", [])]).lower())
        if bug_count:
            findings.append({"severity": "high", "title": "Open bug issues detected", "detail": f"At least {bug_count} recent open issue(s) are labelled as bugs.", "recommendation": "Review the highest-impact bug first and add regression tests before changes."})
    return findings


def _load_state(path: Path) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(path: Path, data: dict[str, dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def _max_project_profiles() -> int:
    raw = os.getenv("SCOUT_MAX_PROJECT_PROFILES", str(DEFAULT_MAX_PROJECT_PROFILES)).strip()
    try:
        return max(1, min(int(raw), 500))
    except ValueError:
        return DEFAULT_MAX_PROJECT_PROFILES



def _max_repository_audits() -> int:
    raw = os.getenv("SCOUT_MAX_REPOSITORY_AUDITS", str(DEFAULT_MAX_REPOSITORY_AUDITS)).strip()
    try:
        return max(1, min(int(raw), 500))
    except ValueError:
        return DEFAULT_MAX_REPOSITORY_AUDITS


def _load_audit_cursor() -> int:
    try:
        value = json.loads(PROJECT_AUDIT_CURSOR_PATH.read_text(encoding="utf-8"))
        return max(0, int(value))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return 0


def _save_audit_cursor(value: int) -> None:
    PROJECT_AUDIT_CURSOR_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PROJECT_AUDIT_CURSOR_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(value) + "\n", encoding="utf-8")
    tmp.replace(PROJECT_AUDIT_CURSOR_PATH)


def audit_owner(owner: str, exclude: set[str] | None = None) -> list[dict[str, Any]]:
    exclude = exclude or set()
    results: list[dict[str, Any]] = []
    previous_registry = _load_state(PROJECT_REGISTRY_PATH)
    projects, changes = build_project_registry(owner, previous_registry)
    # Older callers/tests may provide the original change-set shape; the real
    # registry builder always supplies an explicit status.
    discovery_status = changes.get("discovery_status", "complete")
    if discovery_status != "complete":
        results.append({
            "repository": owner,
            "severity": "warning",
            "title": "Owner-wide repository discovery unavailable",
            "detail": "GitHub repository inventory could not be refreshed; the last-known registry was preserved and no repositories were marked removed.",
            "recommendation": "Configure SCOUT_GITHUB_READ_TOKEN with read-only access to owned repositories, then verify the next scheduled inventory refresh.",
        })
    _save_state(PROJECT_REGISTRY_PATH, projects)
    for name in changes["new"]:
        results.append({"repository": name, "severity": "info", "title": "New GitHub repository discovered", "detail": "The project registry detected a repository not present in the previous persisted baseline.", "recommendation": "Classify and establish a health baseline during the next project-intelligence cycle."})
    for name in changes["changed"]:
        results.append({"repository": name, "severity": "info", "title": "GitHub repository metadata changed", "detail": "Tracked repository metadata differs from the previous persisted baseline.", "recommendation": "Re-run project-specific intelligence and compare health/security signals."})
    for name in changes["removed"]:
        results.append({"repository": name, "severity": "warning", "title": "GitHub repository no longer discovered", "detail": "The repository existed in the previous project registry but is not present now.", "recommendation": "Confirm whether it was deleted, transferred, or access was revoked before taking action."})
    for name, profile in sorted(projects.items()):
        if profile.get("archived"):
            results.append({"repository": name, "severity": "info", "title": "Repository is archived", "detail": "GitHub marks this repository as archived.", "recommendation": "Exclude it from active improvement work unless explicitly reactivated."})

    previous_profiles = _load_state(PROJECT_PROFILES_PATH)
    previous_intelligence = _load_state(PROJECT_INTELLIGENCE_PATH)
    profiles = dict(previous_profiles)
    intelligence = dict(previous_intelligence)
    candidates = (
        sorted(set(changes["new"]) | set(changes["changed"]) | {name for name in projects if name not in previous_profiles})
        if discovery_status == "complete"
        else []
    )
    for name in candidates[: _max_project_profiles()]:
        metadata = projects.get(name, {})
        if metadata.get("fork") or metadata.get("archived") or name in exclude:
            continue
        profile = build_project_profile(name, metadata)
        if profile.get("incomplete"):
            results.append({"repository": name, "severity": "warning", "title": "Project technical profile refresh incomplete", "detail": "One or more GitHub profile endpoints could not be read; the previous profile baseline was preserved.", "recommendation": "Retry the profile refresh after GitHub/API access recovers."})
            continue
        old = previous_profiles.get(name)
        profiles[name] = profile
        if old is None:
            results.append({"repository": name, "severity": "info", "title": "Project technical profile created", "detail": f"Detected ecosystems: {', '.join(profile['ecosystems']) or 'unknown'}; languages: {', '.join(profile['languages']) or 'unknown'}.", "recommendation": "Use the profile to target deeper checks and safe improvement proposals."})
        elif old.get("fingerprint") != profile.get("fingerprint"):
            results.append({"repository": name, "severity": "info", "title": "Project technical profile changed", "detail": "Root manifests, language composition, lockfile signals, or repository flags changed.", "recommendation": "Re-evaluate project-specific health and security checks before proposing improvements."})
        intelligence_profile = build_universal_intelligence(profile)
        previous_intel = previous_intelligence.get(name)
        intelligence[name] = intelligence_profile
        if previous_intel is None or previous_intel.get("fingerprint") != intelligence_profile.get("fingerprint"):
            if intelligence_profile["signals"]:
                results.append({"repository": name, "severity": "medium", "title": "Universal project intelligence identified actionable gaps", "detail": f"Health score {intelligence_profile['score']}/100; signals: {', '.join(intelligence_profile['signals'])}.", "recommendation": f"Prioritize: {', '.join(intelligence_profile['priorities']) or 'review'} before proposing changes."})
    _save_state(PROJECT_PROFILES_PATH, profiles)
    _save_state(PROJECT_INTELLIGENCE_PATH, intelligence)

    # Ensure the cursor artifact exists even for empty or temporarily unavailable inventories.
    _save_audit_cursor(_load_audit_cursor())

    # Full repository audits make several API calls per repository. Rotate a
    # bounded slice each run so large inventories do not exhaust GitHub's API
    # budget or exceed the scheduled worker timeout.
    if discovery_status == "complete":
        eligible = [
            name for name, profile in sorted(projects.items())
            if name not in exclude and not profile.get("fork") and not profile.get("archived")
        ]
        if eligible:
            start = _load_audit_cursor() % len(eligible)
            count = min(_max_repository_audits(), len(eligible))
            selected = [eligible[(start + offset) % len(eligible)] for offset in range(count)]
            # C-5: advance the durable cursor only across a contiguous prefix of
            # audits that completed successfully — never before the work runs.
            # Semantics are at-least-once, not exactly-once: a crash after an
            # audit completes but before its cursor save re-audits that
            # repository on the next run. Duplicates are preferred over
            # silently skipping unfinished work. The cursor file format (a
            # single non-negative JSON integer) is unchanged.
            for offset, name in enumerate(selected):
                try:
                    findings = audit_repository(name)
                except Exception as exc:  # noqa: BLE001 - per-repository boundary
                    # The audit did not complete: record it honestly and stop.
                    # The cursor stays on this repository so the next run
                    # retries it before the rotation advances.
                    results.append({
                        "repository": name,
                        "severity": "warning",
                        "title": "Repository audit failed",
                        "detail": f"{type(exc).__name__}: {str(exc)[:200]}",
                        "recommendation": "The audit raised before completing; this repository was not marked audited and will be retried before the rotation cursor advances.",
                    })
                    break
                for finding in findings:
                    finding["repository"] = name
                    results.append(finding)
                if any(f.get("audit_failed") for f in findings):
                    # Completed as a recorded failure (e.g. repository could
                    # not be read). The warning above is already in results;
                    # do not advance past it as if it had succeeded.
                    break
                _save_audit_cursor((start + offset + 1) % len(eligible))
    return results
