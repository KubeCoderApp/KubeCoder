"""Unit tests for the per-env lifecycle gate (slice 062, D127; design §5.1-5.3, §7 seam 3).

Direct ``EnvGate`` construction (no context). The job-slot mutual-exclusion test uses a REAL
small ``ThreadPoolExecutor`` + ``threading.Event`` (C-2: no new fakes of controlled components).
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from kubecoder_controller.env_gate import EnvGate, JobKind, SafePoint, TreeBusy

ENV = "env-aaa111"


def test_current_defaults_to_zero_and_supersede_bumps() -> None:
    # TS-01-01: a never-seen env reads 0 (lazily creating the entry); a supersede bumps it to 1.
    gate = EnvGate()
    assert gate.current(ENV) == 0
    gate.supersede(ENV)
    assert gate.current(ENV) == 1
    gate.supersede(ENV)
    assert gate.current(ENV) == 2


def test_generation_peek_does_not_create_entry() -> None:
    # Seam 3: generation() introspects WITHOUT lazily creating (a never-seen env reads 0).
    gate = EnvGate()
    assert gate.generation("never-seen") == 0
    assert gate.current(ENV) == 0  # current DOES create
    gate.supersede(ENV)
    assert gate.generation(ENV) == 1  # then it reflects the live generation


def test_is_current_fires_hook_then_compares() -> None:
    # TS-01-02: the safe-point hook fires first (with no lock held); a supersede inside it advances
    # the generation past the captured one, so is_current returns False.
    gate = EnvGate()
    fired: list[tuple[SafePoint, str]] = []

    def hook(safe_point: SafePoint, env_id: str) -> None:
        fired.append((safe_point, env_id))
        gate.supersede(env_id)  # takes the short lock (no reentrancy — the hook runs unlocked)

    gate.on_safe_point = hook
    gen = gate.current(ENV)  # 0
    assert gate.is_current(ENV, gen, SafePoint.before_pod) is False  # hook bumped past gen
    assert fired == [(SafePoint.before_pod, ENV)]


def test_is_current_true_when_generation_unchanged() -> None:
    gate = EnvGate()
    seen: list[SafePoint] = []
    gate.on_safe_point = lambda safe_point, _env: seen.append(safe_point)
    gen = gate.current(ENV)
    assert gate.is_current(ENV, gen, SafePoint.after_pod) is True  # no supersede → still current
    assert seen == [SafePoint.after_pod]


def test_job_slot_is_mutually_exclusive_and_reports_in_flight() -> None:
    # TS-01-03: two real threads both entering job(env, bringup). Thread A holds the slot parked on
    # an Event; thread B blocks until A exits (mutual exclusion). in_flight reports bringup while a
    # job holds the slot and None once both release.
    gate = EnvGate()
    a_holds = threading.Event()
    release_a = threading.Event()
    b_entered = threading.Event()
    order: list[str] = []

    def job_a() -> None:
        with gate.job(ENV, JobKind.bringup):
            order.append("a-enter")
            a_holds.set()
            release_a.wait(timeout=5)
            order.append("a-exit")

    def job_b() -> None:
        assert a_holds.wait(timeout=5)  # start only after A holds the slot
        b_entered.set()
        with gate.job(ENV, JobKind.bringup):
            order.append("b-enter")

    assert gate.in_flight(ENV) is None
    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_a = pool.submit(job_a)
        fut_b = pool.submit(job_b)
        assert a_holds.wait(timeout=5)
        assert b_entered.wait(timeout=5)
        # B is blocked on the slot while A holds it — B has not entered its job body.
        assert not fut_b.done()
        assert order == ["a-enter"]
        assert gate.in_flight(ENV) == JobKind.bringup  # A holds the slot

        release_a.set()  # let A exit; B then acquires the slot and runs
        fut_a.result(timeout=5)
        fut_b.result(timeout=5)

    assert order == ["a-enter", "a-exit", "b-enter"]  # serialized, never overlapping
    assert gate.in_flight(ENV) is None  # both released


def test_job_epoch_counts_started_jobs_and_survives_a_job_that_came_and_went() -> None:
    # Slice 082. `in_flight` is a point-in-time fact: a job can take the slot, do its work and
    # release it entirely inside another thread's window, leaving `in_flight` reading None on BOTH
    # sides — as if it had never run. That is the blind spot the departure detector would decide in
    # (it consults the gate, then takes a 30s-bounded apiserver read, then writes). The epoch is the
    # fact that survives time passing: it only ever goes up, and it goes up on ACQUIRE.
    gate = EnvGate()
    assert gate.job_epoch(ENV) == 0  # a never-seen env has run nothing

    before = gate.job_epoch(ENV)
    with gate.job(ENV, JobKind.bringup):
        assert gate.job_epoch(ENV) == before + 1  # bumped on acquire, not on release
    after_one = gate.job_epoch(ENV)

    # …the job is over: `in_flight` is None again, exactly as it was BEFORE the job ran — which is
    # why a reader holding `before` cannot distinguish the two states from `in_flight` alone.
    assert gate.in_flight(ENV) is None
    assert after_one != before  # but the epoch can, and does

    with gate.job(ENV, JobKind.teardown):  # every job kind counts — any of them may touch the pod
        pass
    assert gate.job_epoch(ENV) == after_one + 1
    assert gate.job_epoch("env-bbb222") == 0  # strictly per env


def test_quiescent_covers_the_queued_window_in_flight_leaves_open() -> None:
    # Slice 216. The slot is taken on the WORKER thread, so between submit and a pool thread
    # picking the work up `in_flight` reports nothing — for an unbounded time. An ① wait anchored
    # on "has the bring-up I scheduled run?" cannot live in that hole, so the count is bumped by
    # the submitting op itself and dropped when the job releases the slot.
    gate = EnvGate()
    assert gate.quiescent(ENV) is True  # a never-seen env has nothing outstanding

    gate.submitted(ENV)
    assert gate.in_flight(ENV) is None  # queued: the slot is not taken yet
    assert gate.quiescent(ENV) is False  # …but the job is outstanding all the same

    with gate.job(ENV, JobKind.bringup):
        assert gate.quiescent(ENV) is False
    assert gate.quiescent(ENV) is True
    assert gate.quiescent("env-bbb222") is True  # strictly per env


def test_a_submit_taken_back_leaves_nothing_outstanding() -> None:
    # The submitted/job pair is what the anchor rests on: a submit the pool refused must not leave
    # a job outstanding for a run that will never happen.
    gate = EnvGate()
    gate.submitted(ENV)
    gate.submitted(ENV, -1)
    assert gate.quiescent(ENV) is True


def test_on_settled_fires_once_as_the_last_job_drops() -> None:
    # The ① wait's wake: a job whose last projection published while it still held the slot would
    # otherwise leave a satisfied predicate unanswered until the caller's budget expired. It fires
    # on the LAST drop only — two queued jobs are one settle, not two.
    settled: list[str] = []
    gate = EnvGate(on_settled=settled.append)
    gate.submitted(ENV)
    gate.submitted(ENV)

    with gate.job(ENV, JobKind.bringup):
        pass
    assert settled == []  # one still outstanding

    with gate.job(ENV, JobKind.teardown):
        pass
    assert settled == [ENV]


def test_job_yields_current_generation() -> None:
    gate = EnvGate()
    gate.supersede(ENV)  # generation → 1
    with gate.job(ENV, JobKind.teardown) as gen:
        assert gen == 1
        assert gate.in_flight(ENV) == JobKind.teardown


def test_discard_prunes_the_entry() -> None:
    # TS-01-04: discard on the success path prunes the entry (in_flight None; a fresh current()
    # re-creates at 0).
    gate = EnvGate()
    gate.supersede(ENV)
    gate.supersede(ENV)
    assert gate.current(ENV) == 2
    gate.discard(ENV)
    assert gate.in_flight(ENV) is None
    assert gate.generation(ENV) == 0  # pruned → introspection sees a fresh 0
    assert gate.current(ENV) == 0  # re-created fresh


def test_discard_during_job_is_benign() -> None:
    # The job contextmanager captures the entry locally, so a discard firing mid-job (the teardown
    # success path prunes inside its own job block) still releases the slot cleanly.
    gate = EnvGate()
    with gate.job(ENV, JobKind.teardown):
        gate.discard(ENV)  # prune while the slot is held
    # a subsequent job for the same (re-created) env-id acquires cleanly — no leaked/held slot
    with gate.job(ENV, JobKind.bringup) as gen:
        assert gen == 0
    assert gate.in_flight(ENV) is None


# --- slice 245: the file surface's hold on the env's tree -----------------------------------------


def test_a_file_op_is_refused_while_a_job_is_queued_or_running() -> None:
    gate = EnvGate()
    gate.submitted(ENV)  # queued: the slot is not taken yet, the job is outstanding all the same
    with pytest.raises(TreeBusy), gate.file_op(ENV):
        pass
    with gate.job(ENV, JobKind.teardown):
        with pytest.raises(TreeBusy), gate.file_op(ENV):
            pass
    with gate.file_op(ENV):  # settled: admitted
        pass
    gate.submitted("env-bbb222")
    with gate.file_op(ENV):  # strictly per env
        pass


def test_file_ops_run_concurrently_and_leave_the_slot_free() -> None:
    gate = EnvGate()
    with gate.file_op(ENV), gate.file_op(ENV):
        assert gate.in_flight(ENV) is None
        assert gate.quiescent(ENV) is True
    gate.submitted(ENV)
    with gate.job(ENV, JobKind.bringup):  # nothing left to wait for
        assert gate.in_flight(ENV) == JobKind.bringup


def test_a_job_scheduled_during_a_file_op_waits_for_it_to_finish() -> None:
    # The job is submitted and its pool thread takes the slot while the file op holds the tree: it
    # does not enter its body — touching the tree — until the file op exits, and no further file op
    # is admitted meanwhile.
    gate = EnvGate()
    release = threading.Event()
    holding = threading.Event()
    order: list[str] = []

    def file_op() -> None:
        with gate.file_op(ENV):
            holding.set()
            release.wait(timeout=5)
            order.append("file-op-exit")

    def bring_up() -> None:
        with gate.job(ENV, JobKind.bringup):
            order.append("job-enter")

    with ThreadPoolExecutor(max_workers=2) as pool:
        held = pool.submit(file_op)
        assert holding.wait(timeout=5)
        gate.submitted(ENV)
        job = pool.submit(bring_up)
        with pytest.raises(TreeBusy), gate.file_op(ENV):
            pass
        assert not job.done()
        assert order == []
        release.set()
        held.result(timeout=5)
        job.result(timeout=5)

    assert order == ["file-op-exit", "job-enter"]
    assert gate.quiescent(ENV) is True
