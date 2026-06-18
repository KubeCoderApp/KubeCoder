# Code style

The worker is a small Python 3.13 FastAPI app. Style is enforced by ruff (config in the
workspace root `/work/KubeCoder/pyproject.toml`); the rules below describe what the existing
code actually does so new code matches it.

## Linting (ruff)

- `target-version = "py313"`, `line-length = 100`.
- Lint select set: `E`, `W`, `F` (pycodestyle + pyflakes), `I` (isort), `B`
  (flake8-bugbear), `C4` (comprehensions), `UP` (pyupgrade). Write py313-modern code:
  `X | None` unions (not `Optional[X]`), built-in generics (`list[str]`, `dict[str, object]`),
  `collections.abc` for `Callable` / `Mapping`.
- isort treats `kubecoder_contracts`, `kubecoder_controller`, `kubecoder_worker`,
  `kubecoder_bot` as first-party. The observed import grouping is: stdlib, then
  `kubecoder_contracts` (third-party-ish block), then `kubecoder_worker` relative imports —
  see `app.py` / `setup/claude.py` for the canonical ordering.
- Run `uv run ruff check .` before committing. There is no separate type-checker in the
  pipeline; type hints are for clarity, not a gate.

## Type hints

- Every module starts with `from __future__ import annotations` (universal across `src/` and
  `tests/`). Annotate every function signature, including `-> None`.
- Dataclasses model resolved state: `WorkerSettings` (`input.py`) and `WorkerContext`
  (`context.py`) are `@dataclass`; immutable value objects use `@dataclass(frozen=True)`
  (`WorkerSettings`, `ClaudeMdContext`). Prefer a frozen dataclass over a dict for structured
  in-process state.
- When a `kubecoder-contracts` model field is typed looser than the call site (e.g. a JSON
  record read off disk), use a narrow `# type: ignore[arg-type]` on that single line rather
  than loosening the signature — see `capabilities/claude_code.py`.

## Error handling

- API errors go through `errors.ProblemException` → RFC 9457 `application/problem+json`. Raise
  `ProblemException(status, ProblemType.<slug>, title)`; never return ad-hoc error dicts. The
  worker only ever raises `unauthenticated` (401), `capability_unavailable` (409), and
  `internal` (500).
- Setup steps shelling out use `setup/_run.py:run`, which raises `RuntimeError` with the
  command + captured stderr on a non-zero exit. A raised exception from a step is caught by
  `steps.run_setup`, which records it on `/readyz` and stops the run — so "fail loudly" is the
  correct behaviour for a setup step.
- Broad `except Exception` is used **only** where a failure must not crash a background loop
  (the status writer) or must be surfaced rather than propagated (the setup runner); both
  carry a `# noqa: BLE001` with a one-line justification. Do not add bare/broad excepts
  elsewhere.
- Reading optional on-disk state swallows the *specific* expected errors only
  (`FileNotFoundError`, `json.JSONDecodeError` in `session.py`), returning an empty default.

## Logging

- Module-level `logger = logging.getLogger(__name__)`; `main.py` calls `logging.basicConfig`
  once with a timestamped format. Never `print`.
- Log at `INFO` for lifecycle milestones (step start, "rendered CLAUDE.md", "starting
  tunnel"), `WARNING` for recoverable degradations (over-long tunnel name truncated, resume
  didn't survive → fresh fallback), and `logger.exception(...)` inside the broad-except
  handlers so the traceback is captured.
- Use `%`-style lazy args (`logger.info("worker serving env %s on :%d", env_id, port)`), not
  f-strings, in log calls.

## Docstrings

Every module opens with a short docstring that states what it does **and** cites the relevant
DNNN decision / `worker.md` requirement (e.g. `setup/claude.py`, `auth.py`). Keep that
convention: a new module's docstring should anchor it to the spec it implements.
