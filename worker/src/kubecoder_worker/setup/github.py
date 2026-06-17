"""github-auth step (worker.md R2.1).

Wire ``GH_TOKEN`` into git so operations from ``/work/<repo>`` authenticate at the env's
level. The ro-vs-rw distinction is enforced by the *scope* of the token the controller
injects (``github-ro`` vs ``github-rw`` from the catalog), not by worker logic — the
worker just installs whatever ``GH_TOKEN`` it was given. Level ``none`` (or no token)
wires nothing.

The controller did the initial clone (D045), possibly as a different uid, so we also set
``safe.directory`` to avoid git's dubious-ownership refusal, and a default commit identity
so ``rw`` pushes / operator commits have an author.
"""

from __future__ import annotations

import logging
import os

from kubecoder_contracts import GithubLevel

from ..input import WorkerSettings
from ._run import run

logger = logging.getLogger(__name__)

DEFAULT_GIT_USER_NAME = "KubeCoder"
DEFAULT_GIT_USER_EMAIL = "kubecoder@homelab.local"


def _git_env(settings: WorkerSettings) -> dict[str, str]:
    # HOME drives where `git config --global` (~/.gitconfig) and the credential store land.
    return {**os.environ, "HOME": str(settings.home)}


def wire_github_auth(settings: WorkerSettings) -> None:
    settings.home.mkdir(parents=True, exist_ok=True)
    env = _git_env(settings)

    user_name = os.environ.get("GIT_USER_NAME", DEFAULT_GIT_USER_NAME)
    user_email = os.environ.get("GIT_USER_EMAIL", DEFAULT_GIT_USER_EMAIL)
    run(["git", "config", "--global", "--replace-all", "safe.directory", "*"], env=env)
    run(["git", "config", "--global", "user.name", user_name], env=env)
    run(["git", "config", "--global", "user.email", user_email], env=env)

    level = settings.env.github.level
    if level == GithubLevel.none or not settings.gh_token:
        logger.info("github level=%s; no push/pull token wired", level.value)
        return

    creds = settings.home / ".git-credentials"
    creds.write_text(f"https://x-access-token:{settings.gh_token}@github.com\n", encoding="utf-8")
    creds.chmod(0o600)
    run(["git", "config", "--global", "credential.helper", "store"], env=env)
    logger.info("github level=%s; credential store wired", level.value)
