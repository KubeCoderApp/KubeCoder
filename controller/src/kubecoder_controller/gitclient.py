"""Git clone helper — the controller's working clone of each env's repos (R5/D045).

The controller (not the worker) clones every repo onto the env's ZFS folder before composing
the pod: the primary repo into ``<work>/<RepoName>`` and each manifest-declared extra repo into
``<work>/<path>``. It is a **full** working clone — never shallow: this checkout *is* the
durable environment (D045) and the env does real git work in it, and there is no separate
shallow "peek" to read the config (a missing config is just defaulted in — D060), so a shallow
clone would have no purpose. It clones with the controller's own read-only GitHub token, then
resets the remote to the clean (token-less) URL so no credential is ever written to ZFS — the
worker wires push/pull auth at runtime from the per-env ``github`` level (D031).

A present checkout is **never** pulled/fetched/reset on **any** path — create bring-up,
``/start``, and sync alike (D045/D090): the ZFS folder is durable and may hold in-flight work,
so the controller only ever clones what is **missing** and leaves a present checkout exactly as
it was. :meth:`GitClient.sync_repo` is the sync-path entry point and is itself a thin
clone-if-absent shim: clone a missing repo, leave a present one untouched.

``git`` is shelled out and the runner is injectable, so the unit tests never need a real git
(the CI image has none). The runner returns the captured stdout; a non-zero exit raises
:class:`GitError`.
"""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger(__name__)

GITHUB_HTTPS_PREFIX = "https://"


class GitError(Exception):
    """A git invocation failed (non-zero exit)."""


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

    def sync_repo(self, url: str, dest: Path, ref: str | None = None) -> bool:
        """Clone ``dest`` if it is absent; leave a present checkout exactly as-is.

        The sync path is a light touch (D045/D090): it reconciles the on-disk checkout to the
        manifest by **cloning what is missing only**. A present checkout — clean or with
        in-flight uncommitted work — is **never** pulled, fetched, or reset; this is the same
        never-pull rule :meth:`clone_if_absent` follows, so ``sync_repo`` is a thin shim over
        it. Returns True if a clone happened, False if the checkout was already present (no git
        command runs in that case)."""
        if (dest / ".git").is_dir():
            return False
        self.clone_if_absent(url, dest, ref)
        return True
