"""Git clone helper — the controller's working clone of each env's repos (R5/D045).

The controller (not the worker) clones every repo onto the env's ZFS folder before composing
the pod: the primary repo into ``<work>/<RepoName>`` and each manifest-declared extra repo into
``<work>/<path>``. It is a **full** working clone — never shallow: this checkout *is* the
durable environment (D045) and the env does real git work in it, and there is no separate
shallow "peek" to read the config (a missing config is just defaulted in — D060), so a shallow
clone would have no purpose. It clones with the controller's own read-only GitHub token, then
resets the remote to the clean (token-less) URL so no credential is ever written to ZFS — the
worker wires push/pull auth at runtime from the per-env ``github`` level (D031).

During create bring-up and ``/start`` a present checkout is **never** pulled/fetched (D045):
the ZFS folder is durable and may hold in-flight work, so re-bring-up only clones what is
missing. The deliberate exception is :meth:`GitClient.sync_repo`, the **sync-path-only**
fast-forward pull (slice 006): a user-invoked sync fast-forwards a present checkout in place
(skipping any dirty/diverged repo), but :meth:`clone_if_absent` keeps its never-pull rule.

``git`` is shelled out and the runner is injectable, so the unit tests never need a real git
(the CI image has none). The runner returns the captured stdout (``sync_repo`` reads the
porcelain status + the current branch); a non-zero exit raises :class:`GitError`.
"""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from kubecoder_contracts import RepoSyncOutcome

logger = logging.getLogger(__name__)

GITHUB_HTTPS_PREFIX = "https://"
_DETACHED_HEAD = "HEAD"
_UP_TO_DATE = "Already up to date."


class GitError(Exception):
    """A git invocation failed (non-zero exit)."""


@dataclass(frozen=True)
class RepoSync:
    """The result of a single :meth:`GitClient.sync_repo` (the sync-path ff pull/clone)."""

    outcome: RepoSyncOutcome
    reason: str | None = None  # populated only for `skipped`


def github_repo_url(repo: str) -> str:
    """The clean clone URL for an ``owner/Name`` reference."""
    return f"{GITHUB_HTTPS_PREFIX}github.com/{repo}.git"


def _label(cmd: list[str]) -> str:
    """``git <verb>`` for the error message — skip any leading `-c <value>` / `-C <dest>`
    option pairs (the existing-checkout sync ops prepend them) so the label names the actual
    subcommand verb (e.g. ``git pull``) rather than ``git -c`` / ``git -C``."""
    i = 1
    while i + 1 < len(cmd) and cmd[i] in ("-c", "-C"):
        i += 2
    return " ".join(cmd[:1] + cmd[i : i + 1])


def _default_run(cmd: list[str]) -> str:
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise GitError(
            f"`{_label(cmd)}` failed ({result.returncode}): {result.stderr.strip()}"
        )
    return result.stdout


class GitClient:
    def __init__(
        self, token: str | None = None, *, run: Callable[[list[str]], str] = _default_run
    ) -> None:
        self._token = token
        self._run = run

    def _with_token(self, url: str) -> str:
        """Embed the controller's read-only token into an ``https://`` URL for the clone."""
        if not self._token or not url.startswith(GITHUB_HTTPS_PREFIX):
            return url
        rest = url[len(GITHUB_HTTPS_PREFIX) :]
        return f"{GITHUB_HTTPS_PREFIX}x-access-token:{self._token}@{rest}"

    @staticmethod
    def _git_in(dest: Path) -> list[str]:
        """Argv prefix for a git op on an *existing* checkout the controller does not own.

        The controller runs as root but the checkout under ``/work/<repo>`` is chowned to the
        env uid after the initial clone, so git's dubious-ownership guard (CVE-2022-24765)
        would trip. ``-c safe.directory=<dest>`` clears it **per-invocation**: it rides argv
        only (mutating no global/user config, persisting nothing to ZFS or ``.git/config``),
        and ``pull``'s internal fetch/merge inherit it via ``GIT_CONFIG_PARAMETERS``."""
        return ["git", "-c", f"safe.directory={dest}", "-C", str(dest)]

    def clone_if_absent(self, url: str, dest: Path, ref: str | None = None) -> bool:
        """Full-clone ``url`` into ``dest`` unless it is already a checkout. Returns True if a
        clone happened, False if the checkout was already present (never pulled — D045)."""
        if (dest / ".git").is_dir():
            logger.info("repo already present at %s; not pulling (D045)", dest)
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        cmd = ["git", "clone"]
        if ref:
            cmd += ["--branch", ref]
        cmd += [self._with_token(url), str(dest)]
        self._run(cmd)
        # Reset the remote to the clean URL so the embedded token never persists on ZFS.
        self._run(["git", "-C", str(dest), "remote", "set-url", "origin", url])
        logger.info("cloned %s into %s", url, dest)
        return True

    def checkout(self, dest: Path, ref: str) -> None:
        """Switch an existing clone to ``ref`` (no fetch/pull — D045). Used to follow a
        default-branch *redirection* manifest (``ref:``) to the repo's real working branch:
        the full clone already fetched every branch's objects, so this needs no network/token.
        Idempotent — ``git checkout`` of the current branch is a no-op."""
        self._run(["git", "-C", str(dest), "checkout", ref])
        logger.info("checked out %s in %s", ref, dest)

    def sync_repo(self, url: str, dest: Path, ref: str | None = None) -> RepoSync:
        """Fast-forward an existing checkout in place, or clone an absent one (slice 006).

        The deliberate, user-invoked exception to D045 — lives on the **sync path only**, and
        never clobbers:

        - absent checkout → :meth:`clone_if_absent` (cloned).
        - any uncommitted change (``git status --porcelain`` non-empty) → **skip the whole
          repo** (the in-flight work is left exactly as-is).
        - a detached HEAD (no branch to fast-forward) → skip.
        - otherwise a ``--ff-only`` pull against the **clean** remote with the token passed
          inline on the command (never via ``remote set-url``, so no credential is written to
          ``.git/config`` on ZFS); a non-fast-forward (diverged remote) fails ``--ff-only`` →
          skip. Never reset/force/discard.
        """
        if not (dest / ".git").is_dir():
            self.clone_if_absent(url, dest, ref)
            return RepoSync(RepoSyncOutcome.cloned)

        porcelain = self._run([*self._git_in(dest), "status", "--porcelain"])
        if porcelain.strip():
            logger.warning("repo at %s has uncommitted changes; skipping sync pull", dest)
            return RepoSync(RepoSyncOutcome.skipped, "uncommitted changes")

        branch = self._run(
            [*self._git_in(dest), "rev-parse", "--abbrev-ref", "HEAD"]
        ).strip()
        if branch == _DETACHED_HEAD:
            logger.warning("repo at %s is in detached HEAD; skipping sync pull", dest)
            return RepoSync(RepoSyncOutcome.skipped, "detached HEAD")

        try:
            # The token rides the argv only (never `remote set-url`), so the clean remote in
            # `.git/config` keeps no credential. git redacts URL userinfo from FETCH_HEAD/reflog.
            output = self._run(
                [*self._git_in(dest), "pull", "--ff-only", self._with_token(url), branch]
            )
        except GitError:
            logger.warning("repo at %s could not fast-forward (diverged); skipping", dest)
            return RepoSync(RepoSyncOutcome.skipped, "remote has diverged (not a fast-forward)")

        if _UP_TO_DATE in output:
            return RepoSync(RepoSyncOutcome.up_to_date)
        logger.info("fast-forwarded %s in %s", url, dest)
        return RepoSync(RepoSyncOutcome.pulled)
