from __future__ import annotations

import copy
import logging
import re
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from kubecoder_contracts import ManifestCapabilities, PortType
from kubecoder_controller.config import (
    _RESERVED_GRANT_NAMES,
    CLIENT_TOKEN_ENV_PREFIX,
    DEPLOYMENT_ID_ENV,
    FLEET_ADAPTER_SECRET_ENV,
    FLEET_ADAPTER_URL_ENV,
    STEP_CA_PROVISIONER_PASSWORD_ENV,
    STEP_CA_ROOT_ENV,
    ConfigError,
    ControllerConfig,
    ExposureConfig,
    FleetAdapter,
    ImageBuilderConfig,
    SambaConfig,
    ServicePort,
    StepCaConfig,
    ToolchainConfig,
    load_config,
    load_settings,
    profile_memory_limit,
)

from .conftest import (
    IMAGE_BUILDER_CONFIG_BLOCK,
    SAMBA_CONFIG_BLOCK,
    SAMPLE_CONFIG,
    SECRET_SERVICE_BLOCK,
    SSHD_CONFIG_BLOCK,
)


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


# --- slice 054: toolchain catalog + startup guards (CT-01/CT-02) -----------------------


def test_missing_toolchain_memory_limit_refuses_start(tmp_path: Path) -> None:
    # TS-CFG-01: a toolchain whose container omits resources.limits.memory refuses startup,
    # naming the toolchain — reusing the same container_memory_limit extractor as services.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["toolchains"]["esp-idf"]["container"]["resources"] = {}
    with pytest.raises(ConfigError, match="toolchain 'esp-idf'"):
        load_config(_write(tmp_path, data))


@pytest.mark.parametrize("key", ["command", "args"])
def test_toolchain_declaring_command_or_args_refuses_start(tmp_path: Path, key: str) -> None:
    # TS-CFG-02 (INVERTED by slice 125): the composer authors every tool sidecar's command — the
    # exec daemon — so a catalog toolchain that still declares its own keep-alive refuses startup,
    # naming the toolchain and the offending key. An empty list is a declaration too: it is what an
    # operator would leave behind mid-edit, and it would compose a container with no command at all.
    for value in ([], ["sleep", "infinity"]):
        data = copy.deepcopy(SAMPLE_CONFIG)
        data["toolchains"]["esp-idf"]["container"][key] = value
        with pytest.raises(ConfigError, match="must not declare command or args") as exc:
            load_config(_write(tmp_path, data))
        assert f"toolchain 'esp-idf' container {key}" in str(exc.value)


def test_valid_toolchain_parses(tmp_path: Path) -> None:
    # TS-CFG-03: a valid toolchains entry parses — raw container (memory, no command/args),
    # camelCase homeOverlays -> snake_case, ports as ServicePort, and NO data_path field.
    config = load_config(_write(tmp_path, SAMPLE_CONFIG))
    tc = config.toolchains["esp-idf"]
    assert isinstance(tc, ToolchainConfig)
    assert "command" not in tc.container and "args" not in tc.container
    assert tc.container["resources"]["limits"]["memory"] == "2Gi"
    assert tc.home_overlays == [".espressif"]
    assert tc.ports == [ServicePort(port=8080, type=PortType.tcp)]
    assert not hasattr(tc, "data_path")


def test_toolchains_default_empty_when_absent() -> None:
    # RE-01: a config with no toolchains block parses with an empty toolchains dict (registered like
    # services — optional, default-empty).
    data = copy.deepcopy(SAMPLE_CONFIG)
    del data["toolchains"]
    config = ControllerConfig.model_validate(data)
    assert config.toolchains == {}


def test_toolchain_rejects_unknown_key() -> None:
    # extra=forbid still rejects an unknown sibling key inside a toolchain entry.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["toolchains"]["esp-idf"]["subfolder"] = "esp-idf"
    with pytest.raises(ValidationError):
        ControllerConfig.model_validate(data)


# --- slice 077: catalog service/toolchain `instructions` (D147, CT-02/CT-03) ------------


def test_service_and_toolchain_round_trip_instructions(tmp_path: Path) -> None:
    # CT-02/CT-03: a catalog service and toolchain each accept and round-trip a free-text
    # `instructions` blurb (camelCase wire key `instructions`), sourced from the shared catalog.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["services"]["postgres"]["instructions"] = "Postgres listens on :5432."
    data["toolchains"]["esp-idf"]["instructions"] = "Run idf.py to build firmware."
    config = load_config(_write(tmp_path, data))
    assert config.services["postgres"].instructions == "Postgres listens on :5432."
    assert config.toolchains["esp-idf"].instructions == "Run idf.py to build firmware."


def test_service_and_toolchain_instructions_default_empty() -> None:
    # A catalog entry without `instructions` still parses — default empty ("") so existing configs
    # (which never carried the key) are unaffected.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    assert config.services["minio"].instructions == ""
    assert config.toolchains["esp-idf"].instructions == ""


# --- slice 089: catalog service/toolchain `description` (D183) --------------------------


def test_service_and_toolchain_round_trip_description(tmp_path: Path) -> None:
    # D183: a catalog service and toolchain each accept and round-trip a one-line `description`
    # blurb — the operator-facing catalog text, DISTINCT from `instructions` (D147).
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["services"]["postgres"]["description"] = "Postgres 16 relational database."
    data["toolchains"]["esp-idf"]["description"] = "ESP-IDF firmware toolchain."
    config = load_config(_write(tmp_path, data))
    assert config.services["postgres"].description == "Postgres 16 relational database."
    assert config.toolchains["esp-idf"].description == "ESP-IDF firmware toolchain."


def test_service_and_toolchain_description_default_empty() -> None:
    # `description` defaults to "" so the field lands ahead of the chart that populates it (the 10
    # strings are a cross-repo close-out step, not a task) — existing configs parse unchanged.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    assert config.services["minio"].description == ""
    assert config.toolchains["esp-idf"].description == ""


# --- slice 135: ServiceConfig `secrets` (catalog secrets on a service sidecar) ----------


def _config_with_secret_service(secrets: dict[str, str]) -> dict:
    """SAMPLE_CONFIG plus the secrets-declaring catalog service, its ``secrets`` map replaced."""
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["services"]["gitproxy"] = {**copy.deepcopy(SECRET_SERVICE_BLOCK), "secrets": secrets}
    return data


def test_service_secrets_round_trip(tmp_path: Path) -> None:
    # A service entry's `secrets` map parses as {ENV_VAR: catalog-key} — the generic field any
    # catalog service may declare, loaded through the same startup path the chart's config takes.
    config = load_config(
        _write(tmp_path, _config_with_secret_service({"GITHUB_TOKEN": "github-rw"}))
    )
    assert config.services["gitproxy"].secrets == {"GITHUB_TOKEN": "github-rw"}


def test_service_secrets_default_empty() -> None:
    # The four services the chart ships today declare none — absent parses as {}, so a service
    # carrying no secrets is the unchanged shape.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    assert config.services["minio"].secrets == {}


def test_malformed_service_secret_env_name_refuses_start(tmp_path: Path) -> None:
    # The guard is a STARTUP one: a name the k8s API server would reject on the env pod fails where
    # the config loads instead, and every offender is named in the one message (an operator fixing
    # chart values wants them all at once).
    data = _config_with_secret_service({"9BAD": "github-rw", "also bad": "github-rw"})
    with pytest.raises(ConfigError, match="valid POSIX environment-variable names") as exc:
        load_config(_write(tmp_path, data))
    assert "'9BAD'" in str(exc.value) and "'also bad'" in str(exc.value)


def test_service_secret_shadowing_the_containers_own_env_refuses_start(tmp_path: Path) -> None:
    # SECRET_SERVICE_BLOCK's container declares GIT_USERNAME as a plain value. The composer appends
    # the secretKeyRef entries AFTER that env, and the API server accepts a container carrying one
    # name twice with the last winning — so a colliding declaration would silently replace the
    # authored value. Refused where the config loads instead.
    data = _config_with_secret_service({"GIT_USERNAME": "github-rw"})
    with pytest.raises(ConfigError, match="cannot repeat a name") as exc:
        load_config(_write(tmp_path, data))
    assert "'GIT_USERNAME'" in str(exc.value)


def test_non_mapping_container_env_entry_refuses_start(tmp_path: Path) -> None:
    # `container` is raw and unvalidated, so a chart entry authored as a bare scalar reaches this
    # guard: it refuses startup with a ConfigError naming the offender, not an AttributeError
    # traceback out of load_config.
    data = _config_with_secret_service({"GITHUB_TOKEN": "github-rw"})
    data["services"]["gitproxy"]["container"]["env"] = ["GIT_USERNAME=x-access-token"]
    with pytest.raises(ConfigError, match="env entries must be name/value mappings") as exc:
        load_config(_write(tmp_path, data))
    assert "service 'gitproxy' container env entry 'GIT_USERNAME=x-access-token'" in str(exc.value)


def test_unknown_service_secret_catalog_key_still_loads(tmp_path: Path) -> None:
    # Deliberately NO shape rule on the catalog KEY, and no existence check either: whether the live
    # catalog holds it is a runtime degrade (podcomposer), not a startup failure.
    config = load_config(
        _write(tmp_path, _config_with_secret_service({"TOKEN": "no-such-catalog-key"}))
    )
    assert config.services["gitproxy"].secrets == {"TOKEN": "no-such-catalog-key"}


def test_service_declaring_a_kubecoder_env_var_refuses_start(tmp_path: Path) -> None:
    # Slice 246 (R3): the composer sets KUBECODER_ENVIRONMENT_ID on every service sidecar, and it is
    # the one platform variable a service holds — so a catalog entry naming any KUBECODER_ variable,
    # in its container env or its secrets, refuses startup rather than replacing, duplicating or
    # adding to it. Every offender is named.
    data = _config_with_secret_service({"KUBECODER_CONTROL_TOKEN": "github-rw"})
    data["services"]["gitproxy"]["container"]["env"].append(
        {"name": "KUBECODER_ENVIRONMENT_ID", "value": "spoofed"}
    )
    with pytest.raises(ConfigError, match="cannot declare a 'KUBECODER_' env var") as exc:
        load_config(_write(tmp_path, data))
    assert "service 'gitproxy' container env 'KUBECODER_ENVIRONMENT_ID'" in str(exc.value)
    assert "service 'gitproxy' secret 'KUBECODER_CONTROL_TOKEN'" in str(exc.value)


# --- slice 246: ServiceConfig `mountWork` ------------------------------------------------


def test_service_mount_work_defaults_false_and_loads_when_set(tmp_path: Path) -> None:
    # The key is declared on a catalog service (config models refuse an undeclared one) and
    # defaults to false, so the services the chart ships today are unchanged.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["services"]["postgres"]["mountWork"] = True
    config = load_config(_write(tmp_path, data))
    assert config.services["postgres"].mount_work is True
    assert config.services["minio"].mount_work is False


def test_toolchain_takes_no_mount_work_key(tmp_path: Path) -> None:
    # A toolchain always mounts /work (its parity stack): the key is a service's alone, and a
    # toolchain entry carrying it is an undeclared key the config load refuses.
    data = _config_with_toolchain_field(mountWork=False)
    with pytest.raises(ConfigError, match="mountWork"):
        load_config(_write(tmp_path, data))


# --- slice 055: ToolchainConfig activationWrapper + shmSize (CT-07) ---------------------


def _config_with_toolchain_field(**fields: object) -> dict:
    """A deep copy of SAMPLE_CONFIG with the given key(s) set on the esp-idf toolchain entry."""
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["toolchains"]["esp-idf"].update(fields)
    return data


def test_toolchain_accepts_activation_wrapper_and_fractional_shm(tmp_path: Path) -> None:
    # TS-09-01: a toolchain declaring activationWrapper + shmSize 1.5Gi parses; the camelCase
    # aliases are auto-generated by ConfigModel, and a fractional Gi is accepted (as ManifestTool).
    data = _config_with_toolchain_field(activationWrapper=["/opt/esp/export.sh"], shmSize="1.5Gi")
    config = load_config(_write(tmp_path, data))
    tc = config.toolchains["esp-idf"]
    assert tc.activation_wrapper == ["/opt/esp/export.sh"]
    assert tc.shm_size == "1.5Gi"


def test_toolchain_accepts_snake_case_keys() -> None:
    # TS-09-02: populate_by_name accepts the snake_case field names equivalently.
    data = _config_with_toolchain_field(activation_wrapper=["/opt/esp/export.sh"], shm_size="512Mi")
    config = ControllerConfig.model_validate(data)
    tc = config.toolchains["esp-idf"]
    assert tc.activation_wrapper == ["/opt/esp/export.sh"]
    assert tc.shm_size == "512Mi"


def test_toolchain_new_fields_default_absent() -> None:
    # TS-09-03: a toolchain that sets neither field defaults both to None (existing configs
    # unaffected).
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    tc = config.toolchains["esp-idf"]
    assert tc.activation_wrapper is None
    assert tc.shm_size is None


@pytest.mark.parametrize("bad", ["0", "0.0", "0.0Mi", "512MB", "512 Mi", "Gi", "abc"])
def test_toolchain_rejects_bad_shm_size(tmp_path: Path, bad: str) -> None:
    # TS-09-04: a non-positive / malformed shmSize refuses startup — the direct model_validate
    # raises ValidationError and load_config raises ConfigError, each naming the offending value
    # (mirroring the contracts accept/reject set exactly).
    data = _config_with_toolchain_field(shmSize=bad)
    with pytest.raises(ValidationError) as direct:
        ControllerConfig.model_validate(data)
    assert bad in str(direct.value)
    with pytest.raises(ConfigError) as viafile:
        load_config(_write(tmp_path, data))
    assert bad in str(viafile.value)


def test_toolchain_accepts_positive_shm_sizes() -> None:
    # TS-09-04 (accept side): the fractional/suffixed positive quantities the contracts accept-set
    # allows all parse (mirror check against the reject cases above).
    for good in ("1.5Gi", "512Mi", "1Gi", "2G", "134217728", "0.5Gi"):
        tc = ControllerConfig.model_validate(_config_with_toolchain_field(shmSize=good)).toolchains[
            "esp-idf"
        ]
        assert tc.shm_size == good


@pytest.mark.parametrize("bad", [[], ["   "], [""]])
def test_toolchain_rejects_empty_or_blank_activation_wrapper(
    tmp_path: Path, bad: list[str]
) -> None:
    # TS-09-05: a set-but-empty wrapper is a config error (not a synonym for absent) — an empty list
    # and a blank/whitespace-only argv[0] are both rejected via model_validate AND load_config.
    data = _config_with_toolchain_field(activationWrapper=bad)
    with pytest.raises(ValidationError):
        ControllerConfig.model_validate(data)
    with pytest.raises(ConfigError, match="activationWrapper"):
        load_config(_write(tmp_path, data))


def _config_with_toolchain_env(env: object) -> dict:
    """A deep copy of SAMPLE_CONFIG with the esp-idf toolchain's raw container.env set to `env`."""
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["toolchains"]["esp-idf"]["container"]["env"] = env
    return data


@pytest.mark.parametrize(
    "bad_env",
    [
        "FOO=bar",  # container.env is a bare string, not a list
        ["FOO=bar"],  # a list whose entry is a string, not a mapping
        [{"value": "x"}],  # a mapping with no name
        [{"name": "", "value": "x"}],  # a mapping with a blank name
        [{"name": 5, "value": "x"}],  # a mapping with a non-string name
    ],
)
def test_toolchain_rejects_malformed_container_env(tmp_path: Path, bad_env: object) -> None:
    # FIX 1 (slice 055 review §3): the parity composer (_tool_sidecar_env) ITERATES the raw
    # container.env and reads entry['name'] per item, so a malformed env must fail LOUD at startup
    # (ValidationError -> ConfigError) rather than crash pod composition with an opaque
    # AttributeError. Guarded shape: a list of mappings each carrying a non-empty string 'name'.
    data = _config_with_toolchain_env(bad_env)
    with pytest.raises(ValidationError):
        ControllerConfig.model_validate(data)
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, data))


def test_toolchain_accepts_well_formed_container_env(tmp_path: Path) -> None:
    # FIX 1 (accept side): a well-formed container.env — a plain {name, value} entry AND a
    # {name, valueFrom} entry (permitted on the unvalidated raw toolchain container, unlike an
    # inline tool) — still loads unchanged.
    data = _config_with_toolchain_env(
        [
            {"name": "IDF_TARGET", "value": "esp32"},
            {"name": "SECRET", "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}}},
        ]
    )
    config = load_config(_write(tmp_path, data))
    env = config.toolchains["esp-idf"].container["env"]
    assert env[0] == {"name": "IDF_TARGET", "value": "esp32"}
    assert env[1]["valueFrom"] == {"secretKeyRef": {"name": "s", "key": "k"}}


# --- the toolchain run properties: skipParityChecks (CT-01/CT-02; TS-01) survives, D144's
#     four refuse startup -----------------------------------------------------------------


def test_toolchain_run_properties_default(tmp_path: Path) -> None:
    # TS-01-01 (CT-01/CT-02/RE-01): the stock esp-idf toolchain sets no run property, so
    # skip_parity_checks defaults to False — existing configs are unaffected.
    config = load_config(_write(tmp_path, SAMPLE_CONFIG))
    assert config.toolchains["esp-idf"].skip_parity_checks is False


def test_toolchain_run_properties_camel_and_snake_aliasing(tmp_path: Path) -> None:
    # TS-01-02 (CT-01/CT-02): the camelCase authoring key maps to the snake field (to_camel), and
    # populate_by_name accepts the snake key equivalently.
    camel = _config_with_toolchain_field(skipParityChecks=True)
    tc = load_config(_write(tmp_path, camel)).toolchains["esp-idf"]
    assert tc.skip_parity_checks is True
    snake = _config_with_toolchain_field(skip_parity_checks=True)
    assert ControllerConfig.model_validate(snake).toolchains["esp-idf"].skip_parity_checks is True


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("shell", "/bin/sh"),
        ("minimal", True),
        ("buildScript", "kubecoder-kaniko-build"),
        ("busyboxShareImage", "registry:5000/busybox:latest"),
    ],
)
def test_removed_d144_toolchain_key_refuses_start(tmp_path: Path, key: str, value: object) -> None:
    # Slice 140, the LOUD HALF of the deploy coupling — the same shape as
    # `test_secret_catalog_key_is_rejected` below and for the same reason. The controller's config
    # model lands before the chart phase, so a deploy in between meets a chart still declaring the
    # four D144 run properties. `ToolchainConfig` is extra=forbid, which makes that a STARTUP
    # FAILURE rather than a silently ignored key: the refusal harms no environment, while a
    # tolerated key would compose a toolchain whose declared build shape no longer exists.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["toolchains"]["esp-idf"][key] = value
    with pytest.raises(ValidationError):
        ControllerConfig.model_validate(data)
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, data))


def test_removed_subfolder_service_key_refuses_start(tmp_path: Path) -> None:
    # Slice 159, the same shape as the D144 case above: `ServiceConfig` is extra=forbid, so a chart
    # still declaring `subfolder` after the field is gone is a STARTUP FAILURE, not a tolerated
    # key. That is what makes the chart half of this removal mandatory rather than deferrable.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["services"]["postgres"]["subfolder"] = "postgres"
    with pytest.raises(ValidationError):
        ControllerConfig.model_validate(data)
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, data))


# --- slice 069: SambaConfig + assert_memory_limits samba guard (CT-01) ------------------


def test_samba_parses(tmp_path: Path) -> None:
    # TS-01-01: SAMPLE_CONFIG augmented with a valid samba block parses; the camelCase aliases
    # (configMap/credentialSecret) map to the snake_case fields and resources rides through raw.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["samba"] = copy.deepcopy(SAMBA_CONFIG_BLOCK)
    config = load_config(_write(tmp_path, data))
    assert isinstance(config.samba, SambaConfig)
    assert config.samba.image == "registry:5000/kubecoder-samba:latest"
    assert config.samba.config_map == "kubecoder-samba-config"
    assert config.samba.credential_secret == "kubecoder-samba-credential"
    assert config.samba.resources == {"limits": {"memory": "256Mi"}}


def test_samba_absent_is_none() -> None:
    # TS-01-02 (RE-01 config half): the stock SAMPLE_CONFIG (no samba key) parses with
    # config.samba defaulting to None — existing configs are unaffected.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    assert config.samba is None


def test_missing_samba_memory_limit_refuses_start(tmp_path: Path) -> None:
    # TS-01-03: a samba block whose resources omit limits.memory refuses startup, in the same
    # 'memory limits are mandatory' wording as the profile/service/toolchain guards, naming
    # 'samba container'.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["samba"] = {**copy.deepcopy(SAMBA_CONFIG_BLOCK), "resources": {}}
    with pytest.raises(ConfigError, match="memory limits are mandatory") as exc:
        load_config(_write(tmp_path, data))
    assert "samba container" in str(exc.value)


def test_samba_extra_key_rejected() -> None:
    # TS-01-04: extra=forbid (inherited from ConfigModel) rejects an unknown key inside the samba
    # block — the block is strict, like every other config model.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["samba"] = {**copy.deepcopy(SAMBA_CONFIG_BLOCK), "bogus": 1}
    with pytest.raises(ValidationError):
        ControllerConfig.model_validate(data)


# --- slice 140: ImageBuilderConfig + its assert_memory_limits guard ---------------------


def test_image_builder_block_parses(tmp_path: Path) -> None:
    # The chart's three keys map onto the model (executorFlags → executor_flags off the camel
    # generator) and both raw structures ride through verbatim — the flag list in ORDER, because it
    # becomes the daemon's trailing argv and kaniko's own last-wins rules read it positionally.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["kaniko"] = copy.deepcopy(IMAGE_BUILDER_CONFIG_BLOCK)
    config = load_config(_write(tmp_path, data))
    assert isinstance(config.kaniko, ImageBuilderConfig)
    assert config.kaniko.image == IMAGE_BUILDER_CONFIG_BLOCK["image"]
    assert config.kaniko.resources == {"limits": {"memory": "4Gi"}}
    assert config.kaniko.executor_flags == IMAGE_BUILDER_CONFIG_BLOCK["executorFlags"]


def test_image_builder_block_absent_is_none() -> None:
    # The deployment half defaults absent, so a config without the block parses unchanged and no
    # environment gets a builder however its manifest is written.
    assert ControllerConfig.model_validate(SAMPLE_CONFIG).kaniko is None


def test_missing_image_builder_memory_limit_refuses_start(tmp_path: Path) -> None:
    # Same fail-loud posture as the samba guard: the block carries no raw container dict, so the
    # composer books its request at 0 off a limit that has to be there.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["kaniko"] = {**copy.deepcopy(IMAGE_BUILDER_CONFIG_BLOCK), "resources": {}}
    with pytest.raises(ConfigError, match="memory limits are mandatory") as exc:
        load_config(_write(tmp_path, data))
    assert "kaniko container" in str(exc.value)


def test_image_builder_executor_flags_are_required(tmp_path: Path) -> None:
    # REQUIRED, not default-empty: the shipped list carries homelab registry policy
    # (--insecure-registry=registry:5000), so a chart that forgot the key must refuse startup rather
    # than compose a builder that silently cannot reach the registry. An empty list is still legal —
    # that is a deployment stating it wants no flags, which is a different thing from omitting them.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["kaniko"] = {k: v for k, v in IMAGE_BUILDER_CONFIG_BLOCK.items() if k != "executorFlags"}
    with pytest.raises(ValidationError):
        ControllerConfig.model_validate(data)
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, data))
    data["kaniko"]["executorFlags"] = []
    assert load_config(_write(tmp_path, data)).kaniko.executor_flags == []


def test_image_builder_extra_key_rejected() -> None:
    # extra=forbid, like every other config model — the block is strict.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["kaniko"] = {**copy.deepcopy(IMAGE_BUILDER_CONFIG_BLOCK), "bogus": 1}
    with pytest.raises(ValidationError):
        ControllerConfig.model_validate(data)


def test_secret_catalog_key_is_rejected(tmp_path: Path) -> None:
    # CT-05 + CT-27, the LOUD HALF of the deploy coupling. `ControllerConfig.secret_catalog` is
    # gone: the admissible names come from the live catalog Secret's key set, not a chart-supplied
    # list. Because the model is extra=forbid, a config still carrying `secretCatalog` is a
    # STARTUP FAILURE rather than a silently ignored key.
    #
    # That is the deliberate landing order (this task before the chart task): with the field gone
    # and the chart line still present, a deploy in between fails loud at startup and no
    # environment is harmed. The reverse order would boot a controller with an empty admissible
    # set and take out admission fleet-wide — which is exactly what CT-07 exists to prevent.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["secretCatalog"] = ["openai-api-key", "github-rw"]
    with pytest.raises(ValidationError):
        ControllerConfig.model_validate(data)
    with pytest.raises(ConfigError):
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
    assert config.profile("claude-dev") is config.profiles["claude-dev"]
    with pytest.raises(KeyError):
        config.profile("ghost")


def test_profile_capabilities_key_refuses_start(tmp_path: Path) -> None:
    # CT-12/CT-19 (slice 090): `capabilities` is GONE from ProfileConfig, not merely ignored.
    # ConfigModel is extra="forbid" and load_config validates the mounted ConfigMap against it,
    # so a chart still rendering the key fails the controller loudly at load. That rejection is
    # the guard behind the config+chart coupling — without it a stale chart key regresses silently.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["profiles"]["claude-dev"]["capabilities"] = ["claude-code", "code-tunnel"]
    with pytest.raises(ConfigError, match="capabilities"):
        load_config(_write(tmp_path, data))


# --- a profile's `homeOverlays` + its startup guard ---------------------------------------


def _config_with_profile_overlays(overlays: object, *, profile: str = "claude-dev") -> dict:
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["profiles"][profile]["homeOverlays"] = overlays
    return data


def test_profile_home_overlays_load_beside_main_container_and_env(tmp_path: Path) -> None:
    # The key is a field OF THE PROFILE, a sibling of mainContainer and env, kept in order.
    data = _config_with_profile_overlays([".cache", ".qlty"])
    data["profiles"]["claude-dev"]["env"] = [{"name": "REALM", "value": "dev"}]
    profile = load_config(_write(tmp_path, data)).profiles["claude-dev"]
    assert profile.home_overlays == [".cache", ".qlty"]
    assert [e.name for e in profile.env] == ["REALM"]
    assert "homeOverlays" not in profile.main_container


def test_profile_home_overlays_default_empty_when_absent(tmp_path: Path) -> None:
    # A profile without the key declares no overlays.
    data = copy.deepcopy(SAMPLE_CONFIG)
    del data["profiles"]["claude-dev"]["homeOverlays"]
    assert load_config(_write(tmp_path, data)).profiles["claude-dev"].home_overlays == []


@pytest.mark.parametrize("bad", ["/etc", "foo/bar", "..", ".", "", "   "])
def test_profile_home_overlay_the_manifest_rule_refuses_refuses_start(
    tmp_path: Path, bad: str
) -> None:
    # The manifest's single-direct-child rule, imported from contracts (is_valid_home_overlay)
    # rather than restated, holds at the profile level too — refused at load, so the controller
    # does not start on it and the chart's config gate refuses it before a push.
    data = _config_with_profile_overlays([".cache", bad])
    with pytest.raises(ConfigError, match="single home-relative directory name") as exc:
        load_config(_write(tmp_path, data))
    assert "profile 'claude-dev'" in str(exc.value)
    assert repr(bad) in str(exc.value)


@pytest.mark.parametrize(
    ("overlays", "named"),
    [
        ([".Cache"], "'home-Cache'"),  # no DNS-1123 label
        (["local"], "built-in home tier"),  # the local-home ImageVolume
        ([".kube"], "built-in home tier"),  # the per-pod ~/.kube emptyDir, even verbatim
        (["vscode-server"], "built-in home tier"),  # the system list's .vscode-server
        ([".gradle", "gradle"], "two entries cannot map to one volume"),
    ],
)
def test_profile_home_overlay_no_env_could_compose_refuses_start(
    tmp_path: Path, overlays: list[str], named: str
) -> None:
    # An entry the composer would refuse with no manifest and no toolchain beside it would refuse
    # every environment on the profile — and on the default profile the recovery pod too — so it
    # refuses the config instead, by the composer's own rule.
    data = _config_with_profile_overlays(overlays)
    with pytest.raises(ConfigError) as exc:
        load_config(_write(tmp_path, data))
    message = str(exc.value)
    assert named in message
    assert f"profile 'claude-dev' home overlay {overlays[-1]!r}" in message


@pytest.mark.parametrize("overlays", [[".vscode-server"], [".cache", ".cache"]])
def test_profile_home_overlay_verbatim_repeat_is_a_dedup(
    tmp_path: Path, overlays: list[str]
) -> None:
    # A verbatim built-in persistent dir, or an exact repeat, is the same dir declared twice — a
    # dedup, which loads.
    data = _config_with_profile_overlays(overlays)
    assert load_config(_write(tmp_path, data)).profiles["claude-dev"].home_overlays == overlays


def test_profile_home_overlays_report_every_offending_profile(tmp_path: Path) -> None:
    data = _config_with_profile_overlays(["a/b"])
    data["profiles"]["other-dev"] = copy.deepcopy(data["profiles"]["claude-dev"])
    data["profiles"]["other-dev"]["homeOverlays"] = [".Cache"]
    with pytest.raises(ConfigError) as exc:
        load_config(_write(tmp_path, data))
    message = str(exc.value)
    assert "profile 'claude-dev'" in message and "'a/b'" in message
    assert "profile 'other-dev' home overlay '.Cache'" in message


# --- slice 102: setup-wide profile `env` + its startup guards (CT-01/CT-05/CT-12) -------


def _config_with_profile_env(env: object, *, profile: str = "claude-dev") -> dict:
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["profiles"][profile]["env"] = env
    return data


def test_profile_env_parses_the_operator_authoring_shape(tmp_path: Path) -> None:
    # CT-01 (R1): the operator's verbatim chart shape parses off a profile, through the real
    # load_config, and lands on the snake_case field. `env` is a field OF THE PROFILE — a sibling
    # of mainContainer — not a key inside mainContainer, whose
    # own env podcomposer._dev_container overwrites wholesale.
    data = _config_with_profile_env([{"name": "KEYCLOAK_REALM", "value": "homelab-dev"}])
    config = load_config(_write(tmp_path, data))
    profile = config.profiles["claude-dev"]
    assert [(e.name, e.value) for e in profile.env] == [("KEYCLOAK_REALM", "homelab-dev")]
    # ...and the raw mainContainer dict is untouched by it (the two are siblings, not nested).
    assert "env" not in profile.main_container


def test_profile_env_defaults_empty_when_absent() -> None:
    # An existing chart profile that declares no `env` parses unchanged — the field is additive,
    # so no deployed value breaks.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    assert config.profiles["claude-dev"].env == []


def test_profile_env_accepts_empty_string_value(tmp_path: Path) -> None:
    # An empty-string value is a meaningful env value and is legal at both levels — only a bad
    # NAME is refused.
    data = _config_with_profile_env([{"name": "EMPTY_ON_PURPOSE", "value": ""}])
    config = load_config(_write(tmp_path, data))
    assert config.profiles["claude-dev"].env[0].value == ""


def test_profile_env_rejects_value_from(tmp_path: Path) -> None:
    # CT-13's profile half: `{name, value}` only. The reused contracts pair model is
    # extra="forbid", so a valueFrom is rejected as an unknown key — secret material keeps its own
    # path through manifest.secrets -> secretKeyRef.
    data = _config_with_profile_env(
        [{"name": "SECRETISH", "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}}}]
    )
    with pytest.raises(ConfigError, match="valueFrom"):
        load_config(_write(tmp_path, data))


@pytest.mark.parametrize(
    "bad_name",
    [
        # the explicit unprefixed list — the third-party names D106 exempts from the prefix rule
        "HOME",
        "TZ",
        "PATH",
        "GH_TOKEN",
        "VSCODE_CLI_DATA_DIR",
        # the KUBECODER_ prefix rule — a current member ...
        "KUBECODER_ENVIRONMENT_ID",
        "KUBECODER_CONTROL_TOKEN",
        # ... and one minted after this test was written, which the shared prefix predicate covers
        # with no edit here (an enumeration of today's members would go stale — D106).
        "KUBECODER_SOMETHING_MINTED_LATER",
    ],
)
def test_profile_env_platform_owned_name_refuses_start(tmp_path: Path, bad_name: str) -> None:
    # CT-05 (R4, profile half): a platform-owned name refuses controller startup — a ConfigError
    # from load_config, so the bad chart value surfaces at deploy rather than at first create.
    # Refused, never silently discarded: a dropped entry is the drift class this surface exists to
    # avoid. The rule is IMPORTED from contracts (is_platform_env_name), so this level and the
    # manifest level cannot disagree about what the platform owns.
    data = _config_with_profile_env([{"name": bad_name, "value": "x"}])
    with pytest.raises(ConfigError, match="owned by the platform") as exc:
        load_config(_write(tmp_path, data))
    assert repr(bad_name) in str(exc.value)  # the operator sees WHICH entry is at fault


def test_profile_env_accepts_name_merely_containing_the_prefix(tmp_path: Path) -> None:
    # The reserved rule is a PREFIX rule, not a substring rule — a name that contains KUBECODER_
    # without starting with it is the operator's own name and loads cleanly.
    data = _config_with_profile_env([{"name": "MY_KUBECODER_FLAG", "value": "1"}])
    config = load_config(_write(tmp_path, data))
    assert config.profiles["claude-dev"].env[0].name == "MY_KUBECODER_FLAG"


def test_profile_env_duplicate_name_refuses_start(tmp_path: Path) -> None:
    # A duplicate within one profile's list is refused rather than resolved last-one-wins, exactly
    # as the manifest level refuses it. Silently keeping one of the two is the same drift class.
    data = _config_with_profile_env(
        [{"name": "REALM", "value": "a"}, {"name": "REALM", "value": "b"}]
    )
    with pytest.raises(ConfigError, match="duplicate profile env names"):
        load_config(_write(tmp_path, data))


@pytest.mark.parametrize("bad_name", ["", "   ", "MY.VAR", "MY-VAR", "2FAST", "MY VAR"])
def test_profile_env_non_posix_name_refuses_start(tmp_path: Path, bad_name: str) -> None:
    # CT-12's profile half: the name-shape rule is applied at THIS level too, using the same
    # shipped predicate the manifest validator uses (is_valid_env_var_name) rather than a second
    # regex. The blank/empty case is subsumed by the pattern's required leading character.
    data = _config_with_profile_env([{"name": bad_name, "value": "x"}])
    with pytest.raises(ConfigError, match="POSIX environment-variable names") as exc:
        load_config(_write(tmp_path, data))
    assert repr(bad_name) in str(exc.value)


def test_profile_env_reports_every_offender_in_one_error(tmp_path: Path) -> None:
    # CT-05: all offenders across ALL profiles are accumulated and reported together, in the
    # assert_memory_limits style — an operator fixing chart values gets every offending entry in
    # one message, not one more per redeploy. Exercises all three rules and two profiles at once.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["profiles"]["claude-dev"]["env"] = [
        {"name": "HOME", "value": "/nope"},
        {"name": "MY-VAR", "value": "x"},
        {"name": "REALM", "value": "a"},
        {"name": "REALM", "value": "b"},
    ]
    data["profiles"]["other-dev"] = copy.deepcopy(data["profiles"]["claude-dev"])
    data["profiles"]["other-dev"]["env"] = [{"name": "KUBECODER_SNEAKY", "value": "x"}]
    with pytest.raises(ConfigError) as exc:
        load_config(_write(tmp_path, data))
    message = str(exc.value)
    assert "'HOME'" in message
    assert "'MY-VAR'" in message
    assert "duplicate profile env names" in message and "'REALM'" in message
    assert "'KUBECODER_SNEAKY'" in message
    # both profiles are named, so the operator knows where each offender lives
    assert "'claude-dev'" in message and "'other-dev'" in message


def test_catalog_container_env_is_untouched_by_the_profile_env_name_rule(tmp_path: Path) -> None:
    # THE REGRESSION THAT WOULD BREAK EVERY DEPLOYMENT. The shipped chart's OpenSearch catalog
    # entry declares `discovery.type` and `plugins.security.disabled` as container env names
    # (values.yaml) — non-POSIX names that are perfectly valid here, because ServiceConfig
    # /ToolchainConfig `container` is a RAW k8s spec (D029), a different field from the new
    # profile `env`. The new rule must not reach them.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["services"]["postgres"]["container"]["env"] = [
        {"name": "discovery.type", "value": "single-node"},
        {"name": "plugins.security.disabled", "value": "true"},
    ]
    data["toolchains"]["esp-idf"]["container"]["env"] = [
        {"name": "some.dotted.name", "value": "ok"},
    ]
    config = load_config(_write(tmp_path, data))
    assert config.services["postgres"].container["env"][0]["name"] == "discovery.type"
    assert config.toolchains["esp-idf"].container["env"][0]["name"] == "some.dotted.name"


# --- slice 232: the deployment-wide catalog secrets -------------------------------------


def _config_with_deployment_secrets(secrets: dict[str, str]) -> dict:
    return {**copy.deepcopy(SAMPLE_CONFIG), "secrets": secrets}


def test_deployment_secrets_round_trip(tmp_path: Path) -> None:
    # The top-level map parses as {ENV_VAR: catalog-key} through the startup path the chart's
    # config takes; one catalog key may stand behind several variables.
    secrets = {"JENKINS_TOKEN": "jenkins-token", "JENKINS_API_TOKEN": "jenkins-token"}
    config = load_config(_write(tmp_path, _config_with_deployment_secrets(secrets)))
    assert config.secrets == secrets


def test_deployment_secrets_default_empty(tmp_path: Path) -> None:
    # A config that does not carry the key loads, and declares no deployment-wide secret — prd runs
    # on this until its stage values declare the map.
    assert "secrets" not in SAMPLE_CONFIG
    assert load_config(_write(tmp_path, SAMPLE_CONFIG)).secrets == {}


@pytest.mark.parametrize(
    "bad_name", ["HOME", "TZ", "PATH", "GH_TOKEN", "KUBECODER_MCP_TOKEN", "KUBECODER_MINTED_LATER"]
)
def test_deployment_secret_platform_owned_name_refuses_start(tmp_path: Path, bad_name: str) -> None:
    # The composer appends these after the platform block, and a container carrying a name twice
    # is accepted with the last entry winning — so a platform name here would replace HOME, the
    # clone token or a KUBECODER_ variable on every env. Refused at load, by the shared rule.
    data = _config_with_deployment_secrets({bad_name: "jenkins-token"})
    with pytest.raises(ConfigError, match="owned by the platform") as exc:
        load_config(_write(tmp_path, data))
    assert repr(bad_name) in str(exc.value)


@pytest.mark.parametrize("bad_name", ["", "MY-VAR", "2FAST", "MY VAR", "MY.VAR"])
def test_deployment_secret_non_posix_name_refuses_start(tmp_path: Path, bad_name: str) -> None:
    data = _config_with_deployment_secrets({bad_name: "jenkins-token"})
    with pytest.raises(ConfigError, match="POSIX environment-variable names") as exc:
        load_config(_write(tmp_path, data))
    assert repr(bad_name) in str(exc.value)


def test_deployment_secret_repeating_a_profile_env_name_refuses_start(tmp_path: Path) -> None:
    # The deployment declaring one variable twice — once plain in a profile, once secret here — is
    # refused rather than resolved by whichever entry the composer happens to put last.
    data = _config_with_deployment_secrets({"REALM": "jenkins-token"})
    data["profiles"]["claude-dev"]["env"] = [{"name": "REALM", "value": "homelab-dev"}]
    with pytest.raises(ConfigError, match="cannot repeat a name a profile's env declares") as exc:
        load_config(_write(tmp_path, data))
    assert "'REALM'" in str(exc.value) and "'claude-dev'" in str(exc.value)


def test_deployment_secret_names_report_every_offender_in_one_error(tmp_path: Path) -> None:
    data = _config_with_deployment_secrets(
        {"GH_TOKEN": "a", "MY-VAR": "b", "REALM": "c", "JENKINS_TOKEN": "jenkins-token"}
    )
    data["profiles"]["claude-dev"]["env"] = [{"name": "REALM", "value": "homelab-dev"}]
    with pytest.raises(ConfigError) as exc:
        load_config(_write(tmp_path, data))
    message = str(exc.value)
    assert "owned by the platform" in message and "'GH_TOKEN'" in message
    assert "POSIX environment-variable names" in message and "'MY-VAR'" in message
    assert "profile's env" in message and "'REALM'" in message
    assert "'JENKINS_TOKEN'" not in message  # the valid entry is not implicated


def test_unknown_deployment_secret_catalog_key_still_loads(tmp_path: Path) -> None:
    # The catalog is live and this load is not: a key the catalog lacks is the catalog's
    # unavailability at the next transition (podcomposer), never a controller that will not boot.
    data = _config_with_deployment_secrets({"TOKEN": "no-such-catalog-key"})
    assert load_config(_write(tmp_path, data)).secrets == {"TOKEN": "no-such-catalog-key"}


# --- slice 236: the deployment-wide plain environment ------------------------------------


def _config_with_deployment_env(env: dict[str, str], secrets: dict[str, str] | None = None) -> dict:
    return {**copy.deepcopy(SAMPLE_CONFIG), "env": env, "secrets": secrets or {}}


def test_deployment_env_round_trip(tmp_path: Path) -> None:
    env = {"JENKINS_URL": "https://jenkins.example", "EMPTY": ""}
    config = load_config(_write(tmp_path, _config_with_deployment_env(env)))
    assert config.env == env


def test_deployment_env_default_empty(tmp_path: Path) -> None:
    # A config that does not carry the key loads as before (D191): the image knowing the key rolls
    # ahead of the stage values that set it.
    assert "env" not in SAMPLE_CONFIG
    assert load_config(_write(tmp_path, SAMPLE_CONFIG)).env == {}


@pytest.mark.parametrize(
    "bad_name", ["HOME", "TZ", "PATH", "GH_TOKEN", "KUBECODER_MCP_TOKEN", "KUBECODER_MINTED_LATER"]
)
def test_deployment_env_platform_owned_name_refuses_start(tmp_path: Path, bad_name: str) -> None:
    data = _config_with_deployment_env({bad_name: "value"})
    with pytest.raises(ConfigError, match="owned by the platform") as exc:
        load_config(_write(tmp_path, data))
    assert f"env {bad_name!r}" in str(exc.value)


@pytest.mark.parametrize("bad_name", ["", "MY-VAR", "2FAST", "MY VAR", "MY.VAR"])
def test_deployment_env_non_posix_name_refuses_start(tmp_path: Path, bad_name: str) -> None:
    data = _config_with_deployment_env({bad_name: "value"})
    with pytest.raises(ConfigError, match="POSIX environment-variable names") as exc:
        load_config(_write(tmp_path, data))
    assert f"env {bad_name!r}" in str(exc.value)


def test_deployment_env_repeating_a_profile_env_name_refuses_start(tmp_path: Path) -> None:
    data = _config_with_deployment_env({"REALM": "homelab"})
    data["profiles"]["claude-dev"]["env"] = [{"name": "REALM", "value": "homelab-dev"}]
    with pytest.raises(ConfigError, match="cannot repeat a name a profile's env declares") as exc:
        load_config(_write(tmp_path, data))
    assert "env 'REALM'" in str(exc.value) and "'claude-dev'" in str(exc.value)


def test_a_name_in_both_deployment_wide_maps_refuses_start(tmp_path: Path) -> None:
    # One variable, one declaration: plain here and secret there would leave the pod carrying both.
    data = _config_with_deployment_env(
        {"JENKINS_TOKEN": "plain", "JENKINS_URL": "https://jenkins.example"},
        secrets={"JENKINS_TOKEN": "jenkins-token"},
    )
    with pytest.raises(ConfigError, match="both the deployment-wide env and secrets maps") as exc:
        load_config(_write(tmp_path, data))
    assert "'JENKINS_TOKEN'" in str(exc.value)
    assert "JENKINS_URL" not in str(exc.value)


def test_deployment_env_and_secret_names_report_every_offender_in_one_error(tmp_path: Path) -> None:
    data = _config_with_deployment_env(
        {"HOME": "a", "MY-VAR": "b", "REALM": "c", "SHARED": "d", "JENKINS_URL": "e"},
        secrets={"GH_TOKEN": "f", "SHARED": "g", "JENKINS_TOKEN": "jenkins-token"},
    )
    data["profiles"]["claude-dev"]["env"] = [{"name": "REALM", "value": "homelab-dev"}]
    with pytest.raises(ConfigError) as exc:
        load_config(_write(tmp_path, data))
    message = str(exc.value)
    assert "owned by the platform" in message
    assert "env 'HOME'" in message and "secret 'GH_TOKEN'" in message
    assert "POSIX environment-variable names" in message and "env 'MY-VAR'" in message
    assert "profile's env" in message and "env 'REALM'" in message
    assert "both the deployment-wide env and secrets maps" in message and "'SHARED'" in message
    assert "JENKINS_URL" not in message and "JENKINS_TOKEN" not in message


# --- slice 012 / 202: ServicePort.type default + the kubeconfigs declaration -----------


def test_service_port_type_defaults_to_tcp() -> None:
    # TS-05-01: a service-port spec omitting ``type`` decodes to tcp (was the removed ``other``).
    assert ServicePort.model_validate({"port": 5432}).type == PortType.tcp


def test_kubeconfigs_default_to_none_declared() -> None:
    # TS-05-02 (slice 202): a config with no kubeconfigs block parses and declares no cluster —
    # the controller's own default, from which it projects no file and requires no catalog key.
    data = copy.deepcopy(SAMPLE_CONFIG)
    del data["kubeconfigs"]
    assert ControllerConfig.model_validate(data).kubeconfigs == []


def test_kubeconfigs_parse_the_entry_shape() -> None:
    # TS-05-02: an entry decodes its camelCase catalogKey, its description and its optional grant
    # (name + deployment default); an entry with no grant is projected for every env.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    base, dev_write, _prd_write = config.kubeconfigs
    assert (base.file, base.catalog_key, base.grant) == ("config", "kubeconfig", None)
    assert base.description
    assert dev_write.catalog_key == "kubeconfig-dev-write"
    assert dev_write.grant is not None
    assert (dev_write.grant.name, dev_write.grant.default) == ("kubeDevWrite", False)


def test_kubeconfigs_grant_default_is_authored() -> None:
    # TS-05-02: a grant's deployment default is the entry's to state — the value an env that
    # authors no capability of that name inherits.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["kubeconfigs"][1]["grant"]["default"] = True
    config = ControllerConfig.model_validate(data)
    assert config.kubeconfigs[1].grant.default is True


def test_kubeconfigs_reject_an_unknown_key() -> None:
    # TS-05-02: extra=forbid still rejects an unknown sibling key inside an entry.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["kubeconfigs"][0]["bogus"] = 1
    with pytest.raises(ValidationError):
        ControllerConfig.model_validate(data)


@pytest.mark.parametrize("file", ["../config", "sub/config", "."])
def test_kubeconfigs_reject_a_file_that_is_not_a_bare_name(file: str) -> None:
    # A ``file`` carrying a path lands the subPath mount outside ~/.kube, so the deployment's own
    # declaration is refused at load rather than composing a pod that mounts somewhere else.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["kubeconfigs"][0]["file"] = file
    with pytest.raises(ValidationError) as exc:
        ControllerConfig.model_validate(data)
    assert "bare file name" in str(exc.value)


def test_kubeconfigs_reject_a_repeated_file_or_catalog_key() -> None:
    # Each entry becomes a volume named after its catalog key and a mount at ~/.kube/<file>, so a
    # repeat composes a pod the API server refuses — caught here, where the fault is authored.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["kubeconfigs"][1]["file"] = data["kubeconfigs"][0]["file"]
    with pytest.raises(ValidationError) as exc:
        ControllerConfig.model_validate(data)
    assert "more than one entry" in str(exc.value)

    data = copy.deepcopy(SAMPLE_CONFIG)
    data["kubeconfigs"][1]["catalogKey"] = data["kubeconfigs"][0]["catalogKey"]
    with pytest.raises(ValidationError) as exc:
        ControllerConfig.model_validate(data)
    assert "more than one entry" in str(exc.value)


# --- slice 209: the kubeconfigs entry's catalogKey and grant name ----------------------


@pytest.mark.parametrize(
    "catalog_key", ["kube_config.Prod", "-kubeconfig", "kube/config", "", "k" * 64]
)
def test_kubeconfigs_reject_a_catalog_key_that_is_no_volume_name(catalog_key: str) -> None:
    # The catalog key becomes the pod volume name verbatim (``_kubeconfig_projections``), so a key
    # that is no DNS-1123 label fails pod create on EVERY env in the deployment. Refused where the
    # deployment authored it, naming the key and the value.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["kubeconfigs"][0]["catalogKey"] = catalog_key
    with pytest.raises(ValidationError) as exc:
        ControllerConfig.model_validate(data)
    assert "catalogKey" in str(exc.value) and repr(catalog_key) in str(exc.value)


def test_kubeconfigs_accept_the_catalog_keys_a_deployment_writes() -> None:
    # The rule bounds catalog keys only: a grant name is a manifest capability key and is
    # legitimately camelCase, so SAMPLE_CONFIG's ``kubeDevWrite`` must survive it.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    assert [e.catalog_key for e in config.kubeconfigs] == [
        "kubeconfig",
        "kubeconfig-dev-write",
        "kubeconfig-prd-write",
    ]
    assert config.kubeconfigs[1].grant is not None
    assert config.kubeconfigs[1].grant.name == "kubeDevWrite"


@pytest.mark.parametrize(
    "built_in", ["github", "fleetAdmin", "fleet_admin", "capacityExempt", "capacity_exempt"]
)
def test_kubeconfigs_reject_a_grant_named_after_a_manifest_capability_field(built_in: str) -> None:
    # ``ManifestCapabilities`` declares ``github`` and ``fleetAdmin`` as fields, so its free-form
    # ``grants`` can never carry either key: the projection lookup would read the deployment
    # default forever and no env could flip it. Refused at load instead — which is also what makes
    # ``fleetAdmin`` a KubeCoder BUILT-IN rather than something a deployment could redefine. The
    # field's Python name is a key too (``populate_by_name``), so ``fleet_admin`` is refused alike.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["kubeconfigs"][1]["grant"] = {"name": built_in}
    with pytest.raises(ValidationError) as exc:
        ControllerConfig.model_validate(data)
    assert repr(built_in) in str(exc.value) and "reserved" in str(exc.value)


def test_the_reserved_grant_names_are_derived_from_the_manifest_model() -> None:
    # The point of the rule: a field added to ``ManifestCapabilities`` tomorrow is reserved here
    # with no edit to the controller's config module — under BOTH keys an env can author, so a
    # built-in whose Python name is multi-word reserves its camelCase alias and its field name.
    assert _RESERVED_GRANT_NAMES == {
        "github",
        "fleetAdmin",
        "fleet_admin",
        "capacityExempt",
        "capacity_exempt",
    }
    assert set(ManifestCapabilities.model_fields) == {"github", "fleet_admin", "capacity_exempt"}


# --- slice 202: github.cloneHost -------------------------------------------------------


def test_clone_host_defaults_to_github_com() -> None:
    # The one host the controller clones on, absent a chart value: today's literal, now a default.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["github"].pop("cloneHost", None)
    assert ControllerConfig.model_validate(data).github.clone_host == "github.com"


def test_clone_host_retargets_independently_of_the_api_base_url() -> None:
    # A GHE deployment names its git remote and its API separately — cloneHost is NOT derived.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["github"] = {
        "apiBaseUrl": "https://ghe.example/api/v3",
        "cloneHost": "ghe.example",
    }
    config = ControllerConfig.model_validate(data)
    assert config.github.clone_host == "ghe.example"
    assert config.github.api_base_url == "https://ghe.example/api/v3"


@pytest.mark.parametrize(
    "value",
    [
        "https://github.com",  # a scheme
        "github.com/",  # a trailing path separator
        "github.com/enterprise",  # a path
        "",  # nothing at all
        "git hub.com",  # a space
    ],
)
def test_clone_host_rejects_anything_but_a_bare_host(value: str) -> None:
    # Readers concatenate the value into ``https://<host>/``; a scheme or path there builds a
    # prefix nothing matches, so the clone would silently run token-less.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["github"] = {"cloneHost": value}
    with pytest.raises(ValidationError) as exc:
        ControllerConfig.model_validate(data)
    assert "bare host name" in str(exc.value)


# --- slice 231: digestRegistries (D274) -------------------------------------------------


def test_digest_registries_default_to_none() -> None:
    # D191's resting value: a stage whose chart sets no registry resolves nothing.
    assert ControllerConfig.model_validate(SAMPLE_CONFIG).digest_registries == []


def test_digest_registries_parse_host_and_plain_http() -> None:
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["digestRegistries"] = [
        {"host": "images.test:5000", "plainHttp": True},
        {"host": "images.example"},
    ]
    registries = ControllerConfig.model_validate(data).digest_registries
    assert [(r.host, r.plain_http) for r in registries] == [
        ("images.test:5000", True),
        ("images.example", False),
    ]


@pytest.mark.parametrize(
    "value", ["http://images.test:5000", "images.test:5000/", "images.test:5000/dev", "", "a b"]
)
def test_a_digest_registry_host_is_a_bare_host(value: str) -> None:
    # The host is compared with a reference's registry part, which never carries a scheme, a path
    # or a space: such a host would silently resolve nothing.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["digestRegistries"] = [{"host": value}]
    with pytest.raises(ValidationError) as exc:
        ControllerConfig.model_validate(data)
    assert "bare host[:port]" in str(exc.value)


def test_a_digest_registry_is_declared_once() -> None:
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["digestRegistries"] = [{"host": "images.test:5000"}, {"host": "images.test:5000"}]
    with pytest.raises(ValidationError) as exc:
        ControllerConfig.model_validate(data)
    assert "images.test:5000 more than once" in str(exc.value)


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


# --- slice 105: maxTunnels (the tunnel-reservation budget) ------------------------------


def test_max_tunnels_defaults_to_ten_when_absent() -> None:
    # An absent maxTunnels key (SAMPLE_CONFIG omits it) defaults to 10 (R1).
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    assert config.max_tunnels == 10


def test_max_tunnels_honored_when_set() -> None:
    # An explicit maxTunnels is decoded from the camelCase authoring key.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["maxTunnels"] = 4
    config = ControllerConfig.model_validate(data)
    assert config.max_tunnels == 4


# --- slice 227: timers.runTimeoutMinutes (the one run timeout) -----------------------------


def test_timers_run_timeout_defaults_to_an_hour_when_absent() -> None:
    # SAMPLE_CONFIG has no `timers` block: an existing config without it still loads.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    assert config.timers.run_timeout_minutes == 60


def test_timers_run_timeout_honored_when_set() -> None:
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["timers"] = {"runTimeoutMinutes": 15}
    config = ControllerConfig.model_validate(data)
    assert config.timers.run_timeout_minutes == 15


@pytest.mark.parametrize("value", [0, -5])
def test_timers_run_timeout_must_be_positive(value: int) -> None:
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["timers"] = {"runTimeoutMinutes": value}
    with pytest.raises(ValidationError):
        ControllerConfig.model_validate(data)


# --- slice 240: timers.overflowSlots (the scheduled runs' allowance above the cap) ------------


def test_timers_overflow_slots_default_to_none() -> None:
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    assert config.timers.overflow_slots == 0


def test_timers_overflow_slots_honored_when_set() -> None:
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["timers"] = {"overflowSlots": 2}
    config = ControllerConfig.model_validate(data)
    assert config.timers.overflow_slots == 2


def test_timers_overflow_slots_may_not_be_negative() -> None:
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["timers"] = {"overflowSlots": -1}
    with pytest.raises(ValidationError):
        ControllerConfig.model_validate(data)


def test_timers_queue_minutes_default_to_no_wait() -> None:
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    assert config.timers.queue_minutes == 0


def test_timers_queue_minutes_honored_when_set() -> None:
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["timers"] = {"queueMinutes": 30}
    config = ControllerConfig.model_validate(data)
    assert config.timers.queue_minutes == 30


def test_timers_queue_minutes_may_not_be_negative() -> None:
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["timers"] = {"queueMinutes": -1}
    with pytest.raises(ValidationError):
        ControllerConfig.model_validate(data)


# --- defaultMaxEnvironments: the cap of every node without a `nodes` entry --------------------


def test_default_max_environments_defaults_to_unset() -> None:
    # Unset is "no cap for an unlisted node", which the gate refuses (D140), and not a number.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    assert config.default_max_environments is None


@pytest.mark.parametrize("value", [0, 5])
def test_default_max_environments_honored_when_set(value: int) -> None:
    config = ControllerConfig.model_validate({**SAMPLE_CONFIG, "defaultMaxEnvironments": value})
    assert config.default_max_environments == value


def test_default_max_environments_may_not_be_negative() -> None:
    with pytest.raises(ValidationError):
        ControllerConfig.model_validate({**SAMPLE_CONFIG, "defaultMaxEnvironments": -1})


# --- slice 085: headlampLogsUrl + the logs-redirect link builder (D171) -----------------


def test_headlamp_logs_url_defaults_to_unset() -> None:
    # An absent key (SAMPLE_CONFIG omits it) parses fine and yields no link — the pre-chart state
    # the code ships in, where GET /logs/{envId} 404s. Optional is forced: a required key would
    # refuse startup until the chart delivers the value. BOTH ends of the redirect go None
    # together: no target to resolve ⇒ nothing to surface (the snapshot never advertises a 404).
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    assert config.headlamp_logs_url is None
    assert config.headlamp_logs_link("env-x") is None
    assert config.logs_redirect_url("env-x") is None


def test_logs_redirect_url_builds_our_own_route() -> None:
    # The SOURCE link the controller surfaces is derived from externalBaseUrl plus the route this
    # codebase owns — never declared by an operator, so nothing can point it somewhere that 404s.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["headlampLogsUrl"] = "https://headlamp.home/c/main/pods/ns/{env_id}?tab=logs"
    config = ControllerConfig.model_validate(data)
    assert config.logs_redirect_url("env-x") == "https://kubecoder.home/logs/env-x"


def test_logs_redirect_url_trailing_slash_safe() -> None:
    # Same rstrip("/") safety as tunnel_open_url: a trailing slash on externalBaseUrl never
    # produces a // before /logs/.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["externalBaseUrl"] = "https://kubecoder.home/"
    data["headlampLogsUrl"] = "https://headlamp.home/pods/{env_id}"
    config = ControllerConfig.model_validate(data)
    assert config.logs_redirect_url("env-x") == "https://kubecoder.home/logs/env-x"


def test_logs_redirect_url_is_our_route_never_the_headlamp_target() -> None:
    # The anti-regression that matters (mirroring the tunnel's own invariant): the SURFACED link is
    # the controller's short route; the operator's long Headlamp deep link stays server-side behind
    # the 307 and must never leak into the value handed to consumers. Swapping the two builders at
    # the projection seam would render the very URL D171 exists to keep out of the message.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["headlampLogsUrl"] = "https://headlamp.home/c/main/pods/ns/{env_id}?tab=logs"
    config = ControllerConfig.model_validate(data)
    source = config.logs_redirect_url("env-x")
    assert source is not None
    assert not source.startswith("https://headlamp.home")
    assert "headlamp" not in source
    assert source != config.headlamp_logs_link("env-x")


def test_headlamp_logs_url_parses_and_substitutes_token() -> None:
    # The camelCase authoring key decodes, and the TARGET builder substitutes the literal {env_id}
    # token. This value is server-side only — it is the redirect's destination, never surfaced.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["headlampLogsUrl"] = "https://headlamp.home/c/main/pods/ns/{env_id}?tab=logs"
    config = ControllerConfig.model_validate(data)
    assert config.headlamp_logs_url == "https://headlamp.home/c/main/pods/ns/{env_id}?tab=logs"
    assert (
        config.headlamp_logs_link("env-x") == "https://headlamp.home/c/main/pods/ns/env-x?tab=logs"
    )


def test_headlamp_logs_url_without_token_is_verbatim() -> None:
    # A template carrying no {env_id} token is a no-op substitution and redirects to itself. The
    # value is operator-owned and opaque, so this is accepted, never validated into a startup
    # refusal (the timezone posture, not the externalBaseUrl one).
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["headlampLogsUrl"] = "https://headlamp.home/"
    config = ControllerConfig.model_validate(data)
    assert config.headlamp_logs_link("env-x") == "https://headlamp.home/"


def test_headlamp_logs_url_substitutes_every_occurrence() -> None:
    # str.replace substitutes ALL occurrences — a Headlamp link that repeats the pod name (path +
    # query) resolves fully rather than half-substituted.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["headlampLogsUrl"] = "https://headlamp.home/pods/{env_id}?container={env_id}"
    config = ControllerConfig.model_validate(data)
    assert config.headlamp_logs_link("env-x") == "https://headlamp.home/pods/env-x?container=env-x"


# --- slice 027: externalBaseUrl + the tunnel-open link builder (D089) -------------------


def test_external_base_url_parses_and_builds_link() -> None:
    # TS-04-01: externalBaseUrl decodes from the camelCase key and the builder yields the https
    # link the controller surfaces (which 307-redirects to the worker's raw vscode:// deep link).
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    assert config.external_base_url == "https://kubecoder.home"
    assert (
        config.tunnel_open_url("env-x") == "https://kubecoder.home/environments/env-x/tunnel/open"
    )


def test_external_base_url_trailing_slash_safe() -> None:
    # TS-04-02: a trailing slash on externalBaseUrl never produces a // before /environments/.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["externalBaseUrl"] = "https://kubecoder.home/"
    config = ControllerConfig.model_validate(data)
    assert (
        config.tunnel_open_url("env-x") == "https://kubecoder.home/environments/env-x/tunnel/open"
    )


def test_ssh_open_url_is_the_second_redirect_under_the_same_origin() -> None:
    # The ssh link is minted beside the tunnel's, off the same externalBaseUrl and with the same
    # rstrip("/") safety — a trailing slash never produces a // before /environments/.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    assert config.ssh_open_url("env-x") == "https://kubecoder.home/environments/env-x/ssh/open"
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["externalBaseUrl"] = "https://kubecoder.home/"
    assert (
        ControllerConfig.model_validate(data).ssh_open_url("env-x")
        == "https://kubecoder.home/environments/env-x/ssh/open"
    )


def test_manual_url_derives_from_the_external_base_url() -> None:
    # slice 201: the manual's public address is DERIVED, not a key of its own — the manual sidecar
    # serves it under /help/ on the same origin — and it carries the siblings' rstrip("/") safety,
    # so a trailing slash never produces a // before /help/.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    assert config.manual_url == "https://kubecoder.home/help/"
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["externalBaseUrl"] = "https://kc.example/"
    assert ControllerConfig.model_validate(data).manual_url == "https://kc.example/help/"


def test_external_base_url_is_required_refuses_start(tmp_path: Path) -> None:
    # TS-04-03: externalBaseUrl has NO default — removing it refuses startup (distinct from
    # kubeconfigs, which defaults to empty). The missing required field surfaces as a ConfigError.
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


# --- slice 039: internalBaseUrl — required + validated in-cluster base URL (D102, CT-03) ----


def test_loads_internal_base_url(tmp_path: Path) -> None:
    # TS-03-03 (CT-03, positive): a valid in-cluster internalBaseUrl parses to the field verbatim.
    config = load_config(_write(tmp_path, SAMPLE_CONFIG))
    assert (
        config.internal_base_url
        == "http://kubecoder-controller.kubecoder-prd.svc.cluster.local:8080"
    )


def test_missing_internal_base_url_refuses_start(tmp_path: Path) -> None:
    # TS-03-01 (CT-03): internalBaseUrl has NO default — removing it refuses startup (required field
    # under extra=forbid). Driven through load_config so the ValidationError becomes a ConfigError.
    data = copy.deepcopy(SAMPLE_CONFIG)
    del data["internalBaseUrl"]
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, data))
    # And the underlying model rejection is a ValidationError (required, not defaulted).
    with pytest.raises(ValidationError):
        ControllerConfig.model_validate(data)


def test_hostless_internal_base_url_rejected(tmp_path: Path) -> None:
    # TS-03-02 (CT-03): a host-less / scheme-less internalBaseUrl (e.g. "kubecoder-controller") is
    # rejected by the validator → ConfigError (mirrors the external_base_url shape rule).
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["internalBaseUrl"] = "kubecoder-controller"
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, data))


# --- slice 083: the controller's own deployment identity (CT-02, CT-03) ---------------------


def test_deployment_id_is_read_verbatim() -> None:
    # CT-02: the id is resolved once at settings load and carried on Settings exactly as the pod
    # environment gave it — opaque, compared never parsed (the real value is a UTC stamp with a
    # space in it).
    settings = load_settings({DEPLOYMENT_ID_ENV: "2026-07-13 09:41:07Z"})
    assert settings.deployment_id == "2026-07-13 09:41:07Z"


def test_sourced_deployment_id_logs_at_info_and_does_not_warn(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # CT-02: a wired chart says so at info — and, crucially, does NOT warn (the warning is the one
    # signal that distinguishes "the chart is wired" from "the chart line was dropped"). The
    # environment is wired whole, client credential included, so any warning at all is a defect.
    with caplog.at_level(logging.INFO, logger="kubecoder_controller.config"):
        load_settings(
            {
                DEPLOYMENT_ID_ENV: "2026-07-13 09:41:07Z",
                f"{CLIENT_TOKEN_ENV_PREFIX}BOT": "bot-credential",
            }
        )
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("2026-07-13 09:41:07Z" in r.getMessage() for r in caplog.records)


def test_missing_deployment_id_falls_back_to_a_fresh_per_process_id() -> None:
    # CT-03: absent → a non-empty fallback id, and it differs across independent resolutions (the
    # per-process property: two controller processes must never share a fallback id, or the boot
    # pass would consider a stale env's stamp fresh).
    first = load_settings({})
    second = load_settings({})
    assert first.deployment_id
    assert first.deployment_id != second.deployment_id


@pytest.mark.parametrize("blank", ["", "   ", "\n\t "])
def test_blank_deployment_id_is_treated_as_absent(blank: str) -> None:
    # CT-03: a fieldRef to a missing annotation key resolves to the empty string (the pod still
    # starts), so blank MUST fall back exactly as absent does — otherwise every deployment's blank
    # id compares equal and nothing is ever rolled.
    settings = load_settings({DEPLOYMENT_ID_ENV: blank})
    assert settings.deployment_id.strip()
    assert settings.deployment_id != blank
    assert settings.deployment_id != load_settings({DEPLOYMENT_ID_ENV: blank}).deployment_id


@pytest.mark.parametrize("environ", [{}, {DEPLOYMENT_ID_ENV: "  "}])
def test_deployment_id_fallback_warns_with_the_env_var_and_the_consequence(
    caplog: pytest.LogCaptureFixture, environ: dict[str, str]
) -> None:
    # CT-03: the degradation is never silent — it names the env var and the consequence, and startup
    # goes on (no ConfigError).
    with caplog.at_level(logging.WARNING, logger="kubecoder_controller.config"):
        settings = load_settings(environ)
    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and DEPLOYMENT_ID_ENV in r.getMessage()
    ]
    assert len(warnings) == 1
    assert "every env will be restarted on every controller start" in warnings[0]
    assert settings.deployment_id in warnings[0]


# --- slice 170: the sshd configuration surface + its startup guards (V09, V10, V12, V13) ---


def _step_ca_env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    """The pod environment a configured ``stepCa`` needs to pass the startup guards: the
    provisioner password, and a root certificate path naming a readable file."""
    root = tmp_path / "ca-root.crt"
    root.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    return {
        STEP_CA_PROVISIONER_PASSWORD_ENV: "provisioner-secret",
        STEP_CA_ROOT_ENV: str(root),
        **overrides,
    }


def test_sshd_parses(tmp_path: Path) -> None:
    # V12: the camelCase aliases the chart delivers map onto the snake_case fields, stepCa included.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["sshd"] = copy.deepcopy(SSHD_CONFIG_BLOCK)
    config = load_config(_write(tmp_path, data), _step_ca_env(tmp_path))
    assert config.sshd.enabled is True
    assert config.sshd.authorized_keys == SSHD_CONFIG_BLOCK["authorizedKeys"]
    assert isinstance(config.sshd.step_ca, StepCaConfig)
    assert config.sshd.step_ca.ca_url == "https://ca.home"
    assert config.sshd.step_ca.provisioner == "kubecoder-jwk"


def test_sshd_absent_is_a_disabled_transport(tmp_path: Path) -> None:
    # V09: the D191 resting value. The config key ships one release ahead of the chart values that
    # set it, so prd genuinely runs on this default — an absent block must parse AND must be off.
    config = load_config(_write(tmp_path, SAMPLE_CONFIG), {})
    assert config.sshd.enabled is False
    assert config.sshd.authorized_keys == []
    assert config.sshd.step_ca is None


def test_sshd_step_ca_carries_no_root_cert(tmp_path: Path) -> None:
    # V10 (R5): rootCert is off the surface — the homelab root reaches the controller through the
    # image, so a chart still delivering the PEM refuses startup rather than parsing it away.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["sshd"] = copy.deepcopy(SSHD_CONFIG_BLOCK)
    data["sshd"]["stepCa"]["rootCert"] = "-----BEGIN CERTIFICATE-----\n…\n"
    with pytest.raises(ConfigError, match="rootCert"):
        load_config(_write(tmp_path, data), {STEP_CA_PROVISIONER_PASSWORD_ENV: "x"})


def test_sshd_extra_key_rejected(tmp_path: Path) -> None:
    # extra=forbid (inherited from ConfigModel), the samba block's rule: a typo in chart values
    # refuses startup rather than silently configuring nothing.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["sshd"] = {**copy.deepcopy(SSHD_CONFIG_BLOCK), "bogus": 1}
    with pytest.raises(ConfigError, match="bogus"):
        load_config(_write(tmp_path, data), {STEP_CA_PROVISIONER_PASSWORD_ENV: "x"})


def test_enabled_sshd_without_authorized_keys_refuses_start(tmp_path: Path) -> None:
    # V13: an sshd nobody can authenticate to must not deploy quietly.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["sshd"] = {"enabled": True, "authorizedKeys": []}
    with pytest.raises(ConfigError, match="sshd.enabled requires a non-empty sshd.authorizedKeys"):
        load_config(_write(tmp_path, data), {})


def test_disabled_sshd_without_authorized_keys_parses(tmp_path: Path) -> None:
    # V13's other side: the guard is scoped to an ENABLED transport, so the resting default (and a
    # deliberately-off stage) is not a refusal.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["sshd"] = {"enabled": False}
    assert load_config(_write(tmp_path, data), {}).sshd.enabled is False


def test_step_ca_without_the_password_env_refuses_start(tmp_path: Path) -> None:
    # V13: without the password the controller could only push a bare host key — the CA-outage
    # fallback — and the operator would see a working transport and never learn the certificate was
    # never requested. The message names the env var the operator has to wire.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["sshd"] = copy.deepcopy(SSHD_CONFIG_BLOCK)
    env = _step_ca_env(tmp_path)
    del env[STEP_CA_PROVISIONER_PASSWORD_ENV]
    with pytest.raises(ConfigError, match=STEP_CA_PROVISIONER_PASSWORD_ENV):
        load_config(_write(tmp_path, data), env)


def test_empty_step_ca_password_counts_as_absent(tmp_path: Path) -> None:
    # A Secret's key that is empty reaches the controller as "" rather than as a missing
    # variable — and `step` can authenticate with that no better than with nothing. Refused the same
    # way, so the empty key surfaces at deploy instead of at first signing attempt.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["sshd"] = copy.deepcopy(SSHD_CONFIG_BLOCK)
    env = _step_ca_env(tmp_path, **{STEP_CA_PROVISIONER_PASSWORD_ENV: ""})
    with pytest.raises(ConfigError, match=STEP_CA_PROVISIONER_PASSWORD_ENV):
        load_config(_write(tmp_path, data), env)


@pytest.mark.parametrize("root", ["", "   "])
def test_step_ca_without_a_root_certificate_refuses_start(tmp_path: Path, root: str) -> None:
    # Slice 209: the other deployment input to the same signing call. Without a root `step` has no
    # trust anchor at all (it has no system-trust fallback), so every env comes up on an
    # uncertified host key — the fault the operator would otherwise meet one warning line at a
    # time. A variable rendered blank is byte-identical to an unset one and is refused with it.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["sshd"] = copy.deepcopy(SSHD_CONFIG_BLOCK)
    env = {STEP_CA_PROVISIONER_PASSWORD_ENV: "provisioner-secret"}
    if root:
        env[STEP_CA_ROOT_ENV] = root
    with pytest.raises(ConfigError, match=STEP_CA_ROOT_ENV):
        load_config(_write(tmp_path, data), env)


@pytest.mark.parametrize("kind", ["missing", "directory"])
def test_step_ca_root_that_names_no_file_refuses_start(tmp_path: Path, kind: str) -> None:
    # Slice 209: a ConfigMap mounted at the wrong path, and a variable naming the mount directory
    # rather than the certificate inside it, are both a `--root` that names no certificate. The
    # message carries the offending value so the deployment is fixable from it.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["sshd"] = copy.deepcopy(SSHD_CONFIG_BLOCK)
    root = tmp_path / "ca"
    if kind == "directory":
        root.mkdir()
    env = _step_ca_env(tmp_path, **{STEP_CA_ROOT_ENV: str(root)})
    with pytest.raises(ConfigError, match=re.escape(str(root))):
        load_config(_write(tmp_path, data), env)


def test_unreadable_step_ca_root_refuses_start(tmp_path: Path) -> None:
    # Slice 209: a mode or ACL fault on the mounted file fails the signing call as surely as its
    # absence, and the controller can see it at load.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["sshd"] = copy.deepcopy(SSHD_CONFIG_BLOCK)
    root = tmp_path / "unreadable-root.crt"
    root.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    root.chmod(0o000)
    env = _step_ca_env(tmp_path, **{STEP_CA_ROOT_ENV: str(root)})
    with pytest.raises(ConfigError, match="cannot read"):
        load_config(_write(tmp_path, data), env)


def test_every_sshd_guard_reports_together(tmp_path: Path) -> None:
    # The accumulating shape the other assert_* guards use: an operator fixing chart values wants
    # every offence in one message, not one more per redeploy.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["sshd"] = {
        "enabled": True,
        "authorizedKeys": [],
        "stepCa": copy.deepcopy(SSHD_CONFIG_BLOCK["stepCa"]),
    }
    with pytest.raises(ConfigError) as exc:
        load_config(_write(tmp_path, data), {})
    assert "sshd.authorizedKeys" in str(exc.value)
    assert STEP_CA_PROVISIONER_PASSWORD_ENV in str(exc.value)
    assert STEP_CA_ROOT_ENV in str(exc.value)


def test_step_ca_password_is_carried_on_settings() -> None:
    # The password is operational settings, never config: the config file is a plain ConfigMap.
    wired = load_settings({STEP_CA_PROVISIONER_PASSWORD_ENV: "provisioner-secret"})
    assert wired.step_ca_provisioner_password == "provisioner-secret"
    assert load_settings({}).step_ca_provisioner_password is None


def test_step_ca_root_is_carried_on_settings() -> None:
    # Slice 201: the root certificate is deployment material named by path, not a baked file and
    # not a config key. Unset — and a chart value that rendered empty — both reach Settings as no
    # root at all, which slice 209's guard refuses beside a configured `sshd.stepCa`.
    wired = load_settings({STEP_CA_ROOT_ENV: "/etc/ssl/homelab/homelab-root.crt"})
    assert wired.step_ca_root == "/etc/ssl/homelab/homelab-root.crt"
    assert load_settings({}).step_ca_root is None
    assert load_settings({STEP_CA_ROOT_ENV: "  "}).step_ca_root is None


# --- slice 213: the fleetAdmin capability's deployment half -----------------------------


def test_the_fleet_adapter_is_carried_on_settings_when_both_variables_are_set() -> None:
    # The chart's half of the capability arrives as two Deployment env vars rather than as
    # `controllerConfig` keys, and settings resolve them ONCE into the single value every site
    # reads. Both values are carried verbatim — an endpoint and a Secret name are opaque here.
    settings = load_settings(
        {
            FLEET_ADAPTER_URL_ENV: "http://kubecoder-mcp:8080/mcp",
            FLEET_ADAPTER_SECRET_ENV: "kubecoder-mcp-auth-token",
        }
    )
    assert settings.fleet_adapter == FleetAdapter(
        url="http://kubecoder-mcp:8080/mcp", secret_name="kubecoder-mcp-auth-token"
    )


@pytest.mark.parametrize(
    ("environ", "why"),
    [
        ({}, "a stage whose chart predates the values"),
        ({FLEET_ADAPTER_URL_ENV: "http://kubecoder-mcp:8080/mcp"}, "no bearer reference"),
        ({FLEET_ADAPTER_SECRET_ENV: "kubecoder-mcp-auth-token"}, "no endpoint"),
        (
            {FLEET_ADAPTER_URL_ENV: "  ", FLEET_ADAPTER_SECRET_ENV: "kubecoder-mcp-auth-token"},
            "an endpoint rendered from an empty chart value",
        ),
        (
            {FLEET_ADAPTER_URL_ENV: "http://kubecoder-mcp:8080/mcp", FLEET_ADAPTER_SECRET_ENV: ""},
            "a Secret name rendered from an empty chart value",
        ),
    ],
)
def test_a_deployment_missing_either_half_carries_no_fleet_adapter(
    environ: dict[str, str], why: str
) -> None:
    # None is "this deployment cannot provide the capability" — never a startup failure: an env
    # that asks starts anyway, warned (D199). Blank reads exactly like unset, because a
    # `secretKeyRef` composed against "" would fail the pod at apply.
    assert load_settings(environ).fleet_adapter is None, why


# --- slice 171: the codeTunnel configuration surface, the tunnel's only authoring level ---


def test_code_tunnel_parses(tmp_path: Path) -> None:
    # The camelCase key the chart would deliver maps onto the snake_case field.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["codeTunnel"] = {"enabled": True, "autoStart": True}
    config = load_config(_write(tmp_path, data), {})
    assert config.code_tunnel.enabled is True
    assert config.code_tunnel.auto_start is True


def test_code_tunnel_absent_is_off(tmp_path: Path) -> None:
    # No values file declares the block on either stage, so this default is what both deployments
    # run on — an absent block must parse AND must be off on both fields.
    config = load_config(_write(tmp_path, SAMPLE_CONFIG), {})
    assert config.code_tunnel.enabled is False
    assert config.code_tunnel.auto_start is False


def test_code_tunnel_extra_key_rejected(tmp_path: Path) -> None:
    # extra=forbid: a typo in chart values refuses startup rather than silently configuring nothing.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["codeTunnel"] = {"enabled": True, "bogus": 1}
    with pytest.raises(ConfigError, match="bogus"):
        load_config(_write(tmp_path, data), {})


def test_profile_no_longer_carries_a_code_tunnel_block(tmp_path: Path) -> None:
    # The clean break at the profile level: `ProfileConfig` is extra=forbid, so a ConfigMap still
    # declaring `profiles.<name>.codeTunnel` refuses startup rather than parsing the key away.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["profiles"]["claude-dev"]["codeTunnel"] = {"autoStart": True}
    with pytest.raises(ConfigError, match="codeTunnel"):
        load_config(_write(tmp_path, data), {})


def test_profile_no_longer_carries_a_claude_code_block(tmp_path: Path) -> None:
    # The default-session seed left the product: `ProfileConfig` is extra=forbid, so a ConfigMap
    # still declaring `profiles.<name>.claudeCode` refuses startup rather than parsing it away.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["profiles"]["claude-dev"]["claudeCode"] = {"autoStart": True}
    with pytest.raises(ConfigError, match="claudeCode"):
        load_config(_write(tmp_path, data), {})


# --- slice 182b: the surface ① client registry is discovered from the pod environment -------


def test_client_registry_is_every_client_token_var_by_lowercased_suffix() -> None:
    # The registry is whatever KUBECODER_CLIENT_TOKEN_<NAME> vars the pod carries — the suffix,
    # lowercased, is the client's stable name. Adding a static client is a chart entry, never a
    # controller edit, so nothing here hard-codes the set.
    settings = load_settings(
        {
            f"{CLIENT_TOKEN_ENV_PREFIX}BOT": "bot-credential",
            f"{CLIENT_TOKEN_ENV_PREFIX}MCP": "mcp-credential",
            f"{CLIENT_TOKEN_ENV_PREFIX}CONVERTER": "converter-credential",
            "KUBECODER_NAMESPACE": "kubecoder-prd",
        }
    )
    assert settings.clients.names == ("bot", "converter", "mcp")
    assert settings.clients.resolve("mcp-credential").name == "mcp"
    assert settings.clients.resolve("nothing-registered") is None


@pytest.mark.parametrize("blank", ["", "   ", "\n\t "])
def test_a_blank_client_token_is_a_client_that_is_not_registered(blank: str) -> None:
    # Revocation is dropping the client's chart entry and redeploying, and a key that materialised
    # empty arrives as "" — neither may register a client or refuse startup.
    settings = load_settings(
        {f"{CLIENT_TOKEN_ENV_PREFIX}BOT": blank, f"{CLIENT_TOKEN_ENV_PREFIX}MCP": "mcp-credential"}
    )
    assert settings.clients.names == ("mcp",)


def test_a_suffix_less_client_token_var_registers_nothing() -> None:
    # The prefix test discovers variables; it is true of the bare prefix too, which leaves no name.
    # A principal named "" is unrestricted, keys per-client state by nothing, and renders in the
    # startup line as a field an operator cannot tell from a wired client — so it must not be
    # registered. Its well-formed siblings are unaffected: one malformed chart entry is one client
    # missing, not a dead registry.
    settings = load_settings(
        {CLIENT_TOKEN_ENV_PREFIX: "unnamed-credential", f"{CLIENT_TOKEN_ENV_PREFIX}BOT": "bot-cred"}
    )
    assert settings.clients.names == ("bot",)
    assert settings.clients.resolve("unnamed-credential") is None


def test_a_suffix_less_client_token_var_warns_by_name(caplog: pytest.LogCaptureFixture) -> None:
    # Skipping it silently is how a chart entry that never took effect looks exactly like one that
    # was never written, so the variable is named in the log.
    with caplog.at_level(logging.WARNING, logger="kubecoder_controller.config"):
        load_settings(
            {CLIENT_TOKEN_ENV_PREFIX: "unnamed-credential", f"{CLIENT_TOKEN_ENV_PREFIX}BOT": "b"}
        )
    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and CLIENT_TOKEN_ENV_PREFIX in r.getMessage()
    ]
    assert len(warnings) == 1
    assert "rejects every client bearer" not in warnings[0]  # a client is registered; this is not
    assert not any("unnamed-credential" in r.getMessage() for r in caplog.records)


def test_no_client_token_var_loads_an_empty_registry_and_warns() -> None:
    # An empty registry denies every client bearer (auth.py) instead of opening surface ①, and the
    # controller still boots — the degradation is loud, never fatal.
    settings = load_settings({})
    assert settings.clients.names == ()


def test_empty_client_registry_warns_with_the_env_prefix_and_the_consequence(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="kubecoder_controller.config"):
        load_settings({})
    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and CLIENT_TOKEN_ENV_PREFIX in r.getMessage()
    ]
    assert len(warnings) == 1
    assert "rejects every client bearer" in warnings[0]


def test_registered_clients_are_logged_by_name_and_never_by_credential(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The names are what an operator needs to see to tell a wired deploy from a dropped chart line;
    # the credential is never loggable.
    with caplog.at_level(logging.INFO, logger="kubecoder_controller.config"):
        load_settings({f"{CLIENT_TOKEN_ENV_PREFIX}BOT": "bot-credential"})
    messages = [r.getMessage() for r in caplog.records]
    assert any("bot" in m for m in messages)
    assert not any("bot-credential" in m for m in messages)


# --- slice 201: the exposure DNS suffix -------------------------------------------------


@pytest.mark.parametrize("exposure", [None, {}, {"dnsSuffix": ""}])
def test_a_missing_dns_suffix_is_an_empty_one(tmp_path: Path, exposure: dict | None) -> None:
    # A deployment without DNS of its own: whether the key is empty, is not there or the block
    # itself (``None`` here) is not, the controller starts and no env has a name.
    data = copy.deepcopy(SAMPLE_CONFIG)
    del data["exposure"]
    if exposure is not None:
        data["exposure"] = exposure
    assert load_config(_write(tmp_path, data)).exposure == ExposureConfig(dns_suffix="")


def test_dns_suffix_honored_when_set(tmp_path: Path) -> None:
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["exposure"] = {"dnsSuffix": "envs.example.test"}
    config = load_config(_write(tmp_path, data))
    assert config.exposure.dns_suffix == "envs.example.test"


@pytest.mark.parametrize(
    "suffix",
    [" ", ".home", "home.", "HOME", "ho me", "a..b", "a" * 64, ".".join(["a" * 62] * 5)],
)
def test_malformed_dns_suffix_refuses_start(tmp_path: Path, suffix: str) -> None:
    # The externalBaseUrl posture, not the timezone one: the suffix reaches SSH host-certificate
    # principals and edge hostnames, so a value that is no DNS name — one carrying the joining dot
    # itself, an over-63 label, or an over-253 whole suffix — fails the deploy rather than minting
    # names that break at TLS/SSH time.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["exposure"] = {"dnsSuffix": suffix}
    with pytest.raises(ConfigError, match="dnsSuffix"):
        load_config(_write(tmp_path, data))


# --- slice 201: the exposure annotation templates ---------------------------------------


def test_exposure_annotations_default_to_none(tmp_path: Path) -> None:
    # An annotation key is the vocabulary of whatever DNS and edge the deployment runs, so a
    # config naming none gets none.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["exposure"] = {"dnsSuffix": "envs.example.test"}
    config = load_config(_write(tmp_path, data))
    assert config.exposure.service_annotations == {}
    assert config.exposure.front_service_annotations == {}


def test_exposure_annotations_honored_when_set(tmp_path: Path) -> None:
    # A different provider's vocabulary — an external-dns key set on the env Service, and a front
    # Service map that drops to a single key — is config, not code.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["exposure"] = {
        "dnsSuffix": "envs.example.test",
        "serviceAnnotations": {
            "external-dns.alpha.kubernetes.io/hostname": "{host}",
            "external-dns.alpha.kubernetes.io/ttl": "60",
        },
        "frontServiceAnnotations": {"traefik.ingress.kubernetes.io/router.rule": "Host(`{host}`)"},
    }
    config = load_config(_write(tmp_path, data))
    assert config.exposure.service_annotations == {
        "external-dns.alpha.kubernetes.io/hostname": "{host}",
        "external-dns.alpha.kubernetes.io/ttl": "60",
    }
    assert config.exposure.front_service_annotations == {
        "traefik.ingress.kubernetes.io/router.rule": "Host(`{host}`)"
    }


def test_empty_exposure_annotation_maps_are_accepted(tmp_path: Path) -> None:
    # A deployment whose exposure provider needs no annotation at all (a plain LoadBalancer with
    # cluster DNS) says so with empty maps rather than by editing the composer.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["exposure"] |= {"serviceAnnotations": {}, "frontServiceAnnotations": {}}
    config = load_config(_write(tmp_path, data))
    assert config.exposure.service_annotations == {}
    assert config.exposure.front_service_annotations == {}


def test_unknown_annotation_placeholder_refuses_start(tmp_path: Path) -> None:
    # Caught at load, not at compose: an unsubstitutable placeholder would otherwise fail every
    # bring-up in the deployment rather than the deploy that introduced it.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["exposure"]["frontServiceAnnotations"] = {"edge/name": "{hostname}"}
    with pytest.raises(ConfigError, match="frontServiceAnnotations"):
        load_config(_write(tmp_path, data))


def test_port_placeholder_is_rejected_on_the_env_service(tmp_path: Path) -> None:
    # ``{port}`` exists only where there IS one port — a front Service. The env Service publishes
    # every one of the env's ports, so a template naming it there has no answer.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["exposure"]["serviceAnnotations"] = {"dns/hostname": "{host}:{port}"}
    with pytest.raises(ConfigError, match="serviceAnnotations"):
        load_config(_write(tmp_path, data))


# --- slice 209: annotation templates that do not render, and annotation keys -------------


@pytest.mark.parametrize(
    "template", ["{host:{port}}", "{host", "host}", "{0}", "{host!z}", "{host.nope}"]
)
def test_a_template_that_cannot_render_refuses_start(tmp_path: Path, template: str) -> None:
    # Validated by rendering, not by parsing placeholders out: ``Formatter().parse`` reports a
    # replacement field nested in a format spec as part of the spec, so ``{host:{port}}`` passed a
    # parse-based check and then raised ``KeyError`` inside ``_render_annotations`` on EVERY env
    # bring-up. A trial render catches that shape and every other one in the same rule.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["exposure"]["serviceAnnotations"] = {"dns/hostname": template}
    with pytest.raises(ConfigError, match="serviceAnnotations"):
        load_config(_write(tmp_path, data))


def test_the_refusal_names_the_key_and_the_template(tmp_path: Path) -> None:
    # A deployment fixes its own file from the message: the annotation key at fault, the template
    # that broke, and the placeholders that were available.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["exposure"]["serviceAnnotations"] = {"dns/hostname": "{host:{port}}"}
    with pytest.raises(ConfigError) as exc:
        load_config(_write(tmp_path, data))
    message = str(exc.value)
    assert "'dns/hostname'" in message
    assert "'{host:{port}}'" in message
    assert "{host}" in message


@pytest.mark.parametrize(
    "key",
    [
        "Bad Key",
        "-hostname",
        "dns.webathome.org/",
        "a/b/hostname",
        "DNS.Example.COM/hostname",
        "k" * 64,
    ],
)
@pytest.mark.parametrize("map_key", ["serviceAnnotations", "frontServiceAnnotations"])
def test_an_annotation_key_that_is_no_qualified_name_refuses_start(
    tmp_path: Path, map_key: str, key: str
) -> None:
    # Today such a key starts the controller clean and is refused by the API server at Service
    # create — on every env. Both maps are covered; they are the only two that exist.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["exposure"][map_key] = {key: "{host}"}
    with pytest.raises(ConfigError) as exc:
        load_config(_write(tmp_path, data))
    assert map_key in str(exc.value) and repr(key) in str(exc.value)


@pytest.mark.parametrize("key", ["hostname", "dns.webathome.org/hostname", "k8s.io/a_b.c-d"])
def test_legal_annotation_keys_are_accepted(tmp_path: Path, key: str) -> None:
    # A prefix-less key, a prefixed one, and a name part using every character a qualified name
    # allows — the rule bounds the API server's shape, nothing narrower.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["exposure"]["serviceAnnotations"] = {key: "{host}"}
    assert load_config(_write(tmp_path, data)).exposure.service_annotations == {key: "{host}"}


# --- what needs DNS is refused without a suffix -------------------------------------------


@pytest.mark.parametrize("suffix", [{}, {"dnsSuffix": ""}])
@pytest.mark.parametrize(
    ("map_key", "template"),
    [
        ("serviceAnnotations", "{host}"),
        ("frontServiceAnnotations", "{host}"),
        ("frontServiceAnnotations", "Host(`{host!s}`) at {port}"),
    ],
)
def test_an_annotation_that_names_the_host_refuses_start_without_a_suffix(
    tmp_path: Path, suffix: dict, map_key: str, template: str
) -> None:
    # It would publish or route a name that no env has. The message names the annotation's key and
    # the one that gives it a name.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["exposure"] = {**suffix, map_key: {"example.com/ttl": "60", "dns/hostname": template}}
    with pytest.raises(ConfigError) as exc:
        load_config(_write(tmp_path, data))
    message = str(exc.value)
    assert f"exposure.{map_key} template for 'dns/hostname'" in message
    assert "exposure.dnsSuffix" in message


def test_an_annotation_that_names_no_host_needs_no_suffix(tmp_path: Path) -> None:
    # A doubled brace is the text ``{host}``, and no placeholder.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["exposure"] = {
        "serviceAnnotations": {"example.com/pool": "envs", "example.com/note": "{{host}}"},
        "frontServiceAnnotations": {"example.com/target-port": "{port}"},
    }
    config = load_config(_write(tmp_path, data))
    assert config.exposure.service_annotations == data["exposure"]["serviceAnnotations"]
    assert config.exposure.front_service_annotations == {"example.com/target-port": "{port}"}


def test_step_ca_without_a_suffix_refuses_start(tmp_path: Path) -> None:
    # A certificate holds the env's name, and the rest of what signing takes is in place here.
    data = copy.deepcopy(SAMPLE_CONFIG)
    data["sshd"] = copy.deepcopy(SSHD_CONFIG_BLOCK)
    data["exposure"] = {}
    with pytest.raises(ConfigError, match=r"sshd\.stepCa requires exposure\.dnsSuffix"):
        load_config(_write(tmp_path, data), _step_ca_env(tmp_path))

    del data["sshd"]["stepCa"]
    assert load_config(_write(tmp_path, data), {}).sshd.enabled is True


# --- slice 249: sandboxAppArmorProfile ------------------------------------------------------


def test_sandbox_app_armor_profile_defaults_to_unset(tmp_path: Path) -> None:
    # D191: the key ships ahead of the stage values that set it, so a config without it loads —
    # on the safe resting value, no profile.
    assert "sandboxAppArmorProfile" not in SAMPLE_CONFIG
    assert load_config(_write(tmp_path, SAMPLE_CONFIG)).sandbox_app_armor_profile is None


def test_sandbox_app_armor_profile_loads_verbatim(tmp_path: Path) -> None:
    data = {**copy.deepcopy(SAMPLE_CONFIG), "sandboxAppArmorProfile": "kubecoder-sandbox"}
    assert load_config(_write(tmp_path, data)).sandbox_app_armor_profile == "kubecoder-sandbox"


def test_a_blank_sandbox_app_armor_profile_refuses_start(tmp_path: Path) -> None:
    # Stamped as a Localhost profile with an empty localhostProfile, the API server would refuse
    # every env pod at create; the load refuses it instead.
    data = {**copy.deepcopy(SAMPLE_CONFIG), "sandboxAppArmorProfile": ""}
    with pytest.raises(ConfigError, match="sandboxAppArmorProfile"):
        load_config(_write(tmp_path, data))
