# Testing

The suite runs entirely off a host, against a real HTTP server. There is no VS Code in the loop at
any point.

## The layout and the gate

`tsc` compiles the entry point, `lib/` and `test/` into `out/`, a tree that **mirrors** the sources
from this directory down, and `node --test` runs the compiled suite out of `out/test/`. So what the
suite exercises is the tree the vsix will carry.

```bash
npm ci                      # tsc, and the rest of the devDependencies
npm test                    # compile, then node --test over out/test/*.test.js
npm run typecheck           # tsc --noEmit over the generated wire declarations
python3 tools/run_tests.py  # npm test as a pass/fail gate
```

The component gate is **two steps**: `kc project test --project vscode-desktop` runs the suite and
then the typecheck. The second is this consumer's half of the contracts drift gate — `tsc --noEmit`
over `contracts/contracts.d.ts` under a tsconfig naming that one file with `types: []`, so it proves
the emitted artifact stands alone here as well as next door
([typescript-codegen.md](../../packages/kubecoder-contracts/docs/typescript-codegen.md)). A clean
checkout runs `kc project setup --project vscode-desktop` first, since both steps need `tsc` out of
`node_modules`.

`tools/run_tests.py` runs the suite only, not the typecheck.

## Two fixture patterns

**Pure-module.** Every module under `lib/` is `vscode`-free by construction
([conventions.md](conventions.md)), so its suite imports it and calls it: strings and snapshots in,
strings and decisions out. That is most of the coverage, and it is why the rules that matter —
which button a status offers, what a frame does to the fleet, whether a version is newer — are
testable at all.

**The wiring harness.** `test/support/harness.ts` loads a **fresh** copy of the compiled entry
point with `vscode` supplied by the recorder in `test/support/fake-vscode.ts`, and drives the real
`activate()`. What it asserts is the wiring: what was registered, published, stored, opened,
executed and disposed.

Two things make it work:

- **The interception is scoped to `extension.js`'s own requires**, by comparing resolved absolute
  filenames — a `lib/` module requiring `vscode` still gets the real resolution and fails loudly.
  That compare is exactly why the compiled tree must mirror the sources, and why `esModuleInterop`
  is off: `import * as m` must emit a bare require assignment, because object identity is what the
  seam rests on. A copied namespace object would leave the test's later reads and writes talking to
  nobody.
- **The controller is a real HTTP server** on an ephemeral loopback port, with the controller-URL
  setting pointed at it, so every call goes over the wire the client actually builds — bearer header
  and all — rather than past a stubbed client. Routes are keyed by `<METHOD> <path>` before the bare
  path, which is what tells a tunnel's start from its status. `close()` closes all connections: a
  finished call otherwise leaves its socket in Node's keep-alive pool and `server.close()` alone
  waits it out.

## Time and timers are injected, never raced

Every loop in the extension takes an injectable `sleep`, so its **shape** is asserted rather than
its timing: the stream's backoff ladder, the session revalidation gap, the repo search's debounce,
the tunnel poll and the update check all record the delay they asked for and return. Bounded waits
are counted in **polls**, not clocks, for the same reason.

## The manifest is matched, not compared

`test/manifest.test.ts` is where the manifest and the code are held together, and it does three
things a plain comparison would not:

- it runs the **host's own match** — each menu entry's `when` parsed out of the raw manifest string
  and run against the `contextValue` a row really emits — and asserts the resulting button set per
  status against a table written out. Comparing the manifest's clauses to the function that wrote
  them lets a wrong clause propagate identically into both;
- it asserts every contributed command id carries this extension's prefix and is **disjoint** from
  the in-pod manifest's, and asserts the one id that crosses — the session attach — **against that
  project's own manifest**, so a rename on either side reds;
- it greps the whole `contributes` block case-insensitively for `refresh`, so the no-refresh rule
  has teeth over contributions not yet made.

**A verb you add is covered by extending that button table**, not by pinning your own clause.

## What the suite cannot prove

Nothing here has been run in a real VS Code, and nothing has reached the deployed origin. Host
behaviour is operator-owed: that the container renders and capacity stays pinned, that the collapsed
state survives a restart, that the icons and the attached-environment badge read right, that
`alwaysShow` really bypasses the QuickPick filter, which window a folder lands in, that VS Code
routes the attach across the two extension hosts, that the Samba URI opens on Windows, that the
device-login prompt reads right, and that an install and reload actually land.
