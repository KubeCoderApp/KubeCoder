# Repository layout

One repository holds every KubeCoder component plus the shared contracts package (D008). They are
one product across two wire contracts, so co-locating them versions the contract models together
with the code on both sides of every hop. The directory shape is **one directory per deployable**
(D037). What each component *is* — [topology.md](../architecture/topology.md).

## The uv workspace

The Python side is a single **uv workspace** (`requires-python = ">=3.13"`). The root
`pyproject.toml` is `package = false`: it coordinates members and owns the shared tool config, and is
not itself installable. `members = ["packages/*", "controller", "bot", "mcp-server", "tunnel-reclaim"]`
resolves to five:

| Member | Distribution | What it is |
| --- | --- | --- |
| `packages/kubecoder-contracts/` | `kubecoder-contracts` | the shared Pydantic wire models — the only entry under `packages/` |
| `controller/` | `kubecoder-controller` | the FastAPI control plane |
| `bot/` | `kubecoder-bot` | the Telegram adapter |
| `mcp-server/` | `kubecoder-mcp` | the north-facing MCP adapter (D151) |
| `tunnel-reclaim/` | `kubecoder-tunnel-reclaim` | the controller pod's dev-tunnel reclaim actuator |

The controller, the bot and the MCP adapter take contracts as a **workspace source**
(`[tool.uv.sources] kubecoder-contracts = { workspace = true }`), so a model edit is live in all three
with no publish step. tunnel-reclaim takes no contracts dependency: its one caller is the controller,
over pod loopback, and that exchange is no wire contract.

Because the root is `package = false`, a bare `uv sync` installs only the root `dev` group and **none
of the members**. Install the real environment with **`uv sync --all-packages --frozen`** — what CI's
`Lint` stage runs before `uv run --no-sync ruff check .` and `uv run --no-sync ruff format --check .`,
and what `Test root`'s `uv run --no-sync pytest -n 4` then runs in.

## What is outside the workspace

- **`worker/`** — a standalone **Go** module (`github.com/KubeCoderApp/KubeCoder/worker`, Go 1.26).
  It consumes the contracts not as a Python import but as a generated Go projection; that codegen and
  its CI drift gate are [go-codegen.md](../../packages/kubecoder-contracts/docs/go-codegen.md) (D067).
- **`vscode-extension/`** and **`vscode-desktop/`** — the in-pod extension and the desktop one, two
  independent Node projects with a lockfile and a `node_modules` each, sharing neither and in no npm
  workspace. Both are TypeScript compiled by `tsc`
  ([compile.md](../../vscode-extension/docs/compile.md),
  [vscode-desktop/docs/testing.md](../../vscode-desktop/docs/testing.md)). Like the worker, both take
  the contracts as a generated, drift-gated projection rather than an import — one projection,
  committed byte-identically under `vscode-extension/contracts/` and `vscode-desktop/contracts/`
  ([typescript-codegen.md](../../packages/kubecoder-contracts/docs/typescript-codegen.md), D223).
- **`manual/`** — not a Python package at all. Its MkDocs toolchain is the `manual` **dependency
  group** in the root `pyproject.toml`; a workspace member would drag mkdocs into
  `uv sync --all-packages` for no benefit. It is outside the default groups, so no app venv and no CI
  validate run installs it — the manual image installs it alone with
  `uv sync --frozen --only-group manual`. `testpaths` does name one path under it, `manual/tests`:
  the suite that executes the image's entrypoint script needs pytest and nothing else
  ([operator-manual.md](operator-manual.md)). It is still resolved in the **one shared `uv.lock`**,
  though, and uv pins a single version per package across the whole tree — groups included — so a
  docs-only dependency's ceiling can move a version every app image gets. Separation, not isolation:
  a group that will not co-resolve with the apps is a lock conflict, not a private environment.
- **`tools/`** — repo-root tooling: the contracts codegen and the root `run_tests.py` sweep. Not
  a member either, but `pythonpath = ["."]` puts the workspace root on `sys.path`
  and `testpaths` names the codegen's suite, so one `uv run pytest` covers it alongside
  `packages`, `controller`, `bot`, `mcp-server` and `tunnel-reclaim`. No image build names a path
  inside it — the app images take the workspace root whole — so a file moved here breaks an import
  and nothing else.
- **`assets/`** — the repo's one committed copy of the logo, `kubecoder.png`. Nothing imports it and
  it is on no package path, yet two builds elsewhere in the tree reach it, each through a committed
  relative symlink rather than a second copy: `manual/docs/assets/kubecoder.png`, which MkDocs copies
  into the site, and `mcp-server/src/kubecoder_mcp/assets/kubecoder.png`, because the adapter serves
  the image and so has to ship it inside its distribution. The wheel target takes
  `src/kubecoder_mcp` whole and packages the bytes the link points at; an sdist cannot carry a link
  escaping its own root, so `mcp-server/pyproject.toml` excludes that path from the sdist and
  force-includes `../assets/kubecoder.png` at the same place. The adapter reads it through
  `importlib.resources`, never a path relative to the repo root, so the editable workspace install
  the suite runs against and the wheel-installed image resolve it identically. This is the one path
  outside `tools/` where moving a file breaks a build rather than an import.

## Shared config is set once, at the root

There is no per-member ruff or pytest section to keep in sync:

- **ruff** — `target-version = "py313"`, `line-length = 100`,
  `select = ["E","W","F","I","B","C4","UP"]`, an isort `known-first-party` naming all five import
  packages, and a `[tool.ruff.format]` section carrying no keys of its own. Run both from the root:
  `uv run ruff check .` and `uv run ruff format --check .`.
- **pytest** — `--import-mode=importlib`, so identically-named test modules (`test_health.py`) coexist
  across the per-app test dirs without `__init__.py` shims; plus `-q --tb=short` as the token-lean
  default for agent sessions — pass `-v` / `--tb=long` explicitly when more is wanted.

**`ruff format` owns wrapping and layout (D240).** It runs over the whole Python tree at ruff's own
defaults under the `line-length` above, and `ruff format --check .` is a gate everywhere
`ruff check .` is — the root project's `lint:`, CI's `Lint` stage
([ci-gates.md](../operations/ci-gates.md)) and the six Python `tools/run_tests.py` scripts, the
root sweep plus one per workspace member — so layout drift reds a build instead of accumulating.
Those scripts name the two ruff gates separately, so a red says which of them failed. Neither gate
rewrites anything; `ruff format .` is the fix. The empty `[tool.ruff.format]` section is stated
rather than left absent, so the config records that the tree is machine-formatted rather than
leaving that to be inferred from silence.

A layout worth keeping is pinned **in the source**, not defended by hand-wrapping the formatter
around: `# fmt: off` / `# fmt: on` bracket a block, `# fmt: skip` holds one line. The repo's single
use is the PEM literal in `tools/contracts_codegen/__main__.py`, whose three strings are laid out to
read as the key they stand in for.

## One image per deployable

CI builds **ten images** with kaniko, one stage each. Nine are deployables, one per app as D053
has it, and six of those have a workspace member, the Go module or the in-pod extension subproject
behind them:

| Image | Dockerfile | Ships as |
| --- | --- | --- |
| `kubecoder-controller` | `controller/Dockerfile` | the `kubecoder-controller` Deployment's main container |
| `kubecoder-bot` | `bot/Dockerfile` | the `kubecoder-bot` Deployment |
| `kubecoder-mcp` | `mcp-server/Dockerfile` | the `kubecoder-mcp` Deployment |
| `kubecoder-tunnel-reclaim` | `tunnel-reclaim/Dockerfile` | the controller pod's `tunnel-reclaim` sidecar ([controller-pod-containers.md](../platform/controller-pod-containers.md)) |
| `kubecoder-worker` | `worker/Dockerfile` | **not** a Deployment — a read-only ImageVolume mounted into every env pod ([worker-delivery.md](../../controller/docs/kubernetes/worker-delivery.md), D121) |
| `kubecoder-vsix` | `vscode-extension/Dockerfile` | likewise an ImageVolume, carrying the packaged extension and nothing else, on the dev container only |

The four that install a workspace member — controller, bot, mcp, tunnel-reclaim — build on the
upstream `python` image, as does the manual image's build stage, and each copies `uv` in from its own
published image because that base carries none. What both references are pinned at is
[pipeline-dependencies.md](../operations/pipeline-dependencies.md).

Three carry no application code and no workspace member:

- **`kubecoder-manual`** — nginx over the MkDocs build of `manual/`, whose `--strict` gate is
  [operator-manual.md](operator-manual.md). It carries a second payload: the desktop extension's
  packaged VSIX and its version manifest, staged into `vscode-desktop/build/` by that subproject's
  packaging script, which the container publishes on a path of their own beside the site
  ([vscode-desktop/docs/packaging.md](../../vscode-desktop/docs/packaging.md)). So this image, like
  `kubecoder-vsix`, hard-fails at its `COPY` on a build with no prior packaging run.
- **`kubecoder-ingress`** — the controller pod's pure-routing nginx front door
  (`controller/Dockerfile.ingress`), config files only; see
  [controller-ingress.md](../platform/controller-ingress.md).
- **`kubecoder-samba`** — the Samba server behind an environment's `/work` share
  (`samba/Dockerfile`), which the controller composes into every env pod where the deployment
  switches it on ([samba-work-share.md](../platform/samba-work-share.md)).

The manual and the ingress ride *in* the controller's pod as sidecars, so both must be in the
registry before the chart rolls, as must that pod's fourth container, tunnel-reclaim. The env-pod
dev image and the toolchain images are **not** built here: they are the image repository's.

The **vscode-extension**'s image is packaged in two steps by two subprojects: CI runs
`worker/scripts/package-extension.sh` (versioned from the build number) to stage a VSIX under
`worker/build/` — the compile runs inside that step, because `vsce` fires the manifest's
`vscode:prepublish` hook — and `vscode-extension/Dockerfile` then `COPY`s that staged file to the
image root.
The two live in different subprojects — the packaging script under `worker/`, the Dockerfile beside
the extension source — so a build with no prior packaging run hard-fails at the `COPY`.

The **vscode-desktop** extension follows the same two-step shape into a different image: its own
`vscode-desktop/scripts/package-extension.sh` stages a VSIX and a version manifest under
`vscode-desktop/build/`, and `manual/Dockerfile` `COPY`s that whole directory into the manual
image. **Both packaging stages must run before the image that consumes them**, and a Jenkins
workspace persists between builds, so packaging afterwards would publish the previous build's
artifact rather than failing.

Building an image does not by itself roll a release: a deployment moves when its chart values name
the new build's tags.

## The tenth image is not a deployable

`kubecoder-claude-shim` (`worker/Dockerfile.claude-shim`) is built alongside the nine and ships
nothing the product runs (D244). It is a `FROM scratch` ImageVolume built out of the **same** Go
module as `kubecoder-worker` — a second `package main` in it — carrying the stand-in
`claude` the worker's own suite drives, laid out so the image root is a home directory's `.local`
([worker/docs/claude-shim/image.md](../../worker/docs/claude-shim/image.md)). No chart deploys it,
so Build-Main pins it nowhere, and a promotion, which retags only the pins, never carries it: a
build publishes all ten images under `dev-*` tags and pins nine.
