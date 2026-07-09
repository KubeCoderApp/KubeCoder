# Testing — controller

"A feature without a test is incomplete." The controller's tests run with **no cluster and no
network**: a fake k8s API, a temp ZFS directory, and a fake repo fetcher stand in for every
external dependency. Match that — never reach for a live cluster, real GitHub, or a real
worker in a test.

## Organization

- Tests live in `controller/tests/`, one `test_<module>.py` per source module
  (`test_environment_service.py`, `test_store.py`, `test_podcomposer.py`, `test_capacity.py`,
  `test_events.py`, `test_api.py`, …). Add a feature → extend its module's test file (or add a
  matching one).
- Pytest config is at the workspace root: `addopts = "--import-mode=importlib"` and
  `testpaths` span all members, so identically-named modules (`test_health.py`) can coexist
  across apps without `__init__.py` shims. Tests import the package by its installed name
  (`from kubecoder_controller... import ...`) and pull shared helpers `from .conftest import
  ...`.
- Run this app's suite with `uv run pytest controller`; the whole workspace with
  `uv run pytest`.

## Fixtures + builders (`conftest.py`)

Reuse these — they are the standard way to stand up a realistic runtime:

- **`config`** — a `ControllerConfig` parsed from `SAMPLE_CONFIG` (a `claude-dev` profile, a
  `postgres` + `minio` service catalog, a whitelist of `pvginkel`/`netide`, placement
  labels/tolerations, a `srvk8s4` cap of 2 envs). **`settings`** — a `Settings` with
  `api_token="test-token"`. **`metadata_store`** — a `MetadataStore` rooted at `tmp_path/zfs`.
- **`SAMPLE_MANIFEST`** — a representative on-disk manifest (profile, ref, services with an
  exposed port, app port, named secret).
- **`write_env(store, env_id, repo, *, op=, manifest=, worker_status=, created_at=)`** —
  materialises a full env folder on the temp share: `metadata.json` + the on-disk manifest in
  the primary checkout + (optionally) the worker status file. This is how you seed an existing
  env for read/lifecycle tests.
- **`make_context(config, settings, metadata_store, *, core_v1=, repo_items=, git=)`** — wires
  a complete `ControllerContext` from fakes (it re-aligns the config's ZFS mount path to the
  metadata store's temp root via `storage_aligned_config`, so storage + metadata write to the
  same place). Pass it to `create_app(context)` for an API test.

## Fake k8s — `FakeCoreV1`

A stand-in for `CoreV1Api`: list/read pods/services/nodes for the read paths, plus recording
create/replace/delete for the per-env CRUD the lifecycle + tunnel flows exercise. Reads of an
absent object raise a 404 `ApiException`, so the real `K8sClient`'s create-or-replace and
tolerant-delete logic runs against it. Created objects are kept in `config_maps` / `secrets` /
`services_named` / `pods_named`; deletions append to `deleted` as `(kind, name)`. Assert
against those (e.g. `assert env_id in context.k8s.core_v1.pods_named`,
`assert {kind for kind, _ in core.deleted} == {"pod", "service", "secret", "config_map"}`).

## Other fakes + the inline executor

- **`InlineExecutor`** — an `Executor`-shaped stub whose `submit` runs the work
  **synchronously**, so a test can assert on the result of an async bring-up/teardown
  deterministically (the create returns `provisioning`, then the inline bring-up has already
  applied the pod). Production wiring uses a real `ThreadPoolExecutor`.
- **`RecordingGit` / `WritingGit`** — `GitClient`-shaped stubs that record clone/checkout
  calls without touching git; `WritingGit` can write a manifest into the primary checkout (and
  rewrite it on `checkout` to simulate a `ref:` default-branch redirection) or raise
  `GitError`.
- **`FakeRepoFetcher`** — returns a fixed `list[RepoItem]` for repo-discovery tests.
- **`CaptureEmitter` / `FakeEmitter`** — collect emitted `EventEnvelope`s instead of POSTing,
  so event assertions read `[e.type for e in emitter.events]`. The real `EventEmitter` is
  tested directly by injecting a `send=` callable + `sleep=lambda _s: None` (no real HTTP, no
  real backoff sleeps).

## API tests — `TestClient`

`test_api.py` builds the context with `make_context`, drives the `LiveCache` directly
(`context.cache.set_pod(env_id, LivePod(phase="Running", ready=True, ...))`) instead of
running the watch threads — the client is constructed **without** a `with` block, so the
lifespan/watch never starts. Send the bearer header (`AUTH = {"Authorization": "Bearer
test-token"}`); assert status codes, the camelCase JSON body, and that error responses are
`application/problem+json` with the expected `type` slug.

## What "covered" means

A change is covered when its behaviour is asserted through these fakes: the validation path
(synchronous 4xx with the right problem slug), the success path (the right k8s objects
created/deleted + the right `Environment` projection), the failure path (a recorded `error`
status + the matching event), and any status-transition events. Pure helpers (status
derivation, naming, quantity parsing, manifest reading) get direct unit tests in their own
`test_<module>.py`.

## Faking policy (settled)

Fake only what we don't control (root `docs/conventions/real-implementation-testing.md`). For k8s
the accepted approach (operator, 2026-07-04) is: `FakeCoreV1` backs the unit suite, and behavior
against the **real cluster is verified live** — the sandbox kubeconfigs make live tests expected,
not optional, for changes whose k8s behavior a fake can't prove (scheduling, deletion timing,
admission). This compromise is settled — don't re-litigate it per slice (a structured real-k8s
suite tier is parked as Triage #148). Maintaining `FakeCoreV1` for new reconcile surface is fine;
introducing NEW fakes of other controlled components is not.
