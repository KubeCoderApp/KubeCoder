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
from typing import Any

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
    make_store,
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
    "make_store",
    "now",
    "sample_settings",
    "seed_worker_status",
    "storage_aligned_config",
    "write_env",
]

# The optional Samba /work sidecar config block (slice 069, D139). Kept OUT of SAMPLE_CONFIG on
# purpose (plan §1a): samba is always-on when present, so folding it into the shared fixture would
# grow every composed pod a sidecar + a Service port and break the port-less→no-Service tests.
# Samba tests opt in by merging {**SAMPLE_CONFIG, "samba": SAMBA_CONFIG_BLOCK}. camelCase keys match
# the chart-delivered config; resources is limits-only (the namespace LimitRange zeroes requests).
SAMBA_CONFIG_BLOCK: dict[str, Any] = {
    "image": "registry:5000/samba:latest",
    "configMap": "kubecoder-samba-config",
    "credentialSecret": "kubecoder-samba-credential",
    "resources": {"limits": {"memory": "256Mi"}},
}

# A fully-configured isolated build toolchain (slice 073, D144) — the kaniko catalog entry. Kept
# OUT of SAMPLE_CONFIG on purpose (plan §1a, mirroring SAMBA_CONFIG_BLOCK): merging it into the
# shared fixture would grow every composed pod a kaniko sidecar + share-init + volumes and break the
# byte-for-byte regression tests. Kaniko tests opt in by adding it to the toolchains catalog under a
# ``kaniko`` key (the ``_compose_kaniko`` helper). camelCase authoring keys match the
# chart-delivered ToolchainConfig; the raw container carries an explicit keep-alive command, a
# memory limit, the root ``securityContext`` (root comes from the raw dict — the composer invents no
# uid), and the CATALOG-supplied ``PATH`` (the controller does NOT synthesize it, so the composition
# test can assert it verbatim — CT-04, locked test caveat). ``busyboxShareImage`` is an UPSTREAM
# ref, never via registry:5000 (a general base image; see the root platform/cluster-quirks.md).
KANIKO_TOOLCHAIN_BLOCK: dict[str, Any] = {
    "container": {
        "image": "gcr.io/kaniko-project/executor:debug",
        "command": ["sleep", "infinity"],
        "env": [{"name": "PATH", "value": "/usr/local/bin:/kaniko:/busybox"}],
        "securityContext": {"runAsUser": 0},
        "resources": {"limits": {"memory": "2Gi"}},
    },
    "shell": "sh",
    "skipParityChecks": True,
    "buildScript": "kubecoder-kaniko-build",
    "busyboxShareImage": "busybox:musl",
}


@pytest.fixture
def config() -> ControllerConfig:
    return ControllerConfig.model_validate(SAMPLE_CONFIG)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return sample_settings(tmp_path)


@pytest.fixture
def metadata_store(tmp_path: Path) -> MetadataStore:
    return MetadataStore(tmp_path / "zfs")
