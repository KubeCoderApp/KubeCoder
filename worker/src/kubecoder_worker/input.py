"""Load the per-env input contract (D003): the mounted ``env.json`` (a
``WorkerEnvConfig``) plus the pod-spec env vars the worker needs at runtime.

The worker never fetches from the controller — everything arrives declaratively via
the mounted ConfigMap + env. See KubeCoderSpecs/api/worker-api.md (input contract).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from kubecoder_contracts import WorkerEnvConfig

DEFAULT_ENV_JSON = "/etc/kubecoder/env.json"
DEFAULT_WORK_ROOT = "/work"
DEFAULT_CONTROL_PORT = 9000


@dataclass(frozen=True)
class WorkerSettings:
    """The fully-resolved runtime inputs: the mounted contract + the pod env bits."""

    env: WorkerEnvConfig
    control_token: str | None
    control_port: int
    home: Path
    work_root: Path
    gh_token: str | None
    # code-tunnel (D042): the per-env writable CLI data dir, and the shared persisted
    # auth dir it seeds from / writes the first login back to.
    vscode_data_dir: Path | None
    vscode_shared_dir: Path | None
    # the status file the controller reads for archival reconcile (D034)
    status_file: Path
    # shared canonical claude.ai OAuth credential (seeded in, refreshes synced back)
    claude_auth_file: Path | None

    @property
    def launch_cwd(self) -> Path:
        """Absolute working dir Claude launches from (``/work/<cwd>``)."""
        return self.work_root / self.env.cwd

    @property
    def tunnel_enabled(self) -> bool:
        return self.env.code_tunnel is not None


def load_env_config(path: str | os.PathLike[str]) -> WorkerEnvConfig:
    return WorkerEnvConfig.model_validate_json(Path(path).read_text(encoding="utf-8"))


def load_settings(
    environ: Mapping[str, str] | None = None,
    *,
    env_json_path: str | None = None,
) -> WorkerSettings:
    """Build :class:`WorkerSettings` from the environment + the mounted ``env.json``."""

    environ = os.environ if environ is None else environ
    path = env_json_path or environ.get("KUBECODER_ENV_JSON", DEFAULT_ENV_JSON)
    env = load_env_config(path)

    # Pod env wins over the contract default for the port (kubelet stamps the real one).
    port_raw = environ.get("KUBECODER_CONTROL_PORT")
    control_port = int(port_raw) if port_raw else (env.control_port or DEFAULT_CONTROL_PORT)

    data_dir = environ.get("VSCODE_CLI_DATA_DIR")
    shared_dir = environ.get("KUBECODER_TUNNEL_AUTH_DIR")
    claude_auth = environ.get("KUBECODER_CLAUDE_AUTH_FILE")
    home = Path(environ.get("HOME", "/root"))
    status_file_env = environ.get("KUBECODER_STATUS_FILE")
    status_file = (
        Path(status_file_env)
        if status_file_env
        else home / ".claude" / "kubecoder" / "status.json"
    )

    return WorkerSettings(
        env=env,
        control_token=environ.get("KUBECODER_CONTROL_TOKEN"),
        control_port=control_port,
        home=home,
        work_root=Path(environ.get("KUBECODER_WORK_ROOT", DEFAULT_WORK_ROOT)),
        gh_token=environ.get("GH_TOKEN"),
        vscode_data_dir=Path(data_dir) if data_dir else None,
        vscode_shared_dir=Path(shared_dir) if shared_dir else None,
        status_file=status_file,
        claude_auth_file=Path(claude_auth) if claude_auth else None,
    )
