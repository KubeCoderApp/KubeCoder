# Working-directory resolution

There is **one** rule for turning a requested cwd into the absolute directory a Claude session
launches in, applied at both resolution seams (D081, refined by D091). Getting this wrong has bricked
env bring-up twice, so the rule is deliberately singular and explicit.

## The single rule

`config.ResolveLaunchCwd(workRoot, cwd)` (`internal/config`) is the one normaliser:

- an **absolute** cwd is returned **verbatim** — the explicit `filepath.IsAbs` check is what stops a
  `/work` + `/work/proj` double-join into `/work/work/proj`;
- any **other** cwd (relative, or the empty string) is joined onto the work root **exactly once**.

It has no special-case for the empty string — each seam decides what it *feeds* the rule.

## The two seams

- `Config.LaunchCwd()` is the **default** launch cwd: the relative `env.cwd` joined onto `/work`
  once. It is no longer a single fixed cwd — a session may launch in any caller-chosen absolute cwd,
  used verbatim.
- `session.Manager.resolveCwd(requested)` is the **per-session** seam: an empty request defaults to
  `Config.LaunchCwd()`; a non-empty request goes through `ResolveLaunchCwd`. The one resolved string
  feeds **both** the seeded registry cwd and the tmux launch target, so seed-form, match-form, and
  launch-target are identical (a TUI's absolute pwd is recorded exactly as it will be matched).

Both create paths feed this per-session seam a caller-chosen cwd: the localhost `POST /local/sessions`
carries the TUI's pwd, and surface-③ `POST /sessions` now carries an **optional** chosen launch cwd
(D104 — no longer always cwd-less; an absent cwd still defaults to `env.cwd`). The candidates the
operator picks from come from the [launch-cwd discovery routine](sessions/launch-cwd-discovery.md).

## Launch-time existence fallback

The resolved directory may be stale or deleted (a renamed manifest cwd, a removed project). Rather
than brick the env at the launch-claude step, `Launcher.LaunchSession` degrades a **missing** dir to
a fallback — the work root if it exists, else `$HOME` — and launches there with a loud `slog.Warn`
(D091). The fallback is strictly local: it changes only the tmux `cd` target, never the registry's
seeded/recorded cwd, which stays the original resolved value (D081). A bad cwd makes the env come up
with a warning, not fail.

The operator-facing *display* of a cwd (relative-under-`/work`) is a separate render-layer concern
(D087); the canonical recorded form is always the absolute path. The session picker's display side is
in [sessions/connect-cli.md](sessions/connect-cli.md).
