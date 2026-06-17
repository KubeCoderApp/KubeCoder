from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml

from kubecoder_controller.config import (
    ConfigError,
    ControllerConfig,
    load_config,
    profile_memory_limit,
)

from .conftest import SAMPLE_CONFIG


def _write(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "controller.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_loads_valid_config(tmp_path: Path) -> None:
    config = load_config(_write(tmp_path, SAMPLE_CONFIG))
    assert config.default_profile == "claude-dev"
    assert profile_memory_limit(config.profiles["claude-dev"]) == "8Gi"
    assert config.whitelisted("pvginkel").kind == "user"
    assert config.whitelisted("nope") is None


def test_missing_profile_memory_limit_refuses_start(tmp_path: Path) -> None:
    data = copy.deepcopy(SAMPLE_CONFIG)
    del data["profiles"]["claude-dev"]["mainContainer"]["resources"]["limits"]["memory"]
    with pytest.raises(ConfigError, match="memory limits are mandatory"):
        load_config(_write(tmp_path, data))


def test_missing_service_memory_limit_refuses_start(tmp_path: Path) -> None:
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["services"]["postgres"]["container"]["resources"] = {}
    with pytest.raises(ConfigError, match="service 'postgres'"):
        load_config(_write(tmp_path, data))


def test_unknown_default_profile_refuses_start(tmp_path: Path) -> None:
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["defaultProfile"] = "ghost"
    with pytest.raises(ConfigError, match="defaultProfile"):
        load_config(_write(tmp_path, data))


def test_missing_file_refuses_start(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "absent.yaml")


def test_profile_resolution() -> None:
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    assert config.profile(None).capabilities == ["claude-code", "code-tunnel"]
    assert config.profile("claude-dev") is config.profiles["claude-dev"]
    with pytest.raises(KeyError):
        config.profile("ghost")
