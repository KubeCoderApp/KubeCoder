"""The boot upgrade roll (slice 083, D156; CT-07…CT-21) — a new KubeCoder version restarts every
running env, so no env pod ever runs a stale worker against a newer controller.

All fake-only: env folders via ``write_env``, pods seeded into ``FakeCoreV1`` **with a deployment
stamp** (``seed_pod(deployment_id=…)``) and mirrored into the ``LiveCache`` through the real
``live_pod_from_obj`` extraction, so the pass reads exactly what the watch would have warmed. The
mass roll and the ordering guard run through the **wired lifespan** (``TestClient(create_app(…))``);
the predicate and the two failure paths drive ``context.upgrade_roll.roll()`` directly.

CACHE CAVEAT: no watch events fire in these tests, so the ``LiveCache`` keeps the **pre-roll**
snapshot of a rolled env's pod. Status assertions are therefore made where they are unambiguous (a
recorded error wins over the pod, so an ``error`` verdict is exact); "the roll completed" is
asserted on the **cluster** (the recreated pod and its stamp) rather than on a cache-derived
``running``. """

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi.testclient import TestClient

from kubecoder_contracts import EnvStatus, ErrorInfo, EventType, ProblemType
from kubecoder_controller.app import create_app
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.constants import DEPLOYMENT_ID_ANNOTATION
from kubecoder_controller.env_gate import JobKind
from kubecoder_controller.live import live_pod_from_obj
from kubecoder_controller.metadata import EnvOp, MetadataStore
from kubecoder_controller.recovery import GRACE
from kubecoder_controller.testing import pod_key

from .conftest import (
    SAMPLE_CONFIG,
    SAMPLE_DEPLOYMENT_ID,
    CaptureEmitter,
    DeferredExecutor,
    FakeCoreV1,
    _api_exception,
    make_context,
    seed_pod,
    write_env,
)

REPO = "pvginkel/DesignAssistant"
# The previous deployment's id — shaped like the real one (the chart's UTC helm-render stamp), since
# the id is opaque and compared verbatim.
OLD = "2026-07-01 08:00:00Z"


# --- harness -------------------------------------------------------------------------------


def _seed_running(
    core: FakeCoreV1, cache: Any, env_id: str, *, deployment_id: str | None = None, **kwargs: Any
) -> dict[str, Any]:
    """A pod the cluster really has AND the warm cache holds — one object, extracted through the
    real ``live_pod_from_obj``, so the cached ``deployment_id`` is the one the watch would have
    lifted off the annotation (never a hand-built ``LivePod``). ``deployment_id=None`` seeds an
    **unstamped** (pre-slice) pod."""
    obj = seed_pod(core, env_id, deployment_id=deployment_id, **kwargs)
    cache.set_pod(env_id, live_pod_from_obj(obj))
    return obj


def _pod_deletes(core: FakeCoreV1) -> list[str]:
    return [name for kind, name in core.deleted if kind == "pod"]


def _cluster_pod(core: FakeCoreV1, env_id: str) -> dict[str, Any] | None:
    """The env's pod as the fake cluster holds it *now* (a created pod wins over a fixture pod —
    the same union ``FakeCoreV1`` serves its two views from), or None if it has no pod."""
    created = core.pods_named.get(env_id)
    if created is not None:
        return created
    return next((p for p in core.pods if pod_key(p) == env_id), None)


def _stamp(core: FakeCoreV1, env_id: str) -> str | None:
    obj = _cluster_pod(core, env_id)
    if obj is None:
        return None
    return (obj["metadata"].get("annotations") or {}).get(DEPLOYMENT_ID_ANNOTATION)


def _types(emitter: CaptureEmitter) -> list[EventType]:
    return [event.type for event in emitter.events]


def _capped_config(limit: int) -> ControllerConfig:
    """The sample config with the node's environment cap **set** — in both directions.

    Lowered (CT-20), it is the deploy that lowers ``maxEnvironments`` firing the roll, which is
    exactly when a mid-roll ``start()`` is refused. Raised (:data:`ROOMY`), it just gets the cap out
    of the way of a fixture with more running envs than ``SAMPLE_CONFIG``'s two: the roll re-checks
    admission on every ``start()``, and the envs it has not rolled *yet* are still running and still
    count — so a fixture at or over the sample cap would refuse a start for reasons that have
    nothing to do with the case under test."""
    return ControllerConfig.model_validate(
        {**SAMPLE_CONFIG, "nodes": {"srvk8s4": {"maxEnvironments": limit}}}
    )


ROOMY = _capped_config(10)


class ProbeCore(FakeCoreV1):
    """Snapshots the env's ``metadata.json`` **at the instant the pod delete is issued** — the only
    way to prove the roll is a *commanded* departure (CT-08): the op must already be ``stop`` and
    the pod-alive marker must already be clear when the pod goes (D154 / 082's ``INVARIANT.md``).
    The pod name IS the env-id (``naming.pod_name``)."""

    def __init__(self, meta: MetadataStore, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._meta = meta
        self.record_at_delete: dict[str, Any] = {}

    def delete_namespaced_pod(self, name: str, _ns: str, **kwargs: Any) -> Any:
        self.record_at_delete[name] = self._meta.read(name)
        return super().delete_namespaced_pod(name, _ns, **kwargs)


class WedgedCore(FakeCoreV1):
    """A cluster whose pod delete **fails** for named envs — the graceful delete for every env in
    ``wedged``, and the zero-grace (force) delete for every env in ``force_wedged``. Everything else
    deletes normally, so a wedged env sits beside a rollable one and the pass's per-env containment
    is observable (CT-19)."""

    def __init__(
        self,
        *,
        wedged: set[str],
        force_wedged: set[str] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._wedged = wedged
        self._force_wedged = force_wedged or set()

    def delete_namespaced_pod(self, name: str, _ns: str, **kwargs: Any) -> Any:
        forced = kwargs.get("grace_period_seconds") == 0
        blocked = self._force_wedged if forced else self._wedged
        if name in blocked:
            # A non-404 ApiException — the tolerant delete re-raises it (a 404 would be success).
            raise _api_exception(500)
        return super().delete_namespaced_pod(name, _ns, **kwargs)


class RecordingNotifications:
    """Stands in for the SSE subscription manager in the lifespan, recording how far the roll had
    got by the time the subscribers dialled (the ordering, CT-13). The real manager stays wired into
    the watch hook — only the lifespan's ``start()`` is observed here."""

    def __init__(self, core: FakeCoreV1) -> None:
        self._core = core
        self.pod_deletes_at_start: int | None = None

    async def start(self) -> None:
        self.pod_deletes_at_start = len(_pod_deletes(self._core))

    async def stop(self) -> None:
        return

    def on_env_changed(self, env_id: str) -> None:
        return


# --- the mass roll, through the wired lifespan (CT-07/CT-08/CT-12) --------------------------


def test_the_lifespan_rolls_every_env_the_previous_deployment_left_behind(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-07, the whole feature: entering the lifespan deletes each stale env's pod AND recreates it,
    # and the recreated pod carries the CURRENT stamp. Both halves are asserted — a test that only
    # asserts the delete passes on a broken recreate. An env already on the current id is untouched
    # (CT-12: a second boot on the same deployment rolls nothing).
    core = ProbeCore(metadata_store)
    emitter = CaptureEmitter()
    stale = ("env-stale1", "env-stale2", "env-unstamped")
    for env_id in stale:
        write_env(metadata_store, env_id, REPO, op=EnvOp.start)
    write_env(metadata_store, "env-current", REPO, op=EnvOp.create)
    seed_pod(core, "env-stale1", deployment_id=OLD)
    seed_pod(core, "env-stale2", deployment_id=OLD)
    seed_pod(core, "env-unstamped")  # a pre-slice pod: no stamp at all → stale
    seed_pod(core, "env-current", deployment_id=SAMPLE_DEPLOYMENT_ID)
    context = make_context(ROOMY, settings, metadata_store, core_v1=core, emitter=emitter)

    # Entering the lifespan: watch.start() warms the cache → the recovery kick → the roll.
    with TestClient(create_app(context)):
        assert sorted(_pod_deletes(core)) == sorted(stale)  # the current env is NOT touched
        for env_id in stale:
            # …and the pod is BACK, composed by this deployment.
            assert _stamp(core, env_id) == SAMPLE_DEPLOYMENT_ID
            meta = metadata_store.read(env_id)
            assert meta.op is EnvOp.start
            assert meta.last_error is None  # a rolled env is never left in error
            # CT-08: at the instant the pod delete was issued the env was ALREADY under op=stop with
            # the pod-alive marker cleared — a COMMANDED departure, invisible to the detector.
            snapshot = core.record_at_delete[env_id]
            assert snapshot.op is EnvOp.stop
            assert snapshot.pod_alive_at is None
    # No uncommanded-departure error anywhere, and no new event type: the roll rides the ordinary
    # stop/start lifecycle events (CT-15).
    assert EventType.error not in _types(emitter)
    assert EventType.agent_notification not in _types(emitter)


def test_a_rolled_pod_reads_as_commanded_never_as_an_eviction(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-08, end to end and against the real detector. The marker is stamped the REAL way (the
    # pod-alive observer, against a pod the fake cluster really has), so the roll's stop() is what
    # clears it. The DEFERRED executor holds the bring-up back, which is the production shape: the
    # window in which the env has no pod is exactly the window 082 forbids leaving marked.
    core = ProbeCore(metadata_store)
    emitter = CaptureEmitter()
    executor = DeferredExecutor()
    context = make_context(
        config, settings, metadata_store, core_v1=core, emitter=emitter, executor=executor
    )
    write_env(metadata_store, "env-rolled", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-rolled", deployment_id=OLD)
    context.pod_alive.observe("env-rolled")
    assert metadata_store.read("env-rolled").pod_alive_at is not None

    context.upgrade_roll.roll()

    snapshot = core.record_at_delete["env-rolled"]
    assert snapshot.op is EnvOp.stop  # the op was recorded BEFORE the pod was deleted…
    assert snapshot.pod_alive_at is None  # …and that set_op is what cleared the marker (082)

    # The watch now delivers the DELETED for the old pod. The detector must stay QUIET.
    context.cache.set_pod("env-rolled", None)
    context.departure.check("env-rolled")

    assert metadata_store.read("env-rolled").last_error is None
    assert EventType.error not in _types(emitter)
    executor.run_pending()  # the queued bring-up lands: a new pod, composed by THIS deployment
    assert _stamp(core, "env-rolled") == SAMPLE_DEPLOYMENT_ID


# --- the predicate, case by case (CT-09/CT-10/CT-11/CT-12) ----------------------------------


def test_the_predicate_rolls_exactly_the_stale_running_envs(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-09/CT-11/CT-12 — the four gates, one case each. Only the unstamped running env is rolled;
    # everything else is left EXACTLY as it was (and, notably, an env converging down is never
    # re-driven).
    core = FakeCoreV1()
    context = make_context(ROOMY, settings, metadata_store, core_v1=core)
    cache = context.cache

    # gate 2 — stopped: no pod, op=stop. Stays stopped; it picks the new version up on next start.
    write_env(metadata_store, "env-stopped", REPO, op=EnvOp.stop)
    # gate 2 — converging DOWN with a live (stale) pod: stopping, and being deleted. NEVER
    # re-driven — a roll that "restarted" them would fight the very teardown they are under.
    write_env(metadata_store, "env-stopping", REPO, op=EnvOp.stop)
    _seed_running(core, cache, "env-stopping", deployment_id=OLD)
    write_env(metadata_store, "env-deleting", REPO, op=EnvOp.delete)
    _seed_running(core, cache, "env-deleting", deployment_id=OLD)
    # gate 1 — a bring-up with no pod (its bring-up died with the previous controller): recovery's,
    # not ours. Nothing stale to roll, and this pass records nothing on it.
    write_env(metadata_store, "env-podless", REPO, op=EnvOp.start)
    # gate 1 — a terminating pod (already going) and a failed corpse (runs no worker).
    write_env(metadata_store, "env-terminating", REPO, op=EnvOp.start)
    _seed_running(core, cache, "env-terminating", deployment_id=OLD, deleting=True)
    write_env(metadata_store, "env-corpse", REPO, op=EnvOp.start)
    _seed_running(core, cache, "env-corpse", deployment_id=OLD, phase="Failed", ready=False)
    # gate 4 — already composed by this deployment.
    write_env(metadata_store, "env-current", REPO, op=EnvOp.start)
    _seed_running(core, cache, "env-current", deployment_id=SAMPLE_DEPLOYMENT_ID)
    # the one that IS rolled: a live pod with no stamp at all (a pre-slice pod reads as stale).
    write_env(metadata_store, "env-unstamped", REPO, op=EnvOp.start)
    _seed_running(core, cache, "env-unstamped")
    before = {
        env_id: metadata_store.read(env_id)
        for env_id in (
            "env-stopped",
            "env-stopping",
            "env-deleting",
            "env-podless",
            "env-terminating",
            "env-corpse",
            "env-current",
        )
    }

    context.upgrade_roll.roll()

    # Exactly one env rolled — the pod deletes are counted on the fake.
    assert _pod_deletes(core) == ["env-unstamped"]
    assert _stamp(core, "env-unstamped") == SAMPLE_DEPLOYMENT_ID
    for env_id, meta in before.items():
        after = metadata_store.read(env_id)
        assert after.op is meta.op  # not re-driven, not converged down, not touched at all
        assert after.op_set_at == meta.op_set_at  # …and its op was not even re-recorded
        assert after.last_error is None  # this pass records nothing on the envs it skips


def test_an_error_env_with_a_live_stale_pod_is_rolled(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-10: status `error` but the pod is ALIVE ⇒ a live, STALE worker — the exact skew this slice
    # closes, and nothing else would ever replace that pod (a /start against a live same-named pod
    # leaves it in place). It IS rolled, and the roll's start() clears the recorded error.
    core = FakeCoreV1()
    context = make_context(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, "env-error", REPO, op=EnvOp.start)
    metadata_store.set_error(
        "env-error",
        ErrorInfo(
            type=str(ProblemType.internal),
            title="something failed earlier",
            detail="an older failure, still recorded",
            time=datetime.now(UTC),
        ),
    )
    _seed_running(core, context.cache, "env-error", deployment_id=OLD)
    assert context.store.get("env-error").status is EnvStatus.error

    context.upgrade_roll.roll()

    assert _pod_deletes(core) == ["env-error"]
    assert _stamp(core, "env-error") == SAMPLE_DEPLOYMENT_ID
    assert metadata_store.read("env-error").last_error is None  # start() cleared it
    assert context.store.get("env-error").status is not EnvStatus.error  # converged out of error


def test_an_env_with_a_job_in_flight_is_not_rolled(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Gate 3 (CT-09): the recovery kick that runs just before the pass can submit a teardown
    # (delete-resume), and the roll must never start fighting a live job. Holding the env's job slot
    # is exactly what job_in_flight reports.
    core = FakeCoreV1()
    context = make_context(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, "env-busy", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-busy", deployment_id=OLD)

    with context.env_service.gate.job("env-busy", JobKind.teardown):
        context.upgrade_roll.roll()

    assert _pod_deletes(core) == []
    assert metadata_store.read("env-busy").op is EnvOp.start
    assert metadata_store.read("env-busy").last_error is None


# --- the failure posture (CT-19/CT-20/CT-21) ------------------------------------------------


def test_a_failed_graceful_delete_escalates_to_the_force_kill_path(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-19, first half: the graceful delete fails. Rather than wedging the env in `stopping` with
    # the stale worker still alive (a state recovery deliberately never re-drives), the roll
    # escalates to the zero-grace Kill — and then completes normally.
    core = WedgedCore(wedged={"env-wedged"})
    context = make_context(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, "env-wedged", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-wedged", deployment_id=OLD)

    context.upgrade_roll.roll()

    # The force path, at the seam: a zero-grace deletion option (what `kill` passes and `stop` does
    # not) — the fake records the kwargs of every pod delete.
    assert core.pod_delete_kwargs["env-wedged"]["grace_period_seconds"] == 0
    assert _stamp(core, "env-wedged") == SAMPLE_DEPLOYMENT_ID  # the roll then completed
    meta = metadata_store.read("env-wedged")
    assert meta.op is EnvOp.start
    assert meta.last_error is None
    status = context.store.get("env-wedged").status
    assert status not in {EnvStatus.error, EnvStatus.stopped, EnvStatus.stopping}


def test_an_undeletable_pod_ends_in_error_and_the_pass_moves_on(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-19, second half: BOTH the graceful delete and the force-Kill escalation fail, so the pod
    # may still be alive and stale. The env must end LOUD — `error`, never wedged in `stopping` —
    # and the message must point at the one action that recovers it (Kill + Start; a bare Retry
    # cannot replace a live same-named pod). And the pass carries on to the next env (CT-14).
    core = WedgedCore(wedged={"env-wedged"}, force_wedged={"env-wedged"})
    emitter = CaptureEmitter()
    context = make_context(config, settings, metadata_store, core_v1=core, emitter=emitter)
    for env_id in ("env-ok", "env-wedged"):
        write_env(metadata_store, env_id, REPO, op=EnvOp.start)
        _seed_running(core, context.cache, env_id, deployment_id=OLD)

    context.upgrade_roll.roll()

    env = context.store.get("env-wedged")
    assert env.status is EnvStatus.error  # NOT `stopping` — the whole point of the posture
    meta = metadata_store.read("env-wedged")
    assert meta.op is EnvOp.start  # the bring-up op — the truth-table trap (an error under op=stop
    assert meta.last_error is not None  # would be invisible and the env would read `stopped`)
    detail = meta.last_error.detail
    assert "KubeCoder was deployed" in detail  # names the upgrade roll…
    assert "Kill" in detail and "Start" in detail  # …and the escape hatch
    assert env.status_reason == detail  # it is what the operator's error card says
    assert _types(emitter).count(EventType.error) == 1  # exactly one loud notification
    # …and the pass moved on: the next env rolled normally.
    assert _stamp(core, "env-ok") == SAMPLE_DEPLOYMENT_ID
    assert metadata_store.read("env-ok").last_error is None


def test_a_refused_start_ends_in_error_never_a_silent_stopped(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-20: the deploy that lowers maxEnvironments is exactly the deploy that fires the roll. The
    # pod is already gone when admission refuses the start, so the env would otherwise derive a
    # silent `stopped` — indistinguishable from an operator /stop, with no notification at all.
    # `running − limit` envs land in `error`, chosen by iteration order; the rest still roll.
    capped = _capped_config(1)  # one slot, two running envs
    core = FakeCoreV1()
    emitter = CaptureEmitter()
    context = make_context(capped, settings, metadata_store, core_v1=core, emitter=emitter)
    for env_id in ("env-a", "env-b"):
        write_env(metadata_store, env_id, REPO, op=EnvOp.start)
        _seed_running(core, context.cache, env_id, deployment_id=OLD)

    context.upgrade_roll.roll()

    refused = context.store.get("env-a")  # iteration order is sorted → env-a's start is refused
    assert refused.status is EnvStatus.error
    assert refused.status is not EnvStatus.stopped  # the truth-table trap, asserted explicitly
    meta = metadata_store.read("env-a")
    assert meta.op is EnvOp.start  # under a BRING-UP op, or the recorded error is invisible
    assert "limit" in meta.last_error.detail  # the admission cause rides the message
    assert "KubeCoder was deployed" in meta.last_error.detail
    assert _types(emitter).count(EventType.error) == 1
    assert _cluster_pod(core, "env-a") is None  # down…
    # …and the remaining env still rolled (its slot was freed by env-a's failure).
    assert _stamp(core, "env-b") == SAMPLE_DEPLOYMENT_ID
    assert metadata_store.read("env-b").last_error is None


def test_no_env_is_left_running_a_stale_pod(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-21, the invariant the pass must leave behind, over a mixed fixture (rollable +
    # un-deletable + admission-refused): every env is EITHER re-podded under the current id OR in
    # `error`. There is no third outcome — never a stale pod under a quiet status.
    capped = _capped_config(2)
    core = WedgedCore(wedged={"env-wedge"}, force_wedged={"env-wedge"})
    context = make_context(capped, settings, metadata_store, core_v1=core)
    envs = ("env-good", "env-third", "env-wedge")
    for env_id in envs:
        write_env(metadata_store, env_id, REPO, op=EnvOp.start)
        _seed_running(core, context.cache, env_id, deployment_id=OLD)

    context.upgrade_roll.roll()

    for env_id in envs:
        env = context.store.get(env_id)
        if _stamp(core, env_id) == SAMPLE_DEPLOYMENT_ID:
            continue  # driven onto a new pod under this deployment's id
        # Otherwise its pod is stale or gone — so it MUST be loud, and it must not read as a
        # perfectly ordinary running / stopping / stopped env.
        assert env.status is EnvStatus.error, env_id
        assert metadata_store.read(env_id).last_error is not None, env_id
    # …and the fixture really did exercise all three shapes.
    assert _stamp(core, "env-third") == SAMPLE_DEPLOYMENT_ID  # rolled
    assert _stamp(core, "env-wedge") == OLD  # un-deletable: still alive, still stale — and errored
    assert _cluster_pod(core, "env-good") is None  # admission-refused: down — and errored


# --- lifespan ordering (CT-13) ---------------------------------------------------------------


def test_the_roll_runs_after_the_warm_and_the_recovery_kick_and_before_the_subscribers(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-13. Three guards in one lifespan:
    #   - the pass runs AFTER watch.start() warmed the cache — hoist it above and every env reads
    #     pod-less, so the stale env below would NOT be rolled (a missed roll, the exact hole the
    #     slice closes). The delete + recreate assertion fails on a swapped order.
    #   - the recovery kick's own ordering guard still holds: a healthy running env past grace is
    #     not mass-errored, and the roll does not error it either.
    #   - the notification subscribers dial AFTER the roll, so the subscriber set converges once, on
    #     the pods that will still be there.
    past_grace = datetime.now(UTC) - timedelta(seconds=GRACE + 10)
    core = FakeCoreV1()
    write_env(metadata_store, "env-stale", REPO, op=EnvOp.start, op_set_at=past_grace)
    write_env(metadata_store, "env-healthy", REPO, op=EnvOp.start, op_set_at=past_grace)
    seed_pod(core, "env-stale", deployment_id=OLD)
    seed_pod(core, "env-healthy", deployment_id=SAMPLE_DEPLOYMENT_ID)
    context = make_context(config, settings, metadata_store, core_v1=core)
    notifications = RecordingNotifications(core)
    context.notifications = notifications  # observe the lifespan's dial, not the watch hook's

    with TestClient(create_app(context)):
        assert _pod_deletes(core) == ["env-stale"]  # the warm cache is what makes the roll see it
        assert _stamp(core, "env-stale") == SAMPLE_DEPLOYMENT_ID
        # the recovery kick left the healthy running env alone (it ran after the warm too)…
        assert metadata_store.read("env-healthy").last_error is None
        assert context.store.get("env-healthy").status is not EnvStatus.error
        # …and the subscribers dialled only once the roll had already taken the stale pod down.
        assert notifications.pod_deletes_at_start == 1


# --- the missing-id fallback (CT-03) ---------------------------------------------------------


def test_the_per_process_fallback_id_degrades_to_rolling_everything(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-03: with no KUBECODER_DEPLOYMENT_ID the controller falls back to a fresh per-process id, so
    # EVERY running env is rolled on EVERY start — including one whose pod carries the PREVIOUS
    # process's fallback id, and one composed by a real deployment. Wasteful, never stale.
    this_process = replace(settings, deployment_id="process-22222222-2222-2222-2222-222222222222")
    core = FakeCoreV1()
    context = make_context(config, this_process, metadata_store, core_v1=core)
    write_env(metadata_store, "env-prev", REPO, op=EnvOp.start)
    _seed_running(
        core,
        context.cache,
        "env-prev",
        deployment_id="process-11111111-1111-1111-1111-111111111111",
    )
    write_env(metadata_store, "env-deployed", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-deployed", deployment_id=SAMPLE_DEPLOYMENT_ID)

    context.upgrade_roll.roll()

    assert sorted(_pod_deletes(core)) == ["env-deployed", "env-prev"]
    for env_id in ("env-prev", "env-deployed"):
        assert _stamp(core, env_id) == this_process.deployment_id


# --- logging: the whole visibility surface (CT-14/CT-15) --------------------------------------


def test_the_roll_logs_every_env_it_rolls_and_always_a_summary(
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: Any,
) -> None:
    # CT-14: one line per rolled env naming the OLD id (or "unstamped") and the new one, and one
    # summary line naming the controller's deployment id and the counts.
    core = FakeCoreV1()
    context = make_context(ROOMY, settings, metadata_store, core_v1=core)
    write_env(metadata_store, "env-stale", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-stale", deployment_id=OLD)
    write_env(metadata_store, "env-unstamped", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-unstamped")
    write_env(metadata_store, "env-current", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-current", deployment_id=SAMPLE_DEPLOYMENT_ID)

    with caplog.at_level(logging.INFO, logger="kubecoder_controller.upgrade_roll"):
        context.upgrade_roll.roll()

    text = caplog.text
    assert f"env env-stale: rolling for a new deployment — its pod was composed by {OLD}" in text
    assert SAMPLE_DEPLOYMENT_ID in text  # the new id is named on the per-env line
    assert "env env-unstamped: rolling for a new deployment — its pod was composed by " in text
    assert "composed by unstamped" in text  # never an empty old id
    summary = [r for r in caplog.records if r.message.startswith("upgrade roll (deployment")]
    assert len(summary) == 1
    assert "3 environment(s) considered, 2 rolled, 0 failed, 1 skipped" in summary[0].getMessage()
    assert "1 already current" in summary[0].getMessage()


def test_a_pass_that_rolls_nothing_still_leaves_a_summary_line(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: Any,
) -> None:
    # CT-14: "the pass rolled nothing" must be distinguishable from "the pass never ran" — a missed
    # roll is precisely the correctness hole this slice closes. Also CT-12: a second boot on the
    # same deployment id rolls nothing, and takes no k8s action at all.
    core = FakeCoreV1()
    context = make_context(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, "env-current", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-current", deployment_id=SAMPLE_DEPLOYMENT_ID)
    before = metadata_store.read("env-current")

    with caplog.at_level(logging.INFO, logger="kubecoder_controller.upgrade_roll"):
        context.upgrade_roll.roll()

    assert _pod_deletes(core) == []
    assert metadata_store.read("env-current").op_set_at == before.op_set_at  # nothing re-recorded
    summary = [r for r in caplog.records if r.message.startswith("upgrade roll (deployment")]
    assert len(summary) == 1
    assert "0 rolled, 0 failed, 1 skipped" in summary[0].getMessage()


def test_a_failed_roll_logs_the_failure(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: Any,
) -> None:
    # CT-14: one line per failed env — what failed (the delete → the force-Kill escalation → still
    # failed) and that an error was recorded. The operator reads the log beside the error card.
    core = WedgedCore(wedged={"env-wedged"}, force_wedged={"env-wedged"})
    context = make_context(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, "env-wedged", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-wedged", deployment_id=OLD)

    with caplog.at_level(logging.INFO, logger="kubecoder_controller.upgrade_roll"):
        context.upgrade_roll.roll()

    text = caplog.text
    assert "graceful pod delete failed" in text
    assert "escalating to the force-Kill path" in text
    assert "force-Kill escalation also failed" in text
    assert "recording the error" in text
    summary = [r for r in caplog.records if r.message.startswith("upgrade roll (deployment")]
    assert "0 rolled, 1 failed" in summary[0].getMessage()
