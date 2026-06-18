# Testing

A feature without a test is incomplete. Tests gate readiness, auth, the setup state machine,
and every capability the worker exposes.

## Layout

- All tests live in `worker/tests/`, flat (no nested packages). One `test_<module>.py` per
  source module: `test_api.py`, `test_health.py`, `test_input.py`, `test_fsutil.py`,
  `test_status.py`, `test_steps.py`, `test_claude_md.py`, `test_setup_claude.py`,
  `test_setup_github.py`, `test_tunnel.py`.
- The suite runs under pytest with `--import-mode=importlib` (set in the root
  `pyproject.toml`), so identically-named test modules can coexist across the per-app test
  dirs without `__init__.py` shims. Do not add `__init__.py` to `tests/`.

## Running

```bash
uv run pytest worker     # this app only
uv run pytest            # the full workspace suite
```

## Fixtures (`tests/conftest.py`)

Two factory fixtures back almost every test:

- **`make_settings`** → a callable building a `WorkerSettings` with sane defaults
  (`control_token="env-token"`, tunnel enabled, `github_level="rw"`, `env_id="ns-proj-abc123"`,
  `cwd="proj"`). Override per test via kwargs: `make_settings(home=tmp_path)`,
  `make_settings(github_level="none")`, `make_settings(tunnel=False)`,
  `make_settings(tunnel_name="…")`, `make_settings(status_file=…)`.
- **`make_context`** → builds a full `WorkerContext` (via `build_context`) from those
  settings, used by anything that needs the wired-together capabilities.

Prefer extending these factories over hand-constructing `WorkerEnvConfig` /
`WorkerSettings` inline. Pass real `tmp_path` dirs for `home` / `work_root` / `status_file`
whenever a test touches the filesystem.

## API tests — `TestClient`

`test_api.py` / `test_health.py` / `test_tunnel.py` drive the app through FastAPI's
`fastapi.testclient.TestClient` against `create_app(ctx)`. The standard pattern to get a
*ready* app: build an empty `SetupState([])`, `run_setup([], state)` (no steps → immediately
ready), assign `ctx.setup_state = state`, then `TestClient(create_app(ctx))`. The auth header
is `AUTH = {"Authorization": "Bearer env-token"}`, matching the fixture token. Assert on both
status code and the problem+json `type` slug / `content-type` for error paths.

## Faking I/O — no real binaries or network

The CI image has no `git`/`tmux`/`code`, and tests must be hermetic, so external effects are
always faked:

- **subprocess / git** — `test_setup_github.py` monkeypatches the module's `run` symbol with a
  `_RunRecorder` that captures command lists; assertions are made on the recorded command
  lines, plus real files the step writes (`.git-credentials` content + `0o600` mode) under
  `tmp_path`.
- **tmux / launch flow** — `test_setup_claude.py` monkeypatches `tmux_session_alive`,
  `read_session_record`, `run`, and `_session_survived` on the `setup.claude` module to drive
  the resume → survival-check → fresh-fallback logic without launching anything. A `_FakeClock`
  (patched over the module's `time`) makes the settle-window polling deterministic — `sleep`
  advances `monotonic` instead of waiting, so no test actually sleeps.
- **tunnel** — `test_tunnel.py` exercises the parse/state core by feeding raw CLI stdout lines
  to `CodeTunnel._handle_line` (with a `# noqa: SLF001`) and asserting the resulting
  `TunnelState`; the shared-auth seed/writeback is checked against real `tmp_path` dirs. The
  tunnel process itself is never spawned in tests.
- **filesystem** — `test_fsutil.py` builds a real tree under `tmp_path` and asserts
  `mirror_dir` copies contents + file mode. `test_status.py` asserts the atomic write leaves
  no `.tmp` leftover.

When a step reads/writes config (`~/.claude/CLAUDE.md`, `settings.json`, `.claude.json`,
session record), point `home` at `tmp_path` and assert on the file the step produced.

## What "covered" means

A change is covered when: each new branch of behaviour has a test (success **and** the failure
/ skip / fallback path), error responses assert the status code *and* the problem+json `type`,
and any external command or file effect is verified through a recorder/fake or a real
`tmp_path` artifact — never by hitting a live binary, network, or the real home dir.
