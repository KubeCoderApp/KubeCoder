# Packaging the .vsix

How this subproject becomes a `.vsix`, and where the boundary sits between this scope and the
worker's. The build rules and the ship image's `Dockerfile` are owned here; what happens to the
artifact once it is packaged — staging, distribution into the pod, resolution, install — is the
**worker's**, documented in
[`worker/docs/vscode-extension.md`](../../worker/docs/vscode-extension.md). Do not restate it here.

## Building

```bash
npm ci            # install the three devDependencies from the committed lockfile
npm run package   # vsce package -> kubecoder-session-restore-<version>.vsix
```

`npm run package` is the local, hand-run form. **CI does not call it** — it runs the worker's
`scripts/package-extension.sh`, which does the `npm ci` and drives `vsce` itself so there is a single
producer. That script is the only thing the image build reads from. CI installs these
devDependencies twice, deliberately: the contracts drift-gate stage does its own `npm ci` for the
typecheck, and the packaging stage installs only when it packages, keeping its suite install-free
([ci-gates.md](../../docs/operations/ci-gates.md)).

**A built `.vsix` is never committed.** `.gitignore` lists `*.vsix`, and the artifact is a build
output with no source value: the source is this subproject.

## The version field

`package.json` pins `version` at `0.0.1`, and that value is deliberately never bumped by hand. CI
packages with an explicit `0.0.<build-number>` plus `--no-update-package-json` /
`--no-git-tag-version`, so the committed manifest stays clean while every image carries a distinct
version.

That distinctness is what drives the tunnel-side install: VS Code's extension scanner is
authoritative and version-keyed, so a new build number is an upgrade and a repeat install of the
same version is a no-op. The Remote-SSH path cannot lean on that, because it installs with
`--force`; it carries an idempotency gate of its own, a per-server stamp of the vsix's sha256
(`worker/docs/vscode-extension.md`).

## Packaging rules

- **Zero runtime dependencies.** Only the host-provided `vscode` module is available at runtime; do
  not add one. This is also what lets `npm test` run with no install step
  ([testing.md](testing.md)).
- **`devDependencies` are exactly** `@vscode/vsce` (packaging), `@types/vscode` (editor types) and
  `typescript` (the contracts typecheck). `@types/vscode` is pinned to the `engines.vscode` floor as
  `~1.93` — **not** a floating `^` that would resolve up to the deployed server version. No gate
  reads it: the extension's own JavaScript is typechecked by nothing (no `jsconfig.json`, no
  `// @ts-check`), and the one `tsc` run here sets `types: []` so it cannot load `@types` at all. The
  pin's whole effect is on what an **editor's** language service resolves — it shows the author the
  API surface the extension actually declares support for. **When the floor moves, the pin moves
  with it.**
- **`typescript` is pinned `~5.9.3`**, so a major move is a decision rather than a resolution. It
  earns its place for one check and no more: `npm run typecheck` is `tsc --noEmit` over the generated
  wire-contract declarations in `contracts/`, the local half of the repo's contracts drift gate
  ([typescript-codegen.md](../../packages/kubecoder-contracts/docs/typescript-codegen.md)).
- The floor is `^1.93.0` because of the `registerWindowTitleVariable` workbench command, which first
  shipped in VS Code 1.93.0 ([window-title.md](window-title.md)).
- `package.json` and `package-lock.json` are committed so CI can `npm ci`.
- `.vscodeignore` keeps the artifact to just the shipped code: it excludes `test/`, `docs/`,
  `contracts/` (generated declarations, imported by nothing at runtime), `CLAUDE.md`, both ignore
  files, `package-lock.json`, the `Dockerfile` that builds the ship image, and any stray `*.vsix`.

## Where the engine floor binds, and why it is free to raise (D189)

`engines.vscode` is evaluated against the **env pod's VS Code Remote server**, never the operator's
local editor: the extension is `extensionKind: ["workspace"]` ([conventions.md](conventions.md)) and
the worker installs it into the server, which preloads it.

That server is not something the operator picks — with one caveat that arrived with Remote-SSH,
where the *client* downloads the server and so its version follows the operator's local VS Code
rather than the env image. On the tunnel path the env image fetches the `latest` stable VS Code
CLI at build time and the CLI downloads the server matching its own commit, so a rebuilt image
tracks current stable — an env on the 2026-07 image reports `Visual Studio Code Tunnel v1.129.1`,
some 36 minor versions above the floor. **KubeCoder therefore assumes the server is latest or
latest-1 and does not defend the floor**: no runtime version check, no operator-facing warning, and
nothing in the manual. Raising the floor to reach a newer VS Code API is a free move, bounded only
by that assumption.

What a below-floor server would do to the install — reject the vsix, or install it and never
activate it — is deliberately unmeasured. Reaching that state needs an image old enough that the
assumption is already broken, and the answer would change no behaviour on either branch.

## How the artifact reaches an env pod

One line per hop, so the shape is visible without opening the worker docs; the mechanics of each hop
belong to the scopes named:

1. CI packages the extension to a gitignored staging path under `worker/`, before the ship image
   builds. A build with no prior packaging run hard-fails at the image `COPY`.
2. `Dockerfile` here builds a `scratch` ship image of its own whose root holds the `.vsix` and
   nothing else — there is no Go embed and nothing is written at runtime.
3. The controller mounts that image into the env pod as a read-only **ImageVolume** at
   `/opt/kubecoder/share`, on the **dev container only** (D121,
   `controller/docs/kubernetes/worker-delivery.md`). Tool sidecars do not get it.
4. The worker resolves the file relative to its own executable and installs it into every VS Code
   server that appears (D095) — over the tunnel by passing `--install-extension` on the `code
   tunnel` argv, and over Remote-SSH by polling `~/.vscode-server` and running each server's own
   `code-server --install-extension … --force`.

The worker binaries arrive on a *separate* ImageVolume, mounted as the sibling `/opt/kubecoder/bin`,
which is why the extension can launch `kc` as a bare `PATH` name
([panel-lifecycle.md](panel-lifecycle.md)).
