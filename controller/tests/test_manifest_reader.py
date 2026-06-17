from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kubecoder_controller.manifest_reader import (
    ManifestInvalid,
    ManifestNotFound,
    manifest_path,
    read_manifest,
    repo_checkout_dir,
)

from .conftest import SAMPLE_MANIFEST


def test_repo_checkout_and_manifest_path() -> None:
    work = Path("/zfs/env-1/work")
    checkout = repo_checkout_dir(work, "pvginkel/DesignAssistant")
    assert checkout == work / "DesignAssistant"
    assert manifest_path(checkout) == checkout / ".kubecoder" / "config.yaml"


def test_read_valid_manifest(tmp_path: Path) -> None:
    path = tmp_path / ".kubecoder" / "config.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump(SAMPLE_MANIFEST), encoding="utf-8")
    manifest = read_manifest(path)
    assert manifest.profile == "claude-dev"
    assert manifest.ref == "develop"
    assert manifest.cwd == "DesignAssistant"
    assert manifest.capabilities.github == "rw"


def test_missing_manifest_raises_not_found(tmp_path: Path) -> None:
    with pytest.raises(ManifestNotFound):
        read_manifest(tmp_path / ".kubecoder" / "config.yaml")


def test_invalid_manifest_raises_invalid_with_errors(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    # `cwd` is required; omit it and add an unknown key to trip extra=forbid too.
    path.write_text(yaml.safe_dump({"profile": "claude-dev", "bogus": 1}), encoding="utf-8")
    with pytest.raises(ManifestInvalid) as exc:
        read_manifest(path)
    assert exc.value.errors  # pinpoints the problems


def test_non_mapping_manifest_raises_invalid(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("- just\n- a\n- list\n", encoding="utf-8")
    with pytest.raises(ManifestInvalid):
        read_manifest(path)
