"""The checksums of the Secret values a pod reads only at its start: which references count, what a
checksum gives away, and what a Secret or a key that cannot be read costs."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import logging
from types import SimpleNamespace
from typing import Any

import pytest

from kubecoder_contracts import Manifest
from kubecoder_controller.config import ControllerConfig, FleetAdapter
from kubecoder_controller.constants import SECRET_CHECKSUMS_ANNOTATION
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.live import start_secret_references
from kubecoder_controller.podcomposer import PodComposer
from kubecoder_controller.secret_checksums import (
    secret_checksums,
    stamp_secret_checksums,
)

from .conftest import (
    CATALOG_SECRET_NAME,
    SAMBA_CONFIG_BLOCK,
    SAMPLE_CATALOG_KEYS,
    SAMPLE_CONFIG,
    SAMPLE_DEPLOYMENT_ID,
    SECRET_SERVICE_BLOCK,
    FakeCoreV1,
    _api_exception,
    fake_secret_catalog,
    read_back_pod,
)

ENV_ID = "pvginkel-designassistant-abc123"
REPO = "pvginkel/DesignAssistant"
CHECKSUM_KEY = base64.b64encode(b"k" * 32).decode()
FLEET_SECRET = "kubecoder-mcp-auth-token"
SAMBA_SECRET = SAMBA_CONFIG_BLOCK["credentialSecret"]


def _b64(value: str) -> str:
    return base64.b64encode(value.encode()).decode()


def _core(secrets: dict[str, dict[str, str]]) -> FakeCoreV1:
    core = FakeCoreV1()
    for name, values in secrets.items():
        core.secrets[name] = SimpleNamespace(data={k: _b64(v) for k, v in values.items()})
    return core


def _k8s(core: FakeCoreV1) -> K8sClient:
    return K8sClient("kubecoder-prd", core, None, sleep=lambda _s: None)


def _composer(config: dict[str, Any], *keys: str) -> PodComposer:
    return PodComposer(
        ControllerConfig.model_validate(config),
        "kubecoder-prd",
        fake_secret_catalog([*SAMPLE_CATALOG_KEYS, *keys]),
        SAMPLE_DEPLOYMENT_ID,
        FleetAdapter(url="http://kubecoder-mcp:8080/mcp", secret_name=FLEET_SECRET),
    )


def _pod(
    manifest: dict[str, Any], *keys: str, config: dict[str, Any] | None = None
) -> dict[str, Any]:
    composer = _composer(config or SAMPLE_CONFIG, *keys)
    return composer.compose(
        ENV_ID,
        REPO,
        Manifest.model_validate(manifest),
        "control-tok",
        f"{ENV_ID}.self-tok",
        CHECKSUM_KEY,
        None,
        catalog_names=composer.catalog_names(),
    ).pod


def _references(pod: Any) -> set[tuple[str, str | None]]:
    """What the pod reads at its start, less the env's own control Secret, whose tokens every pod
    reads."""
    return {ref for ref in start_secret_references(pod) if ref[0] != f"{ENV_ID}-control"}


# --- which references count ------------------------------------------------------------


def test_every_value_a_pod_reads_only_at_its_start_is_a_reference() -> None:
    # One pod with each kind: the dev container's variables (the github token, the manifest's own,
    # the deployment-wide one, the fleet token), a service container's, both granted kubeconfigs and
    # samba's envFrom, whose keys only the Secret knows.
    config = {
        **copy.deepcopy(SAMPLE_CONFIG),
        "services": {
            **SAMPLE_CONFIG["services"],
            "gitproxy": {
                **copy.deepcopy(SECRET_SERVICE_BLOCK),
                "secrets": {"SERVICE_TOKEN": "service-key"},
            },
        },
        "samba": SAMBA_CONFIG_BLOCK,
        "secrets": {"EVERY_ENV": "deployment-key"},
    }
    manifest = {
        "cwd": "DesignAssistant",
        "capabilities": {"github": "rw", "fleetAdmin": True, "kubePrdWrite": True},
        "services": ["gitproxy"],
        "tools": [{"use": "esp-idf"}],
        "secrets": {"OPENAI_API_KEY": "openai-api-key"},
        "secretFiles": ["file-key"],
    }
    composed = _pod(manifest, "service-key", "deployment-key", "file-key", config=config)
    # Asked of the body the composer wrote and of the pod the kubernetes client hands back, whose
    # keys are spelled otherwise: a reference seen in one alone would read as a change for ever.
    assert (
        _references(read_back_pod(composed))
        == _references(composed)
        == {
            (CATALOG_SECRET_NAME, "github-rw"),
            (CATALOG_SECRET_NAME, "openai-api-key"),
            (CATALOG_SECRET_NAME, "deployment-key"),
            (CATALOG_SECRET_NAME, "service-key"),
            (CATALOG_SECRET_NAME, "kubeconfig"),
            (CATALOG_SECRET_NAME, "kubeconfig-prd-write"),
            (FLEET_SECRET, "token"),
            (SAMBA_SECRET, None),
        }
    )


def test_the_secret_files_volume_is_no_reference() -> None:
    # The kubelet refreshes it in place, so the pod never holds an old value of it.
    pod = _pod({"cwd": "DesignAssistant", "secretFiles": ["file-key"]}, "file-key")
    assert "file-key" in json.dumps(pod["spec"]["volumes"])
    assert _references(pod) == {(CATALOG_SECRET_NAME, "kubeconfig")}


def test_a_key_that_is_a_file_and_a_variable_counts_for_the_variable() -> None:
    # The deployment-wide map may project a key the manifest also takes as a file; the file follows
    # the Secret, the variable does not.
    pod = _pod(
        {"cwd": "DesignAssistant", "secretFiles": ["shared-key"]},
        "shared-key",
        config={**SAMPLE_CONFIG, "secrets": {"SHARED": "shared-key"}},
    )
    assert (CATALOG_SECRET_NAME, "shared-key") in _references(pod)


def test_a_reference_a_catalog_container_brings_along_counts() -> None:
    # What the pod references, not what the manifest declares: a raw container of the deployment's
    # catalogs is composed verbatim, so its own references are the pod's.
    config = copy.deepcopy(SAMPLE_CONFIG)
    config["services"]["postgres"]["container"]["env"] = [
        {"name": "PLAIN", "value": "x"},
        {"name": "NODE", "valueFrom": {"fieldRef": {"fieldPath": "spec.nodeName"}}},
        {
            "name": "PG_PASSWORD",
            "valueFrom": {"secretKeyRef": {"name": "postgres-auth", "key": "password"}},
        },
    ]
    config["toolchains"]["esp-idf"]["container"]["envFrom"] = [
        {"configMapRef": {"name": "esp-settings"}},
        {"secretRef": {"name": "esp-auth"}},
    ]
    manifest = {
        "cwd": "DesignAssistant",
        "services": ["postgres"],
        "tools": [{"use": "esp-idf"}],
    }
    assert _references(_pod(manifest, config=config)) == {
        ("postgres-auth", "password"),
        ("esp-auth", None),
        (CATALOG_SECRET_NAME, "kubeconfig"),
    }


# --- the checksums ---------------------------------------------------------------------


def test_each_value_has_a_checksum_of_its_own() -> None:
    core = _core({"catalog": {"a": "one", "b": "two", "unused": "three"}, "samba": {"P": "pw"}})
    references = {("catalog", "a"), ("catalog", "b"), ("samba", None)}

    before = secret_checksums(_k8s(core), ENV_ID, references, CHECKSUM_KEY)
    assert {name: set(keys) for name, keys in before.items()} == {
        "catalog": {"a", "b"},
        "samba": {"P"},  # an envFrom takes every key the Secret holds
    }
    assert secret_checksums(_k8s(core), ENV_ID, references, CHECKSUM_KEY) == before

    core.secrets["catalog"].data["b"] = _b64("two, renewed")
    after = secret_checksums(_k8s(core), ENV_ID, references, CHECKSUM_KEY)
    assert after["catalog"]["b"] != before["catalog"]["b"]
    assert after["catalog"]["a"] == before["catalog"]["a"]
    assert after["samba"] == before["samba"]


def test_a_checksum_is_no_test_of_a_guess() -> None:
    # Whoever reads the annotation holds the names and the checksum and lacks the key: no plain hash
    # of the right guess is the checksum, and another key gives another one.
    core = _core({"samba": {"P": "hunter2"}})
    references: set[tuple[str, str | None]] = {("samba", None)}
    checksum = secret_checksums(_k8s(core), ENV_ID, references, CHECKSUM_KEY)["samba"]["P"]

    encoded = _b64("hunter2")
    for guess in ("hunter2", encoded, f"samba/P={encoded}", "samba/P=hunter2"):
        assert hashlib.sha256(guess.encode()).hexdigest() != checksum
    other_key = base64.b64encode(b"o" * 32).decode()
    assert secret_checksums(_k8s(core), ENV_ID, references, other_key)["samba"]["P"] != checksum


def test_two_references_holding_one_value_do_not_show_it() -> None:
    # A session knows the values of its own variables, so an equal checksum elsewhere on its pod
    # would tell it a value it does not hold.
    core = _core({"catalog": {"a": "same", "b": "same"}, "samba": {"a": "same"}})
    checksums = secret_checksums(
        _k8s(core), ENV_ID, {("catalog", "a"), ("catalog", "b"), ("samba", "a")}, CHECKSUM_KEY
    )
    assert len({c for keys in checksums.values() for c in keys.values()}) == 3


def test_an_empty_value_has_a_checksum() -> None:
    # Present and empty is a value: filling it in later is a change.
    core = _core({"catalog": {"a": ""}})
    assert secret_checksums(_k8s(core), ENV_ID, {("catalog", "a")}, CHECKSUM_KEY)["catalog"]["a"]


class _FailingSecrets(FakeCoreV1):
    """Reads of a named Secret raise what it maps to."""

    def __init__(self, failures: dict[str, Exception]) -> None:
        super().__init__()
        self.failures = failures

    def read_namespaced_secret(self, name: str, _ns: str, **kw: Any) -> Any:
        if name in self.failures:
            raise self.failures[name]
        return super().read_namespaced_secret(name, _ns, **kw)


def test_what_cannot_be_read_has_no_checksum_and_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A refused read, one that dies on the way, a Secret that is not there and a key it does not
    # hold: each costs its own values the checksum, is named in the log, and stops nothing. What the
    # failure itself says stays out of the log, for it can quote what it failed on.
    core = _FailingSecrets(
        {
            "refused": _api_exception(403, body="s3cret-body"),
            "dropped": ValueError("could not deserialize s3cret-value"),
        }
    )
    core.secrets["catalog"] = SimpleNamespace(data={"a": _b64("s3cret-a")})
    core.secrets["empty"] = SimpleNamespace(data=None)
    references: set[tuple[str, str | None]] = {
        ("refused", "x"),
        ("dropped", None),
        ("gone", "x"),
        ("empty", "x"),
        ("catalog", "a"),
        ("catalog", "missing"),
    }
    with caplog.at_level(logging.DEBUG):
        checksums = secret_checksums(_k8s(core), ENV_ID, references, CHECKSUM_KEY)

    assert {name: set(keys) for name, keys in checksums.items() if keys} == {"catalog": {"a"}}
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
        f"env {ENV_ID}: Secret catalog holds no key missing; it goes without a checksum",
        f"env {ENV_ID}: Secret dropped could not be read (ValueError); it goes without a checksum",
        f"env {ENV_ID}: Secret empty holds no key x; it goes without a checksum",
        f"env {ENV_ID}: Secret gone does not exist; it goes without a checksum",
        f"env {ENV_ID}: Secret refused could not be read (403); it goes without a checksum",
    ]
    for unspoken in ("s3cret", _b64("s3cret-a"), CHECKSUM_KEY, checksums["catalog"]["a"]):
        assert unspoken not in caplog.text


def test_a_pod_that_reads_nothing_at_its_start_is_stamped_all_the_same() -> None:
    # The floor of a deployment without samba. The empty annotation is what tells it from a pod
    # composed before there were checksums.
    pod = (
        _composer(SAMPLE_CONFIG)
        .compose_recovery(ENV_ID, REPO, "control-tok", f"{ENV_ID}.self-tok", CHECKSUM_KEY, None)
        .pod
    )
    stamp_secret_checksums(_k8s(FakeCoreV1()), ENV_ID, pod, CHECKSUM_KEY)
    assert pod["metadata"]["annotations"][SECRET_CHECKSUMS_ANNOTATION] == "{}"
