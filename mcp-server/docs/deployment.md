# Packaging and deployment

The adapter ships as its own image and its own Deployment. It is the bot's twin here too: unpinned,
stateless, no RBAC, no storage — nothing about it wants the dedicated node the env pods need.

## The image

`mcp-server/Dockerfile` builds `kubecoder-mcp`, one stage on the upstream `python:3.14-slim` image
with a pinned `uv` copied in from its own published image. Two things about it constrain edits:

- **The build context is the workspace root**, not `mcp-server/`. The adapter is a uv workspace
  member that imports `kubecoder-contracts` from a sibling path, so a context rooted at
  `mcp-server/` could not resolve it. CI passes `.` as the context with `mcp-server/Dockerfile` as
  the file.
- **`uv sync --frozen --package kubecoder-mcp --no-dev --no-editable`** installs only this member's
  closure from the one shared `uv.lock`. `--frozen` means a dependency change that has not been
  locked fails the build rather than silently resolving something new.

The wheel also carries the KubeCoder logo the adapter serves on its
[public face](transport.md#the-public-face). It is committed **once**, at the repo root
(`assets/kubecoder.png`), and reaches the package through a committed relative symlink at
`mcp-server/src/kubecoder_mcp/assets/kubecoder.png`: the wheel target dereferences the link, and
because an sdist cannot carry a link that escapes its own root, `pyproject.toml` excludes that
directory from the sdist and force-includes the real file at the same path. `branding.py` reads the
bytes through `importlib.resources` rather than a path relative to the repo root — the one read that
resolves identically in the wheel-installed image and in the editable workspace install the suite
runs against — and it reads them at **import**, so packaging that did not deliver the file is a
container that will not start rather than a 500 on the first request.

The entrypoint is `tini` and the command is the `kubecoder-mcp` console script, which is
`kubecoder_mcp.main:main`. The container listens on 8080.

CI builds the image in its own stage and the prd pipeline retags it, alongside the other deployables
— see [deploy-operations.md](../../docs/operations/deploy-operations.md).

## In the cluster

The chart lives in `/work/HelmCharts/charts/kubecoder/` (`mcp-deployment.yaml`, `mcp-service.yaml`,
`mcp-public-service.yaml`). Its adapter-specific shape:

- **A Deployment, an intranet Service, and optionally a second one that is internet-reachable.**
  `kubecoder-mcp` is the ClusterIP the in-cluster consumer dials, and it stays unannotated whatever a
  stage configures. A stage that sets `service.mcpPublic.serverName` gets `kubecoder-mcp-public`
  beside it — the same pod, port 80 onto the container's 8080, carrying the `nginx.webathome.org`
  `server-name` and `is-public` annotations and an optional `dns.webathome.org/hostname`. It has to
  be a second Service rather than annotations on the first, because `is-public` is one flag per
  Service; and none of those annotations is path-scoped, so the hostname fronts everything the
  adapter serves. Exposure is not the boundary either way — the [north gate](authorization.md) is.
- **RollingUpdate, unlike the controller and the bot.** Those two roll under `Recreate` because they
  are single writers (D141, [deploy-operations.md](../../docs/operations/deploy-operations.md)); the
  adapter serves inbound only and holds no exclusive lock, so a momentary second replica races
  nothing and it keeps the default.
- **A bounded shutdown drain.** uvicorn's graceful shutdown waits for every open connection to
  close, and a client's held-open `GET /mcp` stream never closes from this end, so unbounded it keeps
  a signalled pod up until Kubernetes kills it, on every deploy. `main.py` bounds the drain at
  `GRACEFUL_SHUTDOWN_TIMEOUT = 10s` (`timeout_graceful_shutdown`), the controller's value
  ([startup-and-daemons.md](../../controller/docs/architecture/startup-and-daemons.md#shutdown)),
  inside the pod's termination grace — the chart sets none, so Kubernetes' 30s default. The stream
  carries nothing on this [polling-only surface](transport.md#two-switches-both-deliberate), so
  cutting it loses nothing.
- **Unpinned.** No taint toleration and no storage anchor, so it schedules anywhere (D039). It talks
  to the controller over in-namespace Service DNS with `enableServiceLinks: false` (D105).
- **HTTP probes, the pair the controller and the bot carry.** Readiness on `/readyz`, liveness on
  `/healthz`, both `httpGet` against the serving port. The adapter answers
  [both paths](transport.md#the-two-probes) without a credential under every gate, so no probe needs
  a token and neither is aimed at the gated `/mcp`, which would 401 and leave the pod forever
  unready. Neither probe reaches the controller, so a control-plane roll never drops the adapter out
  of its Service. There is no `startupProbe` either, unlike the controller's: the adapter prefetches
  nothing at boot ([authorization](authorization.md)), so it serves the moment uvicorn binds.

Chart and image roll together with the rest of KubeCoder; the adapter has no independent release.

## What an authorization server owes the north leg

The five OIDC values ([configuration](configuration.md)) point the adapter at an authorization
server it otherwise knows nothing about, so what makes the pairing work is set on that side.
Whichever product serves it, the deployment owes the adapter:

- **JWT access tokens signed with an asymmetric algorithm** (an `RS*`, `PS*` or `ES*`) whose header
  carries the `kid` of a key published in the JWK set at the configured key-set URL.
- **`aud` bound to the configured audience on every token issued for the client**, server-side. An
  authorization server that ignores the RFC 8707 `resource` parameter gives the client no way to ask
  for it, so bind it to the client itself or to the scope below.
- **The scope `KUBECODER_MCP_OIDC_SCOPE` names — created on that server, assigned to the client,
  and echoed in the token's `scope` claim.** It is the resource's one supported scope, so a token
  that does not carry it is refused ([authorization](authorization.md)).
- **A registered client the MCP client can complete a flow against**, carrying that client's own
  redirect URI. Registering it is the deployment's business; the adapter never sees it.
- **The `sub` of each principal to admit**, listed in `KUBECODER_MCP_ALLOWED_SUBJECTS`.

The audience and `KUBECODER_MCP_PUBLIC_URL` are conventionally the same string — the with-path URL
the client dials, which is also the resource that audience identifies.
