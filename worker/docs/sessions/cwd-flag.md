# The `kc session --cwd` flag

A **local** flag on `kc session` only — not persistent on the parent, and not on `attach` or `list`.
How its value is resolved against the single cwd rule: [../cwd-resolution.md](../cwd-resolution.md).

`--cwd <path>` is a **local** flag on `kc session` only — not a persistent flag on the parent, and
not registered on `attach`, so `kc session attach --cwd` is cobra's unknown-flag usage error: it
**prints** the error line plus `attach`'s usage block to stderr and exits 2 (never silently — see
[../cli-exit-codes.md](../cli-exit-codes.md#no-rejection-is-ever-silent)).

Its **presence** is detected via `Flags().Changed("cwd")`, not by the value being non-empty, and the
value is read **as given**. `Deps.resolvedLaunchCwd` then makes a **relative** value absolute against
the caller's process working directory before it leaves the CLI, so `kc session --cwd sub` run in
`/work/Repo` launches in `/work/Repo/sub` rather than `/work/sub`. An **absolute** value and the
**empty string** pass through unchanged. The path is **not** validated — no existence check — the
worker's `ResolveLaunchCwd` rule plus its launch-time missing-dir fallback degrade a bad path with a
warning (D091), rather than the CLI bricking. Full rationale for resolving here:
[../cwd-resolution.md](../cwd-resolution.md).

What the flag then does depends on the form:

- on a **create** — bare `kc session` whenever it creates (with or without a TTY) and `--new` — it
  *is* the launch cwd, via `Deps.launchTarget`;
- under **`--ui`** it *aims the New tab* — via `Deps.folderTarget` — and does not skip it. What
  reaches the worker there is always the **picked row's** launch cwd, which is the resolved `--cwd`
  only when the operator picks the target row the flag aimed at.

The `--cwd` help text says exactly this, and is deliberately weaker than "pre-selects it", because
the tab pre-selects the target only where it differs from the folder the operator is standing in.

**`--cwd ""` means two different things on the two paths**, and both are correct:

- on a **create** it is set-but-empty, which `launchTarget` passes through as `""` — the worker-side
  form of "use the env's configured `env.cwd` default". Turning it into the pwd would break that
  contract;
- under **`--ui`** it names no folder the tab can render or match, so `folderTarget` treats it as **no
  target given** and falls back to the pwd — no `--cwd` value reaches the worker at all on that path,
  because the picked row's launch cwd is what travels.

The asymmetry is deliberate; it is stated here rather than left derivable from the two accessors.
