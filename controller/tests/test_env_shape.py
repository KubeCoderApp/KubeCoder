from __future__ import annotations

import pytest

from kubecoder_contracts import Manifest
from kubecoder_controller.config import ExposureConfig
from kubecoder_controller.env_shape import application_ports, reached_at

ENV_ID = "e-abc123"
SUFFIX = "envs.example.com"
ADDRESS = "192.0.2.37"


def test_an_env_is_reached_at_its_name_else_its_address_else_nothing() -> None:
    assert reached_at(ENV_ID, dns_suffix=SUFFIX, address=ADDRESS) == "e-abc123.envs.example.com"
    assert reached_at(ENV_ID, dns_suffix=SUFFIX, address=None) == "e-abc123.envs.example.com"
    assert reached_at(ENV_ID, dns_suffix="", address=ADDRESS) == ADDRESS
    assert reached_at(ENV_ID, dns_suffix="", address=None) is None


@pytest.mark.parametrize(
    ("suffix", "front_annotations", "address", "url"),
    [
        (SUFFIX, {"edge/name": "{host}"}, ADDRESS, "https://web.e-abc123.envs.example.com"),
        # Any annotation says a proxy reads the front Service, whatever it names.
        (SUFFIX, {"edge/tls": "yes"}, None, "https://web.e-abc123.envs.example.com"),
        (SUFFIX, {}, ADDRESS, "https://e-abc123.envs.example.com:5000"),
        ("", {"edge/tls": "yes"}, ADDRESS, "https://192.0.2.37:5000"),
        ("", {}, ADDRESS, "https://192.0.2.37:5000"),
        ("", {"edge/tls": "yes"}, None, None),
        ("", {}, None, None),
    ],
)
def test_an_offloaded_ports_link_is_the_edge_hosts_only_where_a_proxy_serves_one(
    suffix: str, front_annotations: dict[str, str], address: str | None, url: str | None
) -> None:
    # It is https in every case and never falls back to http: without a proxy to serve it, it is on
    # what the env is reached at, with the port's own number. A plain port beside it is untouched.
    exposure = ExposureConfig(dns_suffix=suffix, front_service_annotations=front_annotations)
    manifest = Manifest.model_validate(
        {
            "ports": [
                {"name": "web", "port": 5000, "type": "http", "sslOffload": True},
                {"name": "plain", "port": 6000, "type": "http"},
            ]
        }
    )
    host = reached_at(ENV_ID, dns_suffix=suffix, address=address)
    web, plain = application_ports(manifest, ENV_ID, host=host, exposure=exposure)
    assert web.url == url
    assert plain.url == (f"http://{host}:6000" if host else None)
