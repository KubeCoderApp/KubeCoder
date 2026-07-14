# Repository layout

KubeCoder is one repository holding three deployables plus a shared contracts package (D008). They are
one product sharing three wire contracts, so co-locating them versions the contract models together
and keeps the controller, bot, and worker in agreement.

## The uv workspace — and what's outside it

The Python side is a single **uv workspace** (Python 3.13):

- `controller/` — the FastAPI control plane (`kubecoder` project)
- `bot/` — the Telegram adapter (`kubecoder-bot` project)
- `packages/kubecoder-contracts/` — the shared Pydantic wire models, a workspace dependency of both

Lint, format, and type config are set **once at the workspace root** and apply to every member; run
`uv run ruff check .` from the root.

The **worker is not in the uv workspace** — it is a standalone **Go** module (`worker/`). It consumes
the contracts not as a Python import but as a Go projection generated from the Pydantic models; that
codegen and its drift gate are documented in the
[contracts go-codegen doc](../../packages/kubecoder-contracts/docs/go-codegen.md). The
**vscode-extension** is likewise its own Node project, outside the uv workspace.

## Build & deploy

CI builds **one image per deployable** with kaniko, mirroring the per-deployable Jenkinsfile layout
of the operator's other projects (D053). Two of the images it builds are **not** apps and have no
uv-workspace member behind them:

- `kubecoder-manual` — nginx over the [operator manual](operator-manual.md)'s MkDocs build
  (`manual/`). Its toolchain is the `manual` **dependency group** in the root `pyproject.toml`, not
  a workspace member: the manual is not a Python package, and a member would drag mkdocs into
  `uv sync --all-packages` and into pytest's `testpaths` for no benefit. The group is still resolved
  in the **one shared `uv.lock`**, though — uv pins a single version per package for the whole
  workspace, so a docs-only dependency can move a version every app image gets (adding mkdocs pulled
  `markdown-it-py` back from 4.x to 3.x). It is not isolation, only separation: a group that will
  not co-resolve with the apps is a lock conflict, not a private environment.
- `kubecoder-ingress` — the controller pod's pure-routing nginx front door
  (`controller/Dockerfile.ingress`; see [controller-ingress.md](../platform/controller-ingress.md)).
  It carries config files only, no application code.

Both ride in the controller's pod as sidecars, so both must exist in the registry before the chart
is rolled. Chart deployment is a separate, deliberate step — building an image does not by itself
roll the release. The deploy paths are described in the root `CLAUDE.md`.
