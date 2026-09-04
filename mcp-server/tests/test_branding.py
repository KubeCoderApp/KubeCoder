"""Where the logo comes from at runtime, and the inline icon built from it.

The read has to resolve identically in the wheel-installed container image and in the editable
workspace install this suite runs against — the reason it goes through the installed package rather
than a path relative to the repo root, which resolves in neither.
"""

from __future__ import annotations

import base64
from importlib.resources import files
from pathlib import Path

from kubecoder_mcp.branding import (
    LOGO_BYTES,
    LOGO_MEDIA_TYPE,
    PUBLIC_PATHS,
    SERVER_ICON,
)

COMMITTED_LOGO = Path(__file__).resolve().parents[2] / "assets" / "kubecoder.png"


def test_the_logo_is_read_through_the_installed_package() -> None:
    resource = files("kubecoder_mcp") / "assets" / "kubecoder.png"

    assert resource.is_file()
    assert resource.read_bytes() == LOGO_BYTES


def test_the_packaged_logo_is_the_repos_one_committed_copy() -> None:
    """``assets/kubecoder.png`` at the repo root stays the single committed copy; the package
    reaches it through a relative symlink the wheel build dereferences."""
    assert LOGO_BYTES == COMMITTED_LOGO.read_bytes()


def test_the_server_icon_carries_the_logo_inline() -> None:
    assert SERVER_ICON.mimeType == LOGO_MEDIA_TYPE
    prefix = f"data:{LOGO_MEDIA_TYPE};base64,"
    assert SERVER_ICON.src.startswith(prefix)
    assert base64.b64decode(SERVER_ICON.src.removeprefix(prefix)) == LOGO_BYTES


def test_the_public_paths_are_the_three_a_connector_probes() -> None:
    assert PUBLIC_PATHS == {"/", "/favicon.png", "/favicon.ico"}
