"""The bring-up's facility-image digest lookup and its cache ConfigMap (slice 231, D274)."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from kubecoder_contracts import ComposedImage, ImageCarrierKind, ImageDrift
from kubecoder_controller.config import DigestRegistryConfig
from kubecoder_controller.constants import LABEL_MANAGED_BY
from kubecoder_controller.image_digests import (
    CACHE_CONFIG_MAP,
    CACHE_KEY,
    FALLBACK_PULL_POLICY,
    LOOKUP_BUDGET_SECONDS,
    ImageDigestResolver,
    PinnedImage,
)
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.live import DigestPin

from .conftest import FakeCoreV1, FakeRegistry, _api_exception, sample_digest

# The test's own registry: nothing in the controller names it.
REGISTRY = "images.test:5000"
DEV = f"{REGISTRY}/dev:latest"
LOCAL = f"{REGISTRY}/tools/local-home:v2"
OTHER = "upstream.example/postgres:18"
DEV_DIGEST = sample_digest("dev")
LOCAL_DIGEST = sample_digest("local")


def _resolver(
    core: FakeCoreV1,
    http: httpx.Client,
    *,
    registries: list[DigestRegistryConfig] | None = None,
    references: tuple[str, ...] = (DEV, LOCAL, OTHER),
    clock: Callable[[], float] | None = None,
) -> ImageDigestResolver:
    if registries is None:
        registries = [DigestRegistryConfig(host=REGISTRY, plain_http=True)]
    kwargs: dict[str, Any] = {} if clock is None else {"clock": clock}
    return ImageDigestResolver(
        registries, references, K8sClient("kubecoder-prd", core, None), http, **kwargs
    )


def _cache(core: FakeCoreV1) -> dict[str, str]:
    return json.loads(core.config_maps[CACHE_CONFIG_MAP]["data"][CACHE_KEY])


def _seed_cache(core: FakeCoreV1, entries: dict[str, str]) -> None:
    core.config_maps[CACHE_CONFIG_MAP] = {"data": {CACHE_KEY: json.dumps(entries)}}


def _answering(status: int, headers: dict[str, str] | None = None) -> httpx.Client:
    return httpx.Client(
        transport=httpx.MockTransport(lambda _request: httpx.Response(status, headers=headers))
    )


# --- resolution -----------------------------------------------------------------------


def test_a_reference_on_a_configured_registry_is_composed_at_its_tagless_digest() -> None:
    registry = FakeRegistry({DEV: DEV_DIGEST, LOCAL: LOCAL_DIGEST})
    pinned = _resolver(FakeCoreV1(), registry.http).resolve("env-1", [DEV, LOCAL])
    # No tag survives: Kubernetes derives the default policy from the tag, so ``dev:latest@…``
    # would still pull Always. No policy either — the digest defaults to IfNotPresent.
    assert pinned == {
        DEV: PinnedImage(f"{REGISTRY}/dev@{DEV_DIGEST}"),
        LOCAL: PinnedImage(f"{REGISTRY}/tools/local-home@{LOCAL_DIGEST}"),
    }


def test_the_lookup_is_a_manifest_head_admitting_every_manifest_and_index_type() -> None:
    # A narrower Accept can be answered with a converted manifest under a digest no node that
    # pulled the tag holds.
    registry = FakeRegistry({DEV: DEV_DIGEST})
    _resolver(FakeCoreV1(), registry.http).resolve("env-1", [DEV])
    [request] = registry.requests
    assert request.method == "HEAD"
    assert str(request.url) == f"http://{REGISTRY}/v2/dev/manifests/latest"
    accepted = {media.strip() for media in request.headers["Accept"].split(",")}
    assert accepted == {
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    }


def test_a_registry_not_declared_plain_http_is_asked_over_https() -> None:
    registry = FakeRegistry({DEV: DEV_DIGEST})
    resolver = _resolver(
        FakeCoreV1(), registry.http, registries=[DigestRegistryConfig(host=REGISTRY)]
    )
    resolver.resolve("env-1", [DEV])
    assert str(registry.requests[0].url).startswith(f"https://{REGISTRY}/v2/")


def test_an_untagged_reference_is_asked_for_latest() -> None:
    untagged = f"{REGISTRY}/dev"
    registry = FakeRegistry({DEV: DEV_DIGEST})
    pinned = _resolver(FakeCoreV1(), registry.http, references=(untagged,)).resolve(
        "env-1", [untagged]
    )
    assert registry.asked() == [DEV]
    assert pinned[untagged] == PinnedImage(f"{REGISTRY}/dev@{DEV_DIGEST}")


def test_with_no_registry_configured_nothing_resolves_and_nothing_is_contacted() -> None:
    core = FakeCoreV1()
    registry = FakeRegistry({DEV: DEV_DIGEST})
    pinned = _resolver(core, registry.http, registries=[]).resolve("env-1", [DEV, LOCAL])
    assert pinned == {}
    assert registry.requests == []
    assert CACHE_CONFIG_MAP not in core.config_maps


def test_no_other_registry_is_contacted() -> None:
    # A reference on a registry the config does not name is absent from the answer — composed as
    # written — and never asked about; nor is one already pinned to a digest.
    pinned_ref = f"{REGISTRY}/dev@{DEV_DIGEST}"
    registry = FakeRegistry({DEV: DEV_DIGEST})
    pinned = _resolver(FakeCoreV1(), registry.http).resolve("env-1", [DEV, OTHER, pinned_ref])
    assert set(pinned) == {DEV}
    assert registry.asked() == [DEV]


def test_each_reference_is_asked_once() -> None:
    registry = FakeRegistry({DEV: DEV_DIGEST, LOCAL: LOCAL_DIGEST})
    _resolver(FakeCoreV1(), registry.http).resolve("env-1", [DEV, LOCAL, DEV, LOCAL])
    assert sorted(registry.asked()) == sorted([DEV, LOCAL])


def test_a_known_reference_is_not_asked_again() -> None:
    registry = FakeRegistry({DEV: DEV_DIGEST, LOCAL: LOCAL_DIGEST})
    known = {DEV: PinnedImage(f"{REGISTRY}/dev@{sample_digest('earlier')}")}
    pinned = _resolver(FakeCoreV1(), registry.http).resolve("env-1", [DEV, LOCAL], known=known)
    assert registry.asked() == [LOCAL]
    assert pinned[DEV] == known[DEV]
    assert pinned[LOCAL] == PinnedImage(f"{REGISTRY}/tools/local-home@{LOCAL_DIGEST}")


# --- the fallback ---------------------------------------------------------------------

_UNRESOLVED: dict[str, Callable[[], httpx.Client]] = {
    "no answer": lambda: _down().http,
    "unknown tag": lambda: FakeRegistry().http,
    "server error": lambda: _answering(500),
    "credentials wanted": lambda: _answering(401),
    "no digest header": lambda: _answering(200),
    "a digest that is no sha256": lambda: _answering(200, {"Docker-Content-Digest": "md5:abc"}),
}


def _down() -> FakeRegistry:
    registry = FakeRegistry({DEV: DEV_DIGEST})
    registry.down = True
    return registry


@pytest.mark.parametrize("failure", sorted(_UNRESOLVED))
def test_an_unresolved_reference_is_composed_at_its_cached_digest(failure: str) -> None:
    core = FakeCoreV1()
    cached = sample_digest("cached")
    _seed_cache(core, {DEV: cached})
    pinned = _resolver(core, _UNRESOLVED[failure]()).resolve("env-1", [DEV])
    # The cached digest, with no policy: the node most likely holds it and does not pull.
    assert pinned == {DEV: PinnedImage(f"{REGISTRY}/dev@{cached}")}


@pytest.mark.parametrize("failure", sorted(_UNRESOLVED))
def test_an_unresolved_reference_with_nothing_cached_is_composed_as_written_pulling_always(
    failure: str,
) -> None:
    pinned = _resolver(FakeCoreV1(), _UNRESOLVED[failure]()).resolve("env-1", [DEV])
    assert pinned == {DEV: PinnedImage(DEV, FALLBACK_PULL_POLICY)}
    assert FALLBACK_PULL_POLICY == "Always"


def test_one_warning_names_each_fallback_and_what_it_fell_back_to(
    caplog: pytest.LogCaptureFixture,
) -> None:
    core = FakeCoreV1()
    cached = sample_digest("cached")
    _seed_cache(core, {DEV: cached})
    with caplog.at_level(logging.WARNING, logger="kubecoder_controller.image_digests"):
        _resolver(core, _down().http).resolve("env-1", [DEV, LOCAL])
    [record] = [r for r in caplog.records if r.name == "kubecoder_controller.image_digests"]
    message = record.getMessage()
    assert "env-1" in message
    assert f"{DEV} at its cached {cached}" in message
    assert f"{LOCAL} as written, pulling Always" in message


def test_a_resolved_bring_up_logs_no_warning(caplog: pytest.LogCaptureFixture) -> None:
    registry = FakeRegistry({DEV: DEV_DIGEST})
    with caplog.at_level(logging.WARNING, logger="kubecoder_controller.image_digests"):
        _resolver(FakeCoreV1(), registry.http).resolve("env-1", [DEV])
    assert caplog.records == []


def test_a_registry_that_does_not_answer_costs_one_budget_in_total() -> None:
    # The first lookup spends the whole budget timing out; the rest are not asked at all and fall
    # back, so a bring-up waits one budget, not one per image.
    now = [0.0]
    timeouts: list[Any] = []

    def hang(request: httpx.Request) -> httpx.Response:
        timeouts.append(request.extensions["timeout"])
        now[0] += LOOKUP_BUDGET_SECONDS
        raise httpx.ReadTimeout("no answer", request=request)

    third = f"{REGISTRY}/samba:latest"
    resolver = _resolver(
        FakeCoreV1(),
        httpx.Client(transport=httpx.MockTransport(hang)),
        references=(DEV, LOCAL, third),
        clock=lambda: now[0],
    )
    pinned = resolver.resolve("env-1", [DEV, LOCAL, third])
    assert len(timeouts) == 1
    assert timeouts[0]["read"] <= LOOKUP_BUDGET_SECONDS
    assert pinned == {ref: PinnedImage(ref, FALLBACK_PULL_POLICY) for ref in (DEV, LOCAL, third)}


# --- the cache ------------------------------------------------------------------------


def test_the_cache_is_one_configmap_labelled_managed_by_with_no_env_id() -> None:
    core = FakeCoreV1()
    registry = FakeRegistry({DEV: DEV_DIGEST, LOCAL: LOCAL_DIGEST})
    _resolver(core, registry.http).resolve("env-1", [DEV, LOCAL])
    body = core.config_maps[CACHE_CONFIG_MAP]
    assert body["metadata"]["labels"] == {LABEL_MANAGED_BY: "kubecoder"}
    assert body["metadata"]["namespace"] == "kubecoder-prd"
    assert _cache(core) == {DEV: DEV_DIGEST, LOCAL: LOCAL_DIGEST}


def test_a_fresh_resolver_composes_at_the_digest_an_earlier_one_cached() -> None:
    # A controller restart is the common case: the cache is the ConfigMap, not the process.
    core = FakeCoreV1()
    _resolver(core, FakeRegistry({DEV: DEV_DIGEST}).http).resolve("env-1", [DEV])
    pinned = _resolver(core, _down().http).resolve("env-2", [DEV])
    assert pinned == {DEV: PinnedImage(f"{REGISTRY}/dev@{DEV_DIGEST}")}


def test_a_new_digest_replaces_the_cached_one() -> None:
    core = FakeCoreV1()
    _seed_cache(core, {DEV: sample_digest("old")})
    _resolver(core, FakeRegistry({DEV: DEV_DIGEST}).http).resolve("env-1", [DEV])
    assert _cache(core) == {DEV: DEV_DIGEST}


def test_the_cache_keeps_only_references_the_config_names() -> None:
    # An entry for a reference the running config dropped goes at the next write; an entry for one
    # it still names but this bring-up did not use stays.
    core = FakeCoreV1()
    dropped = f"{REGISTRY}/retired:latest"
    _seed_cache(core, {dropped: sample_digest("retired"), LOCAL: LOCAL_DIGEST})
    _resolver(core, FakeRegistry({DEV: DEV_DIGEST}).http).resolve("env-1", [DEV])
    assert _cache(core) == {DEV: DEV_DIGEST, LOCAL: LOCAL_DIGEST}


class _CountingWrites(FakeCoreV1):
    def __init__(self) -> None:
        super().__init__()
        self.writes = 0

    def create_namespaced_config_map(self, _ns: str, body: Any, **kw: Any) -> Any:
        self.writes += 1
        return super().create_namespaced_config_map(_ns, body, **kw)


def test_an_unchanged_cache_is_not_rewritten() -> None:
    core = _CountingWrites()
    registry = FakeRegistry({DEV: DEV_DIGEST})
    resolver = _resolver(core, registry.http)
    resolver.resolve("env-1", [DEV])
    resolver.resolve("env-2", [DEV])
    assert core.writes == 1


class _UnreadableCache(FakeCoreV1):
    def read_namespaced_config_map(self, name: str, _ns: str, **_kw: Any) -> Any:
        raise _api_exception(503)


class _UnwritableCache(FakeCoreV1):
    def create_namespaced_config_map(self, _ns: str, body: Any, **_kw: Any) -> Any:
        raise _api_exception(403)


def test_an_unreadable_cache_costs_only_the_cached_digest() -> None:
    # The resolved reference still pins; the unresolved one has no cached digest to fall back to;
    # nothing is written over a cache this pass could not read.
    core = _UnreadableCache()
    pinned = _resolver(core, FakeRegistry({DEV: DEV_DIGEST}).http).resolve("env-1", [DEV, LOCAL])
    assert pinned == {
        DEV: PinnedImage(f"{REGISTRY}/dev@{DEV_DIGEST}"),
        LOCAL: PinnedImage(LOCAL, FALLBACK_PULL_POLICY),
    }
    assert CACHE_CONFIG_MAP not in core.config_maps


def test_an_unwritable_cache_never_fails_resolution() -> None:
    pinned = _resolver(_UnwritableCache(), FakeRegistry({DEV: DEV_DIGEST}).http).resolve(
        "env-1", [DEV]
    )
    assert pinned == {DEV: PinnedImage(f"{REGISTRY}/dev@{DEV_DIGEST}")}


def test_a_cache_that_is_not_json_reads_as_empty_and_is_rewritten() -> None:
    core = FakeCoreV1()
    core.config_maps[CACHE_CONFIG_MAP] = {"data": {CACHE_KEY: "{not json"}}
    _resolver(core, FakeRegistry({DEV: DEV_DIGEST}).http).resolve("env-1", [DEV])
    assert _cache(core) == {DEV: DEV_DIGEST}


def test_a_cached_entry_that_is_no_sha256_digest_is_never_composed() -> None:
    core = FakeCoreV1()
    _seed_cache(core, {DEV: "latest"})
    pinned = _resolver(core, _down().http).resolve("env-1", [DEV])
    assert pinned == {DEV: PinnedImage(DEV, FALLBACK_PULL_POLICY)}


# --- the image-drift read ---------------------------------------------------------------


def test_current_answers_each_tag_once_and_touches_no_cache() -> None:
    core = FakeCoreV1()
    registry = FakeRegistry({DEV: DEV_DIGEST, LOCAL: LOCAL_DIGEST})
    current = _resolver(core, registry.http).current([DEV, LOCAL, DEV, OTHER])
    assert current == {DEV: DEV_DIGEST, LOCAL: LOCAL_DIGEST}
    assert sorted(registry.asked()) == sorted([DEV, LOCAL])
    assert CACHE_CONFIG_MAP not in core.config_maps


def _container(name: str, image: str, digest: str) -> DigestPin:
    return DigestPin(ImageCarrierKind.container, name, image, digest)


def _volume(name: str, image: str, digest: str) -> DigestPin:
    return DigestPin(ImageCarrierKind.image_volume, name, image, digest)


def _row(pin: DigestPin) -> ComposedImage:
    return ComposedImage(kind=pin.kind, name=pin.name, image=pin.image)


def test_drift_names_each_container_whose_tag_has_moved_on() -> None:
    registry = FakeRegistry({DEV: DEV_DIGEST, LOCAL: LOCAL_DIGEST})
    dev = _container("dev", DEV, sample_digest("dev-before"))
    home_seed = _container("home-seed", DEV, sample_digest("dev-before"))
    drift = _resolver(FakeCoreV1(), registry.http).drift(
        [dev, home_seed, _volume("home-local", LOCAL, LOCAL_DIGEST)]
    )
    assert drift == ImageDrift(stale=[_row(dev), _row(home_seed)])
    # The dev container and the home-seed init share one tag, asked about once.
    assert sorted(registry.asked()) == sorted([DEV, LOCAL])


def test_drift_names_an_image_volume_whose_tag_has_moved_on() -> None:
    # Slice 253: the local-home tag moved and the dev container's did not. The volume's row
    # follows the containers', and says it is a volume.
    registry = FakeRegistry({DEV: DEV_DIGEST, LOCAL: sample_digest("local-now")})
    drift = _resolver(FakeCoreV1(), registry.http).drift(
        [_volume("home-local", LOCAL, LOCAL_DIGEST), _container("dev", DEV, DEV_DIGEST)]
    )
    assert drift == ImageDrift(
        stale=[ComposedImage(kind=ImageCarrierKind.image_volume, name="home-local", image=LOCAL)]
    )
    assert drift.model_dump(mode="json", by_alias=True) == {
        "stale": [{"kind": "image-volume", "name": "home-local", "image": LOCAL}],
        "unchecked": [],
    }


def test_a_container_and_a_volume_of_one_name_are_two_rows() -> None:
    registry = FakeRegistry({DEV: DEV_DIGEST, LOCAL: LOCAL_DIGEST})
    container = _container("shared", DEV, sample_digest("dev-before"))
    volume = _volume("shared", LOCAL, sample_digest("local-before"))
    drift = _resolver(FakeCoreV1(), registry.http).drift([volume, container])
    assert drift == ImageDrift(stale=[_row(container), _row(volume)])


def test_a_tag_the_registry_does_not_answer_for_is_unchecked_not_stale() -> None:
    # A cached digest is no answer here: the read is about the tag now, not what a bring-up would
    # fall back to.
    core = FakeCoreV1()
    _seed_cache(core, {DEV: DEV_DIGEST})
    dev = _container("dev", DEV, sample_digest("dev-before"))
    drift = _resolver(core, _down().http).drift([dev])
    assert drift == ImageDrift(unchecked=[_row(dev)])
    assert _cache(core) == {DEV: DEV_DIGEST}


def test_a_registry_that_does_not_answer_costs_the_drift_read_one_budget() -> None:
    now = [0.0]

    def hang(request: httpx.Request) -> httpx.Response:
        now[0] += LOOKUP_BUDGET_SECONDS
        raise httpx.ReadTimeout("no answer", request=request)

    resolver = _resolver(
        FakeCoreV1(), httpx.Client(transport=httpx.MockTransport(hang)), clock=lambda: now[0]
    )
    dev = _container("dev", DEV, DEV_DIGEST)
    local_home = _volume("home-local", LOCAL, LOCAL_DIGEST)
    drift = resolver.drift([local_home, dev])
    assert now[0] == LOOKUP_BUDGET_SECONDS
    assert drift == ImageDrift(unchecked=[_row(dev), _row(local_home)])


def test_a_pod_with_nothing_pinned_asks_nothing() -> None:
    registry = FakeRegistry({DEV: DEV_DIGEST})
    assert _resolver(FakeCoreV1(), registry.http).drift([]) == ImageDrift()
    assert registry.requests == []
