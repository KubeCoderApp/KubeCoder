# GitHub auth

The first gating setup step wires git so the in-pod Claude can use the operator's repos.
`WireGithubAuth` (`internal/setup/github.go`) does three things, gated on the env's GitHub level and
token.

- **Always:** set `safe.directory=*` and the git identity (`user.name` / `user.email`, defaulting to
  `KubeCoder` / `kubecoder@homelab.local`, overridable via `GIT_USER_NAME` / `GIT_USER_EMAIL`). `HOME`
  is overridden to the env's home so `git config --global` and the credential store land there.
- **Always, best-effort:** keep `__pycache__/` in git's default global excludes file,
  `~/.config/git/ignore`, so the bytecode cache a Python gate run leaves in a checkout does not
  dirty it. The step only appends — creating the file when absent, keeping every line already there
  (Claude Code keeps its own) — and writes nothing when the line is present. A failure is logged and
  never fails the step. A `core.excludesFile` pointing elsewhere is not followed.
- **Only when a token is present (level `rw`):** write `~/.git-credentials` at mode `0600` with the
  `x-access-token` form and set `credential.helper store`. For level `none` or an empty token it is a
  no-op beyond the two above.

The step does **not** branch on the level beyond that short-circuit — it installs whatever `GH_TOKEN`
it is given. Read-only vs read-write access is enforced by the **scope of the injected token**, not by
worker logic. The token is never logged (only "credential store wired").

## Read-before-write (D109)

Each of the four `git config --global` writes (`safe.directory=*`, `user.name`, `user.email`, and —
in the `rw` branch — `credential.helper store`) is **read-before-write**: the step reads the current
value first and issues the write **only when the setting is absent or differs** from the desired
value. `safe.directory` is read with `git config --global --get-all safe.directory` and the write is
suppressed when the exact value `*` is **already a member** of the list — a single-value `--get` would
misread the multi-value case. A read that errors (git exits 1 because the key is absent) is the
"write needed" signal, not a step failure; a genuine **write** error still propagates.

Because `HOME` is the shared durable home where these values are already set, the step issues **zero**
`git config --global` writes in steady state — so it never acquires `~/.gitconfig.lock`, and a
stranded lock from an interrupted write cannot brick the env on a later start. The step
does **not** manage the lock file itself (scope boundary). The `~/.git-credentials` write stays
**unconditional**: it takes no lock, and rewriting it correctly absorbs a rotated token.
