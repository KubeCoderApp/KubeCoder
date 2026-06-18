"""Shared fixtures + fakes for the bot tests.

The bot is a pure adapter, so its tests need no network: a fake Telegram client records
the messages/edits/answers the dispatcher emits, and a fake controller client returns
canned wire-contract objects (or raises :class:`ControllerError`) so refusal rendering and
the lifecycle flows are exercised without a controller.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from kubecoder_bot.config import Settings
from kubecoder_bot.controller_client import ControllerError
from kubecoder_bot.telegram import Button
from kubecoder_contracts import (
    Capabilities,
    ClaudeCodeCapability,
    CodeTunnelCapability,
    Endpoints,
    Environment,
    EnvironmentDeletedData,
    EnvStatus,
    EventEnvelope,
    EventType,
    GithubCapability,
    GithubLevel,
    Port,
    PortType,
    Problem,
    RepoItem,
    ScoredRepoItem,
    Storage,
    TunnelStatus,
)

CHAT_ID = 4242
OTHER_CHAT_ID = 9999


def make_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "bot_token": None,  # offline by default — no poller, no setMyCommands
        "controller_url": "http://controller:8080",
        "api_token": "api-token",
        "callback_secret": "cb-secret",
        "allowed_chat_ids": frozenset({CHAT_ID}),
    }
    base.update(overrides)
    return Settings(**base)


def make_env(
    env_id: str = "pvginkel-designassistant-a3efb1",
    repo: str = "pvginkel/DesignAssistant",
    status: EnvStatus = EnvStatus.running,
    *,
    ports: list[Port] | None = None,
    tunnel_state: str = "inactive",
) -> Environment:
    return Environment(
        env_id=env_id,
        repo=repo,
        ref="develop",
        profile="claude-dev",
        status=status,
        capabilities=Capabilities(
            claude_code=ClaudeCodeCapability(enabled=True, session_state="running"),
            code_tunnel=CodeTunnelCapability(enabled=True, state=tunnel_state),
            github=GithubCapability(level=GithubLevel.rw),
        ),
        ports=ports if ports is not None else [],
        endpoints=Endpoints(dns_name=f"{env_id}.home", loadBalancerIP="10.2.1.37"),
        memory_limit="8Gi",
        storage=Storage(env_folder=f"/zfs/{env_id}"),
        created_at=datetime(2026, 6, 16, 18, 24, 55, tzinfo=UTC),
        updated_at=datetime(2026, 6, 16, 18, 25, 40, tzinfo=UTC),
    )


def ready_env(env_id: str = "pvginkel-designassistant-a3efb1") -> Environment:
    return make_env(
        env_id,
        status=EnvStatus.running,
        ports=[
            Port(name="web", port=5000, type=PortType.http, url=f"http://{env_id}.home:5000")
        ],
    )


def event(type_: EventType, env: Environment) -> EventEnvelope:
    return EventEnvelope(
        id=f"evt-{env.env_id}-{type_.value}",
        type=type_,
        time=datetime(2026, 6, 16, 18, 25, 40, tzinfo=UTC),
        env_id=env.env_id,
        data=env,
    )


def deleted_event(env_id: str, repo: str, *, event_id: str = "evt-del") -> EventEnvelope:
    return EventEnvelope(
        id=event_id,
        type=EventType.deleted,
        time=datetime(2026, 6, 16, 18, 25, 40, tzinfo=UTC),
        env_id=env_id,
        data=EnvironmentDeletedData(env_id=env_id, repo=repo),
    )


def admission_error() -> ControllerError:
    problem = Problem(
        type="admission-blocked",
        title="Node at capacity",
        status=409,
        node="srvk8s4",
        runningEnvironments=5,
        maxEnvironments=5,
    )
    return ControllerError(409, problem)


def repo_item(repo: str) -> RepoItem:
    owner, name = repo.split("/")
    return RepoItem(repo=repo, namespace=owner, name=name)


def scored(repo: str, distance: int) -> ScoredRepoItem:
    owner, name = repo.split("/")
    return ScoredRepoItem(repo=repo, namespace=owner, name=name, distance=distance)


def message_update(text: str, *, chat_id: int = CHAT_ID, chat_type: str = "private") -> dict:
    return {"message": {"chat": {"id": chat_id, "type": chat_type}, "text": text}}


def callback_update(
    data: str, *, message_id: int = 50, chat_id: int = CHAT_ID, chat_type: str = "private"
) -> dict:
    return {
        "callback_query": {
            "id": "q-1",
            "data": data,
            "message": {"message_id": message_id, "chat": {"id": chat_id, "type": chat_type}},
        }
    }


class FakeTelegram:
    """Records every Telegram side effect; hands out monotonic message ids on send."""

    def __init__(self) -> None:
        self.sent: list[tuple[int, str, list[list[Button]]]] = []
        self.edited: list[tuple[int, int, str, list[list[Button]]]] = []
        self.answered: list[tuple[str, str | None]] = []
        self.commands: list[tuple[str, str]] | None = None
        # unified, ordered log of (text, buttons) so last_* reflects the true last action
        self.outbox: list[tuple[str, list[list[Button]]]] = []
        self._next_id = 100

    async def send_message(
        self, chat_id: int, text: str, buttons: list[list[Button]] | None = None
    ) -> int:
        self._next_id += 1
        self.sent.append((chat_id, text, buttons or []))
        self.outbox.append((text, buttons or []))
        return self._next_id

    async def edit_message_text(
        self, chat_id: int, message_id: int, text: str, buttons: list[list[Button]] | None = None
    ) -> None:
        self.edited.append((chat_id, message_id, text, buttons or []))
        self.outbox.append((text, buttons or []))

    async def answer_callback_query(self, query_id: str, text: str | None = None) -> None:
        self.answered.append((query_id, text))

    async def get_updates(self, offset: int | None = None, timeout: int = 50) -> list[dict]:
        return []

    async def set_my_commands(self, commands: list[tuple[str, str]]) -> None:
        self.commands = commands

    # convenience accessors for assertions ------------------------------------------------

    def last_text(self) -> str:
        return self.outbox[-1][0]

    def last_buttons(self) -> list[list[Button]]:
        return self.outbox[-1][1]

    def all_callback_data(self) -> list[str]:
        return [b.data for row in self.last_buttons() for b in row]


class FakeController:
    """Canned controller responses; per-method overrides + injectable errors."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.recents: list[RepoItem] = []
        self.matches: list[ScoredRepoItem] = []
        self.list_result: list[Environment] = []
        self.by_id: dict[str, Environment] = {}
        self.create_result: Environment | None = None
        self.tunnel: TunnelStatus | None = None
        self.capacity_view: Any = None
        self.delete_returns: Environment | None = None
        self.raise_on: dict[str, ControllerError] = {}

    def _guard(self, name: str) -> None:
        self.calls.append((name,))
        if name in self.raise_on:
            raise self.raise_on[name]

    async def recent_repos(self) -> list[RepoItem]:
        self._guard("recent_repos")
        return list(self.recents)

    async def search_repos(self, q: str) -> list[ScoredRepoItem]:
        self.calls.append(("search_repos", q))
        if "search_repos" in self.raise_on:
            raise self.raise_on["search_repos"]
        return list(self.matches)

    async def create_environment(self, repo: str) -> Environment:
        self.calls.append(("create_environment", repo))
        if "create_environment" in self.raise_on:
            raise self.raise_on["create_environment"]
        return self.create_result or make_env(repo=repo, status=EnvStatus.provisioning)

    async def list_environments(
        self, status: Any = None, repo: str | None = None
    ) -> list[Environment]:
        self._guard("list_environments")
        return list(self.list_result)

    async def get_environment(self, env_id: str) -> Environment:
        self.calls.append(("get_environment", env_id))
        if "get_environment" in self.raise_on:
            raise self.raise_on["get_environment"]
        return self.by_id[env_id]

    async def stop_environment(self, env_id: str) -> Environment:
        self.calls.append(("stop_environment", env_id))
        if "stop_environment" in self.raise_on:
            raise self.raise_on["stop_environment"]
        return make_env(env_id, status=EnvStatus.stopping)

    async def start_environment(self, env_id: str) -> Environment:
        self.calls.append(("start_environment", env_id))
        if "start_environment" in self.raise_on:
            raise self.raise_on["start_environment"]
        return make_env(env_id, status=EnvStatus.starting)

    async def delete_environment(self, env_id: str) -> Environment | None:
        self.calls.append(("delete_environment", env_id))
        if "delete_environment" in self.raise_on:
            raise self.raise_on["delete_environment"]
        return self.delete_returns

    async def start_tunnel(self, env_id: str) -> TunnelStatus:
        self.calls.append(("start_tunnel", env_id))
        if "start_tunnel" in self.raise_on:
            raise self.raise_on["start_tunnel"]
        assert self.tunnel is not None
        return self.tunnel

    async def get_tunnel(self, env_id: str) -> TunnelStatus:
        self.calls.append(("get_tunnel", env_id))
        assert self.tunnel is not None
        return self.tunnel

    async def stop_tunnel(self, env_id: str) -> None:
        self.calls.append(("stop_tunnel", env_id))

    async def capacity(self) -> Any:
        self._guard("capacity")
        return self.capacity_view


def make_context(
    settings: Settings, telegram: FakeTelegram, controller: FakeController
) -> Any:
    """A :class:`BotContext` wired with the fake clients — for app/sink tests under
    ``TestClient`` (no real HTTP clients, no poller running)."""
    from kubecoder_bot.context import BotContext
    from kubecoder_bot.dispatcher import Dispatcher
    from kubecoder_bot.poller import Poller
    from kubecoder_bot.state import BotState

    state = BotState()
    dispatcher = Dispatcher(settings, telegram, controller, state)  # type: ignore[arg-type]
    poller = Poller(telegram, dispatcher)  # type: ignore[arg-type]
    return BotContext(
        settings=settings,
        telegram=telegram,  # type: ignore[arg-type]
        controller=controller,  # type: ignore[arg-type]
        state=state,
        dispatcher=dispatcher,
        poller=poller,
        http_clients=[],
    )


@pytest.fixture
def telegram() -> FakeTelegram:
    return FakeTelegram()


@pytest.fixture
def controller() -> FakeController:
    return FakeController()
