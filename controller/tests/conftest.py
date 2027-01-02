"""Shared fixtures for the controller tests.

The fakes, builders, and sample data that let a test stand up a realistic controller runtime —
config, a temp ZFS share with env folders, a fake k8s client, a fake repo fetcher — live in the
importable :mod:`kubecoder_controller.testing` module (so a sibling subproject like the bot can
drive the real app in-process, CN-08). This conftest re-exports the full set every ``from .conftest
import …`` relies on, and keeps the three pytest fixtures (``config``/``settings``/
``metadata_store``) that wrap the sample data over ``tmp_path``.
"""

from __future__ import annotations

import asyncio
import socket
import ssl
import threading
import time
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

import pytest

from kubecoder_contracts import Environment, EnvStatus, SessionView
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.fleet_stream import FleetStreamHub
from kubecoder_controller.metadata import EnvMetadata, EnvOp, MetadataStore
from kubecoder_controller.notification_cursors import NotificationCursorStore
from kubecoder_controller.testing import (
    CATALOG_SECRET_NAME,
    PLACEMENT_NODE_LABELS,
    SAMPLE_CATALOG_KEYS,
    SAMPLE_CLIENT_TOKENS,
    SAMPLE_CONFIG,
    SAMPLE_DEPLOYMENT_ID,
    SAMPLE_MANIFEST,
    ControllerApp,
    DeferredExecutor,
    FakeCoreV1,
    FakeMetricsV1,
    FakeRegistry,
    FakeRepoFetcher,
    InlineExecutor,
    RecordingGit,
    RecordingReclaimClient,
    VirtualClock,
    _api_exception,
    build_controller_app,
    fake_secret_catalog,
    git_checkout,
    make_context,
    make_store,
    now,
    read_back_pod,
    sample_digest,
    sample_settings,
    seed_pod,
    seed_secret_catalog,
    seed_worker_status,
    session_entry,
    session_view,
    storage_aligned_config,
    write_corrupt_env,
    write_env,
    write_session_registry,
)
from kubecoder_controller.watch import WatchLoop

# Re-exported so every existing ``from .conftest import …`` keeps resolving after the move into
# ``kubecoder_controller.testing``. Listed in ``__all__`` so the re-exports are not flagged unused.
__all__ = [
    "CATALOG_SECRET_NAME",
    "LEAD",
    "PLACEMENT_NODE_LABELS",
    "SAMPLE_CATALOG_KEYS",
    "SAMPLE_CLIENT_TOKENS",
    "SAMPLE_CONFIG",
    "SAMPLE_DEPLOYMENT_ID",
    "SAMPLE_MANIFEST",
    "SLOW",
    "ControllerApp",
    "CountingCoreV1",
    "DeferredExecutor",
    "FakeCoreV1",
    "FakeMetricsV1",
    "FakeRegistry",
    "FakeRepoFetcher",
    "InlineExecutor",
    "MovingStore",
    "RecordingFleetHub",
    "RecordingGit",
    "RecordingReclaimClient",
    "SlowReadStore",
    "UnreadableSecretCoreV1",
    "VirtualClock",
    "_api_exception",
    "build_controller_app",
    "drive_sse",
    "fake_secret_catalog",
    "git_checkout",
    "make_context",
    "make_store",
    "now",
    "race",
    "read_back_pod",
    "sample_digest",
    "sample_settings",
    "seed_pod",
    "seed_secret_catalog",
    "seed_worker_status",
    "session_entry",
    "session_view",
    "storage_aligned_config",
    "tls_refusal",
    "write_corrupt_env",
    "write_env",
    "write_session_registry",
]

# --- a certificate checked by OpenSSL ----------------------------------------------------


def tls_refusal(directory: Path, shown: bytes, *, trusted: bytes, host: str) -> int | None:
    """Open ``host`` over a real TLS connection, on loopback, as a client that trusts ``trusted``
    alone and checks in OpenSSL's strict mode. ``shown`` is what the server has: its certificate,
    the ones above it and its key, all PEM. ``None`` where the connection is taken, else OpenSSL's
    code for why the certificate is refused (``X509_V_ERR_*``)."""
    server_file = directory / "server.pem"
    server_file.write_bytes(shown)
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(server_file)
    client = ssl.create_default_context(cadata=trusted.decode())
    client.verify_flags |= ssl.VERIFY_X509_STRICT

    with socket.create_server(("127.0.0.1", 0)) as listener:

        def serve() -> None:
            connection, _ = listener.accept()
            # A client that refuses the certificate breaks the connection off.
            with connection, suppress(OSError):
                with server.wrap_socket(connection, server_side=True) as tls:
                    tls.sendall(b"taken")

        thread = threading.Thread(target=serve, name="tls-server")
        thread.start()
        try:
            with socket.create_connection(listener.getsockname(), timeout=10) as connection:
                with client.wrap_socket(connection, server_hostname=host) as tls:
                    assert tls.recv(5) == b"taken"
        except ssl.SSLCertVerificationError as exc:
            return exc.verify_code
        finally:
            thread.join(timeout=10)
            assert not thread.is_alive(), "the TLS server did not finish"
    return None


# --- the store-race harness (slice 082) ------------------------------------------------
# ONE copy, shared by every test that races a read-modify-write against the store's per-env lock
# (test_metadata.py's mutator races, test_pod_alive.py's marker stamp). A subtle threading harness
# is exactly the thing not to have two of.

SLOW = 0.3  # the slow reader's pause — long enough for the racer to complete inside it
LEAD = 0.05  # the slow mutator's head start, so the racer runs inside its read-modify-write


class SlowReadStore(MetadataStore):
    """A store that holds a mutator open inside its read-modify-write — by clock (``read_delay``) or
    by rendezvous (``read_hook``), both keyed by calling thread so the racing thread stays fast.

    ``read_delay`` never *waits on the other thread*: a mutator holds the env lock across its whole
    read-modify-write, so a read that blocked until the racer finished would deadlock against the
    lock. A plain sleep instead widens the read→write window — on an **unserialised** store the
    racer slips in and its update is lost (the test fails); on the **serialised** one the racer
    simply blocks on the lock and then reads the fresh record (the test passes). Both terminate.

    ``read_hook`` runs a callback after the read, still inside that lock, and *may* block on the
    racer — but only when the racer mutates a **different** env. On the same env that block is the
    deadlock above; across envs it is the direct proof that the lock is per-env, and a store that
    made it deadlock is the global-lock failure the caller's bounded wait reports."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.read_delay: dict[str, float] = {}  # thread name -> seconds to pause after the read
        self.read_hook: dict[str, Callable[[], None]] = {}  # thread name -> run after the read

    def read(self, env_id: str) -> EnvMetadata | None:
        meta = super().read(env_id)
        name = threading.current_thread().name
        time.sleep(self.read_delay.get(name, 0.0))
        hook = self.read_hook.get(name)
        if hook is not None:
            hook()
        return meta


def race(slow: Callable[[], object], fast: Callable[[], object]) -> None:
    """Start ``slow`` (whose read pauses or parks — seed ``SlowReadStore.read_delay`` or
    ``read_hook`` under ``"slow-mutator"``), let it get inside its read-modify-write, then run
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


class MovingStore(MetadataStore):
    """A store that lets the world move **under a decision**, deterministically and on one thread.

    The watch-thread deciders — the pod-alive stamp, the last-Ready restart watermark's stamp and
    the departure detector — each read the record, take a network round trip, and then re-read
    *inside* the store lock before they write, because the record is mutable for the whole flight.
    ``arm(op)`` makes exactly that happen: the next ``read`` hands the caller the record it asked
    for and then records ``op`` on it, so the in-lock re-read sees a different op instance (and a
    cleared marker) — the ``/stop`` → ``/start`` or the operator's Stop landing mid-read. ONE copy,
    shared by all of them (the threading races in those files prove the same thing under real
    concurrency; this is the cheap, deterministic twin used where the *declined* path's observable
    behaviour — its log line — is what is under test)."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self._armed: EnvOp | None = None

    def arm(self, op: EnvOp) -> None:
        self._armed = op

    def read(self, env_id: str) -> EnvMetadata | None:
        meta = super().read(env_id)
        if self._armed is not None:
            op, self._armed = self._armed, None  # exactly once — set_op reads the record itself
            self.set_op(env_id, op)
        return meta


class RecordingFleetHub(FleetStreamHub):
    """The real fleet hub, plus a log of everything the reconciler pushed onto it. ONE copy, shared
    by every test that asserts on what reached the stream's subscribers (the stuck-env pass, the
    departure detector, the upgrade roll). Pass it to ``make_context(fleet_hub=…)`` to record what
    the *composed* hook publishes.

    A subclass rather than a stand-in, so the two logs can be told apart: ``handed`` is every
    projection the reconciler passed in, ``published`` the subset the real change gate let through —
    that is, the frames a subscriber receives. ``session_sets`` is the same pair collapsed for the
    session channel (slice 189): only what its own gate let through, since a set handed over
    unchanged is the whole point of having a second gate."""

    def __init__(self, root: Path) -> None:
        super().__init__(NotificationCursorStore(root))
        self.handed: list[Environment] = []
        self.published: list[Environment] = []
        self.forgotten: list[str] = []
        self.notifications: list[tuple[str, str]] = []
        self.session_sets: list[tuple[str, list[str]]] = []

    def publish(self, env_id: str, env: Environment) -> None:
        self.handed.append(env)
        super().publish(env_id, env)
        # The gate stores exactly what it let through, so this identity is "a frame went out".
        if self._last.get(env_id) is env:
            self.published.append(env)

    def publish_sessions(self, env_id: str, sessions: Sequence[SessionView]) -> None:
        before = self._last_sessions.get(env_id)
        super().publish_sessions(env_id, sessions)
        # The gate stores exactly what it let through, so a new object there is "a frame went out".
        after = self._last_sessions[env_id]
        if after is not before:
            self.session_sets.append((env_id, [s.name for s in after]))

    def forget(self, env_id: str) -> None:
        self.forgotten.append(env_id)
        super().forget(env_id)

    def publish_notification(self, env_id: str, message: str) -> None:
        self.notifications.append((env_id, message))
        super().publish_notification(env_id, message)

    def errored(self) -> set[str]:
        """The envs whose published projection reached ``error`` — the successor of "which envs did
        the controller announce an ``environment.error`` for"."""
        return {env.env_id for env in self.published if env.status is EnvStatus.error}

    def transitions(self, env_id: str) -> list[EnvStatus]:
        """The statuses this env's published projections passed through, consecutive repeats
        collapsed. The controller ships no typed events any more, so a status a client would render
        as a lifecycle moment is one it watched the env ARRIVE at — which is what this list is."""
        seen: list[EnvStatus] = []
        for env in self.published:
            if env.env_id == env_id and (not seen or seen[-1] is not env.status):
                seen.append(env.status)
        return seen


class CountingCoreV1(FakeCoreV1):
    """A fake apiserver that counts imperative pod reads. ONE copy, shared by the features whose
    read economy is a requirement, not a nicety — each takes a *confirming read* on the watch thread
    and must not take it in the steady state: the pod-alive marker's stamp (an already-stamped env
    never reaches the apiserver again), the last-Ready restart watermark's stamp (an env sitting
    Ready at the recorded position reaches neither the apiserver nor the disk) and the departure
    detector (an unmarked or already-errored env issues no read at all)."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.pod_reads = 0

    def read_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
        self.pod_reads += 1
        return super().read_namespaced_pod(name, _ns, **_kw)


class ParkedWatch:
    """A ``kubernetes.watch.Watch`` stand-in whose stream parks on the loop's own stop event.

    The real ``Watch`` raises on its first call against ``FakeCoreV1``, which drops the thread into
    the retry backoff (``watch.py``); ``WatchLoop.stop()`` sets a flag and joins nothing, so that
    thread outlives the stop and its reconnect then replays ``on_change`` for every known env —
    onto an event loop the test has already closed. Parking instead keeps the thread alive (so
    liveness assertions still read a running watch) without ever re-freshening the activity clock,
    and wakes it the moment ``stop()`` sets the event, with the stop flag already set so it exits
    without a replay."""

    def __init__(self, stop: threading.Event) -> None:
        self._stop = stop

    def stream(self, _list_fn: Callable[..., Any], _namespace: str, **_kwargs: Any) -> Any:
        # Untimed on purpose: a ceiling that fired would end the stream cleanly, and ``_run``
        # (``watch.py``) then takes the reconnect path — a full replay through every ``on_change``
        # plus a re-seeded freshness clock, the two things this park exists to suppress. What
        # bounds the teardown is ``parked_watch``'s asserted join, not a wait here.
        self._stop.wait()
        return
        yield  # pragma: no cover — make this a generator

    def stop(self) -> None:
        return


@contextmanager
def parked_watch(watch: WatchLoop) -> Iterator[WatchLoop]:
    """Park ``watch``'s threads on its stop event, and stop + JOIN them on the way out.

    ONE copy, shared by every test that starts a real ``WatchLoop`` over the fake apiserver —
    directly or through the app lifespan (which starts and stops it for you). Wrap the ``start()``
    and no watch thread outlives the block. The join is bounded and asserted: a teardown that can
    hang is worse than the noise it removes."""
    watch._watch_factory = lambda: ParkedWatch(watch._stop)
    try:
        yield watch
    finally:
        watch.stop()
        for thread in [*watch._threads, watch._watchdog]:
            if thread is None:
                continue
            thread.join(timeout=5.0)
            assert not thread.is_alive(), f"{thread.name} outlived the watch stop"


# --- the watch-thread guard (slice 184) -------------------------------------------------
# The invariant every ``WatchLoop.start()`` site in this suite owes: no watch thread outlives the
# test that started it. A survivor sleeps past ``stop()`` in ``watch.py``'s except path and then
# replays ``on_change`` for every known env — onto an event loop the test has already closed. The
# guard below enforces the invariant rather than the code shape (operator ruling 2026-08-10), so a
# site that starts a real loop by another correct idiom keeps passing.

# The threads ``WatchLoop.start()`` spawns (``watch.py``), matched exactly. What the exact
# set keeps out is the suite's test-local threads named ``watch`` (``test_pod_alive``,
# ``test_departure``) and the pooled AnyIO / ``ThreadPoolExecutor`` workers the process carries,
# which legitimately outlive a single test — a prefix match or a whole-process diff would fail on
# those. A test-local thread that borrows one of these names (``test_watch.py`` starts a
# ``watch-pods``) is NOT kept out by the name set and is judged like every other: it passes because
# its own test joins it, so it is finished before the diff below is taken.
WATCH_THREAD_NAMES = frozenset(
    {"watch-pods", "watch-services", "watch-own-service", "watch-watchdog"}
)

# Bounds the join of a doomed thread (below), so one that never exits fails fast and loudly
# instead of stalling the suite. It is never a grace period for a thread that could still be
# working: those are judged the instant the test ends.
WATCH_THREAD_JOIN_SECONDS = 5.0


def live_watch_threads() -> set[threading.Thread]:
    """The ``WatchLoop`` threads alive right now, as objects. Thread names are global and the suite
    reuses them, so a leak is attributed by diffing identities across one test, never by name."""
    return {t for t in threading.enumerate() if t.name in WATCH_THREAD_NAMES}


def assert_no_watch_thread_leaked(
    before: set[threading.Thread], *, doomed: Collection[threading.Thread] = ()
) -> None:
    """Fail if a ``WatchLoop`` thread started since the ``before`` snapshot is still running.

    Only the ``doomed`` threads are joined first. Everything else is judged the instant the test
    ends, with no grace window — a window is not a gentler form of this check but a hole in it: the
    canonical leak (``stop()`` without a join) sits in ``watch.py``'s retry backoff and replays
    ``on_change`` when it expires, so a window of any width lets a test whose body ran that long
    hand its live threads to the next test and pass."""
    # Every doomed thread, not only the listed ones: a thread leaves ``threading.enumerate()``
    # just before ``is_alive()`` turns false.
    for thread in doomed:
        thread.join(timeout=WATCH_THREAD_JOIN_SECONDS)
    leaked = live_watch_threads() - before
    alive = sorted(t.name for t in leaked if t.is_alive())
    assert not alive, (
        f"watch thread(s) {', '.join(alive)} outlived this test — wrap the WatchLoop.start() in "
        "parked_watch() so the block stops and joins them"
    )


@contextmanager
def watch_thread_leak_guard() -> Iterator[None]:
    """The guard's whole body, as a context manager so tests can drive it; the autouse fixture
    below wraps this and adds nothing.

    A teardown sample alone cannot separate a leak from a site that pre-arms the stop flag
    (``stop()`` before ``start()``): that site spawns every thread too — ``start()`` has no
    early return on the flag — and joins none of them. Intercepting ``start()`` separates them
    exactly. Threads from a start whose flag was already set never open a stream (``_run`` returns
    at its first flag check, ``_watchdog_loop``'s wait returns at once), so they cannot replay and
    are joined rather than raced; every other thread is judged with no grace."""
    doomed: list[threading.Thread] = []
    real_start = WatchLoop.start

    def recording_start(loop: WatchLoop) -> None:
        pre_armed = loop._stop.is_set()
        real_start(loop)
        if pre_armed:
            doomed.extend(t for t in [*loop._threads, loop._watchdog] if t is not None)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(WatchLoop, "start", recording_start)
        before = live_watch_threads()
        try:
            yield
        finally:
            assert_no_watch_thread_leaked(before, doomed=doomed)


@pytest.fixture(autouse=True)
def no_watch_thread_outlives_the_test() -> Iterator[None]:
    """Check every test in the suite against the invariant, so a leak fails the test that made it
    instead of surfacing as noise or a flake in an innocent later one."""
    with watch_thread_leak_guard():
        yield


class UnreadableSecretCoreV1(FakeCoreV1):
    """A fake apiserver whose Secret reads fail with a NON-404 (what a real one returns under an
    outage, an RBAC loss or a timeout — a 404 is merely *absent*). ONE copy, shared by every caller
    of ``auth.read_control_token``: the reader is fail-closed, so each of the five control-token
    call sites has to answer for an unreadable Secret, not just a missing one."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.secret_reads: list[str] = []

    def read_namespaced_secret(self, name: str, _ns: str, **_kw: Any) -> Any:
        self.secret_reads.append(name)
        raise _api_exception(503, body=f'Secret "{name}" is unreadable')


# The optional Samba /work sidecar config block (slice 069, D139). Kept OUT of SAMPLE_CONFIG on
# purpose (plan §1a): samba is always-on when present, so folding it into the shared fixture would
# grow every composed pod a sidecar + a Service port and break the port-less→no-Service tests.
# Samba tests opt in by merging {**SAMPLE_CONFIG, "samba": SAMBA_CONFIG_BLOCK}. camelCase keys match
# the chart-delivered config; resources is limits-only (the composer books the memory request at 0
# when it composes the sidecar — D124).
SAMBA_CONFIG_BLOCK: dict[str, Any] = {
    "image": "registry:5000/kubecoder-samba:latest",
    "configMap": "kubecoder-samba-config",
    "credentialSecret": "kubecoder-samba-credential",
    "resources": {"limits": {"memory": "256Mi"}},
}

# A catalog service declaring ``secrets`` (slice 135) — the only shape that carries BOTH a secret
# declaration and a ``dataPath``, which is what makes the drop's two halves (no sidecar, no
# ``sidecars/<service>``) observable at once. Kept OUT of SAMPLE_CONFIG on purpose, mirroring the
# block above: tests opt in by adding it to the services catalog and naming it in a manifest.
# ``github-rw`` is a SAMPLE_CATALOG_KEYS member, so the entry resolves against the default fake
# catalog; a test drives the drop by declaring a key the catalog does not hold. The catalog's own
# ``env`` is present so the composed order (declared env first, injected secretKeyRefs after) is
# assertable.
SECRET_SERVICE_BLOCK: dict[str, Any] = {
    "container": {
        "name": "gitproxy",
        "image": "registry:5000/gitproxy:latest",
        "env": [{"name": "GIT_USERNAME", "value": "x-access-token"}],
        "resources": {"limits": {"memory": "256Mi"}},
    },
    "dataPath": "/var/lib/gitproxy",
    "ports": [{"port": 6061, "type": "http"}],
    "secrets": {"GITHUB_TOKEN": "github-rw"},
}

# The optional image-builder config block (slice 140). Kept OUT of SAMPLE_CONFIG for the same reason
# as SAMBA_CONFIG_BLOCK — but note the switch is TWO keys here, so this block alone changes no
# composed pod: a manifest must also set ``imageBuilder: true``. Tests opt in by merging
# {**SAMPLE_CONFIG, "kaniko": IMAGE_BUILDER_CONFIG_BLOCK} AND setting the manifest key. The flag
# list is the production seven the chart delivers, so the composed daemon argv is assertable at the
# literals two other repos must agree on; resources is limits-only (D124).
IMAGE_BUILDER_CONFIG_BLOCK: dict[str, Any] = {
    "image": "registry.gitlab.com/gitlab-ci-utils/container-images/kaniko:debug",
    "resources": {"limits": {"memory": "4Gi"}},
    "executorFlags": [
        "--insecure",
        "--insecure-registry=registry:5000",
        "--skip-tls-verify",
        "--cleanup",
        "--snapshot-mode=redo",
        "--use-new-run",
        "--compressed-caching=false",
    ],
}


# The SSH transport config block (slice 170). Kept OUT of SAMPLE_CONFIG for the same reason as
# SAMBA_CONFIG_BLOCK: an enabled sshd composes into every env pod and gives a port-less env a
# Service, which would break the port-less→no-Service tests. Tests opt in by merging
# {**SAMPLE_CONFIG, "sshd": SSHD_CONFIG_BLOCK}. ``stepCa`` carries neither the root certificate
# (KUBECODER_STEP_CA_ROOT names the file the deployment mounts) nor the provisioner password
# (KUBECODER_STEP_CA_PROVISIONER_PASSWORD) — a config carrying the stepCa block therefore needs
# both env vars, the root naming a readable file, or load_config refuses.
SSHD_CONFIG_BLOCK: dict[str, Any] = {
    "enabled": True,
    "authorizedKeys": ["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAsample pvginkel"],
    "stepCa": {"caUrl": "https://ca.home", "provisioner": "kubecoder-jwk"},
}


@pytest.fixture
def config() -> ControllerConfig:
    return ControllerConfig.model_validate(SAMPLE_CONFIG)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return sample_settings(tmp_path)


@pytest.fixture
def metadata_store(tmp_path: Path) -> MetadataStore:
    return MetadataStore(tmp_path / "zfs")


# --- the SSE-route harness (slice 164) --------------------------------------------------
# ONE copy, shared by every test that reads a route which never ends. Neither httpx's
# ``ASGITransport`` nor Starlette's ``TestClient`` can: both buffer a response by awaiting the ASGI
# app to completion, so a stream with no last frame hangs them. This drives the app's ASGI
# interface directly, collects ``want`` body chunks, and then delivers ``http.disconnect`` — the
# real departure path, so a route's teardown runs exactly as it does behind uvicorn.


async def drive_sse(
    app: Any,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    want: int = 1,
    on_frame: Callable[[int], None] | None = None,
    on_open: Callable[[], None] | None = None,
) -> tuple[int, dict[str, str], list[bytes]]:
    """Drive ``app``'s ``GET path`` and return ``(status, headers, frames)``. ``on_frame`` is called
    with each frame's 1-based index as it arrives (publish the next change from it). A non-streaming
    answer — a problem+json refusal — comes back through the same call, one frame long.

    ``on_open`` is called once the response has started, which is after the route attached its
    subscriber: it is how a stream that opens with NO frame of its own (the fleet stream) is given
    its first change to carry."""
    disconnected = asyncio.Event()
    status: list[int] = []
    out_headers: dict[str, str] = {}
    frames: list[bytes] = []

    async def receive() -> dict[str, Any]:
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            status.append(message["status"])
            out_headers.update({k.decode(): v.decode() for k, v in message["headers"]})
            if on_open is not None:
                on_open()
        elif message["type"] == "http.response.body":
            body = message.get("body", b"")
            if not body:
                return
            frames.append(body)
            if len(frames) >= want:
                disconnected.set()
            elif on_frame is not None:
                on_frame(len(frames))

    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
            "scheme": "http",
            "server": ("testserver", 80),
            "client": ("127.0.0.1", 123),
            "root_path": "",
        },
        receive,
        send,
    )
    return status[0], out_headers, frames
