"""KubeCoder's own address, and the links it gives out to itself (``own_address.py``)."""

from __future__ import annotations

from typing import Any

import pytest

from kubecoder_controller.config import ControllerConfig
from kubecoder_controller.own_address import OwnAddress

from .conftest import SAMPLE_CONFIG

SERVICE = "kubecoder-external"
HEADLAMP_TEMPLATE = "https://headlamp.example.com/c/main/pods/ns/{env_id}?tab=logs"


def _config(**overrides: Any) -> ControllerConfig:
    return ControllerConfig.model_validate(
        {**SAMPLE_CONFIG, "headlampLogsUrl": HEADLAMP_TEMPLATE, **overrides}
    )


def _links(own: OwnAddress) -> list[str | None]:
    return [
        own.base_url,
        own.manual_url,
        own.tunnel_open_url("env-x"),
        own.ssh_open_url("env-x"),
        own.logs_redirect_url("env-x"),
    ]


def _under(origin: str) -> list[str]:
    return [
        origin,
        f"{origin}/help/",
        f"{origin}/environments/env-x/tunnel/open",
        f"{origin}/environments/env-x/ssh/open",
        f"{origin}/logs/env-x",
    ]


@pytest.mark.parametrize("configured", ["https://kc.example.com", "https://kc.example.com/"])
def test_every_link_is_under_the_configured_origin(configured: str) -> None:
    # A trailing slash never makes a // in a link.
    own = OwnAddress(_config(externalBaseUrl=configured), SERVICE)
    assert _links(own) == _under("https://kc.example.com")


def test_a_configured_origin_leaves_nobody_looking_at_the_service() -> None:
    assert (
        OwnAddress(_config(externalBaseUrl="https://kc.example.com"), SERVICE).service_name is None
    )


def test_without_an_origin_the_links_follow_the_services_address() -> None:
    # None while there is no address, over plain HTTP once there is one, and never a stale one.
    own = OwnAddress(_config(externalBaseUrl=""), SERVICE)
    assert own.service_name == SERVICE
    assert _links(own) == [None] * 5

    assert own.observe("192.0.2.10") is True
    assert _links(own) == _under("http://192.0.2.10")
    assert own.observe("192.0.2.10") is False

    assert own.observe("192.0.2.11") is True
    assert _links(own) == _under("http://192.0.2.11")

    assert own.observe(None) is True
    assert _links(own) == [None] * 5


def test_without_an_origin_and_without_a_service_there_is_no_link() -> None:
    own = OwnAddress(_config(externalBaseUrl=""))
    assert own.service_name is None
    assert _links(own) == [None] * 5


def test_the_logs_link_is_our_route_and_only_where_it_redirects() -> None:
    # D171: the surfaced link is the controller's short route, never the operator's Headlamp link,
    # and there is none where the route would 404.
    config = _config()
    source = OwnAddress(config).logs_redirect_url("env-x")
    assert source is not None
    assert source != config.headlamp_logs_link("env-x")
    assert "headlamp" not in source

    bare = ControllerConfig.model_validate(SAMPLE_CONFIG)
    assert OwnAddress(bare).logs_redirect_url("env-x") is None
