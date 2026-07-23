# The controller pod's front door

The controller pod runs **four containers**. Three sit on the request path — the
`kubecoder-controller` Service points at the `ingress` in front of the other two (D159) — and a
fourth, the [reclaim actuator](#the-reclaim-actuator), rides alongside them off the Service path
entirely, reached only over pod loopback:

| Container | Port | What it is |
| --- | --- | --- |
| `ingress` | **8090** | a pure-routing nginx — the Service's `targetPort` |
| `kubecoder-controller` | 8080 | the FastAPI control plane, unchanged |
| `manual` | 8081 | static nginx over the built [operator manual](../conventions/operator-manual.md) |
| `tunnel-reclaim` | 8092 (loopback) | the dev-tunnel [reclaim actuator](#the-reclaim-actuator) |

Configs: `controller/ingress/nginx.conf` (+ its verbatim `snippets/proxy.conf`) and
`manual/nginx.conf`. Both are copies of the proven `pvginkel/DesignAssistant` frontend nginx, which
runs this exact shape — doc sidecars and an SSE gateway behind one server block — in production. The
two deliberate deviations from it are called out below and carry their rationale **in the config
files themselves**, because that is where someone is standing when they are tempted to "restore the
reference".

## One door

Everything traverses the ingress. The bot, the MCP adapter and every env pod keep dialing
`http://kubecoder-controller:8080` and are unaware of it; only the Service's `targetPort` moved
(the `nginx.webathome.org/target-port: "8080"` annotation names the *Service* port, not the
container port, so it is unchanged). The alternative — a second Service port so that only browser
traffic passed through the sidecar — was considered and rejected: one door is the surface to build
further features on, and the reference proves the shape.

The ingress matches four locations: `/help/` → the manual, `= /help` → a 301 to `/help/`,
`= /health` → its own probe target, and `/` → the controller with the URI untouched. That catch-all
carries the whole REST surface, `/healthz`, `/readyz`, FastAPI's `/docs`, the SSE stream
(`proxy_buffering off` in the snippet keeps it flowing) and the tunnel's `vscode://` 307
(`proxy_redirect off` keeps its `Location` unrewritten). TLS is terminated upstream by the central
nginx, which forwards plain http; the forwarded-header maps preserve the origin's
`X-Forwarded-Proto`.

## The `/help` prefix is preserved, not stripped

`location /help/` proxies to `http://127.0.0.1:8081/help/` — the prefix stays on the request, and
the manual container serves the built site *under* `/help/` rather than at its root.

This is what keeps redirects honest. MkDocs uses directory URLs, so `GET /help/config` (no trailing
slash) draws a 301 from the manual's nginx. Had the ingress stripped the prefix, that container
would only ever see `/config` and — under `proxy_set_header Host $http_host` — would send the
browser to `https://kubecoder.home/config/`, which falls through the catch-all into the controller
as a 404. With the prefix preserved the redirect is `/help/config/`, which is correct.

## Both containers turn `absolute_redirect` off

Deviation #1, and it is needed in **both** nginx configs — the directive only governs the redirects
the container it sits in *generates*, and each generates its own:

- the **manual** emits the directory 301s above (`/help/config` → `/help/config/`);
- the **ingress** emits the bare-path redirect (`= /help` → `/help/`).

Left on (nginx's default, with `port_in_redirect`), nginx rewrites any `Location` starting with `/`
into `$scheme://$http_host:<listening port><path>`. Both containers speak plain http behind the
TLS-offloading edge, so the scheme is downgraded — and the listening port is a **pod-internal
container port**, so the ingress's redirect would come out as `http://kubecoder.home:8090/help/`:
8090 is not published by the Service and is unknown to the central nginx, making the bare `/help`
entry point — the form a human types — a dead end. Off, both redirects go out relative and the
browser resolves them against the origin it actually used.

The manual's directory 301s cross the ingress untouched: nginx deliberately does not rewrite a
*relative upstream* `Location` (and the snippet sets `proxy_redirect off`).

## The timeout ladder

The ingress's `location /` sets **`proxy_read_timeout` and `proxy_send_timeout` to 660s**
(deviation #2). Every hop must be looser than the one it wraps, so the innermost bound is the one
that fires and the error stays attributable:

| Hop | Ceiling |
| --- | --- |
| worker run | unbounded — no worker-side run bound |
| controller → worker | 600s (`PROJECT_COMMAND_TIMEOUT`, `controller/src/kubecoder_controller/context.py`) |
| MCP adapter → controller Service | 630s (`mcp-server/src/kubecoder_mcp/controller_client.py`) |
| ingress `location /` | **660s** — never the binding ceiling |

Without it, nginx's 60s default would apply. `POST /environments/{envId}/projects/{verb}` runs
`kc project setup|build|test|lint` in the env pod and holds the connection **idle** for that
command's entire runtime — no heartbeat — before returning one buffered JSON body, so every project
command running longer than a minute (a cold setup; any real test suite) would 504 at the ingress
with the build still running in the pod. The SSE stream is not at risk either way: the worker
heartbeats every 20s.

`nginx -t` — which both image builds run, and which is the only automated check these configs get —
**cannot see this**. It passes the 60s-default config happily. The gate for the ladder is review and
the deployment tail against prd.

## A broken manual is not a controller outage

In the chart, the `manual` container has a **liveness probe only, no readiness probe**. A pod is an
eligible Service endpoint only when *every* container is ready, so a readiness probe there would let
a crash-looping manual sidecar drop the whole controller pod out of the Service — taking the API
away from the bot, the MCP adapter and every env pod. Liveness-only gives the property we want: a
wedged manual is restarted, `/help*` fails while it is down, the controller keeps serving. The
`ingress` container does keep its readiness probe — if the door is shut the pod genuinely cannot
serve anything, so shared fate is correct there.

Both sidecars must exist in the registry before the chart is rolled: they share the controller's
pod, so a missing image is a controller outage, not a missing manual.

## The reclaim actuator

The fourth container, `tunnel-reclaim`, is not a front-door concern — it is a private actuator the
controller drives to release dev-tunnel reservations (slice 105). It runs the stock `code` CLI behind
a small Flask app and binds **`127.0.0.1:8092` only**: no Service, no ingress route, no published
port. The controller's reclaim loop POSTs one env's `code_tunnel.json` to it over pod loopback
(`http://127.0.0.1:8092/unregister`) and it runs `code tunnel unregister` to free that reservation.

It mounts **one file, read-only**: the shared account `token.json`
(`<zfs>/system/home/.vscode-cli-shared/token.json`), bound in through a `subPath` on the same
ZFS-share PVC the controller already carries. That is the whole login it needs — every per-env
`code_tunnel.json` arrives in the POST body, so the sidecar takes no per-env mounts and gets no write
access to `/zfs`.

It carries **no readiness probe**, deliberately, for the same shared-fate reason as `manual`: a pod
is an eligible Service endpoint only when every container is ready, so a readiness gate on this
actuator would let a wedged reclaimer drop the whole controller pod out of the Service. It also
carries no `httpGet` liveness probe — the listener is loopback-bound, so the kubelet's pod-IP probe
cannot reach it. Its image must be in the registry before the chart rolls: it shares the controller's
pod, so a missing image is a controller outage.

The operator's cap on how many tunnel reservations KubeCoder holds at once is the
`controllerConfig.max_tunnels` value (default 10), rendered into the `controller.yaml` ConfigMap the
control plane reads.
