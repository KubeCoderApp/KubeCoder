from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from kubecoder_contracts import RepoItem, RepoSort
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.metadata import MetadataStore
from kubecoder_controller.repos import GithubRepoFetcher, GithubUnavailable, RepoService

from .conftest import SAMPLE_CONFIG, FakeRepoFetcher


def _settings() -> Settings:
    return Settings(
        config_path=Path("/tmp/x.yaml"),
        namespace="kubecoder-prd",
        node_name="srvk8s4",
        api_token="t",
        github_token="gh",
        catalog_secret_name="cat",
    )


def _gh_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url="https://api.github.com", transport=httpx.MockTransport(handler)
    )


def _items() -> list[RepoItem]:
    return [
        RepoItem(
            repo="pvginkel/DesignAssistant",
            namespace="pvginkel",
            name="DesignAssistant",
            last_activity_at=datetime(2026, 6, 1, tzinfo=UTC),
        ),
        RepoItem(
            repo="pvginkel/DesignAssistantSpecs",
            namespace="pvginkel",
            name="DesignAssistantSpecs",
            last_activity_at=datetime(2026, 6, 10, tzinfo=UTC),
        ),
        RepoItem(
            repo="pvginkel/ElectronicsInventory",
            namespace="pvginkel",
            name="ElectronicsInventory",
            last_activity_at=datetime(2026, 1, 1, tzinfo=UTC),
        ),
    ]


def _service(tmp_path: Path, items: list[RepoItem] | None = None) -> RepoService:
    return RepoService(FakeRepoFetcher(items or _items()), MetadataStore(tmp_path))


def test_list_sorts_by_name(tmp_path: Path) -> None:
    result = asyncio.run(_service(tmp_path).list(sort=RepoSort.name))
    assert [r.name for r in result] == [
        "DesignAssistant",
        "DesignAssistantSpecs",
        "ElectronicsInventory",
    ]


def test_list_sorts_by_last_activity(tmp_path: Path) -> None:
    result = asyncio.run(_service(tmp_path).list(sort=RepoSort.last_activity))
    assert [r.name for r in result] == [
        "DesignAssistantSpecs",  # 2026-06-10, most recent
        "DesignAssistant",  # 2026-06-01
        "ElectronicsInventory",  # 2026-01-01
    ]


def test_list_paginates(tmp_path: Path) -> None:
    page1 = asyncio.run(_service(tmp_path).list(page=1, per_page=2))
    page2 = asyncio.run(_service(tmp_path).list(page=2, per_page=2))
    assert len(page1) == 2
    assert len(page2) == 1


def test_fuzzy_search_ranks_and_thresholds(tmp_path: Path) -> None:
    result = asyncio.run(_service(tmp_path).search("designassistant"))
    names = [r.name for r in result]
    # DesignAssistant (distance 0) ranks first; the Specs repo is within floor(15/3)=5;
    # ElectronicsInventory is far outside the threshold and is dropped.
    assert names == ["DesignAssistant", "DesignAssistantSpecs"]
    assert result[0].distance == 0
    assert "ElectronicsInventory" not in names


def test_fuzzy_search_empty_query(tmp_path: Path) -> None:
    assert asyncio.run(_service(tmp_path).search("   ")) == []


def test_fetcher_uses_authenticated_endpoint_for_own_user_and_skips_forbidden() -> None:
    # whitelist: pvginkel(user), netide(org); the token belongs to pvginkel
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/user":
            return httpx.Response(200, json={"login": "pvginkel"})
        if request.url.path == "/user/repos":  # authenticated → includes private repos
            assert request.url.params.get("affiliation") == "owner"
            return httpx.Response(
                200,
                json=[
                    {
                        "full_name": "pvginkel/DesignAssistant",
                        "name": "DesignAssistant",
                        "owner": {"login": "pvginkel"},
                        "private": True,
                        "pushed_at": None,
                    }
                ],
            )
        return httpx.Response(403, json={"message": "forbidden"})  # /orgs/netide/repos

    fetcher = GithubRepoFetcher(config, _settings(), _gh_client(handler))
    items = asyncio.run(fetcher.fetch_all())
    assert [i.repo for i in items] == ["pvginkel/DesignAssistant"]  # private repo included


def test_fetcher_other_user_uses_public_endpoint() -> None:
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/user":
            return httpx.Response(200, json={"login": "someone-else"})
        return httpx.Response(200, json=[])

    fetcher = GithubRepoFetcher(config, _settings(), _gh_client(handler))
    asyncio.run(fetcher.fetch_all())
    # pvginkel != token login → public per-user endpoint, not /user/repos
    assert "/users/pvginkel/repos" in seen
    assert "/user/repos" not in seen


def test_fetcher_raises_when_all_namespaces_fail() -> None:
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "forbidden"})  # incl. /user → login None

    fetcher = GithubRepoFetcher(config, _settings(), _gh_client(handler))
    with pytest.raises(GithubUnavailable):
        asyncio.run(fetcher.fetch_all())


def test_recents_from_mru(tmp_path: Path) -> None:
    store = MetadataStore(tmp_path)
    store.record_recent("pvginkel/DesignAssistant")
    store.record_recent("netide/Thing")
    service = RepoService(FakeRepoFetcher([]), store)
    recents = service.recents()
    assert [r.repo for r in recents] == ["netide/Thing", "pvginkel/DesignAssistant"]
    assert recents[0].namespace == "netide" and recents[0].name == "Thing"
