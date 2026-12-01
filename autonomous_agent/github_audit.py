from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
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
# C-7: failure-aware fair rotation ledger. Separate from the cursor (which
# stays a plain non-negative integer, C-5-compatible) so a persistently
# failing repository can be deferred with backoff instead of starving every
# repository later in the rotation.
PROJECT_AUDIT_FAILURES_PATH = Path(os.getenv("SCOUT_PROJECT_AUDIT_FAILURES_PATH", "state/project_audit_failures.json"))
FAILURE_LEDGER_VERSION = 1
DEFAULT_AUDIT_FAILURE_BACKOFF_THRESHOLD = 2
DEFAULT_AUDIT_BACKOFF_BASE_SECONDS = 3600
DEFAULT_AUDIT_BACKOFF_MAX_SECONDS = 86400
FAILURE_MESSAGE_LIMIT = 200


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


def _audit_failure_backoff_threshold() -> int:
    """Parse the backoff threshold — never below 2 (C-7.1 safety invariant).

    The first consecutive failure must always preserve C-5 semantics:
    record honestly, stop the rotation on that repository, leave the
    cursor on it, and retry it first next run. Backoff may only activate
    from the second consecutive failure onwards, so environment
    configuration can never lower the threshold below 2.
    """
    raw = os.getenv("SCOUT_AUDIT_FAILURE_BACKOFF_THRESHOLD", str(DEFAULT_AUDIT_FAILURE_BACKOFF_THRESHOLD)).strip()
    try:
        return max(2, min(int(raw), 50))
    except ValueError:
        return DEFAULT_AUDIT_FAILURE_BACKOFF_THRESHOLD


def _audit_backoff_base_seconds() -> int:
    raw = os.getenv("SCOUT_AUDIT_BACKOFF_BASE_SECONDS", str(DEFAULT_AUDIT_BACKOFF_BASE_SECONDS)).strip()
    try:
        return max(1, min(int(raw), 604800))
    except ValueError:
        return DEFAULT_AUDIT_BACKOFF_BASE_SECONDS


def _audit_backoff_max_seconds() -> int:
    raw = os.getenv("SCOUT_AUDIT_BACKOFF_MAX_SECONDS", str(DEFAULT_AUDIT_BACKOFF_MAX_SECONDS)).strip()
    try:
        return max(1, min(int(raw), 2592000))
    except ValueError:
        return DEFAULT_AUDIT_BACKOFF_MAX_SECONDS


def _sanitize_failure_message(message: str) -> str:
    """Collapse whitespace/control characters and truncate; never keep secrets."""
    cleaned = " ".join(str(message).split())
    return cleaned[:FAILURE_MESSAGE_LIMIT]


def _backoff_delay_seconds(consecutive_failures: int, threshold: int, base_seconds: int, max_seconds: int) -> int:
    """Bounded exponential backoff: base * 2^(failures - threshold), capped."""
    over = max(0, consecutive_failures - threshold)
    # Cap the exponent before shifting so huge counts cannot explode.
    delay = base_seconds * (2 ** min(over, 30))
    return min(delay, max_seconds)


def _load_failure_ledger() -> tuple[dict[str, dict[str, Any]], bool]:
    """Load the failure ledger. Returns (repositories, corrupt).

    Missing file -> ({}, False): first run, backwards compatible.
    Corrupt/unreadable/unknown-version file -> ({}, True): reset with an
    honest warning rather than silently pretending audits succeeded.
    """
    try:
        raw = json.loads(PROJECT_AUDIT_FAILURES_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, False
    except (OSError, json.JSONDecodeError):
        return {}, True
    if not isinstance(raw, dict) or raw.get("version") != FAILURE_LEDGER_VERSION:
        return {}, True
    repositories = raw.get("repositories")
    if not isinstance(repositories, dict):
        return {}, True
    cleaned: dict[str, dict[str, Any]] = {}
    for name, entry in repositories.items():
        if not isinstance(name, str) or not isinstance(entry, dict):
            continue
        try:
            failures = int(entry.get("consecutive_failures", 0))
        except (TypeError, ValueError):
            continue
        if failures < 0:
            continue
        cleaned[name] = {**entry, "consecutive_failures": failures}
    return cleaned, False


def _save_failure_ledger(repositories: dict[str, dict[str, Any]]) -> bool:
    """Atomically persist the failure ledger; False on failure (never partial)."""
    tmp: Path | None = None
    try:
        PROJECT_AUDIT_FAILURES_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = PROJECT_AUDIT_FAILURES_PATH.with_suffix(".tmp")
        payload = {"version": FAILURE_LEDGER_VERSION, "repositories": repositories}
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(PROJECT_AUDIT_FAILURES_PATH)
        return True
    except OSError:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return False


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _is_in_backoff(entry: dict[str, Any] | None, now: datetime) -> bool:
    if not entry:
        return False
    retry_at = _parse_timestamp(entry.get("next_retry_at"))
    if retry_at is None:
        return False
    return now < retry_at


def _record_failure(
    entry: dict[str, Any] | None,
    category: str,
    message: str,
    now: datetime,
    threshold: int,
    base_seconds: int,
    max_seconds: int,
) -> dict[str, Any]:
    """Return the updated ledger entry after one honest failure."""
    previous_failures = int((entry or {}).get("consecutive_failures", 0))
    failures = previous_failures + 1
    # C-7.1: enforce the invariant structurally — no caller (env-configured
    # or otherwise) may activate backoff before the second failure.
    threshold = max(2, int(threshold))
    updated: dict[str, Any] = {
        "consecutive_failures": failures,
        "last_failure_at": now.isoformat(),
        "next_retry_at": None,
        "failure_category": category,
        "failure_message": _sanitize_failure_message(message),
        "last_success_at": (entry or {}).get("last_success_at"),
    }
    if failures >= threshold:
        delay = _backoff_delay_seconds(failures, threshold, base_seconds, max_seconds)
        updated["next_retry_at"] = (now + timedelta(seconds=delay)).isoformat()
    return updated


def _clear_failure_state(entry: dict[str, Any], now: datetime) -> dict[str, Any]:
    """Successful audit: reset failure fields, keep honest last-success history."""
    return {
        "consecutive_failures": 0,
        "last_failure_at": None,
        "next_retry_at": None,
        "failure_category": None,
        "failure_message": None,
        "last_success_at": now.isoformat(),
    }


def audit_owner(owner: str, exclude: set[str] | None = None, *, now: datetime | None = None) -> list[dict[str, Any]]:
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
        # C-7: load the failure ledger only on complete discovery — an
        # unavailable inventory must never modify cursor or failure state.
        ledger_repositories, ledger_corrupt = _load_failure_ledger()
        if ledger_corrupt:
            results.append({
                "repository": owner,
                "severity": "warning",
                "title": "Audit failure ledger reset",
                "detail": "The persisted audit failure ledger was corrupt or unreadable and has been reset to empty; affected repositories will be retried without backoff.",
                "recommendation": "Inspect state/project_audit_failures.json history if this repeats.",
            })
        # Removed-repository cleanup: entries for repos no longer in the
        # registry are dropped (forks/archived stay but are never scheduled).
        pruned = {
            name: entry for name, entry in ledger_repositories.items() if name in projects
        }
        # A corrupt ledger is repaired (rewritten clean) on this run; pruning
        # also marks the ledger dirty so the cleanup persists.
        ledger_dirty = ledger_corrupt or len(pruned) != len(ledger_repositories)
        ledger_repositories = pruned
        if eligible:
            n = len(eligible)
            start = _load_audit_cursor() % n
            count = min(_max_repository_audits(), n)
            threshold = _audit_failure_backoff_threshold()
            base_seconds = _audit_backoff_base_seconds()
            max_seconds = _audit_backoff_max_seconds()
            moment = now or datetime.now(timezone.utc)
            audits_done = 0
            # C-5: advance the durable cursor only across a contiguous prefix of
            # work that completed — never before the work runs. C-7: a
            # repository in backoff is deferred by the ledger (explicitly
            # pending, never marked successful) and skipped so it cannot starve
            # the rest of the rotation. Semantics remain at-least-once.
            for offset in range(n):
                if audits_done >= count:
                    break
                name = eligible[(start + offset) % n]
                entry = ledger_repositories.get(name)
                if _is_in_backoff(entry, moment):
                    # Deferred by design: not an audit, not a success, not a
                    # failure. The ledger's next_retry_at owns the retry.
                    continue
                audits_done += 1
                try:
                    findings = audit_repository(name)
                except Exception as exc:  # noqa: BLE001 - per-repository boundary
                    # The audit did not complete: record it honestly.
                    message = f"{type(exc).__name__}: {str(exc)[:FAILURE_MESSAGE_LIMIT]}"
                    updated = _record_failure(
                        entry, "exception", message, moment,
                        threshold, base_seconds, max_seconds,
                    )
                    ledger_repositories[name] = updated
                    if not _save_failure_ledger(ledger_repositories):
                        results.append({
                            "repository": name,
                            "severity": "warning",
                            "title": "Audit failure ledger could not be persisted",
                            "detail": "Recording this failure failed; the repository remains unmarked and will be retried from the cursor.",
                            "recommendation": "Check filesystem permissions for state/project_audit_failures.json.",
                        })
                    ledger_dirty = True
                    failure_finding = {
                        "repository": name,
                        "severity": "warning",
                        "title": "Repository audit failed",
                        "detail": message,
                        "recommendation": "The audit raised before completing; this repository was not marked audited and will be retried.",
                    }
                    results.append(failure_finding)
                    if updated.get("next_retry_at"):
                        results.append({
                            "repository": name,
                            "severity": "warning",
                            "title": "Repository audit backoff scheduled",
                            "detail": f"{updated['consecutive_failures']} consecutive failures; next retry at {updated['next_retry_at']}. {updated['failure_message']}",
                            "recommendation": "Repeated failures defer this repository with bounded exponential backoff so the rest of the rotation keeps running.",
                        })
                    if not _is_in_backoff(updated, moment):
                        # First failures (below threshold): keep C-5 semantics —
                        # stop the rotation here so the next run retries first.
                        break
                    # Backoff is active: fairness — keep serving the others.
                    continue
                for finding in findings:
                    finding["repository"] = name
                    results.append(finding)
                if any(f.get("audit_failed") for f in findings):
                    # Completed as a recorded failure (e.g. repository could
                    # not be read) — never a success.
                    updated = _record_failure(
                        entry, "read_failure", f"repository could not be read: {name}",
                        moment, threshold, base_seconds, max_seconds,
                    )
                    ledger_repositories[name] = updated
                    if not _save_failure_ledger(ledger_repositories):
                        results.append({
                            "repository": name,
                            "severity": "warning",
                            "title": "Audit failure ledger could not be persisted",
                            "detail": "Recording this read failure failed; the repository remains unmarked and will be retried from the cursor.",
                            "recommendation": "Check filesystem permissions for state/project_audit_failures.json.",
                        })
                    ledger_dirty = True
                    if updated.get("next_retry_at"):
                        results.append({
                            "repository": name,
                            "severity": "warning",
                            "title": "Repository audit backoff scheduled",
                            "detail": f"{updated['consecutive_failures']} consecutive failures; next retry at {updated['next_retry_at']}. {updated['failure_message']}",
                            "recommendation": "Repeated failures defer this repository with bounded exponential backoff so the rest of the rotation keeps running.",
                        })
                    if not _is_in_backoff(updated, moment):
                        break
                    continue
                # Genuine success: clear any recorded failure state first
                # (crash between the two saves re-audits — at-least-once),
                # then advance the cursor.
                if entry is not None:
                    ledger_repositories[name] = _clear_failure_state(entry, moment)
                    if not _save_failure_ledger(ledger_repositories):
                        results.append({
                            "repository": name,
                            "severity": "warning",
                            "title": "Audit failure ledger could not be persisted",
                            "detail": "The audit succeeded but clearing its failure state failed; a stale backoff entry may defer it until the recorded retry time.",
                            "recommendation": "Check filesystem permissions for state/project_audit_failures.json.",
                        })
                    ledger_dirty = True
                _save_audit_cursor((start + offset + 1) % n)
        if ledger_dirty and not _save_failure_ledger(ledger_repositories):
            results.append({
                "repository": owner,
                "severity": "warning",
                "title": "Audit failure ledger could not be persisted",
                "detail": "Failure-ledger changes this run could not be written; state on disk was left unchanged.",
                "recommendation": "Check filesystem permissions for state/project_audit_failures.json.",
            })
    return results
