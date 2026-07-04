"""Per-env ``metadata.json`` on the ZFS share + the recents MRU file (D046).

The env's ZFS folder is the durable home for the small amount of state that can't be
derived from live k8s objects: identity (``envId``/``repo``), ``createdAt``, and the
controller-managed desired-op marker (``create|start|stop|delete``) that — together with
live pod/service state — derives ``status`` (status.py). The env's *shape* is NOT stored
here; it is read from the on-disk ``.kubecoder/config.yaml`` on every reconstitution
(D045, manifest_reader.py).

Layout on the share::

    <zfs>/<env-id>/metadata.json
    <zfs>/<env-id>/work/...            # checkouts (the manifest lives in the primary repo)
    <zfs>/<env-id>/<service subfolder>/ ...   # capability/service subfolders (StorageManager, 3b)
    <zfs>/system/recents.json          # the repo MRU (no ConfigMap — D046/D061)

The shared home lives at ``<zfs>/system/home`` (StorageManager); all system/shared state
sits under ``<zfs>/system/`` so the pool root holds only env folders (D061).

Writes are atomic (tmp + rename) so a concurrent read never sees a partial file.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, model_validator
from pydantic.alias_generators import to_camel

from kubecoder_contracts import ErrorInfo

from .config import SYSTEM_SUBDIR

METADATA_FILENAME = "metadata.json"
RECENTS_FILENAME = "recents.json"
RECENTS_LIMIT = 10


class EnvOp(StrEnum):
    """The desired lifecycle operation the controller last recorded for an env. ``status``
    is a pure function of this marker + live pod/service state (status.py)."""

    create = "create"
    start = "start"
    stop = "stop"
    delete = "delete"


class EnvMetadata(BaseModel):
    """The durable per-env record (identity + lifecycle), persisted as ``metadata.json``."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="ignore")

    env_id: str
    repo: str  # owner/Name — the create reference
    op: EnvOp
    created_at: datetime
    # When the current ``op`` was last recorded — the grace anchor the recovery pass measures
    # against (slice 023, D1). Stamped in ``new_metadata`` and refreshed on every ``set_op`` so a
    # legitimate ``/start`` resets the grace window. ``created_at`` is set once and never
    # re-stamped, so it is the wrong anchor for a long-lived env that is later ``/start``ed.
    op_set_at: datetime = None  # type: ignore[assignment]  # the validator fills it from created_at
    # Set when an async bring-up/teardown fails (clone/compose/apply): with no live pod to
    # read a Failed phase from, the error is recorded here so status derives `error` and the
    # env is retained for inspection (controller-api.md state machine). Cleared on a retry.
    last_error: ErrorInfo | None = None
    # The optional operator-set display name (slice 052). None when unset — the env falls back to
    # its ``env_id`` everywhere. Always unset at create (``new_metadata`` never sets it); set or
    # cleared via ``set_name``. An old ``metadata.json`` without the field loads cleanly
    # (``extra="ignore"``).
    name: str | None = None

    @model_validator(mode="after")
    def _default_op_set_at(self) -> EnvMetadata:
        # Pre-slice-023 ``metadata.json`` files carry no ``opSetAt`` (``extra="ignore"`` drops
        # unknowns and absent fields default to None here); fall back to ``created_at`` so they
        # validate cleanly. Those envs are healthy / have pods, so the recovery pass never fires
        # on them and the fallback is never load-bearing (D1).
        if self.op_set_at is None:
            object.__setattr__(self, "op_set_at", self.created_at)
        return self


class MetadataStore:
    """Reads/writes per-env ``metadata.json`` and the recents MRU on the mounted ZFS share."""

    def __init__(self, zfs_root: Path) -> None:
        self._root = zfs_root

    @property
    def root(self) -> Path:
        return self._root

    # --- env folders -------------------------------------------------------------------

    def env_dir(self, env_id: str) -> Path:
        return self._root / env_id

    def metadata_path(self, env_id: str) -> Path:
        return self.env_dir(env_id) / METADATA_FILENAME

    def list_env_ids(self) -> list[str]:
        """Env-ids of every folder that holds a ``metadata.json`` (the control folder and
        any stray directories without metadata are skipped)."""
        if not self._root.is_dir():
            return []
        ids = [
            child.name
            for child in sorted(self._root.iterdir())
            if child.is_dir() and (child / METADATA_FILENAME).is_file()
        ]
        return ids

    def orphan_env_dirs(self) -> list[Path]:
        """Child dirs under the share that carry **no** ``metadata.json`` — the inverse of
        :meth:`list_env_ids`, excluding the system subdir (which legitimately has no metadata and
        must never be reaped). The candidate set for the orphan-folder sweep (slice 062, D131): a
        remnant left by a teardown interrupted after ``metadata.json`` was removed."""
        if not self._root.is_dir():
            return []
        return [
            child
            for child in sorted(self._root.iterdir())
            if child.is_dir()
            and child.name != SYSTEM_SUBDIR
            and not (child / METADATA_FILENAME).is_file()
        ]

    def read(self, env_id: str) -> EnvMetadata | None:
        path = self.metadata_path(env_id)
        if not path.is_file():
            return None
        return EnvMetadata.model_validate_json(path.read_text(encoding="utf-8"))

    def write(self, meta: EnvMetadata) -> None:
        path = self.metadata_path(meta.env_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(path, meta.model_dump_json(by_alias=True, indent=2) + "\n")

    def set_op(self, env_id: str, op: EnvOp) -> EnvMetadata:
        meta = self.read(env_id)
        if meta is None:
            raise KeyError(env_id)
        # Refresh ``op_set_at`` alongside the op so a legitimate ``/start`` (or any op change)
        # resets the recovery grace window (D1).
        updated = meta.model_copy(update={"op": op, "op_set_at": datetime.now(UTC)})
        self.write(updated)
        return updated

    def set_error(self, env_id: str, error: ErrorInfo) -> EnvMetadata:
        """Record an async-bring-up failure (→ status ``error``). Idempotent overwrite."""
        meta = self.read(env_id)
        if meta is None:
            raise KeyError(env_id)
        updated = meta.model_copy(update={"last_error": error})
        self.write(updated)
        return updated

    def clear_error(self, env_id: str) -> EnvMetadata:
        """Drop a recorded error (e.g. on a retrying ``/start``)."""
        meta = self.read(env_id)
        if meta is None:
            raise KeyError(env_id)
        updated = meta.model_copy(update={"last_error": None})
        self.write(updated)
        return updated

    def set_name(self, env_id: str, name: str | None) -> EnvMetadata:
        """Set (``name``) or clear (``None``) the env's display name (slice 052). Stores exactly
        what it is handed — the caller passes the already-trimmed value for a set and ``None`` for a
        clear, never an empty string. Does not touch ``op``/``op_set_at``."""
        meta = self.read(env_id)
        if meta is None:
            raise KeyError(env_id)
        updated = meta.model_copy(update={"name": name})
        self.write(updated)
        return updated

    # --- recents MRU -------------------------------------------------------------------

    def _recents_path(self) -> Path:
        return self._root / SYSTEM_SUBDIR / RECENTS_FILENAME

    def recents(self) -> list[str]:
        path = self._recents_path()
        if not path.is_file():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return []
        items = data.get("repos") if isinstance(data, dict) else None
        return [str(item) for item in items] if isinstance(items, list) else []

    def record_recent(self, repo: str) -> None:
        """Push ``repo`` to the front of the MRU (deduped, capped at 10)."""
        current = [r for r in self.recents() if r != repo]
        current.insert(0, repo)
        path = self._recents_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(path, json.dumps({"repos": current[:RECENTS_LIMIT]}, indent=2) + "\n")


def new_metadata(env_id: str, repo: str, op: EnvOp = EnvOp.create) -> EnvMetadata:
    now = datetime.now(UTC)
    return EnvMetadata(env_id=env_id, repo=repo, op=op, created_at=now, op_set_at=now)


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
