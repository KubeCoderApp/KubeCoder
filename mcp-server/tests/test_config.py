"""``load_settings`` env parsing + defaults, the startup fail-fast on a missing bearer, and the
north leg's all-or-nothing OIDC set."""

from __future__ import annotations

import pytest

from kubecoder_mcp.config import (
    DEFAULT_CONTROLLER_URL,
    DEFAULT_MCP_HOST,
    DEFAULT_MCP_PORT,
    OIDC_ENV_VARS,
    OidcSettings,
    PartialOidcConfigError,
    load_settings,
)
from kubecoder_mcp.main import MissingClientTokenError, _require_client_token


def test_defaults_when_env_empty() -> None:
    settings = load_settings({})
    assert settings.controller_url == DEFAULT_CONTROLLER_URL
    assert settings.client_token is None
    assert settings.mcp_host == DEFAULT_MCP_HOST
    assert settings.mcp_port == DEFAULT_MCP_PORT
    assert settings.mcp_auth_token is None
    assert settings.oidc is None
    assert settings.allowed_subjects == frozenset()


def test_reads_all_keys() -> None:
    settings = load_settings(
        {
            "KUBECODER_CONTROLLER_URL": "http://c:9090",
            "KUBECODER_CLIENT_TOKEN": "tok",
            "KUBECODER_MCP_HOST": "127.0.0.1",
            "KUBECODER_MCP_PORT": "9000",
            "KUBECODER_MCP_AUTH_TOKEN": "north",
        }
    )
    assert settings.controller_url == "http://c:9090"
    assert settings.client_token == "tok"
    assert settings.mcp_host == "127.0.0.1"
    assert settings.mcp_port == 9000
    assert settings.mcp_auth_token == "north"


def test_blank_port_falls_back_to_default() -> None:
    assert load_settings({"KUBECODER_MCP_PORT": "  "}).mcp_port == DEFAULT_MCP_PORT


def test_require_client_token_raises_when_missing() -> None:
    with pytest.raises(MissingClientTokenError):
        _require_client_token(load_settings({}))


def test_require_client_token_passes_when_set() -> None:
    _require_client_token(load_settings({"KUBECODER_CLIENT_TOKEN": "tok"}))  # no raise


# --- the north leg's OIDC values: all four or none ---------------------------------------

OIDC_ENV = {
    "KUBECODER_MCP_OIDC_ISSUER_URL": "https://issuer.example",
    "KUBECODER_MCP_OIDC_JWKS_URL": "https://issuer.example/keys",
    "KUBECODER_MCP_OIDC_AUDIENCE": "https://mcp.example/mcp",
    "KUBECODER_MCP_PUBLIC_URL": "https://mcp.example/mcp",
}


def test_reads_the_oidc_set_and_the_subject_allowlist() -> None:
    settings = load_settings(
        {**OIDC_ENV, "KUBECODER_MCP_ALLOWED_SUBJECTS": "sub-a, sub-b ,, sub-c"}
    )
    assert settings.oidc == OidcSettings(
        issuer_url="https://issuer.example",
        jwks_url="https://issuer.example/keys",
        audience="https://mcp.example/mcp",
        public_url="https://mcp.example/mcp",  # the with-path form the client dials
    )
    assert settings.allowed_subjects == frozenset({"sub-a", "sub-b", "sub-c"})


@pytest.mark.parametrize("omitted", OIDC_ENV_VARS)
def test_partial_oidc_set_refused_naming_the_missing_variable(omitted: str) -> None:
    environ = {name: value for name, value in OIDC_ENV.items() if name != omitted}
    with pytest.raises(PartialOidcConfigError) as excinfo:
        load_settings(environ)
    assert excinfo.value.missing == (omitted,)
    assert omitted in str(excinfo.value)


@pytest.mark.parametrize("blanked", OIDC_ENV_VARS)
def test_present_but_empty_oidc_value_refused_naming_it(blanked: str) -> None:
    """Blank is not unset: a misrendered chart fails startup instead of silently downgrading the
    north leg to the bearer-only shape."""
    with pytest.raises(PartialOidcConfigError) as excinfo:
        load_settings({**OIDC_ENV, blanked: "   "})
    assert excinfo.value.missing == (blanked,)


@pytest.mark.parametrize("blanked", OIDC_ENV_VARS)
def test_one_blank_oidc_value_alone_refused(blanked: str) -> None:
    """A single blank value with the other three absent is still a partial set — all four are
    reported missing, none of them counted as unset."""
    with pytest.raises(PartialOidcConfigError) as excinfo:
        load_settings({blanked: ""})
    assert set(excinfo.value.missing) == set(OIDC_ENV_VARS)


@pytest.mark.parametrize("value", ["", "  ", ",, ,"])
def test_blank_allowlist_parses_to_an_empty_fail_closed_set(value: str) -> None:
    assert load_settings({"KUBECODER_MCP_ALLOWED_SUBJECTS": value}).allowed_subjects == frozenset()


# --- the optional scope beside the four ---------------------------------------------------


def test_reads_the_optional_oidc_scope() -> None:
    settings = load_settings({**OIDC_ENV, "KUBECODER_MCP_OIDC_SCOPE": " kubecoder-mcp "})
    assert settings.oidc is not None
    assert settings.oidc.scope == "kubecoder-mcp"


@pytest.mark.parametrize("value", [None, "", "   "])
def test_an_absent_or_blank_scope_is_unset_not_partial(value: str | None) -> None:
    """Unlike the four, blank is unset here: a missing scope breaks a connector's sign-in, not the
    boundary, so it never fails startup."""
    environ = dict(OIDC_ENV)
    if value is not None:
        environ["KUBECODER_MCP_OIDC_SCOPE"] = value
    settings = load_settings(environ)
    assert settings.oidc is not None
    assert settings.oidc.scope is None


def test_a_scope_without_the_four_configures_no_oidc() -> None:
    assert load_settings({"KUBECODER_MCP_OIDC_SCOPE": "kubecoder-mcp"}).oidc is None
