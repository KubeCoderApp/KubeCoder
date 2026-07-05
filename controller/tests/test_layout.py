"""TS-01 — the single nested-path derivation (layout.py, CT-20/D122)."""

from __future__ import annotations

from pathlib import PurePosixPath

import pytest

from kubecoder_controller import layout


def test_env_rel_path_nests_slug_envs_hash() -> None:
    # TS-01-01: env-id "<slug>-<hash>" derives <slug>/envs/<hash>.
    assert layout.env_rel_path("kubecoder-controller-a1b2c3") == PurePosixPath(
        "kubecoder-controller/envs/a1b2c3"
    )


def test_multi_dash_slug_splits_on_last_dash() -> None:
    # TS-01-02: the slug is everything before the LAST '-'; the hash is the final token.
    env_id = "pvginkel-design-assistant-9f8e7d"
    assert layout.project_rel_path(env_id) == PurePosixPath("pvginkel-design-assistant")
    assert layout.env_rel_path(env_id) == PurePosixPath(
        "pvginkel-design-assistant/envs/9f8e7d"
    )
    assert layout.repos_rel_path(env_id) == PurePosixPath("pvginkel-design-assistant/repos")


def test_env_id_from_env_path_round_trips() -> None:
    # TS-01-03: reconstructing the env-id from a nested env path round-trips env_rel_path.
    env_id = "netide-thing-abcdef"
    env_path = PurePosixPath("/zfs") / layout.env_rel_path(env_id)
    assert layout.env_id_from_env_path(env_path) == env_id


def test_shared_repo_rel_path_is_repos_sibling_of_envs() -> None:
    # TS-01-04: a shared clone sits at <slug>/repos/<repo-slug>, a sibling of envs/.
    env_id = "pvginkel-da-abc123"
    assert layout.shared_repo_rel_path(env_id, "pvginkel-designassistant") == PurePosixPath(
        "pvginkel-da/repos/pvginkel-designassistant"
    )
    # repos/ and envs/ share the same <slug> parent.
    assert (
        layout.shared_repo_rel_path(env_id, "r").parent.parent
        == layout.env_rel_path(env_id).parent.parent
    )


def test_relative_paths_join_under_both_mount_and_host_roots() -> None:
    # The helpers return RELATIVE PurePosixPath so the same derivation feeds a mount-side Path and a
    # host-side string without drifting.
    env_id = "ns-repo-a1b2c3"
    rel = layout.env_rel_path(env_id)
    assert not rel.is_absolute()
    assert f"/zpool-dev/{rel}" == "/zpool-dev/ns-repo/envs/a1b2c3"


def test_malformed_env_id_raises() -> None:
    with pytest.raises(ValueError, match="not of the form"):
        layout.env_rel_path("nodash")
