"""The boot upgrade roll (slice 083, D156; CT-07…CT-21) — a new KubeCoder version restarts every
running env, so no env pod ever runs a stale worker against a newer controller.

All fake-only: env folders via ``write_env``, pods seeded into ``FakeCoreV1`` **with a deployment
stamp** (``seed_pod(deployment_id=…)``) and mirrored into the ``LiveCache`` through the real
``live_pod_from_obj`` extraction, so the pass reads exactly what the watch would have warmed. The
mass roll and the ordering guard run through the **wired lifespan** (``TestClient(create_app(…))``),
where the pass is a background task behind the socket bind and the lifespan **exit** is what joins
it; the predicate and the two failure paths drive ``context.upgrade_roll.roll()`` directly.

CACHE CAVEAT: no watch events fire in these tests, so the ``LiveCache`` keeps the **pre-roll**
snapshot of a rolled env's pod. Status assertions are therefore made where they are unambiguous (a
recorded error wins over the pod, so an ``error`` verdict is exact); "the roll completed" is
asserted on the **cluster** (the recreated pod and its stamp) rather than on a cache-derived
``running``. That the cache still holds a torn-down env's pod through the pass is **production's
behaviour too**, not a fake's artifact: a graceful delete leaves the pod Terminating for its whole
grace period and the ``DELETED`` lands seconds later, while a pass takes milliseconds — so under
slice 144's admission union a torn-down env goes on holding its slot for the rest of the pass. A
test that needs the ``DELETED`` delivered does it **after** ``roll()``
(``cache.set_pod(env, None)``); one whose subject is that lingering pod opts into
:func:`_watch_delivers_terminating`."""

from __future__ import annotations

import base64
import json
import logging
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from kubecoder_contracts import (
    CreateEnvironmentTimerRequest,
    EnvIssue,
    EnvStatus,
    IssueSeverity,
    ProblemType,
)
from kubecoder_controller.app import create_app
from kubecoder_controller.config import ControllerConfig, FleetAdapter, Settings
from kubecoder_controller.constants import (
    DEPLOYMENT_ID_ANNOTATION,
    OVERFLOW_LEASE_ANNOTATION,
    SECRET_CHECKSUMS_ANNOTATION,
)
from kubecoder_controller.env_gate import JobKind
from kubecoder_controller.errors import (
    CAUSE_CAP,
    CAUSE_UNKNOWN,
    ProblemException,
    cause_text,
)
from kubecoder_controller.live import live_pod_from_obj
from kubecoder_controller.metadata import EnvOp, MetadataStore
from kubecoder_controller.stuck_env import GRACE
from kubecoder_controller.testing import pod_key
from kubecoder_controller.upgrade_roll import (
    NEW_VERSION,
    _undeletable_pod_error,
    _unrecorded_state,
)

from .conftest import (
    CATALOG_SECRET_NAME,
    SAMBA_CONFIG_BLOCK,
    SAMPLE_CATALOG_KEYS,
    SAMPLE_CONFIG,
    SAMPLE_DEPLOYMENT_ID,
    SECRET_SERVICE_BLOCK,
    DeferredExecutor,
    FakeCoreV1,
    InlineExecutor,
    RecordingFleetHub,
    _api_exception,
    make_context,
    parked_watch,
    read_back_pod,
    seed_pod,
    write_corrupt_env,
    write_env,
)

REPO = "pvginkel/DesignAssistant"
# The previous deployment's id — shaped like the real one (the chart's UTC helm-render stamp), since
# the id is opaque and compared verbatim.
OLD = "2026-07-01 08:00:00Z"
# Every cross-thread wait in the lifespan tests below is bounded by this. The suite configures no
# pytest timeout, so an unbounded wait would HANG the run on the very regression those tests exist
# to catch (a re-awaited roll never reaches the release) instead of failing it.
WAIT = 10.0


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


def _watch_delivers_terminating(core: FakeCoreV1, cache: Any) -> None:
    """Mirror the fake cluster's pod deletes into the ``LiveCache`` the way the watch really does:
    a deleted pod is not gone, it is **Terminating** (``deletionTimestamp`` set → ``deleting``,
    ``PodLiveness.terminating``) until its grace expires. The pod name IS the env-id
    (``naming.pod_name``); only a delete that landed is mirrored — a wedged one raises out of the
    wrapped call first."""
    delete = core.delete_namespaced_pod

    def deleting(name: str, namespace: str, **kwargs: Any) -> Any:
        result = delete(name, namespace, **kwargs)
        cached = cache.get_pod(name)
        if cached is not None:
            cache.set_pod(name, replace(cached, deleting=True))
        return result

    core.delete_namespaced_pod = deleting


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


AUDIT_ID = "1f0c9d24-an-audit-id-the-operator-must-never-be-shown"


def _dumping_api_exception() -> Exception:
    """A **real**, fully populated ``ApiException`` — status, reason, HTTP headers and a response
    body, the shape the k8s client raises off a live 500 and the one whose ``__str__`` is a
    transport dump. The shipped ``_api_exception`` sets no ``headers``, which is exactly why
    nothing caught the dump landing in the operator's error card (CT-24)."""
    from kubernetes.client.rest import ApiException

    exc = ApiException(status=500, reason="Internal Server Error")
    exc.headers = {
        "Audit-Id": AUDIT_ID,
        "Content-Type": "application/json",
        "X-Kubernetes-Pf-Flowschema-Uid": "0f0d5f6e-4a2c-4bd0-9a3e-6c0f9a1b2c3d",
    }
    exc.body = json.dumps(
        {
            "kind": "Status",
            "apiVersion": "v1",
            "status": "Failure",
            "message": "etcd is unavailable: " + "context deadline exceeded, " * 12,
            "code": 500,
        }
    )
    return exc


class DumpingCore(FakeCoreV1):
    """A cluster whose pod deletes — graceful and force alike — fail with that real
    ``ApiException``, so the recorded message is built from what the k8s client actually raises."""

    def delete_namespaced_pod(self, name: str, _ns: str, **kwargs: Any) -> Any:
        raise _dumping_api_exception()


class RecordingExecutor(InlineExecutor):
    """An :class:`InlineExecutor` that remembers the lifespan shut it down."""

    def __init__(self) -> None:
        self.shut_down = False

    def shutdown(self, wait: bool = True) -> None:  # noqa: FBT001, FBT002 — mirror Executor
        self.shut_down = True


class BlockingRoll:
    """Stands in for :meth:`UpgradeRollService.roll` in the lifespan, holding the pass open until
    the test releases it — the seam that makes "the startup does not wait for it" and "the teardown
    does" observable. Every wait here blocks on an ``Event`` (bounded by ``WAIT``), so nothing
    sleeps or polls."""

    def __init__(self, executor: RecordingExecutor) -> None:
        # The executor the pass's start() ops submit to — one of the things the teardown closes.
        self._executor = executor
        self.entered = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.saw_executor_alive: bool | None = None

    def roll(self) -> None:
        self.entered.set()
        self.release.wait(WAIT)
        self.saw_executor_alive = not self._executor.shut_down
        self.finished.set()


# --- the mass roll, through the wired lifespan (CT-07/CT-08/CT-12) --------------------------


def test_the_lifespan_rolls_every_env_the_previous_deployment_left_behind(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-07, the whole feature: entering the lifespan deletes each stale env's pod AND recreates it,
    # and the recreated pod carries the CURRENT stamp. Both halves are asserted — a test that only
    # asserts the delete passes on a broken recreate. An env already on the current id is untouched
    # (CT-12: a second boot on the same deployment rolls nothing).
    core = ProbeCore(metadata_store)
    fleet = RecordingFleetHub(metadata_store.root)
    stale = ("env-stale1", "env-stale2", "env-unstamped")
    for env_id in stale:
        write_env(metadata_store, env_id, REPO, op=EnvOp.start)
    write_env(metadata_store, "env-current", REPO, op=EnvOp.create)
    seed_pod(core, "env-stale1", deployment_id=OLD)
    seed_pod(core, "env-stale2", deployment_id=OLD)
    seed_pod(core, "env-unstamped")  # a pre-slice pod: no stamp at all → stale
    seed_pod(core, "env-current", deployment_id=SAMPLE_DEPLOYMENT_ID)
    context = make_context(ROOMY, settings, metadata_store, core_v1=core, fleet_hub=fleet)

    # Entering the lifespan: watch.start() warms the cache → the stuck-env kick → the roll, which is
    # spawned as a BACKGROUND pass behind the socket bind. Leaving the lifespan joins that pass, so
    # the assertions below read a completed roll with no sleep and no poll.
    with parked_watch(context.watch), TestClient(create_app(context)) as client:
        assert client.get("/healthz").status_code == 200

    assert sorted(_pod_deletes(core)) == sorted(stale)  # the current env is NOT touched
    for env_id in stale:
        # …and the pod is BACK, composed by this deployment.
        assert _stamp(core, env_id) == SAMPLE_DEPLOYMENT_ID
        meta = metadata_store.read(env_id)
        assert meta.op is EnvOp.start
        assert meta.issues == []  # a rolled env is never left in error
        # CT-08: at the instant the pod delete was issued the env was ALREADY under op=stop with
        # the pod-alive marker cleared — a COMMANDED departure, invisible to the detector.
        snapshot = core.record_at_delete[env_id]
        assert snapshot.op is EnvOp.stop
        assert snapshot.pod_alive_at is None
    # No uncommanded-departure error anywhere, and nothing on the notification channel: the roll
    # rides the ordinary stop/start state frames (CT-15).
    assert fleet.errored() == set()
    assert fleet.notifications == []


def test_a_rolled_pod_reads_as_commanded_never_as_an_eviction(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-08, end to end and against the real detector. The marker is stamped the REAL way (the
    # pod-alive observer, against a pod the fake cluster really has), so the roll's stop() is what
    # clears it. The DEFERRED executor holds the bring-up back, which is the production shape: the
    # window in which the env has no pod is exactly the window 082 forbids leaving marked.
    core = ProbeCore(metadata_store)
    fleet = RecordingFleetHub(metadata_store.root)
    executor = DeferredExecutor()
    context = make_context(
        config, settings, metadata_store, core_v1=core, fleet_hub=fleet, executor=executor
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

    assert metadata_store.read("env-rolled").issues == []
    assert fleet.errored() == set()
    executor.run_pending()  # the queued bring-up lands: a new pod, composed by THIS deployment
    assert _stamp(core, "env-rolled") == SAMPLE_DEPLOYMENT_ID


# --- a leased env is stopped, never rolled (slice 240, ruling D1) ---------------------------


def test_the_lifespan_stops_every_leased_env_before_the_roll_and_records_nothing(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # V10: at controller start every env whose pod carries the overflow lease — stale or current,
    # alive or a dead corpse — is stopped, and stays down; the roll, spawned after, finds it
    # already converging down. A terminating leased pod is already going and is not deleted again.
    # The unleased stale env beside them is rolled as ever.
    core = FakeCoreV1()
    fleet = RecordingFleetHub(metadata_store.root)
    context = make_context(ROOMY, settings, metadata_store, core_v1=core, fleet_hub=fleet)
    lease = context.timers.create(
        REPO, CreateEnvironmentTimerRequest(title="Nightly", prompt="Triage.", cron="0 3 * * *")
    ).timer_id
    leased = ("env-leased-stale", "env-leased-current", "env-leased-corpse")
    for env_id in (*leased, "env-leased-terminating", "env-stale"):
        write_env(metadata_store, env_id, REPO, op=EnvOp.start)
    seed_pod(core, "env-leased-stale", deployment_id=OLD, overflow_lease=lease)
    seed_pod(core, "env-leased-current", deployment_id=SAMPLE_DEPLOYMENT_ID, overflow_lease=lease)
    seed_pod(
        core,
        "env-leased-corpse",
        deployment_id=SAMPLE_DEPLOYMENT_ID,
        overflow_lease=lease,
        phase="Failed",
        ready=False,
    )
    seed_pod(core, "env-leased-terminating", deployment_id=OLD, overflow_lease=lease, deleting=True)
    seed_pod(core, "env-stale", deployment_id=OLD)
    roll = context.upgrade_roll.roll
    ops_at_roll: dict[str, EnvOp] = {}

    def _probe_roll() -> None:
        ops_at_roll.update({env_id: metadata_store.read(env_id).op for env_id in leased})
        roll()

    context.upgrade_roll.roll = _probe_roll  # type: ignore[method-assign]

    with parked_watch(context.watch), TestClient(create_app(context)):
        pass  # the exit joins the roll

    assert ops_at_roll == dict.fromkeys(leased, EnvOp.stop)  # stopped BEFORE the roll walked
    assert sorted(_pod_deletes(core)) == sorted((*leased, "env-stale"))
    for env_id in leased:
        assert _cluster_pod(core, env_id) is None  # …and never brought back
        assert metadata_store.read(env_id).op is EnvOp.stop
    assert _stamp(core, "env-stale") == SAMPLE_DEPLOYMENT_ID
    # Ruling B1: the startup stop writes no forced-stop record, so the bot has nothing to announce.
    assert context.timers.get(lease).last_forced_stop is None
    assert fleet.notifications == []


def test_the_startup_lease_stop_leaves_a_deleting_env_and_survives_a_failed_stop(
    settings: Settings, metadata_store: MetadataStore, caplog: Any
) -> None:
    # An env under op=delete belongs to its teardown, and one env's failed stop never aborts the
    # pass: the next leased env is still stopped.
    core = WedgedCore(wedged={"env-a-wedged"})
    context = make_context(ROOMY, settings, metadata_store, core_v1=core)
    write_env(metadata_store, "env-a-wedged", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-a-wedged", overflow_lease="t-nightly")
    write_env(metadata_store, "env-b-leased", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-b-leased", overflow_lease="t-nightly")
    write_env(metadata_store, "env-c-deleting", REPO, op=EnvOp.delete)
    _seed_running(core, context.cache, "env-c-deleting", overflow_lease="t-nightly")

    with caplog.at_level(logging.ERROR, logger="kubecoder_controller.upgrade_roll"):
        context.upgrade_roll.stop_leased()

    assert _pod_deletes(core) == ["env-b-leased"]
    assert metadata_store.read("env-c-deleting").op is EnvOp.delete
    assert "env-a-wedged: the startup stop of its overflow-leased pod failed" in caplog.text


def test_the_startup_lease_stop_leaves_an_env_whose_record_the_repair_reseeded(
    settings: Settings, metadata_store: MetadataStore, caplog: Any
) -> None:
    # Gate 5's invariant holds on the startup pass too: a stop would clear the poison-record
    # repair's quarantine marker and error, so the fault would go invisible.
    core = FakeCoreV1()
    context = make_context(ROOMY, settings, metadata_store, core_v1=core)
    write_env(metadata_store, "env-poison", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-poison", overflow_lease="t-nightly")
    write_corrupt_env(metadata_store, "env-poison")

    with caplog.at_level(logging.WARNING, logger="kubecoder_controller.upgrade_roll"):
        context.upgrade_roll.stop_leased()

    assert _pod_deletes(core) == []
    after = metadata_store.read("env-poison")
    assert after.quarantined_at is not None
    assert after.has_error
    assert "env env-poison: NOT stopped" in caplog.text


def test_the_roll_stops_a_stale_leased_pod_instead_of_restarting_it(
    settings: Settings, metadata_store: MetadataStore, caplog: Any
) -> None:
    # V11: a leased pod the startup stop did not clear is torn down by the roll and left down —
    # never stop → start.
    core = FakeCoreV1()
    context = make_context(ROOMY, settings, metadata_store, core_v1=core)
    write_env(metadata_store, "env-leased", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-leased", deployment_id=OLD, overflow_lease="t-nightly")

    with caplog.at_level(logging.INFO, logger="kubecoder_controller.upgrade_roll"):
        context.upgrade_roll.roll()

    assert _pod_deletes(core) == ["env-leased"]
    assert _cluster_pod(core, "env-leased") is None
    meta = metadata_store.read("env-leased")
    assert meta.op is EnvOp.stop
    assert meta.issues == []
    assert "0 rolled" in caplog.text
    assert "1 stopped instead (their pod carried a timer overflow lease)" in caplog.text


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
    # gate 1 — a bring-up with no pod (its bring-up died with the previous controller): the
    # stuck-env pass's, not ours. Nothing stale to roll, and this pass records nothing on it.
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
        assert after.issues == []  # this pass records nothing on the envs it skips


def test_an_error_env_with_a_live_stale_pod_is_rolled(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-10: status `error` but the pod is ALIVE ⇒ a live, STALE worker — the exact skew this slice
    # closes, and nothing else would ever replace that pod (a /start against a live same-named pod
    # leaves it in place). It IS rolled, and the roll's start() clears the recorded error.
    core = FakeCoreV1()
    context = make_context(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, "env-error", REPO, op=EnvOp.start)
    metadata_store.append_issue(
        "env-error",
        EnvIssue(
            severity=IssueSeverity.error,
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
    assert metadata_store.read("env-error").issues == []  # start() cleared it
    assert context.store.get("env-error").status is not EnvStatus.error  # converged out of error


def test_an_env_whose_record_the_repair_reseeded_is_not_rolled(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Gate 5 (slice 063): a poison metadata.json is repaired at the READ into an env in `error`
    # whose pod is still alive — precisely the shape gate 2 rolls on purpose, and the boot that
    # meets the corruption (the baseline walks `list`) is the boot this pass runs on. Rolling it
    # would delete the operator's running pod and re-drive the env off a record nobody read (`repo`
    # may be `unknown/unknown`), while start()'s issue clear erased the quarantine error on the way
    # — the fault going invisible again inside the same boot that found it. It is skipped, loudly.
    core = FakeCoreV1()
    context = make_context(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, "env-poison", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-poison", deployment_id=OLD)
    write_corrupt_env(metadata_store, "env-poison")  # the record goes poison under the live pod

    with caplog.at_level(logging.WARNING):
        context.upgrade_roll.roll()

    assert _pod_deletes(core) == []
    after = metadata_store.read("env-poison")
    assert after.quarantined_at is not None  # left exactly as the repair left it
    assert after.has_error  # the quarantine error was NOT cleared
    assert context.store.get("env-poison").status is EnvStatus.error
    assert "env env-poison: NOT rolled" in caplog.text
    assert "still running a worker from the previous KubeCoder deployment" in caplog.text


def test_an_env_with_a_job_in_flight_is_not_rolled(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Gate 3 (CT-09): the roll must never start fighting a live job. The pass runs behind the socket
    # bind, so a mutating surface-① op can hold an env's job slot when the walk arrives. Holding the
    # env's job slot is exactly what job_in_flight reports.
    core = FakeCoreV1()
    context = make_context(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, "env-busy", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-busy", deployment_id=OLD)

    with context.env_service.gate.job("env-busy", JobKind.teardown):
        context.upgrade_roll.roll()

    assert _pod_deletes(core) == []
    assert metadata_store.read("env-busy").op is EnvOp.start
    assert metadata_store.read("env-busy").issues == []


def test_a_stale_env_skipped_for_a_job_in_flight_is_loud_and_counted_apart(
    settings: Settings, metadata_store: MetadataStore, caplog: Any
) -> None:
    # CT-23: gate 3 declines an env with a LIVE pod, and the pass never got as far as comparing that
    # pod's stamp. If the pod is STALE the pass returns leaving the env on the previous deployment's
    # worker — the invariant's one exception — so it must be warned about per env and counted apart
    # from the benign skips; an env whose pod is already CURRENT loses nothing by being skipped and
    # stays quiet. Neither is rolled: gate 3's behaviour is unchanged by the split.
    core = FakeCoreV1()
    context = make_context(ROOMY, settings, metadata_store, core_v1=core)
    write_env(metadata_store, "env-busy-stale", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-busy-stale", deployment_id=OLD)
    write_env(metadata_store, "env-busy-current", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-busy-current", deployment_id=SAMPLE_DEPLOYMENT_ID)
    gate = context.env_service.gate

    with (
        caplog.at_level(logging.INFO, logger="kubecoder_controller.upgrade_roll"),
        gate.job("env-busy-stale", JobKind.teardown),
        gate.job("env-busy-current", JobKind.bringup),
    ):
        context.upgrade_roll.roll()

    # The gate still declines both — the roll never fights a live job, whatever the stamp says.
    assert _pod_deletes(core) == []
    for env_id in ("env-busy-stale", "env-busy-current"):
        meta = metadata_store.read(env_id)
        assert meta.op is EnvOp.start
        assert meta.issues == []  # the pass records nothing on the envs it skips

    warnings = [
        r
        for r in caplog.records
        if r.name == "kubecoder_controller.upgrade_roll" and r.levelno >= logging.WARNING
    ]
    assert len(warnings) == 1  # the benign skip is SILENT; only the stale one is loud
    loud = warnings[0].getMessage()
    assert "env-busy-stale" in loud
    assert OLD in loud and SAMPLE_DEPLOYMENT_ID in loud  # the stale stamp, and this deployment's
    assert "still running a worker from the previous KubeCoder deployment" in loud  # …the fallout

    summary = [r for r in caplog.records if r.message.startswith("upgrade roll (deployment")]
    text = summary[0].getMessage()
    assert "1 with a job in flight" in text  # the benign skip…
    assert "1 LEFT STALE" in text  # …and the stale one, never absorbed into it
    assert "0 already current" in text  # nor into the already-current count


# --- the failure posture (CT-19/CT-20/CT-21) ------------------------------------------------


def test_a_failed_graceful_delete_escalates_to_the_force_kill_path(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-19, first half: the graceful delete fails. Rather than wedging the env in `stopping` with
    # the stale worker still alive (a state the stuck-env pass never re-drives), the roll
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
    assert meta.issues == []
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
    fleet = RecordingFleetHub(metadata_store.root)
    context = make_context(config, settings, metadata_store, core_v1=core, fleet_hub=fleet)
    for env_id in ("env-ok", "env-wedged"):
        write_env(metadata_store, env_id, REPO, op=EnvOp.start)
        _seed_running(core, context.cache, env_id, deployment_id=OLD)

    context.upgrade_roll.roll()

    env = context.store.get("env-wedged")
    assert env.status is EnvStatus.error  # NOT `stopping` — the whole point of the posture
    meta = metadata_store.read("env-wedged")
    assert meta.op is EnvOp.start  # the bring-up op — the truth-table trap (an error under op=stop
    assert meta.has_error  # would be invisible and the env would read `stopped`)
    detail = meta.latest_error.detail
    assert "KubeCoder upgrade" in detail  # names the upgrade roll…
    assert "Kill" in detail and "Start" in detail  # …and the escape hatch
    assert env.status_reason == detail  # it is what the operator's error card says
    assert fleet.errored() == {"env-wedged"}  # the one env the operator hears about
    # …and the pass moved on: the next env rolled normally.
    assert _stamp(core, "env-ok") == SAMPLE_DEPLOYMENT_ID
    assert metadata_store.read("env-ok").issues == []


def test_a_refused_start_ends_in_error_never_a_silent_stopped(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-20: the deploy that lowers maxEnvironments is exactly the deploy that fires the roll. The
    # pod is already gone when admission refuses the start, so the env would otherwise derive a
    # silent `stopped` — indistinguishable from an operator /stop, with no notification at all.
    capped = _capped_config(1)  # one slot, two running envs
    core = FakeCoreV1()
    fleet = RecordingFleetHub(metadata_store.root)
    context = make_context(capped, settings, metadata_store, core_v1=core, fleet_hub=fleet)
    for env_id in ("env-a", "env-b"):
        write_env(metadata_store, env_id, REPO, op=EnvOp.start)
        _seed_running(core, context.cache, env_id, deployment_id=OLD)
    _watch_delivers_terminating(core, context.cache)

    context.upgrade_roll.roll()

    refused = context.store.get("env-a")  # iteration order is sorted → env-a's start is refused
    assert refused.status is EnvStatus.error
    assert refused.status is not EnvStatus.stopped  # the truth-table trap, asserted explicitly
    meta = metadata_store.read("env-a")
    assert meta.op is EnvOp.start  # under a BRING-UP op, or the recorded error is invisible
    assert "limit" in meta.latest_error.detail  # the admission cause rides the message
    assert "newly deployed KubeCoder version" in meta.latest_error.detail
    assert _cluster_pod(core, "env-a") is None  # down…
    # …and env-b behind it is refused too, on env-a's own Terminating pod: the pod is what holds the
    # slot (slice 144's union), and it holds it until the grace expires — long after this pass ends.
    # Every env behind the first refusal lands the same way; the test below pins that over a pass
    # long enough to show it, and each one is loud, never a silent `stopped`.
    assert context.store.get("env-b").status is EnvStatus.error
    assert "limit" in metadata_store.read("env-b").latest_error.detail
    assert _cluster_pod(core, "env-b") is None
    assert fleet.errored() == {"env-a", "env-b"}  # one per env — the operator hears both


def test_an_exempt_env_rolls_at_a_full_node_and_holds_no_slot_behind_it(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 246 (V07 / V13): the refusal above with env-a capacity-exempt. Its start is admitted
    # though env-b fills the one slot, and its Terminating pod holds none, so env-b rolls too.
    capped = _capped_config(1)
    core = FakeCoreV1()
    context = make_context(capped, settings, metadata_store, core_v1=core)
    exempt = {"cwd": "DesignAssistant", "capabilities": {"capacityExempt": True}}
    write_env(metadata_store, "env-a", REPO, op=EnvOp.start, manifest=exempt)
    write_env(metadata_store, "env-b", REPO, op=EnvOp.start)
    for env_id in ("env-a", "env-b"):
        _seed_running(core, context.cache, env_id, deployment_id=OLD)
    _watch_delivers_terminating(core, context.cache)

    context.upgrade_roll.roll()

    for env_id in ("env-a", "env-b"):
        assert _stamp(core, env_id) == SAMPLE_DEPLOYMENT_ID, env_id
        assert metadata_store.read(env_id).issues == [], env_id


def test_a_refusal_refuses_every_env_behind_it_in_the_pass(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The largest bite of slice 144/R2's accepted exposure, and the one an operator meets first: on
    # a node AT its cap, the first refusal in a boot roll refuses every env behind it. The refused
    # env's pod is deleted but Terminating for its whole grace period, so it goes on costing a slot
    # (`capacity._on_the_node`) while the pass — milliseconds per env — walks the rest. Before
    # the union rule its `error` released the slot the instant it derived, and the envs behind it
    # rolled; now the whole pass lands in `error` awaiting a manual Start. That is D140's posture
    # working as ruled rather than a regression — every one of them is loud, under a bring-up op,
    # in the roll's own words — but it is the pass-wide shape, so it is pinned rather than implied.
    capped = _capped_config(2)  # two slots, three running envs → env-a's start is the first refused
    core = FakeCoreV1()
    fleet = RecordingFleetHub(metadata_store.root)
    context = make_context(capped, settings, metadata_store, core_v1=core, fleet_hub=fleet)
    envs = ("env-a", "env-b", "env-c")
    for env_id in envs:
        write_env(metadata_store, env_id, REPO, op=EnvOp.start)
        _seed_running(core, context.cache, env_id, deployment_id=OLD)
    _watch_delivers_terminating(core, context.cache)

    context.upgrade_roll.roll()

    for env_id in envs:
        assert context.store.get(env_id).status is EnvStatus.error, env_id
        assert "limit" in metadata_store.read(env_id).latest_error.detail, env_id
        assert metadata_store.read(env_id).op is EnvOp.start, env_id  # or the error is invisible
        assert _cluster_pod(core, env_id) is None, env_id  # torn down, and not re-podded
    assert fleet.errored() == set(envs)  # every one of them reaches the operator


def test_a_corpse_the_roll_skips_can_now_refuse_the_start_of_an_env_it_rolls(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 144/R2's accepted exposure, named in the plan and pinned here: an env the roll never
    # touches can now refuse the start of one it does. `env-corpse` is `error` with a Failed pod —
    # gate 1 skips it (not running) and its status counts zero, so before the union rule the node
    # read as having a free slot and this roll went through. Its corpse is still scheduled and still
    # holding node memory, so it now costs a slot and the rolled env's start is refused. That is
    # D140's posture working as ruled, not a regression: the refusal lands on the existing
    # first-class path — `error` under a bring-up op, in the roll's own words, with the loud event —
    # never a silent `stopped`. No bypass lets the roll bank on a slot the node does not have.
    capped = _capped_config(1)  # one slot, and the corpse is sitting in it
    core = FakeCoreV1()
    fleet = RecordingFleetHub(metadata_store.root)
    context = make_context(capped, settings, metadata_store, core_v1=core, fleet_hub=fleet)
    write_env(metadata_store, "env-corpse", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-corpse", phase="Failed", ready=False, deployment_id=OLD)
    write_env(metadata_store, "env-live", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-live", deployment_id=OLD)
    assert context.store.get("env-corpse").status is EnvStatus.error
    assert not context.store.get("env-corpse").status.counts_against_admission

    context.upgrade_roll.roll()

    refused = context.store.get("env-live")
    assert refused.status is EnvStatus.error
    meta = metadata_store.read("env-live")
    assert meta.op is EnvOp.start  # the bring-up op — or the recorded error would be invisible
    assert "limit" in meta.latest_error.detail  # the admission refusal is what it names…
    assert "newly deployed KubeCoder version" in meta.latest_error.detail  # …the roll's prose
    assert fleet.errored() == {"env-live"}  # the operator hears about it, and only about it
    assert _cluster_pod(core, "env-live") is None  # down, and loud about it
    assert _cluster_pod(core, "env-corpse") is not None  # the corpse is untouched — gate 1 skipped


def test_a_start_refused_by_an_internal_fault_leaves_its_traceback_in_the_log(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # #532, the other class this arm records: an internal fault puts no words of its own on the
    # card and points at the controller's log instead. The arm SWALLOWS the exception (it returns
    # `failed`, so the pass-level backstop never sees it), which makes this log line the only place
    # that pointer can be made good.
    core = FakeCoreV1()
    context = make_context(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, "env-a", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-a", deployment_id=OLD)

    def refuse(_env_id: str) -> None:  # what a roll still running into the shutdown really hits
        raise RuntimeError("cannot schedule new futures after shutdown")

    monkeypatch.setattr(context.env_service, "start", refuse)

    with caplog.at_level(logging.WARNING, logger="kubecoder_controller.upgrade_roll"):
        context.upgrade_roll.roll()

    detail = metadata_store.read("env-a").latest_error.detail
    assert CAUSE_UNKNOWN in detail  # the card says the log holds the traceback…
    assert "cannot schedule" not in detail  # …and carries none of the exception itself
    logged = [r for r in caplog.records if r.exc_info is not None]
    assert len(logged) == 1  # …and the log really does hold it
    assert "cannot schedule new futures after shutdown" in str(logged[0].exc_info[1])


def test_no_env_is_left_running_a_stale_pod(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-21, the invariant the pass must leave behind, over a mixed fixture (rollable +
    # un-deletable): every env is EITHER re-podded under the current id OR in `error`. There is no
    # third outcome — never a stale pod under a quiet status. The refused leg of the invariant has
    # its own fixture (a refusal is pass-wide, not per-env: every rolled env sees the same count,
    # so a cap that refuses one refuses all), pinned by the two refusal tests above.
    capped = _capped_config(3)  # a node exactly AT its cap rolls cleanly — each env costs one slot
    core = WedgedCore(wedged={"env-wedge"}, force_wedged={"env-wedge"})
    context = make_context(capped, settings, metadata_store, core_v1=core)
    envs = ("env-good", "env-third", "env-wedge")
    for env_id in envs:
        write_env(metadata_store, env_id, REPO, op=EnvOp.start)
        _seed_running(core, context.cache, env_id, deployment_id=OLD)
    _watch_delivers_terminating(core, context.cache)

    context.upgrade_roll.roll()

    for env_id in envs:
        env = context.store.get(env_id)
        if _stamp(core, env_id) == SAMPLE_DEPLOYMENT_ID:
            continue  # driven onto a new pod under this deployment's id
        # Otherwise its pod is stale or gone — so it MUST be loud, and it must not read as a
        # perfectly ordinary running / stopping / stopped env.
        assert env.status is EnvStatus.error, env_id
        assert metadata_store.read(env_id).has_error, env_id
    # …and the fixture really did exercise both shapes — including the deleted-but-Terminating pods
    # the rolled envs keep in the cache, which cost their slot right through the pass and still left
    # the node room for all three.
    assert _stamp(core, "env-good") == SAMPLE_DEPLOYMENT_ID  # rolled
    assert _stamp(core, "env-third") == SAMPLE_DEPLOYMENT_ID  # rolled
    assert _stamp(core, "env-wedge") == OLD  # un-deletable: still alive, still stale — and errored


def test_a_store_write_that_fails_after_the_pod_is_gone_says_so_loudly(
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # CT-23: the failure-RECORDING itself fails. env-a's pod is already gone (the roll's stop()
    # destroyed it) when admission refuses its start, and the store write that would have flagged it
    # `error` raises a non-KeyError — so the env is left down with NOTHING recorded on it: no error,
    # no notification, a silent `stopped`. That window is irreducible (a store that cannot be
    # written can hold no posture at all); being QUIET about it is not. The env counts `failed`, the
    # pass says exactly what is wrong with it, and it still finishes the remaining envs.
    capped = _capped_config(2)  # two slots, three running envs → env-a's start is the first refused
    core = FakeCoreV1()
    context = make_context(capped, settings, metadata_store, core_v1=core)
    for env_id in ("env-a", "env-b", "env-c"):
        write_env(metadata_store, env_id, REPO, op=EnvOp.start)
        _seed_running(core, context.cache, env_id, deployment_id=OLD)
    _watch_delivers_terminating(core, context.cache)
    writable = metadata_store.append_issue

    def unwritable(env_id: str, error: EnvIssue) -> Any:
        if env_id == "env-a":
            raise OSError("the metadata store is unwritable")  # an IO error on the ZFS share
        return writable(env_id, error)

    monkeypatch.setattr(metadata_store, "append_issue", unwritable)

    with caplog.at_level(logging.INFO, logger="kubecoder_controller.upgrade_roll"):
        context.upgrade_roll.roll()

    assert _cluster_pod(core, "env-a") is None  # its pod is gone…
    assert metadata_store.read("env-a").issues == []  # …and nothing could be recorded on it
    # What that ACTUALLY leaves behind — the claim the docstring makes, asserted rather than
    # asserted-about. `set_op` landed and `append_issue` did not (the lock serialises the pair, it
    # not make it atomic), so the env sits at op=start with no error. Its pod is gone and the watch
    # has said so, and the env derives `starting` — NOT `stopped`, and not `error` — and keeps
    # counting against admission until the stuck-env pass flags it past GRACE.
    assert metadata_store.read("env-a").op is EnvOp.start
    context.cache.set_pod("env-a", None)
    assert context.store.get("env-a").status is EnvStatus.starting
    loud = [
        r
        for r in caplog.records
        if r.name == "kubecoder_controller.upgrade_roll" and r.levelno >= logging.ERROR
    ]
    assert len(loud) == 1  # ONE line, and it is the one the operator can act on
    message = loud[0].getMessage()
    assert "env-a" in message
    assert "could not be recorded" in message  # the store write did not land…
    assert "UNRECORDED" in message  # …and the env carries no error and fires no notification now
    assert "`starting`" in message  # …reading `starting`, which is what it will really read
    assert loud[0].exc_info is not None  # the store's own traceback rides along
    # The pass carried on and finished the remaining envs — refused behind env-a's Terminating pod,
    # both of them, and their failures ARE recorded, the store being writable for them. That the
    # unrecordable env heads the cascade changes nothing about the two behind it.
    for env_id in ("env-b", "env-c"):
        assert metadata_store.read(env_id).has_error, env_id
        assert context.store.get(env_id).status is EnvStatus.error, env_id
    summary = [r for r in caplog.records if r.message.startswith("upgrade roll (deployment")]
    assert "0 rolled, 3 failed" in summary[0].getMessage()


def test_an_unrecordable_failure_whose_op_write_fails_says_stopped_and_promises_no_rescue(
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The OTHER write. `_record_failure` writes op-then-error and the broad guard catches a failure
    # of EITHER — and which one failed decides what the env is left reading. When `set_op` is the
    # one that raises, NEITHER write landed: the env keeps the `op=stop` that stop() recorded before
    # it deleted the pod, so it reads `stopped` (never `starting`), and `stuck_env._is_stuck` —
    # which requires a BRING-UP op — will never look at it again. The loud line must say THAT,
    # not the `starting`-plus-rescue story that is true only of the other write.
    capped = _capped_config(1)  # one slot, two running envs → env-a's start is refused
    core = FakeCoreV1()
    context = make_context(capped, settings, metadata_store, core_v1=core)
    for env_id in ("env-a", "env-b"):
        write_env(metadata_store, env_id, REPO, op=EnvOp.start)
        _seed_running(core, context.cache, env_id, deployment_id=OLD)
    writable = metadata_store.set_op

    def unwritable(env_id: str, op: EnvOp) -> Any:
        # Only the roll's failure-record write: stop()'s own set_op(stop) must still land (start()
        # re-checks admission BEFORE its set_op, so it never reaches this on the refused leg).
        if env_id == "env-a" and op is EnvOp.start:
            raise OSError("the metadata store is unwritable")
        return writable(env_id, op)

    monkeypatch.setattr(metadata_store, "set_op", unwritable)

    with caplog.at_level(logging.INFO, logger="kubecoder_controller.upgrade_roll"):
        context.upgrade_roll.roll()
    context.cache.set_pod("env-a", None)  # the watch delivers the DELETED for the pod the roll took

    meta = metadata_store.read("env-a")
    assert meta.op is EnvOp.stop  # neither write landed — the op is the one stop() recorded
    assert meta.issues == []
    assert context.store.get("env-a").status is EnvStatus.stopped  # NOT `starting`

    # Nothing in the system will ever revisit it — the pass skips a stuck stop, by design.
    context.stuck_env.run_pass()
    assert metadata_store.read("env-a").issues == []
    assert context.store.get("env-a").status is EnvStatus.stopped

    loud = [r for r in caplog.records if "UNRECORDED" in r.getMessage()]
    assert len(loud) == 1
    message = loud[0].getMessage()
    assert "`stopped`" in message  # the state it is REALLY in…
    assert "NOTHING in the system will revisit it" in message  # …and the truth about its rescue
    assert "`starting`" not in message  # …never the other write's story
    assert "stuck-env pass will flag it" not in message
    assert "Kill it and then Start it" in message  # the operator is the only way out


def test_an_unrecordable_failure_under_a_stuck_stop_says_stopping_not_running(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The fourth cell: the op write fails on the UN-DELETABLE-pod leg, so the env keeps `op=stop`
    # with the stale pod still alive → `stopping`, not `running`. Same live stale worker, different
    # status, and the same "nothing re-drives a stuck stop" — the line must not conflate it with the
    # `running` cell either.
    core = WedgedCore(wedged={"env-wedged"}, force_wedged={"env-wedged"})
    context = make_context(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, "env-wedged", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-wedged", deployment_id=OLD)
    writable = metadata_store.set_op

    def unwritable(env_id: str, op: EnvOp) -> Any:
        if env_id == "env-wedged" and op is EnvOp.start:
            raise OSError("the metadata store is unwritable")
        return writable(env_id, op)

    monkeypatch.setattr(metadata_store, "set_op", unwritable)

    with caplog.at_level(logging.INFO, logger="kubecoder_controller.upgrade_roll"):
        context.upgrade_roll.roll()

    assert _stamp(core, "env-wedged") == OLD  # the stale pod is still there, still the old one's
    assert metadata_store.read("env-wedged").op is EnvOp.stop
    assert context.store.get("env-wedged").status is EnvStatus.stopping  # not `running`

    loud = [r for r in caplog.records if "UNRECORDED" in r.getMessage()]
    assert len(loud) == 1
    message = loud[0].getMessage()
    assert "`stopping`" in message
    # it IS still serving the old worker…
    assert "still running a worker from the previous KubeCoder deployment" in message
    assert "NOTHING in the system will revisit it" in message  # …and nothing will rescue it


def test_an_env_that_arrives_already_in_error_is_cleared_by_the_rolls_own_stop(
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # CT-10 is an INPUT to this pass: an env in `error` with a live stale pod is rolled (and it is
    # exactly what a previous roll's un-deletable-pod failure leaves behind, so the next deploy
    # hands the roll this shape). Since slice 111 the roll's own `stop` drops that error — a
    # commanded stop clears — so when the roll's record-write then fails, the wreckage carries NO
    # error rather than an older incident's. The loud line is a read-back, not a narration, so it
    # must follow: `starting`, no stale-card caveat, and the stuck-env rescue promised — a promise
    # the real pass keeps at the bottom of this test.
    capped = _capped_config(1)  # one slot, two running envs → env-a's start is refused
    core = FakeCoreV1()
    context = make_context(capped, settings, metadata_store, core_v1=core)
    for env_id in ("env-a", "env-b"):
        write_env(metadata_store, env_id, REPO, op=EnvOp.start)
        _seed_running(core, context.cache, env_id, deployment_id=OLD)
    metadata_store.append_issue(
        "env-a",
        EnvIssue(
            severity=IssueSeverity.error,
            title="the environment has no pod",  # an OLDER, unrelated incident
            detail="an earlier failure, still recorded",
            time=datetime.now(UTC),
        ),
    )
    assert context.store.get("env-a").status is EnvStatus.error  # it ARRIVES in error…
    writable = metadata_store.append_issue

    def unwritable(env_id: str, error: EnvIssue) -> Any:
        if env_id == "env-a":
            raise OSError("the metadata store is unwritable")
        return writable(env_id, error)

    monkeypatch.setattr(metadata_store, "append_issue", unwritable)

    with caplog.at_level(logging.INFO, logger="kubecoder_controller.upgrade_roll"):
        context.upgrade_roll.roll()
    context.cache.set_pod("env-a", None)  # the watch delivers the DELETED for the pod the roll took

    # …and the arrival error went with the roll's stop, so nothing is left claiming to explain it.
    left = metadata_store.read("env-a")
    assert left.issues == []
    assert context.store.get("env-a").status is EnvStatus.starting  # not `error`, not `stopped`

    loud = [r for r in caplog.records if "UNRECORDED" in r.getMessage()]
    assert len(loud) == 1
    message = loud[0].getMessage()
    assert "`starting`" in message  # the status it REALLY derives…
    assert "OLDER one, from an earlier incident" not in message  # …with no older card to distrust
    assert "stuck-env pass will flag it" in message  # …and the rescue really is coming
    assert "NOTHING in the system will revisit it" not in message

    # …which is not rhetoric: the REAL pass rescues it — read the record, do not model the
    # predicate. Two things stand between the promise and the rescue, and both are the test's to
    # clear rather than to assert around: the store has to be writable again (what lost the record
    # was this roll's write, not a permanent fault), and the stuck-env grace window runs from
    # `op_set_at`, which `_record_failure`'s own `set_op` just refreshed — so the rescue is minutes
    # out, not immediate, and the record is aged to wait that window out.
    monkeypatch.undo()
    metadata_store.write(
        left.model_copy(update={"op_set_at": left.op_set_at - timedelta(seconds=GRACE + 60)})
    )

    context.stuck_env.run_pass()

    assert metadata_store.read("env-a").has_error  # flagged — and with it, the operator's Retry
    assert context.store.get("env-a").status is EnvStatus.error


def _marking_delete(core: FakeCoreV1, cache: Any, obj: dict[str, Any], **patch: Any) -> Any:
    """A delete that REACHES the API server — the object is mutated as the server would have — and
    only *then* fails the client (a late 500; the shape ``cause_text`` exists to render). The watch
    has since put the mutated pod in the cache, lifted through the real ``live_pod_from_obj``, so
    the cached pod is exactly what the watch would have made it.

    ``patch`` is the metadata/status the server set: a ``deletion_timestamp`` (→ **terminating**),
    or a ``Failed`` phase (→ a **corpse**). Both are pods the roll's deletes "did not remove", and
    they settle in opposite directions — which is the whole point."""
    real_delete = core.delete_namespaced_pod

    def mark_then_fail(name: str, _ns: str, **kwargs: Any) -> Any:
        marked = {
            **obj,
            "metadata": {**obj["metadata"], **patch.get("metadata", {})},
            "status": {**obj.get("status", {}), **patch.get("status", {})},
        }
        cache.set_pod(name, live_pod_from_obj(marked))
        return real_delete(name, _ns, **kwargs)  # WedgedCore raises for this env

    return mark_then_fail


def _roll_only_write_fails(store: MetadataStore) -> Any:
    """``append_issue`` that fails **only** the roll's own record-write (recognised by its title,
    which both roll producers share), so the store is healthy again for anything that writes later
    — e.g. the stuck-env pass. Without that, a test could never tell "nothing revisits this env"
    from "the store was still broken"."""
    writable = store.append_issue

    def unwritable(env_id: str, error: EnvIssue) -> Any:
        if "for the new KubeCoder version" in error.title:
            raise OSError("the metadata store is unwritable")
        return writable(env_id, error)

    return unwritable


def test_a_pod_the_delete_marked_but_could_not_confirm_is_rescued_by_stuck_env_not_abandoned(
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The delete REACHED the API server — the pod has its deletionTimestamp — and then the call
    # failed. The pod is therefore TERMINATING, not alive: it is on its way out, so (a) the line
    # must not tell the operator the pod "was not removed" and is "still serving the PREVIOUS
    # deployment's worker", and (b) — the half that matters most — it must NOT say that nothing will
    # revisit the env. A terminating pod settles POD-LESS, which is exactly the pass's predicate
    # (pod-less + bring-up op + no recorded error), so this env DOES heal itself. Saying "nothing
    # but you will bring it back" of an env that self-heals is the same false record as promising a
    # rescue that never comes — pointing the other way. Both halves are driven, the rescue against
    # the REAL stuck-env pass.
    past_grace = datetime.now(UTC) + timedelta(seconds=GRACE + 10)
    core = WedgedCore(wedged={"env-wedged"}, force_wedged={"env-wedged"})
    fleet = RecordingFleetHub(metadata_store.root)
    context = make_context(
        ROOMY,
        settings,
        metadata_store,
        core_v1=core,
        fleet_hub=fleet,
        stuck_env_clock=lambda: past_grace,
    )
    write_env(metadata_store, "env-wedged", REPO, op=EnvOp.start)
    obj = _seed_running(core, context.cache, "env-wedged", deployment_id=OLD)
    monkeypatch.setattr(
        core,
        "delete_namespaced_pod",
        _marking_delete(
            core,
            context.cache,
            obj,
            metadata={"deletion_timestamp": "2026-07-14T00:00:00Z"},
        ),
    )
    monkeypatch.setattr(metadata_store, "append_issue", _roll_only_write_fails(metadata_store))

    with caplog.at_level(logging.INFO, logger="kubecoder_controller.upgrade_roll"):
        context.upgrade_roll.roll()

    # The word the line does NOT say: a terminating pod is still a present pod to `derive_status`,
    # so this env still projects `running` off a pod on its way out — accurate for the seconds it
    # takes to go, stale by the time the operator reads the card, and pulling against every other
    # clause in the sentence.
    assert context.store.get("env-wedged").status is EnvStatus.running
    loud = [r for r in caplog.records if "UNRECORDED" in r.getMessage()]
    assert len(loud) == 1
    message = loud[0].getMessage()
    assert "TERMINATING" in message  # what the pod REALLY is…
    assert "settle POD-LESS on its own" in message
    assert "STILL UP" not in message  # …not the live-stale-worker story
    assert "stuck-env pass will flag it" in message  # …and it DOES get rescued…
    assert "NOTHING in the system will revisit it" not in message  # …so never "only you can"
    assert "It reads" not in message  # …and this cell names no status at all
    assert "`running`" not in message

    # And the promise is kept: the pod finishes going (the watch delivers the DELETED) and the REAL
    # stuck-env pass flags the env — its own generic error, and the loud event the roll could not
    # fire.
    context.cache.set_pod("env-wedged", None)
    context.stuck_env.run_pass()

    assert metadata_store.read("env-wedged").latest_error.title == "the environment has no pod"
    assert context.store.get("env-wedged").status is EnvStatus.error
    assert fleet.errored() == {"env-wedged"}


def test_a_corpse_the_delete_could_not_remove_is_not_promised_a_rescue(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The other side of the same coin, and why the rescue clause asks where the env is SETTLING
    # rather than whether a pod exists right now: the pod the deletes could not remove has gone to a
    # Failed phase — a corpse. It runs no worker, but it does NOT go away on its own, so the cache
    # keeps showing a pod and `stuck_env._is_stuck` (which requires no live pod) never looks at the
    # env. This one really is "nothing but you", and the line must say so — the exact opposite of
    # the terminating cell it would otherwise be lumped in with.
    past_grace = datetime.now(UTC) + timedelta(seconds=GRACE + 10)
    core = WedgedCore(wedged={"env-corpse"}, force_wedged={"env-corpse"})
    context = make_context(
        config, settings, metadata_store, core_v1=core, stuck_env_clock=lambda: past_grace
    )
    write_env(metadata_store, "env-corpse", REPO, op=EnvOp.start)
    obj = _seed_running(core, context.cache, "env-corpse", deployment_id=OLD)
    monkeypatch.setattr(
        core,
        "delete_namespaced_pod",
        _marking_delete(core, context.cache, obj, status={"phase": "Failed"}),
    )
    monkeypatch.setattr(metadata_store, "append_issue", _roll_only_write_fails(metadata_store))

    with caplog.at_level(logging.INFO, logger="kubecoder_controller.upgrade_roll"):
        context.upgrade_roll.roll()

    loud = [r for r in caplog.records if "UNRECORDED" in r.getMessage()]
    assert len(loud) == 1
    message = loud[0].getMessage()
    assert "FAILED corpse" in message
    assert "nothing removes it on its own" in message
    assert "NOTHING in the system will revisit it" in message  # …and this time that is TRUE:
    assert "stuck-env pass will flag it" not in message

    context.stuck_env.run_pass()  # the real pass, past grace — and it declines the env

    assert metadata_store.read("env-corpse").issues == []  # nothing recorded it after all


def test_the_stuck_env_pass_is_the_backstop_for_an_env_the_roll_could_not_record(
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The other half of the same claim: the docstring and `upgrade-roll.md` say the pod-less,
    # UNRECORDED env does not stay `starting` forever — the stuck-env pass picks it up past GRACE (a
    # bring-up op, no recorded error, no live pod, no bring-up in flight) and flags it with its OWN
    # generic no-pod error. That is a promise about another module, so it is driven, not asserted in
    # prose: roll with a failing store, deliver the pod's DELETED, run the real stuck-env pass on a
    # past-grace clock. The env ends `error` + the loud event — minutes late, and in the pass's
    # words rather than the roll's.
    capped = _capped_config(1)  # env-a's start is refused, its pod already gone
    core = FakeCoreV1()
    fleet = RecordingFleetHub(metadata_store.root)
    past_grace = datetime.now(UTC) + timedelta(seconds=GRACE + 10)
    context = make_context(
        capped,
        settings,
        metadata_store,
        core_v1=core,
        fleet_hub=fleet,
        stuck_env_clock=lambda: past_grace,
    )
    for env_id in ("env-a", "env-b"):
        write_env(metadata_store, env_id, REPO, op=EnvOp.start)
        _seed_running(core, context.cache, env_id, deployment_id=OLD)
    writable = metadata_store.append_issue

    def unwritable(env_id: str, error: EnvIssue) -> Any:
        if env_id == "env-a" and "for the new KubeCoder version" in error.title:
            raise OSError("the metadata store is unwritable")  # the ROLL's write, and only it
        return writable(env_id, error)

    monkeypatch.setattr(metadata_store, "append_issue", unwritable)

    with caplog.at_level(logging.INFO, logger="kubecoder_controller.upgrade_roll"):
        context.upgrade_roll.roll()
    context.cache.set_pod("env-a", None)  # the watch delivers the DELETED for the pod the roll took

    assert metadata_store.read("env-a").issues == []  # the roll recorded nothing…
    assert context.store.get("env-a").status is EnvStatus.starting  # …and it reads `starting`

    context.stuck_env.run_pass()  # …until the backstop runs (the store is healthy again)

    error = metadata_store.read("env-a").latest_error
    assert error is not None
    assert error.title == "the environment has no pod"  # the pass's generic text, not the roll's
    assert context.store.get("env-a").status is EnvStatus.error  # loud at last…
    assert "env-a" in fleet.errored()  # …and the operator is finally told


def test_an_unrecordable_failure_on_a_live_stale_pod_reads_running_and_only_the_log_says_so(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The worst cell of the failure table, pinned because it is UGLY and the docs now claim it: the
    # TRIPLE fault — graceful delete fails, the force-Kill escalation fails, and then the store
    # write that would have flagged the env `error` fails too. `set_op` lands, `append_issue` does
    # and the stale pod is genuinely still alive (both deletes failed — the cache is right, not
    # stale here) → the env derives `running` while running the PREVIOUS worker. That is the
    # one thing this module exists to prevent, and against a store that cannot be written there is
    # nothing left to prevent it WITH: no posture records anything, so the loud line is the whole
    # remedy. If this ever stops being true, the docstring and `upgrade-roll.md` change with it.
    core = WedgedCore(wedged={"env-wedged"}, force_wedged={"env-wedged"})
    context = make_context(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, "env-wedged", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-wedged", deployment_id=OLD)
    writable = metadata_store.append_issue

    def unwritable(env_id: str, error: EnvIssue) -> Any:
        if env_id == "env-wedged":
            raise OSError("the metadata store is unwritable")
        return writable(env_id, error)

    monkeypatch.setattr(metadata_store, "append_issue", unwritable)

    with caplog.at_level(logging.INFO, logger="kubecoder_controller.upgrade_roll"):
        context.upgrade_roll.roll()

    assert _stamp(core, "env-wedged") == OLD  # the pod is STILL THERE, still the old deployment's
    meta = metadata_store.read("env-wedged")
    assert meta.op is EnvOp.start  # the op landed…
    assert meta.issues == []  # …the error did not
    assert context.store.get("env-wedged").status is EnvStatus.running  # …so it reads HEALTHY
    # The only thing in the system that knows: one line — beside the force-Kill failure's own — and
    # it names the state the env is really in.
    loud = [r for r in caplog.records if "UNRECORDED" in r.getMessage()]
    assert len(loud) == 1
    assert loud[0].levelno >= logging.ERROR
    message = loud[0].getMessage()
    assert "`running`" in message
    assert "still running a worker from the previous KubeCoder deployment" in message


def test_the_unrecorded_line_derives_the_status_it_names_rather_than_assuming_ready(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The same triple fault as above, but the un-deletable stale pod is alive and NOT Ready (a
    # crash-looping or mid-restart worker — gate 1 admits it, `PodLiveness.alive` does not require
    # readiness). `derive_status` answers `running` only for a READY pod, so this env reads
    # `starting`. A line that hard-codes `running` for "pod still up" would name a status the
    # operator never sees — which is why the line does not summarise the truth-table by hand but
    # runs `derive_status` over the op that landed and the pod the env is left with.
    core = WedgedCore(wedged={"env-wedged"}, force_wedged={"env-wedged"})
    context = make_context(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, "env-wedged", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-wedged", deployment_id=OLD, ready=False)
    writable = metadata_store.append_issue

    def unwritable(env_id: str, error: EnvIssue) -> Any:
        if env_id == "env-wedged":
            raise OSError("the metadata store is unwritable")
        return writable(env_id, error)

    monkeypatch.setattr(metadata_store, "append_issue", unwritable)

    with caplog.at_level(logging.INFO, logger="kubecoder_controller.upgrade_roll"):
        context.upgrade_roll.roll()

    assert _stamp(core, "env-wedged") == OLD  # the stale pod is still up — just not Ready
    assert context.store.get("env-wedged").status is EnvStatus.starting  # …so it reads `starting`
    loud = [r for r in caplog.records if "UNRECORDED" in r.getMessage()]
    message = loud[0].getMessage()
    assert "`starting`" in message  # the status the operator will REALLY see…
    assert "`running`" not in message  # …not the one the pod-still-up cell used to hard-code
    assert (
        "running a worker from the previous KubeCoder deployment" in message
    )  # …and the stale worker is still named


# --- the operator-facing message (CT-24) -----------------------------------------------------


def test_a_k8s_error_dump_never_reaches_the_operators_error_card(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-24: the un-deletable-pod message embeds the k8s failure, and a REAL ApiException
    # stringifies to a transport dump — status, reason, HTTP response headers, response body. One
    # line of that in front of "Kill the environment and then Start it" buries the only half of the
    # card the operator can act on. A substring check is exactly what missed this, so assert the
    # SHAPE: no dump, no newline, and the whole detail bounded whatever the exception carried.
    core = DumpingCore()
    context = make_context(config, settings, metadata_store, core_v1=core)
    write_env(metadata_store, "env-wedged", REPO, op=EnvOp.start)
    _seed_running(core, context.cache, "env-wedged", deployment_id=OLD)

    context.upgrade_roll.roll()

    detail = metadata_store.read("env-wedged").latest_error.detail
    assert "Kill the environment and then Start it" in detail  # the actionable half survives…
    assert "500" in detail and "Internal Server Error" in detail  # …beside what identifies the k8s
    assert "etcd is unavailable" in detail  # …and the Status body's message, which tells 500s apart
    assert AUDIT_ID not in detail  # …and nothing of the transport: no headers…
    assert "HTTP response" not in detail
    assert '"kind"' not in detail and '"apiVersion"' not in detail  # …no raw response body…
    assert "\n" not in detail  # …one line…
    # …and bounded: the message's own text plus at most one capped cause (plus the ellipsis that
    # says the cause was cut), never a wall of HTTP.
    assert (
        len(detail)
        <= len(_undeletable_pod_error(NEW_VERSION, "", datetime.now(UTC)).detail) + CAUSE_CAP + 1
    )


def test_cause_words_the_two_classes_it_can_and_stays_silent_about_the_third() -> None:
    # CT-24 + #532, the pure function. Three classes: the k8s dump is reduced to the two parts that
    # identify the failure; the admission 409 still yields its title — prose this controller wrote,
    # which the recorded start-refused message exists to embed; and an internal fault contributes no
    # text of its own, because its `str` is an implementation sentence the operator cannot act on.
    exc = _dumping_api_exception()
    assert "HTTP response headers" in str(exc)  # what the k8s client really raises…
    # …and what shows: the identifying parts, and the Status body's message behind them
    assert cause_text(exc).startswith(
        "the Kubernetes API answered 500 Internal Server Error: etcd is unavailable: "
    )

    problem = ProblemException(
        409, ProblemType.admission_blocked, "node srvk8s4 is at its environment limit"
    )
    assert cause_text(problem) == "node srvk8s4 is at its environment limit"
    long_problem = ProblemException(409, ProblemType.conflict, "boom. " * 200)
    capped = cause_text(long_problem)
    assert len(capped) <= CAUSE_CAP + 1  # the cap, plus the ellipsis that says it was cut
    assert capped.endswith("…")

    internal = cause_text(RuntimeError("read of /var/lib/kubecoder/envs/e-1 failed: EIO"))
    assert internal == CAUSE_UNKNOWN
    assert "/var/lib" not in internal and len(internal) <= CAUSE_CAP


def test_a_k8s_status_message_rides_the_cause_and_a_bodyless_failure_still_words_one() -> None:
    # Card #480. Status and reason are identical for every 500; the `Status` body's `message` is
    # usually the only text telling one apart, and the cap has room for it behind that prefix.
    prefix = "the Kubernetes API answered 500 Internal Server Error"

    stated = _api_exception(
        500,
        reason="Internal Server Error",
        body=json.dumps(
            {"kind": "Status", "message": "etcd is unavailable: context deadline exceeded"}
        ),
    )
    assert cause_text(stated) == f"{prefix}: etcd is unavailable: context deadline exceeded"

    # Past the cap: the prefix survives whole, the message is what gets cut, and a message spread
    # over several lines still lands as one.
    wordy = _api_exception(
        500,
        reason="Internal Server Error",
        body=json.dumps({"message": "etcd is unavailable.\n" * 40}),
    )
    capped = cause_text(wordy)
    assert capped.startswith(f"{prefix}: etcd is unavailable. etcd")
    assert len(capped) <= CAUSE_CAP + 1 and capped.endswith("…")
    assert "\n" not in capped

    # A body that is not a `Status` contributes nothing and breaks nothing: a proxy's HTML page, a
    # failure raised with no body at all, a `Status` carrying no message.
    for body in (b"<html><body>502 Bad Gateway</body></html>", None, json.dumps({"code": 500})):
        assert cause_text(_api_exception(500, reason="Internal Server Error", body=body)) == prefix


# --- lifespan ordering (CT-13) ---------------------------------------------------------------


def test_the_roll_runs_after_the_warm_and_the_stuck_env_kick(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-13, the two guards that are CORRECTNESS:
    #   - the pass runs AFTER watch.start() warmed the cache — hoist it above and every env reads
    #     pod-less, so the stale env below would NOT be rolled (a missed roll, the exact hole the
    #     slice closes). The delete + recreate assertion fails on a swapped order.
    #   - the stuck-env kick's own ordering guard still holds: a healthy running env past grace is
    #     not mass-errored, and the roll does not error it either.
    # The pass carries no ordering against the notification dial: the subscriber set converges
    # through on_env_changed.
    past_grace = datetime.now(UTC) - timedelta(seconds=GRACE + 10)
    core = FakeCoreV1()
    write_env(metadata_store, "env-stale", REPO, op=EnvOp.start, op_set_at=past_grace)
    write_env(metadata_store, "env-healthy", REPO, op=EnvOp.start, op_set_at=past_grace)
    seed_pod(core, "env-stale", deployment_id=OLD)
    seed_pod(core, "env-healthy", deployment_id=SAMPLE_DEPLOYMENT_ID)
    context = make_context(config, settings, metadata_store, core_v1=core)

    with parked_watch(context.watch), TestClient(create_app(context)):  # exit joins the pass
        pass

    assert _pod_deletes(core) == ["env-stale"]  # the warm cache is what makes the roll see it
    assert _stamp(core, "env-stale") == SAMPLE_DEPLOYMENT_ID
    # the stuck-env kick left the healthy running env alone (it ran after the warm too)…
    assert metadata_store.read("env-healthy").issues == []
    assert context.store.get("env-healthy").status is not EnvStatus.error


# --- slice 114: the pass runs behind the socket bind -----------------------------------------


def test_the_startup_does_not_wait_for_the_roll(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # uvicorn creates the listening socket only once the ASGI lifespan's startup half RETURNS, so a
    # roll awaited there holds :8080 CLOSED for its whole O(fleet) run and every probe gets a
    # connection-refused rather than a 503. With the pass held open, the startup completes anyway
    # and the controller answers the route the probes hit.
    executor = RecordingExecutor()
    context = make_context(
        config, settings, metadata_store, core_v1=FakeCoreV1(), executor=executor
    )
    roll = BlockingRoll(executor)
    context.upgrade_roll.roll = roll.roll  # type: ignore[method-assign]

    with parked_watch(context.watch), TestClient(create_app(context)) as client:
        assert roll.entered.wait(WAIT)
        assert not roll.finished.is_set()  # the pass really is in flight…
        assert client.get("/healthz").status_code == 200  # …and the controller already serves
        assert client.get("/readyz").status_code == 200  # readiness never waits for the roll
        roll.release.set()


def test_the_lifespan_joins_an_in_flight_roll_before_tearing_down_what_it_uses(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The pass now outlives the startup, so a shutdown can meet it mid-flight — and the teardown
    # closes the very executor its start() ops submit to (and the clients beside it). So it
    # joins the pass FIRST. Driven through __enter__/__exit__ rather than a with-block, because the
    # assertion is about what the teardown does WHILE it runs.
    executor = RecordingExecutor()
    context = make_context(
        config, settings, metadata_store, core_v1=FakeCoreV1(), executor=executor
    )
    roll = BlockingRoll(executor)
    context.upgrade_roll.roll = roll.roll  # type: ignore[method-assign]
    with parked_watch(context.watch):
        client = TestClient(create_app(context))
        client.__enter__()
        assert roll.entered.wait(WAIT)
        torn_down = threading.Event()

        def _shutdown() -> None:
            client.__exit__(None, None, None)
            torn_down.set()

        shutdown = threading.Thread(target=_shutdown)
        shutdown.start()
        assert not torn_down.is_set()  # the teardown cannot get past the join…
        roll.release.set()
        shutdown.join(WAIT)

        assert torn_down.is_set()
        assert roll.saw_executor_alive  # …and the pass finished against a LIVE executor…
        assert executor.shut_down  # …which the teardown shut down only afterwards


def test_a_failed_pass_is_loud_and_leaves_the_controller_serving(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: Any,
) -> None:
    # A pass-level failure can no longer fail the startup (there is none left to fail), so the
    # backstop that replaces it must not let the failure vanish into a dropped task handle: it is
    # logged with its traceback, and the controller keeps serving.
    def _boom() -> None:
        raise RuntimeError("the apiserver went away mid-pass")

    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())
    context.upgrade_roll.roll = _boom  # type: ignore[method-assign]

    with (
        caplog.at_level(logging.ERROR, logger="kubecoder_controller.app"),
        parked_watch(context.watch),
        TestClient(create_app(context)) as client,
    ):
        assert client.get("/healthz").status_code == 200

    assert "the boot upgrade roll failed" in caplog.text
    assert "the apiserver went away mid-pass" in caplog.text  # the traceback rides the line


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
    # The escalation swallows the delete's exception — a force-Kill that then succeeds returns
    # `rolled` and the failure would otherwise leave no trace — so that line carries the traceback.
    escalation = [r for r in caplog.records if "escalating" in r.getMessage()]
    assert escalation[0].exc_info is not None
    assert "force-Kill escalation also failed" in text
    assert "recording the error" in text
    summary = [r for r in caplog.records if r.message.startswith("upgrade roll (deployment")]
    assert "0 rolled, 1 failed" in summary[0].getMessage()


# --- slice 103: the roll's three stored-error gates are ERROR gates (CT-32) --------------


def test_a_warning_only_env_reads_as_healthy_to_the_unrecorded_state_line(
    tmp_path: Path,
) -> None:
    # `_unrecorded_state` holds THREE of the nine gates: the `errored=` it derives the status from,
    # and the two that decide what the loud line promises — whether the env is showing an OLDER
    # error the operator should distrust, and whether the stuck-env pass will ever revisit it.
    # Read as "the list is non-empty" all three flip on a stored warning: a pod-less warning-only
    # env would be described as reading `error`, as showing a stale error card, and as one NOTHING
    # will revisit — when in fact the stuck-env predicate still matches it.
    store = MetadataStore(tmp_path)
    write_env(store, "env-warned", REPO, op=EnvOp.start)
    store.append_issue(
        "env-warned", EnvIssue(severity=IssueSeverity.warning, title="a service was dropped")
    )

    line = _unrecorded_state(store.read("env-warned"), None, NEW_VERSION)

    assert "`starting`" in line  # not `error` — a warning is not a recorded failure
    assert "OLDER one" not in line  # no stale-error caveat: there is no error to distrust
    assert "stuck-env pass will flag it" in line  # …and the pass's predicate still matches it


def test_an_error_env_is_promised_no_stuck_env_rescue(tmp_path: Path) -> None:
    # The same three gates, with a real error — the reading that must NOT change. Paired with the
    # test above, this is what makes it a gate test rather than a snapshot of one branch.
    store = MetadataStore(tmp_path)
    write_env(store, "env-errored", REPO, op=EnvOp.start)
    store.append_issue(
        "env-errored", EnvIssue(severity=IssueSeverity.error, title="something failed earlier")
    )

    line = _unrecorded_state(store.read("env-errored"), None, NEW_VERSION)

    assert "`error`" in line
    assert "OLDER one" in line
    assert "NOTHING in the system will revisit it" in line


def test_a_roll_failure_replaces_an_older_error_the_env_arrived_with(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The lifecycle end of CT-35, on a REAL path rather than a synthetic fixture. `_record_failure`
    # is still not gated on the absence of an error, but since slice 111 the roll's own `stop`
    # clears what the env arrived with — so the card the operator opens carries ONE entry, the
    # failure that just happened, and cannot show a superseded incident as the diagnosis.
    capped = _capped_config(1)  # one slot, two running envs → env-a's restart is refused
    core = FakeCoreV1()
    context = make_context(capped, settings, metadata_store, core_v1=core)
    for env_id in ("env-a", "env-b"):
        write_env(metadata_store, env_id, REPO, op=EnvOp.start)
        _seed_running(core, context.cache, env_id, deployment_id=OLD)
    older = EnvIssue(
        severity=IssueSeverity.error,
        title="something failed earlier",
        detail="an older, unrelated failure",
        time=datetime.now(UTC),
    )
    metadata_store.append_issue("env-a", older)

    context.upgrade_roll.roll()

    issues = metadata_store.read("env-a").issues
    assert len(issues) == 1  # the roll's stop took the older one with it
    assert older not in issues
    assert "newly deployed KubeCoder version" in issues[0].detail
    # The card explains THIS failure, not the one it superseded.
    assert context.store.get("env-a").status_reason == issues[0].detail


# --- a changed secret: the same roll, for another reason --------------------------------------
#
# Every pod here is composed by the real bring-up, and the next controller reads it back the way the
# kubernetes client serves it (``read_back_pod``), never as the dict the fake holds: a reader that
# knew the composer's spelling alone would find no secret on any pod in the cluster.

SAMBA_SECRET = SAMBA_CONFIG_BLOCK["credentialSecret"]
SAMBA_KEY = "PASSWORD_pvginkel"
FLEET_SECRET = "kubecoder-mcp-auth-token"

# Holds one of each kind a pod reads only at its start, and one key as a secret file.
HOLDER = {
    "cwd": "DesignAssistant",
    "capabilities": {"github": "none", "fleetAdmin": True, "kubePrdWrite": True},
    "services": ["gitproxy"],
    "secrets": {"OPENAI_API_KEY": "openai-api-key"},
    "secretFiles": ["file-key"],
}
# Holds what every env does, and nothing of its own.
PLAIN = {"cwd": "DesignAssistant", "capabilities": {"github": "none"}}

SECRET_CONFIG = ControllerConfig.model_validate(
    {
        **SAMPLE_CONFIG,
        "nodes": {"srvk8s4": {"maxEnvironments": 10}},
        "samba": SAMBA_CONFIG_BLOCK,
        "services": {
            **SAMPLE_CONFIG["services"],
            "gitproxy": {**SECRET_SERVICE_BLOCK, "secrets": {"SERVICE_TOKEN": "service-key"}},
        },
    }
)


def _set_value(core: FakeCoreV1, secret: str, key: str, value: str) -> None:
    core.secrets.setdefault(secret, SimpleNamespace(data={})).data[key] = base64.b64encode(
        value.encode()
    ).decode()


class SecretCore(FakeCoreV1):
    """A cluster holding a value for everything the envs of this section read, whose reads of the
    Secrets in ``unreadable`` fail and whose deletes of the pods in ``wedged`` do."""

    def __init__(self) -> None:
        super().__init__()
        self.unreadable: set[str] = set()
        self.wedged: set[str] = set()
        for key in (*SAMPLE_CATALOG_KEYS, "service-key", "file-key"):
            _set_value(self, CATALOG_SECRET_NAME, key, f"s3cret-{key}")
        _set_value(self, SAMBA_SECRET, SAMBA_KEY, "s3cret-samba")
        _set_value(self, FLEET_SECRET, "token", "s3cret-fleet")

    def read_namespaced_secret(self, name: str, _ns: str, **kwargs: Any) -> Any:
        if name in self.unreadable:
            raise _api_exception(503)
        return super().read_namespaced_secret(name, _ns, **kwargs)

    def delete_namespaced_pod(self, name: str, _ns: str, **kwargs: Any) -> Any:
        if name in self.wedged:
            raise _api_exception(500)
        return super().delete_namespaced_pod(name, _ns, **kwargs)


def _controller_starts(core: SecretCore, settings: Settings, store: MetadataStore) -> Any:
    """The next controller over the same cluster and the same share, its cache warm. The deployment
    id is the same: a restart of the controller changes nothing of its configuration."""
    settings = replace(
        settings, fleet_adapter=FleetAdapter(url="http://mcp:8080/mcp", secret_name=FLEET_SECRET)
    )
    context = make_context(SECRET_CONFIG, settings, store, core_v1=core)
    for env_id, body in core.pods_named.items():
        context.cache.set_pod(env_id, live_pod_from_obj(read_back_pod(body)))
    return context


def _bring_up(
    core: SecretCore, settings: Settings, store: MetadataStore, **manifests: dict[str, Any]
) -> None:
    """Bring each env up (``env_a`` is ``env-a``) through the real bring-up, and forget the
    controller that did it."""
    context = _controller_starts(core, settings, store)
    for name, manifest in manifests.items():
        env_id = name.replace("_", "-")
        write_env(store, env_id, REPO, op=EnvOp.stop, manifest=manifest)
        context.env_service.start(env_id)
        assert _cluster_pod(core, env_id) is not None
        assert store.read(env_id).issues == []


def _roll_lines(caplog: Any) -> list[str]:
    """What the pass logged about envs, which is everything but its summary."""
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "kubecoder_controller.upgrade_roll"
        and not r.getMessage().startswith("upgrade roll (deployment")
    ]


def _summary(caplog: Any) -> str:
    lines = [r.getMessage() for r in caplog.records if "upgrade roll (deployment" in r.getMessage()]
    assert len(lines) == 1
    return lines[0]


def _speaks_of_a_version(text: str) -> bool:
    return any(word in text.lower() for word in ("version", "deploy", "upgrade", "worker"))


@pytest.mark.parametrize(
    ("secret", "key", "restarted"),
    [
        (CATALOG_SECRET_NAME, "openai-api-key", ["env-holder"]),  # the dev container's variable
        (CATALOG_SECRET_NAME, "service-key", ["env-holder"]),  # a service container's
        (CATALOG_SECRET_NAME, "kubeconfig-prd-write", ["env-holder"]),  # a kubeconfig
        (FLEET_SECRET, "token", ["env-holder"]),  # the token of the fleet tools
        (SAMBA_SECRET, SAMBA_KEY, ["env-holder", "env-plain"]),  # every env has samba
        (CATALOG_SECRET_NAME, "file-key", []),  # a secret file: the kubelet refreshes it in place
        (CATALOG_SECRET_NAME, "github-rw", []),  # a key neither env holds
    ],
)
def test_a_changed_value_restarts_the_envs_that_started_with_it_and_no_other(
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: Any,
    secret: str,
    key: str,
    restarted: list[str],
) -> None:
    core = SecretCore()
    _bring_up(core, settings, metadata_store, env_holder=HOLDER, env_plain=PLAIN)
    before = dict(core.pods_named)
    _set_value(core, secret, key, "s3cret-renewed")

    with caplog.at_level(logging.DEBUG):
        _controller_starts(core, settings, metadata_store).upgrade_roll.roll()

    assert _pod_deletes(core) == restarted
    for env_id, pod in before.items():
        assert (core.pods_named[env_id] is not pod) == (env_id in restarted)
        meta = metadata_store.read(env_id)
        assert meta.op is EnvOp.start
        assert meta.issues == []
    # The log names the env and the key, and says nothing of a version. The summary counts these
    # apart from the rolls for one.
    assert _roll_lines(caplog) == [
        f"env {env_id}: rolling for a changed secret — its pod did not start with what the cluster "
        f"holds now of {secret}/{key}"
        for env_id in restarted
    ]
    assert "2 environment(s) considered, 0 rolled, 0 failed" in _summary(caplog)
    assert f"{2 - len(restarted)} already current" in _summary(caplog)
    counted = f"{len(restarted)} restarted for a changed secret"
    assert (counted in _summary(caplog)) == bool(restarted)
    # Neither a value nor a checksum is anywhere in it.
    annotations = [
        pod["metadata"]["annotations"][SECRET_CHECKSUMS_ANNOTATION]
        for pod in (*before.values(), *core.pods_named.values())
    ]
    checksums = {
        c for raw in annotations for keys in json.loads(raw).values() for c in keys.values()
    }
    assert checksums
    values = {value for held in core.secrets.values() for value in held.data.values()}
    for unspoken in ("s3cret", *checksums, *values):
        assert unspoken not in caplog.text

    # One change costs one restart, however often the controller starts after it.
    for _ in range(2):
        _controller_starts(core, settings, metadata_store).upgrade_roll.roll()
    assert _pod_deletes(core) == restarted


def test_the_controllers_own_start_finds_the_env_that_is_behind(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # The whole of what the rotator does is restart the controller: the lifespan alone, over a warm
    # it does itself off the pods the client lists.
    core = SecretCore()
    _bring_up(core, settings, metadata_store, env_holder=HOLDER, env_plain=PLAIN)
    _set_value(core, CATALOG_SECRET_NAME, "openai-api-key", "s3cret-renewed")
    context = _controller_starts(core, settings, metadata_store)
    context.cache.replace_pods({})
    for env_id, body in core.pods_named.items():
        core.pods_named[env_id] = read_back_pod(body)
    plain = core.pods_named["env-plain"]

    with parked_watch(context.watch), TestClient(create_app(context)) as client:
        assert client.get("/healthz").status_code == 200

    assert _pod_deletes(core) == ["env-holder"]
    assert _stamp(core, "env-holder") == SAMPLE_DEPLOYMENT_ID
    assert core.pods_named["env-plain"] is plain


def test_an_edited_manifest_restarts_nothing_and_waits_for_the_next_restart(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # The pass compares what the running pod reads, whatever the file says by now: the edit drops
    # one secret and takes another, and neither is a changed value. A restart for a value that did
    # change then starts from the file as it is.
    core = SecretCore()
    _bring_up(core, settings, metadata_store, env_holder=HOLDER)
    started = metadata_store.read("env-holder")
    edited = {**HOLDER, "secrets": {"RENAMED": "github-rw"}}
    write_env(metadata_store, "env-holder", REPO, op=EnvOp.start, manifest=edited)
    metadata_store.write(started)  # the edit touches the checkout, not the record

    _controller_starts(core, settings, metadata_store).upgrade_roll.roll()
    assert _pod_deletes(core) == []

    # The key the file no longer names is still the running pod's.
    _set_value(core, CATALOG_SECRET_NAME, "openai-api-key", "s3cret-renewed")
    _controller_starts(core, settings, metadata_store).upgrade_roll.roll()
    assert _pod_deletes(core) == ["env-holder"]
    dev = next(c for c in core.pods_named["env-holder"]["spec"]["containers"] if c["name"] == "dev")
    names = {variable["name"] for variable in dev["env"]}
    assert "RENAMED" in names
    assert "OPENAI_API_KEY" not in names


def test_an_env_behind_on_both_restarts_once_for_the_version(
    settings: Settings, metadata_store: MetadataStore, caplog: Any
) -> None:
    core = SecretCore()
    _bring_up(core, settings, metadata_store, env_holder=HOLDER)
    core.pods_named["env-holder"]["metadata"]["annotations"][DEPLOYMENT_ID_ANNOTATION] = OLD
    _set_value(core, CATALOG_SECRET_NAME, "openai-api-key", "s3cret-renewed")

    with caplog.at_level(logging.INFO, logger="kubecoder_controller.upgrade_roll"):
        _controller_starts(core, settings, metadata_store).upgrade_roll.roll()

    assert len(_roll_lines(caplog)) == 1
    assert "env env-holder: rolling for a new deployment" in _roll_lines(caplog)[0]
    assert "1 rolled" in _summary(caplog)
    assert "changed secret" not in _summary(caplog)

    _controller_starts(core, settings, metadata_store).upgrade_roll.roll()
    assert _pod_deletes(core) == ["env-holder"]


def _forget_checksums(core: SecretCore, env_id: str) -> None:
    """The env as a controller from before the checksums left it: none on the pod, no key."""
    del core.pods_named[env_id]["metadata"]["annotations"][SECRET_CHECKSUMS_ANNOTATION]
    del core.secrets[f"{env_id}-control"].data["checksumKey"]


def test_a_pod_from_before_the_checksums_restarts_once(
    settings: Settings, metadata_store: MetadataStore, caplog: Any
) -> None:
    core = SecretCore()
    _bring_up(core, settings, metadata_store, env_plain=PLAIN)
    _forget_checksums(core, "env-plain")

    with caplog.at_level(logging.INFO, logger="kubecoder_controller.upgrade_roll"):
        _controller_starts(core, settings, metadata_store).upgrade_roll.roll()

    assert _pod_deletes(core) == ["env-plain"]
    # It says that there was no checksum to compare, rather than that the value changed.
    assert _roll_lines(caplog) == [
        "env env-plain: rolling for a changed secret — its pod did not start with what the cluster "
        f"holds now of {SAMBA_SECRET}/{SAMBA_KEY} (no checksum on the pod), "
        f"{CATALOG_SECRET_NAME}/kubeconfig (no checksum on the pod)"
    ]
    _controller_starts(core, settings, metadata_store).upgrade_roll.roll()
    assert _pod_deletes(core) == ["env-plain"]


def test_a_value_the_bring_up_could_not_read_restarts_the_env_once_it_can_be(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    core = SecretCore()
    core.unreadable = {SAMBA_SECRET}
    _bring_up(core, settings, metadata_store, env_plain=PLAIN)

    _controller_starts(core, settings, metadata_store).upgrade_roll.roll()
    assert _pod_deletes(core) == []  # still unreadable: nothing to compare

    core.unreadable = set()
    for _ in range(2):
        _controller_starts(core, settings, metadata_store).upgrade_roll.roll()
    assert _pod_deletes(core) == ["env-plain"]


@pytest.mark.parametrize(
    ("state", "warning"),
    [
        (
            "secret-unreadable",
            f"env env-plain: Secret {SAMBA_SECRET} could not be read (503); it counts as unchanged",
        ),
        (
            "secret-gone",
            f"env env-plain: Secret {SAMBA_SECRET} does not exist; it counts as unchanged",
        ),
        (
            "key-gone",
            f"env env-plain: Secret {CATALOG_SECRET_NAME} holds no key kubeconfig; it counts as "
            "unchanged",
        ),
        (
            "env-from-key-gone",  # the pod names no key, so only its checksums know this one
            f"env env-plain: Secret {SAMBA_SECRET} holds no key {SAMBA_KEY}; it counts as "
            "unchanged",
        ),
        (
            "checksum-key-unreadable",
            "env env-plain: could not read Secret env-plain-control, so its secrets cannot be "
            "compared; they count as unchanged",
        ),
        (
            "checksum-key-gone",
            "env env-plain: Secret env-plain-control holds no checksum key, so its secrets cannot "
            "be compared; they count as unchanged",
        ),
    ],
)
def test_what_cannot_be_compared_leaves_the_env_up_with_a_warning(
    settings: Settings, metadata_store: MetadataStore, caplog: Any, state: str, warning: str
) -> None:
    core = SecretCore()
    _bring_up(core, settings, metadata_store, env_plain=PLAIN)
    match state:
        case "secret-unreadable":
            core.unreadable = {SAMBA_SECRET}
        case "secret-gone":
            del core.secrets[SAMBA_SECRET]
        case "key-gone":
            del core.secrets[CATALOG_SECRET_NAME].data["kubeconfig"]
        case "env-from-key-gone":
            del core.secrets[SAMBA_SECRET].data[SAMBA_KEY]
        case "checksum-key-unreadable":
            core.unreadable = {"env-plain-control"}
        case "checksum-key-gone":
            del core.secrets["env-plain-control"].data["checksumKey"]
    context = _controller_starts(core, settings, metadata_store)

    with caplog.at_level(logging.WARNING):
        context.upgrade_roll.roll()

    assert _pod_deletes(core) == []
    assert metadata_store.read("env-plain").issues == []
    assert [r.getMessage() for r in caplog.records] == [warning]


def test_an_unreadable_secret_hides_no_change_of_another(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    core = SecretCore()
    _bring_up(core, settings, metadata_store, env_holder=HOLDER)
    core.unreadable = {SAMBA_SECRET}
    _set_value(core, CATALOG_SECRET_NAME, "openai-api-key", "s3cret-renewed")
    _controller_starts(core, settings, metadata_store).upgrade_roll.roll()
    assert _pod_deletes(core) == ["env-holder"]


# --- a changed secret: the gates --------------------------------------------------------------


@pytest.mark.parametrize("skipped_by", ["job", "corrupt-record"])
def test_a_skip_that_leaves_an_env_on_an_old_secret_is_loud(
    settings: Settings, metadata_store: MetadataStore, caplog: Any, skipped_by: str
) -> None:
    # The skip is quiet for an env that is current, and says what an env that is not goes on with.
    core = SecretCore()
    _bring_up(core, settings, metadata_store, env_holder=HOLDER, env_plain=PLAIN)
    _set_value(core, CATALOG_SECRET_NAME, "openai-api-key", "s3cret-renewed")
    context = _controller_starts(core, settings, metadata_store)
    gate = context.env_service.gate

    with caplog.at_level(logging.INFO, logger="kubecoder_controller.upgrade_roll"):
        if skipped_by == "job":
            with gate.job("env-holder", JobKind.teardown), gate.job("env-plain", JobKind.bringup):
                context.upgrade_roll.roll()
        else:
            write_corrupt_env(metadata_store, "env-holder")
            write_corrupt_env(metadata_store, "env-plain")
            context.upgrade_roll.roll()

    assert _pod_deletes(core) == []
    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name == "kubecoder_controller.upgrade_roll" and r.levelno >= logging.WARNING
    ]
    assert len(warnings) == 1
    assert warnings[0].startswith("env env-holder: NOT rolled")
    assert "This environment is still running on the old value of a changed secret" in warnings[0]
    assert f"holds now of {CATALOG_SECRET_NAME}/openai-api-key" in warnings[0]
    assert not _speaks_of_a_version(warnings[0])
    assert "1 LEFT STALE" in _summary(caplog)


def test_an_env_going_down_is_not_brought_back_for_a_changed_secret(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    core = SecretCore()
    _bring_up(core, settings, metadata_store, env_stopping=PLAIN, env_deleting=PLAIN)
    metadata_store.set_op("env-stopping", EnvOp.stop)
    metadata_store.set_op("env-deleting", EnvOp.delete)
    _set_value(core, SAMBA_SECRET, SAMBA_KEY, "s3cret-renewed")

    _controller_starts(core, settings, metadata_store).upgrade_roll.roll()

    assert _pod_deletes(core) == []
    assert metadata_store.read("env-stopping").op is EnvOp.stop
    assert metadata_store.read("env-deleting").op is EnvOp.delete


def test_an_op_issued_while_the_secrets_are_read_is_seen(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # Comparing takes reads of the cluster, and the socket is open meanwhile. A stop that lands
    # under them must find the pass reading the record after it, or the roll would start the env
    # that was just stopped.
    core = SecretCore()
    _bring_up(core, settings, metadata_store, env_plain=PLAIN)
    _set_value(core, SAMBA_SECRET, SAMBA_KEY, "s3cret-renewed")
    context = _controller_starts(core, settings, metadata_store)
    read = core.read_namespaced_secret

    def stopped_meanwhile(name: str, namespace: str, **kwargs: Any) -> Any:
        if name == SAMBA_SECRET:
            metadata_store.set_op("env-plain", EnvOp.stop)
        return read(name, namespace, **kwargs)

    core.read_namespaced_secret = stopped_meanwhile

    context.upgrade_roll.roll()

    assert _pod_deletes(core) == []
    assert metadata_store.read("env-plain").op is EnvOp.stop


def test_a_leased_env_with_a_changed_secret_is_stopped_not_restarted(
    settings: Settings, metadata_store: MetadataStore, caplog: Any
) -> None:
    # Only a leased pod that the startup stop did not clear gets this far.
    core = SecretCore()
    _bring_up(core, settings, metadata_store, env_leased=PLAIN)
    annotations = core.pods_named["env-leased"]["metadata"]["annotations"]
    annotations[OVERFLOW_LEASE_ANNOTATION] = "t-nightly"
    _set_value(core, SAMBA_SECRET, SAMBA_KEY, "s3cret-renewed")

    with caplog.at_level(logging.INFO, logger="kubecoder_controller.upgrade_roll"):
        _controller_starts(core, settings, metadata_store).upgrade_roll.roll()

    assert _pod_deletes(core) == ["env-leased"]
    assert _cluster_pod(core, "env-leased") is None
    assert metadata_store.read("env-leased").op is EnvOp.stop
    assert "1 stopped instead (their pod carried a timer overflow lease)" in _summary(caplog)
    assert "restarted for a changed secret" not in _summary(caplog)


# --- a changed secret: the failures -----------------------------------------------------------


@pytest.mark.parametrize("failure", ["refused", "undeletable"])
@pytest.mark.parametrize("recordable", [True, False])
def test_a_failed_restart_for_a_changed_secret_gives_that_as_its_reason(
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: Any,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    recordable: bool,
) -> None:
    # The same posture as a failed version roll — `error` under a bring-up op, or one loud line
    # where even that could not be written — in words that are true of this restart.
    core = SecretCore()
    _bring_up(core, settings, metadata_store, env_plain=PLAIN)
    _set_value(core, SAMBA_SECRET, SAMBA_KEY, "s3cret-renewed")
    context = _controller_starts(core, settings, metadata_store)
    if failure == "undeletable":
        core.wedged = {"env-plain"}
    else:

        def refuse(_env_id: str) -> None:
            raise ProblemException(409, ProblemType.admission_blocked, "the node is full")

        monkeypatch.setattr(context.env_service, "start", refuse)
    if not recordable:

        def unwritable(_env_id: str, _error: EnvIssue) -> Any:
            raise OSError("the metadata store is unwritable")

        monkeypatch.setattr(metadata_store, "append_issue", unwritable)

    with caplog.at_level(logging.INFO, logger="kubecoder_controller.upgrade_roll"):
        context.upgrade_roll.roll()

    lines = _roll_lines(caplog)
    assert [line for line in lines if _speaks_of_a_version(line)] == []
    assert "0 rolled, 1 failed" in _summary(caplog)
    assert "restarted for a changed secret" not in _summary(caplog)
    unrecorded = [line for line in lines if "UNRECORDED" in line]
    if not recordable:
        assert len(unrecorded) == 1
        still = "still running on the old value of a changed secret"
        assert (still in unrecorded[0]) == (failure == "undeletable")
        return
    assert unrecorded == []
    meta = metadata_store.read("env-plain")
    assert meta.op is EnvOp.start
    assert context.store.get("env-plain").status is EnvStatus.error
    issue = meta.latest_error
    assert issue.title == "the environment could not be restarted for a changed secret"
    assert not _speaks_of_a_version(issue.detail)
    if failure == "refused":
        assert "because a secret it holds has changed" in issue.detail
        assert "the node is full" in issue.detail
    else:
        assert "a restart for a changed secret could not delete this pod" in issue.detail
        assert "It may still be running on the old value." in issue.detail
        assert "Kill the environment and then Start it" in issue.detail


def test_a_record_that_cannot_be_read_back_claims_no_old_version(
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core = SecretCore()
    _bring_up(core, settings, metadata_store, env_plain=PLAIN)
    _set_value(core, SAMBA_SECRET, SAMBA_KEY, "s3cret-renewed")
    core.wedged = {"env-plain"}
    context = _controller_starts(core, settings, metadata_store)

    def broken(_env_id: str, _error: EnvIssue) -> Any:
        def unreadable(_env_id: str) -> Any:
            raise OSError("the metadata store is unreadable")

        monkeypatch.setattr(metadata_store, "read", unreadable)
        raise OSError("the metadata store is unwritable")

    monkeypatch.setattr(metadata_store, "append_issue", broken)

    with caplog.at_level(logging.INFO, logger="kubecoder_controller.upgrade_roll"):
        context.upgrade_roll.roll()

    lines = _roll_lines(caplog)
    assert "a pod that is still running on the old value of a changed secret" in lines[-1]
    assert [line for line in lines if _speaks_of_a_version(line)] == []
