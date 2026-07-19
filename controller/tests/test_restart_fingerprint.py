"""Restart-fingerprint extraction + delta detection (slice 006, D1/D2; CT-04/CT-05).

The running side is a hand-built pod/Service dict (the shapes ``PodComposer`` applies — so a
test can write the running resource strings verbatim, which is what makes the D2
canonicalisation-equivalence trap expressible). The candidate side is a real
``PodComposer.compose`` against a constructed ``Manifest``. The extractor reduces both to the
same eight-member fingerprint (the original six, plus ``tools`` — slice 023, D6 — and
``shared_repos`` — slice 058, D122) and ``compute_restart_deltas`` reports the differing members.
The count is load-bearing, not incidental: a controller-internal pod annotation the composer adds
(the slice-083 deployment stamp) is inert only because the fingerprint reads exactly these eight
and nothing else, so ``test_fingerprint_has_exactly_eight_members`` pins it.
"""

from __future__ import annotations

import copy
from dataclasses import fields
from typing import Any

from kubecoder_contracts import Manifest, RestartDeltaField
from kubecoder_controller.config import ControllerConfig
from kubecoder_controller.constants import DEPLOYMENT_ID_ANNOTATION
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.podcomposer import ComposedEnv, PodComposer
from kubecoder_controller.restart_fingerprint import (
    _FIXED_INITS,
    RestartFingerprint,
    compute_restart_deltas,
    fingerprint,
    fingerprint_from_composed,
)

from .conftest import SAMPLE_CONFIG, SAMPLE_DEPLOYMENT_ID, SAMPLE_MANIFEST, FakeCoreV1

CATALOG = "kubecoder-secret-catalog"
DEV_NAME = "dev"


def _config() -> ControllerConfig:
    return ControllerConfig.model_validate(SAMPLE_CONFIG)


def _composer(config: ControllerConfig) -> PodComposer:
    return PodComposer(config, "kubecoder-prd", CATALOG, SAMPLE_DEPLOYMENT_ID)


def _compose(manifest_overrides: dict[str, Any] | None = None) -> ComposedEnv:
    config = _config()
    raw = copy.deepcopy(SAMPLE_MANIFEST)
    raw.update(manifest_overrides or {})
    manifest = Manifest.model_validate(raw)
    return _composer(config).compose(
        "env-abc", "pvginkel/DesignAssistant", manifest, "tok", "env-abc.self-tok", None
    )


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
        "env-abc",
        "pvginkel/DesignAssistant",
        Manifest.model_validate(SAMPLE_MANIFEST),
        "tok",
        "env-abc.self-tok",
        None,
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
        "env-abc",
        "pvginkel/DesignAssistant",
        Manifest.model_validate(SAMPLE_MANIFEST),
        "tok",
        "env-abc.self-tok",
        None,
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
            "preamble": {"instructions": "some env-level guidance"},
            "repos": [
                {"url": "https://github.com/pvginkel/Lib.git", "path": "Lib", "ref": "main"}
            ],
        }
    )
    assert _deltas(running, candidate) == []


def test_instructions_text_change_reports_no_delta() -> None:
    # Slice 077 (GC-1 / D147): the CLAUDE.md instruction projection rides env.json, not the pod, so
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
            "env-abc", "pvginkel/DesignAssistant", manifest, "tok", "env-abc.self-tok", None
        )

    running = _compose_instructions("original guidance")
    candidate = _compose_instructions("rewritten guidance")
    assert _deltas(running, candidate) == []


def test_run_kubecoder_mount_reports_no_delta() -> None:
    # Slice 052: the unconditional /run/kubecoder emptyDir volume + dev-container mount are not
    # fingerprint members (volumes/volumeMounts never participate). Prove neutrality by synthesizing
    # the with/without-mount pair: take a composed pod, derive a copy with the run-kubecoder mount +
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
    assert _deltas(composed, without) == []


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
        "env-abc", "pvginkel/DesignAssistant", manifest, "tok", "env-abc.running-body", None
    )
    candidate = _composer(config).compose(
        "env-abc", "pvginkel/DesignAssistant", manifest, "tok", "env-abc.candidate-body", None
    )
    # sanity: the two composes really do carry different self-action tokens (asymmetric input)
    assert (
        running.secret["stringData"]["selfActionToken"]
        != candidate.secret["stringData"]["selfActionToken"]
    )
    assert _deltas(running, candidate) == []


def test_environment_name_diff_reports_no_delta() -> None:
    # TS-04-01 (slice 052, CT-09): a running pod composed with one display name vs a candidate
    # composed with a DIFFERENT name → NO restart delta. KUBECODER_ENVIRONMENT_NAME is a plain
    # value var read by no fingerprint member (restart_fingerprint._secrets hashes only
    # secretKeyRef vars), so a rename never recreates the pod — true even if the candidate carried
    # no name at all.
    config = _config()
    manifest = Manifest.model_validate(copy.deepcopy(SAMPLE_MANIFEST))
    running = _composer(config).compose(
        "env-abc", "pvginkel/DesignAssistant", manifest, "tok", "env-abc.self-tok", "old-name"
    )
    candidate = _composer(config).compose(
        "env-abc", "pvginkel/DesignAssistant", manifest, "tok", "env-abc.self-tok", "new-name"
    )
    # sanity: the two composes really do carry different KUBECODER_ENVIRONMENT_NAME values
    running_env = {e["name"]: e for e in running.pod["spec"]["containers"][0]["env"]}
    candidate_env = {e["name"]: e for e in candidate.pod["spec"]["containers"][0]["env"]}
    assert running_env["KUBECODER_ENVIRONMENT_NAME"]["value"] == "old-name"
    assert candidate_env["KUBECODER_ENVIRONMENT_NAME"]["value"] == "new-name"
    assert _deltas(running, candidate) == []


def test_packages_only_diff_reports_no_delta_by_construction() -> None:
    # TS-02-10 (CONSTRUCTION GUARANTEE — NOT a CT-05 assertion): `packages` is a slice-005
    # worker setup field, not a PodComposer input, so the extractor never reads it and it
    # produces no fingerprint delta by construction.
    running = _compose({"packages": []})
    candidate = _compose({"packages": ["jq", "ripgrep"]})
    assert _deltas(running, candidate) == []


def test_offload_only_diff_reports_no_delta() -> None:
    # TS-07-01 (CT-05, slice 026): two candidates differing ONLY in a port's sslOffload flag →
    # an EMPTY delta. Offload composes a separate front Service, never a fingerprint member; the
    # main Service port + container port for the offloaded port are byte-for-byte identical.
    running = _compose({"ports": [{"name": "web", "port": 5000, "type": "http"}]})
    candidate = _compose(
        {"ports": [{"name": "web", "port": 5000, "type": "http", "sslOffload": True}]}
    )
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
        "env-abc",
        "pvginkel/DesignAssistant",
        Manifest.model_validate(SAMPLE_MANIFEST),
        "tok",
        "env-abc.self-tok",
        None,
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
        "env-abc",
        "pvginkel/DesignAssistant",
        Manifest.model_validate(SAMPLE_MANIFEST),
        "tok",
        "env-abc.self-tok",
        None,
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


# --- tool-aware fingerprint (slice 023, D6; CT-10/11) ----------------------------------

from kubecoder_controller.podcomposer import TOOL_SIDECARS_ANNOTATION  # noqa: E402


def _tool(**overrides: Any) -> dict[str, Any]:
    """A manifest tool entry with sensible defaults (mirrors the ManifestTool model)."""
    base = {
        "name": "buildtool",
        "image": "registry:5000/buildtool:latest",
        "command": ["cat"],
        "args": [],
        "tty": True,
        "resources": {"limits": {"memory": "1Gi"}},
    }
    base.update(overrides)
    return base


def test_unchanged_tool_yields_no_delta() -> None:
    # TS-06-01: a running pod and candidate with the SAME tool content → no delta.
    running = _compose({"tools": [_tool()]})
    candidate = _compose({"tools": [_tool()]})
    assert _deltas(running, candidate) == []


def test_tool_image_change_reports_tools_only() -> None:
    # TS-06-02: differ only in a tool's image → `tools` (and only `tools`).
    running = _compose({"tools": [_tool()]})
    candidate = _compose({"tools": [_tool(image="registry:5000/buildtool:v2")]})
    assert _deltas(running, candidate) == [RestartDeltaField.tools]


def test_tool_command_args_tty_workingdir_env_changes_report_tools() -> None:
    # TS-06-02: each of command / args / tty / workingDir / env changes → `tools` (and only it).
    running = _compose({"tools": [_tool()]})
    for override in (
        {"command": ["sleep", "infinity"]},
        {"args": ["--flag"]},
        {"tty": False},
        {"workingDir": "/work/build"},
        {"env": [{"name": "LOG", "value": "debug"}]},
    ):
        candidate = _compose({"tools": [_tool(**override)]})
        assert _deltas(running, candidate) == [RestartDeltaField.tools], override


def test_tool_resources_change_reports_tools() -> None:
    # TS-06-02: a genuine tool resources change → `tools`.
    running = _compose({"tools": [_tool(resources={"limits": {"memory": "1Gi"}})]})
    candidate = _compose({"tools": [_tool(resources={"limits": {"memory": "2Gi"}})]})
    assert _deltas(running, candidate) == [RestartDeltaField.tools]


def test_tool_resources_canonicalisation_equivalent_yields_no_delta() -> None:
    # TS-06-02: resources differing only by a canonicalization-equivalent quantity
    # (4Gi vs 4096Mi, 1 vs 1000m) → NO delta.
    running = _compose(
        {"tools": [_tool(resources={"limits": {"memory": "4Gi", "cpu": "1"}})]}
    )
    candidate = _compose(
        {"tools": [_tool(resources={"limits": {"memory": "4096Mi", "cpu": "1000m"}})]}
    )
    assert _deltas(running, candidate) == []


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
    assert compute_restart_deltas(running_fp, _candidate_fp(candidate)) == []

    # ...but a genuinely different LIMIT still reports a `tools` delta (limits are what is compared)
    bigger = _compose(
        {"tools": [_tool(resources={"limits": {"memory": "1Gi", "cpu": "500m"}})]}
    )
    assert compute_restart_deltas(running_fp, _candidate_fp(bigger)) == [RestartDeltaField.tools]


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
    assert compute_restart_deltas(running_fp, _candidate_fp(candidate)) == []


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
    assert _deltas(running, candidate) == []


def test_added_tool_reports_tools_not_services() -> None:
    # TS-06-03: a candidate adding a tool relative to the running pod → `tools`, NOT `services`.
    running = _compose({"tools": []})
    candidate = _compose({"tools": [_tool()]})
    deltas = _deltas(running, candidate)
    assert RestartDeltaField.tools in deltas
    assert RestartDeltaField.services not in deltas


def test_removed_tool_reports_tools_not_services() -> None:
    # TS-06-03: a candidate removing a tool → `tools`, NOT `services`.
    running = _compose({"tools": [_tool()]})
    candidate = _compose({"tools": []})
    deltas = _deltas(running, candidate)
    assert RestartDeltaField.tools in deltas
    assert RestartDeltaField.services not in deltas


def test_catalog_service_expose_change_reports_services_not_tools() -> None:
    # TS-06-04: differ only in a catalog-service expose port → `services`, NOT `tools`. With a
    # tool present on both sides, the tool is correctly excluded from the services classification.
    running = _compose(
        {"services": [{"use": "minio", "expose": [9000]}], "tools": [_tool()]}
    )
    candidate = _compose(
        {"services": [{"use": "minio", "expose": [9000, 9001]}], "tools": [_tool()]}
    )
    deltas = _deltas(running, candidate)
    assert RestartDeltaField.services in deltas
    assert RestartDeltaField.tools not in deltas


def test_tool_annotation_order_independent() -> None:
    # TS-06-05: the same tools listed in a different manifest order, all content identical → no
    # delta (the annotation tool set is normalized order-independently).
    tool_a = _tool(name="alpha")
    tool_b = _tool(name="beta")
    running = _compose({"tools": [tool_a, tool_b]})
    candidate = _compose({"tools": [tool_b, tool_a]})
    assert _deltas(running, candidate) == []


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
    assert compute_restart_deltas(before_fp, candidate_fp) == [RestartDeltaField.services]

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
    assert compute_restart_deltas(after_fp, candidate_fp) == []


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
    assert _deltas(running, candidate) == []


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
    assert _deltas(running, candidate) == [RestartDeltaField.tools]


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
    assert _deltas(composed, without) == []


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
    assert compute_restart_deltas(running_fp, candidate_fp) == [RestartDeltaField.services]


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
    assert _deltas(running, candidate) == [RestartDeltaField.shared_repos]


def test_removing_or_toggling_shared_repo_reports_shared_repos() -> None:
    # TS-06-02: running WITH a shared repo vs candidate that REMOVES it, or TOGGLES it to
    # non-shared → a shared_repos delta both ways.
    running = _compose({"repos": [_SHARED]})
    removed = _compose()
    toggled = _compose({"repos": [{**_SHARED, "shared": False}]})
    assert _deltas(running, removed) == [RestartDeltaField.shared_repos]
    assert _deltas(running, toggled) == [RestartDeltaField.shared_repos]


def test_identical_shared_set_reports_no_shared_repos() -> None:
    # TS-06-03: an unchanged shared set on both sides → no shared_repos delta.
    running = _compose({"repos": [_SHARED]})
    candidate = _compose({"repos": [_SHARED]})
    assert RestartDeltaField.shared_repos not in _deltas(running, candidate)


def test_ordinary_extra_change_reports_no_shared_repos() -> None:
    # TS-06-04 (RE-01): adding/removing an ORDINARY extra never touches the annotation → no delta.
    running = _compose()
    candidate = _compose(
        {"repos": [{"url": "https://github.com/pvginkel/Lib.git", "path": "Lib"}]}
    )
    assert RestartDeltaField.shared_repos not in _deltas(running, candidate)


def test_no_annotation_both_sides_reports_no_shared_repos() -> None:
    # TS-06-05: a pod with no shared-repos annotation vs a candidate with no shared repos →
    # empty==empty, no spurious first-sync restart.
    running = _compose()
    candidate = _compose()
    assert _running_fp(running).shared_repos == frozenset()
    assert _deltas(running, candidate) == []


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
    assert compute_restart_deltas(running_fp, candidate_fp) == [RestartDeltaField.shared_repos]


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
    assert _deltas(running, candidate) == []

    # A pre-slice pod (no stamp at all) against a stamped candidate is equally inert.
    del running.pod["metadata"]["annotations"][DEPLOYMENT_ID_ANNOTATION]
    assert _deltas(running, candidate) == []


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

    assert _deltas(running, candidate) == []


def test_fingerprint_has_exactly_eight_members() -> None:
    # TS-09-05 (CT-06): the stamp added no member — the fingerprint is still the eight of D6/D122,
    # so a controller-internal annotation the composer adds stays inert by construction.
    assert [f.name for f in fields(RestartFingerprint)] == [
        "profile",
        "memory",
        "services",
        "ports",
        "secrets",
        "github",
        "tools",
        "shared_repos",
    ]
