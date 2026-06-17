from __future__ import annotations

import re

from kubecoder_controller import naming


def test_slugify() -> None:
    assert naming.slugify("pvginkel/DesignAssistant") == "pvginkel-designassistant"
    assert naming.slugify("netide/Some_Repo.v2") == "netide-some-repo-v2"


def test_new_env_id_shape() -> None:
    env_id = naming.new_env_id("pvginkel/DesignAssistant")
    assert re.fullmatch(r"pvginkel-designassistant-[0-9a-f]{6}", env_id)
    # DNS-label-safe and within the 63-char cap
    assert len(env_id) <= 63
    assert re.fullmatch(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?", env_id)


def test_derived_names() -> None:
    env_id = "pvginkel-designassistant-abc123"
    assert naming.pod_name(env_id) == env_id
    assert naming.service_name(env_id) == env_id
    assert naming.control_secret_name(env_id) == f"{env_id}-control"
    assert naming.env_config_map_name(env_id) == f"{env_id}-env"
    assert naming.dns_name(env_id) == f"{env_id}.home"


def test_long_repo_slug_truncated() -> None:
    env_id = naming.new_env_id("verylongorg/" + "x" * 80)
    assert len(env_id) <= 63
    assert not env_id.startswith("-") and "--" not in env_id.rstrip("0123456789abcdef-")
