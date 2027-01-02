"""KubeCoder's own address, and every link KubeCoder gives out to itself.

The address is ``externalBaseUrl`` where the deployment sets one. Where it sets none, it is the one
that the load balancer gave KubeCoder's own Service, over plain HTTP, which the watch keeps current
(:meth:`OwnAddress.observe`); and while there is neither, there is no address and every link is
``None``, so no consumer is handed one that leads nowhere.

One instance per process answers for the projection, the pod composer and the routes alike, so they
cannot disagree about where KubeCoder is reached.
"""

from __future__ import annotations

import logging

from .config import ControllerConfig

logger = logging.getLogger(__name__)


class OwnAddress:
    """What KubeCoder is reached at from outside the cluster, and the links built on it.

    ``service_name`` is the Service whose address to take (``Settings.external_service``). It is
    dropped where ``externalBaseUrl`` is set: that one is the deployment's own word, and nobody
    looks at the Service then."""

    def __init__(self, config: ControllerConfig, service_name: str | None = None) -> None:
        self._config = config
        # No trailing slash, so a link never carries ``//`` after the origin.
        self._base_url = config.external_base_url.rstrip("/") or None
        self.service_name = service_name if self._base_url is None else None

    def observe(self, ipv4: str | None) -> bool:
        """Take the IPv4 address KubeCoder's own Service has now, ``None`` while it has none.
        Returns whether that changed the address."""
        base_url = f"http://{ipv4}" if ipv4 is not None else None
        if base_url == self._base_url:
            return False
        logger.info("KubeCoder's own address is now %s", base_url or "unknown")
        self._base_url = base_url
        return True

    @property
    def base_url(self) -> str | None:
        """The origin KubeCoder is reached at, without a trailing slash."""
        return self._base_url

    @property
    def manual_url(self) -> str | None:
        """The operator manual's address: the controller pod's own ``manual`` sidecar serves it
        under ``/help/`` on the same origin, so no deployment configures it."""
        return self._link("/help/")

    def tunnel_open_url(self, env_id: str) -> str | None:
        """The link the controller surfaces for the tunnel (D089). It 307-redirects to the worker's
        raw vscode:// deep link, which never reaches a consumer."""
        return self._link(f"/environments/{env_id}/tunnel/open")

    def ssh_open_url(self, env_id: str) -> str | None:
        """The link the controller surfaces for the SSH transport, in :meth:`tunnel_open_url`'s
        shape. It 307-redirects to the raw ``vscode://vscode-remote/ssh-remote+ubuntu@…``."""
        return self._link(f"/environments/{env_id}/ssh/open")

    def logs_redirect_url(self, env_id: str) -> str | None:
        """The **source** link the controller surfaces on the env snapshot for the env's container
        logs, or ``None`` when no ``headlampLogsUrl`` template is configured (D171).

        Pairs with :meth:`ControllerConfig.headlamp_logs_link`, and the names say which end is
        which: this is our own route, while that is the operator's Headlamp, which the route
        resolves to. Unconfigured ⇒ ``GET /logs/{envId}`` 404s, so the snapshot must not advertise
        it."""
        if self._config.headlamp_logs_url is None:
            return None
        return self._link(f"/logs/{env_id}")

    def _link(self, path: str) -> str | None:
        base_url = self._base_url
        return f"{base_url}{path}" if base_url is not None else None
