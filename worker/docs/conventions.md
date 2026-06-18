# Conventions

The worker's structural patterns, each grounded in a real file. The worker is the in-pod
half of surface ③ (`../KubeCoderSpecs/api/worker-api.md`); it consumes config declaratively
and exposes a per-env-token REST API — there is no worker→controller call anywhere.

## Wiring: settings → context → app

Startup flows through one chain (`src/kubecoder_worker/main.py`):
`load_settings()` → `build_context(settings)` → `build_steps(context)` →
`SetupState([...])` → `create_app(context)`, then setup runs in a background thread and
`uvicorn.run` serves the API and holds the pod open.

- **`WorkerSettings`** (`input.py`) is the single frozen-dataclass bag of resolved runtime
  inputs (env config + pod env). Add new runtime inputs here, with derived values as
  `@property` (e.g. `launch_cwd`, `vscode_shared_dir`, `tunnel_enabled`), not scattered
  `os.environ` reads in capability code.
- **`WorkerContext`** (`context.py`) is the wired-together runtime: settings + capability
  handlers (`ClaudeCode`, `CodeTunnel`) + the `SetupState` (assigned once the step list is
  known). The API, the setup thread, and the status writer all share this one object.

## Route → capability structure

`app.py` is a thin route layer built by `create_app(context)`; routes hold **no logic** —
they delegate to a capability handler under `capabilities/` and return a
`kubecoder-contracts` response model:

- `/healthz`, `/readyz` are unauthenticated (k8s probes); `/readyz` is the load-bearing
  env-ready signal and returns 503 until `setup_state.snapshot().ready`.
- `/status`, `/capabilities/claude-code`, and the `code-tunnel` endpoints all carry
  `dependencies=[Depends(require_token)]` and delegate to `context.claude_code` /
  `context.code_tunnel`.
- A capability handler is a class taking `WorkerSettings` (or the context) and exposing
  `status()` plus any actions: `capabilities/claude_code.py` (read-only — `status()` only,
  per the MVP) and `capabilities/code_tunnel.py` (`status()` / `start()` / `stop()`, guarded
  by `enabled`). New capabilities follow this shape: a class under `capabilities/`, a contract
  response model, a thin route in `app.py`.

## Per-env-token bearer auth

`auth.py` defines `make_token_dependency(expected_token)` → a FastAPI `require_token`
dependency. It parses the `Authorization: Bearer <token>` header, `secrets.compare_digest`s
it against `settings.control_token` (constant-time), and raises
`ProblemException(401, ProblemType.unauthenticated, …)` on missing / malformed / mismatched /
unset-expected token. Wire auth on a route via `dependencies=[Depends(require_token)]`, never
by hand-parsing the header in the route (D004).

## problem+json errors

`errors.py` is the only error path: `ProblemException(status, ProblemType.<slug>, title)` is
caught by `problem_exception_handler` (registered in `create_app`) and serialized as RFC 9457
`application/problem+json` from the shared `Problem` contract model. The worker's slug set is
`unauthenticated` (401), `capability_unavailable` (409), `internal` (500) — see the
capability-unavailable raise in `app.py` (`_require_tunnel_enabled`).

## The input contract (ConfigMap + Secret + pod env)

`input.py:load_settings(environ, env_json_path=)` is the one place config enters. It reads the
mounted `WorkerEnvConfig` from `/etc/kubecoder/env.json` (overridable via `KUBECODER_ENV_JSON`)
and overlays pod env: `KUBECODER_CONTROL_TOKEN` (the per-env bearer), `KUBECODER_CONTROL_PORT`
(pod env wins over the contract default), `HOME` (the shared ZFS home), `KUBECODER_WORK_ROOT`,
`GH_TOKEN`, `VSCODE_CLI_DATA_DIR`, `KUBECODER_STATUS_FILE`. The worker **never** fetches from
the controller — everything arrives declaratively (D003). There is no `repo`/`ref` in the
contract: the controller clones under `/work` before composing the pod (D045), so the worker
config carries only the env's *behaviour*.

## In-pod control port

The control port is `44555` (`DEFAULT_CONTROL_PORT` in `input.py`, D063) — high/reserved so it
never collides with a catalog service or app port in the shared pod network namespace. It is a
fallback only: the kubelet stamps the real port via `KUBECODER_CONTROL_PORT`, which wins. The
API is reached on the pod IP, in-cluster, and is **not** in the env LB Service.

## The setup state machine

`steps.py` holds the gating machine: a `Step` is `(name, run: Callable[[], None],
enabled=True)`; `run_setup(steps, state)` runs them in order, marking each
`in_progress`/`done`/`skipped`, and on the first raised exception records `failed` + the error
and stops — leaving the worker not-ready (so the pod never goes Ready over a broken setup).
`SetupState` is lock-guarded and snapshots to a `ReadyzReport`. `setup/__init__.py:build_steps`
is the **single** place that defines the order and which steps are enabled:
`github-auth → setup-hooks → render-claude-md → launch-claude → (optional) start-tunnel`. There
is no clone step — the controller clones (D045). Add or reorder steps only here.

### Setup step modules (`setup/`)

- `setup/_run.py:run` — the shared subprocess wrapper (logs, captures, raises `RuntimeError`
  with stderr on failure). All step shell-outs go through it.
- `setup/github.py` — wires `GH_TOKEN` into git auth at the env's level; ro-vs-rw is enforced
  by the **token scope the controller injects**, not worker logic (the worker installs
  whatever `GH_TOKEN` it gets). Level `none`/no-token wires identity + `safe.directory` only.
- `setup/hooks.py` — runs the manifest's `setup:` commands in `launch_cwd` via the shell.
- `setup/claude.py` — renders `~/.claude/CLAUDE.md`, installs the `SessionStart` hook +
  unattended-launch settings, and launches/resumes Claude in tmux. Launch logic does a
  resume → survival-check → fresh-fallback dance (D049): a `--resume` of a non-resumable id
  collapses the tmux session, so it falls back to fresh; a fresh launch that still won't stay
  up raises so `launch-claude` fails on `/readyz`.

## Claude session record + tmux

`session.py` centralizes the tmux session name (`TMUX_SESSION = "claude"`) and the
`SessionStart` record path — `<work_root>/.kubecoder/session.json`, **per-env** under `/work`,
**not** in the shared home (the home is shared across all env pods, so a per-env resume id
must not be clobbered — D061). `read_session_record` / `tmux_session_alive` are the shared
readers used by both `setup/claude.py` and `capabilities/claude_code.py`.

## CLAUDE.md rendering

`claude_md.py` renders `~/.claude/CLAUDE.md` from the single packaged Jinja2 template
`templates/CLAUDE.md.j2` (D054) against a frozen `ClaudeMdContext`
(`env_id`, `cwd`, `github_level`, `code_tunnel_auto_start`, `facts`). The template ships as
package data (loaded via `importlib.resources.files`), so it survives a wheel install. Edit
the agent preamble in the `.j2` template (capability conditionals live there), not in code.

## Filesystem helpers

`fsutil.py` provides `mirror_dir` / `copy_file` for the shared-identity dirs. `mirror_dir`
copies contents + file mode but **never** touches directory metadata — the shared store's root
may be owned by a different uid, and `shutil.copytree`'s dir `copystat` would `PermissionError`
on a foreign-owned dir. Use these (not `shutil.copytree`) when mirroring into the shared home.

## The ZFS status file

`status.py:StatusWriter` writes a small JSON status file (phase, session id/state, tunnel
state) to `settings.status_file` on a 15s timer, atomically (tmp + `os.replace`). The
controller reads it for its archival reconcile — it never calls the worker for this (D002/D034).
The write loop swallows exceptions (`logger.exception`) because the file is best-effort.

## Contracts

All wire models — request/response bodies, the input contract, enums, the `Problem` shape —
come from the shared `kubecoder_contracts` workspace package (`WorkerEnvConfig`,
`WorkerStatus`, `ReadyzReport`, `ReadyStep`, `StepStatus`, `ClaudeCodeStatus`, `TunnelStatus`,
`TunnelState`, `Problem`, `ProblemType`, `GithubLevel`, …). Never redefine a wire shape locally
or hand-roll its JSON: add/extend the model in `kubecoder-contracts` and import it. The worker's
own dataclasses (`WorkerSettings`, `WorkerContext`, `ClaudeMdContext`) are *in-process* state,
not wire types, and stay local.
