from __future__ import annotations

import hashlib
import json
import logging
import os
from typing import Any

import httpx

logger = logging.getLogger(__name__)

API = "https://api.github.com"
TIMEOUT = httpx.Timeout(15.0, connect=8.0)
DEFAULT_PAGE_SIZE = 100
DEFAULT_MAX_REPOSITORIES = 5000

# Dedicated-token identity classifications (C-4). Only IDENTITY_VERIFIED with a
# login matching SCOUT_OWNER may drive owner-scoped discovery. Everything else
# must yield an unavailable discovery result, never a complete empty inventory.
IDENTITY_ABSENT = "token_absent"
IDENTITY_VERIFIED = "verified"
IDENTITY_MISMATCH = "token_identity_mismatch"
IDENTITY_ENDPOINT_UNAVAILABLE = "identity_endpoint_unavailable"
IDENTITY_AUTH_FAILURE = "authentication_failure"
IDENTITY_RATE_LIMITED = "rate_limited"
IDENTITY_MALFORMED = "malformed_identity_response"


def _headers() -> dict[str, str]:
    token = os.getenv("SCOUT_GITHUB_READ_TOKEN", "").strip() or os.getenv("GITHUB_TOKEN", "").strip()
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "autonomous-ai-scout/project-registry",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def gh_get(path: str, params: dict[str, Any] | None = None) -> Any:
    """Read GitHub metadata without raising into the scheduled Scout loop."""
    try:
        response = httpx.get(API + path, headers=_headers(), params=params, timeout=TIMEOUT, follow_redirects=True)
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError):
        return None


def _max_repositories() -> int:
    raw = os.getenv("SCOUT_MAX_REPOSITORIES", str(DEFAULT_MAX_REPOSITORIES)).strip()
    try:
        return max(1, min(int(raw), DEFAULT_MAX_REPOSITORIES))
    except ValueError:
        return DEFAULT_MAX_REPOSITORIES


def _dedicated_read_token() -> str:
    return os.getenv("SCOUT_GITHUB_READ_TOKEN", "").strip()


def _fetch_token_identity() -> tuple[str, str]:
    """Classify the dedicated read token's authenticated identity via GET /user.

    Returns ``(classification, login)``. The token value itself is never
    returned or logged. An absent dedicated token is not an error: public
    discovery remains available without a PAT.
    """
    token = _dedicated_read_token()
    if not token:
        return IDENTITY_ABSENT, ""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "autonomous-ai-scout/project-registry",
        "Authorization": f"Bearer {token}",
    }
    try:
        response = httpx.get(API + "/user", headers=headers, timeout=TIMEOUT, follow_redirects=True)
    except httpx.HTTPError:
        return IDENTITY_ENDPOINT_UNAVAILABLE, ""
    status = response.status_code
    if status == 401:
        return IDENTITY_AUTH_FAILURE, ""
    if status == 429 or (status == 403 and response.headers.get("X-RateLimit-Remaining") == "0"):
        return IDENTITY_RATE_LIMITED, ""
    if status == 403:
        return IDENTITY_AUTH_FAILURE, ""
    if status >= 400:
        return IDENTITY_ENDPOINT_UNAVAILABLE, ""
    try:
        payload = response.json()
    except ValueError:
        return IDENTITY_MALFORMED, ""
    if not isinstance(payload, dict):
        return IDENTITY_MALFORMED, ""
    login = payload.get("login")
    if not isinstance(login, str) or not login.strip():
        return IDENTITY_MALFORMED, ""
    return IDENTITY_VERIFIED, login.strip()


def _identity_permits_discovery(classification: str, login: str, owner: str) -> bool:
    """Gate owner-scoped discovery on a verified token identity (C-4).

    Emits a safe diagnostic that identifies the failure class and the
    authenticated login (never the token) so operators can fix configuration.
    """
    if classification == IDENTITY_VERIFIED and login.lower() == owner.lower():
        return True
    if classification == IDENTITY_VERIFIED:
        logger.warning(
            "SCOUT_GITHUB_READ_TOKEN identity mismatch: authenticated login %r does not match "
            "SCOUT_OWNER %r; repository discovery is unavailable and the last-known registry "
            "and profiles are preserved.",
            login,
            owner,
        )
    else:
        logger.warning(
            "SCOUT_GITHUB_READ_TOKEN identity verification failed (%s); repository discovery "
            "is unavailable and the last-known registry and profiles are preserved.",
            classification,
        )
    return False


def _owned_repository_page(owner: str, page: int) -> list[dict[str, Any]] | None:
    # Authenticated /user/repos is required for authorized private repositories.
    # affiliation=owner prevents collaborator/org repositories from entering the registry.
    # Callers must gate on _fetch_token_identity() first: a token belonging to a
    # different account must never be allowed to define this owner's inventory.
    if _dedicated_read_token():
        # Only a dedicated owner-scoped read token may call /user/repos.
        # GITHUB_TOKEN is repository-scoped and cannot enumerate the owner's account.
        data = gh_get("/user/repos", {"affiliation": "owner", "per_page": DEFAULT_PAGE_SIZE, "page": page, "sort": "updated"})
    else:
        # Public inventory remains available without a PAT; private repositories
        # are intentionally omitted until SCOUT_GITHUB_READ_TOKEN is configured.
        data = gh_get(f"/users/{owner}/repos", {"type": "owner", "per_page": DEFAULT_PAGE_SIZE, "page": page, "sort": "updated"})
    if data is None:
        return None
    return data if isinstance(data, list) else None


def discover_repositories(owner: str) -> list[dict[str, Any]] | None:
    """Discover all repositories owned by the configured account, including archived/forks.

    None means discovery was unavailable/incomplete; an empty list means a successful
    discovery returned no repositories. This distinction prevents transient API failures
    from being misclassified as mass repository deletion.
    """
    if _dedicated_read_token():
        # C-4: never let a misconfigured token define this owner's inventory.
        # A mismatched or unverifiable identity is unavailable, not a valid empty list.
        classification, login = _fetch_token_identity()
        if not _identity_permits_discovery(classification, login, owner):
            return None
    repositories: list[dict[str, Any]] = []
    seen: set[str] = set()
    max_repositories = _max_repositories()

    # Fetch one sentinel page beyond the configured cap. Reaching the cap is not
    # proof that discovery is complete; treating a truncated list as complete
    # could falsely mark every omitted repository as deleted.
    max_pages = (max_repositories + DEFAULT_PAGE_SIZE - 1) // DEFAULT_PAGE_SIZE
    for page in range(1, max_pages + 2):
        batch = _owned_repository_page(owner, page)
        if batch is None:
            return None
        if not batch:
            break
        for repo in batch:
            full_name = str(repo.get("full_name", "")).strip()
            if not full_name or full_name in seen:
                continue
            if str(repo.get("owner", {}).get("login", owner)).lower() != owner.lower():
                continue
            seen.add(full_name)
            repositories.append(repo)
            if len(repositories) > max_repositories:
                return None
        if len(batch) < DEFAULT_PAGE_SIZE:
            break
    return repositories


def _profile(repo: dict[str, Any]) -> dict[str, Any]:
    owner = repo.get("owner") or {}
    profile = {
        "id": repo.get("id"),
        "full_name": repo.get("full_name", ""),
        "name": repo.get("name", ""),
        "owner": owner.get("login", ""),
        "visibility": repo.get("visibility", "public"),
        "private": bool(repo.get("private", False)),
        "archived": bool(repo.get("archived", False)),
        "fork": bool(repo.get("fork", False)),
        "default_branch": repo.get("default_branch", ""),
        "language": repo.get("language"),
        "description": repo.get("description") or "",
        "updated_at": repo.get("updated_at"),
        "pushed_at": repo.get("pushed_at"),
        "open_issues_count": int(repo.get("open_issues_count") or 0),
        "html_url": repo.get("html_url", ""),
    }
    canonical = json.dumps(profile, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    profile["fingerprint"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return profile


def build_project_registry(owner: str, previous: dict[str, dict[str, Any]] | None = None) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Return current project profiles plus deterministic new/changed/removed sets."""
    previous = previous or {}
    discovered = discover_repositories(owner)
    if discovered is None:
        # Preserve the last known-good baseline on transient discovery failure.
        return dict(previous), {"new": [], "changed": [], "removed": [], "discovery_status": "unavailable"}

    current: dict[str, dict[str, Any]] = {}
    for repo in discovered:
        profile = _profile(repo)
        current[profile["full_name"]] = profile

    new = sorted(set(current) - set(previous))
    removed = sorted(set(previous) - set(current))
    changed = sorted(
        name
        for name in set(current) & set(previous)
        if current[name].get("fingerprint") != previous[name].get("fingerprint")
    )
    return current, {"new": new, "changed": changed, "removed": removed, "discovery_status": "complete"}
