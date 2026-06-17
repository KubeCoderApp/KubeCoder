from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

from kubecoder_worker.claude_auth import CredentialSync, seed_credentials
from kubecoder_worker.input import WorkerSettings


def test_seed_credentials_from_shared(
    make_settings: Callable[..., WorkerSettings], tmp_path: Path
) -> None:
    shared = tmp_path / "shared" / ".credentials.json"
    shared.parent.mkdir(parents=True)
    shared.write_text('{"claudeAiOauth":{"accessToken":"x"}}', encoding="utf-8")
    home = tmp_path / "home"

    seed_credentials(make_settings(home=home, claude_auth_file=shared))

    local = home / ".claude" / ".credentials.json"
    assert local.read_text(encoding="utf-8") == shared.read_text(encoding="utf-8")
    assert local.stat().st_mode & 0o777 == 0o600


def test_seed_credentials_noop_without_shared(
    make_settings: Callable[..., WorkerSettings], tmp_path: Path
) -> None:
    home = tmp_path / "home"
    seed_credentials(make_settings(home=home, claude_auth_file=None))
    assert not (home / ".claude" / ".credentials.json").exists()


def test_credential_sync_writes_refresh_back(
    make_settings: Callable[..., WorkerSettings], tmp_path: Path
) -> None:
    shared = tmp_path / "shared" / ".credentials.json"
    home = tmp_path / "home"
    local = home / ".claude" / ".credentials.json"
    local.parent.mkdir(parents=True)
    local.write_text("v1", encoding="utf-8")

    sync = CredentialSync(make_settings(home=home, claude_auth_file=shared))
    sync._sync_once()  # noqa: SLF001 — exercise the watcher's core
    assert shared.read_text(encoding="utf-8") == "v1"

    # simulate Claude refreshing the token (newer mtime + new content)
    local.write_text("v2", encoding="utf-8")
    os.utime(local, (local.stat().st_atime, local.stat().st_mtime + 5))
    sync._sync_once()  # noqa: SLF001
    assert shared.read_text(encoding="utf-8") == "v2"
