"""RenameService unit suite (slice 052, TS-06) — drive the service directly over fakes.

The service is the rename core: trim → classify a clear → validate (422 length / control char) →
guard (404 unknown / 409 deleting) → enforce cross-env uniqueness (the controller-LOCAL
``name-conflict`` slug, distinct from the deleting-state ``conflict``) → persist on the durable
``metadata.json`` → best-effort push to a RUNNING env's worker. Every push failure is swallowed —
the rename still succeeds (CT-07). These tests stand the service up over a ``FakeCoreV1`` + a
recording ``FakeWorker`` (no cluster, no network), mirroring ``test_sessions.py``.

The push cases set ``LivePod.pod_ip`` EXPLICITLY: it defaults to ``None`` and a None IP makes
``_resolve_running`` skip the push, which would render the "pushed once" assertion vacuous.

The reconcile the service drives (slice 173) is injected as a recording callable, except in the
one case below that needs the COMPOSED reconciler: what surface ② does about a rename is a property
of the real one. The wired route — a rename reaching a subscriber's stream — is pinned in
``test_api.py``.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from types import SimpleNamespace

import httpx
import pytest

from kubecoder_contracts import EnvStatus, ProblemType
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.errors import ProblemException
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.live import LiveCache, LivePod, WorkerStatusCache
from kubecoder_controller.metadata import EnvOp, MetadataStore
from kubecoder_controller.rename_service import RenameService
from kubecoder_controller.worker_client import WorkerUnreachable

from .conftest import (
    CaptureEmitter,
    FakeCoreV1,
    UnreadableSecretCoreV1,
    make_context,
    make_store,
    write_env,
)

ENV_ID = "pvginkel-da-abc123"
OTHER_ENV_ID = "netide-thing-def456"
CONTROL_TOKEN = "control-token-xyz"


class FakeWorker:
    """A WorkerClient-shaped stub recording every ``set_env_name`` call. ``raises`` makes the call
    fail (so the swallow path can be exercised) — a callable producing the exception to throw."""

    def __init__(self, *, raises: Exception | None = None) -> None:
        self.calls: list[tuple[str, str, str]] = []  # (pod_ip, token, name)
        self._raises = raises

    async def set_env_name(self, pod_ip: str, token: str, name: str) -> None:
        self.calls.append((pod_ip, token, name))
        if self._raises is not None:
            raise self._raises


def _seed_control_token(core: FakeCoreV1, env_id: str, token: str = CONTROL_TOKEN) -> None:
    """Seed the env's ``{env_id}-control`` Secret with the control token the push reads back."""
    core.secrets[f"{env_id}-control"] = SimpleNamespace(
        data={"controlToken": base64.b64encode(token.encode()).decode()}
    )


def _service(
    config: ControllerConfig,
    settings: Settings,
    meta: MetadataStore,
    *,
    worker: FakeWorker | None = None,
    core: FakeCoreV1 | None = None,
    cache: LiveCache | None = None,
    reconcile: Callable[[str], None] = lambda _env_id: None,
) -> RenameService:
    core = core or FakeCoreV1()
    cache = cache or LiveCache()
    store = make_store(config, settings, meta, cache, WorkerStatusCache())
    k8s = K8sClient("kubecoder-prd", core, None)
    return RenameService(
        meta, store, cache, k8s, worker or FakeWorker(), reconcile=reconcile
    )


def _running(cache: LiveCache, env_id: str = ENV_ID, pod_ip: str = "10.0.0.5") -> None:
    """Seed a RUNNING pod for ``env_id`` with ``pod_ip`` SET (else the push is silently skipped)."""
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="n", pod_ip=pod_ip))


# --- trim / clear / projection (TS-06-01/02) --------------------------------------------


def test_rename_trims_and_persists(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-06-01: " foo " → stored + returned name "foo" (surrounding whitespace stripped).
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    svc = _service(config, settings, metadata_store)

    env = svc.validate_and_persist(ENV_ID, " foo ")

    assert env.name == "foo"
    assert metadata_store.read(ENV_ID).name == "foo"


def test_whitespace_only_is_clear(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-06-02: a whitespace-only name on a NAMED env trims to empty → CLEAR (name back to None).
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    metadata_store.set_name(ENV_ID, "was-named")
    svc = _service(config, settings, metadata_store)

    env = svc.validate_and_persist(ENV_ID, "   ")

    assert env.name is None
    assert metadata_store.read(ENV_ID).name is None


# --- 422 validation (TS-06-03/04) -------------------------------------------------------


def test_rename_too_long_422(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-06-03: a 65-char trimmed name → 422 validation-error and NOTHING persisted; a 64-char
    # name is the accepted boundary.
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    svc = _service(config, settings, metadata_store)

    with pytest.raises(ProblemException) as exc:
        svc.validate_and_persist(ENV_ID, "x" * 65)
    assert exc.value.problem.status == 422
    assert exc.value.problem.type == "validation-error"
    assert metadata_store.read(ENV_ID).name is None  # not persisted

    env = svc.validate_and_persist(ENV_ID, "y" * 64)  # boundary accepted
    assert env.name == "y" * 64


@pytest.mark.parametrize("bad", ["line\nbreak", "tab\there"])
def test_rename_control_char_422(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    bad: str,
) -> None:
    # TS-06-04: a name with a newline / tab (not isprintable) → 422; nothing persisted.
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    svc = _service(config, settings, metadata_store)

    with pytest.raises(ProblemException) as exc:
        svc.validate_and_persist(ENV_ID, bad)
    assert exc.value.problem.status == 422
    assert exc.value.problem.type == "validation-error"
    assert metadata_store.read(ENV_ID).name is None


# --- uniqueness (TS-06-05) --------------------------------------------------------------


def test_uniqueness_casefold_conflict_against_name(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-06-05: another env whose NAME is "shared"; renaming this env to "SHARED" (casefold match)
    # → 409 with the controller-local name-conflict slug; nothing persisted.
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    write_env(metadata_store, OTHER_ENV_ID, "netide/Thing")
    metadata_store.set_name(OTHER_ENV_ID, "shared")
    svc = _service(config, settings, metadata_store)

    with pytest.raises(ProblemException) as exc:
        svc.validate_and_persist(ENV_ID, "SHARED")
    assert exc.value.problem.status == 409
    assert exc.value.problem.type == ProblemType.name_conflict == "name-conflict"
    assert metadata_store.read(ENV_ID).name is None


def test_uniqueness_casefold_conflict_against_env_id(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-06-05: collision against another env's ENV_ID (its display label when it has no name).
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    write_env(metadata_store, "shared-env", "netide/Thing")  # no name → its label is its env_id
    svc = _service(config, settings, metadata_store)

    with pytest.raises(ProblemException) as exc:
        svc.validate_and_persist(ENV_ID, "SHARED-ENV")
    assert exc.value.problem.status == 409
    assert exc.value.problem.type == "name-conflict"
    assert metadata_store.read(ENV_ID).name is None


# --- self-rename + clear allowances (TS-06-06/07) ---------------------------------------


def test_self_rename_is_noop_200(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-06-06: renaming an env to its OWN current name never self-conflicts.
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    metadata_store.set_name(ENV_ID, "keep")
    svc = _service(config, settings, metadata_store)

    env = svc.validate_and_persist(ENV_ID, "keep")

    assert env.name == "keep"
    assert metadata_store.read(ENV_ID).name == "keep"


def test_clear_always_allowed_even_vs_collision(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-06-07: a clear skips the uniqueness check entirely — allowed even when another env's label
    # would collide with a (cleared) value.
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    write_env(metadata_store, "taken-env", "netide/Thing")
    svc = _service(config, settings, metadata_store)

    env = svc.validate_and_persist(ENV_ID, "")

    assert env.name is None
    assert metadata_store.read(ENV_ID).name is None


# --- state guards (TS-06-08/09) ---------------------------------------------------------


def test_deleting_env_409_conflict(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-06-08: an env whose op is delete derives status `deleting` → 409 with the EXISTING
    # `conflict` slug (NOT name-conflict, so the bot can tell the two 409s apart). Not persisted.
    write_env(metadata_store, ENV_ID, "pvginkel/DA", op=EnvOp.delete)
    svc = _service(config, settings, metadata_store)
    assert svc._store.get(ENV_ID).status == EnvStatus.deleting  # confirm status derivation

    with pytest.raises(ProblemException) as exc:
        svc.validate_and_persist(ENV_ID, "x")
    assert exc.value.problem.status == 409
    assert exc.value.problem.type == "conflict"
    assert metadata_store.read(ENV_ID).name is None


def test_unknown_env_404(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-06-09: no metadata record → 404 not-found.
    svc = _service(config, settings, metadata_store)

    with pytest.raises(ProblemException) as exc:
        svc.validate_and_persist("does-not-exist-000000", "x")
    assert exc.value.problem.status == 404
    assert exc.value.problem.type == "not-found"


# --- best-effort push (TS-06-10/11/12) --------------------------------------------------


def test_push_attempted_when_running(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-06-10: a RUNNING env (pod_ip SET) + control token → set_env_name awaited once with the
    # trimmed name + the control token. A clear pushes "".
    core = FakeCoreV1()
    _seed_control_token(core, ENV_ID)
    cache = LiveCache()
    _running(cache)
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker=worker, core=core, cache=cache)
    write_env(metadata_store, ENV_ID, "pvginkel/DA")

    env = svc.validate_and_persist(ENV_ID, " foo ")
    asyncio.run(svc.push(ENV_ID, env.name))
    assert worker.calls == [("10.0.0.5", CONTROL_TOKEN, "foo")]

    # A clear pushes the empty string (the worker removes the file).
    metadata_store.set_name(ENV_ID, "foo")
    cleared = svc.validate_and_persist(ENV_ID, "  ")
    asyncio.run(svc.push(ENV_ID, cleared.name))
    assert worker.calls[-1] == ("10.0.0.5", CONTROL_TOKEN, "")


def test_push_skipped_when_not_running(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-06-11: a stopped env (no pod in cache) → the push is skipped; the name still persists.
    core = FakeCoreV1()
    _seed_control_token(core, ENV_ID)
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker=worker, core=core)
    write_env(metadata_store, ENV_ID, "pvginkel/DA", op=EnvOp.stop)  # stopped, no pod

    env = svc.validate_and_persist(ENV_ID, "named")
    asyncio.run(svc.push(ENV_ID, env.name))

    assert worker.calls == []
    assert metadata_store.read(ENV_ID).name == "named"


@pytest.mark.parametrize(
    "boom",
    [
        WorkerUnreachable("connection refused"),
        httpx.HTTPStatusError(
            "worker 500",
            request=httpx.Request("POST", "http://10.0.0.5:44555/env-name"),
            response=httpx.Response(500),
        ),
        RuntimeError("unexpected"),
    ],
)
def test_push_failure_swallowed(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    boom: Exception,
) -> None:
    # TS-06-12: a RUNNING env (pod_ip SET) whose push RAISES → the exception is swallowed; the
    # rename still persisted and push() returns without propagating (CT-07).
    core = FakeCoreV1()
    _seed_control_token(core, ENV_ID)
    cache = LiveCache()
    _running(cache)
    worker = FakeWorker(raises=boom)
    svc = _service(config, settings, metadata_store, worker=worker, core=core, cache=cache)
    write_env(metadata_store, ENV_ID, "pvginkel/DA")

    env = svc.validate_and_persist(ENV_ID, "named")
    asyncio.run(svc.push(ENV_ID, env.name))  # must NOT raise

    assert worker.calls == [("10.0.0.5", CONTROL_TOKEN, "named")]  # the push WAS attempted
    assert metadata_store.read(ENV_ID).name == "named"  # rename held


def test_push_skipped_when_control_secret_unreadable(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    """A control-Secret read that FAILS (non-404) is token-less, not fatal: the push is skipped
    and the rename still holds. ``push`` resolves OUTSIDE its swallow-everything try, so only the
    reader being fail-closed keeps a k8s outage from failing the rename route (CT-07)."""
    core = UnreadableSecretCoreV1()
    cache = LiveCache()
    _running(cache)
    worker = FakeWorker()
    svc = _service(config, settings, metadata_store, worker=worker, core=core, cache=cache)
    write_env(metadata_store, ENV_ID, "pvginkel/DA")

    env = svc.validate_and_persist(ENV_ID, "named")
    asyncio.run(svc.push(ENV_ID, env.name))  # must NOT raise

    assert core.secret_reads == [f"{ENV_ID}-control"]  # the read WAS attempted, then failed closed
    assert worker.calls == []  # no token → no push
    assert metadata_store.read(ENV_ID).name == "named"  # rename held


# --- the pushed-state reconcile (slice 173) ---------------------------------------------


def test_a_rename_drives_one_reconcile_for_the_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A set and a clear each drive exactly one reconcile, which is what carries the new name to
    # surface ①'s pushed record — `name` is outside the D166 tracked tuple, so nothing else would.
    calls: list[str] = []
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    svc = _service(config, settings, metadata_store, reconcile=calls.append)

    svc.validate_and_persist(ENV_ID, " foo ")
    assert calls == [ENV_ID]

    svc.validate_and_persist(ENV_ID, "   ")  # a clear is the same route
    assert calls == [ENV_ID, ENV_ID]


def test_the_reconcile_is_not_carried_by_the_live_push(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The push is best-effort and swallows every failure (CT-07) — precisely the case where the
    # pod's runtime file is stale and the pushed record is the correct copy. So the reconcile sits
    # in the persist phase, ahead of it, and a push that raises still leaves the stream right.
    calls: list[str] = []
    core = FakeCoreV1()
    _seed_control_token(core, ENV_ID)
    cache = LiveCache()
    _running(cache)
    worker = FakeWorker(raises=WorkerUnreachable("connection refused"))
    svc = _service(
        config,
        settings,
        metadata_store,
        worker=worker,
        core=core,
        cache=cache,
        reconcile=calls.append,
    )
    write_env(metadata_store, ENV_ID, "pvginkel/DA")

    env = svc.validate_and_persist(ENV_ID, "named")
    assert calls == [ENV_ID]  # already reconciled BEFORE the push is even attempted
    asyncio.run(svc.push(ENV_ID, env.name))

    assert worker.calls == [("10.0.0.5", CONTROL_TOKEN, "named")]  # the push failed
    assert calls == [ENV_ID]  # and added nothing


def test_a_refused_rename_reconciles_nothing(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Nothing persisted, nothing to publish: the validation refusal and the unknown env both
    # return before the persist.
    calls: list[str] = []
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    svc = _service(config, settings, metadata_store, reconcile=calls.append)

    with pytest.raises(ProblemException):
        svc.validate_and_persist(ENV_ID, "x" * 65)
    with pytest.raises(ProblemException):
        svc.validate_and_persist("does-not-exist-000000", "x")

    assert calls == []


def test_a_rename_fires_no_surface_two_envelope(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The reconcile the rename now drives is the FULL one, so "a rename fires no surface-② envelope
    # and does not re-render the bot's card" holds only while ``name`` stays outside the D166
    # tracked tuple — a property of the COMPOSED reconciler that no injected recorder above can
    # see. Adding ``name`` to ``_detail_for``'s tuple fails here and nowhere else.
    emitter = CaptureEmitter()
    ctx = make_context(config, settings, metadata_store, emitter=emitter)
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    ctx.watch._on_change(ENV_ID)  # first sight: seeds the tracked tuple, emits the transition
    emitter.events.clear()

    ctx.rename_service.validate_and_persist(ENV_ID, "the new name")

    assert emitter.events == []
    # ...and the quiet is not a reconcile that never ran: surface ① carries the new name.
    assert ctx.env_state_hub._last[ENV_ID].name == "the new name"
