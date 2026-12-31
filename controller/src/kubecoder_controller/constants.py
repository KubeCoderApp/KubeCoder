"""Shared labels + naming the controller stamps on every per-env object so it can find
and reconstruct them later (there is no database — state is the labelled objects plus the
per-env ``metadata.json`` on ZFS, D046).
"""

from __future__ import annotations

MANAGED_BY = "kubecoder"

# Every controller-created object carries exactly these two labels (D046): managed-by (so
# the watch + reconstruction can select them all) and the env-id (so they correlate to an
# environment). Everything else about an env is derived from metadata.json + the on-disk
# manifest + live object state.
LABEL_MANAGED_BY = "app.kubernetes.io/managed-by"
LABEL_ENV_ID = "homelab.local/env-id"

# HTTP->HTTPS edge offload (D086, slice 026): a distinguishing marker the controller stamps on
# every per-port "front" Service IN ADDITION to the two D046 labels. The value is the offloaded
# port name (already RFC-1123 + unique within the env), so the marker doubles as a per-port
# discriminator. The watch keys the env's main-Service cache slot ONLY off non-marker Services
# (F1), and the marker drives the front-Service set-reconcile enumeration + teardown-by-label.
LABEL_FRONT_SERVICE = "kubecoder.local/front-service"

# The deployment that composed a pod (D156, slice 083): a controller-internal pod annotation (NOT a
# wire contract) carrying the composing controller's own deployment id verbatim — opaque, compared
# never parsed. Stamped on EVERY env pod (the id is never empty — `config._resolve_deployment_id`)
# and read back off the running pod by the boot roll, which restarts every env whose stamp differs
# from the controller's own (a missing stamp — every pre-slice pod — reads as stale).
#
# It lives here, not next to the composer's two other controller-internal annotations, because both
# the writer (``podcomposer``) and the reader (``live``) need it, and ``live`` must not import
# ``podcomposer``: ``k8s.py`` imports ``live``, so pulling the composer (and with it ``config``,
# ``gitclient``, ``manifest_reader``) into it would grow an import cycle. This module imports
# nothing at all, which is what makes it safe for ``live`` to depend on — the same reason the labels
# below are here rather than in the composer that stamps them.
DEPLOYMENT_ID_ANNOTATION = "kubecoder.local/deployment-id"

# The image each digest-composed container's catalog entry wrote (D274): a controller-internal pod
# annotation, a JSON object keyed by container name, present only when some container was composed
# at a digest. ``live`` reads it so a pulling container is reported by its repository and tag, never
# by digest. Here rather than in the composer for the reason given above.
CATALOG_IMAGES_ANNOTATION = "kubecoder.local/catalog-images"

# The image each digest-composed image volume's catalog entry wrote (D274): the same record as
# CATALOG_IMAGES_ANNOTATION, keyed by volume name. ``live`` reports no image volume's digest for a
# pod without it.
CATALOG_IMAGE_VOLUMES_ANNOTATION = "kubecoder.local/catalog-image-volumes"

# The lease a scheduled timer run's start took on an overflow slot above the node's cap (slice 240):
# a controller-internal pod annotation whose value is the id of the timer whose run took it. Only
# the composer of an overflow start writes it, and no pod inherits it from the one it replaces.
# Here for the reason given above.
OVERFLOW_LEASE_ANNOTATION = "kubecoder.local/overflow-lease"

# The checksum of each Secret value the pod reads only at its start: a controller-internal pod
# annotation, a JSON object of Secret name → key → checksum (:mod:`.secret_checksums`). It says what
# THIS pod started with, so it stands on the pod and in no record that outlives it. Every env pod
# carries it, one that reads no such value as ``{}``, and the boot roll restarts an env whose
# checksums no longer match the cluster's values. Here for the reason given above.
SECRET_CHECKSUMS_ANNOTATION = "kubecoder.local/secret-checksums"

# The name prefix of a pod's shared-clone hostPath volumes, ``sharedrepo-<repo-slug>`` (D122):
# ``podcomposer`` names each shared repo's volume with it, and ``live`` reads the slug back off a
# running pod's mounts to find where that pod's shared checkouts live. Here for the reason given
# above.
SHARED_REPO_VOLUME_PREFIX = "sharedrepo-"

# Selector for "all objects this controller manages".
MANAGED_SELECTOR = f"{LABEL_MANAGED_BY}={MANAGED_BY}"


def env_labels(env_id: str) -> dict[str, str]:
    return {LABEL_MANAGED_BY: MANAGED_BY, LABEL_ENV_ID: env_id}


def front_service_labels(env_id: str, port_name: str) -> dict[str, str]:
    """The labels on an offloaded port's front Service: both D046 labels PLUS the front-service
    marker carrying the port name (F1, slice 026)."""
    return {**env_labels(env_id), LABEL_FRONT_SERVICE: port_name}


def front_service_selector(env_id: str) -> str:
    """A label selector enumerating exactly THIS env's front Services: the env-id equality term
    AND the front-service marker presence term (doubly-scoped so it can never match the main
    Service — no marker — nor a peer env). Drives list_front_services / the reconcile delete pass
    / teardown (slice 026)."""
    return f"{LABEL_ENV_ID}={env_id},{LABEL_FRONT_SERVICE}"
