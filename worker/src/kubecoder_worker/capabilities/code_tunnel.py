"""The code-tunnel capability (D042).

Wraps the VS Code CLI ``code tunnel`` with one shared identity across all envs. This
module owns the per-env tunnel state; the start/stop process management lands with the
shared-identity work. For now it reports state and answers whether the capability is
enabled for this env (``code_tunnel`` present in the input contract).
"""

from __future__ import annotations

import logging

from kubecoder_contracts import TunnelState, TunnelStatus

from ..input import WorkerSettings

logger = logging.getLogger(__name__)


class CodeTunnel:
    def __init__(self, settings: WorkerSettings) -> None:
        self._settings = settings
        self._cfg = settings.env.code_tunnel
        self._state = TunnelStatus(state=TunnelState.inactive)

    @property
    def enabled(self) -> bool:
        return self._cfg is not None

    @property
    def tunnel_name(self) -> str | None:
        return self._cfg.tunnel_name if self._cfg else None

    def status(self) -> TunnelStatus:
        return self._state
