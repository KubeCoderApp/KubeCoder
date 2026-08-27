# The compile step

The subproject is TypeScript and ships compiled JavaScript. `tsc` is the whole build — there is no
bundler and no second toolchain — and what it emits is the tree the tests run *and* the vsix carries:
**the artifact the suite exercises is the artifact that ships** (D226). Stripping types at load and
running the suite over the sources would be cheaper and would prove a different artifact than the
vsix holds.

`tsconfig.json` at the subproject root is the compile: `include` is `*.ts`, `lib/**/*` and
`test/**/*`, so entry point, `lib/` and the suite are one program. It is not the only tsconfig here;
`contracts/tsconfig.json` is a separate, single-file check over the generated wire declarations
([typescript-codegen.md](../../packages/kubecoder-contracts/docs/typescript-codegen.md)) and shares
nothing with this one.

## The output tree mirrors the sources

`rootDir: "."` with `outDir: "out"` puts `extension.ts` at `out/extension.js`, `lib/*.ts` at
`out/lib/*.js` and the suite at `out/test/**` — the same relative offsets the sources have.

**The mirror is load-bearing, not tidiness.** `test/support/harness.ts` intercepts the entry point's
`require`s by comparing resolved absolute filenames: it resolves the entry point as
`require.resolve('../../extension.js')` and matches that against `Module._load`'s `parent.filename`
([testing.md](testing.md)). Compiled harness and compiled entry point must therefore sit at the same
relative offset from each other as the sources do. A flattened or re-rooted output makes the compare
fail silently — the override never fires, and the suite exercises the real host module instead of
the fake.

Nothing but compiled JavaScript goes into `out/`. In particular no manifest is copied to the output
root: a `package.json` there would govern Node's module resolution for everything beneath it, so the
two test files that read the manifest reach it at `../../package.json`, which from `out/test/` is the
source tree's own.

## What the emit has to look like

`module: CommonJS` with `moduleResolution: node10`. ESM output would mean `Module._load` never runs
and the harness seam disappears with it; a bundler would inline `lib/` into one file and none of the
five module overrides would ever fire.

**`esModuleInterop` is off, deliberately.** With it off, `import * as m from 'x'` emits a bare
`require('x')` assignment and named imports stay deferred property reads off whatever that call
returned. `__importStar` would copy the members into a fresh object instead, losing both object
identity and accessor semantics — and the fake host hands the entry point objects whose `terminals`,
`workspaceFolders` and `workspaceFile` members are accessor properties.

So a **value** import emits a bare `require` of the literal specifier it names, and an `import type`
emits nothing at all. Each of the five specifiers the harness intercepts — `vscode`,
`./lib/sessions`, `./lib/events`, `./lib/viewers`, `./lib/envname` — therefore has to keep at least
one value binding in `extension.ts`. Renaming one, dropping its last value import, or wrapping its
`require` disables that override silently.

`types: ["node", "vscode"]` names both type packages explicitly, which keeps an unrelated transitive
`@types` package in `node_modules` from being auto-loaded. `strict: true` and the typing rules that
follow from it are in [typing.md](typing.md).

## The scripts that run it

- `compile` — `tsc -p .`.
- `pretest` — `compile`, so `npm test` can never run a stale tree.
- `vscode:prepublish` — `compile`. `vsce` runs this hook itself when the manifest declares one,
  which is what lets `worker/scripts/package-extension.sh` stay a plain `npm ci` + `vsce` script and
  remain the single packaging producer ([packaging.md](packaging.md)).

`out/` is gitignored. Nothing compiled is committed: the generated declarations under `contracts/`
stay the only generated thing in git.
