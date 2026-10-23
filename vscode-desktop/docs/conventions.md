# The remit, and the rules that shape it

What this extension is for, what it may do, and the structural rules every module in it follows.

## The remit (D229)

The desktop extension is KubeCoder's **control surface for the whole fleet**, running in the
operator's own VS Code on Windows and Linux. It holds every environment the controller knows
about — the ones that need nothing of the operator one click from the default list
([environment-lists.md](environment-lists.md)) — carries the verbs that act on them, and stays live
for as long as the window is open.

It is a **UI extension** (`extensionKind: ["ui"]`): it runs on the local host even when the window
is attached to a remote, and it works in a plain local window attached to nothing. That is the
whole point — the fleet is reachable before any environment is.

It is a **second, separate extension**, not a mode of the in-pod one
([../../vscode-extension/docs/conventions.md](../../vscode-extension/docs/conventions.md)). The two
have opposite kinds and opposite remits: the in-pod extension is a `workspace` extension that
carries *one* environment's state into the window attached to it, reading pod-localhost surfaces
that do not exist on a desktop. Neither package could serve both roles, and no code is shared
between them — each has its own lockfile, its own `node_modules` and its own client.

**One controller, one fleet.** There is no multi-remote model: the controller origin is a single
`application`-scoped setting, and every view in the container reads the one fleet behind it.

## What it does not do

- **No notifications (D231).** The extension surfaces nothing the operator did not ask for, and it
  never reads the fleet stream's `notification` channel — the frames are dropped unread, and no
  later version reads them either. Agent notifications are a **global** channel: one fleet, one
  operator, delivered once, on the away-time surface (the bot). A VS Code window is **local** — one
  of several, each opened for one task — and delivering the fleet's notifications into it puts noise
  in a place it does not belong, multiplied by every window open. A timer run that was skipped or
  failed is not announced either: its row shows it ([timers-view.md](timers-view.md)), and the bot
  announces it. Feedback for an action they themselves pressed — a refused rename, a failed start, a
  destructive confirmation, an enrollment's verification code, a credential verb's wait on a locked
  keychain, the cancellable notice a slow share probe raises and the copy-path message that ends a
  probe which did not reach the share ([samba-open.md](samba-open.md)) — is not notification
  delivery and stays. Away-time delivery is not this extension's job at all.
- **No refresh affordance**, anywhere, in any view. The fleet is pushed, environments, their session
  sets and the timers alike ([fleet-state.md](fleet-state.md), [sessions.md](sessions.md)), and the
  one reading the push does not carry — node capacity — has a policy of its own
  ([capacity-view.md](capacity-view.md)) rather than a button. The manifest is asserted against
  this: a `refresh` anywhere in the `contributes` block reds the suite.
- **No server-side state.** The extension mints nothing and stores nothing on the controller. It
  consumes a client credential and holds it locally ([credential.md](credential.md)).

## Identity — one window, two extension hosts

Both extensions can run in one window, and a window has **one command registry** across its two
extension hosts. So every id this extension contributes is distinct from the in-pod extension's
`kubecoder.*` ids:

| | |
| --- | --- |
| Extension id | `kubecoder.kubecoder-desktop` |
| View container | `kubecoderDesktop` (Activity Bar, `media/kubecoder-activitybar.svg`) |
| Views | `kubecoderDesktop.environments`, then `kubecoderDesktop.timers`, then `kubecoderDesktop.capacity` |
| Command prefix | `kubecoderDesktop.` |
| Settings section | `kubecoderDesktop` |

`lib/views.ts` is the single place all of them are spelled: both the manifest's entry and the host
call that registers against it read from there, and `test/manifest.test.ts` compares the two, so a
rename on either side reds rather than leaving a view that never gets a provider. The same test
asserts every contributed command id carries the prefix and is disjoint from the in-pod manifest's.

The container's view **order** is the manifest's, and it is what pins capacity to the bottom of the
container.

That shared registry is also a feature, once: the session attach invokes a command the *in-pod*
extension contributes, and VS Code routes the call across the two hosts within one window
([sessions.md](sessions.md)).

## The one structural rule

**Only `extension.ts` imports `vscode` as a value; everything under `lib/` is `vscode`-free.** The
decision logic — what a row offers, what a frame does to the fleet, what the update check
concludes — is plain data in and plain data out, so it runs under `node --test` with no host at
all. Reaching for `vscode` inside `lib/` means the host call belongs up in `extension.ts` and plain
data belongs coming down.

The one admitted exception is a **type-only** import: `lib/credential.ts` takes `SecretStorage`
from `vscode` with `import type`, which erases at compile and pulls nothing into the runtime.

`extension.ts` is the other half: the host calls, the wiring, and the classes that hold them
(`ControllerAccess`, `FleetTree`, `EnvironmentsPresentation`, `TimersTree`, `CapacityTree`,
`ConnectionIndicator`, `EnvironmentVerbs`, `SessionVerbs`, `TimerVerbs`, `AttachedWindow`,
`RowDecorations`). It registers
a provider for **every** view — a contributed view with no provider spins forever — pushes every
registration into `context.subscriptions`, and has no `deactivate`.

## Zero runtime dependencies

The extension has no `dependencies` at all: `vscode` and Node's own built-ins are the whole
runtime. `devDependencies` are exactly four — `typescript`, `@types/node`, `@types/vscode` and
`@vscode/vsce` — and `@types/vscode` is pinned to the `engines.vscode` floor (`~1.125` against
`^1.125.0`) rather than a floating `^`, so the compiler refuses an API the floor does not
guarantee. When the floor moves, the pin moves with it.

## Wire shapes are generated, never written

Every wire boundary is typed from `contracts/contracts.d.ts`, the committed TypeScript projection
of the Python contracts package
([typescript-codegen.md](../../packages/kubecoder-contracts/docs/typescript-codegen.md)). It is
generated, drift-gated, and byte-identical to the copy the in-pod extension carries; never
hand-edit it, and never hand-write a wire shape beside it. `contracts/**` is excluded from the
packaged vsix — the declarations erase.

## Failure posture

Nothing in `lib/` throws to signal a failure and nothing logs. Every network call resolves to one
of four named outcomes ([credential.md](credential.md)), and every fetch behind the self-updater
resolves to a body or a named cause ([packaging.md](packaging.md)). What reaches the operator is
decided at the call site in `extension.ts`, by one rule: **a failure behind a press is reported; a
failure behind something the extension did on its own is not.** So a refused verb raises an error
message, a capacity read that fails becomes a row inside the panel rather than a popup, a keychain
that refuses the write behind a press says so while one that refuses activation's own read becomes
a state the panel renders ([credential.md](credential.md)), and nothing in the self-update — check,
download or install — reaches anybody at all.
