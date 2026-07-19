# Code style — controller

*Required reading for every plan.* Lint is enforced; type hints and the error/logging idioms
below are how the existing code reads — match them.

## Ruff

Config is at the workspace root (`/work/KubeCoder/pyproject.toml`), so it governs the
controller too. There is no separate per-app ruff config.

- `target-version = "py313"`, `line-length = 100`.
- Selected rule families: `E`, `W` (pycodestyle), `F` (pyflakes), `I` (isort), `B`
  (bugbear), `C4` (comprehensions), `UP` (pyupgrade).
- isort treats the workspace packages as first-party:
  `kubecoder_contracts`, `kubecoder_controller`, `kubecoder_worker`, `kubecoder_bot`. Import
  order is stdlib → third-party → first-party → local (`from .module import ...`).
- Run it with `uv run ruff check .`. Fix every finding before handing work back; a `# noqa`
  must be specific (e.g. `# noqa: BLE001`) and carry an inline reason — see error handling.

There is **no** type-checker step (no mypy/pyright in the pipeline) and **no** ruff
`format`/black step. Keep formatting ruff-clean by hand; the check command is lint-only.

## Type hints

- Every module starts with `from __future__ import annotations`; annotate every function
  signature (params + return), including `-> None`.
- Prefer builtin generics and `X | None` over `Optional`/`Dict`/`List` (the `UP` rules will
  flag the old forms). Use `collections.abc` for `Callable`/`Mapping`/`AsyncIterator`.
- The k8s client's payloads are untyped k8s objects, so `from typing import Any` and
  `dict[str, Any]` are the honest types there (see `k8s.py`, `podcomposer.py`); don't invent
  Pydantic models for raw k8s specs — profile/service container specs are deliberately kept as
  `dict[str, Any]` (`config.py`).
- Use `@dataclass(frozen=True)` for small internal value objects (`live.py`'s snapshots,
  `podcomposer.ComposedEnv`). Wire/config models are Pydantic
  (`kubecoder_contracts.CamelModel` for the wire; `config.ConfigModel` for the config file).

## Error handling

- The REST boundary speaks RFC 9457 problem+json. Raise `errors.ProblemException(status,
  ProblemType.<slug>, title, detail=..., extensions=...)`; the registered handler renders the
  `Problem` body with the right content type. Never return ad-hoc error dicts or raise
  `HTTPException`.
- `ProblemType` slugs come from `kubecoder_contracts` (`not_found`, `validation_error`,
  `conflict`, `admission_blocked`, `namespace_not_whitelisted`, `unauthenticated`,
  `worker_unreachable`, `internal`). Pick the existing slug; don't stringly-type a new one.
- A problem's `title`/`detail` are **operator-facing copy** — the bot renders them verbatim into
  the chat. Never pass a library exception into them: `detail=str(exc)` on an `httpx` error leaks
  the pod IP, the internal URL and an MDN link to the operator. Log the raw text instead (see
  `sessions.py`/`projects.py`/`tunnel.py`'s `_unreachable` / `_worker_origin`) and omit `detail`
  when the `title` already says everything. Full posture:
  [`docs/architecture/errors.md`](architecture/errors.md).
- Validate **synchronously** in the request path so the caller gets an immediate 4xx, then do
  slow work async (`environment_service.create` validates then `executor.submit`s the
  bring-up). A failure in the async half has no pod to read a phase from, so it is *recorded*
  on `metadata.json` (`_record_error` → status `error`), not raised.
- A broad `except Exception:` is allowed **only** at a few designed-resilient seams — the
  async bring-up/teardown, the event-emitter thread, the watch loop, `/readyz` reachability —
  and each carries `# noqa: BLE001` with a reason comment. Everywhere else, catch the specific
  exception (`ApiException` + check `.status`; `httpx.HTTPStatusError`/`RequestError`;
  `yaml.YAMLError`; `json.JSONDecodeError`).
- Translate library exceptions at the layer boundary: the k8s client maps `ApiException`
  status 404→`None` / 409→replace; services map their domain errors (`GitError`,
  `ManifestInvalid`, `WorkerUnreachable`, `GithubUnavailable`) into the right
  `ProblemException` or recorded error.

## Logging

- Module-level `logger = logging.getLogger(__name__)`; no print, no custom logger names.
- `logging.basicConfig` is set once in `main.py` only.
- Use `%`-style lazy args, never f-strings, in log calls:
  `logger.info("env %s composed and applied", env_id)`.
- `logger.exception(...)` inside the resilient `except` seams (it captures the traceback);
  `logger.warning(...)` for recoverable/expected degradation (a token that can't read a
  namespace, a non-root chown that no-ops in tests), `logger.error(...)` for a dropped event
  after retries. Never log secrets/tokens.
