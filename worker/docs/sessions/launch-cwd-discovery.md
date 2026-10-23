# Launch-cwd discovery

The worker daemon discovers the env's **launch-cwd candidates** — the folders carrying a tracked
`CLAUDE.md` across every git repo the env can see — and serves them on two endpoints so the in-pod
picker's New tab ([connect-cli.md](connect-cli.md)) and the controller can offer the operator a
directory to launch a Claude session in (D104). It is a pure read: it persists nothing and never
touches the cluster.

## What a candidate is

`internal/cwds` (`Discoverer`) scans **two** sets of roots, in this order:

- the env's **configured repo dirs**, taken from `cfg.Env.RepoDirs` (the controller populates this —
  the worker only reads it), in the configured order (primary repo first, then the extra repos);
- then every **other immediate subdirectory of the work root** (`cfg.WorkRoot`, not a literal
  `/work`), sorted by directory name the way an operator reads one (`compareNames`):
  **case-insensitively**, and with runs of ASCII digits compared as **numbers** rather than as text
  — so `aRepo` precedes `Zed`, and `env2` precedes `env10`. Leading zeros carry no value, a name
  sorts before its own extensions (`env` before `env2`), and a digit run beside a non-digit falls
  back to the folded character comparison (`env2` before `envx`). Names that compare equal without
  being identical — a case-only difference, or digit runs equal through different zero-padding —
  break on bytes, which makes the order **total**: the listing never depends on the order the work
  root was read in.

Only directories are listed, and a symlink to one is not a directory here (`os.ReadDir` reports the
entry's own type), so the scan never follows a link out of the work root. A work-root child that is
not a git checkout costs one `rev-parse HEAD` per discovery and nothing more — junk directories are
priced rather than special-cased, which is what makes listing the whole root affordable.

The work root is **re-listed on every discovery**, and only the repo-dir list is snapshotted at
construction. That is the point of the second pass: a repo that appears inside a running pod becomes
a candidate on the next picker open, with no pod restart and nothing to reconcile.

De-duplication keys on the **resolved** root, so a repo named in `RepoDirs` is a manifest repo and
never also a discovered extra, however the manifest spelled it; a manifest entry repeated twice
likewise contributes once.

The scan runs **here, in the daemon**, and not in the controller — which holds the manifest repos'
checkouts and could scan those itself — so that a single implementation serves both consumers over an
API rather than being duplicated in-pod and control-plane side (D104), and so that a checkout the
controller never made is discovered anyway. That is why the worker is *told* its ordered repo dirs:
the controller owns the env's configuration, the worker owns the scan, and one discoverer backs
[both endpoints](#the-two-endpoints).

Each configured repo dir is turned into an absolute root through the **single** launch-cwd rule
(`config.ResolveLaunchCwd`, the same rule the rest of the worker uses) — not a second join helper; a
discovered name is joined onto the work root, which a listed name always sits directly under.
Within a root, a candidate is a folder containing a **tracked** `CLAUDE.md`, found via
`git ls-files`. Detection is by **exact basename** (`path.Base(f) == "CLAUDE.md"`, case-sensitive)
at any depth — `claude.md`, `CLAUDE.md.bak`, `MYCLAUDE.md` do **not** match, and a tracked-only scan
means an untracked `CLAUDE.md` is never a candidate (the operator accepted this). Detection is
basename matching, **not** a general path parser, so an exotic quoted path simply fails to match and
is skipped — never an error.

The candidate is the **containing folder** (`path.Dir(f)`; a root-level `CLAUDE.md` ⇒ the repo root
itself), rendered **`/work`-relative** via [`internal/workpath`](../cwd-resolution.md) (the shared
D087 display rule, e.g. `/work/DesignAssistant/docs/CLAUDE.md` → `DesignAssistant/docs`). The result
is ordered: each root's candidates in turn (the configured repo dirs in configured order, then the
discovered repos in the name order above), and within a root in `git ls-files` order.

A root that is **missing, not a git checkout, has no `HEAD`, or has no tracked `CLAUDE.md`**
contributes nothing and MUST NOT error the whole scan — an env where nothing matches yields an empty
list. An unreadable work root is the same kind of non-event: it contributes no discovered extras and
leaves the configured repo dirs' candidates standing.

## The per-folder HEAD-keyed cache

The scan is cached **per repo folder**, keyed by that folder's `git rev-parse HEAD`:

- on each discovery, the cheap `HeadRev` (`rev-parse HEAD`) is read for every root;
- an **unchanged** `HEAD` reuses the cached candidate list for that folder **without** re-running
  the more expensive `git ls-files`;
- a **moved** `HEAD` (e.g. the dev pulled or switched branch) re-scans that folder and refreshes its
  entry.

Folders cache **independently** — one folder's moved `HEAD` never forces another to re-scan — and a
missing/non-git/HEAD-less root is **not** cached (re-checked cheaply each call). This keeps the
candidates correct **without coupling** discovery to anything that moves a checkout: discovery
observes a moved `HEAD` lazily on the next call. The cache is daemon-private in-memory state
discarded on
process exit. Because both endpoints share one discoverer and the two HTTP listeners serve
concurrently, the whole scan runs under a `sync.Mutex` (a coarse lock — the per-call git work is
small and the cache-hit path is cheap).

The scan reads the outside world through **two** narrow seams, and both are injected: the git surface
(`HeadRev` / `ListTracked`, backed by `exec.Runner`) and the work-root listing (`ListDirs`, backed by
`os.ReadDir`). Splitting git in two lets tests count `ls-files` invocations independently of the HEAD
reads (the cache call-count assertions); splitting the listing off lets them script what sits under
the work root, so no test touches the real `/work` or `git`. `ListDirs` promises the names **in any
order** — the sort that orders the discovered half runs on a copy, so it cannot re-order a listing
its caller still owns.

## The environment's configured folder

Beside the candidates the response carries the env's **configured launch folder**: the cwd a
body-less `POST /sessions` resolves to — `config.LaunchCwd()`, the env's `cwd` (the per-env
ConfigMap's, which the worker only reads) put through the single launch-cwd rule (D091) — rendered
through the **same** `/work`-relative display rule the candidates come in (D087). It is snapshotted
at construction, like the repo-dir list. It is the *resolved* cwd, not a promise about the directory
a session lands in: a resolved dir that no longer exists still degrades to the work root at launch
time on the tmux path ([../cwd-resolution.md](../cwd-resolution.md)).

It is **not necessarily one of the candidates**: the folder may carry no tracked `CLAUDE.md`, or sit
outside every scanned root. The discoverer neither adds it to the candidate list nor filters the list
by it — it answers both questions in one call, and because one display rule renders both, a consumer
compares them as plain strings. The connect CLI's New tab does exactly that, offering the folder
ahead of the candidates whenever they do not include it ([connect-cli.md](connect-cli.md)).

## The two endpoints

Both return the **same** `contracts.SessionCwdsResponse{Cwds, ConfiguredCwd}` from the same
discoverer. The empty candidate list serialises with the `cwds` key omitted (`omitempty`); the
controller defaults `cwds` to `[]`. `configuredCwd` carries **no** `omitempty` and is always on the
wire, so an empty discovery serialises to `{"configuredCwd": "…"}` — never a bare `{}`.

- **Surface-③ `GET /sessions/cwds`** — token-protected, on the `0.0.0.0` control mux
  (`server.New`), alongside the other session routes. The controller proxies it on surface ①.
- **Localhost `GET /local/sessions/cwds`** — unauthenticated, on the `127.0.0.1:44556` listener
  (`server.NewLocal`); the localhost bind excludes off-pod callers, not co-pod ones (D071). It is mounted **only** here, so a request
  for it against the surface-③ pod-IP mux is a 404.

Only the server side is here; the in-pod client that consumes the localhost endpoint — the connect
CLI, which fetches the candidates before it constructs the picker — is in
[connect-cli.md](connect-cli.md).

## cwd-on-create

Surface-③ `POST /sessions` accepts an **optional** chosen launch cwd (the picker's selection feeds
it back through the controller) — see [../cwd-resolution.md](../cwd-resolution.md) and
[../api/surface-3.md](../api/surface-3.md).
