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


@pytest.mark.parametrize(
    ("environ", "reason"),
    [
        (
            {"KUBECODER_MANUAL_URL": "https://kc.example/help/"},
            "KUBECODER_ALERT_CHAT_IDS is empty: alerts would reach no chat",
        ),
        (
            {"KUBECODER_ALERT_CHAT_IDS": "-5151"},
            "KUBECODER_MANUAL_URL is empty: the /start welcome links the manual",
        ),
    ],
)
def test_a_settings_error_refuses_startup_and_says_why(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    environ: dict[str, str],
    reason: str,
) -> None:
    # An empty alerts list or a missing manual link is no deploy to serve: the process exits
    # naming the variable, before anything is served.
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: pytest.fail("served"))
    for name in ("KUBECODER_ALERT_CHAT_IDS", "KUBECODER_MANUAL_URL"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    httpx_logger = logging.getLogger("httpx")
    request.addfinalizer(functools.partial(httpx_logger.setLevel, httpx_logger.level))

    with pytest.raises(SystemExit) as exited:
        bot_main.main()

    assert exited.value.code == f"refusing to start: {reason}"
