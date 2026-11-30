"""C-4 regression tests: dedicated token identity must match SCOUT_OWNER.

A misconfigured ``SCOUT_GITHUB_READ_TOKEN`` belonging to a different GitHub
account must never be interpreted as a valid empty inventory. Discovery must
return unavailable, preserve the last-known-good registry/profiles, and emit
a safe diagnostic that never exposes the token value.

All GitHub API calls are mocked (httpx.get / gh_get). No live tokens are used.
Several tests are written behaviorally so they reproduce the original
vulnerability and fail against the pre-fix implementation.
"""
from __future__ import annotations

import logging
from typing import Any

import httpx
import pytest

from autonomous_agent import project_registry
from autonomous_agent.project_registry import build_project_registry, discover_repositories

API = "https://api.github.com"


def _repo(name: str, *, fingerprint_seed: str = "a") -> dict:
    return {
        "id": abs(hash(name)) % 1_000_000,
        "name": name.rsplit("/", 1)[-1],
        "full_name": name,
        "owner": {"login": "Pappu246"},
        "visibility": "public",
        "private": False,
        "archived": False,
        "fork": False,
        "default_branch": "main",
        "language": "Python",
        "description": fingerprint_seed,
        "updated_at": "2026-09-10T00:00:01Z",
        "pushed_at": "2026-09-10T00:00:00Z",
        "open_issues_count": 0,
        "html_url": f"https://github.com/{name}",
    }


class _FakeResponse:
    """Minimal httpx.Response stand-in for hermetic GitHub API mocks."""

    def __init__(self, status_code: int, payload: Any = None, headers: dict | None = None, bad_json: bool = False):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self._bad_json = bad_json

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            request = httpx.Request("GET", f"{API}/fake")
            raise httpx.HTTPStatusError(
                f"status {self.status_code}", request=request, response=httpx.Response(self.status_code, request=request)
            )

    def json(self) -> Any:
        if self._bad_json:
            raise ValueError("malformed json")
        return self._payload


def _fake_httpx_get(routes: dict[str, _FakeResponse], calls: list[str]):
    """Route exact API paths to fake responses; record call order."""
    exact = {API + path: resp for path, resp in routes.items()}

    def fake(url, headers=None, params=None, timeout=None, follow_redirects=None):
        calls.append(url)
        if url in exact:
            return exact[url]
        raise AssertionError(f"unexpected GitHub API URL in test: {url}")

    return fake


# ---------------------------------------------------------------------------
# Phase 4.1 / 4.2: correct identity and case-insensitive comparison
# ---------------------------------------------------------------------------


def test_correct_token_identity_allows_owner_scoped_discovery(monkeypatch):
    monkeypatch.setenv("SCOUT_GITHUB_READ_TOKEN", "dedicated-owner-token")
    calls: list[str] = []
    routes = {
        "/user": _FakeResponse(200, {"login": "Pappu246"}),
        "/user/repos": _FakeResponse(200, [_repo("Pappu246/private-project")]),
    }
    monkeypatch.setattr("autonomous_agent.project_registry.httpx.get", _fake_httpx_get(routes, calls))

    repos = discover_repositories("Pappu246")

    assert repos is not None
    assert repos[0]["full_name"] == "Pappu246/private-project"
    # Identity is verified before the owner-scoped inventory is requested.
    assert calls[0] == f"{API}/user"
    assert calls[1].startswith(f"{API}/user/repos")


def test_login_comparison_is_case_insensitive(monkeypatch):
    monkeypatch.setenv("SCOUT_GITHUB_READ_TOKEN", "dedicated-owner-token")
    calls: list[str] = []
    routes = {
        "/user": _FakeResponse(200, {"login": "pappu246"}),
        "/user/repos": _FakeResponse(200, [_repo("Pappu246/case-project")]),
    }
    monkeypatch.setattr("autonomous_agent.project_registry.httpx.get", _fake_httpx_get(routes, calls))

    repos = discover_repositories("Pappu246")

    assert repos is not None
    assert repos[0]["full_name"] == "Pappu246/case-project"


# ---------------------------------------------------------------------------
# Phase 4.3 / 4.4 / 4.10: wrong identity -> unavailable, registry preserved
# Behavioral: fails against the vulnerable implementation (reproduces C-4).
# ---------------------------------------------------------------------------


def test_wrong_token_identity_returns_unavailable(monkeypatch):
    monkeypatch.setenv("SCOUT_GITHUB_READ_TOKEN", "wrong-account-token")
    calls: list[str] = []
    routes = {
        "/user": _FakeResponse(200, {"login": "intruder-account"}),
        "/user/repos": _FakeResponse(200, []),
    }
    monkeypatch.setattr("autonomous_agent.project_registry.httpx.get", _fake_httpx_get(routes, calls))

    assert discover_repositories("Pappu246") is None
    # The wrong account's inventory must never be fetched as a fallback.
    assert f"{API}/user/repos" not in calls


def test_wrong_identity_preserves_previous_registry(monkeypatch):
    monkeypatch.setenv("SCOUT_GITHUB_READ_TOKEN", "wrong-account-token")
    routes = {
        "/user": _FakeResponse(200, {"login": "intruder-account"}),
        "/user/repos": _FakeResponse(200, []),
    }
    monkeypatch.setattr("autonomous_agent.project_registry.httpx.get", _fake_httpx_get(routes, []))

    previous = {"Pappu246/demo": {"full_name": "Pappu246/demo", "fingerprint": "known-good"}}
    projects, changes = build_project_registry("Pappu246", previous)

    assert projects == previous
    assert changes["discovery_status"] == "unavailable"


def test_mismatch_never_reports_complete_status(monkeypatch):
    monkeypatch.setenv("SCOUT_GITHUB_READ_TOKEN", "wrong-account-token")
    routes = {
        "/user": _FakeResponse(200, {"login": "intruder-account"}),
        "/user/repos": _FakeResponse(200, []),
    }
    monkeypatch.setattr("autonomous_agent.project_registry.httpx.get", _fake_httpx_get(routes, []))

    _, changes = build_project_registry("Pappu246", {})

    assert changes["discovery_status"] != "complete"
    assert changes["discovery_status"] == "unavailable"


# ---------------------------------------------------------------------------
# Phase 4.5 / 4.6: identity endpoint HTTP failure / malformed response
# Behavioral: also fail against the vulnerable implementation (reproduces C-4).
# ---------------------------------------------------------------------------


def test_identity_endpoint_http_failure_returns_unavailable(monkeypatch):
    monkeypatch.setenv("SCOUT_GITHUB_READ_TOKEN", "dedicated-owner-token")
    routes = {
        "/user": _FakeResponse(500, None),
        "/user/repos": _FakeResponse(200, []),
    }
    monkeypatch.setattr("autonomous_agent.project_registry.httpx.get", _fake_httpx_get(routes, []))

    assert discover_repositories("Pappu246") is None


def test_identity_network_failure_returns_unavailable(monkeypatch):
    monkeypatch.setenv("SCOUT_GITHUB_READ_TOKEN", "dedicated-owner-token")

    def boom(url, headers=None, params=None, timeout=None, follow_redirects=None):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr("autonomous_agent.project_registry.httpx.get", boom)

    assert discover_repositories("Pappu246") is None


def test_malformed_identity_response_returns_unavailable(monkeypatch):
    monkeypatch.setenv("SCOUT_GITHUB_READ_TOKEN", "dedicated-owner-token")
    routes = {
        "/user": _FakeResponse(200, {"no_login_field": True}),
        "/user/repos": _FakeResponse(200, []),
    }
    monkeypatch.setattr("autonomous_agent.project_registry.httpx.get", _fake_httpx_get(routes, []))

    assert discover_repositories("Pappu246") is None


def test_non_dict_identity_payload_returns_unavailable(monkeypatch):
    monkeypatch.setenv("SCOUT_GITHUB_READ_TOKEN", "dedicated-owner-token")
    routes = {
        "/user": _FakeResponse(200, ["not", "a", "user", "object"]),
        "/user/repos": _FakeResponse(200, []),
    }
    monkeypatch.setattr("autonomous_agent.project_registry.httpx.get", _fake_httpx_get(routes, []))

    assert discover_repositories("Pappu246") is None


# ---------------------------------------------------------------------------
# Phase 4.7 / 4.8: public fallback must keep working without a dedicated PAT
# ---------------------------------------------------------------------------


def test_missing_dedicated_token_uses_public_endpoint(monkeypatch):
    monkeypatch.delenv("SCOUT_GITHUB_READ_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    calls: list[str] = []
    routes = {"/users/Pappu246/repos": _FakeResponse(200, [_repo("Pappu246/public-project")])}
    monkeypatch.setattr("autonomous_agent.project_registry.httpx.get", _fake_httpx_get(routes, calls))

    repos = discover_repositories("Pappu246")

    assert repos is not None
    assert repos[0]["full_name"] == "Pappu246/public-project"
    assert calls == [f"{API}/users/Pappu246/repos"]
    # No PAT required: the identity endpoint is never consulted.
    assert not any(url.endswith("/user") for url in calls)


def test_public_discovery_works_with_repository_scoped_token(monkeypatch):
    monkeypatch.delenv("SCOUT_GITHUB_READ_TOKEN", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "repository-scoped-token")
    calls: list[str] = []
    captured_headers: list[dict] = []

    routes = {"/users/Pappu246/repos": _FakeResponse(200, [_repo("Pappu246/public-project")])}
    base_fake = _fake_httpx_get(routes, calls)

    def capturing_fake(url, headers=None, **kwargs):
        captured_headers.append(headers or {})
        return base_fake(url, headers=headers, **kwargs)

    monkeypatch.setattr("autonomous_agent.project_registry.httpx.get", capturing_fake)

    repos = discover_repositories("Pappu246")

    assert repos is not None
    assert repos[0]["full_name"] == "Pappu246/public-project"
    # Repository-scoped token may read public metadata; no identity gate applies.
    assert calls == [f"{API}/users/Pappu246/repos"]
    assert captured_headers[0].get("Authorization") == "Bearer repository-scoped-token"


# ---------------------------------------------------------------------------
# Phase 4.9: diagnostics must never contain the token value
# ---------------------------------------------------------------------------


def test_token_value_never_appears_in_logs(monkeypatch, caplog):
    token_value = "ghp_this-token-must-never-be-logged-123"
    monkeypatch.setenv("SCOUT_GITHUB_READ_TOKEN", token_value)
    routes = {
        "/user": _FakeResponse(200, {"login": "intruder-account"}),
        "/user/repos": _FakeResponse(200, []),
    }
    monkeypatch.setattr("autonomous_agent.project_registry.httpx.get", _fake_httpx_get(routes, []))

    with caplog.at_level(logging.WARNING, logger="autonomous_agent.project_registry"):
        result = discover_repositories("Pappu246")

    assert result is None
    assert token_value not in caplog.text
    assert "identity mismatch" in caplog.text
    assert "intruder-account" in caplog.text


# ---------------------------------------------------------------------------
# Phase 3: explicit failure classification
# ---------------------------------------------------------------------------


def test_identity_classification_absent_and_verified(monkeypatch):
    monkeypatch.delenv("SCOUT_GITHUB_READ_TOKEN", raising=False)
    classification, login = project_registry._fetch_token_identity()
    assert classification == project_registry.IDENTITY_ABSENT
    assert login == ""

    monkeypatch.setenv("SCOUT_GITHUB_READ_TOKEN", "dedicated-owner-token")
    routes = {"/user": _FakeResponse(200, {"login": "Pappu246"})}
    monkeypatch.setattr("autonomous_agent.project_registry.httpx.get", _fake_httpx_get(routes, []))
    classification, login = project_registry._fetch_token_identity()
    assert classification == project_registry.IDENTITY_VERIFIED
    assert login == "Pappu246"


def test_identity_classification_auth_failure_and_rate_limit(monkeypatch):
    monkeypatch.setenv("SCOUT_GITHUB_READ_TOKEN", "dedicated-owner-token")

    monkeypatch.setattr(
        "autonomous_agent.project_registry.httpx.get",
        lambda url, **kwargs: _FakeResponse(401, None),
    )
    classification, _ = project_registry._fetch_token_identity()
    assert classification == project_registry.IDENTITY_AUTH_FAILURE

    monkeypatch.setattr(
        "autonomous_agent.project_registry.httpx.get",
        lambda url, **kwargs: _FakeResponse(429, None),
    )
    classification, _ = project_registry._fetch_token_identity()
    assert classification == project_registry.IDENTITY_RATE_LIMITED

    monkeypatch.setattr(
        "autonomous_agent.project_registry.httpx.get",
        lambda url, **kwargs: _FakeResponse(403, None, headers={"X-RateLimit-Remaining": "0"}),
    )
    classification, _ = project_registry._fetch_token_identity()
    assert classification == project_registry.IDENTITY_RATE_LIMITED


def test_identity_classification_endpoint_unavailable_and_malformed(monkeypatch):
    monkeypatch.setenv("SCOUT_GITHUB_READ_TOKEN", "dedicated-owner-token")

    monkeypatch.setattr(
        "autonomous_agent.project_registry.httpx.get",
        lambda url, **kwargs: _FakeResponse(503, None),
    )
    classification, _ = project_registry._fetch_token_identity()
    assert classification == project_registry.IDENTITY_ENDPOINT_UNAVAILABLE

    monkeypatch.setattr(
        "autonomous_agent.project_registry.httpx.get",
        lambda url, **kwargs: _FakeResponse(200, None, bad_json=True),
    )
    classification, _ = project_registry._fetch_token_identity()
    assert classification == project_registry.IDENTITY_MALFORMED


def test_mismatch_classification_is_not_verified(monkeypatch):
    monkeypatch.setenv("SCOUT_GITHUB_READ_TOKEN", "dedicated-owner-token")
    routes = {"/user": _FakeResponse(200, {"login": "someone-else"})}
    monkeypatch.setattr("autonomous_agent.project_registry.httpx.get", _fake_httpx_get(routes, []))

    classification, login = project_registry._fetch_token_identity()
    assert classification == project_registry.IDENTITY_VERIFIED
    assert login == "someone-else"
    # The gate must reject this as a mismatch even though the token is valid.
    assert project_registry._identity_permits_discovery(classification, login, "Pappu246") is False
