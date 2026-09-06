# `kc env describe` — the per-env rundown

`kc env describe` is the read-only command an agent runs to learn what its environment is and what it
can do (D186). It **joins two halves**: the operator-authored instruction text the worker already has
locally, and the live env facts only the controller knows.

It adds **no new wire surface** — it reuses the controller's existing env self-read — and requires no
`env.json` extension.

## The local half: the instruction fields (D147)

A single free-text `instructions` model records what an environment can do. Two feeds carry it, both
read straight from the mounted `env.json`:

- **`preamble.instructions`** — the env-level blurb; an empty string carries no lead paragraph.
- **`instructionSections`** — an ordered `{name, instructions}` list. The controller emits one entry
  per **in-use** service or tool whose resolved `instructions` is non-empty, in a deterministic order;
  the projection lives in the controller's
  [pod-composition doc](../../controller/docs/kubernetes/pod-composition.md).

The text is **static** — no parameterisation and no templating, because ports and commands are
fixed. Instruction text lives only on the shared catalog entry or an inline tool, never on the
per-repo selectors, and changing it is **not** a restart trigger.

These fields do not reach the eager preamble; the preamble carries a short pointer instead
([setup/claude-md-template.md](setup/claude-md-template.md)).

## The remote half: the env self-read

The command reads `GET /environments/{envId}` with this env's self-action token (D184) to add the
facts `env.json` does not carry: each service's state and exposed ports, the application ports, the
DNS name, the capabilities (GitHub level, fleet-admin, code-tunnel, samba, sshd), the status, the environment's **mode**
and its **issues channel**, and the memory limit. A section's ports come from the self-read service
that shares its name.

The mode and the issues are what let an agent inside the pod learn *why* the rundown looks the way it
does. An environment in [recovery mode](../../controller/docs/lifecycle/recovery-mode.md) is running
a minimal stand-in pod, so every section below the header reads `(none)` — and the one error entry
the controller derives from the mode, carrying the refusal verbatim, is the only thing that says so.
Both are rendered **generically**: nothing selects an entry by title and nothing parses a detail
(D165).

Dev credentials appear **only** where the operator-authored blurb already carries them. There is no
structured credentials field, and nothing is sourced from ESO or Secrets.

## Output

The human render is sectioned: a header block (name, status, `mode:`, memory limit, DNS name), then
the `issues:` block, then the capabilities, the env-level instructions, and the three joined
sections. `fleet-admin` renders as a bare `enabled`/`disabled` — the controller has already resolved
the environment's ask against what the deployment can hand it, so one word is the whole answer
([fleet-admin.md](../../docs/platform/fleet-admin.md)). The two worker-derived capabilities —
code-tunnel and sshd — share one projection, a
lifecycle state plus the controller's https link where the snapshot carries one, so they render
identically and `(none)` means the controller sent no such block at all. For sshd that is distinct
from `disabled`, which is a pod carrying no daemon. The deployment-wide `enabled` flag is
deliberately not decoded: the state already answers the in-pod reader's question, and showing both
would be two switches for one capability.

Each capability leaf's disposition — rendered, with where it lands in both forms, or omitted, with
why — is recorded in a fixture shared with the contracts package, and a gate holds the command to it:
a capability the contract gains cannot quietly stop appearing here, and neither form may carry
anything the fixture does not claim
([capabilities-inventory.md](../../packages/kubecoder-contracts/docs/capabilities-inventory.md)).

The three joined
sections — tool/service blurbs, services with their state, application ports. The issues block sits
directly under the header, ahead of the rundown it explains, and renders `(none)` when the channel is
empty, like every other section.

Every instruction blurb — the env-level one and each section's — is **folded at the shared fixed 80
columns** on the way out ([cli-output.md](cli-output.md)): a line the author already wrapped renders
byte-identical, a longer one is broken at whitespace under the same indent, and a URL or a
blurb-carried credential is never cut across the break. An issue's `detail` is the one body here that
is **not** folded: it is the controller's own refusal text and prints whole. `--output=json` carries
the source of both, folded by nothing.

`--output=json` emits **kc's own projected view**, not the raw controller `Environment` — a
deliberately narrower shape that excludes the repo dirs and packages, and that carries `mode` and
`issues[]` in the same positions the human render puts them. The decision logic lives in
`internal/envdescribecli`; the worker-local tolerant decode of the controller's document is in
`internal/controllerclient` ([contracts.md](contracts.md)).

Exit codes and the shared controller-facing shape: [cli-exit-codes.md](cli-exit-codes.md).
