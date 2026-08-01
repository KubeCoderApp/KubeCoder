# Working-directory resolution

There is **one** rule for turning a requested cwd into an absolute directory (D081, refined by D091).
Getting this wrong has bricked env bring-up twice, so the rule is deliberately singular and explicit.

## The single rule

`config.ResolveLaunchCwd(workRoot, cwd)`:

- an **absolute** cwd is returned **verbatim** — the explicit `IsAbs` check is what stops a `/work` +
  `/work/proj` double-join into `/work/work/proj`;
- any **other** cwd, relative or the empty string, is joined onto the work root **exactly once**.

It has no special case for the empty string; each caller decides what it *feeds* the rule.

## Where it is applied

Five call sites, in two families.

**Launch cwds** — what a session starts in:

- `Config.LaunchCwd()` — the default: `env.json`'s `cwd` joined onto the work root once.
- `session.Manager.resolveCwd` — the **per-session tmux seam**: an empty request falls back to
  `LaunchCwd()`, anything else goes through the rule. The one resolved string feeds **both** the
  seeded registry cwd and the tmux launch target, so seed-form, match-form and launch-target are
  identical.
- `headless.Engine.Create` — the **headless seam**, with the same semantics in a separate
  implementation: the default unless the request carries a non-empty cwd.

**Repo roots** — the same rule applied to each **configured** repo dir rather than to a launch cwd, by
the [launch-cwd discoverer](sessions/launch-cwd-discovery.md) and by the `kc project` env-wide
fan-out. The discoverer's other half — the repos it finds by listing the work root — needs no rule:
a listed name is a work-root child by construction, so it is joined and nothing else.

Three create paths feed a caller-chosen cwd into the launch family: the localhost `POST /local/sessions`
carries the connect CLI's chosen cwd, surface-③ `POST /sessions` carries an optional one (D104; absent
falls back to the default), and the headless create carries its own.

`kc project` has a **second, different** cwd rule of its own — a component's explicit `cwd` wins,
otherwise the component key names a subfolder and the reserved `root` key means the repo root itself.
That one resolves against the repo root, not the work root; see [project.md](project.md).

## What the CLI sends (D104)

The connect CLI resolves a launch cwd for every create and sends it on the localhost create, so it
round-trips through the same single rule. It comes from one of three places:

- the caller's **pwd**, sent **absolute**, so the rule returns it verbatim and the recorded cwd matches
  future pwd filters (D082);
- a **candidate row** picked on the New tab, which is its own work-root-relative string (e.g.
  `KubeCoder/worker`), sent verbatim so the rule re-roots it once. The New tab's *target* row sends the
  **absolute** target path rather than its display label, for the same reason the pwd is absolute;
- **`--cwd <path>`** — the one value the CLI resolves itself. A relative `--cwd` is
  **caller-cwd-relative** while the picker's relative candidates are work-root-relative, and the two
  would otherwise collide on this single rule. So the CLI makes a relative `--cwd` absolute against the
  calling process's working directory before sending: `kc session --cwd sub` run in `/work/Repo`
  launches in `/work/Repo/sub`, not `/work/sub`. An absolute path and the **empty string** pass through
  unchanged — the empty string is how `--cwd ""` forces the default, so it must not become the caller's
  pwd. The transform performs **no existence check**.

Matching and rendering happen in **display** space; only the canonical candidate or absolute form is
ever sent, so a chosen folder round-trips to the exact directory the operator picked.

## Launch-time existence fallback

The resolved directory may be stale — a renamed manifest cwd, a removed project. Rather than brick the
env at the launch step, the tmux launcher's shared `prepareLaunchDir`, reached by **both** launch
halves, degrades a **missing** directory to the work root if it exists, else the home, and launches
there with a loud warning (D091). The fallback is strictly local: it changes only the tmux `cd` target,
never the registry's recorded cwd, which stays the original resolved value. A bad cwd makes the env
come up with a warning rather than fail.

**The headless kind has no such fallback** — the resolved cwd goes straight onto the subprocess, so a
missing directory fails the spawn.

The operator-facing *display* of a cwd, relative under the work root, is a separate render-layer
concern (D087); the canonical recorded form is always absolute. The display side is in
[sessions/connect-cli.md](sessions/connect-cli.md).
