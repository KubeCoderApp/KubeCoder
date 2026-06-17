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
from typing import Any, Protocol

import httpx
from rapidfuzz.distance import Levenshtein

from kubecoder_contracts import RepoItem, RepoSort, ScoredRepoItem

from .config import ControllerConfig, NamespaceKind, Settings, WhitelistNamespace
from .metadata import MetadataStore

logger = logging.getLogger(__name__)

GITHUB_PER_PAGE = 100
GITHUB_MAX_PAGES = 20  # safety cap (~2000 repos/namespace)
FUZZY_DISTANCE_DIVISOR = 3  # max Levenshtein distance = floor(len(q) / divisor) — tunable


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
        items: list[RepoItem] = []
        failures = 0
        for entry in self._config.whitelist:
            try:
                items.extend(await self._fetch_namespace(entry))
            except (httpx.HTTPStatusError, httpx.RequestError) as exc:
                # A namespace the controller's token can't read (e.g. a 403 on a private
                # org) must not sink the whole listing — skip it and keep the reachable
                # repos. Only a total wipeout is surfaced (handled by the caller).
                failures += 1
                logger.warning("repo enumeration failed for %s: %s", entry.namespace, exc)
        if failures and failures == len(self._config.whitelist):
            raise GithubUnavailable("all whitelisted namespaces failed to enumerate")
        return items

    async def _fetch_namespace(self, entry: WhitelistNamespace) -> list[RepoItem]:
        base = "users" if entry.kind == NamespaceKind.user else "orgs"
        path = f"/{base}/{entry.namespace}/repos"
        out: list[RepoItem] = []
        for page in range(1, GITHUB_MAX_PAGES + 1):
            resp = await self._client.get(
                path,
                params={"per_page": GITHUB_PER_PAGE, "page": page, "sort": "pushed"},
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
        q = query.strip().lower()
        if not q:
            return []
        max_distance = len(q) // FUZZY_DISTANCE_DIVISOR
        items = await self._fetcher.fetch_all()
        scored: list[ScoredRepoItem] = []
        for item in items:
            distance = Levenshtein.distance(q, item.name.lower())
            if distance <= max_distance:
                scored.append(
                    ScoredRepoItem(
                        distance=distance,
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
