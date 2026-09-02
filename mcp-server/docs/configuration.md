# Configuration

Everything the adapter needs comes from the **pod environment**, read once at startup by
`load_settings` into a frozen `Settings` dataclass. There is no config file, no ConfigMap and no
business configuration of any kind — the adapter has no behaviour to tune, only wiring to point.

| Env var | Meaning | Default |
| --- | --- | --- |
| `KUBECODER_CONTROLLER_URL` | Controller REST base URL (surface ①) | `http://kubecoder-controller:8080` |
| `KUBECODER_CLIENT_TOKEN` | The adapter's own south-leg credential, which the controller resolves to the named `mcp` client. **Required** — startup fails without it | — |
| `KUBECODER_MCP_HOST` | Streamable-HTTP bind host | `0.0.0.0` |
| `KUBECODER_MCP_PORT` | Streamable-HTTP bind port | `8080` |
| `KUBECODER_MCP_AUTH_TOKEN` | The north-leg static inbound bearer. Unset ⇒ no static bearer is accepted — and with no OIDC configured either, no gate is installed and every request is admitted | — |
| `KUBECODER_MCP_OIDC_ISSUER_URL` | The issuer whose JWTs are accepted, compared against `iss` exactly as written here | — |
| `KUBECODER_MCP_OIDC_JWKS_URL` | Where that issuer publishes the signing keys a JWT is validated against | — |
| `KUBECODER_MCP_OIDC_AUDIENCE` | The `aud` every accepted JWT must carry — a resource identifier, never a client id | — |
| `KUBECODER_MCP_PUBLIC_URL` | The adapter's own URL a client dials, path included; the protected-resource metadata is derived from it | — |
| `KUBECODER_MCP_OIDC_SCOPE` | Optional beside the four: one scope advertised as the metadata's `scopes_supported` and required on every JWT. A hosted connector requests what the resource advertises; told none, it asks the authorization server for every scope it lists. Blank ⇒ unset | — |
| `KUBECODER_MCP_ALLOWED_SUBJECTS` | CSV of the `sub` values admitted on a validated JWT | empty — which admits none |

The credentials are the [authorization](authorization.md) legs — the client token southbound, the
static bearer and the JWT inputs northbound; the bind host and port carry the
[transport](transport.md), which also describes the gate the northbound set selects. Names follow
the single-prefix rule in
[env-var-naming.md](../../docs/conventions/env-var-naming.md).

Three behaviours are worth knowing:

- **`KUBECODER_CLIENT_TOKEN` is validated, not defaulted.** `Settings.client_token` is optional so that
  `load_settings` stays a pure read; `main` then rejects an unset one with a message naming the
  Secret ([adapter shape](adapter-shape.md)). Tests exercise the two halves separately.
- **The four OIDC values are all-or-nothing, and blank is not unset.** They parse into one
  `Settings.oidc` group or into `None`, so nothing downstream re-checks them individually. Anything
  between is a startup failure: `load_settings` raises `PartialOidcConfigError` naming every one of
  the four that is unset *or* present with an empty value. An authorization boundary a chart
  misrendered therefore fails loud rather than silently downgrading to the static-bearer shape behind
  a public listener. The scope is the exception: optional, and blank is unset, because a missing
  scope breaks a connector's sign-in rather than the boundary.
- **A blank `KUBECODER_MCP_PORT` falls back to the default** rather than raising — deliberately laxer
  than the rule above. An empty string from a chart value that resolved to nothing is treated as
  absent; a non-numeric one still raises.

Secrets arrive only as env vars projected from ESO-backed Secrets. No token is ever read from a
file, baked into an image, or defaulted in code.

At startup the adapter logs its resolved configuration — controller URL, bind address, which of the
three north gates it installed and whether a static bearer is set — but never a token value.
