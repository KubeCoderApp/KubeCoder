"""The code-tunnel capability (D042/D061) — one shared identity across all envs.

Wraps the VS Code CLI ``code tunnel --name <env-id> --accept-server-license-terms``. Auth
is a single device login, ever: the worker runs the CLI against a **per-pod writable copy**
(``~/.vscode-cli-data``, an emptyDir — the CLI can't share writers) seeded from a **shared
persisted dir in the env's ZFS home** (``~/.vscode-cli-shared``; file-keychain, unencrypted).
On start it seeds the per-pod copy from the shared dir; the first-ever login
(``login_required``) is written back to the shared dir so every subsequent env starts
``active`` with no prompt. This tiny seed/writeback is the only "syncing" that remains.

The process is long-lived; a reader thread parses its output to drive the state machine.
The exact stdout patterns (device-code line, tunnel URL line) are verified against the real
CLI during the de-risk test — they are isolated in the regexes below for easy adjustment.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
import time

from kubecoder_contracts import TunnelState, TunnelStatus

from ..fsutil import mirror_dir
from ..input import WorkerSettings

logger = logging.getLogger(__name__)

# VS Code tunnel names are capped at 20 chars (lowercase alnum + hyphen).
TUNNEL_NAME_MAX = 20

# Parsed from the CLI's stdout. Refined against the real CLI in de-risk B.
_DEVICE_URI_RE = re.compile(r"(https://\S*github\.com/login/device)")
_USER_CODE_RE = re.compile(r"\b([A-Z0-9]{4}-[A-Z0-9]{4})\b")
_TUNNEL_URL_RE = re.compile(r"(https://vscode\.dev/tunnel/\S+)")

STARTUP_WAIT_SECONDS = 4.0


class CodeTunnel:
    def __init__(self, settings: WorkerSettings) -> None:
        self._settings = settings
        self._cfg = settings.env.code_tunnel
        self._lock = threading.Lock()
        self._status = TunnelStatus(state=TunnelState.inactive)
        self._proc: subprocess.Popen[str] | None = None
        self._reader: threading.Thread | None = None

    @property
    def enabled(self) -> bool:
        return self._cfg is not None

    @property
    def tunnel_name(self) -> str | None:
        if not self._cfg:
            return None
        name = self._cfg.tunnel_name
        if len(name) > TUNNEL_NAME_MAX:
            # VS Code rejects >20-char names. The controller should generate a short
            # unique name; truncate as a safety net (and warn) so we don't hard-fail.
            truncated = name[:TUNNEL_NAME_MAX].rstrip("-")
            logger.warning("tunnel name %r > %d chars; using %r", name, TUNNEL_NAME_MAX, truncated)
            return truncated
        return name

    def status(self) -> TunnelStatus:
        with self._lock:
            return self._status

    def _set(self, status: TunnelStatus) -> None:
        with self._lock:
            self._status = status

    # -- shared-identity seeding (D042) ----------------------------------------------------

    def _seed_from_shared(self) -> None:
        data, shared = self._settings.vscode_data_dir, self._settings.vscode_shared_dir
        if not data or not shared:
            return
        data.mkdir(parents=True, exist_ok=True)
        if shared.is_dir() and any(shared.iterdir()):
            mirror_dir(shared, data)
            logger.info("seeded tunnel data dir from shared auth")

    def _writeback_to_shared(self) -> None:
        data, shared = self._settings.vscode_data_dir, self._settings.vscode_shared_dir
        if not data or not shared or not data.is_dir():
            return
        shared.mkdir(parents=True, exist_ok=True)
        mirror_dir(data, shared)
        logger.info("wrote tunnel auth back to shared dir")

    # -- process management ----------------------------------------------------------------

    def _tunnel_env(self) -> dict[str, str]:
        env = {**os.environ}
        if self._settings.vscode_data_dir:
            env["VSCODE_CLI_DATA_DIR"] = str(self._settings.vscode_data_dir)
        env["VSCODE_CLI_USE_FILE_KEYCHAIN"] = "1"
        env["VSCODE_CLI_DISABLE_KEYCHAIN_ENCRYPT"] = "1"
        return env

    def _running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> TunnelStatus:
        assert self._cfg is not None
        if self._running():
            return self.status()

        self._seed_from_shared()
        cmd = ["code", "tunnel", "--name", self.tunnel_name, "--accept-server-license-terms"]
        logger.info("starting tunnel: %s", " ".join(cmd))
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env=self._tunnel_env(),
        )
        self._set(TunnelStatus(state=TunnelState.starting))
        self._reader = threading.Thread(target=self._read_output, name="tunnel-reader", daemon=True)
        self._reader.start()

        # Give it a moment to surface an immediate login prompt or URL before answering.
        deadline = time.monotonic() + STARTUP_WAIT_SECONDS
        while time.monotonic() < deadline:
            if self.status().state in (TunnelState.active, TunnelState.login_required):
                break
            time.sleep(0.1)
        return self.status()

    def _read_output(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        for raw in self._proc.stdout:
            line = raw.rstrip()
            if not line:
                continue
            logger.info("tunnel> %s", line)
            self._handle_line(line)
        # process exited
        if self.status().state is not TunnelState.inactive:
            self._set(TunnelStatus(state=TunnelState.inactive))
        logger.info("tunnel process exited")

    def _handle_line(self, line: str) -> None:
        url = _TUNNEL_URL_RE.search(line)
        if url:
            self._set(TunnelStatus(state=TunnelState.active, url=url.group(1)))
            # Persist auth to the shared identity dir whenever we reach active (the token
            # may have just been obtained or refreshed), so other env pods reuse it.
            self._writeback_to_shared()
            return

        uri = _DEVICE_URI_RE.search(line)
        code = _USER_CODE_RE.search(line)
        if uri and code:
            self._set(
                TunnelStatus(
                    state=TunnelState.login_required,
                    verification_uri=uri.group(1),
                    user_code=code.group(1),
                )
            )

    def stop(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None
        self._set(TunnelStatus(state=TunnelState.inactive))
