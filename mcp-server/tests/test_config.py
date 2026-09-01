"""``load_settings`` env parsing + defaults, and the startup fail-fast on a missing bearer."""

from __future__ import annotations

import pytest

from kubecoder_mcp.config import (
    DEFAULT_CONTROLLER_URL,
    DEFAULT_MCP_HOST,
    DEFAULT_MCP_PORT,
    load_settings,
)
from kubecoder_mcp.main import MissingClientTokenError, _require_client_token


def test_defaults_when_env_empty() -> None:
    settings = load_settings({})
    assert settings.controller_url == DEFAULT_CONTROLLER_URL
    assert settings.client_token is None
    assert settings.mcp_host == DEFAULT_MCP_HOST
    assert settings.mcp_port == DEFAULT_MCP_PORT
    assert settings.mcp_auth_token is None


def test_reads_all_keys() -> None:
    settings = load_settings(
        {
            "KUBECODER_CONTROLLER_URL": "http://c:9090",
            "KUBECODER_CLIENT_TOKEN": "tok",
            "KUBECODER_MCP_HOST": "127.0.0.1",
            "KUBECODER_MCP_PORT": "9000",
            "KUBECODER_MCP_AUTH_TOKEN": "north",
        }
    )
    assert settings.controller_url == "http://c:9090"
    assert settings.client_token == "tok"
    assert settings.mcp_host == "127.0.0.1"
    assert settings.mcp_port == 9000
    assert settings.mcp_auth_token == "north"


def test_blank_port_falls_back_to_default() -> None:
    assert load_settings({"KUBECODER_MCP_PORT": "  "}).mcp_port == DEFAULT_MCP_PORT


def test_require_client_token_raises_when_missing() -> None:
    with pytest.raises(MissingClientTokenError):
        _require_client_token(load_settings({}))


def test_require_client_token_passes_when_set() -> None:
    _require_client_token(load_settings({"KUBECODER_CLIENT_TOKEN": "tok"}))  # no raise
