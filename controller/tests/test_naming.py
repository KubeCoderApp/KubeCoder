from __future__ import annotations

import re

import pytest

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


# --- env-id identity split (slice 058, D122) --------------------------------------------


def test_split_env_id_splits_on_last_dash() -> None:
    # TS-01-02: <slug>-<hash> split at the LAST '-' (a multi-dash slug keeps its dashes).
    assert naming.split_env_id("pvginkel-designassistant-abc123") == (
        "pvginkel-designassistant",
        "abc123",
    )
    assert naming.split_env_id("ns-repo-a1b2c3") == ("ns-repo", "a1b2c3")


def test_split_env_id_rejects_missing_dash() -> None:
    with pytest.raises(ValueError, match="not of the form"):
        naming.split_env_id("nodash")


def test_is_valid_env_id() -> None:
    assert naming.is_valid_env_id("ns-repo-a1b2c3")
    assert naming.is_valid_env_id("e-1")
    assert not naming.is_valid_env_id("nodash")
    assert not naming.is_valid_env_id("-trailing")
    assert not naming.is_valid_env_id("leading-")
    assert not naming.is_valid_env_id("")


def test_derived_names() -> None:
    env_id = "pvginkel-designassistant-abc123"
    assert naming.pod_name(env_id) == env_id
    assert naming.service_name(env_id) == env_id
    assert naming.control_secret_name(env_id) == f"{env_id}-control"
    assert naming.env_config_map_name(env_id) == f"{env_id}-env"
    assert naming.dns_name(env_id, dns_suffix="home") == f"{env_id}.home"


def test_long_repo_slug_truncated() -> None:
    env_id = naming.new_env_id("verylongorg/" + "x" * 80)
    assert len(env_id) <= 63
    assert not env_id.startswith("-") and "--" not in env_id.rstrip("0123456789abcdef-")


# --- HTTPS edge offload helpers (slice 026, F2 + shared host) ---------------------------

_DNS_LABEL = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?")


def test_offload_host_is_dotted_edge_name() -> None:
    # TS-03-03: the shared host helper feeding both the front-Service server-name annotation
    # and the read-model URL — exactly `<port-name>.<env-id>.<suffix>`.
    assert (
        naming.offload_host("pvginkel-da-abc123", "web", dns_suffix="home")
        == "web.pvginkel-da-abc123.home"
    )


def test_both_dns_helpers_join_the_configured_suffix() -> None:
    # Slice 201: the suffix is the deployment's (`exposure.dnsSuffix`), never a literal here, and
    # both helpers join it with the one dot the suffix does not carry.
    assert (
        naming.dns_name("e-abc123", dns_suffix="envs.example.test") == "e-abc123.envs.example.test"
    )
    assert (
        naming.offload_host("e-abc123", "web", dns_suffix="envs.example.test")
        == "web.e-abc123.envs.example.test"
    )


def test_an_env_without_a_suffix_has_no_dns_name() -> None:
    assert naming.dns_name("e-abc123", dns_suffix="") is None
    assert naming.offload_host("e-abc123", "web", dns_suffix="") is None


def test_front_service_name_is_valid_dns_label_at_the_boundary() -> None:
    # TS-03-01: env-id at 57 chars + port-name at 63 chars → a valid RFC 1123 DNS label ≤63,
    # deterministic across calls.
    env_id = "x" * 50 + "-abc123"  # slug(50) + "-6hex" = 57, the max env-id shape
    assert len(env_id) == 57
    port_name = "p" * 63
    name = naming.front_service_name(env_id, port_name)
    assert len(name) <= 63
    assert _DNS_LABEL.fullmatch(name)
    assert name == naming.front_service_name(env_id, port_name)  # deterministic


def test_front_service_name_distinct_per_port_within_env() -> None:
    # TS-03-02: two different port names in one env → two distinct object names (no within-env
    # collision).
    env_id = "pvginkel-da-abc123"
    assert naming.front_service_name(env_id, "web") != naming.front_service_name(env_id, "api")


def test_front_service_name_distinct_across_envs_same_port() -> None:
    # TS-03-04: the SAME port name in two DIFFERENT envs → two distinct object names. The suffix
    # hashes the domain-separated full (env_id, port_name), so the whole env-id participates —
    # this pins that a cross-env name collision (which would make a peer env's reconcile replace
    # this env's front Service in the create-if-absent-else-replace branch) cannot occur.
    assert naming.front_service_name("env-aaa111", "web") != naming.front_service_name(
        "env-bbb222", "web"
    )


def test_front_service_name_domain_separated() -> None:
    # The `/` separator domain-separates the identity so `(a, b/c)` cannot alias `(a/b, c)`.
    # (port names can't actually contain `/`, but the separation is the safety property.)
    assert naming.front_service_name("a", "b-c") != naming.front_service_name("a-b", "c")


def test_front_service_name_degenerate_env_id_stays_a_valid_label() -> None:
    # Defensive: a degenerate env_id whose prefix strips to empty must still yield a valid
    # RFC 1123 DNS label (≤63, leading-alphanumeric) — the `or "env"` fallback, not `-<16hex>`.
    name = naming.front_service_name("", "web")
    assert len(name) <= 63
    assert _DNS_LABEL.fullmatch(name)
    assert name[0].isalnum()
