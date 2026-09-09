# The controller pod's front door

Every request into the controller pod arrives at one nginx container, `ingress`, listening on
**8090** (D159). The `kubecoder-controller` Service publishes port **8080** and targets 8090, so the
bot, the MCP adapter and every env pod keep dialing `http://kubecoder-controller:8080` and are
unaware of the hop; nothing outside the pod addresses the controller container directly. The
`nginx.webathome.org/target-port: "8080"` annotation on that Service names the *Service* port, not a
container port, so it is unaffected. The container inventory around the ingress is
[controller-pod-containers.md](controller-pod-containers.md).

Routing is all it does: `controller/ingress/nginx.conf` plus the verbatim
`controller/ingress/snippets/proxy.conf` declare no `root`, no `try_files`, no asset caching and no
security headers — those would be stamped onto the controller's JSON responses too. Both it and the
manual sidecar's `manual/nginx.conf` are the `pvginkel/DesignAssistant` frontend nginx minus its SPA
half, plus the two deviations below; each deviation carries its rationale at the line it sits on,
because that is where someone stands when they are tempted to restore the reference.

## Five locations, one door

| Location | Goes to |
| --- | --- |
| `/help/` | `http://127.0.0.1:8081/help/` — the manual sidecar |
| `= /help` | a `301` to `/help/` |
| `/desktop/` | `http://127.0.0.1:8081/desktop/` — the same sidecar, a second route to it |
| `= /health` | the ingress's own probe target, answered here |
| `/` | `http://127.0.0.1:8080` — the controller, URI untouched |

The catch-all carries the whole REST surface, `/healthz`, `/readyz`, FastAPI's `/docs`, the two SSE
routes and the tunnel's `vscode://` `307`. Two settings in the proxy snippet are what keep the last
two working: `proxy_buffering off` lets the event stream flow rather than pool
([api-boundary.md](../../controller/docs/architecture/api-boundary.md)), and `proxy_redirect off`
leaves an upstream `Location` unrewritten
([redirect-routes.md](../../controller/docs/architecture/redirect-routes.md)).

Nothing is split off onto a second Service port for browser traffic: one door is one place to add
routing, and the controller's own probes stay on `/healthz` and `/readyz`, which the kubelet hits on
the container port directly rather than through here.

`/desktop/` is where the **desktop VS Code extension's** packaged VSIX and its version manifest are
published — two static files baked into the manual image beside the site, so a second path rather
than a second container
([vscode-desktop/docs/packaging.md](../../vscode-desktop/docs/packaging.md)). It gets no bare-path
`301` and no autoindex: those two paths are the whole surface and the extension addresses both by
name.

TLS is terminated upstream by the central home nginx, which forwards plain http. The forwarded-header
maps preserve an already-set `X-Forwarded-Proto` instead of overwriting it with `$scheme`, which is
always `http` inside this pod.

## The `/help` prefix is preserved, not stripped

`location /help/` proxies to `http://127.0.0.1:8081/help/` — the trailing `/help/` on the
`proxy_pass` keeps the public prefix on the request, and the manual container serves the built site
*under* `/help/` rather than at its root. `/desktop/` is preserved for the same reason: those files
sit under that prefix in the sidecar's nginx root too.

That is what keeps redirects honest. MkDocs uses directory URLs, so `GET /help/config` draws a `301`
from the manual's own nginx. Stripped, that container would only ever see `/config` and — under
`proxy_set_header Host $http_host` — would send the browser to `/config/`, which falls through the
catch-all into the controller as a 404. Preserved, the redirect is `/help/config/`.

## Both nginx configs turn `absolute_redirect` off

Deviation #1, needed in **both** configs, because the directive governs only the redirects the
container it sits in generates — and each generates its own: the manual emits the directory `301`s
above, the ingress emits the bare-path `= /help` → `/help/`.

Left at nginx's default (with `port_in_redirect`), nginx rewrites any `Location` starting with `/`
into `$scheme://$http_host:<listening port><path>`. Both containers speak plain http behind the
TLS-offloading edge, so the scheme is downgraded — and the port appended is a **pod-internal
container port**. The ingress's redirect would go out as `http://kubecoder.home:8090/help/`: 8090 is
not published by the Service and is unknown to the central nginx, making bare `/help` — the form a
human types — a dead end that the edge cannot repair, since its own `proxy_pass` upstream is the
Service on 8080 and does not prefix-match. Off, both redirects go out relative and the browser
resolves them against the origin it actually used.

The manual's directory `301`s cross the ingress untouched: nginx does not rewrite a *relative
upstream* `Location`, and the snippet sets `proxy_redirect off` regardless.

## The timeout ladder

The ingress's `location /` sets `proxy_read_timeout` and `proxy_send_timeout` to **3900s** — 65
minutes (deviation #2). Two request classes hold this location open, and each has a ladder of its
own — the adapter gives a held call a **separate** client, so the run verbs' ceiling never bounds a
wait. Within a class every hop is looser than the one it wraps, so the innermost bound is the one
that fires and the error stays attributable:

| Hop | Ceiling | Bounds |
| --- | --- | --- |
| worker run | unbounded — no worker-side run bound | a project command |
| controller → worker | 600s (`PROJECT_COMMAND_TIMEOUT`, `controller/src/kubecoder_controller/context.py`) | a project command |
| MCP adapter → controller Service | 630s (`PROJECT_COMMAND_TIMEOUT`, `mcp-server/src/kubecoder_mcp/controller_client.py`) | a project command |
| ① `wait=ready\|settled` | 3600s (`MAX_WAIT_MS`, `controller/src/kubecoder_controller/env_wait.py`) — an over-long ask is clamped there, not refused | a held lifecycle call |
| MCP adapter → controller Service | 3960s (`ENV_WAIT_TIMEOUT`, `mcp-server/src/kubecoder_mcp/controller_client.py`) | a held lifecycle call |
| ingress `location /` | **3900s** — never the binding ceiling for either | both |

Without it nginx's 60s default applies. Two request classes hold this connection **idle** — nothing
on the wire until one buffered JSON body — for far longer than that. `POST
/environments/{envId}/projects/{verb}` runs `kc project setup|build|test|lint` in the env pod for
that command's whole runtime, so every project command running longer than a minute (a cold setup,
any real test suite) would 504 here with the build still running in the pod. A lifecycle call
carrying `wait=ready|settled` ([controller-api.md](../api/controller-api.md)) is held by the
controller until the environment is up, for up to the hour it caps that wait at — which is the hop's
own ceiling, five minutes clear of that cap so the controller's answer, not this proxy, is what a
long wait meets. Neither SSE route is at risk either way: the session-response passthrough
carries the worker's own 20s heartbeat, and the controller's
[pushed environment state](../../controller/docs/surfaces/env-state-stream.md) writes a keepalive of
its own on the same interval. The setting is
scoped to `location /` on purpose — the two sidecar routes serve static files and keep the default.

`nginx -t`, which both image builds run and which is the only automated check these configs get,
passes a 60s-default config happily and cannot see either deviation. The gate for both is review and
the deployment tail against prd.
