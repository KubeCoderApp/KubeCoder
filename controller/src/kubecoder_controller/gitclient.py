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

from .naming import slugify

logger = logging.getLogger(__name__)

GITHUB_HTTPS_PREFIX = "https://"
# The only host+scheme a shared extra-repo URL may take (Q3): the clone path embeds a github.com
# PAT (works only for github.com HTTPS), so extra-repo URLs are effectively github.com HTTPS.
GITHUB_HTTPS_HOST_PREFIX = "https://github.com/"


class GitError(Exception):
    """A git invocation failed (non-zero exit)."""


def github_repo_url(repo: str) -> str:
    """The clean clone URL for an ``owner/Name`` reference."""
    return f"{GITHUB_HTTPS_PREFIX}github.com/{repo}.git"


def parse_github_repo(url: str) -> str:
    """Parse a GitHub HTTPS clone URL to its ``owner/Name`` (Q3: GitHub-HTTPS only — the inverse of
    :func:`github_repo_url`).

    Accepts ``https://github.com/<owner>/<Name>`` with an optional ``.git`` suffix and an optional
    trailing ``/``. Raises :class:`ValueError` on any other host/scheme/SSH form, or a URL that does
    not yield exactly two non-empty ``owner``/``Name`` segments — surfaced as ``ManifestInvalid`` by
    ``validate_shared_repos``. Deliberately NOT a general multi-host/SSH parser."""
    if not url.startswith(GITHUB_HTTPS_HOST_PREFIX):
        raise ValueError(
            f"shared repo url {url!r} must be a github.com HTTPS url "
            "(https://github.com/<owner>/<Name>)"
        )
    rest = url[len(GITHUB_HTTPS_HOST_PREFIX) :].strip("/")
    if rest.endswith(".git"):
        rest = rest[: -len(".git")]
    parts = rest.split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError(
            f"shared repo url {url!r} does not parse to a clean owner/Name"
        )
    return f"{parts[0]}/{parts[1]}"


def repo_slug(url: str) -> str:
    """The dedup slug for a shared repo: ``slugify(parse_github_repo(url))`` (CT-02/CT-03). The
    SINGLE derivation the clone side (``storage.shared_repo_dir``), the mount side
    (``podcomposer``), the annotation, and the detector all call, so a shared clone's dir and its
    hostPath mount cannot drift (m4). Raises :class:`ValueError` (via :func:`parse_github_repo`) on
    an unparseable url."""
    return slugify(parse_github_repo(url))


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
        """Embed the controller's read-only token into a github.com HTTPS clone URL (D135).

        The token can read every private ``pvginkel`` repo, so it is embedded ONLY when the URL's
        host is github.com — the one host it is a valid credential for. The
        ``GITHUB_HTTPS_HOST_PREFIX`` guard carries a trailing ``/`` so a look-alike host
        (``github.com.evil.example``, ``notgithub.com``) cannot match. Any other URL — a non-github
        https url, or any non-https form — is returned unchanged and cloned token-less; a private
        non-github repo therefore simply fails to clone (:class:`GitError`), which is correct."""
        if not self._token or not url.startswith(GITHUB_HTTPS_HOST_PREFIX):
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

    def disable_auto_gc(self, dest: Path) -> None:
        """Set the clone's LOCAL ``gc.auto=0`` (``git -C <dest> config gc.auto 0``) so in-pod git
        never auto-GCs a shared clone under concurrent multi-env access (CT-14). Run once at clone
        time; the controller GCs the shared clones weekly instead (:mod:`shared_repo_gc`)."""
        self._run(["git", "-C", str(dest), "config", "gc.auto", "0"])
        logger.info("disabled auto-gc on shared clone %s", dest)

    def gc(self, dest: Path) -> None:
        """Run ``git gc`` on a shared clone (``dest`` is an absolute path).

        The controller runs as root over a ``home_uid``-owned clone, so a bare ``git gc`` fails
        with 'detected dubious ownership' (probe-confirmed). ``-c safe.directory=<abs clone path>``
        — scoped to the EXACT path, NOT ``'*'`` — suppresses that refusal (REQ-GC-OWN)."""
        abs_dest = str(dest)
        self._run(["git", "-c", f"safe.directory={abs_dest}", "-C", abs_dest, "gc"])
        logger.info("ran git gc on shared clone %s", abs_dest)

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
