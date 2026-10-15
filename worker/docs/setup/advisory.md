# The advisory setup phase

`setup.RunAdvisorySetup` runs the env's package installs, the project setup in every configured
checkout, and the manifest's `setup:` commands on its own goroutine. It **returns no error and is not
a `setupstate.Step`** — which is exactly why it cannot gate readiness: nothing it produces reaches the
gating machine. It writes only to
`setupstatus.Holder`, which `/status` reads and `/readyz` does not.

The split is deliberate. Package installs and project bootstrap commands are slow and frequently
broken in ways the worker cannot fix; blocking readiness on them would leave a perfectly serviceable
env unreachable behind a failed apt mirror.

## The sequence

1. **`apt-update`** — `sudo apt-get update`, always, with no cwd.
2. **`apt-install`** — with no `packages` in the input the step is recorded skipped and **no
   subprocess runs**; otherwise `sudo apt-get install -y <pkgs…>` under the NOPASSWD sudo grant.
3. **`project-setup-<repoDir>`** — one step per `repoDirs` checkout that carries a
   `.kubecoder/project.yaml`, in configured order: that checkout's whole `setup` verb — every
   component, file order — run through `projectcli.RunManifest` **in-process**, the step's `command`
   being the runnable line it is the equivalent of, naming the checkout's resolved directory —
   `cd /work/<repoDir> && kc project setup`, the directory single-quoted when it needs quoting — and
   its output the run's whole terse transcript. Every render of a failed step shows its command, so
   each names its checkout. Its statements run under the checkout's setup lock
   ([D266](#a-checkouts-setup-runs-one-environment-at-a-time-d266)). A checkout with no
   manifest contributes **no step**; a malformed manifest is recorded failed carrying the parse
   error and the same command, with no statement run.
4. **`setup-1…N`** — one step per `setup:` entry, run through a shell in `Config.LaunchCwd()`.

The walked statements and the `setup:` commands run with one environment: the worker's own with `HOME`
overridden to the env's home. That override decides where their tool caches and configs land; without
it they would follow the ambient home instead of the env's.

If the launch cwd does not exist — the controller's clone never landed — **each** `setup-N` step is
recorded failed, naming the missing directory, and no subprocess spawns. The context is checked
between steps and inside the two waits below, never inside a running statement, so shutdown stops
the phase at the next boundary.

## The walk waits for the git credential

Steps 3 and 4 start only once the gating chain's `github-auth` step has settled — done, skipped or
failed ([state-machine.md](state-machine.md#reading-the-state)). That step writes the env's git
credential ([github-auth.md](github-auth.md)), a walked statement or a `setup:` line may fetch a
private git dependency, and the gating chain and this sequence start together on goroutines of
their own, so without the wait either could run first. The apt steps need no credential and do not
wait. A failed `github-auth` settles too, so the walk then runs without the credential rather than
never.

The dependency is one-way: the sequence receives `SetupState.Settled("github-auth")` as a read-only
channel, and nothing in the gating chain or `/readyz` waits on the sequence.

## Every configured checkout is set up here (D263)

No environment needs a `kc project setup` line in its `config.yaml` — not for its launch checkout, and
not a `cd /work/<sibling> && kc project setup` line for a sibling that carries its own manifest. The
walk runs **before** the `setup:` lines, so one of those may depend on a sibling checkout's
environment already existing, and each checkout is its **own** step: one whose setup fails neither
stops the walk nor gates readiness, and shows on `/status` as that step alone.

This is deliberately **not** the remote `/projects` fan-out's shape
([../api/surface-3.md](../api/surface-3.md#the-remote-project-command-surface)), which for `setup`
stops at the first failing repo and answers with one outcome — that surface serves a user-initiated
run, where the first error is the answer, while the walk is advisory background work that records
every checkout.

## A checkout's setup runs one environment at a time (D266)

A `shared: true` checkout is one working tree mounted into every env pod of its project
([shared-repos.md](../../../controller/docs/state/shared-repos.md)), so two envs cold-starting
together — a rollout's ordinary case — would run its setup statements in that tree at once and
could leave it half-built for both. Shared checkouts stay in the walk all the same: a setup
statement in one is there for a reason, and if the walk skipped it nothing would ever run it. Every
env still runs the checkout's whole setup in its turn — there is no "already set up" marker (the
setup stamp feeds `test`'s stale-setup warning and skips nothing; [../project.md](../project.md#the-stale-setup-warning))
and no way to opt a checkout out of the walk. What is serialized is the running.

A loaded manifest's statements run under an exclusive `flock` on
`<checkout>/.git/kubecoder-setup.lock` (`lockCheckoutSetup`, `checkoutlock.go`), taken just before
they start and released the moment they finish; a missing or malformed manifest takes no lock.

- **The kernel arbitrates.** Every env pod runs on the one node
  ([node-placement.md](../../../docs/platform/node-placement.md)), so one kernel sees every pod's
  lock, and it releases the lock when the holding process dies: a killed pod never strands the next,
  and there is no staleness rule to tune.
- **Every walked checkout takes it.** The worker cannot tell a shared checkout from its own —
  `repoDirs` carries bare names ([worker-api.md](../../../docs/api/worker-api.md)) — so it locks
  each, and a per-env checkout's lock is simply never contended. A checkout whose `.git` is not a
  directory is not a controller clone: it runs unlocked, and nothing is created in it.
- **The file stays out of the way.** It lives in the git directory, so it never shows in the working
  tree, and it is never removed. It is opened read-only with create — `flock` needs no write access,
  so an env running as another uid can still open one an earlier env created — and close-on-exec, so
  a daemon a setup statement leaves behind does not inherit the lock.
- **A waiting step shows as running.** The step is appended `running` before the lock is tried, and
  a contended wait writes `another environment is running this checkout's setup; waiting for it to
  finish` into its transcript. The lock is retried every second for up to 30 minutes — long enough
  for a realistic install; the bound is for a setup that hangs, since one that dies releases the lock.
- **A wait that ends badly runs nothing.** An expired wait fails the step with `gave up after 30m0s
  waiting for another environment's setup of <repoDir> to finish; none of its setup statements ran`,
  and any other lock error fails it with that error; the walk moves on to the next checkout. Shutdown
  during the wait returns with the step left `running`, as a cancelled sequence leaves its in-flight
  step, so a terminating pod publishes no failure.

The lock is the pod-start walk's alone: `kc project setup` run by hand and the remote `/projects`
fan-out take none.

## Status semantics

The phase **continues through failures**: each step records its own status and the run proceeds. The
overall verdict is `failed` if any step failed, `succeeded` once every step is succeeded-or-skipped,
and `running` in between.

Each step keeps a **4 KiB tail** of its combined output in the status document — enough to see the
error, bounded so a chatty install cannot bloat `/status`.

Every transition publishes through `setupstatus.Holder.Replace`, which fires the `status-changed`
poke from inside the holder, under its own mutex, after the store — see
[../api/notifications.md](../api/notifications.md). `Snapshot` returns a deep copy including a fresh
step slice, so a reader can never alias the holder's state.

The **last** publish goes through `Holder.Finish` instead, which stores the status and marks it the
sequence's terminal one in the same write. That mark is what `GET /status` reports as `setupFinal`,
the one input to the controller's own "is this env's setup still running?" answer
([the projection rule](../../../controller/docs/state/status-derivation.md)) — `overall` cannot stand
in for it, reading `succeeded` in every gap between one step's outcome and the next step being
appended. Only
the paths that run to the end reach it: a sequence cancelled between steps or in either wait
returns early and marks nothing.

## The pod-log relay (D108)

Every **executed** step's full, untruncated combined output is relayed to the worker's own stdout —
the env pod's main container log, so it is findable in `kubectl logs` and Headlamp. The sink is an
injected `io.Writer`, distinct from the slog stream on stderr, and each block is framed:

```
===== setup step: <name> (<cmd>) — output begins =====
…
===== setup step: <name> — output end (status: <s>) =====
```

The 4 KiB tail is what the bot and controller can show; the pod log is where the whole transcript
lives, and the framing is what keeps it attributable when streams interleave. A walked step whose
lock wait gave up or errored runs nothing yet is relayed all the same, its transcript being the
wait's own lines. Three paths are not relayed: a skipped `apt-install` and a missing-cwd failure
spawn no subprocess and have nothing to relay, and a walked checkout whose manifest is malformed
carries its parse error to the status tail alone. The bot deep-links its "Setup failed" block to this log.
