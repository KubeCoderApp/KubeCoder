"""The entrypoint's serving call: the bound on uvicorn's graceful shutdown.

``main`` runs whole with ``uvicorn.run`` replaced by a recorder, so no socket is bound and no server
is run.
"""

from __future__ import annotations

from typing import Any

import pytest
import uvicorn

from kubecoder_mcp import main as mcp_main

from .conftest import make_settings


def test_the_graceful_shutdown_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    # Unbounded, uvicorn's drain waits on a client's held-open `GET /mcp` stream, which nothing
    # closes from this end. The bound must also stay inside the pod's termination grace (the chart
    # sets none, so Kubernetes' 30s default), or the kill outruns it and it buys nothing.
    served: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: served.update(kwargs))
    monkeypatch.setattr(mcp_main, "load_settings", make_settings)

    mcp_main.main()

    assert served["timeout_graceful_shutdown"] == mcp_main.GRACEFUL_SHUTDOWN_TIMEOUT
    assert 0 < mcp_main.GRACEFUL_SHUTDOWN_TIMEOUT < 30
