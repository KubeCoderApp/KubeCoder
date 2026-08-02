# Packaging and deployment

The adapter ships as its own image and its own Deployment. It is the bot's twin here too: unpinned,
stateless, no RBAC, no storage — nothing about it wants the dedicated node the env pods need.

## The image

`mcp-server/Dockerfile` builds `kubecoder-mcp`, one stage on the shared Python base. Two things about
it constrain edits:

- **The build context is the workspace root**, not `mcp-server/`. The adapter is a uv workspace
  member that imports `kubecoder-contracts` from a sibling path, so a context rooted at
  `mcp-server/` could not resolve it. CI passes `.` as the context with `mcp-server/Dockerfile` as
  the file.
- **`uv sync --frozen --package kubecoder-mcp --no-dev --no-editable`** installs only this member's
  closure from the one shared `uv.lock`. `--frozen` means a dependency change that has not been
  locked fails the build rather than silently resolving something new.

The entrypoint is `tini` and the command is the `kubecoder-mcp` console script, which is
`kubecoder_mcp.main:main`. The container listens on 8080.

CI builds the image in its own stage and the prd pipeline retags it, alongside the other deployables
— see [deploy-operations.md](../../docs/operations/deploy-operations.md).

## In the cluster

The chart lives in `/work/HelmCharts/charts/kubecoder/` (`mcp-deployment.yaml`, `mcp-service.yaml`).
Its adapter-specific shape:

- **A Deployment plus a ClusterIP Service.** The Service is in-cluster only — no nginx front door,
  no external ingress — because the client is another pod in the namespace. External exposure is not
  the boundary; the [inbound bearer](authorization.md) is.
- **RollingUpdate, unlike the controller and the bot.** Those two roll under `Recreate` because they
  are single writers (D141, [deploy-operations.md](../../docs/operations/deploy-operations.md)); the
  adapter serves inbound only and holds no exclusive lock, so a momentary second replica races
  nothing and it keeps the default.
- **Unpinned.** No taint toleration and no storage anchor, so it schedules anywhere (D039). It talks
  to the controller over in-namespace Service DNS with `enableServiceLinks: false` (D105).
- **TCP-socket probes, not HTTP.** The adapter serves only `/mcp`, and the bearer gate covers every
  path, so there is no unauthenticated URL to probe — an `httpGet` probe would get a 401 and the pod
  would never become ready. A TCP probe proves uvicorn is bound, which is what readiness here
  actually means. Adding an exempt health path would be a change to the
  [transport's](transport.md) "no unauthenticated path" property, not just a convenience.

Chart and image roll together with the rest of KubeCoder; the adapter has no independent release.
