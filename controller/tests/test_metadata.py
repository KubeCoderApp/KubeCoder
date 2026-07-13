from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kubecoder_contracts import ErrorInfo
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


# --- slice 082: the read-modify-writes are serialised per env (CT-01..CT-03) ------------

BRINGUP_ERROR = ErrorInfo(
    type="internal", title="bring-up failed", time=datetime(2026, 7, 1, tzinfo=UTC)
)

SLOW = 0.3  # the slow reader's pause — long enough for the racer to complete inside it
LEAD = 0.05  # the slow mutator's head start, so the racer runs inside its read-modify-write


class SlowReadStore(MetadataStore):
    """A store whose ``read()`` takes an **unconditional**, bounded pause — keyed by calling thread,
    so the racing thread stays fast.

    The pause never *waits on the other thread*: under the fix a mutator holds the env lock across
    its whole read-modify-write, so a read that blocked until the racer finished would deadlock
    against the lock. A plain sleep instead widens the read→write window — on the **unserialised**
    store the racer slips in and its update is lost (the test fails); on the **serialised** one the
    racer simply blocks on the lock and then reads the fresh record (the test passes). Both
    terminate."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.read_delay: dict[str, float] = {}  # thread name -> seconds to pause after the read

    def read(self, env_id: str) -> EnvMetadata | None:
        meta = super().read(env_id)
        time.sleep(self.read_delay.get(threading.current_thread().name, 0.0))
        return meta


class SlowRecentsStore(MetadataStore):
    """A store whose ``recents()`` pauses unconditionally — widens ``record_recent``'s
    read-modify-write window on the one shared MRU file the same way."""

    def recents(self) -> list[str]:
        items = super().recents()
        time.sleep(0.1)
        return items


def _race(slow: Callable[[], object], fast: Callable[[], object]) -> None:
    """Start ``slow`` (whose read pauses), let it get inside its read-modify-write, then run
    ``fast``. Joins with a timeout and asserts both threads finished — a hang is a failure, not a
    stuck suite."""
    a = threading.Thread(target=slow, name="slow-mutator")
    b = threading.Thread(target=fast, name="fast-mutator")
    a.start()
    time.sleep(LEAD)
    b.start()
    for t in (a, b):
        t.join(timeout=10)
        assert not t.is_alive(), f"{t.name} did not finish — the store deadlocked"


@pytest.mark.parametrize("op", [EnvOp.stop, EnvOp.delete])
def test_concurrent_set_error_does_not_roll_back_a_set_op(tmp_path: Path, op: EnvOp) -> None:
    # CT-01/CT-02: a bring-up pool thread's set_error racing the API thread's set_op(stop|delete)
    # must not write its stale snapshot back over the op — the env must still derive `stopped`, and
    # the recovery pass's delete-resume (which keys on op == delete) must still fire. This fails
    # against the unserialised store: set_error read the pre-op record and clobbers it.
    store = SlowReadStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo"))
    store.read_delay["slow-mutator"] = SLOW

    _race(lambda: store.set_error("e-1", BRINGUP_ERROR), lambda: store.set_op("e-1", op))

    final = store.read("e-1")
    assert final is not None
    assert final.op is op  # the op survives the racing set_error
    assert final.last_error == BRINGUP_ERROR  # and the error survives too — both mutations landed


@pytest.mark.parametrize("mutator", ["set_op", "set_error", "clear_error", "set_name"])
def test_every_mutator_serialises_its_read_modify_write(tmp_path: Path, mutator: str) -> None:
    # CT-03: each mutator in turn plays the slow writer against a concurrent set_op(stop). If it did
    # not hold the env lock across its read-modify-write, its stale snapshot would roll the op back.
    store = SlowReadStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo"))
    store.set_error("e-1", BRINGUP_ERROR)  # so clear_error has something to clear
    store.read_delay["slow-mutator"] = SLOW

    slow: dict[str, Callable[[], object]] = {
        "set_op": lambda: store.set_op("e-1", EnvOp.start),
        "set_error": lambda: store.set_error("e-1", BRINGUP_ERROR),
        "clear_error": lambda: store.clear_error("e-1"),
        "set_name": lambda: store.set_name("e-1", "renamed"),
    }

    _race(slow[mutator], lambda: store.set_op("e-1", EnvOp.stop))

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

    _race(stamp, lambda: store.set_op("e-1", EnvOp.stop))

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
    # CT-03: the lock is per env, not global — a slow write on one env must not queue another env's
    # mutation behind it (one global lock would make the racer wait out the whole SLOW read).
    store = SlowReadStore(tmp_path)
    store.write(new_metadata("e-1", "ns/Repo"))
    store.write(new_metadata("e-2", "ns/Repo"))
    store.read_delay["slow-mutator"] = SLOW
    elapsed: list[float] = []

    def other_env() -> None:
        started = time.monotonic()
        store.set_op("e-2", EnvOp.stop)
        elapsed.append(time.monotonic() - started)

    _race(lambda: store.set_error("e-1", BRINGUP_ERROR), other_env)

    assert elapsed[0] < SLOW / 2  # e-2's mutation did not wait on e-1's in-flight write
    assert store.read("e-2").op is EnvOp.stop
    assert store.read("e-1").last_error == BRINGUP_ERROR
