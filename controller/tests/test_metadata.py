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
    store.write(new_metadata("e-1", "ns/Repo"))
    text = store.metadata_path("e-1").read_text(encoding="utf-8")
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
    store.write(new_metadata("e-1", "ns/Repo"))
    updated = store.set_op("e-1", EnvOp.stop)
    assert updated.op == EnvOp.stop
    assert store.read("e-1").op == EnvOp.stop
    with pytest.raises(KeyError):
        store.set_op("ghost", EnvOp.stop)


# --- op_set_at (slice 023, D1) ---------------------------------------------------------


def test_new_metadata_stamps_op_set_at(tmp_path: Path) -> None:
    # TS-03-01: new_metadata stamps op_set_at (≈ now, alongside created_at).
    meta = new_metadata("e-1", "ns/Repo")
    assert meta.op_set_at is not None
    assert meta.op_set_at == meta.created_at


def test_set_op_refreshes_op_set_at_not_created_at(tmp_path: Path) -> None:
    # TS-03-02: set_op refreshes op_set_at to ≈now while leaving created_at unchanged, so a
    # legitimate /start resets the grace window.
    store = MetadataStore(tmp_path)
    t0 = datetime(2020, 1, 1, tzinfo=UTC)
    base = new_metadata("e-1", "ns/Repo")
    store.write(base.model_copy(update={"created_at": t0, "op_set_at": t0}))

    updated = store.set_op("e-1", EnvOp.start)

    assert updated.op == EnvOp.start
    assert updated.created_at == t0  # created_at never re-stamped
    assert updated.op_set_at > t0  # op_set_at refreshed to ≈now
    reloaded = store.read("e-1")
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


# --- display name (slice 052, CT-01) ---------------------------------------------------


def test_new_metadata_leaves_name_unset(tmp_path: Path) -> None:
    # TS-01-04: name is always unset at create (new_metadata never sets it).
    meta = new_metadata("e-1", "ns/Repo")
    assert meta.name is None


def test_set_name_sets_trimmed_value(tmp_path: Path) -> None:
    # TS-01-02: set_name(env_id, "my-env") persists name == "my-env" and leaves op/op_set_at alone.
    store = MetadataStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo"))
    before = store.read("e-1")

    updated = store.set_name("e-1", "my-env")

    assert updated.name == "my-env"
    assert updated.op == before.op
    assert updated.op_set_at == before.op_set_at
    reloaded = store.read("e-1")
    assert reloaded.name == "my-env"
    assert reloaded.op_set_at == before.op_set_at


def test_set_name_clears_to_none(tmp_path: Path) -> None:
    # TS-01-03: set_name(env_id, None) clears a previously-set name back to None.
    store = MetadataStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo"))
    store.set_name("e-1", "my-env")

    updated = store.set_name("e-1", None)

    assert updated.name is None
    assert store.read("e-1").name is None


def test_set_name_unknown_env_raises_keyerror(tmp_path: Path) -> None:
    # TS-01-05: set_name on a missing record raises KeyError (mirrors set_op/set_error).
    store = MetadataStore(tmp_path)
    with pytest.raises(KeyError):
        store.set_name("ghost", "x")


def test_old_metadata_without_name_loads_with_none(tmp_path: Path) -> None:
    # TS-01-01: a pre-slice-052 metadata.json without a name field validates (extra="ignore") and
    # name defaults to None.
    store = MetadataStore(tmp_path)
    created = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    raw = json.dumps(
        {
            "envId": "e-old",
            "repo": "ns/Repo",
            "op": "create",
            "createdAt": created.isoformat(),
            "opSetAt": created.isoformat(),
        }
    )
    path = store.metadata_path("e-old")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(raw, encoding="utf-8")

    loaded = store.read("e-old")
    assert loaded is not None
    assert loaded.name is None


def test_name_round_trips_through_write_read(tmp_path: Path) -> None:
    # TS-01-02 (persistence): a name set via set_name survives a re-read off disk verbatim, even
    # with interior spaces.
    store = MetadataStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo"))
    store.set_name("e-1", "My Env Name")
    text = store.metadata_path("e-1").read_text(encoding="utf-8")
    assert '"name": "My Env Name"' in text
    assert store.read("e-1").name == "My Env Name"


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


# --- slice 058: nested list_env_ids + orphan_env_dirs (TS-04, D122) ---------------------


def _write_nested_env(store: MetadataStore, env_id: str) -> None:
    store.write(new_metadata(env_id, "ns/Repo"))


def test_list_env_ids_walks_nested_tree_and_skips_repos_and_envless(tmp_path: Path) -> None:
    # TS-04-01 (CT-18/CT-15): two envs across two slugs are enumerated; system/, a <slug> with only
    # repos/ (no envs/), and a repos/ sibling are all skipped.
    store = MetadataStore(tmp_path)
    _write_nested_env(store, "proja-a1b2c3")  # -> proja/envs/a1b2c3/metadata.json
    _write_nested_env(store, "projb-b4c5d6")  # -> projb/envs/b4c5d6/metadata.json
    # a project dir with ONLY repos/ (no envs/) — must be skipped, not enumerated as an env
    (tmp_path / "projc" / "repos" / "some-repo" / ".git").mkdir(parents=True)
    # a repos/ sibling under an enumerated project — must not be walked as an env
    (tmp_path / "proja" / "repos" / "shared" / ".git").mkdir(parents=True)
    store.record_recent("ns/Repo")  # creates system/

    assert store.list_env_ids() == ["proja-a1b2c3", "projb-b4c5d6"]


def test_orphan_env_dirs_returns_only_nested_metadata_less_envs(tmp_path: Path) -> None:
    # TS-04-02 (Q1): a metadata-less <slug>/envs/<hash> is a candidate; a live env, the <slug>/
    # parent, and repos/ are never returned.
    store = MetadataStore(tmp_path)
    _write_nested_env(store, "proj-live00")  # a live env (has metadata.json)
    orphan = tmp_path / "proj" / "envs" / "dead00"  # metadata-less nested env
    (orphan / "work").mkdir(parents=True)
    (tmp_path / "proj" / "repos" / "shared" / ".git").mkdir(parents=True)  # a project resource

    result = store.orphan_env_dirs()

    assert result == [orphan]  # only the metadata-less env leaf; never <slug>/ or repos/


def test_orphan_env_dirs_excludes_system_and_envless_slug(tmp_path: Path) -> None:
    # CT-21/CT-15: system/ and a <slug> without envs/ (only repos/) are never orphan candidates.
    store = MetadataStore(tmp_path)
    (tmp_path / "system" / "home").mkdir(parents=True)
    (tmp_path / "onlyrepos" / "repos" / "r" / ".git").mkdir(parents=True)
    assert store.orphan_env_dirs() == []
