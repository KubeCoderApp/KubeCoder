from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from kubecoder_contracts import PortType
from kubecoder_controller.config import (
    ConfigError,
    ControllerConfig,
    ServicePort,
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


# --- slice 012: ServicePort.type default + kubeAccess block ----------------------------


def test_service_port_type_defaults_to_tcp() -> None:
    # TS-05-01: a service-port spec omitting ``type`` decodes to tcp (was the removed ``other``).
    assert ServicePort.model_validate({"port": 5432}).type == PortType.tcp


def test_kube_access_defaults_false_when_absent() -> None:
    # TS-05-02: ControllerConfig without a kubeAccess block defaults both grants to False.
    data = copy.deepcopy(SAMPLE_CONFIG)
    del data["kubeAccess"]
    config = ControllerConfig.model_validate(data)
    assert config.kube_access.dev_write is False
    assert config.kube_access.prd_write is False


def test_kube_access_parses_explicit_block() -> None:
    # TS-05-02: an explicit kubeAccess block decodes its booleans from the camelCase keys.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["kubeAccess"] = {"devWrite": True, "prdWrite": False}
    config = ControllerConfig.model_validate(data)
    assert config.kube_access.dev_write is True
    assert config.kube_access.prd_write is False


def test_kube_access_rejects_unknown_key() -> None:
    # TS-05-02: extra=forbid still rejects an unknown sibling key inside kubeAccess.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["kubeAccess"] = {"devWrite": True, "bogus": 1}
    with pytest.raises(ValidationError):
        ControllerConfig.model_validate(data)


# --- slice 036: timezone (projected as the env pod's TZ) --------------------------------


def test_timezone_defaults_to_amsterdam_when_absent() -> None:
    # An absent timezone key (SAMPLE_CONFIG omits it) defaults to Europe/Amsterdam.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    assert config.timezone == "Europe/Amsterdam"


def test_timezone_honored_when_set() -> None:
    # An explicit timezone is decoded verbatim from the single-word key.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["timezone"] = "America/New_York"
    config = ControllerConfig.model_validate(data)
    assert config.timezone == "America/New_York"


# --- slice 027: externalBaseUrl + the tunnel-open link builder (D089) -------------------


def test_external_base_url_parses_and_builds_link() -> None:
    # TS-04-01: externalBaseUrl decodes from the camelCase key and the builder yields the https
    # link the controller surfaces (which 307-redirects to the worker's raw vscode:// deep link).
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    assert config.external_base_url == "https://kubecoder.home"
    assert (
        config.tunnel_open_url("env-x")
        == "https://kubecoder.home/environments/env-x/tunnel/open"
    )


def test_external_base_url_trailing_slash_safe() -> None:
    # TS-04-02: a trailing slash on externalBaseUrl never produces a // before /environments/.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["externalBaseUrl"] = "https://kubecoder.home/"
    config = ControllerConfig.model_validate(data)
    assert (
        config.tunnel_open_url("env-x")
        == "https://kubecoder.home/environments/env-x/tunnel/open"
    )


def test_external_base_url_is_required_refuses_start(tmp_path: Path) -> None:
    # TS-04-03: externalBaseUrl has NO default — removing it refuses startup (distinct from
    # kubeAccess, which defaults). The missing required field surfaces as a ConfigError.
    data = copy.deepcopy(SAMPLE_CONFIG)
    del data["externalBaseUrl"]
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, data))
    # And the underlying model rejection is a ValidationError (required, not defaulted).
    with pytest.raises(ValidationError):
        ControllerConfig.model_validate(data)


def test_external_base_url_scheme_less_refuses_start(tmp_path: Path) -> None:
    # A scheme-less / host-less externalBaseUrl (e.g. "kubecoder.home") would mint a broken,
    # non-tappable link, so the validator refuses startup (aligned with D5's intent).
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["externalBaseUrl"] = "kubecoder.home"
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, data))
