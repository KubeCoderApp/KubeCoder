"""The entrypoint's serving half (slice 217): the bound on uvicorn's graceful shutdown, and the
signal hook that arms the shutdown mark the stuck-env pass reads.

``build_server`` is the seam — no socket is bound and no server is run; ``handle_exit`` is called
directly with the signal uvicorn's own handler would pass it.
"""

from __future__ import annotations

import signal

from fastapi import FastAPI

from kubecoder_controller.main import GRACEFUL_SHUTDOWN_TIMEOUT, build_server
from kubecoder_controller.shutdown import ShutdownMark


def test_the_graceful_shutdown_is_bounded() -> None:
    # Unbounded, uvicorn's drain waits for every open connection to close — and the bot's and the
    # MCP adapter's `GET /stream` subscriptions never do, which is how a signalled controller was
    # still awake to watch the 2026-09-06 node drain. The bound must also stay inside the
    # controller pod's termination grace (the chart sets none, so Kubernetes' 30s default), or the
    # kill outruns it and it buys nothing.
    server = build_server(FastAPI(), ShutdownMark())

    assert server.config.timeout_graceful_shutdown == GRACEFUL_SHUTDOWN_TIMEOUT
    assert 0 < GRACEFUL_SHUTDOWN_TIMEOUT < 30


def test_sigterm_arms_the_mark_ahead_of_the_drain() -> None:
    # `handle_exit` is the callable uvicorn registers with `signal.signal` (uvicorn/server.py,
    # `capture_signals`), so it runs AT the signal — ahead of the connection drain the lifespan's
    # shutdown event waits behind, which is the whole window the mark exists to cover.
    mark = ShutdownMark()
    server = build_server(FastAPI(), mark)
    assert not mark.marked  # a fresh process has nothing marked

    server.handle_exit(signal.SIGTERM, None)

    assert mark.marked
    assert server.should_exit  # uvicorn's own exit path still runs
