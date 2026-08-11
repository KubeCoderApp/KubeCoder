from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kubecoder_controller.config import DefaultManifestConfig
from kubecoder_controller.manifest_reader import (
    ManifestInvalid,
    ManifestNotFound,
    _format_loc,
    build_default_manifest,
    ensure_manifest,
    manifest_path,
    read_manifest,
    repo_checkout_dir,
    repo_dir_name,
)

from .conftest import SAMPLE_MANIFEST


def test_repo_dir_name_is_last_segment() -> None:
    assert repo_dir_name("pvginkel/DesignAssistant") == "DesignAssistant"


def test_repo_checkout_dir_uses_repo_dir_name() -> None:
    # The checkout dir is the work root joined with the shared dir-name helper — the single
    # source the composed repoDirs primary entry also derives from, so they cannot drift.
    work = Path("/zfs/env-1/work")
    assert repo_checkout_dir(work, "pvginkel/DesignAssistant") == (
        work / repo_dir_name("pvginkel/DesignAssistant")
    )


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


def test_invalid_manifest_message_names_the_problem_and_where_it_sits(tmp_path: Path) -> None:
    # CT-05 (slice 090): `str(exc)` is what BOTH seams pass as the problem `detail` — restart's
    # ProblemException(422, …) and bring-up's recorded env error — so the per-entry validator
    # message has to survive into it, not only into `errors`. An underivable `repos[]` url is
    # the case this pins: the operator must be able to tell WHICH entry is wrong.
    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "cwd": "App",
                "repos": [
                    {"url": "https://github.com/pvginkel/Lib"},  # fine — derives `Lib`
                    {"url": "https://github.com"},  # host only — nothing to derive
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ManifestInvalid) as exc:
        read_manifest(path)
    detail = str(exc.value)
    assert "https://github.com'" in detail  # the offending url, not just "failed validation"
    assert "repos[1]" in detail  # and which entry it is
    assert exc.value.errors  # the structural form is unchanged


def test_duplicate_shared_repo_mount_path_rejected_at_parse(tmp_path: Path) -> None:
    # R6/D134: the shared-only path-dedup check in validate_shared_repos is gone; the contract now
    # rejects a repeated repos[].path across ALL repos at parse. Two shared repos on one mount path
    # is therefore a ManifestInvalid from read_manifest (this seam), not from validate_shared_repos.
    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "cwd": "App",
                "repos": [
                    {"url": "https://github.com/pvginkel/RepoA", "path": "shared", "shared": True},
                    {"url": "https://github.com/pvginkel/RepoB", "path": "shared", "shared": True},
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ManifestInvalid) as exc:
        read_manifest(path)
    assert "duplicate repo path" in str(exc.value)
    assert "shared" in str(exc.value)  # names the offending path


def test_format_loc_renders_indices_and_the_document_root() -> None:
    # The authoring path an operator can find in their YAML: list indices bracketed, nested
    # fields dotted, and a whole-model error labelled rather than rendered as an empty string.
    assert _format_loc(("repos", 0, "url")) == "repos[0].url"
    assert _format_loc(("cwd",)) == "cwd"
    assert _format_loc(()) == "(document root)"


def test_non_mapping_manifest_raises_invalid(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("- just\n- a\n- list\n", encoding="utf-8")
    with pytest.raises(ManifestInvalid):
        read_manifest(path)


def test_build_default_manifest() -> None:
    m = build_default_manifest("pvginkel/DesignAssistant", DefaultManifestConfig(github="rw"))
    assert m.cwd == "DesignAssistant"  # the repo's directory name
    assert m.capabilities.github == "rw"
    assert m.profile is None  # falls back to the controller default profile


def test_ensure_manifest_drops_default_when_missing(tmp_path: Path) -> None:
    path = tmp_path / ".kubecoder" / "config.yaml"
    manifest = ensure_manifest(path, "pvginkel/DesignAssistant", DefaultManifestConfig(github="rw"))
    assert manifest.cwd == "DesignAssistant"
    assert manifest.capabilities.github == "rw"
    # the default was written to disk and round-trips through read_manifest
    assert path.is_file()
    assert read_manifest(path).cwd == "DesignAssistant"


def test_ensure_manifest_reads_existing(tmp_path: Path) -> None:
    path = tmp_path / ".kubecoder" / "config.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump(SAMPLE_MANIFEST), encoding="utf-8")
    manifest = ensure_manifest(path, "pvginkel/DesignAssistant", DefaultManifestConfig())
    assert manifest.ref == "develop"  # the real manifest, not a default


def test_ensure_manifest_invalid_still_raises(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"profile": "x", "bogus": 1}), encoding="utf-8")
    with pytest.raises(ManifestInvalid):
        ensure_manifest(path, "pvginkel/DA", DefaultManifestConfig())
