"""Facility images by digest (D274): the bring-up's registry lookup and the digest cache behind it.

A bring-up hands :meth:`ImageDigestResolver.resolve` the facility references the pod it is about to
compose carries (``PodComposer.facility_images``). Each one on a registry ``digestRegistries``
names is looked up there and composed as the tagless ``<repository>@<digest>``, which Kubernetes
pulls ``IfNotPresent``. A reference the registry does not resolve is composed at the digest this
cache last recorded for it, and one with no cached digest as written, pulling ``Always``. No other
registry is ever contacted, and nothing here fails a bring-up.

The same lookup answers the image-drift read: :meth:`ImageDigestResolver.drift` compares
the digests a running pod was composed at with what their tags resolve to now, touching no cache.

The cache is one ConfigMap in the controller's namespace (:data:`CACHE_CONFIG_MAP`), labelled
managed-by and carrying no env-id: the watch lists pods and Services only, so it is never read as an
environment's state.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

from kubecoder_contracts import ComposedImage, ImageDrift

from .constants import LABEL_MANAGED_BY, MANAGED_BY

if TYPE_CHECKING:
    from .config import DigestRegistryConfig
    from .k8s import K8sClient
    from .live import DigestPin

logger = logging.getLogger(__name__)

# Every manifest and index type a node pulling by tag accepts. Offered fewer, a registry answers
# with a manifest converted to one the request admits, under a digest no node that pulled the tag
# holds.
MANIFEST_ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)
DIGEST_HEADER = "Docker-Content-Digest"
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")

# One bring-up's lookups share this wall-clock budget; a reference reached after it is spent is
# not asked at all, so a registry that does not answer costs a bring-up about this much in total.
LOOKUP_BUDGET_SECONDS = 5.0

# The one pull policy the controller writes: on a reference composed as written because no digest
# was found for it, where its catalog entry declares none.
FALLBACK_PULL_POLICY = "Always"

CACHE_CONFIG_MAP = "kubecoder-image-digests"
# ConfigMap data keys admit no ``/`` or ``:``, so the reference→digest map is one JSON value.
CACHE_KEY = "digests.json"


@dataclass(frozen=True)
class PinnedImage:
    """What a facility reference is composed as: ``reference`` replaces it, and ``pull_policy``,
    when set, is written where the catalog entry declares none."""

    reference: str
    pull_policy: str | None = None


def _split(reference: str) -> tuple[str, str, str]:
    """``host/repository[:tag]`` → ``(host, repository, tag)``, the tag defaulting to ``latest``.
    Past the host no path component carries a ``:`` other than the tag separator."""
    host, _, rest = reference.partition("/")
    repository, sep, tag = rest.rpartition(":")
    if not sep:
        return host, rest, "latest"
    return host, repository, tag


def _cached_digests(stored: Any) -> dict[str, str]:
    """The reference→digest entries of the cache object ``stored`` — a ``V1ConfigMap`` in
    production, a dict in the fake — keeping only the entries a pod can be composed with."""
    data = stored.get("data") if isinstance(stored, dict) else stored.data
    raw = (data or {}).get(CACHE_KEY)
    if raw is None:
        return {}
    try:
        entries = json.loads(raw)
    except ValueError:
        logger.warning(
            "image digest cache %s holds no JSON; treating it as empty", CACHE_CONFIG_MAP
        )
        return {}
    if not isinstance(entries, dict):
        return {}
    return {
        ref: digest
        for ref, digest in entries.items()
        if isinstance(digest, str) and _DIGEST.fullmatch(digest)
    }


class ImageDigestResolver:
    """Resolves facility references to digests at bring-up and keeps the digest cache.

    ``references`` is every facility reference the running config names
    (``podcomposer.deployment_facility_images``); a cache write keeps only those. ``http`` and
    ``clock`` are test seams."""

    def __init__(
        self,
        registries: Sequence[DigestRegistryConfig],
        references: Iterable[str],
        k8s: K8sClient,
        http: httpx.Client | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._registries = {registry.host: registry for registry in registries}
        self._configured = frozenset(ref for ref in references if self._resolvable(ref))
        self._k8s = k8s
        self._http = http or httpx.Client()
        self._clock = clock
        # Bring-ups run concurrently on the pool; the cache's read-modify-write is serialized so
        # one bring-up's write cannot drop another's.
        self._cache_lock = threading.Lock()

    def close(self) -> None:
        self._http.close()

    def _resolvable(self, reference: str) -> bool:
        host, sep, rest = reference.partition("/")
        return bool(sep) and "@" not in rest and host in self._registries

    def resolve(
        self,
        env_id: str,
        references: Iterable[str],
        *,
        known: Mapping[str, PinnedImage] | None = None,
    ) -> dict[str, PinnedImage]:
        """Map each resolvable reference in ``references`` to what the pod is composed with,
        asking its registry once; a reference already in ``known`` is taken from it and not asked
        again. Returns ``known`` merged with the new entries. A reference on no configured registry
        is absent: it is composed as written."""
        pinned = dict(known or {})
        wanted = sorted({ref for ref in references if ref not in pinned and self._resolvable(ref)})
        if not wanted:
            return pinned
        resolved, failures = self._lookup_all(wanted)
        cached = self._record(resolved)
        fell_back: list[str] = []
        for ref in wanted:
            host, repository, _tag = _split(ref)
            if ref in resolved:
                pinned[ref] = PinnedImage(f"{host}/{repository}@{resolved[ref]}")
            elif ref in cached:
                pinned[ref] = PinnedImage(f"{host}/{repository}@{cached[ref]}")
                fell_back.append(f"{ref} at its cached {cached[ref]} ({failures[ref]})")
            else:
                pinned[ref] = PinnedImage(ref, FALLBACK_PULL_POLICY)
                fell_back.append(
                    f"{ref} as written, pulling {FALLBACK_PULL_POLICY} ({failures[ref]})"
                )
        if fell_back:
            logger.warning(
                "env %s: %d image reference(s) did not resolve to a current digest: %s",
                env_id,
                len(fell_back),
                "; ".join(fell_back),
            )
        return pinned

    def _lookup(self, reference: str, timeout: float) -> tuple[str | None, str]:
        """``(digest, "")`` for the digest ``reference``'s registry reports for its tag, else
        ``(None, why)``."""
        host, repository, tag = _split(reference)
        scheme = "http" if self._registries[host].plain_http else "https"
        try:
            response = self._http.head(
                f"{scheme}://{host}/v2/{repository}/manifests/{tag}",
                headers={"Accept": MANIFEST_ACCEPT},
                timeout=timeout,
            )
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            return None, f"no answer: {type(exc).__name__}"
        if response.status_code != httpx.codes.OK:
            return None, f"HTTP {response.status_code}"
        digest = response.headers.get(DIGEST_HEADER, "")
        if not _DIGEST.fullmatch(digest):
            return None, f"no sha256 {DIGEST_HEADER}"
        return digest, ""

    def _record(self, resolved: Mapping[str, str]) -> dict[str, str]:
        """Write ``resolved`` into the cache and return the digests it held before. The cache keeps
        only :attr:`_configured` references. A failed read returns nothing cached and writes
        nothing; a failed write is logged. Neither raises."""
        with self._cache_lock:
            try:
                stored = self._k8s.get_config_map(CACHE_CONFIG_MAP)
            except Exception as exc:  # noqa: BLE001 — the cache never fails a bring-up
                logger.warning("image digest cache %s unreadable: %s", CACHE_CONFIG_MAP, exc)
                return {}
            cached = {} if stored is None else _cached_digests(stored)
            updated = {
                ref: digest
                for ref, digest in {**cached, **resolved}.items()
                if ref in self._configured
            }
            if updated != cached:
                try:
                    self._k8s.apply_config_map(self._cache_body(updated))
                except Exception as exc:  # noqa: BLE001 — the cache never fails a bring-up
                    logger.warning("image digest cache %s not written: %s", CACHE_CONFIG_MAP, exc)
            return cached

    def current(self, references: Iterable[str]) -> dict[str, str]:
        """Map each resolvable reference in ``references`` to the digest its registry reports for
        its tag now, under one lookup budget. A reference that does not resolve is absent. Unlike
        :meth:`resolve` it neither reads nor writes the cache: it answers what the tag is, not what
        a pod would be composed with."""
        wanted = sorted({ref for ref in references if self._resolvable(ref)})
        if not wanted:
            return {}
        resolved, _failures = self._lookup_all(wanted)
        return resolved

    def drift(self, pinned: Iterable[DigestPin]) -> ImageDrift:
        """Compare each digest a running pod was composed at (``LivePod.pinned_images``) with the
        digest its catalog image's tag resolves to now. An image whose tag did not resolve is
        ``unchecked``, never ``stale``."""
        pins = sorted(pinned)
        now = self.current(pin.image for pin in pins)
        stale: list[ComposedImage] = []
        unchecked: list[ComposedImage] = []
        for pin in pins:
            row = ComposedImage(kind=pin.kind, name=pin.name, image=pin.image)
            if pin.image not in now:
                unchecked.append(row)
            elif now[pin.image] != pin.digest:
                stale.append(row)
        return ImageDrift(stale=stale, unchecked=unchecked)

    def _lookup_all(self, wanted: Sequence[str]) -> tuple[dict[str, str], dict[str, str]]:
        """Ask for each of ``wanted`` in sequence under one :data:`LOOKUP_BUDGET_SECONDS` budget:
        ``(resolved, failures)``, each reference landing in exactly one, a reference reached after
        the budget is spent not asked at all."""
        resolved: dict[str, str] = {}
        failures: dict[str, str] = {}
        deadline = self._clock() + LOOKUP_BUDGET_SECONDS
        for ref in wanted:
            remaining = deadline - self._clock()
            if remaining <= 0:
                failures[ref] = "lookup budget spent"
                continue
            digest, failure = self._lookup(ref, remaining)
            if digest is not None:
                resolved[ref] = digest
            else:
                failures[ref] = failure
        return resolved, failures

    def _cache_body(self, digests: Mapping[str, str]) -> dict[str, Any]:
        return {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": CACHE_CONFIG_MAP,
                "namespace": self._k8s.namespace,
                "labels": {LABEL_MANAGED_BY: MANAGED_BY},
            },
            "data": {CACHE_KEY: json.dumps(dict(digests), indent=2, sort_keys=True)},
        }
