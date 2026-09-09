"""Entrypoint: load + validate config (the memory-limit guard refuses a bad config),
connect to k8s, wire the runtime, and serve the controller REST API (surface ①) on :8080.

The k8s watch + cache warm-up runs from the app lifespan (app.py), so the env cache is
rebuilt before ``/readyz`` reports ready.

Serving is uvicorn driven from an explicit ``Config``/``Server`` pair rather than ``uvicorn.run``,
because both halves of the shutdown live on the server object: the graceful-shutdown bound, and the
``handle_exit`` override that arms the shutdown mark (``shutdown.py``, slice 217).
"""

from __future__ import annotations

import logging
import sys
from types import FrameType

import uvicorn
from fastapi import FastAPI
from uvicorn.main import STARTUP_FAILURE

from .app import create_app
from .config import ConfigError, load_config, load_settings
from .context import build_context
from .k8s import K8sClient
from .shutdown import ShutdownMark

logger = logging.getLogger(__name__)

# The ceiling on uvicorn's graceful shutdown. Its drain waits for every open connection to close,
# and the bot's and the MCP adapter's ``GET /stream`` subscriptions (app.py, slice 182) do not —
# nothing closes them from this end — so an unbounded drain leaves a signalled controller awake,
# watching a cluster it no longer serves, until Kubernetes kills it. The bound cuts an in-flight
# stream rather than draining it, on every deploy; both consumers reconnect and re-read their state
# on connect, so nothing is lost. It must stay comfortably inside the controller pod's termination
# grace period — the chart sets none, so Kubernetes' 30s default — or the kill outruns the bound and
# it buys nothing.
GRACEFUL_SHUTDOWN_TIMEOUT = 10


class _MarkingServer(uvicorn.Server):
    """uvicorn's server, arming the shutdown mark at the signal.

    ``handle_exit`` is the callable uvicorn registers with ``signal.signal`` for SIGINT/SIGTERM
    (``uvicorn/server.py``, ``capture_signals``), and it is the earliest hook this process has: it
    runs before the connection drain, whereas the lifespan's shutdown event runs after it."""

    def __init__(self, config: uvicorn.Config, shutdown: ShutdownMark) -> None:
        super().__init__(config)
        self._shutdown = shutdown

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        self._shutdown.mark()
        super().handle_exit(sig, frame)


def build_server(app: FastAPI, shutdown: ShutdownMark) -> uvicorn.Server:
    """The configured server: the API on :8080, the shutdown bound in force, and ``shutdown`` armed
    from the signal handler."""
    config = uvicorn.Config(
        app,
        host="0.0.0.0",
        port=8080,
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_TIMEOUT,
    )
    return _MarkingServer(config, shutdown)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    settings = load_settings()
    try:
        config = load_config(settings.config_path)
    except ConfigError as exc:
        # Acceptance #3: refuse to start on an invalid config (e.g. a missing memory limit).
        logger.error("controller config is invalid; refusing to start: %s", exc)
        sys.exit(1)

    k8s = K8sClient.connect(settings.namespace)
    context = build_context(settings, config, k8s)
    app = create_app(context)

    logger.info(
        "controller config loaded: %d profile(s), %d service(s), %d whitelisted namespace(s)",
        len(config.profiles),
        len(config.services),
        len(config.whitelist),
    )
    server = build_server(app, context.shutdown)
    server.run()
    # A lifespan that failed to start leaves ``started`` False and returns normally; the container's
    # exit code has to say so.
    if not server.started:
        sys.exit(STARTUP_FAILURE)


if __name__ == "__main__":
    main()
