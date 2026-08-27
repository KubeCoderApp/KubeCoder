# Typing the wire and the host

`strict: true` ([compile.md](compile.md)), and the discipline that makes it worth having: what the
extension reads off a socket is typed from the generated contract declarations, and a declared type
is never allowed to stand in for the runtime check that earns it.

## Wire shapes come from the generated declarations

Every shape the extension reads from or writes to the wire is typed from
`contracts/contracts.d.ts`, the committed TypeScript projection of the Pydantic contract models
([typescript-codegen.md](../../packages/kubecoder-contracts/docs/typescript-codegen.md)) — with the
two exceptions named below. They come in by `import type`, which emits nothing.

**No hand-written interface for a shape the declarations cover.** A hand-maintained copy is a second
definition able to drift silently, which is the hazard the generation exists to kill. Exactly two
wire shapes are hand-written, because no contract model backs either — both are worker-internal and
Go-only: the open-session SSE frame (`OpenSessionSignal`, declared in `lib/events.ts`, which mints
it) and the viewer report's `{pids}` body (`ViewerReport`, declared in `lib/viewers.ts`, its sole
writer). Anything else that needs one of those two imports it from there; a third is not added.

**Projections derive, they do not restate.** Where a narrower shape is wanted, it is built out of the
generated type with `Pick` / `Required` / `keyof` rather than written out — `EnvironmentFrame =
Environment & Required<Pick<Environment, 'issues'>>` is the worked example. A member rename in the
Pydantic model then breaks the compile, where a restated literal would go on agreeing with itself.
Test fixtures follow the same rule ([testing.md](testing.md)).

## A declared type is not a parse check

Presence in the declarations is derived from each model's `required` set, so a field the controller
always sends can still type as optional — and nothing about a decoded body is guaranteed by the
declaration anyway. Two rules fall out:

- **Readers validate at the parse boundary and narrow through a predicate.** `isEnvironmentFrame`
  is the one that makes the downstream issue-list reads unconditional; `SessionListResponse.sessions`
  stays `Array.isArray`-checked even though the declaration says `SessionView[]`.
- **Guards take the shape as received.** `AsReceived<T> = { [K in keyof T]?: unknown }`, exported
  from `lib/plan.ts`, is what the pure predicates take — derived from the generated type through
  `keyof`, so a rename still reddens, while every member arrives as `unknown` and has to be checked.
  Typing those guards to the declaration itself would let the declared type stand in for the check
  they perform.

## Host types without the host module

`vscode`'s own types come in by `import type` too, so a `lib/` module can name `Terminal` or
`TerminalOptions` as a parameter or return type without importing the module and breaking the
vscode-free rule ([module-split.md](module-split.md)). Excess-property checking then catches a
mistyped seam member where the object is built.

## Assertions

There is no `any`, no non-null assertion and no suppression comment anywhere in the subproject. In
the production sources a type assertion appears at two kinds of site and nowhere else:

- **The JSON parse boundary**, where a decoded `unknown` is named as the wire type it has just been
  checked to be.
- **A platform declaration wider than the platform's guarantee** — `res.statusCode` is optional on
  `IncomingMessage` because the class also carries server-side requests; a caught `Error` from
  `node:fs` carries an errno `code` the `Error` type does not declare. Each of these states its
  invariant where it sits.

The suite carries more of them, because a fixture has to stand in for a platform type it can never
be an instance of and because some pins pass a deliberately wrong-typed value; the rules that bound
those are in [testing.md](testing.md).
