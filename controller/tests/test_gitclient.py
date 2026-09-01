from __future__ import annotations

from pathlib import Path

import pytest

from kubecoder_controller.gitclient import (
    GitClient,
    github_repo_url,
    parse_github_repo,
    repo_slug,
)


class Recorder:
    """An injectable git runner that records every argv and returns scriptable stdout.

    ``stdout`` keys on the subcommand verb (e.g. ``clone`` / ``checkout`` / ``remote``) so a
    test can drive a command's output."""

    def __init__(self, stdout: dict[str, str] | None = None) -> None:
        self.cmds: list[list[str]] = []
        self._stdout = stdout or {}

    def __call__(self, cmd: list[str]) -> str:
        self.cmds.append(cmd)
        return self._stdout.get(self._verb(cmd), "")

    @staticmethod
    def _verb(cmd: list[str]) -> str:
        # The subcommand verb is the first token after any leading `-C <dest>` option pair
        # (`checkout`/`remote` prepend `-C <dest>`; a clone is just `git clone …`).
        i = 1
        while i + 1 < len(cmd) and cmd[i] in ("-c", "-C"):
            i += 2
        return cmd[i] if i < len(cmd) else ""


def test_github_repo_url() -> None:
    assert github_repo_url("pvginkel/DesignAssistant") == (
        "https://github.com/pvginkel/DesignAssistant.git"
    )


# --- shared-repo URL→owner/Name parser + slug (slice 058, Q3/CT-02/CT-03) ---------------


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/Owner/Repo",
        "https://github.com/Owner/Repo.git",
        "https://github.com/Owner/Repo/",
    ],
)
def test_parse_github_repo_accepts_https_forms(url: str) -> None:
    # TS-02-01: bare / .git / trailing-slash all parse to owner/Name.
    assert parse_github_repo(url) == "Owner/Repo"


@pytest.mark.parametrize(
    "url",
    [
        "git@github.com:Owner/Repo.git",  # SSH
        "https://gitlab.com/Owner/Repo",  # non-github host
        "https://github.com/Owner",  # missing Name
        "https://github.com/Owner/Repo/extra",  # too many segments
        "http://github.com/Owner/Repo",  # non-https scheme
        "not a url",
    ],
)
def test_parse_github_repo_rejects_non_github_https(url: str) -> None:
    # TS-02-02: a non-github/SSH/malformed url raises (surfaced as ManifestInvalid upstream).
    with pytest.raises(ValueError):  # noqa: PT011 — message shape is not load-bearing here
        parse_github_repo(url)


def test_repo_slug_dedups_by_url_independent_of_mount_path() -> None:
    # TS-02-03 (CT-02): one url → one slug, regardless of any env's chosen mount path.
    assert repo_slug("https://github.com/pvginkel/DesignAssistant.git") == (
        "pvginkel-designassistant"
    )
    # .git / trailing-slash forms of the SAME url derive the SAME slug (the dedup key).
    assert repo_slug("https://github.com/pvginkel/DesignAssistant") == repo_slug(
        "https://github.com/pvginkel/DesignAssistant/"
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
        "git",
        "-C",
        str(dest),
        "remote",
        "set-url",
        "origin",
        "https://github.com/pvginkel/DesignAssistant.git",
    ]


def test_clone_non_github_https_url_is_token_less(tmp_path: Path) -> None:
    # R2/D135: the github.com PAT is a valid credential ONLY for github.com, so a non-github https
    # url is cloned with the url verbatim — no token, no userinfo — and the remote is still reset.
    rec = Recorder()
    dest = tmp_path / "Extra"

    cloned = GitClient("secret-token", run=rec).clone_if_absent(
        "https://gitlab.com/pvginkel/Extra.git", dest
    )

    assert cloned is True
    clone_cmd, remote_cmd = rec.cmds
    assert clone_cmd[-2] == "https://gitlab.com/pvginkel/Extra.git"  # verbatim, no token
    assert "x-access-token" not in clone_cmd[-2]
    assert "@" not in clone_cmd[-2]
    # the reset is unconditional today and stays unconditional — a token-less clone still runs it
    assert remote_cmd == [
        "git",
        "-C",
        str(dest),
        "remote",
        "set-url",
        "origin",
        "https://gitlab.com/pvginkel/Extra.git",
    ]


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com.evil.example/x.git",  # github.com is a label, not the host
        "https://notgithub.com/x",  # host merely ends with the string
    ],
)
def test_clone_lookalike_hosts_are_token_less(url: str, tmp_path: Path) -> None:
    # The security assertion of R2/D135: a bare startswith("https://github.com") would leak the PAT
    # to these hosts; the trailing-slash host guard refuses them. Cloned token-less.
    rec = Recorder()
    dest = tmp_path / "x"

    GitClient("secret-token", run=rec).clone_if_absent(url, dest)

    clone_cmd, remote_cmd = rec.cmds
    assert clone_cmd[-2] == url  # verbatim — no injected userinfo
    assert "x-access-token" not in clone_cmd[-2]
    assert "@" not in clone_cmd[-2]
    assert remote_cmd[:6] == ["git", "-C", str(dest), "remote", "set-url", "origin"]
    assert remote_cmd[-1] == url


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
    # TS-01-02 (CT-01): a present checkout (.git exists), with in-flight uncommitted work, is left
    # exactly as-is — zero git commands run AND the seeded sentinel survives byte-for-byte (the
    # unit-layer proxy that catches a mutation made off the recorded runner).
    rec = Recorder()
    dest = tmp_path / "DesignAssistant"
    (dest / ".git").mkdir(parents=True)
    sentinel = dest / "in-flight.txt"
    sentinel.write_text("uncommitted work", encoding="utf-8")

    cloned = GitClient("tok", run=rec).clone_if_absent(
        "https://github.com/pvginkel/DesignAssistant.git", dest
    )

    assert cloned is False
    assert rec.cmds == []  # D045/D090: an existing checkout is never pulled/fetched/reset
    assert sentinel.read_text(encoding="utf-8") == "uncommitted work"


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
