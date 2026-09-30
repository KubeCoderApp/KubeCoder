"""Remote project-command wire shapes — the endpoints that list an env's projects and run
`kc project <verb>` in an env pod (D152).

The north-facing MCP adapter's project tools (`list_projects`, plus
`build_project` / `test_project` / `lint_project` / `setup_project`) drive them: the controller's
`GET /environments/{envId}/projects` answers the env-wide project list itself, and `POST
/projects/{verb}` runs a `kc project` verb over the controller→worker path. These are the flat
wire shapes those endpoints exchange, defined once here. The list pair is the controller's alone;
the run pair (`ProjectCommandRequest` / `ProjectCommandResult`) is projected to Go via codegen
(D067), so the worker (surface ③) and controller (surface ①) mirror it identically. See
docs/api/worker-api.md and docs/api/controller-api.md.

Unlike `ProjectManifest` (D148, `project.py`) — the author-facing `.kubecoder/project.yaml`
schema of record, deliberately kept OUTSIDE the Go-codegen closure because its `str | list[str]`
verb union has no faithful Go projection — these views are **flat** (plain `str`/`int`/`bool`
fields plus a list of flat objects), so the run pair projects cleanly and JOINS the worker Go
closure, its golden fixtures, and the CN-07 route inventory (see docs/go-codegen.md).

**No MCP tool-def model is defined here.** The north-facing MCP adapter (D151, slice 076) is
Python and registers its tools in-process against the MCP SDK, reusing these contract models
directly as tool arg/return types — there is no second-language consumer to codegen a tool
definition for. This contrasts with the in-pod worker MCP server (`mcp.py` → `tool_definitions()`
→ `worker/internal/mcp`), which is contract-sourced only because the Go server cannot introspect
the pydantic models.
"""

from __future__ import annotations

from pydantic import Field

from ._base import CamelModel


class ProjectView(CamelModel):
    """One row of the env-wide project list — a `.kubecoder/project.yaml` component projected
    for the MCP `list_projects` tool.

    `project` is the component name (the `projects:` map key: `root` = the repo itself, else a
    folder name). `description` is the component's human summary (absent when the manifest omits
    it). `cwd` is the effective `/work`-relative working dir the verbs run in — the
    `ProjectComponent.cwd` default (= the component key) already resolved. `repo` is the repo's
    `/work`-relative dir, whole (`lib/vendor`); it disambiguates same-named components across the
    env's repos (a `root` in each cloned repo).
    """

    project: str
    description: str | None = None
    cwd: str
    repo: str


class ProjectListResponse(CamelModel):
    """The env-wide project list — the controller's `GET /environments/{envId}/projects`.

    One `ProjectView` per component per repo, in repo order then `projects:` file order. A repo
    with no `.kubecoder/project.yaml` contributes no rows (not an error).
    """

    projects: list[ProjectView] = Field(default_factory=list)


class ProjectCommandRequest(CamelModel):
    """The run-a-project-command request body — input for `POST /projects/{verb}`.

    `project` is an optional component selector; absent = **all** components in **all** of the
    env's repos. The `{verb}` (setup / build / test / lint) is a path parameter, not a body
    field. Parsed by the worker, never emitted.
    """

    project: str | None = None


class ProjectCommandResult(CamelModel):
    """The terse result of a `kc project <verb>` run — worker output for `POST /projects/{verb}`.

    `ok` is `exit_code == 0`; `exit_code` is the runner's exit code; `output` is the terse
    init.d-style status text (plus the failed command's combined output on failure).
    `nothing_ran` is true when no statement ran in the requested scope of a `build`, `test` or
    `lint` — neither a pass nor a failure; a `setup` result never sets it. A command that RUNS but
    FAILS (e.g. a failing test) is a normal result with `ok=false` and a nonzero `exit_code`, NOT
    an error — the endpoints carry it as a 200 (an infrastructure failure is a problem+json
    response, owned by the endpoint tasks). The model carries no error field beyond `ok` /
    `exit_code` / `nothing_ran`.
    """

    ok: bool
    exit_code: int  # → exitCode
    output: str
    nothing_ran: bool  # → nothingRan
