"""MCP adapter configuration — read entirely from the pod environment.

The adapter is a **pure north-facing adapter** over controller surface ① (the bot's twin,
D043/D151): like the bot it holds no business config, only operational + secret-backed wiring.
Everything below is provided by the chart's deployment tail (the same shape the bot uses):

- ``KUBECODER_CONTROLLER_URL`` — base URL of the controller REST API (surface ①), e.g.
  ``http://kubecoder-controller:8080``.
- ``KUBECODER_CLIENT_TOKEN`` — the adapter's **own** surface ① credential (ESO leaf
  ``kubecoder-client-token-mcp``), which the controller resolves to the named ``mcp`` client —
  unrestricted over all envs, and via sessions push-to-origin. Required: the adapter is useless
  without it (``main`` fails fast when it is unset).
- ``KUBECODER_MCP_HOST`` / ``KUBECODER_MCP_PORT`` — the adapter's own Streamable-HTTP bind
  host/port (the north surface the MCP client dials). Default ``0.0.0.0:8080``.
- ``KUBECODER_MCP_AUTH_TOKEN`` — an **optional** inbound bearer for the north hop (MCP client →
  adapter). This is the *config knob* for the flagged north-auth boundary (see
  ``docs/authorization.md``); the full scheme (ESO leaf / NetworkPolicy) is an operator deploy
  decision. Unset ⇒ the adapter enforces no inbound bearer (rely on a NetworkPolicy instead).

Tokens never live in code or config files — only as ESO-materialised env vars.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

DEFAULT_CONTROLLER_URL = "http://kubecoder-controller:8080"
DEFAULT_MCP_HOST = "0.0.0.0"
DEFAULT_MCP_PORT = 8080


@dataclass(frozen=True)
class Settings:
    """Operational settings from the pod environment (secret-backed where sensitive)."""

    controller_url: str  # surface ① base URL
    client_token: str | None  # surface ① client credential (south leg)
    mcp_host: str  # Streamable-HTTP bind host (north surface)
    mcp_port: int  # Streamable-HTTP bind port
    mcp_auth_token: str | None  # optional inbound bearer (north leg — the flagged auth knob)


def _parse_port(value: str | None, default: int) -> int:
    if value is None or not value.strip():
        return default
    return int(value)


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    environ = os.environ if environ is None else environ
    return Settings(
        controller_url=environ.get("KUBECODER_CONTROLLER_URL", DEFAULT_CONTROLLER_URL),
        client_token=environ.get("KUBECODER_CLIENT_TOKEN"),
        mcp_host=environ.get("KUBECODER_MCP_HOST", DEFAULT_MCP_HOST),
        mcp_port=_parse_port(environ.get("KUBECODER_MCP_PORT"), DEFAULT_MCP_PORT),
        mcp_auth_token=environ.get("KUBECODER_MCP_AUTH_TOKEN"),
    )
