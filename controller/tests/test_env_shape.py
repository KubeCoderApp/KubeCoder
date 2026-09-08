from __future__ import annotations

from kubecoder_contracts import PortType
from kubecoder_controller.env_shape import _port_url


def test_port_url_dns_none_returns_none_offloaded_and_not() -> None:
    # TS-09-04 (slice 026): the genuine no-DNS path yields None for BOTH offloaded and
    # non-offloaded (the identical dns-presence guard, C2). Only reachable via the direct unit
    # call — both callers derive the name from ``naming.dns_name``.
    assert _port_url(None, 5000, PortType.http) is None
    assert _port_url(None, 5000, PortType.http, offload_host="web.e.home") is None
