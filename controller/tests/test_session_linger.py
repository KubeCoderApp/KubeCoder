"""The last known session list, made durable (slice 189).

Disk only — a real ``MetadataStore`` over ``tmp_path``, no cluster and no worker: the service's
whole job is deciding *when* a pulled set is worth a write, so every test asserts on the record
on disk and on how many writes reached it.
"""

from __future__ import annotations

import threading
from pathlib import Path

from kubecoder_contracts import SessionMode, SessionState
from kubecoder_controller.metadata import EnvOp, MetadataStore, new_metadata
from kubecoder_controller.session_linger import SessionLingerLoop, SessionLingerService
from kubecoder_controller.testing import session_view

ENV_ID = "pvginkel-da-abc"


def _store(tmp_path: Path) -> MetadataStore:
    store = MetadataStore(tmp_path)
    store.write(new_metadata(ENV_ID, "pvginkel/DA"))
    return store


class _CountingStore(MetadataStore):
    """A store that counts session writes — the thing every timing decision here is about."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.session_writes: list[str] = []

    def set_sessions(self, env_id, sessions):  # type: ignore[no-untyped-def]
        self.session_writes.append(env_id)
        return super().set_sessions(env_id, sessions)


def _counting(tmp_path: Path) -> _CountingStore:
    store = _CountingStore(tmp_path)
    store.write(new_metadata(ENV_ID, "pvginkel/DA"))
    return store


def test_a_membership_change_is_written_immediately(tmp_path: Path) -> None:
    # The lingering list's whole point: a session created, ended or reaped is what a stopped env
    # must still show, so it must not wait on the five-minute tick.
    store = _counting(tmp_path)
    service = SessionLingerService(store)

    service.record(ENV_ID, [session_view("claude")])

    assert store.session_writes == [ENV_ID]
    assert [s.name for s in store.read(ENV_ID).sessions] == ["claude"]

    service.record(ENV_ID, [session_view("claude"), session_view("claude-2")])

    assert store.session_writes == [ENV_ID, ENV_ID]
    assert [s.name for s in store.read(ENV_ID).sessions] == ["claude", "claude-2"]


def test_an_interactive_session_going_stopped_is_a_membership_change(tmp_path: Path) -> None:
    # ``state`` is part of the set, not detail within it: an interactive session that ends leaves
    # a ``stopped`` row behind before it is reaped, and that is what the operator sees change.
    store = _counting(tmp_path)
    service = SessionLingerService(store)
    service.record(ENV_ID, [session_view("claude")])

    service.record(ENV_ID, [session_view("claude", state=SessionState.stopped)])

    assert store.session_writes == [ENV_ID, ENV_ID]
    assert store.read(ENV_ID).sessions[0].state is SessionState.stopped


def test_a_title_or_activity_move_alone_takes_no_write_and_flushes_on_the_pass(
    tmp_path: Path,
) -> None:
    # The lock, not the bytes: every write here takes the env lock the lifecycle mutators take,
    # and ``title``/``lastActivityAt`` move on every Claude turn. So a within-set move is parked
    # and the five-minute pass flushes it — the crash backstop the operator asked for.
    store = _counting(tmp_path)
    service = SessionLingerService(store)
    service.record(ENV_ID, [session_view("claude", title="Reviewing the chart")])
    assert store.session_writes == [ENV_ID]

    service.record(ENV_ID, [session_view("claude", title="Writing the plan")])
    service.record(ENV_ID, [session_view("claude", title="Running the gate")])

    assert store.session_writes == [ENV_ID]  # no second write for either turn
    assert store.read(ENV_ID).sessions[0].title == "Reviewing the chart"

    service.run_pass()

    assert store.session_writes == [ENV_ID, ENV_ID]  # ONE write, carrying the newest title
    assert store.read(ENV_ID).sessions[0].title == "Running the gate"


def test_an_unchanged_set_leaves_nothing_to_flush(tmp_path: Path) -> None:
    # The steady state — a poke whose set matches the record exactly — must not park a flush, or
    # every idle env would take a write every five minutes forever.
    store = _counting(tmp_path)
    service = SessionLingerService(store)
    service.record(ENV_ID, [session_view("claude")])
    service.record(ENV_ID, [session_view("claude")])

    service.run_pass()

    assert store.session_writes == [ENV_ID]


def test_a_membership_change_cancels_a_parked_flush(tmp_path: Path) -> None:
    # A parked within-set move is superseded by the membership write that follows it: the pass
    # must not then write the older set back over it.
    store = _counting(tmp_path)
    service = SessionLingerService(store)
    service.record(ENV_ID, [session_view("claude", title="one")])
    service.record(ENV_ID, [session_view("claude", title="two")])  # parked
    service.record(ENV_ID, [session_view("claude", title="two"), session_view("claude-2")])

    service.run_pass()

    assert store.session_writes == [ENV_ID, ENV_ID]  # the create, not a third flush write
    assert [s.name for s in store.read(ENV_ID).sessions] == ["claude", "claude-2"]


def test_the_pass_clears_what_it_flushed(tmp_path: Path) -> None:
    # A flushed env is no longer behind, so a second pass with nothing new writes nothing.
    store = _counting(tmp_path)
    service = SessionLingerService(store)
    service.record(ENV_ID, [session_view("claude", title="one")])
    service.record(ENV_ID, [session_view("claude", title="two")])
    service.run_pass()

    service.run_pass()

    assert store.session_writes == [ENV_ID, ENV_ID]


def test_a_torn_down_env_is_tolerated(tmp_path: Path) -> None:
    # The env's record can go away between the pull and the write (a teardown). There is nothing
    # left to linger for, and the subscriber's refresh must not raise.
    store = _counting(tmp_path)
    service = SessionLingerService(store)

    service.record("pvginkel-da-gone", [session_view("claude")])

    assert store.session_writes == []

    # And the same on the flush path: the record disappears after the move was parked.
    service.record(ENV_ID, [session_view("claude", title="one")])
    service.record(ENV_ID, [session_view("claude", title="two")])
    store.metadata_path(ENV_ID).unlink()

    service.run_pass()  # must not raise


def test_the_list_lingers_through_a_stop(tmp_path: Path) -> None:
    # The rule the whole phase exists for: nothing clears the list. Recording an op — the mutator
    # that DOES clear the pod-alive marker — leaves it standing, so a stopped env still reports
    # the sessions it last had.
    store = _store(tmp_path)
    service = SessionLingerService(store)
    service.record(
        ENV_ID, [session_view("claude"), session_view("batch-1", mode=SessionMode.headless)]
    )

    store.set_op(ENV_ID, EnvOp.stop)

    assert [s.name for s in store.read(ENV_ID).sessions] == ["claude", "batch-1"]


def test_the_list_survives_a_restart(tmp_path: Path) -> None:
    # Persisted, not cached: a second store over the same share — a restarted controller — reads
    # the list back, both kinds and every field.
    service = SessionLingerService(_store(tmp_path))
    service.record(ENV_ID, [session_view("claude", title="Reviewing the chart", cwd="DA")])

    restarted = MetadataStore(tmp_path).read(ENV_ID)

    assert restarted is not None
    assert [(s.name, s.title, s.cwd, s.mode) for s in restarted.sessions] == [
        ("claude", "Reviewing the chart", "DA", SessionMode.interactive)
    ]


def test_the_loop_ticks_the_pass(tmp_path: Path) -> None:
    # The bespoke periodic driver (there is no scheduler to register on): its tick runs the pass,
    # and a pass that raises never kills the loop.
    store = _counting(tmp_path)
    service = SessionLingerService(store)
    service.record(ENV_ID, [session_view("claude", title="one")])
    service.record(ENV_ID, [session_view("claude", title="two")])
    loop = SessionLingerLoop(service, tick=0.01)

    loop._tick_once()

    assert store.session_writes == [ENV_ID, ENV_ID]

    def boom() -> None:
        raise RuntimeError("pass exploded")

    service.run_pass = boom  # type: ignore[method-assign]
    loop._tick_once()  # contained, not raised


def test_the_started_loop_is_a_daemon_thread_and_stops(tmp_path: Path) -> None:
    # It must never hold the process open: the lifespan stops it beside the other two daemons.
    loop = SessionLingerLoop(SessionLingerService(_store(tmp_path)), tick=0.01)
    loop.start()
    try:
        assert loop._thread is not None
        assert loop._thread.daemon
    finally:
        loop.stop()
    loop._thread.join(timeout=5.0)
    assert not loop._thread.is_alive()


def test_record_and_the_pass_are_serialised(tmp_path: Path) -> None:
    # One mutex covers the dirty map AND the writes it decides, so a flush can never interleave
    # with a membership write and land a stale set behind it. Drive it: a pass parked inside its
    # write while ``record`` runs on another thread must complete before that record's own write.
    store = _counting(tmp_path)
    service = SessionLingerService(store)
    service.record(ENV_ID, [session_view("claude", title="one")])
    service.record(ENV_ID, [session_view("claude", title="two")])  # parked for the flush

    inside = threading.Event()
    release = threading.Event()
    real_set = store.set_sessions

    def parked(env_id, sessions):  # type: ignore[no-untyped-def]
        inside.set()
        assert release.wait(timeout=5.0)
        return real_set(env_id, sessions)

    store.set_sessions = parked  # type: ignore[method-assign]
    flusher = threading.Thread(target=service.run_pass)
    flusher.start()
    assert inside.wait(timeout=5.0)

    recorder = threading.Thread(
        target=service.record, args=(ENV_ID, [session_view("claude"), session_view("claude-2")])
    )
    recorder.start()
    recorder.join(timeout=0.5)
    # Blocked on the service lock the parked flush holds: unserialised, it would have taken its
    # membership write here and the flush would then land the older set back on top of it.
    assert recorder.is_alive()
    assert store.session_writes == [ENV_ID]

    release.set()
    flusher.join(timeout=5.0)
    recorder.join(timeout=5.0)

    # The membership write ran after the flush, so the newer set is what stands on disk.
    assert [s.name for s in store.read(ENV_ID).sessions] == ["claude", "claude-2"]
