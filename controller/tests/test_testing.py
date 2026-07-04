"""CN-08 (TS-CN-08) — the importable controller-app builder's bot-facing Mode-B branch.

``build_controller_app`` ships in ``src`` so a sibling subproject (the bot) can drive the real
controller app in-process. Mode A (``metadata_store=``) is exercised by the ``_client_ctx``-routed
``test_api.py`` tests; this module covers the exact path the bot consumes — Mode B (``root=``)
driven over an httpx ``ASGITransport`` — plus the both/neither usage-error guard.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from kubecoder_controller.metadata import MetadataStore
from kubecoder_controller.testing import (
    SAMPLE_MANIFEST,
    FakeCoreV1,
    build_controller_app,
    write_env,
)

AUTH = {"Authorization": "Bearer test-token"}


def test_root_mode_app_drives_in_process(tmp_path: Path) -> None:
    # TS-CN-08-02: build_controller_app(root=tmp_path) yields a working app — seed an env on the
    # synthesized store, then drive it in-process over httpx ASGITransport with AUTH and get the
    # seeded env back (200). This is exactly the bot's in-process usage.
    built = build_controller_app(root=tmp_path)
    assert isinstance(built.core, FakeCoreV1)
    write_env(
        built.metadata_store,
        "pvginkel-da-abc",
        "pvginkel/DesignAssistant",
        manifest=SAMPLE_MANIFEST,
    )

    async def drive() -> httpx.Response:
        transport = httpx.ASGITransport(app=built.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            return await client.get("/environments", headers=AUTH)

    resp = asyncio.run(drive())
    assert resp.status_code == 200
    repos = {item["repo"] for item in resp.json()["items"]}
    assert "pvginkel/DesignAssistant" in repos


def test_root_mode_requires_auth(tmp_path: Path) -> None:
    # A missing bearer is still rejected through the in-process ASGI path (the synthesized settings
    # carry the test bearer, so the guard is live).
    built = build_controller_app(root=tmp_path)

    async def drive() -> httpx.Response:
        transport = httpx.ASGITransport(app=built.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            return await client.get("/environments")

    assert asyncio.run(drive()).status_code == 401


def test_both_modes_is_usage_error(tmp_path: Path) -> None:
    # TS-CN-08-03: passing BOTH metadata_store= and root= is a usage error → ValueError.
    with pytest.raises(ValueError):
        build_controller_app(metadata_store=MetadataStore(tmp_path / "zfs"), root=tmp_path)


def test_neither_mode_is_usage_error() -> None:
    # TS-CN-08-03: passing NEITHER metadata_store= nor root= is a usage error → ValueError.
    with pytest.raises(ValueError):
        build_controller_app()
