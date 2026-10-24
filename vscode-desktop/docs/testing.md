# Testing

The suite runs entirely off a host, against a real HTTP server. There is no VS Code in the loop at
any point.

## The layout and the gate

`tsc` compiles the entry point, `lib/` and `test/` into `out/`, a tree that **mirrors** the sources
from this directory down, and `node --test` runs the compiled suite out of `out/test/`. So what the
suite exercises is the tree the vsix will carry.

```bash
npm install                 # tsc, and the rest of the devDependencies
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
point with `vscode` supplied by the recorder in `test/support/fake-vscode.ts`,
`node:child_process` by a share check that spawns nothing, and — where a test names one — `node:os`
by a module answering that platform, and drives the real `activate()`. What it asserts is the
wiring: what was registered, published, stored, opened, probed, copied to the clipboard and
disposed. The share check records what each press asked to run and which of those runs the
extension killed, and it can hold a run unanswered — which is the only way to be inside the check's
own wait while the clock moves.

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
  path, which is what tells a tunnel's start from its status. A path can be parked instead of
  answered, which is how a call is held **in flight** for as long as a test needs one there.
  `close()` closes all connections: a finished call otherwise leaves its socket in Node's
  keep-alive pool and `server.close()` alone waits it out.

## Time and timers are injected, never raced

Every loop in the extension takes an injectable `sleep`, so its **shape** is asserted rather than
its timing: the stream's backoff ladder, the repo search's debounce, the tunnel poll and the update
check all record the delay they asked for and return. The enrollment and tunnel waits are bounded
in **polls**, not clocks, for the same reason.

Three waits are measured against a real clock: the capacity panel's cadence, the share probe's
notice and ceiling ([samba-open.md](samba-open.md)), and the timers view's day watch
([timers-view.md](timers-view.md)), which also reads the date off `now()`. So the clock is a module
of its own (`lib/clock.ts`, a `now()` and one cancellable `after()`), and the harness overrides it
on **every** run. The harness clock starts at the `clockAt` option, zero when that is absent, and
moves only when a test calls `advance()` or `sleep()`. `sleep()` moves the wall clock the way a
sleeping machine sees it: every held timer keeps the time it had left. A five-minute tick, the
ten-second floor under it, both of the probe's bounds and a midnight are therefore stepped in
milliseconds. A timer the extension left behind is a `pending()` count that never reaches zero,
which is what proves the loser of the probe's race dropped its timer.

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
behaviour is operator-owed, and what is settled is settled by a hand install, not by the suite.

**Operator-attested on a Windows desktop**: the container renders and capacity stays pinned under
the tree, and its collapsed state survives a restart; the status icons, the connecting spinner and
the attached-environment badge read right, and the badge lands on the row of the environment the
window is attached to; that row drops the attached transport's in-window arrow — the arrow alone is
what was attested, the rule having since widened to the transport's whole pair; a typed query in the
create picker keeps the controller's ranking, so `alwaysShow` really bypasses the QuickPick filter;
the in-window half of an open pair lands in this window and the new-window half in a new one; the
session attach crosses the two extension hosts and attaches the tmux session; and HTTPS to
`kubecoder.home` needs no certificate work.

**Still unattested**: the timers view as the host draws it — its place between the environment view
and capacity and the four row icons ([timers-view.md](timers-view.md)); that the help icon renders to the right of the `+` in the
environment view's title, which is the host's reading of the `navigation@` ordinals ([row-actions.md](row-actions.md)),
and that `openExternal` reaches the operator's own browser on the manual's URL; the environment
view's two lists as the host draws them — the eye and the Back arrow taking each other's place in
its title, the title reading `Environments - hidden` over the hidden list, the `7◻ 3☍` count
after the default list's title and how its two marks render, the empty default list's welcome
contents — and the managed badge
`M`, alone and beside the attached marker `●` on an attached managed row; the "Open
environment…" pick as the host draws it — its separators, the status beside each item, and
type-to-filter over the labels; the attach pressed
on a session whose panel is hidden, which the in-pod extension's own
[live check](../../vscode-extension/docs/live-verification.md) covers from the other side; the
twistie drawn on content alone and the muted session rows — the headless block and a stopped
environment's lingering ones — which are host-rendering facts the harness cannot see; the tunnel
start flow and its device-login prompt; that an install self-updates and prompts to reload; that the
attached row drops the **whole** pair for the transport this window is attached over — the rule
[open-transports.md](open-transports.md) states, wider than the arrow-only drop the attested pass
saw; and the whole of Open Files on a real desktop — that the command Windows runs against
`\\<host>\work` exits zero for a share the machine has authenticated to and non-zero or not at all
for one it has not, that the `file:` and `smb:` URLs each reach their platform's file manager, and
what that file manager then draws. The suite reaches both platform branches wherever it runs, the
platform being the harness's rather than the runner's — the platform read, the share check and the
opener call all cross it — which settles which form of the path each platform gets and what the
press does with each of the check's answers, and nothing about what the operating system makes of
the command or of either URL.
