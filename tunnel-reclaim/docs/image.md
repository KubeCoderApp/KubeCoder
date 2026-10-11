# The image

`tunnel-reclaim/Dockerfile` builds `kubecoder-tunnel-reclaim`, one stage on the upstream
`python:3.14-slim` image with a pinned `uv` copied in from its own published image, the shape of the
repo's other Python images
([pipeline-dependencies.md](../../docs/operations/pipeline-dependencies.md)).

- **The build context is the workspace root**, as for every image here, and
  **`uv sync --frozen --package kubecoder-tunnel-reclaim --no-dev --no-editable`** installs only this
  member's closure from the one shared `uv.lock`. A dependency change that has not been locked fails
  the build.
- **The `code` CLI is fetched at build**, unpinned: the latest stable `cli-linux-x64` build from
  `update.code.visualstudio.com`, unpacked into `/usr/local/bin`, and `code --version` fails the
  build if it does not run. The dev-tunnel server it drives needs glibc, so the base stays a Debian
  one, never a musl or scratch image.
- **`tini` is PID 1** and the command is the `kubecoder-tunnel-reclaim` console script,
  `kubecoder_tunnel_reclaim.main:main`. `PYTHONUNBUFFERED` is set because the process logs to
  stdout.

`KubeCoder/Build-Main` builds the image in its own stage on every build, pushes `dev-<n>` and
`dev-latest`, and pins it as a whole reference in both stage files beside the other deployables;
`KubeCoder/Promote-PRD` retags it for prd
([deploy-operations.md](../../docs/operations/deploy-operations.md)). A rebuild therefore picks up
whatever `code` CLI is current at that build.
