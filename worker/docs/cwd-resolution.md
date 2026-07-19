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
  launch-target are identical (the connect CLI's absolute pwd is recorded exactly as it will be
  matched).

Both create paths feed this per-session seam a caller-chosen cwd: the localhost `POST /local/sessions`
carries the connect CLI's chosen launch cwd, and surface-③ `POST /sessions` now carries an
**optional** chosen launch cwd (D104 — no longer always cwd-less; an absent cwd still defaults to
`env.cwd`). The candidates the operator picks from come from the
[launch-cwd discovery routine](sessions/launch-cwd-discovery.md).

## What the in-pod CLI sends (D104)

The connect CLI (see [sessions/connect-cli.md](sessions/connect-cli.md)) resolves a launch cwd for
every create and sends it as that localhost create cwd, so it round-trips through the **same single
rule**. It comes from one of three places — the caller's pwd on a create with no interactive step, a
row picked on the picker's New tab, or `--cwd`:

- the caller's **pwd**, sent **absolute**, so `ResolveLaunchCwd` returns it verbatim and the recorded
  cwd matches future pwd filters (D082);
- a chosen **candidate** row is its own `/work`-relative string (e.g. `KubeCoder/worker`), sent
  verbatim → `ResolveLaunchCwd` re-roots the relative string onto `/work` once
  (`/work/KubeCoder/worker`);
- the New tab's **target row** (`Current folder (…)` / `Requested folder (…)`) sends the **absolute**
  target path, not the display label, for the same reason the pwd is sent absolute;
- `--cwd <path>` is the one value the CLI resolves itself, because a relative one is
  **caller-cwd-relative** while the New tab's relative candidates are `/work`-relative by design —
  the two would otherwise collide on this single rule. `Deps.resolvedLaunchCwd`
  (`internal/sessioncli`) makes a **relative** `<path>` absolute against the calling process's
  working directory before it is sent, so `kc session --cwd sub` run in `/work/Repo` launches in
  `/work/Repo/sub` rather than `/work/sub`. An **absolute** `<path>` and the **empty string** pass
  through unchanged — the empty string is how `--cwd ""` forces the `env.cwd` default, so it must
  not become the caller's pwd. The transform is pure: it still performs **no existence check**, and
  a missing dir degrades via the launch-time existence fallback below (D091), not a CLI error.

Matching (pre-highlight) and rendering happen in **display** space; only the canonical
candidate/absolute form is ever sent, so a chosen folder round-trips to the exact directory the operator
picked.

## Launch-time existence fallback

The resolved directory may be stale or deleted (a renamed manifest cwd, a removed project). Rather
than brick the env at the launch-claude step, the launcher's shared `prepareLaunchDir` — reached by
**both** launch halves, `SpawnSession` (create) and `LaunchSession` (clear/restore) — degrades a
**missing** dir to a fallback — the work root if it exists, else `$HOME` — and launches there with a
loud `slog.Warn` (D091). The fallback is strictly local: it changes only the tmux `cd` target, never
the registry's seeded/recorded cwd, which stays the original resolved value (D081). A bad cwd makes
the env come up with a warning, not fail.

The operator-facing *display* of a cwd (relative-under-`/work`) is a separate render-layer concern
(D087); the canonical recorded form is always the absolute path. The session picker's display side is
in [sessions/connect-cli.md](sessions/connect-cli.md).
