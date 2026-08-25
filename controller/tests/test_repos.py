from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from kubecoder_contracts import RepoItem, RepoSort
from kubecoder_controller.auth import ClientRegistry
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.metadata import MetadataStore
from kubecoder_controller.repos import GithubRepoFetcher, GithubUnavailable, RepoService

from .conftest import SAMPLE_CONFIG, FakeRepoFetcher


def _settings() -> Settings:
    return Settings(
        config_path=Path("/tmp/x.yaml"),
        namespace="kubecoder-prd",
        node_name="srvk8s4",
        clients=ClientRegistry({"bot": "t"}),
        github_token="gh",
        catalog_secret_name="cat",
        deployment_id="2026-07-13 09:41:07Z",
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


def _fuzzy_items() -> list[RepoItem]:
    return [
        RepoItem(
            repo="pvginkel/DesignAssistant",
            namespace="pvginkel",
            name="DesignAssistant",
            description="A widget for great design",
        ),
        RepoItem(
            repo="pvginkel/DesignAssistantSpecs",
            namespace="pvginkel",
            name="DesignAssistantSpecs",
        ),
        RepoItem(
            repo="pvginkel/Resistors",
            namespace="pvginkel",
            name="Resistors",
        ),
        RepoItem(
            repo="netide/Thing",
            namespace="netide",
            name="Thing",
        ),
    ]


def _fuzzy_service(tmp_path: Path) -> RepoService:
    return _service(tmp_path, _fuzzy_items())


def test_fuzzy_search_matches_owner_token(tmp_path: Path) -> None:
    # An owner-token query matches every repo in that namespace via the namespace data token.
    result = asyncio.run(_fuzzy_service(tmp_path).search("pvginkel"))
    repos = {r.repo for r in result}
    assert repos == {
        "pvginkel/DesignAssistant",
        "pvginkel/DesignAssistantSpecs",
        "pvginkel/Resistors",
    }
    assert "netide/Thing" not in repos


def test_fuzzy_search_matches_name_token(tmp_path: Path) -> None:
    # A name-token query matches the same repo via the name data token; the prefix anchor
    # lets a name-only query hit (and the trailing "Specs" repo is within the prefix budget).
    result = asyncio.run(_fuzzy_service(tmp_path).search("designassistant"))
    names = [r.name for r in result]
    assert names[0] == "DesignAssistant"
    assert result[0].distance == 0
    assert "DesignAssistant" in names and "DesignAssistantSpecs" in names
    assert "Thing" not in names


def test_fuzzy_search_ignores_description(tmp_path: Path) -> None:
    # "widget" appears only in DesignAssistant's description — never the namespace or name —
    # so it matches nothing. The namespace+name boundary holds.
    assert asyncio.run(_fuzzy_service(tmp_path).search("widget")) == []


def test_fuzzy_search_prefix_anchored(tmp_path: Path) -> None:
    # "resis" is the 5-char prefix of "resistors" → distance 0 against the prefix.
    result = asyncio.run(_fuzzy_service(tmp_path).search("resis"))
    assert [r.repo for r in result] == ["pvginkel/Resistors"]
    assert result[0].distance == 0


def test_fuzzy_search_tolerates_substitution(tmp_path: Path) -> None:
    # "rezis" → "resis" prefix is one substitution; the 5-char query's budget is min(5//4,3)=1.
    result = asyncio.run(_fuzzy_service(tmp_path).search("rezis"))
    assert [r.repo for r in result] == ["pvginkel/Resistors"]
    assert result[0].distance == 1


def test_fuzzy_search_tolerates_transposition(tmp_path: Path) -> None:
    # "rseis" ↔ "resis" prefix is one adjacent transposition — a single Damerau edit, within
    # the 5-char query's budget of 1.
    result = asyncio.run(_fuzzy_service(tmp_path).search("rseis"))
    assert [r.repo for r in result] == ["pvginkel/Resistors"]
    assert result[0].distance == 1


def test_fuzzy_search_multi_token_and_matches(tmp_path: Path) -> None:
    # Every query token must match the namespace OR the name: "pvginkel" hits the namespace,
    # "design" hits the name prefix of DesignAssistant*.
    result = asyncio.run(_fuzzy_service(tmp_path).search("pvginkel design"))
    repos = {r.repo for r in result}
    assert repos == {"pvginkel/DesignAssistant", "pvginkel/DesignAssistantSpecs"}


def test_fuzzy_search_multi_token_and_excludes(tmp_path: Path) -> None:
    # "widget" matches neither namespace nor name of any repo, so the AND fails everywhere.
    assert asyncio.run(_fuzzy_service(tmp_path).search("pvginkel widget")) == []


def test_fuzzy_search_empty_query(tmp_path: Path) -> None:
    assert asyncio.run(_fuzzy_service(tmp_path).search("   ")) == []


def test_fuzzy_search_threshold_three_char_tolerates_zero(tmp_path: Path) -> None:
    # A 3-char query has budget min(3//4,3)=0 — a single typo against the prefix drops it.
    items = [RepoItem(repo="acme/cat", namespace="acme", name="cat")]
    service = _service(tmp_path, items)
    assert [r.repo for r in asyncio.run(service.search("cat"))] == ["acme/cat"]
    assert asyncio.run(service.search("car")) == []


def test_fuzzy_search_threshold_four_char_tolerates_one(tmp_path: Path) -> None:
    # A 4-char query has budget min(4//4,3)=1 — one typo against the prefix still matches.
    items = [RepoItem(repo="acme/cart", namespace="acme", name="cart")]
    service = _service(tmp_path, items)
    assert [r.repo for r in asyncio.run(service.search("cart"))] == ["acme/cart"]
    assert [r.repo for r in asyncio.run(service.search("carx"))] == ["acme/cart"]


def test_fuzzy_search_diacritics_insensitive(tmp_path: Path) -> None:
    # Pins the NFD-decompose + strip-combining branch of _normalize: an unaccented query
    # matches an accented repo name, and an accented query matches it too ("café" ↔ "cafe").
    items = [RepoItem(repo="acme/café", namespace="acme", name="café")]
    service = _service(tmp_path, items)
    assert [r.repo for r in asyncio.run(service.search("cafe"))] == ["acme/café"]
    assert [r.repo for r in asyncio.run(service.search("café"))] == ["acme/café"]


def test_fuzzy_search_best_match_first(tmp_path: Path) -> None:
    # Exact prefix (distance 0) sorts ahead of a one-edit match (distance 1).
    items = [
        RepoItem(repo="acme/carx", namespace="acme", name="carx"),
        RepoItem(repo="acme/cart", namespace="acme", name="cart"),
    ]
    result = asyncio.run(_service(tmp_path, items).search("cart"))
    assert [r.repo for r in result] == ["acme/cart", "acme/carx"]
    assert [r.distance for r in result] == [0, 1]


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
