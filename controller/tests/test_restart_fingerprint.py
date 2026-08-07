"""Restart-fingerprint extraction + delta detection (slice 006, D1/D2; CT-04/CT-05).

The running side is a hand-built pod/Service dict (the shapes ``PodComposer`` applies — so a
test can write the running resource strings verbatim, which is what makes the D2
canonicalisation-equivalence trap expressible). The candidate side is a real
``PodComposer.compose`` against a constructed ``Manifest``. The extractor reduces both to the
same twelve-member fingerprint (the original six, plus ``tools`` — slice 023, D6 — ``shared_repos``
— slice 058, D122 — ``env`` — slice 102, D167 — ``home_overlays`` / ``kube_access`` — slice 064 —
and ``image_builder`` — slice 140) and ``compute_restart_reason`` names the differing members in
prose. Every assertion here therefore reads the reason string: the members are controller-internal,
so the phrase is the only thing an operator (and a test) sees them through. The count is
load-bearing, not incidental: a controller-internal pod annotation the composer adds (the slice-083
deployment stamp) is inert only because the fingerprint reads exactly these twelve and nothing else,
so ``test_fingerprint_has_exactly_twelve_members`` pins it.
"""

from __future__ import annotations

import copy
import re
from dataclasses import fields
from types import SimpleNamespace
from typing import Any

from kubecoder_contracts import Manifest, is_platform_env_name
from kubecoder_controller.config import ControllerConfig
from kubecoder_controller.constants import DEPLOYMENT_ID_ANNOTATION
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.podcomposer import ComposedEnv, PodComposer
from kubecoder_controller.restart_fingerprint import (
    _FIXED_INITS,
    RESTART_REASON_PHRASES,
    RestartFingerprint,
    _env,
    _home_overlays,
    _kube_access,
    _tool_content,
    compute_restart_reason,
    fingerprint,
    fingerprint_from_composed,
    longest_restart_reason,
)

from .conftest import (
    SAMPLE_CATALOG_KEYS,
    SAMPLE_CONFIG,
    SAMPLE_DEPLOYMENT_ID,
    SAMPLE_MANIFEST,
    FakeCoreV1,
    fake_secret_catalog,
)

CATALOG = "kubecoder-secret-catalog"
DEV_NAME = "dev"
# What ``_composer``'s fake catalog resolves to. compose() takes the resolved set from its caller
# (the create/sync seams resolve once per attempt), so every compose here is handed the same one.
_CATALOG_NAMES = frozenset(SAMPLE_CATALOG_KEYS)


def _config() -> ControllerConfig:
    return ControllerConfig.model_validate(SAMPLE_CONFIG)


def _composer(config: ControllerConfig) -> PodComposer:
    return PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)


def _compose(
    manifest_overrides: dict[str, Any] | None = None, *, name: str | None = None
) -> ComposedEnv:
    config = _config()
    raw = copy.deepcopy(SAMPLE_MANIFEST)
    raw.update(manifest_overrides or {})
    manifest = Manifest.model_validate(raw)
    return _composer(config).compose(
        "env-abc",
        "pvginkel/DesignAssistant",
        manifest,
        "tok",
        "env-abc.self-tok",
        name,
        catalog_names=_CATALOG_NAMES,
    )


def _running_fp(composed: ComposedEnv):
    """Fingerprint a composed env from the *running* side (the pod/Service it applied)."""
    return fingerprint(
        composed.pod, composed.service, catalog_secret_name=CATALOG, dev_container_name=DEV_NAME
    )


def _candidate_fp(composed: ComposedEnv):
    return fingerprint_from_composed(composed, catalog_secret_name=CATALOG)


def _reason(running: ComposedEnv, candidate: ComposedEnv) -> str | None:
    return compute_restart_reason(_running_fp(running), _candidate_fp(candidate))


# --- positive: each restart-needed field class reports a delta -------------------------


def test_profile_image_change_reports_profile() -> None:
    # TS-02-01: a different dev-container image → `profile` delta.
    running = _compose()
    config = _config()
    config.profiles["claude-dev"].main_container["image"] = "registry:5000/other:latest"
    candidate = _composer(config).compose(
        "env-abc",
        "pvginkel/DesignAssistant",
        Manifest.model_validate(SAMPLE_MANIFEST),
        "tok",
        "env-abc.self-tok",
        None,
        catalog_names=_CATALOG_NAMES,
    )
    assert _reason(running, candidate) == "the profile changed"


def test_memory_value_change_reports_memory() -> None:
    # TS-02-02: a different limits.memory value → `memory` delta.
    running = _compose()
    config = _config()
    config.profiles["claude-dev"].main_container["resources"] = {
        "limits": {"memory": "4Gi"},
        "requests": {"memory": "4Gi"},
    }
    candidate = _composer(config).compose(
        "env-abc",
        "pvginkel/DesignAssistant",
        Manifest.model_validate(SAMPLE_MANIFEST),
        "tok",
        "env-abc.self-tok",
        None,
        catalog_names=_CATALOG_NAMES,
    )
    assert _reason(running, candidate) == "the memory limit changed"


def test_added_service_reports_services() -> None:
    # TS-02-03: a candidate adding/changing a catalog service (+ its expose ports) → `services`.
    running = _compose({"services": ["postgres"]})
    candidate = _compose({"services": [{"use": "minio", "expose": [9000]}, "postgres"]})
    assert _reason(running, candidate) == "the service sidecars changed"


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
    assert _reason(running, candidate) == "the exposed ports changed"


def test_changed_named_secret_reports_secrets() -> None:
    # TS-02-05: a candidate adding/changing a named secret projection → `secrets`.
    running = _compose({"secrets": {"OPENAI_API_KEY": "openai-api-key"}})
    candidate = _compose(
        {"secrets": {"OPENAI_API_KEY": "openai-api-key", "EXTRA": "github-rw"}}
    )
    assert _reason(running, candidate) == "the secret mappings changed"


def test_changed_github_level_reports_github() -> None:
    # TS-02-06: github projection appears/disappears → `github`.
    running = _compose({"capabilities": {"github": "rw"}})
    candidate = _compose({"capabilities": {"github": "none"}})
    assert _reason(running, candidate) == "the GitHub access changed"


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
            "preamble": {"instructions": "some env-level guidance"},
            "repos": [
                {"url": "https://github.com/pvginkel/Lib.git", "path": "Lib", "ref": "main"}
            ],
        }
    )
    assert _reason(running, candidate) is None


def test_instructions_text_change_reports_no_delta() -> None:
    # Slice 077 (GC-1 / D147): the instruction projection rides env.json, not the pod, so
    # changing a service/toolchain/inline-tool/preamble `instructions` TEXT (without adding or
    # removing a whole service/tool) is a non-composition edit → an empty restart delta. Compose a
    # running/candidate pair identical except for every instructions blurb.
    def _compose_instructions(text: str) -> ComposedEnv:
        config_dict = copy.deepcopy(SAMPLE_CONFIG)
        config_dict["services"]["postgres"]["instructions"] = text
        config_dict["toolchains"]["esp-idf"]["instructions"] = text
        config = ControllerConfig.model_validate(config_dict)
        manifest = Manifest.model_validate(
            {
                **SAMPLE_MANIFEST,
                "preamble": {"instructions": text},
                "tools": [
                    {
                        "name": "inline-tool",
                        "image": "registry:5000/tool:latest",
                        "resources": {"limits": {"memory": "1Gi"}},
                        "instructions": text,
                    },
                    {"use": "esp-idf"},
                ],
            }
        )
        return _composer(config).compose(
            "env-abc",
            "pvginkel/DesignAssistant",
            manifest,
            "tok",
            "env-abc.self-tok",
            None,
            catalog_names=_CATALOG_NAMES,
        )

    running = _compose_instructions("original guidance")
    candidate = _compose_instructions("rewritten guidance")
    assert _reason(running, candidate) is None


def test_run_kubecoder_mount_reports_no_delta() -> None:
    # Slice 052: the unconditional /run/kubecoder emptyDir volume + dev-container mount are not
    # fingerprint members. Slice 064 narrowed the blanket this once stated ("volumes/volumeMounts
    # never participate") to two named slices of the DEV container's mount set — the direct children
    # of the home root and the three kubeconfig projection volumes (see
    # test_only_the_two_named_mount_classes_participate) — so the neutrality this actually protects
    # is the composer's other mounts, of which /run/kubecoder is one. Prove it by synthesizing the
    # with/without-mount pair: take a composed pod, derive a copy with the run-kubecoder mount +
    # volume stripped, and confirm the two fingerprints are equal (an empty restart delta).
    composed = _compose()
    assert any(v["name"] == "run-kubecoder" for v in composed.pod["spec"]["volumes"])
    dev = composed.pod["spec"]["containers"][0]
    assert any(m["name"] == "run-kubecoder" for m in dev["volumeMounts"])

    without = copy.deepcopy(composed)
    without.pod["spec"]["volumes"] = [
        v for v in without.pod["spec"]["volumes"] if v["name"] != "run-kubecoder"
    ]
    without_dev = without.pod["spec"]["containers"][0]
    without_dev["volumeMounts"] = [
        m for m in without_dev["volumeMounts"] if m["name"] != "run-kubecoder"
    ]

    assert _running_fp(composed) == _running_fp(without)
    assert _reason(composed, without) is None


def test_self_action_token_diff_reports_no_delta() -> None:
    # M-2 (slice 039): the sync candidate compose threads a FRESH throwaway self-action token (a
    # different body than the running pod's), so the running pod and the candidate carry DIFFERENT
    # `selfActionToken` values. This must produce NO restart-delta: the new KUBECODER_ENV_TOKEN
    # secretKeyRef targets the per-env `{env_id}-control` Secret, which restart_fingerprint._secrets
    # filters out (it only hashes CATALOG-Secret refs) — exactly like the control token. The plain
    # KUBECODER_CONTROLLER_URL var is not fingerprinted at all. Asymmetric on purpose (mirroring the
    # real bring-up-vs-sync divergence), so moving the ref onto the catalog Secret would fail this.
    config = _config()
    manifest = Manifest.model_validate(copy.deepcopy(SAMPLE_MANIFEST))
    running = _composer(config).compose(
        "env-abc",
        "pvginkel/DesignAssistant",
        manifest,
        "tok",
        "env-abc.running-body",
        None,
        catalog_names=_CATALOG_NAMES,
    )
    candidate = _composer(config).compose(
        "env-abc",
        "pvginkel/DesignAssistant",
        manifest,
        "tok",
        "env-abc.candidate-body",
        None,
        catalog_names=_CATALOG_NAMES,
    )
    # sanity: the two composes really do carry different self-action tokens (asymmetric input)
    assert (
        running.secret["stringData"]["selfActionToken"]
        != candidate.secret["stringData"]["selfActionToken"]
    )
    assert _reason(running, candidate) is None


def test_environment_name_diff_reports_no_delta() -> None:
    # TS-04-01 (slice 052, CT-09): a running pod composed with one display name vs a candidate
    # composed with a DIFFERENT name → NO restart delta. KUBECODER_ENVIRONMENT_NAME is a plain
    # value var read by no fingerprint member (restart_fingerprint._secrets hashes only
    # secretKeyRef vars), so a rename never recreates the pod — true even if the candidate carried
    # no name at all.
    config = _config()
    manifest = Manifest.model_validate(copy.deepcopy(SAMPLE_MANIFEST))
    running = _composer(config).compose(
        "env-abc",
        "pvginkel/DesignAssistant",
        manifest,
        "tok",
        "env-abc.self-tok",
        "old-name",
        catalog_names=_CATALOG_NAMES,
    )
    candidate = _composer(config).compose(
        "env-abc",
        "pvginkel/DesignAssistant",
        manifest,
        "tok",
        "env-abc.self-tok",
        "new-name",
        catalog_names=_CATALOG_NAMES,
    )
    # sanity: the two composes really do carry different KUBECODER_ENVIRONMENT_NAME values
    running_env = {e["name"]: e for e in running.pod["spec"]["containers"][0]["env"]}
    candidate_env = {e["name"]: e for e in candidate.pod["spec"]["containers"][0]["env"]}
    assert running_env["KUBECODER_ENVIRONMENT_NAME"]["value"] == "old-name"
    assert candidate_env["KUBECODER_ENVIRONMENT_NAME"]["value"] == "new-name"
    assert _reason(running, candidate) is None


def test_packages_only_diff_reports_no_delta_by_construction() -> None:
    # TS-02-10 (CONSTRUCTION GUARANTEE — NOT a CT-05 assertion): `packages` is a slice-005
    # worker setup field, not a PodComposer input, so the extractor never reads it and it
    # produces no fingerprint delta by construction.
    running = _compose({"packages": []})
    candidate = _compose({"packages": ["jq", "ripgrep"]})
    assert _reason(running, candidate) is None


def test_offload_only_diff_reports_no_delta() -> None:
    # TS-07-01 (CT-05, slice 026): two candidates differing ONLY in a port's sslOffload flag →
    # an EMPTY delta. Offload composes a separate front Service, never a fingerprint member; the
    # main Service port + container port for the offloaded port are byte-for-byte identical.
    running = _compose({"ports": [{"name": "web", "port": 5000, "type": "http"}]})
    candidate = _compose(
        {"ports": [{"name": "web", "port": 5000, "type": "http", "sslOffload": True}]}
    )
    assert _reason(running, candidate) is None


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
        "env-abc",
        "pvginkel/DesignAssistant",
        Manifest.model_validate(SAMPLE_MANIFEST),
        "tok",
        "env-abc.self-tok",
        None,
        catalog_names=_CATALOG_NAMES,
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

    assert compute_restart_reason(running_fp, _candidate_fp(candidate)) is None


def test_cpu_value_change_reports_profile() -> None:
    # A genuine cpu change (value-based) still fires `profile` — guards the parse_cpu wiring.
    config = _config()
    config.profiles["claude-dev"].main_container["resources"] = {
        "limits": {"memory": "8Gi", "cpu": "1"},
        "requests": {"memory": "8Gi", "cpu": "1"},
    }
    running = _composer(config).compose(
        "env-abc",
        "pvginkel/DesignAssistant",
        Manifest.model_validate(SAMPLE_MANIFEST),
        "tok",
        "env-abc.self-tok",
        None,
        catalog_names=_CATALOG_NAMES,
    )
    config2 = _config()
    config2.profiles["claude-dev"].main_container["resources"] = {
        "limits": {"memory": "8Gi", "cpu": "2"},
        "requests": {"memory": "8Gi", "cpu": "2"},
    }
    candidate = _composer(config2).compose(
        "env-abc",
        "pvginkel/DesignAssistant",
        Manifest.model_validate(SAMPLE_MANIFEST),
        "tok",
        "env-abc.self-tok",
        None,
        catalog_names=_CATALOG_NAMES,
    )
    assert _reason(running, candidate) == "the profile changed"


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
    assert _reason(running, candidate) is None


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
    assert _reason(running, candidate) == "the exposed ports and the GitHub access changed"


# --- tool-aware fingerprint (slice 023, D6; CT-10/11) ----------------------------------

from kubecoder_controller.podcomposer import TOOL_SIDECARS_ANNOTATION  # noqa: E402


def _tool(**overrides: Any) -> dict[str, Any]:
    """A manifest tool entry with sensible defaults (mirrors the ManifestTool model)."""
    base = {
        "name": "buildtool",
        "image": "registry:5000/buildtool:latest",
        "resources": {"limits": {"memory": "1Gi"}},
    }
    base.update(overrides)
    return base


def test_unchanged_tool_yields_no_delta() -> None:
    # TS-06-01: a running pod and candidate with the SAME tool content → no delta.
    running = _compose({"tools": [_tool()]})
    candidate = _compose({"tools": [_tool()]})
    assert _reason(running, candidate) is None


def test_tool_image_change_reports_tools_only() -> None:
    # TS-06-02: differ only in a tool's image → `tools` (and only `tools`).
    running = _compose({"tools": [_tool()]})
    candidate = _compose({"tools": [_tool(image="registry:5000/buildtool:v2")]})
    assert _reason(running, candidate) == "the tool sidecars changed"


def test_tool_workingdir_and_env_changes_report_tools() -> None:
    # TS-06-02: each of workingDir / env changes → `tools` (and only it). command/args/tty left the
    # tool schema with the keep-alive (slice 125), so what an author can still change here is the
    # image, the working dir, the env and the resources.
    running = _compose({"tools": [_tool()]})
    for override in (
        {"workingDir": "/work/build"},
        {"env": [{"name": "LOG", "value": "debug"}]},
    ):
        candidate = _compose({"tools": [_tool(**override)]})
        assert _reason(running, candidate) == "the tool sidecars changed", override


def test_composed_daemon_command_is_not_a_fingerprint_member() -> None:
    # Slice 125: the exec-daemon argv the composer authors is NOT a `tools` member — a pre-125 pod
    # whose tool sidecar still carries the retired keep-alive compares EQUAL to its candidate. That
    # is deliberate: D156's upgrade roll restarts every running env on deploy, so the fingerprint
    # does not need to notice, and adding a member to compensate would make the roll's own restart
    # look like a manifest change.
    running = _compose({"tools": [_tool()]})
    tool_init = next(
        c for c in running.pod["spec"]["initContainers"] if c["name"] == "buildtool"
    )
    assert tool_init["command"][0].endswith("/cexecd")  # the composed daemon
    tool_init["command"] = ["cat"]  # the pre-125 keep-alive
    tool_init["tty"] = True
    candidate = _compose({"tools": [_tool()]})
    assert _reason(running, candidate) is None


def test_tool_resources_change_reports_tools() -> None:
    # TS-06-02: a genuine tool resources change → `tools`.
    running = _compose({"tools": [_tool(resources={"limits": {"memory": "1Gi"}})]})
    candidate = _compose({"tools": [_tool(resources={"limits": {"memory": "2Gi"}})]})
    assert _reason(running, candidate) == "the tool sidecars changed"


def test_tool_resources_canonicalisation_equivalent_yields_no_delta() -> None:
    # TS-06-02: resources differing only by a canonicalization-equivalent quantity
    # (4Gi vs 4096Mi, 1 vs 1000m) → NO delta.
    running = _compose(
        {"tools": [_tool(resources={"limits": {"memory": "4Gi", "cpu": "1"}})]}
    )
    candidate = _compose(
        {"tools": [_tool(resources={"limits": {"memory": "4096Mi", "cpu": "1000m"}})]}
    )
    assert _reason(running, candidate) is None


def _mirror_limits_into_requests(pod: dict[str, Any]) -> None:
    """Mutate ``pod`` in place into the shape every env RUNNING before slice 095 carries: each
    container's ``requests`` mirrors its ``limits``. That is what Kubernetes' defaulting pass did to
    the limits-only pods the composer used to emit (it mirrors limits → requests before admission
    runs, which is why the D124 LimitRange never fired — #209)."""
    for container in pod["spec"]["initContainers"] + pod["spec"]["containers"]:
        limits = (container.get("resources") or {}).get("limits")
        if limits:
            container["resources"]["requests"] = dict(limits)


def test_tool_requests_ignored_entirely_yields_no_delta() -> None:
    # MAJOR-1 / CT-03 / CT-10 (#88): a tool declares ONLY limits (the model permits omitting
    # requests), and composition itself now books its memory request at 0 (D124) — so this reads the
    # REALLY-composed shape, not a hand-synthesized one. Requests do not participate in the
    # tool-resources fingerprint at all (limits-only compare), so an UNCHANGED tool yields NO
    # `tools` delta — otherwise every safe/partial sync reports a perpetual needs-restart. A
    # genuinely different LIMIT must still report a delta.
    candidate = _compose(
        {"tools": [_tool(resources={"limits": {"memory": "512Mi", "cpu": "500m"}})]}
    )
    tool_init = next(
        i for i in candidate.pod["spec"]["initContainers"] if i["name"] == "buildtool"
    )
    assert tool_init["resources"]["requests"] == {"memory": "0"}  # composed, not synthesized
    running_fp = fingerprint(
        candidate.pod, candidate.service, catalog_secret_name=CATALOG, dev_container_name=DEV_NAME
    )
    assert compute_restart_reason(running_fp, _candidate_fp(candidate)) is None

    # ...but a genuinely different LIMIT still reports a `tools` delta (limits are what is compared)
    bigger = _compose(
        {"tools": [_tool(resources={"limits": {"memory": "1Gi", "cpu": "500m"}})]}
    )
    assert compute_restart_reason(running_fp, _candidate_fp(bigger)) == "the tool sidecars changed"


def test_prezeroing_running_pod_yields_no_delta_against_zeroed_candidate() -> None:
    # UPGRADE SAFETY (slice 095): every env running at deploy time carries ``requests == limits`` on
    # EVERY container (Kubernetes mirrored each limit into a request), while the candidate the
    # controller now composes carries ``requests.memory: "0"``. That difference must restart
    # nothing: ``requests.memory`` participates in no fingerprint member — the dev container's
    # resources member skips ``memory`` in both sections, and the tool member compares limits only —
    # so the whole fleet must report NO delta at the first sync after the deploy.
    candidate = _compose(
        {"tools": [_tool(resources={"limits": {"memory": "512Mi", "cpu": "500m"}})]}
    )
    running_pod = copy.deepcopy(candidate.pod)
    _mirror_limits_into_requests(running_pod)
    dev = running_pod["spec"]["containers"][0]
    assert dev["resources"]["requests"] == {"memory": "8Gi"}  # sanity: the pre-095 running shape
    running_fp = fingerprint(
        running_pod, candidate.service, catalog_secret_name=CATALOG, dev_container_name=DEV_NAME
    )
    assert compute_restart_reason(running_fp, _candidate_fp(candidate)) is None


def test_tool_explicit_different_requests_yields_no_delta() -> None:
    # MAJOR-1 flipped (#88): requests no longer participate in the tool-resources fingerprint, so
    # an operator-set requests value that DIFFERS from limits is NOT a content change — same limits
    # → NO `tools` delta. (Kept as a positive regression guard for the limits-only contract.)
    running = _compose(
        {"tools": [_tool(resources={"limits": {"memory": "512Mi"}})]}
    )
    candidate = _compose(
        {
            "tools": [
                _tool(
                    resources={"limits": {"memory": "512Mi"}, "requests": {"memory": "256Mi"}}
                )
            ]
        }
    )
    assert _reason(running, candidate) is None


def test_added_tool_reports_tools_not_services() -> None:
    # TS-06-03: a candidate adding a tool relative to the running pod → `tools`, NOT `services`.
    running = _compose({"tools": []})
    candidate = _compose({"tools": [_tool()]})
    reason = _reason(running, candidate)
    assert "the tool sidecars" in reason
    assert "the service sidecars" not in reason


def test_removed_tool_reports_tools_not_services() -> None:
    # TS-06-03: a candidate removing a tool → `tools`, NOT `services`.
    running = _compose({"tools": [_tool()]})
    candidate = _compose({"tools": []})
    reason = _reason(running, candidate)
    assert "the tool sidecars" in reason
    assert "the service sidecars" not in reason


def test_catalog_service_expose_change_reports_services_not_tools() -> None:
    # TS-06-04: differ only in a catalog-service expose port → `services`, NOT `tools`. With a
    # tool present on both sides, the tool is correctly excluded from the services classification.
    running = _compose(
        {"services": [{"use": "minio", "expose": [9000]}], "tools": [_tool()]}
    )
    candidate = _compose(
        {"services": [{"use": "minio", "expose": [9000, 9001]}], "tools": [_tool()]}
    )
    reason = _reason(running, candidate)
    assert "the service sidecars" in reason
    assert "the tool sidecars" not in reason


def test_tool_annotation_order_independent() -> None:
    # TS-06-05: the same tools listed in a different manifest order, all content identical → no
    # delta (the annotation tool set is normalized order-independently).
    tool_a = _tool(name="alpha")
    tool_b = _tool(name="beta")
    running = _compose({"tools": [tool_a, tool_b]})
    candidate = _compose({"tools": [tool_b, tool_a]})
    assert _reason(running, candidate) is None


def test_expose_delta_clears_after_create_service_reconcile() -> None:
    # TS-05-03 / CT-09 (#68): a pre-existing env Service whose ports LACK a newly-added expose
    # port reports a `services` delta; after create_service reconciles it in place against the
    # composed candidate, the reconciled Service carries the new port AND the delta computed from
    # the RECONCILED Service is empty — the perpetual #68 delta clears (round-trip, not inferred).
    candidate = _compose({"services": [{"use": "minio", "expose": [9000, 9001]}]})
    candidate_fp = _candidate_fp(candidate)

    # The cluster's pre-reconcile Service: same identity, but missing the new minio-9001 port.
    running_service = copy.deepcopy(candidate.service)
    running_service["spec"]["clusterIP"] = "10.96.0.7"
    running_service["spec"]["clusterIPs"] = ["10.96.0.7"]
    running_service["status"] = {"loadBalancer": {"ingress": [{"ip": "10.2.1.42"}]}}
    running_service["spec"]["ports"] = [
        p for p in running_service["spec"]["ports"] if p["name"] != "minio-9001"
    ]
    assert any(p["name"] == "minio-9000" for p in running_service["spec"]["ports"])
    assert not any(p["name"] == "minio-9001" for p in running_service["spec"]["ports"])

    # Before reconcile: the stale Service drives a `services` delta against the candidate.
    before_fp = fingerprint(
        candidate.pod, running_service, catalog_secret_name=CATALOG, dev_container_name=DEV_NAME
    )
    assert compute_restart_reason(before_fp, candidate_fp) == "the service sidecars changed"

    # Reconcile in place via create_service (the running Service already exists).
    core = FakeCoreV1()
    core.services_named[candidate.service["metadata"]["name"]] = running_service
    K8sClient("ns", core, None).create_service(candidate.service)
    reconciled = core.services_named[candidate.service["metadata"]["name"]]

    # The reconciled Service carries the new expose port and preserves identity (no recreate).
    assert any(p["name"] == "minio-9001" for p in reconciled["spec"]["ports"])
    assert reconciled["spec"]["clusterIP"] == "10.96.0.7"
    assert ("service", candidate.service["metadata"]["name"]) not in core.deleted

    # After reconcile: the delta from the RECONCILED Service is empty (the #68 delta clears).
    after_fp = fingerprint(
        candidate.pod, reconciled, catalog_secret_name=CATALOG, dev_container_name=DEV_NAME
    )
    assert compute_restart_reason(after_fp, candidate_fp) is None


def test_composed_pod_stamps_tool_annotation() -> None:
    # TS-06-06: a composed pod carries the kubecoder.local/tool-sidecars annotation listing
    # exactly the tool names; a no-tools manifest omits it; tools contribute no Service ports.
    with_tools = _compose({"tools": [_tool(name="alpha"), _tool(name="beta")]})
    annotations = with_tools.pod["metadata"]["annotations"]
    assert set(annotations[TOOL_SIDECARS_ANNOTATION].split(",")) == {"alpha", "beta"}

    no_tools = _compose({"tools": []})
    assert TOOL_SIDECARS_ANNOTATION not in (no_tools.pod["metadata"].get("annotations") or {})

    # Service ports are unchanged by tools (SAMPLE_MANIFEST exposes minio:9000 + web:5000).
    tool_svc_ports = {p["name"] for p in with_tools.service["spec"]["ports"]}
    notool_svc_ports = {p["name"] for p in no_tools.service["spec"]["ports"]}
    assert tool_svc_ports == notool_svc_ports


# --- A1: parity-HOME neutrality in _tool_content (slice 055, D117; RE-01 / TS-10) ------


def test_parity_home_only_diff_yields_no_tools_delta() -> None:
    # TS-10-01: a candidate whose ONLY tool-env difference is the parity HOME value → NO `tools`
    # delta (the controller-injected HOME is excluded from the tool-env tuple). The composer always
    # injects the same authoritative HOME, so an isolated HOME-only difference is synthesized here.
    running = _compose({"tools": [_tool()]})
    candidate = copy.deepcopy(running)
    changed = False
    for init in candidate.pod["spec"]["initContainers"]:
        if init.get("name") != "buildtool":
            continue
        for e in init["env"]:
            if e["name"] == "HOME":
                e["value"] = "/home/someone-else"
                changed = True
    assert changed  # sanity: the tool sidecar really carried a parity HOME to mutate
    assert _reason(running, candidate) is None


def test_author_tool_env_diff_still_reports_tools() -> None:
    # TS-10-02: a candidate whose tool differs by an AUTHOR env var (LOG=debug) — both carrying the
    # parity HOME — still reports a `tools` delta (the exclusion is HOME-specific).
    running = _compose({"tools": [_tool()]})
    candidate = _compose({"tools": [_tool(env=[{"name": "LOG", "value": "debug"}])]})
    # sanity: both sides carry the injected parity HOME
    for composed in (running, candidate):
        tool = next(
            i for i in composed.pod["spec"]["initContainers"] if i["name"] == "buildtool"
        )
        assert any(e["name"] == "HOME" for e in tool["env"])
    assert _reason(running, candidate) == "the tool sidecars changed"


def test_tool_parity_volume_mounts_are_not_fingerprint_members() -> None:
    # TS-10-03: the parity volumeMounts a tool sidecar gains (shared /tmp, /run/user, .local, the
    # home overlays, the kubeconfig subPath) are not fingerprint members — stripping them from a
    # copy yields the identical fingerprint (an empty restart delta).
    composed = _compose({"tools": [_tool()]})
    tool = next(i for i in composed.pod["spec"]["initContainers"] if i["name"] == "buildtool")
    assert any(m["name"] == "shared-tmp" for m in tool["volumeMounts"])  # sanity: parity present

    without = copy.deepcopy(composed)
    for init in without.pod["spec"]["initContainers"]:
        if init["name"] == "buildtool":
            init["volumeMounts"] = [m for m in init["volumeMounts"] if m["name"] == "work"]
    assert _running_fp(composed) == _running_fp(without)
    assert _reason(composed, without) is None


# --- slice 088: the tool-sidecar platform env block is FINGERPRINTED (CT-09) ------------


def test_pre_block_pod_reports_tools_delta_the_migration_path() -> None:
    # CT-09a — THE MIGRATION STORY. A pod composed before slice 088 carries a tool-sidecar env
    # with no KUBECODER_* entry at all; against a candidate carrying the platform block that is a
    # `tools` delta → safe_sync reports restart_required → the restart is what installs the block.
    # The block being fingerprinted IS the migration mechanism — it must NOT gain a fingerprint
    # exclusion (only the parity HOME is excluded), or nothing would ever ask for that restart.
    candidate = _compose({"tools": [_tool()]})
    running = copy.deepcopy(candidate)
    stripped = False
    for init in running.pod["spec"]["initContainers"]:
        if init["name"] != "buildtool":
            continue
        before = len(init["env"])
        init["env"] = [e for e in init["env"] if not e["name"].startswith("KUBECODER_")]
        stripped = len(init["env"]) < before
    assert stripped  # sanity: the tool sidecar really carried the block to strip
    assert _reason(running, candidate) == "the tool sidecars changed"


def test_rename_reports_no_delta_for_env_with_tool() -> None:
    # CT-09b — the no-restart-on-rename invariant survives for an env declaring a tool sidecar,
    # BECAUSE KUBECODER_ENVIRONMENT_NAME is not a block member: the display name reaches only the
    # dev container, whose KUBECODER_* env the `env` member filters out as platform-owned.
    running = _compose({"tools": [_tool()]})
    renamed = _compose({"tools": [_tool()]}, name="My Env")
    assert _reason(running, renamed) is None


# --- _FIXED_INITS shrink + the worker-ImageVolume migration (slice 057, D121) -----------


def test_fixed_inits_is_home_seed_only() -> None:
    # TS-05-01 (CT-06): the worker is now a read-only ImageVolume, not a staging init container
    # (D121), so the only fixed infra init the composer always appends is home-seed.
    assert _FIXED_INITS == {"home-seed"}


def test_service_classification_excludes_only_home_seed() -> None:
    # TS-05-02 (RE-01): for a FRESH compose (no worker-staging init), the services fingerprint
    # member lists the catalog service sidecars and never a home-seed (or worker-app) entry — the
    # fixed-init exclusion still holds with the shrunk set, neutral for any pod the new composer
    # builds.
    composed = _compose({"services": ["postgres"]})
    fp = _candidate_fp(composed)
    service_names = {name for name, _ports in fp.services}
    assert "postgres" in service_names
    assert "home-seed" not in service_names
    assert "worker-app" not in service_names


def test_legacy_worker_app_pod_triggers_one_time_services_delta() -> None:
    # TS-05-03 (RE-01, M-1): a pre-slice env's LIVE pod still carries a worker-app staging init.
    # sync() fingerprints that live pod (get_pod), not a fresh compose. With worker-app no longer in
    # _FIXED_INITS it is no longer excluded by _services, so it leaks into the running services
    # member as ("worker-app", ()). Against the fresh candidate (no such init), compute_restart_
    # deltas reports a one-time services delta — the intended migration onto the ImageVolume model.
    candidate = _compose()
    candidate_fp = _candidate_fp(candidate)

    # The running side: a freshly composed pod mutated to mimic a pre-slice pod by injecting a
    # worker-app staging init container into spec.initContainers (what the live cluster returns).
    running_pod = copy.deepcopy(candidate.pod)
    running_pod["spec"]["initContainers"].append(
        {
            "name": "worker-app",
            "image": "registry:5000/kubecoder-worker:latest",
            "securityContext": {"runAsUser": 0},
            "command": ["sh", "-c", "cp -a /opt/kubecoder-worker/worker /dst/worker"],
            "volumeMounts": [{"name": "worker-app", "mountPath": "/dst"}],
        }
    )

    running_fp = fingerprint(
        running_pod, candidate.service, catalog_secret_name=CATALOG, dev_container_name=DEV_NAME
    )
    # the injected worker-app init now leaks into the running services member (no longer excluded)
    assert ("worker-app", ()) in running_fp.services
    assert ("worker-app", ()) not in candidate_fp.services
    # → a one-time services restart delta vs the fresh candidate
    assert compute_restart_reason(running_fp, candidate_fp) == "the service sidecars changed"


# --- slice 058: the shared_repos member (TS-06, CT-09/RE-01, M2) ------------------------

_SHARED = {"url": "https://github.com/netide/Thing.git", "path": "libs/thing", "shared": True}
_TOOL_FP = {
    "name": "esp-idf",
    "image": "registry:5000/esp-idf:latest",
    "resources": {"limits": {"memory": "1Gi"}},
}


def test_adding_shared_repo_reports_shared_repos() -> None:
    # TS-06-01: running (no shared) vs candidate that ADDS a shared repo → [shared_repos].
    running = _compose()
    candidate = _compose({"repos": [_SHARED]})
    assert _reason(running, candidate) == "the shared repositories changed"


def test_removing_or_toggling_shared_repo_reports_shared_repos() -> None:
    # TS-06-02: running WITH a shared repo vs candidate that REMOVES it, or TOGGLES it to
    # non-shared → a shared_repos delta both ways.
    running = _compose({"repos": [_SHARED]})
    removed = _compose()
    toggled = _compose({"repos": [{**_SHARED, "shared": False}]})
    assert _reason(running, removed) == "the shared repositories changed"
    assert _reason(running, toggled) == "the shared repositories changed"


def test_identical_shared_set_reports_no_shared_repos() -> None:
    # TS-06-03: an unchanged shared set on both sides → no shared_repos delta.
    running = _compose({"repos": [_SHARED]})
    candidate = _compose({"repos": [_SHARED]})
    assert _reason(running, candidate) is None


def test_ordinary_extra_change_reports_no_shared_repos() -> None:
    # TS-06-04 (RE-01): adding/removing an ORDINARY extra never touches the annotation → no delta.
    running = _compose()
    candidate = _compose(
        {"repos": [{"url": "https://github.com/pvginkel/Lib.git", "path": "Lib"}]}
    )
    assert _reason(running, candidate) is None


def test_no_annotation_both_sides_reports_no_shared_repos() -> None:
    # TS-06-05: a pod with no shared-repos annotation vs a candidate with no shared repos →
    # empty==empty, no spurious first-sync restart.
    running = _compose()
    candidate = _compose()
    assert _running_fp(running).shared_repos == frozenset()
    assert _reason(running, candidate) is None


def test_shared_toggle_keeps_tools_classified_and_only_shared_differs() -> None:
    # TS-06-06 (M2): a pod with BOTH a tool sidecar and a shared repo, vs a candidate that only
    # toggles the shared repo → the tools member is intact on both sides (the tool is NOT
    # misclassified into services) and the ONLY delta is shared_repos.
    running = _compose({"tools": [_TOOL_FP], "repos": [_SHARED]})
    candidate = _compose({"tools": [_TOOL_FP], "repos": [{**_SHARED, "shared": False}]})
    running_fp = _running_fp(running)
    candidate_fp = _candidate_fp(candidate)
    # tools intact on both sides (not lost to the services classification)
    assert len(running_fp.tools) == 1 and running_fp.tools == candidate_fp.tools
    assert running_fp.services == candidate_fp.services  # the tool never leaked into services
    assert compute_restart_reason(running_fp, candidate_fp) == "the shared repositories changed"


# --- slice 083: the deployment stamp is INERT for the fingerprint (D156) ----------------


def test_stale_deployment_stamp_yields_no_restart_delta() -> None:
    # TS-09-04 (CT-06): after a deploy EVERY running env's pod carries the PREVIOUS deployment id
    # while the composer stamps the CURRENT one. Identical in every other respect, the two sides
    # must yield NO delta — the stamp is not a fingerprint member. Were it one, every safe-sync
    # between the deploy and the boot roll would 409 restart-required and every full-sync would
    # restart twice.
    running = _compose()
    running.pod["metadata"]["annotations"][DEPLOYMENT_ID_ANNOTATION] = "2026-07-01 00:00:00Z"
    candidate = _compose()
    assert (
        candidate.pod["metadata"]["annotations"][DEPLOYMENT_ID_ANNOTATION] == SAMPLE_DEPLOYMENT_ID
    )
    assert _reason(running, candidate) is None

    # A pre-slice pod (no stamp at all) against a stamped candidate is equally inert.
    del running.pod["metadata"]["annotations"][DEPLOYMENT_ID_ANNOTATION]
    assert _reason(running, candidate) is None


def test_image_pull_policy_change_yields_no_delta() -> None:
    # Slice 100 / R3 (D145 as amended): declaring ``imagePullPolicy: Always`` across the catalog
    # must restart NOTHING — it takes effect on the next pod recreate, and that is the intended
    # behaviour, not a gap. The policy participates in no fingerprint member: the profile member is
    # (image, resources), ``_tool_content`` reduces a tool sidecar to
    # image/command/args/tty/workingDir/env/resources, and a catalog service reduces to
    # (name, ports). So a fleet running pre-slice pods reports no delta against the post-slice
    # candidate — otherwise the deploy would recreate every running env.
    def _compose_with(config_dict: dict[str, Any], overrides: dict[str, Any]) -> ComposedEnv:
        raw = copy.deepcopy(SAMPLE_MANIFEST)
        raw.update(overrides)
        return _composer(ControllerConfig.model_validate(config_dict)).compose(
            "env-abc",
            "pvginkel/DesignAssistant",
            Manifest.model_validate(raw),
            "tok",
            "env-abc.self-tok",
            None,
            catalog_names=_CATALOG_NAMES,
        )

    manifest_overrides = {"tools": [{"use": "esp-idf"}]}
    running = _compose_with(SAMPLE_CONFIG, manifest_overrides)
    with_policy = copy.deepcopy(SAMPLE_CONFIG)
    with_policy["profiles"]["claude-dev"]["mainContainer"]["imagePullPolicy"] = "Always"
    with_policy["services"]["postgres"]["container"]["imagePullPolicy"] = "Always"
    with_policy["toolchains"]["esp-idf"]["container"]["imagePullPolicy"] = "Always"
    candidate = _compose_with(with_policy, manifest_overrides)

    # the two pods really do differ by the policy (guard against a vacuous pass)
    assert "imagePullPolicy" not in running.pod["spec"]["containers"][0]
    assert candidate.pod["spec"]["containers"][0]["imagePullPolicy"] == "Always"
    assert running.pod != candidate.pod

    assert _reason(running, candidate) is None


def test_fingerprint_has_exactly_twelve_members() -> None:
    # TS-09-05 (CT-06): the stamp added no member — the fingerprint is the eight of D6/D122, plus
    # slice 102's `env` (D167), slice 064's two mount-carried members and slice 140's image
    # builder — so a controller-internal annotation the composer adds stays inert by construction.
    assert [f.name for f in fields(RestartFingerprint)] == [
        "profile",
        "memory",
        "services",
        "ports",
        "secrets",
        "github",
        "tools",
        "shared_repos",
        "env",
        "home_overlays",
        "kube_access",
        "image_builder",
    ]


# --- slice 064: the reason the differing members are reported as (R4) -------------------


def test_every_fingerprint_member_has_a_reason_phrase() -> None:
    # The reason is built by walking RESTART_REASON_PHRASES, so a member added to the fingerprint
    # without a phrase is not a rendering bug — it is a member that can NEVER be reported: the
    # env would 409 on every safe-sync with a reason naming everything but the actual change.
    # Pin the two sides equal, in order, so the next member fails here and not in production.
    assert list(RESTART_REASON_PHRASES) == [f.name for f in fields(RestartFingerprint)]


def test_reason_names_only_the_changed_classes_and_never_a_manifest_value() -> None:
    # Class-level prose (the slice's ruling): one phrase per differing member, joined into a
    # sentence — and NO interpolated manifest value, which is what keeps the line length-bounded.
    running = _compose()
    candidate = _compose(
        {
            "ports": [{"name": "api", "port": 8080, "type": "http"}],
            "secrets": {"TOKEN": "openai_api_key"},
        }
    )
    reason = _reason(running, candidate)
    assert reason == "the exposed ports and the secret mappings changed"
    assert "8080" not in reason and "openai_api_key" not in reason


def test_longest_reason_is_the_whole_vocabulary_and_stays_short() -> None:
    # The bound consumers size themselves against: every member changed at once. It is a real
    # sentence over the closed vocabulary, not a synthetic figure, and it stays a fraction of the
    # bot's 4096-char Telegram budget (bot/tests/test_render.py measures the rendered line).
    longest = longest_restart_reason()
    assert longest.endswith(" changed")
    for phrase in RESTART_REASON_PHRASES.values():
        assert phrase in longest
    assert len(longest) == 253


# --- slice 102: the merged plain-`env` member (R5, D167) --------------------------------
#
# FLEET SAFETY — read before changing any of these. The post-release world does NOT rest on the
# `shared_repos` empty==empty argument, and reusing that reasoning here would be wrong: task 05
# puts `env` on `claude-dev`, the chart's ONLY profile and its defaultProfile, so after the release
# no candidate composes an empty member for any environment. What makes the member safe is the
# deploy-time invariant in `docs/operations/deploy-operations.md` ("A deploy restarts every running
# env"): the release ships both a controller image and a chart change, the boot roll recomposes
# every running env with the new profile, and stopped envs compose fresh on their next start. So the
# settled compare is post-slice pod vs post-slice candidate — like against like. The roll runs
# behind the socket bind, so the window before it reaches an env is servable: a safe sync landing
# there compares a pre-slice pod and answers 409 restart_required (a full sync recomposes the pod
# itself), and the roll clears that when it reaches the env. Two legs leave the compare reachable
# long outside the window, and both end in the same place — the env under a bring-up op with a live,
# stale-stamped pod that nothing recomposes: gate 3 skips an env whose job slot a mutating op took
# ahead of the walk (`_skip_in_flight` warns, naming Stop-then-Start), and a `_tear_down` whose
# graceful stop() and force kill() BOTH fail records the error under op=start with the pod still
# alive (`upgrade_roll.py` — "the pod may still be running the old worker"). That end state is
# exactly what the roll's gates select, so the next controller boot clears either leg with no
# operator action; Stop-then-Start is the remedy that does not wait for one.

# The shipped profile block task 05 adds (the post-release configuration).
_PROFILE_ENV = [
    {"name": "KEYCLOAK_URL", "value": "https://keycloak.home"},
    {"name": "KEYCLOAK_REALM", "value": "homelab"},
]


def _compose_env(
    profile_env: list[dict[str, str]] | None = None,
    manifest_overrides: dict[str, Any] | None = None,
) -> ComposedEnv:
    """Compose with a profile-level `env` block (the config half of the D167 merge) on top of the
    usual manifest overrides. `profile_env=None` leaves SAMPLE_CONFIG's profile as it is — no
    `env` at all, which is the pre-slice shape."""
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    if profile_env is not None:
        config_dict["profiles"]["claude-dev"]["env"] = profile_env
    raw = copy.deepcopy(SAMPLE_MANIFEST)
    raw.update(manifest_overrides or {})
    return _composer(ControllerConfig.model_validate(config_dict)).compose(
        "env-abc",
        "pvginkel/DesignAssistant",
        Manifest.model_validate(raw),
        "tok",
        "env-abc.self-tok",
        None,
        catalog_names=_CATALOG_NAMES,
    )


def _api_round_trip(pod: dict[str, Any]) -> dict[str, Any]:
    """A composed pod as the API server hands its containers back. Kubernetes'
    `core/v1.EnvVar` declares `Value` with `json:"value,omitempty"`, so an empty-string env value
    is dropped on the wire and returned with the key absent — the one point where the running and
    candidate representations of the same configured variable differ. The `env`/`tools` tests that
    build both sides with `_compose_env`/`_compose` fingerprint one composed dict twice and cannot
    see that class of drift at all; the tests that go through here can.

    Applied to `spec.containers` (the `env` member's list) and `spec.initContainers` (tool sidecars
    are init containers, so the `tools` member reads their env from there).
    """
    out = copy.deepcopy(pod)
    for container in out["spec"]["containers"] + (out["spec"].get("initContainers") or []):
        for entry in container.get("env", []):
            if entry.get("value") == "":
                del entry["value"]
    return out


def _live_fp(composed: ComposedEnv):
    """Fingerprint the running side as the API server returns it (see `_api_round_trip`)."""
    return fingerprint(
        _api_round_trip(composed.pod),
        composed.service,
        catalog_secret_name=CATALOG,
        dev_container_name=DEV_NAME,
    )


def test_post_release_steady_state_reports_no_env_delta() -> None:
    # THE test that matters: the state every environment is in once the release's boot roll has
    # recomposed it — a running pod composed from the SHIPPED profile `env` plus a manifest `env`,
    # against a candidate composed from the same config and manifest → no delta, so no environment
    # sits in a permanent restart-required loop. Deliberately NOT the empty/empty case, which is a
    # configuration prd is never in after this slice and would prove nothing about the release.
    #
    # The running side goes through `_api_round_trip` and the manifest declares a legal
    # empty-valued entry, because both are needed for this test to be ABLE to fail: a running pod
    # is read back off the API server rather than being the composed dict, and an empty-string
    # value is the one value that round trip changes. Fingerprinting the composed dict twice would
    # only establish that `_env` is deterministic.
    overrides = {
        "env": [{"name": "APP_MODE", "value": "dev"}, {"name": "APP_FLAG", "value": ""}]
    }
    running = _compose_env(_PROFILE_ENV, overrides)
    candidate = _compose_env(_PROFILE_ENV, overrides)
    # sanity: the member really carries the merged set (a vacuous empty==empty pass proves nothing)
    assert _live_fp(running).env == (
        ("APP_FLAG", ""),
        ("APP_MODE", "dev"),
        ("KEYCLOAK_REALM", "homelab"),
        ("KEYCLOAK_URL", "https://keycloak.home"),
    )
    assert compute_restart_reason(_live_fp(running), _candidate_fp(candidate)) is None


def test_empty_valued_env_reads_the_same_from_composed_and_live_shapes() -> None:
    # The mechanism behind the round trip above, pinned on its own. `ManifestEnv` declares an
    # empty-string `value` legal ("a meaningful env value"), and `core/v1.EnvVar.Value` carries
    # `json:"value,omitempty"` — so the composer emits `{"name": ..., "value": ""}` and the API
    # server returns `{"name": ...}`. `_env` must reduce both to the same pair. It selects on the
    # absence of `valueFrom` (a pointer, genuinely absent when unset) and normalises a missing
    # `value` to `""`; selecting on the presence of `value` instead would read this entry as a
    # user var on the candidate side and as a `valueFrom` entry on the running side — an `env`
    # delta on every sync that no restart can clear, since the recreated pod reproduces it.
    composed = _compose_env(_PROFILE_ENV, {"env": [{"name": "APP_FLAG", "value": ""}]})
    composed_container = composed.pod["spec"]["containers"][0]
    live_container = _api_round_trip(composed.pod)["spec"]["containers"][0]
    # sanity: the round trip really dropped the key (not a vacuous pass)
    assert {"name": "APP_FLAG", "value": ""} in composed_container["env"]
    assert {"name": "APP_FLAG"} in live_container["env"]

    assert _env(live_container) == _env(composed_container)
    assert ("APP_FLAG", "") in _env(live_container)


def test_pre_slice_pod_against_shipped_profile_reports_env() -> None:
    # The pre-slice-pod case, asserted for what it actually DOES: a pod carrying only the platform
    # env block (SAMPLE_CONFIG's profile declares no `env`, as the chart's did before task 05)
    # against a candidate composed from the shipped profile reports an `env` delta — empty vs two
    # pairs. That is correct, not a bug. A safe sync that beats the boot roll to its env sees
    # exactly this and answers 409 restart_required, which the roll then clears by recomposing the
    # pod; for an env the roll left on its old pod (either leg in the section header above) nothing
    # recomposes it, so the compare stays reachable until an operator Stop/Start — or the next
    # controller boot's roll — gets there. Encoding the true behaviour beats encoding a
    # comfortable one.
    running = _compose_env(None)
    candidate = _compose_env(_PROFILE_ENV)
    assert _running_fp(running).env == ()
    assert _reason(running, candidate) == "the environment variables changed"


def test_manifest_env_value_change_reports_env_only() -> None:
    # R5: a manifest `env` VALUE edit → exactly the `env` delta, and no other member moves.
    running = _compose_env(_PROFILE_ENV, {"env": [{"name": "APP_MODE", "value": "dev"}]})
    candidate = _compose_env(_PROFILE_ENV, {"env": [{"name": "APP_MODE", "value": "prod"}]})
    assert _reason(running, candidate) == "the environment variables changed"


def test_manifest_env_entry_added_and_removed_reports_env() -> None:
    # An added entry and a removed one each report `env` (membership, not only values).
    one = _compose_env(_PROFILE_ENV, {"env": [{"name": "APP_MODE", "value": "dev"}]})
    two = _compose_env(
        _PROFILE_ENV,
        {"env": [{"name": "APP_MODE", "value": "dev"}, {"name": "LOG", "value": "debug"}]},
    )
    assert _reason(one, two) == "the environment variables changed"  # added
    assert _reason(two, one) == "the environment variables changed"  # removed


def test_profile_env_change_with_unchanged_manifest_reports_env() -> None:
    # The member necessarily moves when the PROFILE's `env` changes, not only the manifest's. That
    # is correct: the fingerprint compares the running pod against a fresh composition, and R5's
    # purpose is that what the config says is what the pod has. Not a fleet hazard either, for the
    # same reason as the header — a profile edit is a controllerConfig change, hence a helm render,
    # hence a roll that restarts every running env.
    overrides = {"env": [{"name": "APP_MODE", "value": "dev"}]}
    running = _compose_env(_PROFILE_ENV, overrides)
    candidate = _compose_env(
        [{"name": "KEYCLOAK_URL", "value": "https://keycloak.other"}, _PROFILE_ENV[1]],
        overrides,
    )
    assert _reason(running, candidate) == "the environment variables changed"


def test_reordered_manifest_env_reports_no_delta() -> None:
    # The member is sorted, so a manifest that merely reorders its `env` block is not a delta.
    pairs = [{"name": "APP_MODE", "value": "dev"}, {"name": "LOG", "value": "debug"}]
    running = _compose_env(_PROFILE_ENV, {"env": pairs})
    candidate = _compose_env(_PROFILE_ENV, {"env": list(reversed(pairs))})
    assert _reason(running, candidate) is None


def test_platform_env_block_is_not_in_the_env_member() -> None:
    # The member is the USER's merged set only. The platform block `_dev_env` composes around it is
    # excluded by two filters: every `valueFrom` entry (the control/env-self tokens, GH_TOKEN, the
    # manifest's named secrets) drops out on the `valueFrom` test, and the
    # remaining platform names are caught by `is_platform_env_name` — the same rule both authoring
    # levels validate against, which is what keeps the three consumers from drifting.
    composed = _compose_env(_PROFILE_ENV, {"env": [{"name": "APP_MODE", "value": "dev"}]})
    member = dict(_candidate_fp(composed).env)
    assert set(member) == {"KEYCLOAK_URL", "KEYCLOAK_REALM", "APP_MODE"}
    assert not any(is_platform_env_name(name) for name in member)
    # sanity: the platform names really are on the composed container (not a vacuous pass)
    emitted = {e["name"] for e in composed.pod["spec"]["containers"][0]["env"]}
    assert {"HOME", "TZ", "PATH", "KUBECODER_ENVIRONMENT_ID"} <= emitted


def test_name_in_both_env_and_secrets_lands_in_both_members_with_no_delta() -> None:
    # An author may legally name the same variable in both `env` and `secrets` — neither name is
    # platform-owned and a cross-check is out of scope by this slice's ruling — and `_dev_env`
    # emits BOTH entries (plain first, secretKeyRef last, a deliberate ordering). So the plain one
    # lands in the new `env` member and the ref in the existing `secrets` member: the two members
    # overlap by name. That is consistent on both sides of the compare, so it yields no spurious
    # delta. Asserted rather than assumed, because two members overlapping is exactly the kind of
    # thing a later reader will "fix".
    overrides = {
        "env": [{"name": "OPENAI_API_KEY", "value": "plain-value"}],
        "secrets": {"OPENAI_API_KEY": "openai-api-key"},
    }
    running = _compose_env(_PROFILE_ENV, overrides)
    candidate = _compose_env(_PROFILE_ENV, overrides)
    fp = _running_fp(running)
    assert ("OPENAI_API_KEY", "plain-value") in fp.env
    assert ("OPENAI_API_KEY", "openai-api-key") in fp.secrets
    assert _reason(running, candidate) is None


def _to_model(value: Any) -> Any:
    """Mirror a composed dict in the shape the real k8s client hands the running pod back:
    attribute access with snake_case keys (`valueFrom` -> `value_from`, `secretKeyRef` ->
    `secret_key_ref`, `fieldRef` -> `field_ref`)."""
    if isinstance(value, list):
        return [_to_model(item) for item in value]
    if isinstance(value, dict):
        return SimpleNamespace(
            **{
                re.sub(r"(?<!^)(?=[A-Z])", "_", key).lower(): _to_model(item)
                for key, item in value.items()
            }
        )
    return value


def test_env_member_reads_both_running_shapes() -> None:
    # The running pod is a plain dict under FakeCoreV1 and a k8s MODEL OBJECT in prod — attribute
    # access, snake_case, and an explicit `value=None` / `value_from=None` on EVERY entry, since
    # the deserialiser fills both attributes whether or not the wire carried them. Both shapes must
    # yield the identical member: a direct `[...]` read passes the first and breaks the second,
    # which is the whole reason the module reads through `live._get`.
    #
    # The mirror is built from the API-server round trip, not from the composed dict, so that
    # `value=None` means what it means in prod — "the wire carried no value" — and can therefore
    # stand for BOTH a valueFrom entry and a legal empty-valued user entry. The two are told apart
    # by `value_from`, which is exactly the distinction `_env` makes.
    composed = _compose_env(
        _PROFILE_ENV,
        {
            "env": [{"name": "APP_MODE", "value": "dev"}, {"name": "APP_FLAG", "value": ""}],
            "secrets": {"OPENAI_API_KEY": "openai-api-key"},
            "capabilities": {"github": "rw"},
        },
    )
    live_container = _api_round_trip(composed.pod)["spec"]["containers"][0]
    model_container = SimpleNamespace(
        env=[
            _to_model({"value": None, "valueFrom": None, **entry})
            for entry in live_container["env"]
        ]
    )
    # sanity: the mirror really is the model shape (snake_case ref, value None on the secret entry)
    secret_entry = next(e for e in model_container.env if e.name == "OPENAI_API_KEY")
    assert secret_entry.value is None
    assert secret_entry.value_from.secret_key_ref.key == "openai-api-key"
    # ... and the empty-valued user entry is indistinguishable from them BY VALUE — only
    # `value_from` separates it, which is why `_env` selects on that.
    flag_entry = next(e for e in model_container.env if e.name == "APP_FLAG")
    assert flag_entry.value is None
    assert flag_entry.value_from is None

    assert _env(model_container) == _env(live_container) == _running_fp(composed).env
    assert ("APP_FLAG", "") in _env(model_container)


# --- #286: empty-valued tool env normalises through the API round trip (slice 115) ------


def test_empty_valued_tool_env_reads_the_same_from_composed_and_live_shapes() -> None:
    # The tool-sidecar analogue of the `_env` round-trip mechanism, pinned on its own.
    # `ManifestToolEnv` declares an empty-string `value` legal, and `core/v1.EnvVar.Value` carries
    # `json:"value,omitempty"`, so the composer emits `{"name": "FOO", "value": ""}` and the API
    # server returns `{"name": "FOO"}`. `_tool_content` must reduce both to the same `("FOO", "")`.
    composed = _compose({"tools": [_tool(env=[{"name": "FOO", "value": ""}])]})
    composed_tool = next(
        i for i in composed.pod["spec"]["initContainers"] if i["name"] == "buildtool"
    )
    live_tool = next(
        i
        for i in _api_round_trip(composed.pod)["spec"]["initContainers"]
        if i["name"] == "buildtool"
    )
    # sanity: the round trip really dropped the key on the init container (not a vacuous pass)
    assert {"name": "FOO", "value": ""} in composed_tool["env"]
    assert {"name": "FOO"} in live_tool["env"]

    assert _tool_content(live_tool) == _tool_content(composed_tool)
    assert ("FOO", "") in dict(_tool_content(live_tool))["env"]


def test_empty_valued_tool_env_reports_no_tools_delta() -> None:
    # THE regression (#286) — this fails before the value-normalisation. A tool declaring an
    # empty-valued env var, running side read through the API round trip (the empty `value`
    # dropped, mirroring the `env`-member round-trip test) vs a candidate composed from the same
    # manifest → NO `tools` delta. Before the fix the candidate carried `("FOO", "")` and the
    # running side `("FOO", None)`: a permanent `tools` delta that no restart clears (a safe sync
    # 409s forever, a full sync recreates the same asymmetry). The running side MUST go through
    # `_api_round_trip` and the tool MUST declare a legal empty-valued entry, or the test cannot
    # fail — fingerprinting the composed dict twice only proves `_tool_content` is deterministic.
    composed = _compose({"tools": [_tool(env=[{"name": "FOO", "value": ""}])]})
    # sanity: the member really carries the empty-valued entry, read off the ROUND-TRIPPED running
    # side (a vacuous empty==empty pass proves nothing).
    live_tool_env = dict(dict(dict(_live_fp(composed).tools)["buildtool"])["env"])
    assert live_tool_env["FOO"] == ""
    assert compute_restart_reason(_live_fp(composed), _candidate_fp(composed)) is None


def test_tool_valuefrom_env_still_fingerprinted_no_valuefrom_filter() -> None:
    # CT-05 guard: the fix normalises the value half ONLY — it must NOT adopt `_env`'s `valueFrom`
    # filter. `_tool_content` includes every non-HOME env entry, and a toolchain-catalog sidecar
    # may carry a raw `valueFrom` entry verbatim (`podcomposer._tool_sidecar_env` passes a
    # toolchain's raw `container['env']` through, out-of-block `valueFrom` preserved). Such an entry
    # must still contribute its name to the `tools` member — its `value` reads None on both sides,
    # so normalising None -> "" loses nothing currently detected. Injected onto a composed tool init
    # container, because the inline `ManifestToolEnv` model forbids `valueFrom`.
    composed = _compose({"tools": [_tool()]})
    tool_init = next(
        i for i in composed.pod["spec"]["initContainers"] if i["name"] == "buildtool"
    )
    tool_init["env"].append(
        {"name": "FROM_SECRET", "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}}}
    )
    env_member = dict(dict(_tool_content(tool_init))["env"])
    # the valueFrom entry is kept (name present), value normalised — it was not filtered out
    assert env_member["FROM_SECRET"] == ""


# --- slice 064: the mount-carried members `home_overlays` + `kube_access` (R5/R6) --------
#
# Both classes reach the pod as MOUNTS — a hostPath overlay at `$HOME/<dir>`, a read-only
# per-file kubeconfig under `$HOME/.kube` — and both are read off the DEV container's mount set
# rather than a composer-stamped annotation (the `shared_repos` seam). The annotation seam needs
# `empty == empty` to be safe on a pod composed before it existed; the overlay stack is never
# empty, so it would have reported a spurious delta for every running env until the boot roll
# recomposed it. Reading the mounts a running pod genuinely carries reports none — pinned by
# test_mount_members_steady_state_reports_no_delta.


def _granted(**caps: Any) -> dict[str, Any]:
    """SAMPLE_MANIFEST's capabilities block plus the named write grants (the whole block is
    replaced by an override, and `github` must stay put or the github member moves too)."""
    return {"capabilities": {"github": "rw", **caps}}


def test_manifest_home_overlay_add_and_remove_reports_home_overlays() -> None:
    # R5: `home_overlays` is a per-env hostPath mounted over the shared home, so an add — or a
    # remove, which un-mounts it — only takes effect by recreating the pod.
    running = _compose()
    candidate = _compose({"homeOverlays": [".m2"]})
    assert _reason(running, candidate) == "the home overlays changed"
    assert _reason(candidate, running) == "the home overlays changed"


def test_toolchain_home_overlay_change_reports_home_overlays_only() -> None:
    # The member is the FULL effective set `persistent_overlay_dirs` derives (D096/D115) — the
    # selected toolchains' overlays too, which no manifest edit can reach. Same manifest on both
    # sides, the catalog's homeOverlays edited underneath: `tools` is unmoved (a sidecar's
    # content tuple is image/workingDir/env/resources, never its mounts), so the ONLY delta is
    # the overlay set.
    manifest_overrides = {"tools": [{"use": "esp-idf"}]}
    running = _compose(manifest_overrides)
    extended = copy.deepcopy(SAMPLE_CONFIG)
    extended["toolchains"]["esp-idf"]["homeOverlays"] = [".espressif", ".platformio"]
    raw = copy.deepcopy(SAMPLE_MANIFEST)
    raw.update(manifest_overrides)
    candidate = _composer(ControllerConfig.model_validate(extended)).compose(
        "env-abc",
        "pvginkel/DesignAssistant",
        Manifest.model_validate(raw),
        "tok",
        "s",
        None,
        catalog_names=_CATALOG_NAMES,
    )
    assert _reason(running, candidate) == "the home overlays changed"


def test_kube_write_grant_toggle_reports_kube_access() -> None:
    # R6 (#200): the grant lands as an extra write-kubeconfig Secret volume + subPath mount, so a
    # toggle needs a recreate. Both clusters, each on its own.
    running = _compose()
    for capability in ("kubeDevWrite", "kubePrdWrite"):
        candidate = _compose(_granted(**{capability: True}))
        assert _reason(running, candidate) == "the Kubernetes access changed", capability
        assert _reason(candidate, running) == "the Kubernetes access changed", capability


def test_kube_access_member_is_the_projected_kubeconfig_set() -> None:
    # Non-vacuity for the member itself: the base `config` is projected for every env, and each
    # write file appears only while its grant is effective (D085).
    assert _candidate_fp(_compose()).kube_access == frozenset({"kubeconfig"})
    granted = _compose(_granted(kubeDevWrite=True))
    assert _candidate_fp(granted).kube_access == frozenset(
        {"kubeconfig", "kubeconfig-dev-write"}
    )


def test_grant_from_the_global_default_equals_the_manifest_grant() -> None:
    # The two-representations trap (D085's tri-state): a running pod granted by the CONTROLLER
    # GLOBAL default and a candidate granted by an explicit manifest capability are the same
    # effective grant, so they must reduce to the same member value. Were the member read from the
    # authored capability instead of the projection the composer emitted, this env would 409 on
    # every safe-sync forever.
    config = _config()
    config.kube_access.dev_write = True
    running = _composer(config).compose(
        "env-abc",
        "pvginkel/DesignAssistant",
        Manifest.model_validate(copy.deepcopy(SAMPLE_MANIFEST)),
        "tok",
        "env-abc.self-tok",
        None,
        catalog_names=_CATALOG_NAMES,
    )
    candidate = _compose(_granted(kubeDevWrite=True))
    assert _running_fp(running).kube_access == frozenset({"kubeconfig", "kubeconfig-dev-write"})
    assert _reason(running, candidate) is None


def test_mount_members_steady_state_reports_no_delta() -> None:
    # THE fleet-safety case for both members: a running pod read back off the API server against a
    # candidate composed from the same manifest → no delta, with BOTH members non-empty (an
    # empty==empty pass would prove nothing). Slice 127 added the per-pod `.kube` overlay, so a pod
    # composed before it does report a one-time home-overlays delta — cleared by D156's boot roll,
    # which recreates every running env on deploy.
    both = {"homeOverlays": [".m2"], **_granted(kubeDevWrite=True)}
    running = _compose(both)
    candidate = _compose(both)
    fp = _live_fp(running)
    assert fp.home_overlays == frozenset(
        {
            ".local",
            ".kube",
            ".cache",
            ".vscode-cli-servers",
            ".vscode-server",
            ".vscode-remote-containers",
            ".vscode-cli-data",
            ".m2",
        }
    )
    assert fp.kube_access == frozenset({"kubeconfig", "kubeconfig-dev-write"})
    assert compute_restart_reason(fp, _candidate_fp(candidate)) is None


def test_mount_members_read_both_running_shapes() -> None:
    # The running pod is a plain dict under FakeCoreV1 and a k8s MODEL OBJECT in prod (attribute
    # access, snake_case `mount_path`). A member reading only the camelCase key passes the whole
    # suite and then 409s forever in production — the failure mode the fake API server cannot
    # show — so mirror the dev container's mounts into the model shape and pin both members equal.
    composed = _compose({"homeOverlays": [".m2"], **_granted(kubeDevWrite=True)})
    live_container = composed.pod["spec"]["containers"][0]
    model_container = _to_model({"volumeMounts": live_container["volumeMounts"]})
    # sanity: the mirror really is the model shape (snake_case, no camelCase attribute at all)
    assert not hasattr(model_container, "volumeMounts")
    assert model_container.volume_mounts[0].mount_path

    assert (
        _home_overlays(model_container)
        == _home_overlays(live_container)
        == _candidate_fp(composed).home_overlays
    )
    assert (
        _kube_access(model_container)
        == _kube_access(live_container)
        == _candidate_fp(composed).kube_access
    )


def test_only_the_two_named_mount_classes_participate() -> None:
    # The narrowing, stated where the old blanket was: the fingerprint reads two named slices of
    # the dev container's mount set — the direct children of the home root, and the three
    # kubeconfig projection volumes — and nothing else about mounts. Strip a mount from each
    # class and from neither, and assert exactly that.
    composed = _compose(_granted(kubeDevWrite=True))

    def _stripped(*names: str) -> ComposedEnv:
        out = copy.deepcopy(composed)
        dev = out.pod["spec"]["containers"][0]
        kept = [m for m in dev["volumeMounts"] if m["name"] not in names]
        assert len(kept) == len(dev["volumeMounts"]) - len(names)  # each really was mounted
        dev["volumeMounts"] = kept
        return out

    # neutral: three composer-owned mounts, none a home child and none a kubeconfig projection
    assert _reason(composed, _stripped("work", "state", "shared-tmp")) is None
    # participating: one home overlay (`.cache` → home-cache) and the write kubeconfig
    assert _reason(composed, _stripped("home-cache")) == "the home overlays changed"
    assert (
        _reason(composed, _stripped("kubeconfig-dev-write")) == "the Kubernetes access changed"
    )
