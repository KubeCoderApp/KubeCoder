# In-pod VS Code extension documentation

Design and conventions for the KubeCoder session-restore extension — the **workspace** extension
that runs inside an env pod. The repo's other VS Code extension, the desktop control surface, is a
separate subproject with its own scope
([vscode-desktop/docs/index.md](../../vscode-desktop/docs/index.md)). This page is a pure fan-out:
one line per doc — read the entry for the area you are changing.

## What it is

- [conventions.md](conventions.md) — the remit (carry KubeCoder's state into the window; act back on
  this environment only on an operator's press, while reporting about itself is allowed in the
  background), what the pod's token reaches, the four features under it, why this is a companion to
  D073 rather than a breach, and why the workspace extension kind is load-bearing.
- [module-split.md](module-split.md) — the rule that decides where every function lives: only
  `extension.ts` may import `vscode`, and the three flavours of `vscode`-free under `lib/`.

## Opening panels

- [restore-flow.md](restore-flow.md) — the boot path: activation and its never-throw posture, the
  in-flight serialization, the `planRestore` scoping/ordering/dedupe pipeline, and the
  interactive-only `mode` filter.
- [panel-lifecycle.md](panel-lifecycle.md) — the shared `openPanel` create path (D169): the attach
  as the pane's own process with no shell, the injected identity the double-open guard keys on, the
  two options members that are load-bearing by their absence, transience, and the third caller —
  the command the desktop extension invokes across the window's two extension hosts, which answers
  a session that already has a panel by revealing and focusing it.
- [open-session-events.md](open-session-events.md) — the live localhost SSE consumer (D103): the
  shared reconnecting stream reader and the dial seam that lets it serve an authenticated stream too,
  frame parsing and keepalives, `planOpen`'s two deliberate divergences from the boot path, and the
  reconnect/teardown behaviour.
- [window-routing.md](window-routing.md) — which of several windows opens an incoming panel (D143):
  the mint/inject/declare/decide chain, why both empty cases open, and why the discriminator is an
  extension-minted id rather than the session's cwd.
- [launch-id-channel.md](launch-id-channel.md) — how the panel opened *before* its session is named
  gets an identity (D201): the mint/inject/emit/record chain, why the recording cannot outlive its
  panel, and the two deliberate non-compositions.
- [viewer-presence.md](viewer-presence.md) — the heartbeat that claims this window's session panels
  so the worker can detach the ones nobody is watching (D202): the window probe and the 3-minute
  answer horizon that keeps a throttled background window claimed, which terminals count, why the
  heartbeat rather than the open event adopts a panel, the per-panel pid read that keeps one bad
  panel from silencing the window, why that read happens once per panel rather than once per report,
  and the once-per-cause warning.

## The command surface

- [palette-commands.md](palette-commands.md) — the ten F1 entries, the eleventh contributed command
  that is deliberately not one, the terminal-panel title action that gives the session command a
  second way in and the two manifest members that draw it, and the two execution models behind them
  (Start Claude Session is a panel that closes with its session; the `kc project`
  verbs are executed tasks whose terminal outlives theirs, contributed to no task list), the two
  lifecycle entries and the modal each asks through, the session-start argv, and the `kc project`
  verbs' primary-repo cwd, guard set and absent-manifest offer.

## The window title

- [window-title.md](window-title.md) — the two contributed variables, `${kubecoderRootName}` (D175)
  and `${kubecoderEnvironmentName}` (D220): what each renders, the two inputs behind both, the
  pushed environment record as the live name with the name file only seeding the first paint, the
  context key that makes a re-render a key re-set, and why the registration calls are unguarded.

## Environment warnings

- [environment-warnings.md](environment-warnings.md) — the surface that shows what the controller
  has to say about this environment: the controller's pushed env-state stream as the window's only
  state path and the three states that build no surface, the one presentation path and its
  restarting → issues → setup-running precedence, the status-bar item's two states and the
  notification tied to the issue list rather than to the item, recovery mode as the one thing the
  surface says in its own voice, the issue list as the restart flow's gate, the one-dialog flow and
  its two outcomes, and the in-place restarting state.

## Build and verification

- [compile.md](compile.md) — `tsc` as the whole build: the output tree that mirrors the sources and
  why the mirror is load-bearing, the emit shape the test harness depends on (CommonJS, no bundler,
  `esModuleInterop` off), and the three npm scripts that drive the compile.
- [typing.md](typing.md) — where types come from: the generated contract declarations as the only
  definition of a wire shape, the two hand-written exceptions and why they are the only ones,
  derive-don't-restate, why a declared type never replaces a parse check, and the two sites where an
  assertion is admitted.
- [packaging.md](packaging.md) — building the `.vsix`, why it is never committed, the version field
  CI overrides, the zero-runtime-dep rule and what each of the four devDependencies buys, where the
  `engines.vscode` floor binds, why raising it is free and what decides where it sits (D189), and
  the four hops that carry the artifact into an env pod.
- [code-style.md](code-style.md) — the baseline for new code: module syntax, quiet-failure logging,
  which of the two dialled surfaces carries a credential and why its value never leaves the header,
  the `KUBECODER_VSCODE_` env prefix, one-shot request teardown, and verbatim compares.
- [testing.md](testing.md) — the compiled-suite layout and the two-step project gate (the suite,
  then the generated wire contracts' typecheck), the three fixture patterns (pure-module,
  localhost-http, real-directory) with what each suite actually pins, and the fake-host wiring
  harness over `extension.ts` and where its boundary is.
- [live-verification.md](live-verification.md) — the residuals only a live env can prove (panel
  identity and launch, the terminal-panel toolbar button, the `kc project` entries, the window title,
  window-id routing, the warning surface, the viewer-presence round trip), each with the operator
  check that settles it.

## Maintaining this index

One line per doc, and nothing that belongs inside the doc itself. Add a line when a doc is added,
delete it when a doc is removed — no stale links, no tombstones.
