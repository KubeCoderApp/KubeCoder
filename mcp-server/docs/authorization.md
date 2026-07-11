# Authorization + the env-var contract

The MCP adapter sits between an **autonomous MCP client** and the controller REST boundary, so it has
**two** authorization legs. This doc states both, and the full env-var contract the chart's deployment
tail provides (identically to the bot).

## The two legs

### South — adapter → controller (surface ①)

The adapter authenticates to the controller with the **operator token** (`KUBECODER_API_TOKEN`, from
the `kubecoder-api-token` Secret — the *same* token the bot holds). That token is **unrestricted**:
it can create/delete **any** environment and, via sessions, **push to origin** (which rolls a deploy).

That is a **powerful principal for an unattended consumer** (the slice security note). It is the
established scheme — no new token is minted here; grounded in `api/controller-api.md`
(operator-token authentication). The blast radius is a deliberate, operator-accepted homelab tradeoff;
the **north** leg is what bounds *who* can wield it.

### North — MCP client → adapter (the flagged boundary)

The adapter's Streamable-HTTP surface needs an authorization boundary because its client is a
**different pod** (the out-of-scope Ansible patch-scheduler's Claude session). The in-pod MCP server's
**loopback-bind** boundary (127.0.0.1, same pod) therefore does **not** apply here.

This is **flagged, not hard-designed** — the operator settles it at deploy. The adapter provides only
the **config knob**: an optional inbound bearer (`KUBECODER_MCP_AUTH_TOKEN`). When set,
`BearerAuthMiddleware` (`auth.py`) enforces `Authorization: Bearer <token>` on every request; when
unset, no inbound bearer is enforced. Recommended full schemes (operator's choice, at deploy):

- a **bearer token via a new ESO leaf** (mirror `kubecoder-api-token`), materialised into
  `KUBECODER_MCP_AUTH_TOKEN`; and/or
- an **in-cluster NetworkPolicy** restricting ingress to the adapter's Service to the scheduler pod
  (in which case the bearer may be left unset).

Do not expand this into a full auth framework in the adapter without an operator decision.

## The env-var contract (provided by the deployment tail)

The chart's new Deployment for the adapter provides these (state them identically in the HelmCharts
deployment tail's docs — clone the bot's Deployment + Service):

| Env var | Meaning | Default |
| --- | --- | --- |
| `KUBECODER_CONTROLLER_URL` | Controller REST base URL (surface ①). | `http://kubecoder-controller:8080` |
| `KUBECODER_API_TOKEN` | Surface ① **operator** bearer (ESO leaf `kubecoder-api-token`, same as the bot). **Required** — `main` fails fast if unset. | — |
| `KUBECODER_MCP_HOST` | Streamable-HTTP bind host (the north surface). | `0.0.0.0` |
| `KUBECODER_MCP_PORT` | Streamable-HTTP bind port. | `8080` |
| `KUBECODER_MCP_AUTH_TOKEN` | **Optional** inbound bearer for the north leg (the flagged auth knob). Unset ⇒ no inbound bearer enforced. | — (unset) |

The MCP tool endpoint is served at the `/mcp` path on the bind host/port.

The Deployment itself (a new `kubecoder-mcp` Deployment + Service, the optional new ESO leaf, and any
NetworkPolicy) is **cross-repo** (`/work/HelmCharts`) and is an **operator-gated deployment tail**,
sequenced after the adapter code lands — not part of this in-repo task (CT-22).
