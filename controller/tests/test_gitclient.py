from __future__ import annotations

from pathlib import Path

import pytest

from kubecoder_controller.gitclient import GitClient, github_repo_url


class Recorder:
    def __init__(self) -> None:
        self.cmds: list[list[str]] = []

    def __call__(self, cmd: list[str]) -> None:
        self.cmds.append(cmd)


def test_github_repo_url() -> None:
    assert github_repo_url("pvginkel/DesignAssistant") == (
        "https://github.com/pvginkel/DesignAssistant.git"
    )


def test_clone_injects_token_then_resets_remote(tmp_path: Path) -> None:
    rec = Recorder()
    git = GitClient("secret-token", run=rec)
    dest = tmp_path / "DesignAssistant"

    cloned = git.clone_if_absent("https://github.com/pvginkel/DesignAssistant.git", dest)

    assert cloned is True
    clone_cmd, remote_cmd = rec.cmds
    # a FULL clone (never shallow — D045/D060) using the tokenised URL
    assert clone_cmd[:2] == ["git", "clone"]
    assert "--depth" not in clone_cmd
    assert "x-access-token:secret-token@github.com" in clone_cmd[-2]
    assert clone_cmd[-1] == str(dest)
    # the remote is reset to the clean, token-less URL so no credential lands on ZFS
    assert remote_cmd == [
        "git", "-C", str(dest), "remote", "set-url", "origin",
        "https://github.com/pvginkel/DesignAssistant.git",
    ]


def test_clone_with_ref_passes_branch(tmp_path: Path) -> None:
    rec = Recorder()
    GitClient(None, run=rec).clone_if_absent(
        "https://github.com/pvginkel/Extra.git", tmp_path / "Extra", ref="develop"
    )
    assert "--branch" in rec.cmds[0]
    assert rec.cmds[0][rec.cmds[0].index("--branch") + 1] == "develop"
    # no token configured → URL is left clean
    assert "x-access-token" not in rec.cmds[0][-2]


def test_present_checkout_is_never_pulled(tmp_path: Path) -> None:
    rec = Recorder()
    dest = tmp_path / "DesignAssistant"
    (dest / ".git").mkdir(parents=True)

    cloned = GitClient("tok", run=rec).clone_if_absent(
        "https://github.com/pvginkel/DesignAssistant.git", dest
    )

    assert cloned is False
    assert rec.cmds == []  # D045: an existing checkout is left untouched


def test_checkout_switches_branch_without_fetch(tmp_path: Path) -> None:
    rec = Recorder()
    dest = tmp_path / "DesignAssistant"
    GitClient("tok", run=rec).checkout(dest, "develop")
    # a plain local checkout — no fetch/pull, no token (objects already fetched by the clone)
    assert rec.cmds == [["git", "-C", str(dest), "checkout", "develop"]]


def test_run_failure_propagates(tmp_path: Path) -> None:
    def boom(_cmd: list[str]) -> None:
        raise RuntimeError("git exploded")

    with pytest.raises(RuntimeError):
        GitClient("tok", run=boom).clone_if_absent(
            "https://github.com/pvginkel/X.git", tmp_path / "X"
        )
