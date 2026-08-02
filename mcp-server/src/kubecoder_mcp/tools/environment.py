"""Environment MCP tools (CT-05) — "everything the Telegram bot includes".

list / get / create / delete / stop / kill / start / reset / rename / sync / repos-cleanup, each an
MCP tool over the **existing** surface-① environment endpoints (no new controller/worker surface).
Every tool carries the explicit ``env`` identifier the ① route needs (CT-20 — there is no implicit
"current env"); arg/return shapes reuse the ``kubecoder_contracts`` models verbatim (CT-21). Reach
envs **only** via surface ① (CT-19) — the client never dials the worker.
"""

from __future__ import annotations

from typing import Annotated

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from kubecoder_contracts import Environment, EnvStatus, SyncMode, SyncResult

from ..context import AdapterContext
from .errors import call_controller

# Reusable arg annotation for the env identifier every tool binds to (CT-20).
Env = Annotated[str, Field(description="The environment id the operation targets (e.g. the "
                                       "controller-minted `pvginkel-designassistant-a3efb1`).")]


def register_env_tools(mcp: FastMCP, context: AdapterContext) -> None:
    """Register the environment tool family onto ``mcp``, bound to ``context``'s controller."""
    controller = context.controller

    @mcp.tool()
    async def list_environments(
        status: Annotated[
            EnvStatus | None, Field(description="Optional status filter.")
        ] = None,
        repo: Annotated[
            str | None, Field(description="Optional `owner/name` repo filter.")
        ] = None,
    ) -> list[Environment]:
        """List the dev environments, optionally filtered by status and/or repo."""
        return await call_controller(controller.list_environments(status=status, repo=repo))

    @mcp.tool()
    async def get_environment(env: Env) -> Environment:
        """Get one environment's full current state (status, capabilities, ports, storage, …)."""
        return await call_controller(controller.get_environment(env))

    @mcp.tool()
    async def create_environment(
        repo: Annotated[str, Field(description="The `owner/name` repo to spin up an env for.")],
    ) -> Environment:
        """Create a new dev environment for a repo. Provisioning is async — the returned env starts
        in an early status and reaches `running` shortly after."""
        return await call_controller(controller.create_environment(repo))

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
    async def start_environment(env: Env) -> Environment:
        """Start a stopped environment back up."""
        return await call_controller(controller.start_environment(env))

    @mcp.tool()
    async def reset_environment(env: Env) -> Environment:
        """Reset an environment — recompose from its manifest and restart it fresh."""
        return await call_controller(controller.reset_environment(env))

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
    async def sync_environment(
        env: Env,
        mode: Annotated[
            SyncMode,
            Field(description="safe-sync (default; refuses if a restart is needed), partial-sync "
                              "(reconcile, never restart), or full-sync (reconcile + restart)."),
        ] = SyncMode.safe_sync,
    ) -> SyncResult:
        """Reconcile an environment to its current on-disk manifest. In `safe-sync` a change that
        needs a pod restart is refused with a `restart-required` tool error — re-run with
        `full-sync` to apply it. On a result, `restartReason` states in prose why a restart is
        needed (null when none is), whether or not this sync performed it (`restartPerformed`)."""
        return await call_controller(controller.sync_environment(env, mode))

    @mcp.tool()
    async def cleanup_repo(env: Env) -> Environment:
        """Delete ALL leftover repository copies an environment currently reports — there is no
        per-copy selector, so one call removes every one of them. The controller re-detects
        immediately before removing, so the call can only reach copies it still reports as leftover
        and never a live working tree. Calling it on an environment with nothing to remove succeeds
        and changes nothing. Returns the updated environment, with `cleanupPending` false once the
        copies are gone."""
        return await call_controller(controller.cleanup_repo(env))
