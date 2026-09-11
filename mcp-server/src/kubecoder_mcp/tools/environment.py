"""Environment MCP tools (CT-05) — "everything the Telegram bot includes".

list / get / create / delete / stop / kill / start / reset / rename / restart / repos-cleanup,
each an
MCP tool over the **existing** surface-① environment endpoints (no new controller/worker surface).
Every tool carries the explicit ``env`` identifier the ① route needs (CT-20 — there is no implicit
"current env"); arg/return shapes reuse the ``kubecoder_contracts`` models verbatim (CT-21). Reach
envs **only** via surface ① (CT-19) — the client never dials the worker.
"""

from __future__ import annotations

from typing import Annotated

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from kubecoder_contracts import (
    Environment,
    EnvironmentListResponse,
    EnvStatus,
    EnvWait,
    RepoCleanupResult,
)

from ..context import AdapterContext
from ..controller_client import ControllerClient
from ..waits import WAIT_MS_DEFAULT, WAIT_MS_MAX, clamp_wait_ms
from .errors import call_controller

# Reusable arg annotation for the env identifier every tool binds to (CT-20).
Env = Annotated[
    str,
    Field(
        description="The environment id the operation targets (e.g. the "
        "controller-minted `pvginkel-designassistant-a3efb1`)."
    ),
]


Wait = Annotated[
    EnvWait,
    Field(
        description="Hold the call until the environment is there, instead of answering the moment "
        "the operation is recorded — so a driver waits here rather than watching the pod from "
        "outside. `none` (the default) answers at once, exactly as this tool always did. `ready`: "
        "the environment is `running`, so its worker-proxied surface is open and a session can "
        "start. `settled`: that plus the environment has reported its setup sequence and the "
        "sequence has finished, whether it succeeded or failed. A waiting call BLOCKS for up to "
        "the whole `wait_ms` budget; an environment that reads `error`, `stopped` or `deleting` "
        "answers at once, and an expired budget answers with the current state and the level "
        "unmet — call again, it is not a failure."
    ),
]
WaitMs = Annotated[
    int,
    Field(
        ge=0,
        description=f"How long a `wait=ready|settled` call may block, in milliseconds. Defaults to "
        f"{WAIT_MS_DEFAULT} (15 min) and is capped at {WAIT_MS_MAX} (60 min) — a larger ask is "
        f"clamped down to the cap, never refused. Ignored when `wait` is `none`.",
    ),
]
IncludeSetupOutput = Annotated[
    bool,
    Field(
        description="Carry each setup step's captured output tail (`setup.steps[].outputTail`) in "
        "the reply. Off by default, and off it every tail comes back EMPTY rather than absent — a "
        "blank tail here means suppressed, not a step that printed nothing. Each step keeps its "
        "name and status either way, so a failed step is visible without its output; ask for the "
        "output when you need to read one. `list_environments` never carries a tail."
    ),
]


def _without_setup_output(env: Environment) -> Environment:
    """``env`` with every setup step's ``output_tail`` blanked, names and statuses untouched — they
    are the failed-step signal. Presentation only: a copy of the same contracts ``Environment``
    (CT-21), so the declared reply shape is what ① answers."""
    if env.setup is None:
        return env
    steps = [step.model_copy(update={"output_tail": ""}) for step in env.setup.steps]
    return env.model_copy(update={"setup": env.setup.model_copy(update={"steps": steps})})


def register_env_tools(mcp: FastMCP, context: AdapterContext) -> None:
    """Register the environment tool family onto ``mcp``, bound to ``context``'s controller."""
    controller = context.controller
    wait_controller = context.env_wait_controller

    def client_for(wait: EnvWait) -> ControllerClient:
        """A call that waits rides the dedicated long-read client, which clears ①'s own 60-minute
        cap so ① is what answers a long wait; `wait=none` keeps the 15s buffered client, on which an
        unreachable controller is still reported in seconds (docs/http-timeouts.md)."""
        return controller if wait is EnvWait.none else wait_controller

    @mcp.tool()
    async def list_environments(
        status: Annotated[EnvStatus | None, Field(description="Optional status filter.")] = None,
        repo: Annotated[str | None, Field(description="Optional `owner/name` repo filter.")] = None,
    ) -> EnvironmentListResponse:
        """List the dev environments, optionally filtered by status and/or repo. Returns the fleet
        envelope: `items`, the environments that projected, beside `unprojectable`, the ids of
        environments whose record is present but could not be read on this call — they are missing
        from `items` and are not gone. The `status`/`repo` filters never narrow `unprojectable`.
        Setup steps arrive with their names and statuses but an EMPTY output tail — this call never
        carries setup output, whatever the steps printed; `get_environment` with
        `include_setup_output` is where one environment's output comes from."""
        response = await call_controller(controller.list_environments(status=status, repo=repo))
        return response.model_copy(
            update={"items": [_without_setup_output(env) for env in response.items]}
        )

    @mcp.tool()
    async def get_environment(
        env: Env,
        wait: Wait = EnvWait.none,
        wait_ms: WaitMs = WAIT_MS_DEFAULT,
        include_setup_output: IncludeSetupOutput = False,
    ) -> Environment:
        """Get one environment's full current state (status, capabilities, ports, storage, …). With
        a `wait` the call is held until the environment reaches that level — the way to join an
        environment someone else brought up. Setup steps come back with their names and statuses but
        an EMPTY output tail unless `include_setup_output` is set, so reading a step's output is a
        deliberate second call."""
        environment = await call_controller(
            client_for(wait).get_environment(env, wait, clamp_wait_ms(wait_ms))
        )
        return environment if include_setup_output else _without_setup_output(environment)

    @mcp.tool()
    async def create_environment(
        repo: Annotated[str, Field(description="The `owner/name` repo to spin up an env for.")],
        wait: Wait = EnvWait.none,
        wait_ms: WaitMs = WAIT_MS_DEFAULT,
    ) -> Environment:
        """Create a new dev environment for a repo. Provisioning is async — the returned env starts
        in an early status and reaches `running` shortly after — so an unattended run passes a
        `wait` and is answered when the environment is there."""
        return await call_controller(
            client_for(wait).create_environment(repo, wait, clamp_wait_ms(wait_ms))
        )

    @mcp.tool()
    async def delete_environment(env: Env) -> Environment | None:
        """Delete an environment (tear down its pod + objects). An already-gone env is treated as
        success and returns no environment."""
        return await call_controller(controller.delete_environment(env))

    @mcp.tool()
    async def stop_environment(env: Env) -> Environment:
        """Stop a running environment gracefully (the pod is scaled down; storage is kept)."""
        return await call_controller(controller.stop_environment(env))

    @mcp.tool()
    async def kill_environment(env: Env) -> Environment:
        """Force-stop an environment (force-delete the pod). Use when a graceful stop is stuck."""
        return await call_controller(controller.kill_environment(env))

    @mcp.tool()
    async def start_environment(
        env: Env, wait: Wait = EnvWait.none, wait_ms: WaitMs = WAIT_MS_DEFAULT
    ) -> Environment:
        """Start a stopped environment back up. With a `wait` the answer comes from the bring-up
        this call scheduled, so an environment reported `ready`/`settled` is one whose new pod is
        actually there."""
        return await call_controller(
            client_for(wait).start_environment(env, wait, clamp_wait_ms(wait_ms))
        )

    @mcp.tool()
    async def reset_environment(
        env: Env, wait: Wait = EnvWait.none, wait_ms: WaitMs = WAIT_MS_DEFAULT
    ) -> Environment:
        """Reset an environment — recompose from its manifest and restart it fresh. With a `wait`
        the answer comes from the bring-up this call scheduled, never the pod it replaces."""
        return await call_controller(
            client_for(wait).reset_environment(env, wait, clamp_wait_ms(wait_ms))
        )

    @mcp.tool()
    async def rename_environment(
        env: Env,
        name: Annotated[
            str,
            Field(description="The new display name; the empty string clears it back to the id."),
        ],
    ) -> Environment:
        """Set, change, or clear an environment's display name. A name already used by another env
        is rejected (a `name-conflict` tool error)."""
        return await call_controller(controller.rename_environment(env, name))

    @mcp.tool()
    async def restart_environment(
        env: Env, wait: Wait = EnvWait.none, wait_ms: WaitMs = WAIT_MS_DEFAULT
    ) -> Environment:
        """Apply a running environment's current on-disk `.kubecoder/config.yaml` by recreating its
        pod. The controller validates the config first, so a faulty one is refused — with the full
        composition error — while the old pod keeps running. Refused on an environment that is not
        running. Without a `wait` the answer is the pre-restart snapshot, which still reads
        `running` because the old pod is only being deleted; with one, it is the pod this restart
        brought up."""
        return await call_controller(
            client_for(wait).restart_environment(env, wait, clamp_wait_ms(wait_ms))
        )

    @mcp.tool()
    async def cleanup_repo(env: Env) -> RepoCleanupResult:
        """Delete ALL leftover repository copies an environment currently reports — there is no
        per-copy selector, so one call removes every one of them. The controller re-detects
        immediately before removing, so the call can only reach copies it still reports as leftover
        and never a live working tree. Calling it on an environment with nothing to remove succeeds
        and changes nothing. Returns the updated environment, with `cleanupPending` false once the
        copies are gone, and `removedCopies` naming each copy removed."""
        return await call_controller(controller.cleanup_repo(env))
