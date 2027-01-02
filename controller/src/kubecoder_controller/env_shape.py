"""The env's composed shape — the services and tools its manifest declares, the host it is reached
at, and the ports it publishes.

Derived ONCE for the two places that state it: the env file the composer bakes into the pod
(``podcomposer._worker_env``) and the env card the store projects
(:class:`~kubecoder_controller.store.EnvironmentBuilder`) — the export-not-copy rule (D134). A
port's URL follows from its type, and an offloaded http port's from the very
:func:`naming.offload_host` the front Service's server-name is built from (D086), so the picture a
pod carries of its own ports and the one the fleet reads cannot disagree.
"""

from __future__ import annotations

from kubecoder_contracts import (
    ExposedPort,
    Manifest,
    Port,
    PortType,
    ServiceSelector,
    ToolchainSelector,
)

from . import naming
from .config import ServiceConfig


def normalized_services(manifest: Manifest) -> list[tuple[str, list[int]]]:
    """Fold every ``services`` entry to ``(catalog name, exposed ports)``: a bare string names a
    catalog entry and exposes nothing, a selector carries its own ``expose`` list."""
    result: list[tuple[str, list[int]]] = []
    for entry in manifest.services:
        if isinstance(entry, ServiceSelector):
            result.append((entry.use, list(entry.expose)))
        else:
            result.append((entry, []))
    return result


def normalized_tools(manifest: Manifest) -> list[tuple[str, list[int], bool]]:
    """Fold every composed ``tools`` entry to ``(effective name, exposed ports, is selector)`` —
    the toolchain counterpart of :func:`normalized_services`.

    The effective name is the name the composer gives the sidecar's container and the one ``cexec``
    targets: a ``ToolchainSelector``'s ``use`` (whose expose is the selector's; it IS a selector) or
    an inline ``ManifestTool``'s ``name`` (no expose; NOT a selector). Callers that need only the
    catalog selectors filter on the flag; callers that need every effective container name (the
    reserved-name check and the store's restarted-tool read) walk the whole list. A
    bare-selector entry (no ``.name``/``.image``) never reaches a ManifestTool-shaped read."""
    result: list[tuple[str, list[int], bool]] = []
    for entry in manifest.tools:
        if isinstance(entry, ToolchainSelector):
            result.append((entry.use, list(entry.expose), True))
        else:
            result.append((entry.name, [], False))
    return result


def reached_at(env_id: str, *, dns_suffix: str, address: str | None) -> str | None:
    """The one host an env is reached at: its DNS name where the deployment configures a suffix,
    else ``address`` — the IPv4 address its Service's load balancer gave it — else ``None``.

    Everything that shows a link, or the share, takes this answer. ``address`` is never an IPv6 one
    (:attr:`~kubecoder_controller.live.LiveService.ipv4`): Telegram refuses a whole card for one
    button that links to such an address."""
    return naming.dns_name(env_id, dns_suffix=dns_suffix) or address


def application_ports(
    manifest: Manifest, env_id: str, *, host: str | None, dns_suffix: str
) -> list[Port]:
    """The manifest's application ports, each with the URL its type derives on ``host``, the env's
    :func:`reached_at` — and, for an ``sslOffload`` http port, the https edge host with no ``:port``
    (D086)."""
    return [
        Port(
            name=p.name,
            port=p.port,
            type=p.type,
            url=_port_url(
                host,
                p.port,
                p.type,
                offload_host=(
                    naming.offload_host(env_id, p.name, dns_suffix=dns_suffix)
                    if p.ssl_offload
                    else None
                ),
            ),
        )
        for p in manifest.ports
    ]


def service_exposed_ports(
    service: ServiceConfig, expose: list[int], host: str | None
) -> list[ExposedPort]:
    """The ports one ``services`` entry publishes, typed from the catalog entry's own ``ports`` —
    an exposed port the catalog does not declare is ``tcp``. A catalog port is never offloadable,
    so no offload host reaches the URL here."""
    port_types = {sp.port: sp.type for sp in service.ports}
    return [
        ExposedPort(
            port=port,
            type=port_types.get(port, PortType.tcp),
            url=_port_url(host, port, port_types.get(port, PortType.tcp)),
        )
        for port in expose
    ]


def _port_url(
    host: str | None, port: int, type_: PortType, offload_host: str | None = None
) -> str | None:
    if host is None:
        return None
    # HTTPS edge offload (D086, slice 026): an offloaded http port's URL is the https edge
    # hostname with NO ``:port`` — a NEW branch that shares only the ``if host is None`` presence
    # guard above (C2), never the ``:{port}`` formatter below. ``offload_host`` is supplied only
    # by application_ports for an offloaded port; it defaults None so the service-catalog call
    # site (catalog exposed ports are never offloadable) is unaffected.
    if offload_host is not None:
        return f"https://{offload_host}"
    if type_ == PortType.http:
        return f"http://{host}:{port}"
    if type_ == PortType.https:
        return f"https://{host}:{port}"
    return None  # tcp / udp / tcp/udp (e.g. raw TCP like postgres) are not URL-addressable
