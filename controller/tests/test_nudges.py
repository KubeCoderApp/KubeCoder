"""The headless-response nudge (slice 234): a pending note's watch, its nudge, its delivery, its
drop and its re-arm at boot, and the notes the headless send and response routes take for a caller
that is nudged instead of waiting.

Every env's worker sits behind one ``httpx.MockTransport``, found by pod IP: the driven env's
headless send and response stream and the orchestrator env's inbox. The service runs over a real
``SessionService`` and ``WorkerClient`` on that transport, so a watch meets the same pre-flight
(env status, pod IP, control token) and the same answer mapping a surface-① read does. Notes are
taken through the service, through the send and response routes served in-process over those same
workers, or written straight into the store where a previous controller left them. The lifecycle
routes that drop notes are ``test_api.py``'s, a timer's guarded stop is
``test_timer_scheduler.py``'s and the upgrade roll that keeps them is ``test_upgrade_roll.py``'s.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from kubecoder_controller.app import create_app
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.context import ControllerContext
from kubecoder_controller.live import LivePod
from kubecoder_controller.metadata import EnvOp, MetadataStore, PendingNudge
from kubecoder_controller.nudges import NudgeService
from kubecoder_controller.sessions import SessionService, open_response_stream
from kubecoder_controller.worker_client import WorkerClient

from .conftest import FakeCoreV1, make_context, parked_watch, write_env

A = "pvginkel-orch-000001"  # the orchestrator's env: its session `claude` is nudged
B = "pvginkel-work-000002"  # the driven env: its headless sessions are watched
C = "pvginkel-other-000003"
GONE = "pvginkel-gone-000009"  # no record
REPO = "pvginkel/KubeCoder"
TOKEN = "control-token"
AUTH = {"Authorization": "Bearer test-token"}
# What the fleet registration of A's interactive session `claude` sends.
CALLER = {"X-Kubecoder-Environment-Id": A, "X-Kubecoder-Session-Name": "claude"}


def text(env_id: str, session: str, turn: int | None) -> str:
    response = "a response" if turn is None else f"a response (turn {turn})"
    return (
        f"Headless session {session} on environment {env_id} has {response}. "
        "Fetch it with get_session_response."
    )


class Gate:
    """A point in a scripted response stream that holds until the test opens it."""

    def __init__(self) -> None:
        self.event = asyncio.Event()

    def open(self) -> None:
        self.event.set()


HANG = object()  # a stream item that never yields: the turn is still running

# One open of a response stream: its body items in order (bytes | Gate | HANG | Exception), or a
# whole non-200 answer, or a transport error.
Open = Sequence[Any] | httpx.Response | Exception


def result_frame(turn: int) -> bytes:
    return f"event: result\ndata: {json.dumps({'turn': turn, 'result': 'done'})}\n\n".encode()


def log_frame(line: str, offset: int) -> bytes:
    return f"event: log\ndata: {json.dumps({'line': line, 'offset': offset})}\n\n".encode()


INCOMPLETE = b'event: incomplete\ndata: "busy"\n\n'  # a bounded read's end, the turn running


def problem(status: int, type_: str) -> httpx.Response:
    body = json.dumps({"type": type_, "title": type_, "status": status}).encode()
    return httpx.Response(
        status, headers={"content-type": "application/problem+json"}, content=body
    )


# What a worker without the inbox route answers: Go's mux 404, not a problem.
BARE_404 = httpx.Response(
    404, headers={"content-type": "text/plain; charset=utf-8"}, content=b"404 page not found\n"
)


class Workers:
    """Every env's worker, found by pod IP."""

    def __init__(self) -> None:
        self.envs: dict[str, str] = {}  # pod IP → env id
        self.streams: dict[str, list[Open]] = {}  # headless session → its scripted opens
        # Every open of a response stream: (env id, session, waitMs, offset).
        self.opened: list[tuple[str, str, str | None, int | None]] = []
        self.answers: list[httpx.Response | Exception] = []  # inbox answers in turn, then 204
        self.inbox: list[tuple[str, str, dict[str, Any]]] = []  # every delivery attempt
        self.send_answers: list[httpx.Response] = []  # headless send answers in turn, then 202
        self.sends: list[tuple[str, str, str]] = []  # every headless send: (env id, name, message)
        self.on_send: Callable[[], None] = lambda: None  # runs as a send arrives

    async def handle(self, request: httpx.Request) -> httpx.Response:
        env_id = self.envs[request.url.host]
        parts = request.url.path.split("/")
        if request.method == "GET":  # /sessions/headless/{name}/response
            name = parts[3]
            offset = request.url.params.get("offset")
            self.opened.append(
                (env_id, name, request.url.params.get("waitMs"), int(offset) if offset else None)
            )
            script = self.streams.get(name, [])
            item: Open = script.pop(0) if script else [HANG]
            if isinstance(item, Exception):
                raise item
            if isinstance(item, httpx.Response):
                return item
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=_body(item)
            )
        if parts[2] == "headless":  # POST /sessions/headless/{name}/messages
            self.on_send()
            self.sends.append((env_id, parts[3], json.loads(request.content)["message"]))
            return self.send_answers.pop(0) if self.send_answers else httpx.Response(202)
        assert (request.method, parts[3]) == ("POST", "inbox"), request.url.path
        self.inbox.append((env_id, parts[2], json.loads(request.content)))
        answer = self.answers.pop(0) if self.answers else httpx.Response(204)
        if isinstance(answer, Exception):
            raise answer
        return answer


async def _body(items: Sequence[Any]) -> AsyncIterator[bytes]:
    for item in items:
        if isinstance(item, Exception):
            raise item
        if isinstance(item, Gate):
            await item.event.wait()
            continue
        if item is HANG:
            await asyncio.Event().wait()
        yield item


@dataclass
class Harness:
    context: ControllerContext
    core: FakeCoreV1
    workers: Workers
    client: httpx.AsyncClient
    sleeps: int = 0
    ips: list[str] = field(default_factory=list)

    def service(self) -> NudgeService:
        """A controller's nudge service over the harness's workers — a second call is the service
        of a controller restarted over the same share."""
        context = self.context
        worker = WorkerClient(self.client)
        sessions = SessionService(
            context.store, context.cache, context.k8s, worker, open_response_stream(self.client)
        )
        context.session_service = sessions
        return NudgeService(
            context.metadata_store,
            context.store,
            context.cache,
            context.k8s,
            sessions,
            worker,
            sleep=self._sleep,
        )

    def api(self) -> httpx.AsyncClient:
        """Surface ① over the harness's workers, served in-process on the test's own loop, where
        the notes its routes take are followed."""
        self.context.nudges = self.service()
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(self.context)),
            base_url="http://controller",
            headers=AUTH,
        )

    async def _sleep(self, _seconds: float) -> None:
        self.sleeps += 1
        await asyncio.sleep(0)

    def add_env(self, env_id: str, *, running: bool = True) -> None:
        write_env(self.context.metadata_store, env_id, REPO, op=EnvOp.start)
        if running:
            self.bring_up(env_id)

    def bring_up(self, env_id: str) -> None:
        pod_ip = f"10.0.0.{len(self.ips) + 1}"
        self.ips.append(pod_ip)
        self.context.cache.set_pod(
            env_id, LivePod(phase="Running", ready=True, node_name="n", pod_ip=pod_ip)
        )
        self.core.secrets[f"{env_id}-control"] = SimpleNamespace(
            data={"controlToken": base64.b64encode(TOKEN.encode()).decode()}
        )
        self.workers.envs[pod_ip] = env_id

    def take_down(self, env_id: str) -> None:
        """The env's pod is gone and its record still says start: it reads `starting`."""
        self.context.cache.set_pod(env_id, None)

    def notes(self, env_id: str) -> list[PendingNudge]:
        meta = self.context.metadata_store.read(env_id)
        assert meta is not None
        return meta.nudges

    def delivered(self) -> list[tuple[str, str, str]]:
        return [(env, session, body["message"]) for env, session, body in self.workers.inbox]


def _harness(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> Harness:
    core = FakeCoreV1()
    context = make_context(config, settings, metadata_store, core_v1=core)
    workers = Workers()
    client = httpx.AsyncClient(transport=httpx.MockTransport(workers.handle))
    return Harness(context, core, workers, client)


async def _until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.005)


# --- the watch and the nudge -----------------------------------------------------------------


def test_the_turns_result_nudges_the_session_with_its_turn(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    h = _harness(config, settings, metadata_store)
    h.add_env(A)
    h.add_env(B)
    gate = Gate()
    h.workers.streams["claude-1"] = [[log_frame("working", 12), gate, result_frame(3)]]
    nudges = h.service()

    async def scenario() -> None:
        await nudges.take(A, "claude", B, "claude-1")
        await _until(lambda: bool(h.workers.opened))
        await asyncio.sleep(0.05)
        assert h.workers.inbox == []  # still running: nothing is said
        assert [(n.session, n.headless_env_id, n.headless_session) for n in h.notes(A)] == [
            ("claude", B, "claude-1")
        ]
        gate.open()
        await _until(lambda: not h.notes(A))

    asyncio.run(scenario())

    # Read the way get_session_response reads it, with no bound on the wait.
    assert h.workers.opened == [(B, "claude-1", None, None)]
    assert h.delivered() == [(A, "claude", text(B, "claude-1", 3))]


@pytest.mark.parametrize(
    "refusal",
    ["session-unknown", "environment-not-running", "environment-unknown", "worker-failure"],
)
def test_any_refusal_but_unreachable_nudges_without_a_turn(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, refusal: str
) -> None:
    h = _harness(config, settings, metadata_store)
    h.add_env(A)
    h.add_env(B)
    env_id = B
    if refusal == "session-unknown":
        h.workers.streams["claude-1"] = [problem(404, "not-found")]
    elif refusal == "environment-not-running":
        h.take_down(B)
    elif refusal == "environment-unknown":
        env_id = GONE
    else:
        h.workers.streams["claude-1"] = [problem(500, "internal")]
    nudges = h.service()

    async def scenario() -> None:
        await nudges.take(A, "claude", env_id, "claude-1")
        await _until(lambda: not h.notes(A))

    asyncio.run(scenario())

    assert h.delivered() == [(A, "claude", text(env_id, "claude-1", None))]


def test_an_unreachable_worker_keeps_the_watch(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # 502 worker-unreachable is "ask again", from the pre-flight (no pod IP yet) and from the
    # worker itself alike.
    h = _harness(config, settings, metadata_store)
    h.add_env(A)
    h.add_env(B, running=False)
    h.context.cache.set_pod(B, LivePod(phase="Running", ready=True, node_name="n", pod_ip=None))
    h.workers.streams["claude-1"] = [
        httpx.ConnectError("connection refused"),
        httpx.ConnectError("connection refused"),
        [result_frame(4)],
    ]
    nudges = h.service()

    async def scenario() -> None:
        await nudges.take(A, "claude", B, "claude-1")
        await _until(lambda: h.sleeps >= 3)
        assert h.workers.opened == []
        h.bring_up(B)
        await _until(lambda: not h.notes(A))

    asyncio.run(scenario())

    assert len(h.workers.opened) == 3
    assert h.delivered() == [(A, "claude", text(B, "claude-1", 4))]


def test_a_stream_that_ends_short_is_read_again_past_the_lines_read(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    h = _harness(config, settings, metadata_store)
    h.add_env(A)
    h.add_env(B)
    h.workers.streams["claude-1"] = [
        [log_frame("one", 12)],
        [log_frame("two", 30), httpx.ReadTimeout("quiet")],
        [log_frame("three", 44), result_frame(2)],
    ]
    nudges = h.service()

    async def scenario() -> None:
        await nudges.take(A, "claude", B, "claude-1")
        await _until(lambda: not h.notes(A))

    asyncio.run(scenario())

    assert [offset for *_rest, offset in h.workers.opened] == [None, 12, 30]
    assert h.delivered() == [(A, "claude", text(B, "claude-1", 2))]


def test_a_session_ended_mid_turn_nudges_at_the_next_read(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Ending a session closes its open streams with no terminal frame; the next read answers 404.
    h = _harness(config, settings, metadata_store)
    h.add_env(A)
    h.add_env(B)
    h.workers.streams["claude-1"] = [[log_frame("one", 12)], problem(404, "not-found")]
    nudges = h.service()

    async def scenario() -> None:
        await nudges.take(A, "claude", B, "claude-1")
        await _until(lambda: not h.notes(A))

    asyncio.run(scenario())

    assert len(h.workers.opened) == 2
    assert h.delivered() == [(A, "claude", text(B, "claude-1", None))]


# --- taking a note ---------------------------------------------------------------------------


def test_one_note_per_watch_yields_one_nudge_per_result(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    h = _harness(config, settings, metadata_store)
    h.add_env(A)
    h.add_env(B)
    first, second = Gate(), Gate()
    h.workers.streams["claude-1"] = [[first, result_frame(1)]]
    h.workers.streams["claude-2"] = [[second, result_frame(7)]]
    nudges = h.service()

    async def scenario() -> None:
        await nudges.take(A, "claude", B, "claude-1")
        await nudges.take(A, "claude", B, "claude-1")
        await nudges.take(A, "claude", B, "claude-2")
        assert [n.headless_session for n in h.notes(A)] == ["claude-1", "claude-2"]
        first.open()
        second.open()
        await _until(lambda: not h.notes(A))

    asyncio.run(scenario())

    assert len(h.workers.opened) == 2
    assert sorted(h.delivered()) == [
        (A, "claude", text(B, "claude-1", 1)),
        (A, "claude", text(B, "claude-2", 7)),
    ]


def test_a_note_needs_its_environments_record(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    h = _harness(config, settings, metadata_store)
    h.add_env(B)
    nudges = h.service()

    with pytest.raises(KeyError):
        asyncio.run(nudges.take(GONE, "claude", B, "claude-1"))
    assert h.workers.opened == []


# --- delivery --------------------------------------------------------------------------------


def test_delivery_is_retried_until_the_session_takes_it(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The orchestrator's env is coming back up (a restart, an upgrade roll): no delivery is tried
    # until it runs. Then its session is not restored yet, a previous deployment's worker has no
    # inbox route, and the worker does not answer — each retried.
    h = _harness(config, settings, metadata_store)
    h.add_env(A, running=False)
    h.add_env(B)
    h.workers.streams["claude-1"] = [[result_frame(5)]]
    h.workers.answers = [
        problem(503, "session-unavailable"),
        BARE_404,
        httpx.ConnectError("connection refused"),
    ]
    nudges = h.service()

    async def scenario() -> None:
        await nudges.take(A, "claude", B, "claude-1")
        await _until(lambda: h.sleeps >= 3)
        assert h.workers.inbox == []
        h.bring_up(A)
        await _until(lambda: not h.notes(A))

    asyncio.run(scenario())

    assert h.delivered() == [(A, "claude", text(B, "claude-1", 5))] * 4


@pytest.mark.parametrize(
    "refusal", [problem(404, "not-found"), problem(409, "conflict")], ids=["gone", "headless"]
)
def test_a_session_that_refuses_the_nudge_drops_it(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    refusal: httpx.Response,
) -> None:
    h = _harness(config, settings, metadata_store)
    h.add_env(A)
    h.add_env(B)
    h.workers.streams["claude-1"] = [[result_frame(5)]]
    h.workers.answers = [refusal]
    nudges = h.service()

    async def scenario() -> None:
        await nudges.take(A, "claude", B, "claude-1")
        await _until(lambda: not h.notes(A))
        await asyncio.sleep(0.05)

    asyncio.run(scenario())

    assert len(h.workers.inbox) == 1


# --- dropped with its environment ------------------------------------------------------------


def test_drop_removes_only_that_environments_notes_and_stops_their_watches(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    h = _harness(config, settings, metadata_store)
    h.add_env(A)
    h.add_env(B)
    h.add_env(C)
    gate = Gate()
    for name in ("claude-1", "claude-2", "claude-3"):
        h.workers.streams[name] = [[gate, result_frame(1)]]
    nudges = h.service()

    async def scenario() -> None:
        await nudges.take(A, "claude", B, "claude-1")
        await nudges.take(A, "claude-2", B, "claude-2")
        await nudges.take(C, "claude", B, "claude-3")
        await _until(lambda: len(h.workers.opened) == 3)
        await nudges.drop(A)
        assert h.notes(A) == []
        assert [n.headless_session for n in h.notes(C)] == ["claude-3"]
        gate.open()
        await _until(lambda: not h.notes(C))
        await asyncio.sleep(0.05)

    asyncio.run(scenario())

    assert h.delivered() == [(C, "claude", text(B, "claude-3", 1))]


# --- durable ---------------------------------------------------------------------------------


def test_a_controller_restart_rearms_the_note_and_the_turns_nudge_arrives(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    h = _harness(config, settings, metadata_store)
    h.add_env(A)
    h.add_env(B)
    h.workers.streams["claude-1"] = [[HANG], [log_frame("one", 12), result_frame(6)]]
    before = h.service()

    async def first_controller() -> None:
        await before.take(A, "claude", B, "claude-1")
        await _until(lambda: bool(h.workers.opened))
        await before.stop()

    asyncio.run(first_controller())
    assert [n.headless_session for n in h.notes(A)] == ["claude-1"]
    after = h.service()

    async def second_controller() -> None:
        await after.start()
        await _until(lambda: not h.notes(A))

    asyncio.run(second_controller())

    assert len(h.workers.opened) == 2
    assert h.delivered() == [(A, "claude", text(B, "claude-1", 6))]


def test_after_a_rollout_each_rearmed_note_fires_and_wakes_its_session(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The previous controller's note, on the share. The watched session died with its pod; the
    # orchestrator's env is being rolled and its session restored.
    h = _harness(config, settings, metadata_store)
    h.add_env(A, running=False)
    h.add_env(B)
    metadata_store.add_nudge(
        A, PendingNudge(id="n1", session="claude", headless_env_id=B, headless_session="claude-1")
    )
    h.workers.streams["claude-1"] = [problem(404, "not-found")]
    h.workers.answers = [problem(503, "session-unavailable")]
    nudges = h.service()

    async def scenario() -> None:
        await nudges.start()
        await _until(lambda: h.sleeps >= 2)
        h.bring_up(A)
        await _until(lambda: not h.notes(A))

    asyncio.run(scenario())

    assert h.delivered() == [(A, "claude", text(B, "claude-1", None))] * 2


def test_the_lifespan_rearms_the_stored_notes_and_leaves_them_stored_at_shutdown(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The orchestrator's env is stopped, so the re-armed note's nudge waits on its delivery.
    write_env(metadata_store, A, REPO, op=EnvOp.stop)
    note = PendingNudge(id="n1", session="claude", headless_env_id=GONE, headless_session="c-1")
    metadata_store.add_nudge(A, note)
    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())

    with parked_watch(context.watch), TestClient(create_app(context)):
        assert list(context.nudges._watches) == [(A, "n1")]

    assert context.nudges._watches == {}
    assert metadata_store.read(A).nudges == [note]


# --- the caller that is nudged instead of waiting: the send and response routes ---------------

SEND = f"/environments/{B}/sessions/headless/claude-1/messages"
RESPONSE = f"/environments/{B}/sessions/headless/claude-1/response"

# Callers that keep the wait: claude.ai names nothing, a headless turn no session, and an
# environment without a record is no caller in the fleet.
ANYONE_ELSE = {
    "claude.ai": {},
    "headless-turn": {"X-Kubecoder-Environment-Id": A, "X-Kubecoder-Session-Name": ""},
    "no-session-name": {"X-Kubecoder-Environment-Id": A},
    "no-environment-id": {"X-Kubecoder-Session-Name": "claude"},
    "environment-without-record": {
        "X-Kubecoder-Environment-Id": GONE,
        "X-Kubecoder-Session-Name": "claude",
    },
}


def _watches(h: Harness) -> list[tuple[str, str, str]]:
    return [(n.session, n.headless_env_id, n.headless_session) for n in h.notes(A)]


def test_an_accepted_send_takes_a_note_once_the_worker_took_it(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The send discards the previous turn's result; a note taken before it would fire on that one.
    h = _harness(config, settings, metadata_store)
    h.add_env(A)
    h.add_env(B)
    gate = Gate()
    h.workers.streams["claude-1"] = [[gate, result_frame(4)]]
    held_at_send: list[list[PendingNudge]] = []
    h.workers.on_send = lambda: held_at_send.append(h.notes(A))

    async def scenario() -> None:
        async with h.api() as api:
            resp = await api.post(SEND, json={"message": "go"}, headers=CALLER)
            assert resp.status_code == 202
            assert resp.headers["KubeCoder-Nudge"] == "pending"
            assert resp.content == b""
            assert _watches(h) == [("claude", B, "claude-1")]
            gate.open()
            await _until(lambda: not h.notes(A))

    asyncio.run(scenario())

    assert h.workers.sends == [(B, "claude-1", "go")]
    assert held_at_send == [[]]
    assert h.delivered() == [(A, "claude", text(B, "claude-1", 4))]


def test_a_refused_send_takes_no_note(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    h = _harness(config, settings, metadata_store)
    h.add_env(A)
    h.add_env(B)
    h.workers.send_answers = [problem(409, "session-busy")]

    async def scenario() -> httpx.Response:
        async with h.api() as api:
            return await api.post(SEND, json={"message": "go"}, headers=CALLER)

    resp = asyncio.run(scenario())

    assert (resp.status_code, resp.json()["type"]) == (409, "session-busy")
    assert "KubeCoder-Nudge" not in resp.headers
    assert h.notes(A) == []
    assert h.workers.opened == []


@pytest.mark.parametrize("caller", ANYONE_ELSE.values(), ids=ANYONE_ELSE.keys())
def test_anyone_elses_send_takes_no_note(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caller: dict[str, str],
) -> None:
    h = _harness(config, settings, metadata_store)
    h.add_env(A)
    h.add_env(B)

    async def scenario() -> httpx.Response:
        async with h.api() as api:
            return await api.post(SEND, json={"message": "go"}, headers=caller)

    resp = asyncio.run(scenario())

    assert resp.status_code == 202
    assert "KubeCoder-Nudge" not in resp.headers
    assert h.workers.sends == [(B, "claude-1", "go")]
    assert h.notes(A) == []
    assert h.workers.opened == []


def test_a_ready_response_is_answered_at_once_whatever_the_wait(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    h = _harness(config, settings, metadata_store)
    h.add_env(A)
    h.add_env(B)
    frames = log_frame("working", 12) + result_frame(3)
    h.workers.streams["claude-1"] = [[frames]]

    async def scenario() -> httpx.Response:
        async with h.api() as api:
            return await api.get(RESPONSE, params={"waitMs": 900000}, headers=CALLER)

    resp = asyncio.run(scenario())

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.content == frames
    assert "KubeCoder-Nudge" not in resp.headers
    assert h.workers.opened == [(B, "claude-1", "0", None)]
    assert h.notes(A) == []


@pytest.mark.parametrize("state", ["turn-running", "worker-unreachable", "no-pod-ip"])
def test_a_response_not_ready_takes_a_note_and_says_so_at_once(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, state: str
) -> None:
    # T's worker unreachable is not ready too — from the pre-flight and the worker alike: the
    # note's watch reads again.
    h = _harness(config, settings, metadata_store)
    h.add_env(A)
    gate = Gate()
    if state == "no-pod-ip":
        h.add_env(B, running=False)
        h.context.cache.set_pod(B, LivePod(phase="Running", ready=True, node_name="n", pod_ip=None))
        h.workers.streams["claude-1"] = [[gate, result_frame(5)]]
    else:
        h.add_env(B)
        first = [INCOMPLETE] if state == "turn-running" else httpx.ConnectError("refused")
        h.workers.streams["claude-1"] = [first, [gate, result_frame(5)]]

    async def scenario() -> httpx.Response:
        async with h.api() as api:
            resp = await api.get(RESPONSE, params={"waitMs": 900000}, headers=CALLER)
            assert _watches(h) == [("claude", B, "claude-1")]
            if state == "no-pod-ip":
                await _until(lambda: h.sleeps >= 1)
                h.bring_up(B)
            else:
                assert h.workers.opened[0] == (B, "claude-1", "0", None)
            await _until(lambda: len(h.workers.opened) == (1 if state == "no-pod-ip" else 2))
            gate.open()
            await _until(lambda: not h.notes(A))
            return resp

    resp = asyncio.run(scenario())

    assert resp.status_code == 200
    assert resp.headers["KubeCoder-Nudge"] == "pending"
    assert resp.content == b""
    assert h.delivered() == [(A, "claude", text(B, "claude-1", 5))]


def test_asking_again_takes_no_second_note(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # One result, one nudge: the send's note answers every later ask until the turn ends.
    h = _harness(config, settings, metadata_store)
    h.add_env(A)
    h.add_env(B)
    gate = Gate()
    h.workers.streams["claude-1"] = [[gate, result_frame(2)], [INCOMPLETE], [INCOMPLETE]]

    async def scenario() -> None:
        async with h.api() as api:
            await api.post(SEND, json={"message": "go"}, headers=CALLER)
            await _until(lambda: len(h.workers.opened) == 1)  # the send's note is watching
            for _ in range(2):
                resp = await api.get(RESPONSE, headers=CALLER)
                assert resp.headers["KubeCoder-Nudge"] == "pending"
            assert _watches(h) == [("claude", B, "claude-1")]
            gate.open()
            await _until(lambda: not h.notes(A))
            h.workers.streams["claude-1"] = [[result_frame(2)]]
            resp = await api.get(RESPONSE, headers=CALLER)
            assert "KubeCoder-Nudge" not in resp.headers
            assert resp.content == result_frame(2)

    asyncio.run(scenario())

    assert h.notes(A) == []
    assert h.delivered() == [(A, "claude", text(B, "claude-1", 2))]


@pytest.mark.parametrize(
    "refusal", ["session-unknown", "environment-not-running", "environment-unknown"]
)
def test_a_final_error_is_answered_as_it_is_to_anyone(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, refusal: str
) -> None:
    h = _harness(config, settings, metadata_store)
    h.add_env(A)
    h.add_env(B)
    path, expected = RESPONSE, (404, "not-found")
    if refusal == "session-unknown":
        h.workers.streams["claude-1"] = [problem(404, "not-found")]
    elif refusal == "environment-not-running":
        h.take_down(B)
        expected = (409, "conflict")
    else:
        path = RESPONSE.replace(B, GONE)

    async def scenario() -> httpx.Response:
        async with h.api() as api:
            return await api.get(path, headers=CALLER)

    resp = asyncio.run(scenario())

    assert (resp.status_code, resp.json()["type"]) == expected
    assert "KubeCoder-Nudge" not in resp.headers
    assert h.notes(A) == []


@pytest.mark.parametrize("caller", ANYONE_ELSE.values(), ids=ANYONE_ELSE.keys())
def test_anyone_else_keeps_the_wait(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caller: dict[str, str],
) -> None:
    h = _harness(config, settings, metadata_store)
    h.add_env(A)
    h.add_env(B)
    frames = log_frame("working", 12) + result_frame(3)
    h.workers.streams["claude-1"] = [[frames]]

    async def scenario() -> httpx.Response:
        async with h.api() as api:
            return await api.get(RESPONSE, params={"waitMs": 900000}, headers=caller)

    resp = asyncio.run(scenario())

    assert resp.status_code == 200
    assert resp.content == frames
    assert "KubeCoder-Nudge" not in resp.headers
    assert h.workers.opened == [(B, "claude-1", "900000", None)]
    assert h.notes(A) == []
