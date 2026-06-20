"""Repo discovery (R4/D047) — live GitHub enumeration, no cache.

``GET /repos`` enumerates every repo in the whitelisted namespaces live, with pagination
and a sort field; ``?q=`` fuzzy-ranks the same live list; ``/repos/recent`` reads the MRU
JSON on ZFS (metadata.py). The whitelist carries each namespace's ``kind`` (``user`` |
``org``), which selects the GitHub endpoint.

The GitHub HTTP is isolated behind :class:`GithubRepoFetcher` so the sort/paginate/fuzzy
logic in :class:`RepoService` is pure and testable with a fake fetcher.
"""

from __future__ import annotations

import logging
import unicodedata
from typing import Any, Protocol

import httpx
from rapidfuzz.distance import DamerauLevenshtein

from kubecoder_contracts import RepoItem, RepoSort, ScoredRepoItem

from .config import ControllerConfig, NamespaceKind, Settings, WhitelistNamespace
from .metadata import MetadataStore

logger = logging.getLogger(__name__)

GITHUB_PER_PAGE = 100
GITHUB_MAX_PAGES = 20  # safety cap (~2000 repos/namespace)


def _normalize(text: str) -> str:
    """NFD-decompose, strip combining diacritics, lowercase — so an accented or
    differently-cased query still matches its repo (e.g. ``café`` ↔ ``cafe``)."""
    decomposed = unicodedata.normalize("NFD", text)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return stripped.lower()


def _prefix_distance(query_token: str, data_token: str) -> int:
    """Prefix-anchored Damerau-Levenshtein: compare ``query_token`` against the equal-length
    prefix of ``data_token`` (or the whole token if it is shorter). Anchoring at the prefix
    lets a short query match a long repo name (``resis`` vs the ``resis`` prefix of
    ``resistor`` is distance 0) without paying for the unmatched tail, while a transposition
    still costs only one edit."""
    prefix = data_token[: len(query_token)]
    return DamerauLevenshtein.distance(query_token, prefix)


def _token_threshold(query_token: str) -> int:
    """Per-token edit budget: ``min(len // 4, 3)`` (1-3→0, 4-7→1, 8-11→2, 12+→3)."""
    return min(len(query_token) // 4, 3)


class GithubUnavailable(Exception):
    """GitHub enumeration failed for every whitelisted namespace → surfaced as 502."""


class RepoFetcher(Protocol):
    async def fetch_all(self) -> list[RepoItem]: ...


def _repo_item(raw: dict[str, Any]) -> RepoItem:
    owner = (raw.get("owner") or {}).get("login") or ""
    return RepoItem(
        repo=raw.get("full_name") or f"{owner}/{raw.get('name')}",
        namespace=owner,
        name=raw.get("name") or "",
        description=raw.get("description"),
        last_activity_at=raw.get("pushed_at"),
    )


class GithubRepoFetcher:
    """Fetches all whitelisted repos from GitHub, paginating each namespace fully."""

    def __init__(
        self, config: ControllerConfig, settings: Settings, client: httpx.AsyncClient
    ) -> None:
        self._config = config
        self._settings = settings
        self._client = client

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self._settings.github_token:
            headers["Authorization"] = f"Bearer {self._settings.github_token}"
        return headers

    async def fetch_all(self) -> list[RepoItem]:
        login = await self._token_login()
        items: list[RepoItem] = []
        failures = 0
        for entry in self._config.whitelist:
            try:
                items.extend(await self._fetch_namespace(entry, login))
            except (httpx.HTTPStatusError, httpx.RequestError) as exc:
                # A namespace the controller's token can't read (e.g. a 403 on a private
                # org) must not sink the whole listing — skip it and keep the reachable
                # repos. Only a total wipeout is surfaced (handled by the caller).
                failures += 1
                logger.warning("repo enumeration failed for %s: %s", entry.namespace, exc)
        if failures and failures == len(self._config.whitelist):
            raise GithubUnavailable("all whitelisted namespaces failed to enumerate")
        return items

    async def _token_login(self) -> str | None:
        """The login of the account the controller's token belongs to (for picking the
        authenticated `/user/repos` endpoint, which includes private repos). None if it
        can't be determined — callers then fall back to the public per-user endpoint."""
        if not self._settings.github_token:
            return None
        try:
            resp = await self._client.get("/user", headers=self._headers())
            resp.raise_for_status()
            return resp.json().get("login")
        except (httpx.HTTPStatusError, httpx.RequestError):
            return None

    def _namespace_request(
        self, entry: WhitelistNamespace, token_login: str | None
    ) -> tuple[str, dict[str, str]]:
        """The GitHub endpoint + extra params for a whitelisted namespace.

        Orgs use `/orgs/<o>/repos` (returns private repos the token can see). For a user
        that IS the token's own account, use the authenticated `/user/repos?affiliation=owner`
        so the user's PRIVATE repos are included; `/users/<u>/repos` is public-only and would
        miss them. Another user's namespace falls back to the public per-user endpoint."""
        if entry.kind == NamespaceKind.org:
            return f"/orgs/{entry.namespace}/repos", {}
        if token_login and entry.namespace.lower() == token_login.lower():
            return "/user/repos", {"affiliation": "owner"}
        return f"/users/{entry.namespace}/repos", {}

    async def _fetch_namespace(
        self, entry: WhitelistNamespace, token_login: str | None
    ) -> list[RepoItem]:
        path, extra = self._namespace_request(entry, token_login)
        out: list[RepoItem] = []
        for page in range(1, GITHUB_MAX_PAGES + 1):
            resp = await self._client.get(
                path,
                params={"per_page": GITHUB_PER_PAGE, "page": page, "sort": "pushed", **extra},
                headers=self._headers(),
            )
            resp.raise_for_status()
            batch = resp.json()
            if not batch:
                break
            out.extend(_repo_item(raw) for raw in batch)
            if len(batch) < GITHUB_PER_PAGE:
                break
        return out


def _sort_key(sort: RepoSort):
    if sort == RepoSort.last_activity:
        # most-recently-pushed first; missing pushed_at sinks to the bottom
        return lambda item: (item.last_activity_at is not None, item.last_activity_at), True
    return lambda item: item.repo.lower(), False


class RepoService:
    def __init__(self, fetcher: RepoFetcher, metadata_store: MetadataStore) -> None:
        self._fetcher = fetcher
        self._meta = metadata_store

    async def list(
        self, sort: RepoSort = RepoSort.name, page: int = 1, per_page: int = 50
    ) -> list[RepoItem]:
        items = await self._fetcher.fetch_all()
        key, reverse = _sort_key(sort)
        items.sort(key=key, reverse=reverse)
        start = max(page - 1, 0) * per_page
        return items[start : start + per_page]

    async def search(self, query: str) -> list[ScoredRepoItem]:
        """Token-based, prefix-anchored, typo-tolerant ranking over each repo's namespace +
        name only. AND across query tokens (every token must match), OR across the two data
        tokens (a token matches if it is within budget of the namespace OR the name). The
        scalar ``distance`` sums each query token's best (minimum) prefix-anchored Damerau
        distance across the two data tokens, so results sort best-match-first."""
        query_tokens = _normalize(query).split()
        if not query_tokens:
            return []
        items = await self._fetcher.fetch_all()
        scored: list[ScoredRepoItem] = []
        for item in items:
            data_tokens = (_normalize(item.namespace), _normalize(item.name))
            total = 0
            matched = True
            for query_token in query_tokens:
                best = min(_prefix_distance(query_token, data) for data in data_tokens)
                if best > _token_threshold(query_token):
                    matched = False
                    break
                total += best
            if matched:
                scored.append(
                    ScoredRepoItem(
                        distance=total,
                        repo=item.repo,
                        namespace=item.namespace,
                        name=item.name,
                        description=item.description,
                        last_activity_at=item.last_activity_at,
                    )
                )
        scored.sort(key=lambda item: (item.distance, item.repo.lower()))
        return scored

    def recents(self) -> list[RepoItem]:
        result: list[RepoItem] = []
        for repo in self._meta.recents():
            namespace, _, name = repo.partition("/")
            result.append(RepoItem(repo=repo, namespace=namespace, name=name or repo))
        return result
