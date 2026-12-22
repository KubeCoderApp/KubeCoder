# Packaging the .vsix

How this subproject becomes a `.vsix`, and where the boundary sits between this scope and the
worker's. The build rules and the ship image's `Dockerfile` are owned here; what happens to the
artifact once it is packaged — staging, distribution into the pod, resolution, install — is the
**worker's**, documented in
[`worker/docs/vscode-extension.md`](../../worker/docs/vscode-extension.md). Do not restate it here.

## Building

```bash
npm ci            # install the four devDependencies from the committed lockfile
npm run package   # vsce package -> kubecoder-session-restore-<version>.vsix
```

`npm run package` is the local, hand-run form. **CI does not call it** — it runs the worker's
`scripts/package-extension.sh`, which does the `npm ci` and drives `vsce` itself so there is a single
producer. That script is the only thing the image build reads from, and the compile happens inside
it: `vsce` fires the manifest's `vscode:prepublish` hook ([compile.md](compile.md)), so the script
needs to know nothing about `tsc`. CI installs these devDependencies twice, deliberately: the
contracts drift-gate stage does its own `npm ci`, which is also what puts `tsc` in the pod workspace
for the stage that compiles and tests the subproject, and `package-extension.sh` installs again in
the container it packages from ([ci-gates.md](../../docs/operations/ci-gates.md)).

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
`--force` — and needs no idempotency gate of its own, because it runs at most once per pod
(`worker/docs/vscode-extension.md`).

## Packaging rules

- **Zero runtime dependencies.** Only the host-provided `vscode` module is available at runtime; do
  not add one. The compiled tree is the whole of what ships.
- **`devDependencies` are exactly** `@vscode/vsce` (packaging), `typescript` (the compiler) and the
  two type packages the compile names, `@types/vscode` and `@types/node`. `typescript` is pinned
  `~5.9.3`, so a major move is a decision rather than a resolution.
- **`@types/vscode` is pinned to the `engines.vscode` floor** as `~1.125` — **not** a floating `^`
  that would resolve up to the deployed server version. The pin binds the compiler: the API surface
  the sources may reach for is the one the declared floor guarantees, so an editor and a build both
  refuse a member that arrived later. **When the floor moves, the pin moves with it.**
- `package.json` and `package-lock.json` are committed so CI can `npm ci`.
- `.vscodeignore` keeps the artifact to the compiled tree: it excludes the `.ts` sources and `lib/`,
  `test/` and its compiled half `out/test/`, `tsconfig.json`, `docs/`, `contracts/` (generated
  declarations, imported by nothing at runtime), `CLAUDE.md`, both ignore files,
  `package-lock.json`, the `Dockerfile` that builds the ship image, and any stray `*.vsix`.

## Where the engine floor binds, and why it is free to raise (D189)

`engines.vscode` is evaluated against the **env pod's VS Code Remote server**, never the operator's
local editor: the extension is `extensionKind: ["workspace"]` ([conventions.md](conventions.md)) and
the worker installs it into the server, which preloads it.

That server is not something the operator picks — with one caveat that arrived with Remote-SSH,
where the *client* downloads the server and so its version follows the operator's local VS Code
rather than the env image. On the tunnel path the env image fetches the `latest` stable VS Code
CLI at build time and the CLI downloads the server matching its own commit, so a rebuilt image
tracks current stable — the CLI on a 2026-08 image reports `code 1.134.0`, nine minors above the
floor. **KubeCoder therefore assumes the server is latest or latest-1 and does not defend the
floor**: no runtime version check, no operator-facing warning, and nothing in the manual. Raising
the floor to reach a newer VS Code API is a free move, bounded only by that assumption.

**Why the floor sits at `^1.125.0`.** Not because of an API: the floor's API-driven lower limit is
the `registerWindowTitleVariable` workbench command at 1.93 ([window-title.md](window-title.md)),
far below where the floor actually sits. Two other bounds decide that. From above, the
latest-or-latest-1 assumption — a floor at current stable
consumes the whole of it, since latest-1 then sits below the floor. From below, the pin coupling:
`@types/vscode` moves with the floor and DefinitelyTyped publishes it sparsely, 123 versions across
some 1.134 minors, of which exactly three sit above 1.120 (`1.120.0`, `1.125.0`, `1.134.0`), so a
floor with no publishable pin behind it would decouple the pair. `1.125` is the highest floor that
satisfies both. Under a compiler the lower floor is also the safe direction — it forbids reaching
for an API the declared floor does not guarantee.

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
4. The worker resolves the file relative to its own executable and installs it into the VS Code
   servers a window on the pod runs on (D095) — over the tunnel by passing `--install-extension` on
   the `code tunnel` argv, and for Remote-SSH and the web editor by waiting for a server to appear
   under `~/.vscode-server` or among the editor's releases and running that one server's
   `code-server --install-extension … --force`, once per pod.

The worker binaries arrive on a *separate* ImageVolume, mounted as the sibling `/opt/kubecoder/bin`,
which is why the extension can launch `kc` as a bare `PATH` name
([panel-lifecycle.md](panel-lifecycle.md)).
