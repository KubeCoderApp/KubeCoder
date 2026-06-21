from __future__ import annotations

from pathlib import Path

import pytest

from kubecoder_contracts import RepoSyncOutcome
from kubecoder_controller.gitclient import GitClient, GitError, github_repo_url


class Recorder:
    """An injectable git runner that records every argv and returns scriptable stdout.

    ``stdout`` keys on the first two argv tokens after ``git -C <dest>`` (e.g. ``status`` /
    ``rev-parse`` / ``pull``) so a test can drive the porcelain output, the current branch,
    and the pull result. ``fail_on`` makes a matching command raise ``GitError`` (a non-ff
    ``--ff-only`` pull)."""

    def __init__(
        self,
        stdout: dict[str, str] | None = None,
        fail_on: set[str] | None = None,
    ) -> None:
        self.cmds: list[list[str]] = []
        self._stdout = stdout or {}
        self._fail_on = fail_on or set()

    def __call__(self, cmd: list[str]) -> str:
        self.cmds.append(cmd)
        verb = self._verb(cmd)
        if verb in self._fail_on:
            raise GitError(f"`git {verb}` failed (1): boom")
        return self._stdout.get(verb, "")

    @staticmethod
    def _verb(cmd: list[str]) -> str:
        # The subcommand verb is the first token after any leading `-c <value>` / `-C <dest>`
        # option pairs (the existing-checkout sync ops prepend `-c safe.directory=… -C <dest>`;
        # a clone is just `git clone …`).
        i = 1
        while i + 1 < len(cmd) and cmd[i] in ("-c", "-C"):
            i += 2
        return cmd[i] if i < len(cmd) else ""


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
    def boom(_cmd: list[str]) -> str:
        raise RuntimeError("git exploded")

    with pytest.raises(RuntimeError):
        GitClient("tok", run=boom).clone_if_absent(
            "https://github.com/pvginkel/X.git", tmp_path / "X"
        )


# --- sync_repo (the sync-path ff pull / clone; slice 006) ------------------------------


def test_sync_repo_clones_an_absent_checkout(tmp_path: Path) -> None:
    # TS-01-01: no .git → full clone via clone_if_absent, outcome `cloned`.
    rec = Recorder()
    dest = tmp_path / "Extra"

    result = GitClient("tok", run=rec).sync_repo(
        "https://github.com/pvginkel/Extra.git", dest, ref="develop"
    )

    assert result.outcome == RepoSyncOutcome.cloned
    assert result.reason is None
    clone_cmd, remote_cmd = rec.cmds
    assert clone_cmd[:2] == ["git", "clone"]
    assert "--branch" in clone_cmd
    assert remote_cmd[:5] == ["git", "-C", str(dest), "remote", "set-url"]


def test_sync_repo_fast_forwards_a_clean_checkout(tmp_path: Path) -> None:
    # TS-01-02: present clean checkout on `develop` → porcelain, rev-parse, ff-only pull;
    # the token is inline on the pull URL and there is NO `remote set-url` on the pull path.
    rec = Recorder(stdout={"rev-parse": "develop\n", "pull": "Updating a1b2..c3d4\n"})
    dest = tmp_path / "DesignAssistant"
    (dest / ".git").mkdir(parents=True)

    result = GitClient("secret-token", run=rec).sync_repo(
        "https://github.com/pvginkel/DesignAssistant.git", dest
    )

    assert result.outcome == RepoSyncOutcome.pulled
    safe = f"safe.directory={dest}"
    assert rec.cmds == [
        ["git", "-c", safe, "-C", str(dest), "status", "--porcelain"],
        ["git", "-c", safe, "-C", str(dest), "rev-parse", "--abbrev-ref", "HEAD"],
        [
            "git",
            "-c",
            safe,
            "-C",
            str(dest),
            "pull",
            "--ff-only",
            "https://x-access-token:secret-token@github.com/pvginkel/DesignAssistant.git",
            "develop",
        ],
    ]
    # the token rides the argv only — never persisted via `remote set-url`
    assert not any("set-url" in c for c in rec.cmds)


def test_sync_repo_skips_a_dirty_checkout(tmp_path: Path) -> None:
    # TS-01-03: any porcelain output → skipped, NO pull command, repo untouched.
    rec = Recorder(stdout={"status": " M file.txt\n"})
    dest = tmp_path / "DesignAssistant"
    (dest / ".git").mkdir(parents=True)

    result = GitClient("tok", run=rec).sync_repo(
        "https://github.com/pvginkel/DesignAssistant.git", dest
    )

    assert result.outcome == RepoSyncOutcome.skipped
    assert result.reason == "uncommitted changes"
    assert rec.cmds == [
        ["git", "-c", f"safe.directory={dest}", "-C", str(dest), "status", "--porcelain"]
    ]


def test_sync_repo_skips_a_diverged_remote(tmp_path: Path) -> None:
    # TS-01-04: `--ff-only` exits non-zero (GitError) → skipped, no reset/force.
    rec = Recorder(stdout={"rev-parse": "develop\n"}, fail_on={"pull"})
    dest = tmp_path / "DesignAssistant"
    (dest / ".git").mkdir(parents=True)

    result = GitClient("tok", run=rec).sync_repo(
        "https://github.com/pvginkel/DesignAssistant.git", dest
    )

    assert result.outcome == RepoSyncOutcome.skipped
    assert result.reason == "remote has diverged (not a fast-forward)"
    # the pull was attempted (carrying the per-invocation safe.directory), but nothing
    # reset/forced afterwards
    pull_cmd = rec.cmds[-1]
    assert pull_cmd[:5] == ["git", "-c", f"safe.directory={dest}", "-C", str(dest)]
    assert pull_cmd[5] == "pull"
    assert not any("reset" in c or "--force" in c for c in rec.cmds)


def test_sync_repo_reports_up_to_date(tmp_path: Path) -> None:
    # TS-01-05: "Already up to date." → up-to-date; any other pull output → pulled.
    rec = Recorder(stdout={"rev-parse": "main\n", "pull": "Already up to date.\n"})
    dest = tmp_path / "DesignAssistant"
    (dest / ".git").mkdir(parents=True)

    result = GitClient("tok", run=rec).sync_repo(
        "https://github.com/pvginkel/DesignAssistant.git", dest
    )

    assert result.outcome == RepoSyncOutcome.up_to_date
    assert result.reason is None


def test_sync_repo_skips_detached_head(tmp_path: Path) -> None:
    # TS-01-06: rev-parse → HEAD (detached) → skipped, no pull attempted.
    rec = Recorder(stdout={"rev-parse": "HEAD\n"})
    dest = tmp_path / "DesignAssistant"
    (dest / ".git").mkdir(parents=True)

    result = GitClient("tok", run=rec).sync_repo(
        "https://github.com/pvginkel/DesignAssistant.git", dest
    )

    assert result.outcome == RepoSyncOutcome.skipped
    assert result.reason == "detached HEAD"
    assert not any("pull" in c for c in rec.cmds)
    # the status + rev-parse reads each carried the per-invocation safe.directory
    safe = f"safe.directory={dest}"
    assert rec.cmds == [
        ["git", "-c", safe, "-C", str(dest), "status", "--porcelain"],
        ["git", "-c", safe, "-C", str(dest), "rev-parse", "--abbrev-ref", "HEAD"],
    ]
