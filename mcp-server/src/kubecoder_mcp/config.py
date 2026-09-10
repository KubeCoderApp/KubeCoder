"""MCP adapter configuration — read entirely from the pod environment.

The adapter is a **pure north-facing adapter** over controller surface ① (the bot's twin,
D043/D151): like the bot it holds no business config, only operational + secret-backed wiring.
Everything below is provided by the chart's deployment tail (the same shape the bot uses):

- ``KUBECODER_CONTROLLER_URL`` — base URL of the controller REST API (surface ①), e.g.
  ``http://kubecoder-controller:8080``.
- ``KUBECODER_CLIENT_TOKEN`` — the adapter's **own** surface ① credential (ESO leaf
  ``kubecoder-client-token-mcp``), which the controller resolves to the named ``mcp`` client —
  unrestricted over all envs, and via sessions push-to-origin. Required: the adapter is useless
  without it (``main`` fails fast when it is unset).
- ``KUBECODER_MCP_HOST`` / ``KUBECODER_MCP_PORT`` — the adapter's own Streamable-HTTP bind
  host/port (the north surface the MCP client dials). Default ``0.0.0.0:8080``.
- ``KUBECODER_MCP_AUTH_TOKEN`` — an **optional** static inbound bearer for the north hop (MCP
  client → adapter): the permanent credential of unattended in-cluster consumers, which cannot
  drive an interactive browser flow. Unset ⇒ no static bearer is accepted — and with no OIDC
  configured either, the adapter installs no gate at all and admits every request.
- ``KUBECODER_MCP_OIDC_ISSUER_URL`` / ``KUBECODER_MCP_OIDC_JWKS_URL`` /
  ``KUBECODER_MCP_OIDC_AUDIENCE`` / ``KUBECODER_MCP_PUBLIC_URL`` / ``KUBECODER_MCP_OIDC_SCOPE`` —
  the north leg's OAuth 2.1 resource-server inputs: the issuer whose tokens are accepted, the
  signing keys to validate them against, the audience every accepted token must carry, the
  adapter's own public URL (the with-path form the client dials, which is also the resource the
  audience identifies — never a client id), and the one scope the adapter advertises as its
  protected-resource metadata's ``scopes_supported`` and requires on every JWT. A hosted MCP
  connector requests the scopes the resource advertises, and one told none falls back to every
  scope the authorization server lists — a request most servers refuse before any login. The
  static bearer carries the scope by construction. Which authorization server sits behind those
  URLs, and how a client is registered in it, is operator configuration the adapter does not own.
- ``KUBECODER_MCP_ALLOWED_SUBJECTS`` — CSV of ``sub`` claims admitted on a validated JWT, the
  adapter's mirror of the bot's ``KUBECODER_ALLOWED_CHAT_IDS`` (D040). Empty — absent or blank —
  is a valid configuration that refuses every JWT (fail closed). The static bearer is a different
  principal and is not subject to it.

The five OIDC values are **all-or-nothing**: all five ⇒ ``Settings.oidc``; none ⇒ ``None``;
anything between is a startup failure naming the offending variables. **Blank is not unset** —
a variable present with an empty value counts as missing, not as absent, so a misrendered chart
fails loud instead of silently downgrading an authorization boundary to the bearer-only shape
behind a public listener. (This is deliberately stricter than ``_parse_port`` below, which treats
a blank ``KUBECODER_MCP_PORT`` as absent.) ``KUBECODER_MCP_OIDC_SCOPE`` carries **one** scope
token: a value with whitespace between tokens is a startup failure too, because the SDK's gate
tests exact membership of that string against a claim split on whitespace, so a multi-token value
is a required scope no JWT can carry.

Tokens never live in code or config files — only as ESO-materialised env vars.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

DEFAULT_CONTROLLER_URL = "http://kubecoder-controller:8080"
DEFAULT_MCP_HOST = "0.0.0.0"
DEFAULT_MCP_PORT = 8080

OIDC_ENV_VARS = (
    "KUBECODER_MCP_OIDC_ISSUER_URL",
    "KUBECODER_MCP_OIDC_JWKS_URL",
    "KUBECODER_MCP_OIDC_AUDIENCE",
    "KUBECODER_MCP_PUBLIC_URL",
    "KUBECODER_MCP_OIDC_SCOPE",
)


class PartialOidcConfigError(RuntimeError):
    """Raised at startup when the north leg's OIDC variables are configured only in part."""

    def __init__(self, missing: Sequence[str]) -> None:
        super().__init__(
            f"incomplete north-leg OIDC configuration — unset or empty: {', '.join(missing)}. "
            f"Set all of {', '.join(OIDC_ENV_VARS)} to validate IdP-issued JWTs on the north leg, "
            "or none of them to keep the static-bearer shape."
        )
        self.missing = tuple(missing)


class MultiValueOidcScopeError(RuntimeError):
    """Raised at startup when the north leg's OIDC scope carries more than one scope token."""

    def __init__(self, value: str) -> None:
        super().__init__(
            f"multi-value north-leg OIDC scope — KUBECODER_MCP_OIDC_SCOPE must carry exactly one "
            f"scope token, not {value!r}. The adapter advertises it as its protected-resource "
            "metadata's scopes_supported and requires that one string on every JWT, so a "
            "space-separated list is a required scope no token can satisfy: sign-in completes "
            "and every call is refused."
        )
        self.value = value


@dataclass(frozen=True)
class OidcSettings:
    """The north leg's OAuth 2.1 resource-server inputs — present only as a complete set, so no
    caller re-checks them individually."""

    issuer_url: str  # the token issuer; compared against ``iss`` exactly as configured here
    jwks_url: str  # where the issuer publishes its signing keys
    audience: str  # the ``aud`` every accepted token must carry (a resource, not a client id)
    public_url: str  # the adapter's own URL the client dials — the with-path form
    scope: str  # advertised as ``scopes_supported`` and required on every JWT


@dataclass(frozen=True)
class Settings:
    """Operational settings from the pod environment (secret-backed where sensitive)."""

    controller_url: str  # surface ① base URL
    client_token: str | None  # surface ① client credential (south leg)
    mcp_host: str  # Streamable-HTTP bind host (north surface)
    mcp_port: int  # Streamable-HTTP bind port
    mcp_auth_token: str | None  # optional static inbound bearer (north leg)
    oidc: OidcSettings | None  # the north leg's JWT validation inputs, or None when unconfigured
    allowed_subjects: frozenset[str]  # ``sub`` values admitted on a validated JWT


def _parse_port(value: str | None, default: int) -> int:
    if value is None or not value.strip():
        return default
    return int(value)


def _parse_oidc(environ: Mapping[str, str]) -> OidcSettings | None:
    """The five OIDC values, all or none — a partial set raises, and so does a scope carrying more
    than one token. A variable present with a blank value counts as missing, so only an entirely
    absent set yields ``None``."""
    if not any(name in environ for name in OIDC_ENV_VARS):
        return None
    values = {name: (environ.get(name) or "").strip() for name in OIDC_ENV_VARS}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise PartialOidcConfigError(missing)
    scope = values["KUBECODER_MCP_OIDC_SCOPE"]
    if len(scope.split()) > 1:
        raise MultiValueOidcScopeError(scope)
    return OidcSettings(
        issuer_url=values["KUBECODER_MCP_OIDC_ISSUER_URL"],
        jwks_url=values["KUBECODER_MCP_OIDC_JWKS_URL"],
        audience=values["KUBECODER_MCP_OIDC_AUDIENCE"],
        public_url=values["KUBECODER_MCP_PUBLIC_URL"],
        scope=scope,
    )


def _parse_subjects(value: str | None) -> frozenset[str]:
    """Parse the ``sub`` allow-list CSV, skipping blanks. Empty ⇒ no JWT subject is admitted."""
    return frozenset(item.strip() for item in (value or "").split(",") if item.strip())


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    environ = os.environ if environ is None else environ
    return Settings(
        controller_url=environ.get("KUBECODER_CONTROLLER_URL", DEFAULT_CONTROLLER_URL),
        client_token=environ.get("KUBECODER_CLIENT_TOKEN"),
        mcp_host=environ.get("KUBECODER_MCP_HOST", DEFAULT_MCP_HOST),
        mcp_port=_parse_port(environ.get("KUBECODER_MCP_PORT"), DEFAULT_MCP_PORT),
        mcp_auth_token=environ.get("KUBECODER_MCP_AUTH_TOKEN"),
        oidc=_parse_oidc(environ),
        allowed_subjects=_parse_subjects(environ.get("KUBECODER_MCP_ALLOWED_SUBJECTS")),
    )
