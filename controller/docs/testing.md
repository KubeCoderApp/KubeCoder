# Testing — controller

How the controller's suite is organized and what it has to assert before a change counts as
covered. The fakes, builders and sample data every test stands on are a shipped module with its own
doc — [test-harness.md](test-harness.md); the production idioms tests are written against are
[code-style.md](code-style.md).

"A feature without a test is incomplete." The suite runs with **no cluster and no network**: an
in-memory k8s API, a temp directory standing in for the ZFS share, and fakes at the GitHub and
worker boundaries. Never reach for a live cluster, real GitHub or a real worker from a test.

## One test module per source module

`controller/tests/` holds one `test_<module>.py` per module in `src/kubecoder_controller/` —
`test_environment_service.py`, `test_store.py`, `test_podcomposer.py`, `test_events.py`,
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
so the route's teardown is exercised on the real departure path. A refusal answered before the first
byte comes back through the same call, one frame long.

Most of these tests route through the shipped app builder, so the helper the bot depends on is
exercised by the controller's own suite rather than only by its consumer.

## A test that starts the watch takes its threads down

`WatchLoop.stop()` joins nothing ([state/watch.md](state/watch.md)), so a watch thread outlives the
test that started it, and the replay it runs on its way out reaches the notification manager after
that test's event loop has closed — a traceback printed by a test that already passed, which reads as
CI flakiness rather than as the harness leak it is.

So a test that starts a real `WatchLoop`, directly or by entering the app lifespan, wraps the start in
`parked_watch(...)` from `conftest.py`. It installs a `Watch` stand-in whose stream parks on the
loop's own stop event, so the threads stay alive — liveness and staleness assertions still read a
running watch, and the activity clock stays where `start()` seeded it — instead of erroring into the
retry-and-replay path. On the way out it stops the loop and joins both watch threads and the watchdog
under a bounded timeout it asserts on: a teardown that could hang is worse than the noise it removes.
The production half of the same race is the [notification manager's guard](surfaces/notifications.md).

## What "covered" means

A change is covered when each of its paths is asserted through the harness:

- the **validation** path — a synchronous 4xx carrying the right problem slug;
- the **success** path — the right Kubernetes objects created or deleted, and the right
  `Environment` projection;
- the **failure** path — a recorded `error` status and the event that announces it;
- any **status transition** it can cause, asserted on the captured envelopes.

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
