from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from kubecoder_worker.input import WorkerSettings
from kubecoder_worker.setup import github as gh


class _RunRecorder:
    """Stand-in for setup.github.run — records commands without needing a real git binary
    (the CI image has no git; at runtime git is always present in kube-coder-dev)."""

    def __init__(self) -> None:
        self.cmds: list[list[str]] = []

    def __call__(self, cmd: list[str] | str, **_kw: object) -> None:
        assert isinstance(cmd, list)
        self.cmds.append(cmd)

    @property
    def lines(self) -> list[str]:
        return [" ".join(c) for c in self.cmds]


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> _RunRecorder:
    rec = _RunRecorder()
    monkeypatch.setattr(gh, "run", rec)
    return rec


def test_rw_wires_credential_store(
    make_settings: Callable[..., WorkerSettings], tmp_path: Path, recorder: _RunRecorder
) -> None:
    gh.wire_github_auth(make_settings(github_level="rw", home=tmp_path))

    # identity + safe.directory always set; credential helper wired for rw
    assert any("safe.directory" in line for line in recorder.lines)
    assert any("user.name" in line for line in recorder.lines)
    assert any("user.email" in line for line in recorder.lines)
    assert any("credential.helper store" in line for line in recorder.lines)

    creds = tmp_path / ".git-credentials"
    assert "x-access-token:gh-token@github.com" in creds.read_text(encoding="utf-8")
    assert creds.stat().st_mode & 0o777 == 0o600


def test_none_level_wires_no_credentials(
    make_settings: Callable[..., WorkerSettings], tmp_path: Path, recorder: _RunRecorder
) -> None:
    gh.wire_github_auth(make_settings(github_level="none", home=tmp_path))

    assert any("safe.directory" in line for line in recorder.lines)
    assert not any("credential.helper" in line for line in recorder.lines)
    assert not (tmp_path / ".git-credentials").exists()
