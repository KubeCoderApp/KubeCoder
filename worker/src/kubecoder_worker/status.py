"""The ZFS status file (R5, D034).

The worker keeps a small JSON status file on the env's persisted storage that the
controller reads for its archival reconcile (it never calls the worker for this — D002).
It carries the current phase, session id, and tunnel state; ``lastActivityAt`` is exposed
but unused in the MVP (idle signalling is deferred — worker.md out-of-scope).

Written atomically (tmp + rename) on a timer so a controller read never sees a partial
file.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import UTC, datetime

from .context import WorkerContext

logger = logging.getLogger(__name__)

WRITE_INTERVAL_SECONDS = 15.0


class StatusWriter:
    def __init__(self, context: WorkerContext) -> None:
        self._context = context
        self._path = context.settings.status_file

    def snapshot(self) -> dict[str, object]:
        ctx = self._context
        claude = ctx.claude_code.status()
        tunnel = ctx.code_tunnel.status()
        phase = ctx.setup_state.snapshot().phase if ctx.setup_state else "setting-up"
        return {
            "envId": ctx.settings.env.env_id,
            "phase": phase,
            "sessionId": claude.session_id,
            "sessionState": claude.session_state,
            "lastActivityAt": (
                claude.last_activity_at.isoformat() if claude.last_activity_at else None
            ),
            "tunnel": {"state": tunnel.state.value, "url": tunnel.url},
            "updatedAt": datetime.now(UTC).isoformat(),
        }

    def write_once(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.snapshot(), indent=2) + "\n", encoding="utf-8")
        tmp.replace(self._path)

    def run_forever(self, interval: float = WRITE_INTERVAL_SECONDS) -> None:
        while True:
            try:
                self.write_once()
            except Exception:  # noqa: BLE001 — the status file is best-effort
                logger.exception("failed to write status file")
            time.sleep(interval)

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.run_forever, name="status-writer", daemon=True)
        thread.start()
        return thread
