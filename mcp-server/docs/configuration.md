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
| `KUBECODER_MCP_AUTH_TOKEN` | The north-leg inbound bearer. Unset ⇒ the gate is not installed | — |

The two tokens are the [authorization](authorization.md) legs; the bind host and port carry the
[transport](transport.md). Names follow the single-prefix rule in
[env-var-naming.md](../../docs/conventions/env-var-naming.md).

Two behaviours are worth knowing:

- **`KUBECODER_CLIENT_TOKEN` is validated, not defaulted.** `Settings.client_token` is optional so that
  `load_settings` stays a pure read; `main` then rejects an unset one with a message naming the
  Secret ([adapter shape](adapter-shape.md)). Tests exercise the two halves separately.
- **A blank `KUBECODER_MCP_PORT` falls back to the default** rather than raising. An empty string
  from a chart value that resolved to nothing is treated as absent; a non-numeric one still raises.

Secrets arrive only as env vars projected from ESO-backed Secrets. No token is ever read from a
file, baked into an image, or defaulted in code.

At startup the adapter logs its resolved configuration — controller URL, bind address, and whether
the north gate is enabled — but never a token value.
