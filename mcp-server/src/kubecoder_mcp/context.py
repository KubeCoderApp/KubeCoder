"""The wired-together adapter runtime: settings + the controller client (surface ①).

Built once at startup (:mod:`kubecoder_mcp.main`) and shared by the MCP tool registrations
(:mod:`kubecoder_mcp.server`). Tests construct a :class:`ControllerClient` over an ``httpx``
``MockTransport`` and build an :class:`AdapterContext` around it directly.

Deliberately thin: unlike the bot there is no Telegram Application, no event sink, and no in-memory
UI state — the adapter is a stateless request/response tool surface (polling only, CT-18). The
project run-verbs ride a **second** controller client (``project_controller``) over a dedicated
long-read ``httpx`` client (``PROJECT_COMMAND_TIMEOUT``) — the buffered ``build``/``test``/``lint``/
``setup`` calls outlive the default 15s ceiling; the fast ``list_projects`` GET stays on the default
``controller``. The headless ``get_session_response`` long-poll (Task 06) rides a **third**
controller client (``sessions_stream_controller``) over a dedicated *streaming* client
(``RESPONSE_STREAM_TIMEOUT`` — read > the 20s worker heartbeat) — the buffered clients would kill a
quiet-but-alive turn between heartbeats. An environment call carrying ``wait=ready|settled`` (slice
216) rides a **fourth** (``env_wait_controller``, ``ENV_WAIT_TIMEOUT``), because that call is
buffered for the whole wait; the same tool with ``wait=none`` stays on the default ``controller``.
The :meth:`aclose` teardown covers every registered client.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import httpx

from .config import Settings
from .controller_client import (
    CONTROLLER_TIMEOUT_SECONDS,
    ENV_WAIT_TIMEOUT,
    PROJECT_COMMAND_TIMEOUT,
    RESPONSE_STREAM_TIMEOUT,
    ControllerClient,
)
from .in_flight import InFlightCalls


@dataclass
class AdapterContext:
    settings: Settings
    controller: ControllerClient  # default 15s client — env tools + the fast list_projects GET
    project_controller: ControllerClient  # dedicated long-read client — the project run-verbs
    # dedicated streaming client — the headless get_session_response long-poll (read > heartbeat)
    sessions_stream_controller: ControllerClient
    # dedicated long-read client — an env call carrying `wait=ready|settled`, held for the wait
    env_wait_controller: ControllerClient
    http_clients: list[httpx.AsyncClient] = field(default_factory=list)
    # the tool calls running now — the server's shutdown cuts those still held (main.py)
    in_flight: InFlightCalls = field(default_factory=InFlightCalls)

    async def aclose(self) -> None:
        for client in self.http_clients:
            await client.aclose()


def build_context(settings: Settings) -> AdapterContext:
    controller_http = httpx.AsyncClient(timeout=CONTROLLER_TIMEOUT_SECONDS)
    controller = ControllerClient(controller_http, settings.controller_url, settings.client_token)
    project_http = httpx.AsyncClient(timeout=PROJECT_COMMAND_TIMEOUT)
    project_controller = ControllerClient(
        project_http, settings.controller_url, settings.client_token
    )
    stream_http = httpx.AsyncClient(timeout=RESPONSE_STREAM_TIMEOUT)
    sessions_stream_controller = ControllerClient(
        stream_http, settings.controller_url, settings.client_token
    )
    env_wait_http = httpx.AsyncClient(timeout=ENV_WAIT_TIMEOUT)
    env_wait_controller = ControllerClient(
        env_wait_http, settings.controller_url, settings.client_token
    )
    return AdapterContext(
        settings=settings,
        controller=controller,
        project_controller=project_controller,
        sessions_stream_controller=sessions_stream_controller,
        env_wait_controller=env_wait_controller,
        http_clients=[controller_http, project_http, stream_http, env_wait_http],
    )
