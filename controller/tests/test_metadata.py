from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kubecoder_controller.metadata import EnvMetadata, EnvOp, MetadataStore, new_metadata


def test_write_read_roundtrip(tmp_path: Path) -> None:
    store = MetadataStore(tmp_path)
    meta = new_metadata("pvginkel-da-abc123", "pvginkel/DesignAssistant")
    store.write(meta)
    loaded = store.read("pvginkel-da-abc123")
    assert loaded is not None
    assert loaded.env_id == meta.env_id
    assert loaded.repo == meta.repo
    assert loaded.op == EnvOp.create
    assert loaded.created_at == meta.created_at


def test_metadata_json_is_camelcase(tmp_path: Path) -> None:
    store = MetadataStore(tmp_path)
    store.write(new_metadata("e1", "ns/Repo"))
    text = store.metadata_path("e1").read_text(encoding="utf-8")
    assert '"envId"' in text and '"createdAt"' in text


def test_read_missing_returns_none(tmp_path: Path) -> None:
    assert MetadataStore(tmp_path).read("nope") is None


def test_list_env_ids_skips_non_env_dirs(tmp_path: Path) -> None:
    store = MetadataStore(tmp_path)
    store.write(new_metadata("env-b", "ns/B"))
    store.write(new_metadata("env-a", "ns/A"))
    (tmp_path / "stray").mkdir()  # a directory without metadata.json
    store.record_recent("ns/A")  # creates the system/ dir (recents MRU lives there — D061)
    assert store.list_env_ids() == ["env-a", "env-b"]  # sorted, system dir excluded


def test_set_op(tmp_path: Path) -> None:
    store = MetadataStore(tmp_path)
    store.write(new_metadata("e1", "ns/Repo"))
    updated = store.set_op("e1", EnvOp.stop)
    assert updated.op == EnvOp.stop
    assert store.read("e1").op == EnvOp.stop
    with pytest.raises(KeyError):
        store.set_op("ghost", EnvOp.stop)


# --- op_set_at (slice 023, D1) ---------------------------------------------------------


def test_new_metadata_stamps_op_set_at(tmp_path: Path) -> None:
    # TS-03-01: new_metadata stamps op_set_at (≈ now, alongside created_at).
    meta = new_metadata("e1", "ns/Repo")
    assert meta.op_set_at is not None
    assert meta.op_set_at == meta.created_at


def test_set_op_refreshes_op_set_at_not_created_at(tmp_path: Path) -> None:
    # TS-03-02: set_op refreshes op_set_at to ≈now while leaving created_at unchanged, so a
    # legitimate /start resets the grace window.
    store = MetadataStore(tmp_path)
    t0 = datetime(2020, 1, 1, tzinfo=UTC)
    base = new_metadata("e1", "ns/Repo")
    store.write(base.model_copy(update={"created_at": t0, "op_set_at": t0}))

    updated = store.set_op("e1", EnvOp.start)

    assert updated.op == EnvOp.start
    assert updated.created_at == t0  # created_at never re-stamped
    assert updated.op_set_at > t0  # op_set_at refreshed to ≈now
    reloaded = store.read("e1")
    assert reloaded.op_set_at == updated.op_set_at and reloaded.created_at == t0


def test_op_set_at_defaults_to_created_at_for_old_files(tmp_path: Path) -> None:
    # TS-03-03: a pre-slice-023 metadata.json without an opSetAt field validates (extra='ignore')
    # and defaults op_set_at to created_at.
    store = MetadataStore(tmp_path)
    created = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    raw = json.dumps(
        {"envId": "e-old", "repo": "ns/Repo", "op": "create", "createdAt": created.isoformat()}
    )
    path = store.metadata_path("e-old")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(raw, encoding="utf-8")

    loaded = store.read("e-old")
    assert loaded is not None
    assert loaded.op_set_at == created == loaded.created_at


def test_op_set_at_does_not_leak_onto_the_wire_environment() -> None:
    # TS-03-04: op_set_at is per-env local state and must not appear on the wire Environment.
    from kubecoder_contracts import Environment

    assert "op_set_at" not in Environment.model_fields
    assert "opSetAt" not in {
        f.alias for f in Environment.model_fields.values() if f.alias is not None
    }
    # And it is not present in EnvMetadata's wire shape under the Environment model either.
    assert "op_set_at" in EnvMetadata.model_fields


def test_recents_mru_dedup_and_cap(tmp_path: Path) -> None:
    store = MetadataStore(tmp_path)
    for i in range(12):
        store.record_recent(f"ns/Repo{i}")
    store.record_recent("ns/Repo0")  # re-record moves it to front, no duplicate
    recents = store.recents()
    assert len(recents) == 10
    assert recents[0] == "ns/Repo0"
    assert recents.count("ns/Repo0") == 1


def test_recents_empty_when_absent(tmp_path: Path) -> None:
    assert MetadataStore(tmp_path).recents() == []
