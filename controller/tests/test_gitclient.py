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


# The deployment's ``github.cloneHost``: the shipped default and a retargeted GHE deployment.
# Every clone-side rule is stated against whichever one is configured (slice 202, D135).
_HOSTS = ["github.com", "ghe.example"]


@pytest.mark.parametrize("host", _HOSTS)
def test_github_repo_url_builds_on_the_configured_host(host: str) -> None:
    assert github_repo_url("pvginkel/DesignAssistant", host) == (
        f"https://{host}/pvginkel/DesignAssistant.git"
    )


# --- shared-repo URL→owner/Name parser + slug (slice 058, Q3/CT-02/CT-03) ---------------


@pytest.mark.parametrize("host", _HOSTS)
@pytest.mark.parametrize("suffix", ["", ".git", "/"])
def test_parse_github_repo_accepts_https_forms(host: str, suffix: str) -> None:
    # TS-02-01: bare / .git / trailing-slash all parse to owner/Name, on the configured host.
    assert parse_github_repo(f"https://{host}/Owner/Repo{suffix}", host) == "Owner/Repo"


@pytest.mark.parametrize("host", _HOSTS)
@pytest.mark.parametrize(
    "url",
    [
        "git@{host}:Owner/Repo.git",  # SSH
        "https://gitlab.com/Owner/Repo",  # another host entirely
        "https://{host}/Owner",  # missing Name
        "https://{host}/Owner/Repo/extra",  # too many segments
        "http://{host}/Owner/Repo",  # non-https scheme
        "not a url",
    ],
)
def test_parse_github_repo_rejects_anything_but_configured_host_https(url: str, host: str) -> None:
    # TS-02-02: an off-host/SSH/malformed url raises (surfaced as ManifestInvalid upstream).
    with pytest.raises(ValueError):  # noqa: PT011 — message shape is not load-bearing here
        parse_github_repo(url.format(host=host), host)


def test_parse_github_repo_rejects_github_com_when_retargeted() -> None:
    # cloneHost is the WHOLE rule, not a widening: a GHE deployment refuses github.com itself.
    with pytest.raises(ValueError):  # noqa: PT011 — message shape is not load-bearing here
        parse_github_repo("https://github.com/Owner/Repo", "ghe.example")


@pytest.mark.parametrize("host", _HOSTS)
def test_repo_slug_dedups_by_url_independent_of_mount_path(host: str) -> None:
    # TS-02-03 (CT-02): one url → one slug, regardless of any env's chosen mount path.
    assert repo_slug(f"https://{host}/pvginkel/DesignAssistant.git", host) == (
        "pvginkel-designassistant"
    )
    # .git / trailing-slash forms of the SAME url derive the SAME slug (the dedup key).
    assert repo_slug(f"https://{host}/pvginkel/DesignAssistant", host) == repo_slug(
        f"https://{host}/pvginkel/DesignAssistant/", host
    )


@pytest.mark.parametrize("host", _HOSTS)
def test_clone_injects_token_then_resets_remote(host: str, tmp_path: Path) -> None:
    rec = Recorder()
    git = GitClient("secret-token", host, run=rec)
    dest = tmp_path / "DesignAssistant"
    url = f"https://{host}/pvginkel/DesignAssistant.git"

    cloned = git.clone_if_absent(url, dest)

    assert cloned is True
    clone_cmd, remote_cmd = rec.cmds
    # a FULL clone (never shallow — D045/D060) using the tokenised URL
    assert clone_cmd[:2] == ["git", "clone"]
    assert "--depth" not in clone_cmd
    assert f"x-access-token:secret-token@{host}" in clone_cmd[-2]
    assert clone_cmd[-1] == str(dest)
    # the remote is reset to the clean, token-less URL so no credential lands on ZFS
    assert remote_cmd == ["git", "-C", str(dest), "remote", "set-url", "origin", url]


@pytest.mark.parametrize(
    ("host", "other"), [("github.com", "gitlab.com"), ("ghe.example", "github.com")]
)
def test_clone_off_host_https_url_is_token_less(host: str, other: str, tmp_path: Path) -> None:
    # R2/D135: the PAT is a valid credential ONLY for the configured host, so an https url on any
    # other host — github.com included, once the deployment has retargeted — is cloned with the
    # url verbatim (no token, no userinfo) and the remote is still reset.
    rec = Recorder()
    dest = tmp_path / "Extra"
    url = f"https://{other}/pvginkel/Extra.git"

    cloned = GitClient("secret-token", host, run=rec).clone_if_absent(url, dest)

    assert cloned is True
    clone_cmd, remote_cmd = rec.cmds
    assert clone_cmd[-2] == url  # verbatim, no token
    assert "x-access-token" not in clone_cmd[-2]
    assert "@" not in clone_cmd[-2]
    # the reset is unconditional today and stays unconditional — a token-less clone still runs it
    assert remote_cmd == ["git", "-C", str(dest), "remote", "set-url", "origin", url]


@pytest.mark.parametrize("host", _HOSTS)
@pytest.mark.parametrize(
    "url",
    [
        "https://{host}.evil.example/x.git",  # the configured host is a label, not the host
        "https://not{host}/x",  # host merely ends with the string
    ],
)
def test_clone_lookalike_hosts_are_token_less(url: str, host: str, tmp_path: Path) -> None:
    # The security assertion of R2/D135: a bare startswith("https://" + host) would leak the PAT
    # to these hosts; the trailing-slash host guard refuses them. Cloned token-less.
    rec = Recorder()
    dest = tmp_path / "x"
    url = url.format(host=host)

    GitClient("secret-token", host, run=rec).clone_if_absent(url, dest)

    clone_cmd, remote_cmd = rec.cmds
    assert clone_cmd[-2] == url  # verbatim — no injected userinfo
    assert "x-access-token" not in clone_cmd[-2]
    assert "@" not in clone_cmd[-2]
    assert remote_cmd[:6] == ["git", "-C", str(dest), "remote", "set-url", "origin"]
    assert remote_cmd[-1] == url


def test_clone_with_ref_passes_branch(tmp_path: Path) -> None:
    rec = Recorder()
    GitClient(None, "github.com", run=rec).clone_if_absent(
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

    cloned = GitClient("tok", "github.com", run=rec).clone_if_absent(
        "https://github.com/pvginkel/DesignAssistant.git", dest
    )

    assert cloned is False
    assert rec.cmds == []  # D045/D090: an existing checkout is never pulled/fetched/reset
    assert sentinel.read_text(encoding="utf-8") == "uncommitted work"


def test_checkout_switches_branch_without_fetch(tmp_path: Path) -> None:
    rec = Recorder()
    dest = tmp_path / "DesignAssistant"
    GitClient("tok", "github.com", run=rec).checkout(dest, "develop")
    # a plain local checkout — no fetch/pull, no token (objects already fetched by the clone)
    assert rec.cmds == [["git", "-C", str(dest), "checkout", "develop"]]


def test_run_failure_propagates(tmp_path: Path) -> None:
    def boom(_cmd: list[str]) -> str:
        raise RuntimeError("git exploded")

    with pytest.raises(RuntimeError):
        GitClient("tok", "github.com", run=boom).clone_if_absent(
            "https://github.com/pvginkel/X.git", tmp_path / "X"
        )
