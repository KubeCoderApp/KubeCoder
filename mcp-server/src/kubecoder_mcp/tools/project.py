"""Project MCP tools (CT-06/CT-07) — list an env's projects and run ``kc project <verb>`` in it.

``list_projects`` + ``build_project`` / ``test_project`` / ``lint_project`` / ``setup_project``,
each an MCP tool over the **existing** surface-① project endpoints (no new controller/worker
surface). Every tool carries the explicit ``env`` identifier the ① route needs (CT-20 — there is no
implicit "current env"); arg/return shapes reuse the ``kubecoder_contracts`` models (CT-21). Reach
projects **only** via surface ① (CT-19) — the client never dials the worker.

The four run verbs are **buffered, potentially minutes-long** calls (the controller holds
``POST .../projects/{verb}`` open until the worker returns one JSON body), so they ride the
context's **dedicated long-read** controller client (``project_controller``); the fast
``list_projects`` GET stays on the default ``controller``. A command that RUNS but FAILS
(``ok=False``) is a **normal tool result**, not a tool error, and so is a build/test/lint where
nothing ran (``nothingRan=True``) — only infra failures (env-not-running,
unknown env/verb/component, worker-unreachable) surface as MCP tool errors via ``ControllerError``.
"""

from __future__ import annotations

from typing import Annotated

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from kubecoder_contracts import ProjectCommandResult, ProjectListResponse

from ..context import AdapterContext
from .environment import Env
from .errors import call_controller

# Reusable arg annotation for the optional component selector the run verbs bind to.
Project = Annotated[
    str | None,
    Field(
        description="Optional component selector (a `.kubecoder/project.yaml` `projects:` key, "
        "e.g. `root` or a folder name). Absent = run over every component in every repo."
    ),
]


def _project_rows(response: ProjectListResponse) -> list[dict[str, str | None]]:
    """Project the env-wide list into the tool's ``{project, description, cwd}`` rows. The ``repo``
    disambiguator is noise in the common case, so it is dropped — added back only to rows whose
    ``project`` name collides across the env's repos (e.g. a ``root`` per cloned repo)."""
    counts: dict[str, int] = {}
    for view in response.projects:
        counts[view.project] = counts.get(view.project, 0) + 1
    rows: list[dict[str, str | None]] = []
    for view in response.projects:
        row: dict[str, str | None] = {
            "project": view.project,
            "description": view.description,
            "cwd": view.cwd,
        }
        if counts[view.project] > 1:
            row["repo"] = view.repo
        rows.append(row)
    return rows


def register_project_tools(mcp: FastMCP, context: AdapterContext) -> None:
    """Register the project tool family onto ``mcp``. ``list_projects`` rides the default controller
    client; the four run verbs ride the dedicated long-read ``project_controller``."""
    controller = context.controller
    project_controller = context.project_controller

    @mcp.tool()
    async def list_projects(env: Env) -> list[dict[str, str | None]]:
        """List the projects available to run sessions/commands in for an environment. Each row is
        `{project, description, cwd}`; a `repo` field is added only to disambiguate same-named
        projects across the env's repos."""
        response = await call_controller(controller.list_projects(env))
        return _project_rows(response)

    @mcp.tool()
    async def build_project(env: Env, project: Project = None) -> ProjectCommandResult:
        """Run `kc project build` in an environment (one, or all if `project` absent).
        Returns the terse per-command result; a command that runs but fails reports `ok=false` (a
        normal result, not a tool error). `nothingRan=true` means no build statement ran in that
        scope: neither a pass nor a failure."""
        return await call_controller(project_controller.run_project_command(env, "build", project))

    @mcp.tool()
    async def test_project(env: Env, project: Project = None) -> ProjectCommandResult:
        """Run `kc project test` in an environment (one, or all if `project` absent).
        Returns the terse per-command result; a failing test reports `ok=false` (a normal
        result, not a tool error). `nothingRan=true` means no test ran in that scope: neither a
        pass nor a failure."""
        return await call_controller(project_controller.run_project_command(env, "test", project))

    @mcp.tool()
    async def lint_project(env: Env, project: Project = None) -> ProjectCommandResult:
        """Run `kc project lint` in an environment (one, or all if `project` absent).
        Returns the terse per-command result; a lint failure reports `ok=false` (a normal
        result, not a tool error). `nothingRan=true` means no lint statement ran in that scope:
        neither a pass nor a failure."""
        return await call_controller(project_controller.run_project_command(env, "lint", project))

    @mcp.tool()
    async def setup_project(env: Env, project: Project = None) -> ProjectCommandResult:
        """Run `kc project setup` in an environment (one, or all if `project` absent).
        Returns the terse per-command result; a setup failure reports `ok=false` (a normal result,
        not a tool error)."""
        return await call_controller(project_controller.run_project_command(env, "setup", project))
