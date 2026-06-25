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

CI builds **one image per deployable** (controller, worker, bot) with kaniko, mirroring the
per-deployable Jenkinsfile layout of the operator's other projects (D053). Chart deployment is a
separate, deliberate step — building an image does not by itself roll the release. The deploy paths
are described in the root `CLAUDE.md`.
