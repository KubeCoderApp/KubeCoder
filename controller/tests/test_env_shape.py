from __future__ import annotations

from kubecoder_contracts import PortType
from kubecoder_controller.env_shape import _port_url, reached_at


def test_an_env_is_reached_at_its_name_else_its_address_else_nothing() -> None:
    env_id, address = "e-abc123", "192.0.2.37"
    assert reached_at(env_id, dns_suffix="envs.example.com", address=address) == (
        "e-abc123.envs.example.com"
    )
    assert reached_at(env_id, dns_suffix="envs.example.com", address=None) == (
        "e-abc123.envs.example.com"
    )
    assert reached_at(env_id, dns_suffix="", address=address) == address
    assert reached_at(env_id, dns_suffix="", address=None) is None


def test_port_url_without_a_host_returns_none_offloaded_and_not() -> None:
    # TS-09-04 (slice 026): an env that is reached at nothing yields None for BOTH offloaded and
    # non-offloaded (the identical host-presence guard, C2).
    assert _port_url(None, 5000, PortType.http) is None
    assert _port_url(None, 5000, PortType.http, offload_host="web.e.home") is None
