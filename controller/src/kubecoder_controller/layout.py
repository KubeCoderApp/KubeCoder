"""The SINGLE on-disk env-layout derivation (D122, slice 058).

The ZFS pool root holds one **per-project ``<slug>/`` dir** for every project that has an env
(plus the ``system/`` dir — D061). Under each ``<slug>/`` sit two siblings:

    <zfs>/<slug>/envs/<hash>/...        # env-UNIQUE per-env storage (work/state/home/sidecars/meta)
    <zfs>/<slug>/repos/<repo-slug>/...  # env-SHARED clones (one working tree per shared repo URL)

The ``<slug>`` scopes the env folders (it is the slug half of the env-id, ``new_env_id``); the
``<hash>`` is the env's leaf. The env-id (the k8s object/label/DNS name) is UNCHANGED — only the
on-disk path nests. Every path site that used to build the flat ``<zfs>/<env-id>`` derives its
value HERE so the dirs the controller provisions (storage/metadata) and the dirs the pod
hostPath-mounts (podcomposer) can never drift (CT-20).

The helpers return **relative** :class:`~pathlib.PurePosixPath` values so BOTH a mount-side
``Path`` (joined under ``zfs_mount_path``) and a host-side string (joined under ``zfs_host_path``)
consume one source. Only ``naming.split_env_id`` is imported.
"""

from __future__ import annotations

from pathlib import PurePosixPath

from .naming import split_env_id

# The env-unique / env-shared sibling dirs under a project's ``<slug>/`` (D122).
ENVS_SUBDIR = "envs"
REPOS_SUBDIR = "repos"
# The worker's private state dir ``<slug>/envs/<hash>/state``, hostPath-mounted at the fixed
# literal ``/var/lib/kubecoder-worker`` on the dev container (D099 / slice 044). Here rather than
# on either of its two derivers — ``StorageManager`` provisions and chowns the dir, and
# ``MetadataStore`` reads the worker's session registry out of it — because ``storage.py`` imports
# ``metadata.py``, so a constant on either of them would close an import cycle.
STATE_DIRNAME = "state"


def project_rel_path(env_id: str) -> PurePosixPath:
    """The project's pool-root dir ``<slug>/`` (the parent of both ``envs/`` and ``repos/``)."""
    slug, _hash = split_env_id(env_id)
    return PurePosixPath(slug)


def env_rel_path(env_id: str) -> PurePosixPath:
    """The env's own storage dir ``<slug>/envs/<hash>`` (the nested replacement for the flat
    ``<env-id>`` folder)."""
    slug, hash_ = split_env_id(env_id)
    return PurePosixPath(slug) / ENVS_SUBDIR / hash_


def repos_rel_path(env_id: str) -> PurePosixPath:
    """The project's shared-clone root ``<slug>/repos`` (sibling of ``envs/``)."""
    slug, _hash = split_env_id(env_id)
    return PurePosixPath(slug) / REPOS_SUBDIR


def shared_repo_rel_path(env_id: str, repo_slug: str) -> PurePosixPath:
    """One shared clone ``<slug>/repos/<repo-slug>`` — mounted into every env of the project."""
    return repos_rel_path(env_id) / repo_slug


def env_id_from_env_path(env_path: PurePosixPath) -> str:
    """Reconstruct the env-id from a nested env dir ``<root>/<slug>/envs/<hash>`` (the inverse of
    :func:`env_rel_path`): ``<slug>-<hash>`` from the ``<hash>`` leaf name + the ``<slug>`` two
    levels up. The orphan sweep uses this — the leaf name alone (``<hash>``) is NOT the env-id."""
    return f"{env_path.parent.parent.name}-{env_path.name}"
