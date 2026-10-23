from __future__ import annotations

import json
import logging
import shutil
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from kubecoder_contracts import EnvIssue, EnvMode, EnvStatus, IssueSeverity
from kubecoder_controller.metadata import (
    QUARANTINE_FILENAME,
    UNKNOWN_CREATED_AT,
    UNKNOWN_REPO,
    EnvMetadata,
    EnvOp,
    MetadataStore,
    new_metadata,
)
from kubecoder_controller.status import derive_status
from kubecoder_controller.testing import session_entry, write_env, write_session_registry

from .conftest import SLOW, SlowReadStore, race, write_corrupt_env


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
    # The persisted key for the stored issue list (slice 103): `issues`, camelCase like the rest,
    # and `lastError` is gone from the shape a fresh record is written in.
    assert '"issues"' in text and "lastError" not in text


def test_a_stored_issue_persists_with_camelcase_keys(tmp_path: Path) -> None:
    # The entries themselves go through `by_alias` too — an `EnvIssue` written here must read back
    # as the same entry, so the persisted key casing is part of the record's contract.
    store = MetadataStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo"))
    store.append_issue(
        "e-1",
        EnvIssue(severity=IssueSeverity.warning, title="t", detail="d", time=NOW),
    )

    raw = json.loads(store.metadata_path("e-1").read_text(encoding="utf-8"))
    assert raw["issues"] == [
        {"severity": "warning", "title": "t", "detail": "d", "time": "2026-07-01T00:00:00Z"}
    ]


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


def test_new_metadata_records_the_name_it_is_handed_and_none_by_default(tmp_path: Path) -> None:
    # TS-01-04, and slice 250's name at create: the record carries it from its first write.
    assert new_metadata("e-1", "ns/Repo").name is None
    store = MetadataStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo", name="Spike"))
    assert store.read("e-1").name == "Spike"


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
    # TS-01-05: set_name on a missing record raises KeyError (mirrors set_op/append_issue).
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


def test_a_present_unreadable_recents_file_is_logged_and_an_absent_one_is_not(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # V05: the MRU degrades to empty on a file it could not read, and says so — naming the file and
    # what it costs, since `record_recent`'s next read-modify-write replaces it from that empty
    # list. An ABSENT file is a share nothing has been created on and stays silent.
    caplog.set_level(logging.ERROR)
    store = MetadataStore(tmp_path)
    assert store.recents() == []
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []

    path = tmp_path / "system" / "recents.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    for content in (b"not json at all", b'{"repos": {}}', b'{"repos": ["\xff\xfe"]}'):
        caplog.clear()
        path.write_bytes(content)
        assert store.recents() == []
        logged = "\n".join(r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR)
        assert "recents.json" in logged
        assert "the recent-repo list reads as empty" in logged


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


# --- slice 082: the read-modify-writes are serialised per env (CT-01..CT-03) ------------

NOW = datetime(2026, 7, 1, tzinfo=UTC)
NOW_ISO = "2026-07-01T00:00:00Z"

BRINGUP_ERROR = EnvIssue(
    severity=IssueSeverity.error,
    title="bring-up failed",
    time=datetime(2026, 7, 1, tzinfo=UTC),
)


class SlowRecentsStore(MetadataStore):
    """A store whose ``recents()`` pauses unconditionally — widens ``record_recent``'s
    read-modify-write window on the one shared MRU file the same way."""

    def recents(self) -> list[str]:
        items = super().recents()
        time.sleep(0.1)
        return items


@pytest.mark.parametrize("op", [EnvOp.stop, EnvOp.delete])
def test_concurrent_append_issue_does_not_roll_back_a_set_op(tmp_path: Path, op: EnvOp) -> None:
    # CT-01/CT-02: a bring-up pool thread's append_issue racing the API thread's set_op(stop|del)
    # must not write its stale snapshot back over the op — the env must still derive `stopped`, and
    # the stuck-env pass's delete-resume (which keys on op == delete) must still fire. This fails
    # against the unserialised store: append_issue read the pre-op record and clobbers it.
    store = SlowReadStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo"))
    store.read_delay["slow-mutator"] = SLOW

    race(lambda: store.append_issue("e-1", BRINGUP_ERROR), lambda: store.set_op("e-1", op))

    final = store.read("e-1")
    assert final is not None
    assert final.op is op  # the op survives the racing append_issue
    assert final.latest_error == BRINGUP_ERROR  # and the error survives too — both mutations landed


@pytest.mark.parametrize(
    "mutator", ["set_op", "append_issue", "clear_issues", "set_name", "record_activity"]
)
def test_every_mutator_serialises_its_read_modify_write(tmp_path: Path, mutator: str) -> None:
    # CT-03: each mutator in turn plays the slow writer against a concurrent set_op(stop). If it did
    # not hold the env lock across its read-modify-write, its stale snapshot would roll the op back.
    store = SlowReadStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo"))
    store.append_issue("e-1", BRINGUP_ERROR)  # so the clears have something to clear
    store.read_delay["slow-mutator"] = SLOW

    slow: dict[str, Callable[[], object]] = {
        "set_op": lambda: store.set_op("e-1", EnvOp.start),
        "append_issue": lambda: store.append_issue("e-1", BRINGUP_ERROR),
        "clear_issues": lambda: store.clear_issues("e-1"),
        "set_name": lambda: store.set_name("e-1", "renamed"),
        "record_activity": lambda: store.record_activity("e-1", NOW),
    }

    race(slow[mutator], lambda: store.set_op("e-1", EnvOp.stop))

    final = store.read("e-1")
    assert final is not None
    assert final.op is EnvOp.stop  # the racing op is never rolled back by the slow mutator


def test_locked_seam_makes_an_external_read_check_write_atomic(tmp_path: Path) -> None:
    # CT-03: the `locked` seam — a mutation written outside the store's own mutators (read the op,
    # check it is still the expected one, write) is atomic against a concurrent set_op when it runs
    # under store.locked(). This is the shape the pod-alive marker stamp uses (pod_alive.py; the
    # real field is raced in test_pod_alive.py, CT-07).
    store = SlowReadStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo"))
    store.read_delay["slow-mutator"] = SLOW

    def stamp() -> None:
        with store.locked("e-1"):
            meta = store.read("e-1")  # the slow read: the racing set_op runs during it
            assert meta is not None
            if meta.op is EnvOp.create:  # the in-lock check, inside the serialisation
                store.write(meta.model_copy(update={"name": "stamped"}))

    race(stamp, lambda: store.set_op("e-1", EnvOp.stop))

    final = store.read("e-1")
    assert final is not None
    assert final.op is EnvOp.stop  # the stamp never rolls the op back
    assert final.name == "stamped"  # and the stamp itself landed (it held the lock first)


# --- slice 082: the pod-alive marker on the record (CT-07/CT-09) ------------------------


def test_new_metadata_is_unstamped_by_construction(tmp_path: Path) -> None:
    # CT-07: a create writes a brand-new record — no marker, so a fresh bring-up has no evidence.
    assert new_metadata("e-1", "ns/Repo").pod_alive_at is None


def test_old_metadata_without_the_marker_reads_as_marker_absent(tmp_path: Path) -> None:
    # CT-09: a pre-slice-082 metadata.json (no podAliveAt) validates (extra="ignore") and reads as
    # marker-absent — the pre-existing envs the backfill then stamps from a live observation.
    store = MetadataStore(tmp_path)
    created = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    raw = json.dumps(
        {
            "envId": "e-old",
            "repo": "ns/Repo",
            "op": "start",
            "createdAt": created.isoformat(),
            "opSetAt": created.isoformat(),
        }
    )
    path = store.metadata_path("e-old")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(raw, encoding="utf-8")

    loaded = store.read("e-old")
    assert loaded is not None
    assert loaded.pod_alive_at is None


@pytest.mark.parametrize("op", [EnvOp.start, EnvOp.stop, EnvOp.delete, EnvOp.create])
def test_set_op_clears_the_marker_for_every_op(tmp_path: Path, op: EnvOp) -> None:
    # CT-07: set_op is the ONE clearer — the marker means "under the CURRENT op", so any new op
    # invalidates it (this is what makes every commanded pod removal structurally quiet).
    store = MetadataStore(tmp_path)
    stamped = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
    store.write(new_metadata("e-1", "ns/Repo").model_copy(update={"pod_alive_at": stamped}))

    updated = store.set_op("e-1", op)

    assert updated.pod_alive_at is None
    assert store.read("e-1").pod_alive_at is None


def test_a_record_written_when_it_carried_a_session_list_drops_it(tmp_path: Path) -> None:
    # Slice 217 retires ``EnvMetadata.sessions``. No migration is written and none is needed: the
    # record model loads with ``extra="ignore"``, so a ``metadata.json`` still carrying the field
    # validates, the field drops on load, and the next write retires it from the file.
    store = MetadataStore(tmp_path)
    created = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    path = store.metadata_path("e-old")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "envId": "e-old",
                "repo": "ns/Repo",
                "op": "start",
                "createdAt": created.isoformat(),
                "opSetAt": created.isoformat(),
                "sessions": [
                    {
                        "name": "claude",
                        "title": "Reviewing the chart",
                        "state": "running",
                        "mode": "interactive",
                        "cwd": "DA",
                        "lastActivityAt": created.isoformat(),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    loaded = store.read("e-old")
    assert loaded is not None
    assert not hasattr(loaded, "sessions")

    store.set_op("e-old", EnvOp.stop)
    assert "sessions" not in json.loads(path.read_text(encoding="utf-8"))


# --- the worker's session registry (slice 217) -----------------------------------------
# The controller's ONE read inside the worker's private ``state/`` dir (D099 as narrowed): the
# rows a stopped env's session list is reported from, because they are the rows its next boot
# restores.


def test_the_registry_path_sits_under_the_worker_state_dir(tmp_path: Path) -> None:
    # The dir the controller PROVISIONS and the file it READS derive through the one layout pair,
    # so the two cannot drift (CT-20).
    store = MetadataStore(tmp_path)

    path = store.session_registry_path("pvginkel-da-abc123")

    assert path == tmp_path / "pvginkel-da" / "envs" / "abc123" / "state" / "runtime-state.json"


def test_the_registry_read_projects_its_rows_in_file_order(tmp_path: Path) -> None:
    store = MetadataStore(tmp_path)
    write_session_registry(
        store,
        "e-1",
        [session_entry("claude", title="Rolling the chart"), session_entry("claude-2")],
    )

    rows = store.read_session_registry("e-1")

    assert [(r.name, r.title) for r in rows] == [
        ("claude", "Rolling the chart"),
        ("claude-2", None),
    ]


def test_a_registry_row_written_before_the_display_fields_existed_reads(tmp_path: Path) -> None:
    # The migration window slice 217 states: a registry file written by an older worker carries no
    # ``title`` / ``transcriptMtime`` / ``transcriptSize``, validates on their defaults, and leaves
    # the reader to fall back to the row's name.
    store = MetadataStore(tmp_path)
    path = store.session_registry_path("e-1")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "sessions": [
                    {
                        "name": "claude",
                        "sessionId": "sid-1",
                        "cwd": "DA",
                        "lastActivityAt": "2026-08-31T12:00:00Z",
                        "status": "was-running",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    rows = store.read_session_registry("e-1")

    assert [r.name for r in rows] == ["claude"]
    assert rows[0].title is None
    assert rows[0].transcript_mtime is None and rows[0].transcript_size is None


def test_an_absent_registry_reads_as_no_sessions(tmp_path: Path) -> None:
    # A fresh env, a reset one, or one whose worker has not written yet: empty, not a raise.
    store = MetadataStore(tmp_path)
    write_env(store, "e-1", "ns/Repo")

    assert store.read_session_registry("e-1") == []


def test_an_unknown_or_malformed_env_id_reads_as_no_sessions(tmp_path: Path) -> None:
    # No env folder at all, and an id that can never name one — neither is a 500.
    store = MetadataStore(tmp_path)

    assert store.read_session_registry("pvginkel-da-gone") == []
    assert store.read_session_registry("nodash") == []


def test_a_malformed_registry_reads_as_no_sessions_and_is_left_alone(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Forgiving, never repaired: the file is not the controller's record. The worker is its sole
    # writer and its next write retires the damage, so nothing is quarantined and nothing rewritten.
    store = MetadataStore(tmp_path)
    path = store.session_registry_path("e-1")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        assert store.read_session_registry("e-1") == []

    assert "does not validate" in caplog.text
    assert path.read_text(encoding="utf-8") == "{not json"
    assert list(path.parent.iterdir()) == [path]


def test_a_registry_whose_rows_do_not_validate_reads_as_no_sessions(tmp_path: Path) -> None:
    # Valid JSON, wrong shape (a row missing the required ``status``) — the same answer as
    # unparseable bytes, because both mean "the controller cannot tell what comes back".
    store = MetadataStore(tmp_path)
    path = store.session_registry_path("e-1")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"sessions": [{"name": "claude"}]}), encoding="utf-8")

    assert store.read_session_registry("e-1") == []


def test_an_unreadable_registry_reads_as_no_sessions(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # An OS-level read fault (here: a directory where the file belongs) is logged and answered
    # empty, like ``metadata.json``'s own unreadable case — the env reports no sessions rather
    # than failing the reconcile that asked.
    store = MetadataStore(tmp_path)
    store.session_registry_path("e-1").mkdir(parents=True)

    with caplog.at_level(logging.WARNING):
        assert store.read_session_registry("e-1") == []

    assert "could not be read" in caplog.text


@pytest.mark.parametrize("op", [EnvOp.start, EnvOp.stop, EnvOp.delete, EnvOp.create])
def test_set_op_leaves_the_mode_and_its_refusal_alone(tmp_path: Path, op: EnvOp) -> None:
    # THE INVERSION of the marker this replaced (slice 151, R2). The mode is not a statement about
    # the current op's pod — it is the environment's declared state — so recording ANY op leaves it
    # standing, and a merely stopped recovery env is still a recovery env. Only a bring-up writes
    # it. Both halves round-trip camelCase on disk like every other durable field.
    store = MetadataStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo"))
    store.set_mode("e-1", EnvMode.recovery, "manifest is not valid YAML")

    raw = store.metadata_path("e-1").read_text(encoding="utf-8")
    assert '"mode"' in raw and '"recoveryRefusal"' in raw
    assert store.set_op("e-1", op).mode is EnvMode.recovery
    reread = store.read("e-1")
    assert reread.mode is EnvMode.recovery  # …and durably so
    assert reread.recovery_refusal == "manifest is not valid YAML"


def test_set_mode_normal_drops_the_refusal_with_it(tmp_path: Path) -> None:
    # The one writer writes BOTH halves every time, so a successful bring-up cannot leave a stale
    # refusal beside a `normal` mode for the projection to trip over.
    store = MetadataStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo"))
    store.set_mode("e-1", EnvMode.recovery, "manifest is not valid YAML")

    updated = store.set_mode("e-1", EnvMode.normal, None)

    assert updated.mode is EnvMode.normal and updated.recovery_refusal is None
    assert store.read("e-1").recovery_refusal is None


def test_a_record_written_before_the_mode_existed_reads_as_normal(tmp_path: Path) -> None:
    # The migration, which is the absence of one (change-discipline: a read that tolerates the old
    # shape until it is re-written). A live `metadata.json` predating this slice carries no `mode`
    # and may still carry the retired `manifestRefusal`; it loads as the `normal` env it was, the
    # stale key is ignored, and the first write erases it for good.
    store = MetadataStore(tmp_path)
    path = store.metadata_path("e-1")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "envId": "e-1",
                "repo": "ns/Repo",
                "op": "start",
                "createdAt": "2026-07-01T12:00:00Z",
                "opSetAt": "2026-07-01T12:00:00Z",
                "manifestRefusal": "manifest is not valid YAML",
            }
        ),
        encoding="utf-8",
    )

    assert store.read("e-1").mode is EnvMode.normal

    store.set_op("e-1", EnvOp.stop)

    assert "manifestRefusal" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "half", [{"mode": "recovery"}, {"recoveryRefusal": "manifest is not valid YAML"}]
)
def test_a_record_carrying_half_the_mode_does_not_validate(
    tmp_path: Path, half: dict[str, str]
) -> None:
    # The pair is ONE fact with ONE writer, and the projection reads the refusal off a `recovery`
    # record unguarded — so half a pair is a corrupt record, not a state to render. It is repaired
    # like any other one rather than putting the literal `None` in front of the operator as the
    # reason their environment was refused.
    store = MetadataStore(tmp_path)
    path = store.metadata_path("e-1")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "envId": "e-1",
                "repo": "ns/Repo",
                "op": "start",
                "createdAt": "2026-07-01T12:00:00Z",
                "opSetAt": "2026-07-01T12:00:00Z",
                **half,
            }
        ),
        encoding="utf-8",
    )

    repaired = store.read("e-1")

    assert repaired.has_error  # the poison-record repair, not a tolerated half-state
    assert repaired.mode is EnvMode.normal and repaired.recovery_refusal is None


def test_the_marker_round_trips_camelcase_on_disk(tmp_path: Path) -> None:
    # It is a durable field like its siblings: camelCase on disk, read back as a datetime.
    store = MetadataStore(tmp_path)
    stamped = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
    store.write(new_metadata("e-1", "ns/Repo").model_copy(update={"pod_alive_at": stamped}))

    assert '"podAliveAt"' in store.metadata_path("e-1").read_text(encoding="utf-8")
    assert store.read("e-1").pod_alive_at == stamped


def test_concurrent_record_recent_does_not_lose_an_mru_entry(tmp_path: Path) -> None:
    # CT-03: record_recent is a read-modify-write on ONE shared file (its own lock, not an env's) —
    # five concurrent creates must all land. Unserialised they all read the same empty MRU and the
    # file ends up with a single entry.
    store = SlowRecentsStore(tmp_path)
    repos = [f"ns/Repo{i}" for i in range(5)]

    threads = [threading.Thread(target=store.record_recent, args=(repo,)) for repo in repos]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive()

    assert sorted(store.recents()) == sorted(repos)


def test_read_is_lock_free_during_an_in_flight_mutation(tmp_path: Path) -> None:
    # CT-03: a read taken while a mutation holds the env lock must NOT block on it (the event
    # reconciler reads while holding its own lock — locking reads would create an ordering edge)
    # and still sees a complete, valid record (the tmp+rename guarantee, unchanged).
    store = MetadataStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo"))
    holding, release = threading.Event(), threading.Event()

    def hold_the_lock() -> None:
        with store.locked("e-1"):
            holding.set()
            release.wait(timeout=10)

    holder = threading.Thread(target=hold_the_lock)
    holder.start()
    assert holding.wait(timeout=5)

    started = time.monotonic()
    meta = store.read("e-1")
    elapsed = time.monotonic() - started

    release.set()
    holder.join(timeout=10)
    assert meta is not None
    assert meta.op is EnvOp.create and meta.repo == "ns/Repo"  # a complete, valid record
    assert elapsed < 1.0  # not queued behind the in-flight mutation


def test_a_mutator_raising_keyerror_releases_the_env_lock(tmp_path: Path) -> None:
    # Edge: a mutation on a vanished record still raises KeyError and must not leave the lock held.
    store = MetadataStore(tmp_path)
    with pytest.raises(KeyError):
        store.set_op("ghost-abc123", EnvOp.stop)

    # Checked from ANOTHER thread — the lock is re-entrant, so this thread would sail through even
    # if the lock had been left held.
    done = threading.Event()

    def write_it() -> None:
        store.write(new_metadata("ghost-abc123", "ns/Repo"))
        done.set()

    writer = threading.Thread(target=write_it)
    writer.start()
    assert done.wait(timeout=5), "the env lock was left held by the failed mutator"
    writer.join(timeout=5)
    assert store.read("ghost-abc123") is not None


def test_concurrent_mutations_across_envs_do_not_serialise_on_each_other(tmp_path: Path) -> None:
    # CT-03: the lock is per env, not global — proved by overlap, not by stopwatch. e-1's
    # append_issue parks between its read and its write, still holding e-1's lock, and only leaves
    # once e-2's set_op has *finished*; the recorded True is that direct evidence. Under one global
    # lock e-2's mutation queues behind e-1's, nothing sets `done`, and the bounded wait below
    # records False — a loud failure rather than a hang, since e-1 then finishes and releases.
    store = SlowReadStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo"))
    store.write(new_metadata("e-2", "ns/Repo"))
    in_flight, done = threading.Event(), threading.Event()
    overlapped: list[bool] = []

    def hold_e1_open() -> None:  # inside append_issue's lock, between its read and its write
        in_flight.set()
        overlapped.append(done.wait(timeout=5))

    store.read_hook["slow-mutator"] = hold_e1_open

    def other_env() -> None:
        assert in_flight.wait(timeout=5), "e-1's mutation never entered its read-modify-write"
        store.set_op("e-2", EnvOp.stop)
        done.set()

    race(lambda: store.append_issue("e-1", BRINGUP_ERROR), other_env)

    assert overlapped == [True]  # e-2's mutation ran and completed inside e-1's in-flight write
    assert store.read("e-2").op is EnvOp.stop
    assert store.read("e-1").latest_error == BRINGUP_ERROR


# --- slice 103: the stored startup-issues list (CT-29/CT-30/CT-31/CT-35) ----------------


def _legacy_record(store: MetadataStore, env_id: str, **last_error: object) -> None:
    """Write a genuine PRE-slice-103 ``metadata.json`` — raw JSON carrying ``lastError`` and no
    ``issues`` key at all. It must be written as raw text, never by constructing an ``EnvMetadata``
    in Python: the model no longer has the field, and the whole reason the migration is needed is
    the ``extra="ignore"`` drop that only happens on a real parse of a real file."""
    path = store.metadata_path(env_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "envId": env_id,
                "repo": "ns/Repo",
                "op": "start",
                "createdAt": "2026-07-01T10:00:00Z",
                "opSetAt": "2026-07-01T10:00:00Z",
                "lastError": last_error,
                "podAliveAt": None,
            }
        ),
        encoding="utf-8",
    )


def test_append_round_trips_both_severities_and_the_clears_scope_correctly(
    tmp_path: Path,
) -> None:
    # CT-29: the substrate holds EITHER severity, persists it, reads it back, and each of the three
    # clears removes exactly what it says. The warning half is SYNTHETIC by design — under this
    # slice no production path appends one (composition still rejects, which is slice 099's to
    # change), so the storage seam 099 files against is proven here rather than by a live producer.
    store = MetadataStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo"))
    err = EnvIssue(severity=IssueSeverity.error, title="boom", detail="it broke", time=NOW)
    warn = EnvIssue(severity=IssueSeverity.warning, title="degraded", detail="dropped a service")

    store.append_issue("e-1", err)
    store.append_issue("e-1", warn)

    # Persisted and read back off disk — not merely held in the returned model.
    reloaded = store.read("e-1")
    assert reloaded.issues == [err, warn]  # append order, both severities intact
    assert reloaded.has_error
    assert reloaded.latest_error == err

    # The severity-scoped clear keeps the warning…
    store.clear_error_issues("e-1")
    kept = store.read("e-1")
    assert kept.issues == [warn]
    assert not kept.has_error  # …and a warning-only env has recorded NO failure

    # …and the unconditional clear takes everything.
    store.clear_issues("e-1")
    assert store.read("e-1").issues == []


def test_has_error_is_not_the_list_being_non_empty(tmp_path: Path) -> None:
    # CT-32, at the source. This is THE distinction the whole predicate sweep rests on: an env
    # carrying only warnings has recorded no failure. Every gate in the controller resolves through
    # this property, so getting it wrong here changes nine behaviours at once.
    store = MetadataStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo"))
    store.append_issue("e-1", EnvIssue(severity=IssueSeverity.warning, title="a"))
    store.append_issue("e-1", EnvIssue(severity=IssueSeverity.warning, title="b"))

    meta = store.read("e-1")
    assert meta.issues != []  # the list is non-empty…
    assert not meta.has_error  # …and the env has still recorded no failure
    assert meta.latest_error is None


def test_latest_error_is_the_newest_error_entry_not_the_first(tmp_path: Path) -> None:
    # CT-35: `set_error` was an idempotent OVERWRITE, so "the recorded error" was unambiguous and
    # `status_reason` showed the newest by construction. An append makes first-wins and last-wins
    # differ, and first-wins would surface the OLDER, superseded failure. Two reachable paths stack
    # entries with no clear between them (`_teardown`'s handler; `_record_failure`).
    store = MetadataStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo"))
    older = EnvIssue(severity=IssueSeverity.error, title="first", detail="the older failure")
    warn = EnvIssue(severity=IssueSeverity.warning, title="mid", detail="not a failure at all")
    newer = EnvIssue(severity=IssueSeverity.error, title="second", detail="the newer failure")
    for issue in (older, warn, newer):
        store.append_issue("e-1", issue)

    # The newest ERROR — and a later warning does not displace it.
    assert store.read("e-1").latest_error == newer


def test_a_legacy_last_error_record_migrates_to_a_one_element_error_list(
    tmp_path: Path,
) -> None:
    # CT-31, against a GENUINE legacy record. An env sitting in `error` when this deploys has a
    # metadata.json carrying `lastError`; `EnvMetadata` is extra="ignore", so without the
    # convert-on-read the key is dropped silently, `issues` defaults to [] and the env quietly
    # derives a non-error status with its explanation gone.
    store = MetadataStore(tmp_path)
    _legacy_record(
        store,
        "e-legacy",
        type="internal",
        title="environment bring-up failed",
        detail="the clone failed",
        time="2026-07-01T11:00:00Z",
    )

    meta = store.read("e-legacy")

    assert meta.issues == [
        EnvIssue(
            severity=IssueSeverity.error,
            title="environment bring-up failed",
            detail="the clone failed",
            time=datetime(2026, 7, 1, 11, 0, tzinfo=UTC),
        )
    ]
    assert meta.has_error  # …so the env still derives `error` across the deploy
    # The legacy `type` (a ProblemType) has no counterpart on EnvIssue and is dropped; nothing
    # parsed the legacy blob as `ErrorInfo` to get here (that model is extra="forbid").
    assert not hasattr(meta.issues[0], "type")


def test_a_legacy_record_with_a_bare_title_migrates_without_a_detail(tmp_path: Path) -> None:
    # `ErrorInfo.detail` was optional and `EnvIssue.detail` is too — a title-only legacy error
    # migrates to a title-only entry rather than failing to parse.
    store = MetadataStore(tmp_path)
    _legacy_record(
        store,
        "e-bare",
        type="internal",
        title="the environment has no pod",
        time="2026-07-01T11:00:00Z",
    )

    issue = store.read("e-bare").latest_error
    assert issue.title == "the environment has no pod"
    assert issue.detail is None


def test_the_first_write_after_the_migration_erases_the_legacy_key(tmp_path: Path) -> None:
    # CT-31's self-retiring half: every mutator rewrites the whole record, so the old shape is gone
    # for good after one write. That is what makes this a "reconcile that tolerates the old shape
    # until re-created" (change-discipline.md) rather than a standing dual-shape adapter.
    store = MetadataStore(tmp_path)
    _legacy_record(store, "e-legacy", type="internal", title="boom", time="2026-07-01T11:00:00Z")

    store.set_name("e-legacy", "renamed")  # any mutator at all

    text = store.metadata_path("e-legacy").read_text(encoding="utf-8")
    assert "lastError" not in text
    assert '"issues"' in text
    assert store.read("e-legacy").latest_error.title == "boom"  # …and the entry survived the write


def test_a_record_already_carrying_issues_is_not_re_converted(tmp_path: Path) -> None:
    # The migration must be a no-op on a current record, not a second conversion.
    store = MetadataStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo"))
    store.append_issue("e-1", EnvIssue(severity=IssueSeverity.warning, title="only this"))

    reread = store.read("e-1")
    assert reread.issues == [EnvIssue(severity=IssueSeverity.warning, title="only this")]


def test_a_record_carrying_BOTH_keys_keeps_its_issues_and_drops_the_legacy_one(
    tmp_path: Path,
) -> None:
    # The `issues` half of the migration guard, on the only record shape that can exercise it. The
    # test above builds its fixture through the store, so the file carries no `lastError` at all
    # and the `legacy is None` clause alone short-circuits the conversion — deleting the `issues`
    # clause leaves it green. A record holding BOTH keys is what tells them apart: the conversion
    # must not run, so the stored `issues` survives intact and the legacy object is simply dropped
    # (`extra="ignore"`) rather than prepended as a second, resurrected entry.
    store = MetadataStore(tmp_path)
    path = store.metadata_path("e-both")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "envId": "e-both",
                "repo": "ns/Repo",
                "op": "start",
                "createdAt": "2026-07-01T10:00:00Z",
                "opSetAt": "2026-07-01T10:00:00Z",
                "lastError": {"type": "internal", "title": "the stale legacy one", "time": NOW_ISO},
                "issues": [{"severity": "warning", "title": "the current one"}],
            }
        ),
        encoding="utf-8",
    )

    meta = store.read("e-both")

    assert meta.issues == [EnvIssue(severity=IssueSeverity.warning, title="the current one")]
    assert not meta.has_error  # the legacy error was NOT resurrected as an entry


def test_a_malformed_last_error_names_the_fault_in_the_quarantine_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The successor to "…names the fault instead of crashing": a record that does not validate no
    # longer reaches the caller as a raise (it is repaired — see the quarantine tests below), so
    # the validator's message has exactly one place left to land. A `lastError` that is not an
    # object (a hand-edited or truncated record; this controller is the only writer) must still
    # name the fault there, not surface as an AttributeError raised from inside pydantic while
    # reaching for `.get` on a string.
    store = MetadataStore(tmp_path)
    write_corrupt_env(
        store,
        "e-bad",
        json.dumps(
            {
                "envId": "e-bad",
                "repo": "ns/Repo",
                "op": "start",
                "createdAt": "2026-07-01T10:00:00Z",
                "opSetAt": "2026-07-01T10:00:00Z",
                "lastError": "not an object",
            }
        ),
    )

    with caplog.at_level(logging.ERROR):
        meta = store.read("e-bad")

    assert meta is not None and meta.has_error
    assert "lastError" in caplog.text
    assert "must be an object" in caplog.text


def test_a_legacy_record_with_no_last_error_migrates_to_an_empty_list(tmp_path: Path) -> None:
    # The migration must not fabricate an entry for an env that never had one.
    store = MetadataStore(tmp_path)
    path = store.metadata_path("e-clean")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "envId": "e-clean",
                "repo": "ns/Repo",
                "op": "start",
                "createdAt": "2026-07-01T10:00:00Z",
                "opSetAt": "2026-07-01T10:00:00Z",
                "lastError": None,
            }
        ),
        encoding="utf-8",
    )

    meta = store.read("e-clean")
    assert meta.issues == []
    assert not meta.has_error


# --- the poison-record quarantine (slice 063) -------------------------------------------

_SALVAGEABLE = json.dumps(
    {
        "envId": "e-bad",
        "repo": "pvginkel/DesignAssistant",
        "op": "stop",  # salvaged? never — see the reseed test below
        "createdAt": "2026-07-01T10:00:00Z",
        "name": "design work",
        "managedBy": "pilot",
        "opSetAt": "not a timestamp",  # THE fault: parses as JSON, fails validation
    }
)


def test_a_corrupt_record_reads_as_a_reseeded_error_env(tmp_path: Path) -> None:
    # The whole degrade in one read: a record that cannot be validated does not raise into every
    # caller — it comes back as a real record marking the env errored, with an issue that names the
    # file the corrupt bytes were kept in (the operator's only route to them).
    store = MetadataStore(tmp_path)
    write_corrupt_env(store, "e-bad")

    meta = store.read("e-bad")

    assert meta is not None
    assert meta.env_id == "e-bad"
    assert meta.has_error
    assert QUARANTINE_FILENAME in (meta.latest_error.detail or "")
    preserved = store.env_dir("e-bad") / QUARANTINE_FILENAME
    assert preserved.read_text(encoding="utf-8") == "{ not json"


def test_the_quarantine_never_vacates_metadata_json(tmp_path: Path) -> None:
    # `list_env_ids` and `orphan_env_dirs` key on the file EXISTING and take no lock, so a repair
    # that renamed the record aside before writing the reseed would drop the env out of `list`, the
    # capacity view and the admission count — and offer it to the orphan-folder sweep as a remnant.
    # The corrupt bytes are preserved as a COPY, so the path is occupied throughout.
    store = MetadataStore(tmp_path / "zfs")
    write_corrupt_env(store, "slug-abc123")

    assert store.read("slug-abc123") is not None

    assert store.list_env_ids() == ["slug-abc123"]
    assert store.orphan_env_dirs() == []
    assert store.metadata_path("slug-abc123").is_file()


def test_the_reseed_records_create_so_the_env_derives_error(tmp_path: Path) -> None:
    # `derive_status` branches on op=stop|delete BEFORE the recorded-error short-circuit
    # (status.py), so salvaging the op out of the corrupt bytes would hide the very fault the
    # reseed exists to surface. The op is always `create`, whatever the bytes say.
    store = MetadataStore(tmp_path)
    write_corrupt_env(store, "e-bad", _SALVAGEABLE)

    meta = store.read("e-bad")

    assert meta is not None
    assert meta.op is EnvOp.create
    assert (
        derive_status(meta.op, None, meta.restarts_at_last_ready, errored=meta.has_error)
        is EnvStatus.error
    )


def test_the_reseed_salvages_the_identity_the_corrupt_bytes_still_carry(tmp_path: Path) -> None:
    # A record that parses as JSON but fails validation — the hand-edited or partially written case
    # — usually still carries its identity. Keeping what it says beats inventing a replacement, and
    # the display name rides with the rest: dropping it would revert a renamed env's card to its
    # env-id label on top of the corruption it is already reporting. So does the managing client
    # (slice 250): dropping it would put a client's env back in the operator's list.
    store = MetadataStore(tmp_path)
    write_corrupt_env(store, "e-bad", _SALVAGEABLE)

    meta = store.read("e-bad")

    assert meta is not None
    assert meta.repo == "pvginkel/DesignAssistant"
    assert meta.created_at == datetime(2026, 7, 1, 10, 0, tzinfo=UTC)
    assert meta.name == "design work"
    assert meta.managed_by == "pilot"


def test_the_reseed_admits_an_unknown_identity_rather_than_inventing_one(tmp_path: Path) -> None:
    # Nothing is salvageable from bytes that do not even parse, and BOTH invented facts get the
    # unknown treatment: `repo` reaches the wire as `Environment.repo`, so it must never name a
    # repository nobody read, and `created_at` must not claim the env was created at the moment it
    # broke — which would also sort a months-old env as the newest one in `list`.
    store = MetadataStore(tmp_path)
    write_corrupt_env(store, "e-bad", "\x00\x01 truncated")

    meta = store.read("e-bad")

    assert meta is not None
    assert meta.repo == UNKNOWN_REPO
    assert meta.created_at == UNKNOWN_CREATED_AT
    assert meta.name is None
    assert meta.managed_by is None


def test_the_reseed_marks_the_record_as_the_repairs_stand_in(tmp_path: Path) -> None:
    # The marker is what stops an automatic pass re-driving the env off invented identity (the boot
    # upgrade roll's gate 5 — test_upgrade_roll.py). It survives every mutator except `set_op`:
    # recording an op is the operator decision the marker was waiting for.
    store = MetadataStore(tmp_path)
    write_corrupt_env(store, "e-bad")

    assert store.read("e-bad").quarantined_at is not None
    assert store.append_issue("e-bad", BRINGUP_ERROR).quarantined_at is not None

    assert store.set_op("e-bad", EnvOp.start).quarantined_at is None
    assert store.read("e-bad").quarantined_at is None  # …and durably so


def test_the_quarantine_announces_the_repair_exactly_once(tmp_path: Path) -> None:
    # The repair is what makes the fault loud — the startup baseline that most often meets one is
    # emit-free by design (change_reconciler.py). It announces per CORRUPTION, not per read:
    # the record is valid afterwards, so re-reading it says nothing.
    store = MetadataStore(tmp_path)
    announced: list[str] = []
    store.on_quarantine = announced.append
    write_corrupt_env(store, "e-bad")

    store.read("e-bad")
    store.read("e-bad")

    assert announced == ["e-bad"]


def test_an_io_failure_never_quarantines_and_never_reseeds(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # An OS-level read failure is NOT the corruption fault: it is usually transient, and its most
    # concrete case is a teardown removing the env folder under a concurrent projection — reseeding
    # there would resurrect a deleted env. It reads as absent, loud in the log and silent to
    # Telegram. (A directory where the record should be is a read failure the OS raises for real.)
    store = MetadataStore(tmp_path)
    announced: list[str] = []
    store.on_quarantine = announced.append
    store.metadata_path("e-io").mkdir(parents=True)

    with caplog.at_level(logging.ERROR):
        assert store.read("e-io") is None

    assert announced == []
    assert not (store.env_dir("e-io") / QUARANTINE_FILENAME).exists()
    assert store.metadata_path("e-io").is_dir()  # nothing was written over it
    assert "could not be read" in caplog.text


def test_a_repair_that_cannot_be_written_reads_as_absent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The repair's own WRITES are guarded exactly like its read. A poison record on a share that is
    # momentarily not writable (ENOSPC, a quota, a read-only remount) must not raise out of `read`:
    # that raise travels the projection → baseline → watch.start → lifespan path and crash-loops the
    # controller, which is the outage the whole degrade exists to prevent. It reads as absent.
    store = MetadataStore(tmp_path)
    announced: list[str] = []
    store.on_quarantine = announced.append
    write_corrupt_env(store, "e-bad")
    (store.env_dir("e-bad") / QUARANTINE_FILENAME).mkdir()  # the preserve-the-bytes write will fail

    with caplog.at_level(logging.ERROR):
        assert store.read("e-bad") is None

    assert announced == []
    assert store.metadata_path("e-bad").read_text(encoding="utf-8") == "{ not json"  # not reseeded
    assert "could not be written" in caplog.text


class _TeardownBeforeTheLockStore(MetadataStore):
    """A store whose env folder is removed by a concurrent teardown *before* the quarantine takes
    the env lock — it unlinks after every successful read, ``read``'s own outer one included.
    ``remove_env`` holds no metadata env lock while it unlinks, so nothing excludes this
    interleave."""

    def _read_bytes(self, env_id: str) -> bytes | None:
        raw = super()._read_bytes(env_id)
        if raw is not None:
            shutil.rmtree(self.env_dir(env_id))
        return raw


def test_a_teardown_before_the_repair_takes_the_lock_reads_as_absent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The quarantine's in-lock RE-READ is what answers this one: by the time the reader owns the
    # env lock the record is gone, so the repair returns before it declares the corruption or
    # writes anything, and the read gives the same "absent" answer every other IO failure gives
    # instead of raising into the caller. (The writes themselves are driven by the between-the-
    # writes case below — this fake never reaches them.)
    store = _TeardownBeforeTheLockStore(tmp_path)
    announced: list[str] = []
    store.on_quarantine = announced.append
    write_corrupt_env(store, "e-bad")

    with caplog.at_level(logging.ERROR):
        assert store.read("e-bad") is None

    assert announced == []
    assert "is corrupt" not in caplog.text  # the repair returned ahead of its own declaration
    assert not store.env_dir("e-bad").exists()
    assert store.list_env_ids() == []


class _TeardownBetweenTheWritesStore(MetadataStore):
    """A store whose env folder is removed by a concurrent teardown *between* the quarantine's two
    writes — after the corrupt bytes are preserved beside the record, before the reseed lands.

    That is the only interleave in which the reseed's write path is observable at all: with the
    folder already gone the preserve-the-bytes write raises first and the reseed is never
    attempted. The trigger is the preserved sibling's existence, which nothing but that first write
    produces; ``metadata_path`` is the reseed's next call either way — ``write`` resolves the path
    ahead of its ``mkdir``."""

    def metadata_path(self, env_id: str) -> Path:
        path = super().metadata_path(env_id)
        if (path.parent / QUARANTINE_FILENAME).exists():
            shutil.rmtree(path.parent)
        return path


def test_a_teardown_between_the_repairs_writes_leaves_the_env_deleted(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The repair creates NO directory — it writes the reseed straight to the path rather than
    # through `write`, whose mkdir would rebuild the env folder the delete just removed and bring
    # the env back as `unknown/unknown`, errored, after the operator deleted it. Here the reseed
    # write is genuinely attempted and fails on the vanished folder: the record reads as absent,
    # nothing is announced, and the env stays deleted.
    #
    # This drives the interleave in which the teardown has *finished* — the folder is gone. The
    # narrower window `remove_env` holds open on purpose (metadata.json unlinked, rmdir pending,
    # D131) is NOT covered here and does NOT hold: with the parent still present the reseed lands
    # and the env comes back. That gap is carded for the operator, not closed by this slice
    # (`MetadataStore._quarantine`'s docstring states it).
    store = _TeardownBetweenTheWritesStore(tmp_path)
    announced: list[str] = []
    store.on_quarantine = announced.append
    write_corrupt_env(store, "e-bad")

    with caplog.at_level(logging.ERROR):
        assert store.read("e-bad") is None

    assert announced == []
    assert "could not be written" in caplog.text  # the reseed write was reached, and failed
    assert not store.env_dir("e-bad").exists()  # not resurrected — this interleave only
    assert store.list_env_ids() == []


class _RacingStore(MetadataStore):
    """A store whose readers all reach the corrupt bytes BEFORE any of them takes the env lock —
    the interleave the quarantine's in-lock re-read exists for.

    The barrier is one-shot per thread: the re-read the quarantine takes inside the lock must not
    queue on it, or nothing would ever release it."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self._gate = threading.Barrier(2, timeout=10)
        self._seen: set[str] = set()
        self._seen_lock = threading.Lock()

    def _read_bytes(self, env_id: str) -> bytes | None:
        raw = super()._read_bytes(env_id)
        with self._seen_lock:
            first = threading.current_thread().name not in self._seen
            self._seen.add(threading.current_thread().name)
        if first:
            self._gate.wait()
        return raw


def test_two_readers_meeting_one_poison_record_quarantine_it_once(tmp_path: Path) -> None:
    # Idempotent under concurrency: one quarantine, one announcement, and the loser reads back the
    # reseed rather than writing a second one. Two reseeds would carry different `op_set_at` stamps
    # (the reseed stamps it with its own `now`).
    store = _RacingStore(tmp_path)
    announced: list[str] = []
    store.on_quarantine = announced.append
    write_corrupt_env(store, "e-bad")

    results: dict[str, EnvMetadata | None] = {}

    def read(name: str) -> None:
        results[name] = store.read("e-bad")

    threads = [threading.Thread(target=read, args=(n,), name=n) for n in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive(), f"{t.name} did not finish — the quarantine deadlocked"

    assert announced == ["e-bad"]
    assert results["a"] is not None and results["b"] is not None
    assert results["a"].op_set_at == results["b"].op_set_at  # ONE reseed, read by both
    preserved = store.env_dir("e-bad") / QUARANTINE_FILENAME
    assert preserved.read_text(encoding="utf-8") == "{ not json"


# --- slice 243: the env's last activity ---------------------------------------------------


def test_a_new_record_carries_no_last_activity() -> None:
    # Null is "nothing recorded yet" — a fresh env has seen no use.
    assert new_metadata("e-1", "ns/Repo").last_env_activity is None


def test_a_record_written_before_the_last_activity_existed_reads_as_none(tmp_path: Path) -> None:
    # The storage-layout half of change-discipline: a live metadata.json predating the field loads
    # as nothing recorded (extra="ignore" plus the default), and the first fold writes it.
    store = MetadataStore(tmp_path)
    path = store.metadata_path("e-old")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "envId": "e-old",
                "repo": "ns/Repo",
                "op": "start",
                "createdAt": "2026-07-01T12:00:00Z",
                "opSetAt": "2026-07-01T12:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    assert store.read("e-old").last_env_activity is None
    assert store.record_activity("e-old", NOW) is True
    assert '"lastEnvActivity"' in path.read_text(encoding="utf-8")
    assert store.read("e-old").last_env_activity == NOW


def test_record_activity_moves_the_value_forward_only(tmp_path: Path) -> None:
    store = MetadataStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo"))
    later = NOW + timedelta(minutes=1)

    assert store.record_activity("e-1", NOW) is True
    assert store.record_activity("e-1", later) is True
    assert store.record_activity("e-1", NOW) is False  # never back
    assert store.read("e-1").last_env_activity == later


@pytest.mark.parametrize("offset", [timedelta(0), -timedelta(seconds=1)], ids=["equal", "older"])
def test_record_activity_writes_nothing_when_the_value_does_not_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offset: timedelta
) -> None:
    store = MetadataStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo"))
    store.record_activity("e-1", NOW)

    def no_write(_meta: object) -> None:
        raise AssertionError("record_activity wrote a record whose value did not move")

    monkeypatch.setattr(store, "write", no_write)

    assert store.record_activity("e-1", NOW + offset) is False


def test_record_activity_creates_no_record_for_an_env_that_has_none(tmp_path: Path) -> None:
    # A torn-down env's folder is gone: a late fold must not put a record back.
    store = MetadataStore(tmp_path)

    assert store.record_activity("proj-abc123", NOW) is False
    assert not store.env_dir("proj-abc123").exists()


def test_record_activity_declines_an_env_being_deleted(tmp_path: Path) -> None:
    # remove_env unlinks metadata.json without the env lock, after set_op(delete) — so the
    # in-lock op check is what keeps a fold racing the teardown from resurrecting the record.
    store = MetadataStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo"))
    store.set_op("e-1", EnvOp.delete)
    before = store.metadata_path("e-1").read_bytes()

    assert store.record_activity("e-1", NOW) is False
    assert store.metadata_path("e-1").read_bytes() == before


@pytest.mark.parametrize("op", [EnvOp.start, EnvOp.stop, EnvOp.delete, EnvOp.create])
def test_no_op_moves_or_clears_the_last_activity(tmp_path: Path, op: EnvOp) -> None:
    # A stop, a start and a restart leave the value where real use put it — the inverse of the
    # pod-alive marker, which set_op clears.
    store = MetadataStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo"))
    store.record_activity("e-1", NOW)

    assert store.set_op("e-1", op).last_env_activity == NOW
    assert store.read("e-1").last_env_activity == NOW


# --- the managing client (slice 250) -------------------------------------------------------


def test_new_metadata_records_the_manager_it_is_handed_and_none_by_default(tmp_path: Path) -> None:
    store = MetadataStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo", managed_by="pilot"))
    store.write(new_metadata("e-2", "ns/Repo"))

    assert '"managedBy": "pilot"' in store.metadata_path("e-1").read_text(encoding="utf-8")
    assert store.read("e-1").managed_by == "pilot"
    assert store.read("e-2").managed_by is None


def test_a_record_written_before_the_manager_existed_reads_as_unmanaged(tmp_path: Path) -> None:
    # The storage-layout half of change-discipline: a live metadata.json predating the field loads
    # as managed by no client, with no migration.
    store = MetadataStore(tmp_path)
    path = store.metadata_path("e-old")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "envId": "e-old",
                "repo": "ns/Repo",
                "op": "start",
                "createdAt": "2026-07-01T12:00:00Z",
                "opSetAt": "2026-07-01T12:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    assert store.read("e-old").managed_by is None


def test_every_mutator_keeps_the_manager(tmp_path: Path) -> None:
    # Set once at create and changed by nothing after it: each mutator rewrites the whole record,
    # read → copy → write, so a lifecycle op, an issue, a mode, an activity fold or a rename leaves
    # the manager where create put it.
    store = MetadataStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo", managed_by="pilot"))

    store.set_op("e-1", EnvOp.start)
    store.append_issue("e-1", BRINGUP_ERROR)
    store.clear_issues("e-1")
    store.set_mode("e-1", EnvMode.recovery, "the manifest does not parse")
    store.set_mode("e-1", EnvMode.normal, None)
    store.record_activity("e-1", NOW)
    store.set_name("e-1", "Pilot · Spike")
    store.set_name("e-1", None)
    store.set_op("e-1", EnvOp.stop)

    assert store.read("e-1").managed_by == "pilot"


@pytest.mark.parametrize("stored", ["", 7, None, ["pilot"]], ids=["empty", "int", "null", "list"])
def test_the_reseed_salvages_no_manager_from_a_value_of_the_wrong_shape(
    tmp_path: Path, stored: object
) -> None:
    # Under the same condition as the name: a value that is not a non-empty string salvages
    # nothing, so the repair never invents a manager.
    store = MetadataStore(tmp_path)
    corrupt = json.loads(_SALVAGEABLE) | {"managedBy": stored}
    write_corrupt_env(store, "e-bad", json.dumps(corrupt))

    meta = store.read("e-bad")

    assert meta is not None and meta.quarantined_at is not None
    assert meta.name == "design work"
    assert meta.managed_by is None
