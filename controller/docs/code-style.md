# Code style — controller

The mechanical style every module under `controller/src/kubecoder_controller/` follows: what the
linter enforces, what it does not, and the type-hint, error-handling and logging idioms the existing
code reads in. The error *taxonomy* — which slug means what, and its status mapping — is
[architecture/errors.md](architecture/errors.md); the test-side conventions are
[testing.md](testing.md).

## Ruff is the only gate on style

One config governs the whole workspace, at `/work/KubeCoder/pyproject.toml`, for the linter and the
formatter alike. There is no per-app ruff config, so a rule change here reaches the controller, the
bot, the contracts package and the tooling in the same edit.

- `target-version = "py313"`, `line-length = 100`, and a `[tool.ruff.format]` section at defaults.
- Selected rule families: `E`, `W` (pycodestyle), `F` (pyflakes), `I` (isort), `B` (bugbear), `C4`
  (comprehensions), `UP` (pyupgrade).
- isort treats the workspace packages as first-party — `kubecoder_contracts`,
  `kubecoder_controller`, `kubecoder_bot`, `kubecoder_mcp` — so import order is stdlib →
  third-party → first-party → local (`from .module import …`).

Wrapping and layout are **not** hand-kept: `ruff format` owns them and `ruff format --check .` gates
them beside `ruff check .`, so a module's shape is whatever the formatter makes of it. The rule, and
the `# fmt:` escape hatch for a layout worth pinning, live with the workspace-wide ruff config in
[uv-workspace.md](../../docs/conventions/uv-workspace.md) (D240).

A `# noqa` is always specific (`# noqa: BLE001`) and always carries an inline reason. Note that the
codes most often seen on one — `BLE001`, `FBT001/2` — are outside the selected families, so those
markers suppress nothing: they are a reviewable declaration that the author knew the rule and chose
against it. Deleting one silently is deleting an argument.

## No type checker is configured

Nothing in the workspace declares mypy or pyright: not the root `dev` dependency group, not
`controller/pyproject.toml`, not `uv.lock`, and no tool section anywhere. Neither CI's validate
stage nor `controller/tools/run_tests.py` runs one — both gate on `ruff check`,
`ruff format --check` and `pytest`, nothing else. An ad-hoc `mypy` run is possible and
leaves a gitignored `controller/.mypy_cache/` behind, but nothing pins its version, settings or
ignore list — its output is a private signal to whoever ran it, never a gate, and a session is not
expected to make it clean.

Annotations are therefore exhaustive **by convention**, held up by review rather than by a checker,
which is why the rules below are obligations rather than things the tooling will catch.

## Type hints

- Every module starts with `from __future__ import annotations`; annotate every function signature,
  parameters and return, including `-> None`.
- Prefer builtin generics and `X | None` over `Optional`/`Dict`/`List` (the `UP` rules flag the old
  forms). Use `collections.abc` for `Callable`/`Mapping`/`AsyncIterator`.
- The k8s client's payloads are untyped k8s objects, so `from typing import Any` and
  `dict[str, Any]` are the honest types there (`k8s.py`, `podcomposer.py`). Don't invent Pydantic
  models for raw k8s specs — profile and service container specs stay `dict[str, Any]` in
  `config.py` precisely so an operator-authored block passes through unmangled.
- Use `@dataclass(frozen=True)` for small internal value objects (`live.py`'s snapshots,
  `podcomposer.ComposedEnv`). Wire and config models are Pydantic — `kubecoder_contracts.CamelModel`
  for the wire, `config.ConfigModel` for the config file.

## Error handling

- The REST boundary speaks RFC 9457 problem+json. Raise
  `errors.ProblemException(status, ProblemType.<slug>, title, detail=…, extensions=…)` and let the
  registered handler render the body with the right content type. Never return an ad-hoc error dict
  and never raise `HTTPException`. Pick an existing `ProblemType` member — the slugs are a closed
  contract enum, not strings to invent at a call site.
- A problem's `title`/`detail` are **operator-facing copy**: the bot renders them verbatim into the
  chat. Never pass a library exception into them — `detail=str(exc)` on an `httpx` error leaks the
  pod IP, the internal URL and an MDN link to the operator. Log the raw text instead (the
  `_unreachable` / `_worker_origin` helpers in `sessions.py`, `projects.py`, `tunnel.py`) and let
  the `detail` carry what the operator should do next — a refusal whose cause you cannot narrow
  still says what to try. Copy raised from more than one module is shared, not copied
  ([architecture/errors.md](architecture/errors.md)).
- Validate **synchronously** in the request path so the caller gets an immediate 4xx, then do the
  slow work async (`environment_service.create` validates, then submits the bring-up). A failure in
  the async half has no pod to read a phase from, so it is *recorded* on `metadata.json` and derives
  status `error` rather than being raised at a caller who has already gone.
- Translate library exceptions at the layer boundary: `k8s.py` maps `ApiException` 404 → `None` and
  409 → replace; services map their own domain errors (`GitError`, `ManifestInvalid`,
  `WorkerUnreachable`, `GithubUnavailable`) into a `ProblemException` or a recorded error.
- A broad `except Exception:` is allowed only where the alternative is losing a whole subsystem to
  one item's failure: a daemon-loop pass or a per-env iteration inside it, a watch-hook observer, a
  long-lived subscriber task, the async bring-up/teardown, a
  best-effort push whose failure is not the caller's problem, the fail-closed auth read-back, and
  `/readyz` reachability. Everywhere else, catch the specific exception — `ApiException` plus a
  `.status` check, `httpx.HTTPStatusError`/`RequestError`, `yaml.YAMLError`, `json.JSONDecodeError`.

## Logging

- Module-level `logger = logging.getLogger(__name__)`; no `print`, no custom logger names.
  `logging.basicConfig` is called once, in `main.py`.
- Use `%`-style lazy args, never f-strings: `logger.info("env %s composed and applied", env_id)`.
- Level follows outcome, not effort: `logger.exception(...)` inside a resilient `except` seam (it
  captures the traceback), `warning` for recoverable degradation an operator might need to find,
  `debug` for an expected result whose operator-facing copy already explains it, `error` for
  something given up on, such as an event dropped after its retries. Never log a secret or a token.
- Tag a log line with the env it concerns. A transport error stringifies to "All connection attempts
  failed" and names neither the env nor the pod, so without `env=%s` the line cannot be tied back to
  anything.
