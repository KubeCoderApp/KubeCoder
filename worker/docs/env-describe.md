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

The text is **verbatim** — static, with no parameterisation or templating, because ports and commands
are fixed. Instruction text lives only on the shared catalog entry or an inline tool, never on the
per-repo selectors, and changing it is **not** a restart trigger.

These fields do not reach the eager preamble; the preamble carries a short pointer instead
([setup/claude-md-template.md](setup/claude-md-template.md)).

## The remote half: the env self-read

The command reads `GET /environments/{envId}` with this env's self-action token (D184) to add the
facts `env.json` does not carry: each service's state and exposed ports, the application ports, the
DNS name, the capabilities (GitHub level, code-tunnel, samba), the status, and the memory limit. A
section's ports come from the self-read service that shares its name.

Dev credentials appear **only** where the operator-authored blurb already carries them. There is no
structured credentials field, and nothing is sourced from ESO or Secrets.

## Output

The human render is sectioned. `--output=json` emits **kc's own projected view**, not the raw
controller `Environment` — a deliberately narrower shape that excludes the repo dirs and packages. The
decision logic lives in `internal/envdescribecli`; the worker-local tolerant decode of the controller's
document is in `internal/controllerclient` ([contracts.md](contracts.md)).

Exit codes and the shared controller-facing shape: [cli-exit-codes.md](cli-exit-codes.md).
