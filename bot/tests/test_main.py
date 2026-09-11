"""The entrypoint's serving call: the bound on uvicorn's graceful shutdown.

``main`` runs whole with ``uvicorn.run`` replaced by a recorder, so no socket is bound and no server
is run.
"""

from __future__ import annotations

import functools
import logging
from typing import Any

import pytest
import uvicorn

from kubecoder_bot import main as bot_main

from .conftest import make_settings


def test_the_graceful_shutdown_is_bounded(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    # The bound must stay inside the pod's termination grace (the chart sets none, so Kubernetes'
    # 30s default), or the kill outruns it and it buys nothing.
    served: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: served.update(kwargs))
    monkeypatch.setattr(bot_main, "load_settings", lambda: make_settings(bot_token=None))
    # main() lowers the httpx logger process-wide; put it back for the tests that follow.
    httpx_logger = logging.getLogger("httpx")
    request.addfinalizer(functools.partial(httpx_logger.setLevel, httpx_logger.level))

    bot_main.main()

    assert served["timeout_graceful_shutdown"] == bot_main.GRACEFUL_SHUTDOWN_TIMEOUT
    assert 0 < bot_main.GRACEFUL_SHUTDOWN_TIMEOUT < 30
