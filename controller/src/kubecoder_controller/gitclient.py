"""Git clone helper — the controller's working clone of each env's repos (R5/D045).

The controller (not the worker) clones every repo onto the env's ZFS folder before composing
the pod: the primary repo into ``<work>/<RepoName>`` and each manifest-declared extra repo into
``<work>/<path>``. It is a **full** working clone — never shallow: this checkout *is* the
durable environment (D045) and the env does real git work in it, and there is no separate
shallow "peek" to read the config (a missing config is just defaulted in — D060), so a shallow
clone would have no purpose. It clones with the controller's own read-only GitHub token, then
resets the remote to the clean (token-less) URL so no credential is ever written to ZFS — the
worker wires push/pull auth at runtime from the per-env ``github`` level (D031).

A present checkout is **never** pulled/fetched/reset on **any** path — create bring-up and
``/start`` alike (D045/D090): the ZFS folder is durable and may hold in-flight work, so the
controller only ever clones what is **missing** and leaves a present checkout exactly as it was.

``git`` is shelled out through an injectable runner, which the unit tests replace to record the
commands rather than clone over the network. The runner returns the captured stdout; a non-zero
exit raises :class:`GitError`.
"""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Callable
from pathlib import Path

from .naming import slugify

logger = logging.getLogger(__name__)

HTTPS_PREFIX = "https://"


def _clone_url_prefix(host: str) -> str:
    """``https://<host>/`` — the only host+scheme a clone URL may take (Q3), built from the
    deployment's configured ``github.cloneHost``. The trailing ``/`` is load-bearing: without it a
    look-alike host (``<host>.evil.example``, ``not<host>``) matches a ``startswith`` guard."""
    return f"{HTTPS_PREFIX}{host}/"


class GitError(Exception):
    """A git invocation failed (non-zero exit)."""


def github_repo_url(repo: str, host: str) -> str:
    """The clean clone URL for an ``owner/Name`` reference on the configured clone host."""
    return f"{HTTPS_PREFIX}{host}/{repo}.git"


def parse_github_repo(url: str, host: str) -> str:
    """Parse a GitHub HTTPS clone URL to its ``owner/Name`` (Q3: GitHub-HTTPS only — the inverse of
    :func:`github_repo_url`).

    Accepts ``https://<host>/<owner>/<Name>`` on the configured clone host, with an optional
    ``.git`` suffix and an optional trailing ``/``. Raises :class:`ValueError` on any other
    host/scheme/SSH form, or a URL that does not yield exactly two non-empty ``owner``/``Name``
    segments — surfaced as ``ManifestInvalid`` by ``validate_shared_repos``. Deliberately NOT a
    general multi-host/SSH parser."""
    prefix = _clone_url_prefix(host)
    if not url.startswith(prefix):
        raise ValueError(
            f"shared repo url {url!r} must be a {host} HTTPS url ({prefix}<owner>/<Name>)"
        )
    rest = url[len(prefix) :].strip("/")
    if rest.endswith(".git"):
        rest = rest[: -len(".git")]
    parts = rest.split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError(f"shared repo url {url!r} does not parse to a clean owner/Name")
    return f"{parts[0]}/{parts[1]}"


def repo_slug(url: str, host: str) -> str:
    """The dedup slug for a shared repo: ``slugify(parse_github_repo(url, host))`` (CT-02/CT-03).
    The SINGLE derivation the clone side (``storage.shared_repo_dir``), the mount side
    (``podcomposer``), the annotation, and the detector all call, so a shared clone's dir and its
    hostPath mount cannot drift (m4). Raises :class:`ValueError` (via :func:`parse_github_repo`) on
    an unparseable url."""
    return slugify(parse_github_repo(url, host))


def _label(cmd: list[str]) -> str:
    """``git <verb>`` for the error message — skip any leading `-c <value>` / `-C <dest>`
    option pairs (``checkout`` and ``remote set-url`` prepend them) so the label names the actual
    subcommand verb (e.g. ``git pull``) rather than ``git -c`` / ``git -C``."""
    i = 1
    while i + 1 < len(cmd) and cmd[i] in ("-c", "-C"):
        i += 2
    return " ".join(cmd[:1] + cmd[i : i + 1])


def _default_run(cmd: list[str]) -> str:
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise GitError(f"`{_label(cmd)}` failed ({result.returncode}): {result.stderr.strip()}")
    return result.stdout


class GitClient:
    def __init__(
        self,
        token: str | None,
        clone_host: str,
        *,
        run: Callable[[list[str]], str] = _default_run,
    ) -> None:
        self._token = token
        self._clone_host = clone_host
        self._run = run

    def _with_token(self, url: str) -> str:
        """Embed the controller's read-only token into a clone URL on the configured host (D135).

        The token can read every private repo of the account, so it is embedded ONLY when the URL's
        host is the deployment's ``github.cloneHost`` — the one host it is a valid credential for.
        The :func:`_clone_url_prefix` guard carries a trailing ``/`` so a look-alike host
        (``<host>.evil.example``, ``not<host>``) cannot match. Any other URL — an https url on
        another host, or any non-https form — is returned unchanged and cloned token-less; a
        private repo elsewhere therefore simply fails to clone (:class:`GitError`), which is
        correct."""
        prefix = _clone_url_prefix(self._clone_host)
        if not self._token or not url.startswith(prefix):
            return url
        rest = url[len(HTTPS_PREFIX) :]
        return f"{HTTPS_PREFIX}x-access-token:{self._token}@{rest}"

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
