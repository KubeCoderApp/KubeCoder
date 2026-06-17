from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from kubecoder_worker.input import WorkerSettings
from kubecoder_worker.setup.github import wire_github_auth


def _gitconfig(home: Path) -> str:
    return (home / ".gitconfig").read_text(encoding="utf-8")


def test_rw_wires_credential_store(
    make_settings: Callable[..., WorkerSettings], tmp_path: Path
) -> None:
    settings = make_settings(github_level="rw", home=tmp_path)
    wire_github_auth(settings)

    creds = (tmp_path / ".git-credentials").read_text(encoding="utf-8")
    assert "x-access-token:gh-token@github.com" in creds
    cfg = _gitconfig(tmp_path)
    assert "helper = store" in cfg
    assert "user" in cfg  # identity set for commits/pushes


def test_none_level_wires_no_credentials(
    make_settings: Callable[..., WorkerSettings], tmp_path: Path
) -> None:
    settings = make_settings(github_level="none", home=tmp_path)
    wire_github_auth(settings)

    assert not (tmp_path / ".git-credentials").exists()
    # identity + safe.directory still set, but no credential helper
    assert "helper = store" not in _gitconfig(tmp_path)
