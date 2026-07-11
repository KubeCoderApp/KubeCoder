"""The wired-together adapter runtime: settings + the controller client (surface ①).

Built once at startup (:mod:`kubecoder_mcp.main`) and shared by the MCP tool registrations
(:mod:`kubecoder_mcp.server`). Tests construct a :class:`ControllerClient` over an ``httpx``
``MockTransport`` and build an :class:`AdapterContext` around it directly.

Deliberately thin: unlike the bot there is no Telegram Application, no event sink, and no in-memory
UI state — the adapter is a stateless request/response tool surface (polling only, CT-18). Tasks
05/06 will stash additional (dedicated long-timeout) http clients here for the project run-verbs and
the response long-poll; the :meth:`aclose` teardown already covers every registered client.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import httpx

from .config import Settings
from .controller_client import CONTROLLER_TIMEOUT_SECONDS, ControllerClient


@dataclass
class AdapterContext:
    settings: Settings
    controller: ControllerClient
    http_clients: list[httpx.AsyncClient] = field(default_factory=list)

    async def aclose(self) -> None:
        for client in self.http_clients:
            await client.aclose()


def build_context(settings: Settings) -> AdapterContext:
    controller_http = httpx.AsyncClient(timeout=CONTROLLER_TIMEOUT_SECONDS)
    controller = ControllerClient(controller_http, settings.controller_url, settings.api_token)
    return AdapterContext(
        settings=settings,
        controller=controller,
        http_clients=[controller_http],
    )
