"""Shared fixtures for the controller tests.

The fakes, builders, and sample data that let a test stand up a realistic controller runtime —
config, a temp ZFS share with env folders, a fake k8s client, a fake repo fetcher — live in the
importable :mod:`kubecoder_controller.testing` module (so a sibling subproject like the bot can
drive the real app in-process, CN-08). This conftest re-exports the full set every ``from .conftest
import …`` relies on, and keeps the three pytest fixtures (``config``/``settings``/
``metadata_store``) that wrap the sample data over ``tmp_path``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.metadata import MetadataStore
from kubecoder_controller.testing import (
    PLACEMENT_NODE_LABELS,
    SAMPLE_CONFIG,
    SAMPLE_MANIFEST,
    ControllerApp,
    FakeCoreV1,
    FakeRbacV1,
    FakeRepoFetcher,
    InlineExecutor,
    RecordingGit,
    _api_exception,
    build_controller_app,
    make_context,
    now,
    sample_settings,
    seed_worker_status,
    storage_aligned_config,
    write_env,
)

# Re-exported so every existing ``from .conftest import …`` keeps resolving after the move into
# ``kubecoder_controller.testing``. Listed in ``__all__`` so the re-exports are not flagged unused.
__all__ = [
    "PLACEMENT_NODE_LABELS",
    "SAMPLE_CONFIG",
    "SAMPLE_MANIFEST",
    "ControllerApp",
    "FakeCoreV1",
    "FakeRbacV1",
    "FakeRepoFetcher",
    "InlineExecutor",
    "RecordingGit",
    "_api_exception",
    "build_controller_app",
    "make_context",
    "now",
    "sample_settings",
    "seed_worker_status",
    "storage_aligned_config",
    "write_env",
]


@pytest.fixture
def config() -> ControllerConfig:
    return ControllerConfig.model_validate(SAMPLE_CONFIG)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return sample_settings(tmp_path)


@pytest.fixture
def metadata_store(tmp_path: Path) -> MetadataStore:
    return MetadataStore(tmp_path / "zfs")
