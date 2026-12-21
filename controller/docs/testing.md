# Testing — controller

How the controller's suite is organized and what it has to assert before a change counts as
covered. The fakes, builders and sample data every test stands on are a shipped module with its own
doc — [test-harness.md](test-harness.md); the production idioms tests are written against are
[code-style.md](code-style.md).

"A feature without a test is incomplete." The suite runs with **no cluster and no network**: an
in-memory k8s API, a temp directory standing in for the ZFS share, and fakes at the GitHub and
worker boundaries. Never reach for a live cluster, real GitHub or a real worker from a test. git
itself is real where the controller runs it over a checkout: the launch-cwd tests drive it over
scratch repositories and fail where it is missing.

## One test module per source module

`controller/tests/` holds one `test_<module>.py` per module in `src/kubecoder_controller/` —
`test_environment_service.py`, `test_store.py`, `test_podcomposer.py`, `test_change_reconciler.py`,
`test_api.py`, and so on. Adding a feature means extending its module's test file, or adding the
matching one; a test with no obvious home is usually a sign the code has none either.

Pytest is configured once at the workspace root. `--import-mode=importlib` lets identically-named
test modules (`test_health.py`) coexist across the per-app test directories with no `__init__.py`
shims, and `testpaths` spans every member, so the whole workspace runs as one suite. Tests import
the app by its installed name (`from kubecoder_controller… import …`) and pull shared helpers with
`from .conftest import …`.

## API tests drive the real app through `TestClient`

`test_api.py` builds the wired app, wraps it in a FastAPI `TestClient`, and sends the bearer header
on every call. Two details are load-bearing:

- The client is constructed **without** a `with` block, so the app's lifespan never runs and no
  watch or daemon thread starts. The test drives the `LiveCache` directly instead, which is what
  makes an API assertion deterministic rather than a race against a background loop. The exception
  is the readiness case, which needs a watch to report *on* and starts one under the rule below.
- Assertions cover the status code, the camelCase JSON body, and — for a failure — that the
  response is `application/problem+json` carrying the expected `type` slug. A route that returns the
  right status with the wrong slug is a bug the bot renders straight to the operator.

An **endless** SSE route cannot be driven that way at all: both `TestClient` and httpx's
`ASGITransport` buffer by awaiting the app to completion, so a stream that never ends never returns.
`conftest.py`'s `drive_sse` drives the ASGI interface directly instead — it collects a requested
number of frames, can publish a change from a per-frame callback, and then delivers `http.disconnect`,
so the route's teardown is exercised on the real departure path. Its `on_open` hook fires once the
response has started, which is after the route attached its subscriber: that is how the fleet stream,
which opens with no `state` frame, is given its first change to carry. A refusal answered before the first
byte comes back through the same call, one frame long.

Most of these tests route through the shipped app builder, so the helper the bot depends on is
exercised by the controller's own suite rather than only by its consumer.

## A test that starts the watch takes its threads down

`WatchLoop.stop()` joins nothing ([state/watch.md](state/watch.md)), so a watch thread outlives the
test that started it, and the replay it runs on its way out reaches the notification manager after
that test's event loop has closed — a traceback printed by a test that already passed, which reads as
CI flakiness rather than as the harness leak it is.

So a test that starts a real `WatchLoop`, directly or by entering the app lifespan, wraps the start in
`parked_watch(...)` from `conftest.py`. It installs a `Watch` stand-in whose stream parks **untimed**
on the loop's own stop event, so the threads stay alive — liveness and staleness assertions still read
a running watch, and the activity clock stays where `start()` seeded it — instead of erroring into the
retry-and-replay path. A ceiling on that park would be a hazard rather than a safety net: one that
fired would end the stream *cleanly*, which sends `_run` down the reconnect path and produces the full
replay and re-seeded freshness clock the park exists to suppress. What bounds the teardown instead is
the way out — it stops the loop and joins both watch threads and the watchdog under a timeout it
asserts on, so a genuine hang fails loudly at the join. The production half of the same race is the
[notification manager's guard](surfaces/notifications.md).

### The invariant is enforced, not left to the rule

*No watch thread outlives its test* is checked for **every** test in the suite, by the autouse
`no_watch_thread_outlives_the_test` fixture in `conftest.py`, so a test that starts a loop by some
other idiom cannot silently reintroduce the surviving-thread replay. The guard enforces the
**invariant**, not the code shape: a start that is correct without going through `parked_watch` keeps
passing, and only a live thread fails.

- **It diffs thread objects, not names.** Thread names are global and the suite reuses them, so a
  name-based check smears one leak across every test that runs in the leaked thread's window instead
  of naming the test that made it. The guard snapshots the live `WatchLoop` threads before the test
  and judges what is new.
- **It matches the three names `WatchLoop.start()` uses exactly.** That is what keeps out the pooled
  AnyIO / `ThreadPoolExecutor` workers, which legitimately outlive a single test, and the suite's own
  test-local threads named `watch`. A test-local thread that *borrows* one of the three names is not
  excluded and does not need to be — its own test joins it, so it is finished before the diff is
  taken.
- **There is no grace window,** because a window is a hole in the check rather than a gentler form of
  it: the canonical leak — `stop()` with no join, which is what the app's own lifespan does — sits in
  `watch.py`'s retry backoff and replays `on_change` only when it expires, so a window of any width
  passes a test whose body ran that long and hands its live threads to the next one.
- **The one idiom that needs telling apart is the pre-armed stop flag** — a site that calls `stop()`
  before `start()`. `start()` has no early return on the flag, so such a site spawns all three threads
  and joins none, and a teardown sample alone would race them. The guard patches `WatchLoop.start` for
  the test and records the threads of a start whose flag was *already* set: those can never open a
  stream, so they alone are joined (bounded, and a hang there still fails), while everything else is
  judged the instant the test ends.

## What "covered" means

A change is covered when each of its paths is asserted through the harness:

- the **validation** path — a synchronous 4xx carrying the right problem slug;
- the **success** path — the right Kubernetes objects created or deleted, and the right
  `Environment` projection;
- the **failure** path — a recorded `error` status and the projection that carries it;
- any **status transition** it can cause, asserted on what reached the stream
  (`RecordingFleetHub.errored()` / `.transitions(env_id)`).

Pure helpers — status derivation, naming, quantity parsing, manifest reading — get direct unit
tests in their own `test_<module>.py` rather than being reached through an API call.

## The k8s faking policy is settled

The project rule is *fake only what we don't control*
([real-implementation-testing.md](../../docs/conventions/real-implementation-testing.md)). Kubernetes
is a controlled component, and the operator's accepted compromise for the controller is explicit:
the in-memory API-group fakes (`FakeCoreV1`, `FakeMetricsV1`) back the unit suite, and
behaviour a fake cannot prove — scheduling, deletion timing, admission — is **verified live against
the real cluster**, which the sandbox kubeconfigs make an expected step rather than an optional one.

The metrics fake is the newest and inherits the same split. It can prove how the controller *reacts*
to an unavailable `metrics.k8s.io` — each tier degrading to `null` independently — but not that the
real APIService returns what the parser expects, nor which of 403 / 404 / 503 the cluster actually
serves; those belong to the live pass.

That compromise is settled; it is not re-argued per slice, and the two fakes above are its whole
extent. Extending one of them to cover new surface is fine. Introducing a *new* fake of a component
we control is not — that is the divergence to raise, not to quietly widen.
