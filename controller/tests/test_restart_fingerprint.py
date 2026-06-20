"""Restart-fingerprint extraction + delta detection (slice 006, D1/D2; CT-04/CT-05).

The running side is a hand-built pod/Service dict (the shapes ``PodComposer`` applies — so a
test can write the running resource strings verbatim, which is what makes the D2
canonicalisation-equivalence trap expressible). The candidate side is a real
``PodComposer.compose`` against a constructed ``Manifest``. The extractor reduces both to the
same six-member fingerprint and ``compute_restart_deltas`` reports the differing members.
"""

from __future__ import annotations

import copy
from typing import Any

from kubecoder_contracts import Manifest, RestartDeltaField
from kubecoder_controller.config import ControllerConfig
from kubecoder_controller.podcomposer import ComposedEnv, PodComposer
from kubecoder_controller.restart_fingerprint import (
    compute_restart_deltas,
    fingerprint,
    fingerprint_from_composed,
)

from .conftest import SAMPLE_CONFIG, SAMPLE_MANIFEST

CATALOG = "kubecoder-secret-catalog"
DEV_NAME = "dev"


def _config() -> ControllerConfig:
    return ControllerConfig.model_validate(SAMPLE_CONFIG)


def _composer(config: ControllerConfig) -> PodComposer:
    return PodComposer(config, "kubecoder-prd", CATALOG)


def _compose(manifest_overrides: dict[str, Any] | None = None) -> ComposedEnv:
    config = _config()
    raw = copy.deepcopy(SAMPLE_MANIFEST)
    raw.update(manifest_overrides or {})
    manifest = Manifest.model_validate(raw)
    return _composer(config).compose("env-abc", "pvginkel/DesignAssistant", manifest, "tok")


def _running_fp(composed: ComposedEnv):
    """Fingerprint a composed env from the *running* side (the pod/Service it applied)."""
    return fingerprint(
        composed.pod, composed.service, catalog_secret_name=CATALOG, dev_container_name=DEV_NAME
    )


def _candidate_fp(composed: ComposedEnv):
    return fingerprint_from_composed(composed, catalog_secret_name=CATALOG)


def _deltas(running: ComposedEnv, candidate: ComposedEnv) -> list[RestartDeltaField]:
    return compute_restart_deltas(_running_fp(running), _candidate_fp(candidate))


# --- positive: each restart-needed field class reports a delta -------------------------


def test_profile_image_change_reports_profile() -> None:
    # TS-02-01: a different dev-container image → `profile` delta.
    running = _compose()
    config = _config()
    config.profiles["claude-dev"].main_container["image"] = "registry:5000/other:latest"
    candidate = _composer(config).compose(
        "env-abc", "pvginkel/DesignAssistant", Manifest.model_validate(SAMPLE_MANIFEST), "tok"
    )
    assert _deltas(running, candidate) == [RestartDeltaField.profile]


def test_memory_value_change_reports_memory() -> None:
    # TS-02-02: a different limits.memory value → `memory` delta.
    running = _compose()
    config = _config()
    config.profiles["claude-dev"].main_container["resources"] = {
        "limits": {"memory": "4Gi"},
        "requests": {"memory": "4Gi"},
    }
    candidate = _composer(config).compose(
        "env-abc", "pvginkel/DesignAssistant", Manifest.model_validate(SAMPLE_MANIFEST), "tok"
    )
    assert _deltas(running, candidate) == [RestartDeltaField.memory]


def test_added_service_reports_services() -> None:
    # TS-02-03: a candidate adding/changing a catalog service (+ its expose ports) → `services`.
    running = _compose({"services": ["postgres"]})
    candidate = _compose({"services": [{"use": "minio", "expose": [9000]}, "postgres"]})
    assert _deltas(running, candidate) == [RestartDeltaField.services]


def test_added_app_port_reports_ports() -> None:
    # TS-02-04: a candidate adding an application port → `ports` (control port never counts).
    running = _compose({"ports": [{"name": "web", "port": 5000, "type": "http"}]})
    candidate = _compose(
        {
            "ports": [
                {"name": "web", "port": 5000, "type": "http"},
                {"name": "api", "port": 8080, "type": "http"},
            ]
        }
    )
    assert _deltas(running, candidate) == [RestartDeltaField.ports]


def test_changed_named_secret_reports_secrets() -> None:
    # TS-02-05: a candidate adding/changing a named secret projection → `secrets`.
    running = _compose({"secrets": {"OPENAI_API_KEY": "openai-api-key"}})
    candidate = _compose(
        {"secrets": {"OPENAI_API_KEY": "openai-api-key", "EXTRA": "github-rw"}}
    )
    assert _deltas(running, candidate) == [RestartDeltaField.secrets]


def test_changed_github_level_reports_github() -> None:
    # TS-02-06: github projection appears/disappears → `github`.
    running = _compose({"capabilities": {"github": "rw"}})
    candidate = _compose({"capabilities": {"github": "none"}})
    assert _deltas(running, candidate) == [RestartDeltaField.github]


# --- CT-05 negatives: non-composition edits report NOTHING ------------------------------


def test_non_composition_edits_report_no_delta() -> None:
    # TS-02-07 (CT-05): a manifest differing ONLY in cwd/ref/setup/preamble/extra-repo list
    # yields an EMPTY delta — none of those are fingerprint members.
    running = _compose()
    candidate = _compose(
        {
            "cwd": "different-dir",
            "ref": "other-branch",
            "setup": ["echo hi", "make build"],
            "preamble": {"facts": ["fact one", "fact two"]},
            "repos": [
                {"url": "https://github.com/pvginkel/Lib.git", "path": "Lib", "ref": "main"}
            ],
        }
    )
    assert _deltas(running, candidate) == []


def test_packages_only_diff_reports_no_delta_by_construction() -> None:
    # TS-02-10 (CONSTRUCTION GUARANTEE — NOT a CT-05 assertion): `packages` is a slice-005
    # worker setup field, not a PodComposer input, so the extractor never reads it and it
    # produces no fingerprint delta by construction.
    running = _compose({"packages": []})
    candidate = _compose({"packages": ["jq", "ripgrep"]})
    assert _deltas(running, candidate) == []


# --- D2 value-based compare: canonicalisation-equivalent quantities = NO delta ----------


def test_canonicalisation_equivalent_resources_report_no_delta() -> None:
    # TS-02-08 (the D2 LV-01 trap): running pod authored memory '4Gi' + cpu '1' vs a candidate
    # composed with memory '4096Mi' + cpu '1000m' → NO false memory/profile delta. Expressible
    # because the running spec strings are written verbatim into the running pod here.
    config = _config()
    # candidate composed with the differently-spelled-but-equivalent quantities
    config.profiles["claude-dev"].main_container["resources"] = {
        "limits": {"memory": "4096Mi", "cpu": "1000m"},
        "requests": {"memory": "4096Mi", "cpu": "1000m"},
    }
    candidate = _composer(config).compose(
        "env-abc", "pvginkel/DesignAssistant", Manifest.model_validate(SAMPLE_MANIFEST), "tok"
    )

    # the running pod the cluster actually canonicalised to (author-written verbatim)
    running_pod = copy.deepcopy(candidate.pod)
    running_pod["spec"]["containers"][0]["resources"] = {
        "limits": {"memory": "4Gi", "cpu": "1"},
        "requests": {"memory": "4Gi", "cpu": "1"},
    }
    running_fp = fingerprint(
        running_pod, candidate.service, catalog_secret_name=CATALOG, dev_container_name=DEV_NAME
    )

    assert compute_restart_deltas(running_fp, _candidate_fp(candidate)) == []


def test_cpu_value_change_reports_profile() -> None:
    # A genuine cpu change (value-based) still fires `profile` — guards the parse_cpu wiring.
    config = _config()
    config.profiles["claude-dev"].main_container["resources"] = {
        "limits": {"memory": "8Gi", "cpu": "1"},
        "requests": {"memory": "8Gi", "cpu": "1"},
    }
    running = _composer(config).compose(
        "env-abc", "pvginkel/DesignAssistant", Manifest.model_validate(SAMPLE_MANIFEST), "tok"
    )
    config2 = _config()
    config2.profiles["claude-dev"].main_container["resources"] = {
        "limits": {"memory": "8Gi", "cpu": "2"},
        "requests": {"memory": "8Gi", "cpu": "2"},
    }
    candidate = _composer(config2).compose(
        "env-abc", "pvginkel/DesignAssistant", Manifest.model_validate(SAMPLE_MANIFEST), "tok"
    )
    assert _deltas(running, candidate) == [RestartDeltaField.profile]


# --- ordering normalisation -------------------------------------------------------------


def test_ordering_is_normalised_before_compare() -> None:
    # TS-02-09: the same services/ports/secrets listed in a different order → EMPTY delta.
    running = _compose(
        {
            "services": [{"use": "minio", "expose": [9000]}, "postgres"],
            "ports": [
                {"name": "web", "port": 5000, "type": "http"},
                {"name": "api", "port": 8080, "type": "http"},
            ],
            "secrets": {"OPENAI_API_KEY": "openai-api-key", "EXTRA": "github-rw"},
        }
    )
    candidate = _compose(
        {
            "services": ["postgres", {"use": "minio", "expose": [9000]}],
            "ports": [
                {"name": "api", "port": 8080, "type": "http"},
                {"name": "web", "port": 5000, "type": "http"},
            ],
            "secrets": {"EXTRA": "github-rw", "OPENAI_API_KEY": "openai-api-key"},
        }
    )
    assert _deltas(running, candidate) == []


# --- noise exclusion: control port / control token / GH_TOKEN never in ports/secrets ----


def test_control_port_and_control_token_and_gh_token_excluded() -> None:
    composed = _compose()
    fp = _candidate_fp(composed)
    # control port is filtered out of the ports member
    assert all(name != "control" and port != 44555 for name, port in fp.ports)
    # the per-env control-token secret + GH_TOKEN are filtered out of the secrets member
    env_vars = {env_var for env_var, _ in fp.secrets}
    assert "KUBECODER_CONTROL_TOKEN" not in env_vars
    assert "GH_TOKEN" not in env_vars
    # GH_TOKEN's catalog key lives in its own `github` member instead
    assert fp.github == "github-rw"


def test_full_composition_change_reports_multiple_deltas() -> None:
    # CT-04: a manifest editing several composition members reports each of them, sorted.
    running = _compose(
        {
            "ports": [{"name": "web", "port": 5000, "type": "http"}],
            "capabilities": {"github": "rw"},
        }
    )
    candidate = _compose(
        {
            "ports": [
                {"name": "web", "port": 5000, "type": "http"},
                {"name": "api", "port": 8080, "type": "http"},
            ],
            "capabilities": {"github": "none"},
        }
    )
    assert _deltas(running, candidate) == [RestartDeltaField.github, RestartDeltaField.ports]
