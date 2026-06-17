"""Shared claude.ai OAuth identity (one login, reused across env pods).

Claude authenticates via ``~/.claude/.credentials.json`` (a portable ``claudeAiOauth``
blob), the same mechanism the homelab already uses. Like the VS Code tunnel identity
(D042), KubeCoder keeps ONE shared credential reusable across all env pods — but Claude
*rotates* the token (refresh on/near expiry), so a one-time projection goes stale.

So we sync it: seed ``~/.claude/.credentials.json`` from the shared store on startup, then
a watcher writes the refreshed credential back to the shared store whenever Claude updates
it (operator's design). The shared store is ``KUBECODER_CLAUDE_AUTH_FILE`` on persistent
storage; absent it, this is a no-op (Claude falls back to an interactive ``/login`` once).
"""

from __future__ import annotations

import logging
import threading
import time

from .fsutil import copy_file
from .input import WorkerSettings

logger = logging.getLogger(__name__)

WATCH_INTERVAL_SECONDS = 10.0
_CRED_MODE = 0o600


def _local_credentials(settings: WorkerSettings):
    return settings.home / ".claude" / ".credentials.json"


def seed_credentials(settings: WorkerSettings) -> None:
    """Copy the shared credential into ``~/.claude`` so Claude starts authenticated."""

    shared = settings.claude_auth_file
    if not shared or not shared.is_file():
        logger.info("no shared claude credential to seed (first login is interactive)")
        return
    copy_file(shared, _local_credentials(settings), mode=_CRED_MODE)
    logger.info("seeded claude credential from shared store")


class CredentialSync:
    """Watches ``~/.claude/.credentials.json`` and mirrors refreshes to the shared store."""

    def __init__(self, settings: WorkerSettings) -> None:
        self._settings = settings
        self._local = _local_credentials(settings)
        self._shared = settings.claude_auth_file
        self._last_mtime: float | None = None

    def _sync_once(self) -> None:
        if not self._shared or not self._local.is_file():
            return
        mtime = self._local.stat().st_mtime
        if self._last_mtime is not None and mtime == self._last_mtime:
            return
        # local changed (Claude refreshed the token) → publish to the shared store
        copy_file(self._local, self._shared, mode=_CRED_MODE)
        self._last_mtime = mtime
        logger.info("synced refreshed claude credential to shared store")

    def run_forever(self, interval: float = WATCH_INTERVAL_SECONDS) -> None:
        while True:
            try:
                self._sync_once()
            except Exception:  # noqa: BLE001 — best-effort; never crash the worker
                logger.exception("claude credential sync failed")
            time.sleep(interval)

    def start(self) -> threading.Thread | None:
        if not self._shared:
            return None
        thread = threading.Thread(target=self.run_forever, name="claude-cred-sync", daemon=True)
        thread.start()
        return thread
