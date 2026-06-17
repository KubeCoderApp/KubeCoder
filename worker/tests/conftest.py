from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from kubecoder_contracts import (
    WorkerCodeTunnel,
    WorkerEnvConfig,
    WorkerGithub,
    WorkerPreamble,
)
from kubecoder_worker.context import WorkerContext, build_context
from kubecoder_worker.input import WorkerSettings


def _make_settings(
    *,
    control_token: str | None = "env-token",
    tunnel: bool = True,
    tunnel_name: str = "ns-proj-abc123",
    github_level: str = "rw",
    home: Path | None = None,
    vscode_data_dir: Path | None = None,
    vscode_shared_dir: Path | None = None,
    status_file: Path | None = None,
    claude_auth_file: Path | None = None,
) -> WorkerSettings:
    home = home or Path("/tmp/kubecoder-test-home")
    env = WorkerEnvConfig(
        env_id="ns-proj-abc123",
        cwd="proj",
        github=WorkerGithub(level=github_level),  # type: ignore[arg-type]
        code_tunnel=(
            WorkerCodeTunnel(auto_start=False, tunnel_name=tunnel_name) if tunnel else None
        ),
        preamble=WorkerPreamble(facts=[]),
        setup=[],
        control_port=9000,
    )
    return WorkerSettings(
        env=env,
        control_token=control_token,
        control_port=9000,
        home=home,
        work_root=Path("/work"),
        gh_token="gh-token",
        vscode_data_dir=vscode_data_dir,
        vscode_shared_dir=vscode_shared_dir,
        status_file=status_file or home / ".claude" / "kubecoder" / "status.json",
        claude_auth_file=claude_auth_file,
    )


@pytest.fixture
def make_settings() -> Callable[..., WorkerSettings]:
    return _make_settings


@pytest.fixture
def make_context() -> Callable[..., WorkerContext]:
    def _factory(**kwargs: object) -> WorkerContext:
        return build_context(_make_settings(**kwargs))  # type: ignore[arg-type]

    return _factory
