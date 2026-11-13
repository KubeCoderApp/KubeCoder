"""Environment MCP tools (CT-05) — "everything the Telegram bot includes".

list / get / create / delete / stop / kill / start / reset / rename / restart / repos-cleanup,
each an MCP tool over the surface-① environment endpoints. Every tool carries the explicit ``env``
identifier the ① route needs (CT-20 — there is no implicit "current env"). Replies follow D265
(``docs/tool-surface.md``): ``get_environment`` returns the contracts ``Environment`` with the
image drift beside it on request, ``list_environments`` headline rows, and every operation its own
result. Reach envs **only** via surface ① (CT-19) — the client never dials the worker.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field

from kubecoder_contracts import (
    DeadWeightCopy,
    Environment,
    EnvStatus,
    EnvWait,
    EnvWaitOutcome,
    ImageDrift,
    IssueSeverity,
    SetupStepStatus,
)

from ..context import AdapterContext
from ..controller_client import ControllerClient, ControllerError, EnvOpReply
from ..waits import WAIT_MS_DEFAULT, WAIT_MS_MAX, WAIT_SIZING, clamp_wait_ms
from .errors import call_controller, to_tool_error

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
OperationWait = Annotated[
    EnvWait,
    Field(
        description="Hold the call until the environment is there, instead of answering the moment "
        "the operation is recorded — so a driver waits here rather than watching the pod from "
        "outside. `none` (the default) answers at once. `ready`: the environment is `running`, so "
        "its worker-proxied surface is open and a session can start. `settled`: that plus the "
        "environment has reported its setup sequence and the sequence has finished, whether it "
        "succeeded or failed. A waiting call BLOCKS for up to the whole `wait_ms` budget. The "
        "reply's `wait_ended` says how it ended: `reached-ready` / `reached-settled`; `failed` — "
        "the environment reads `error`, `stopped` or `deleting`, which answers at once (`status` "
        "says which); `expired` — the budget ran out and the bring-up is still going, which is not "
        "a failure: call `get_environment` with a wait to keep waiting; `no-wait` when `wait` is "
        "`none`. A failed setup step never makes it `failed` — setup is advisory, and the step "
        "rides `failed_setup_steps`."
    ),
]
WaitMs = Annotated[
    int,
    Field(
        ge=0,
        description=f"How long a `wait=ready|settled` call may block, in milliseconds. Defaults to "
        f"{WAIT_MS_DEFAULT} (15 min) and is capped at {WAIT_MS_MAX} (60 min) — a larger ask is "
        f"clamped down to the cap, never refused. Ignored when `wait` is `none`. {WAIT_SIZING}",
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
IncludeImageDrift = Annotated[
    bool,
    Field(
        description="Carry `imageDrift` in the reply: `{stale, unchecked}`, each a list of "
        "`{kind, name, image}`, naming what in the pod runs the image (`kind` `container` or "
        "`image-volume`, `name` its name there) and the image's repository and tag. `stale` holds "
        "the images whose tag now resolves to another image than the one the running pod was "
        "composed with; `unchecked` those whose tag the registry did not answer for, which is no "
        "verdict either way. Both empty after a restart means the restart picked up every image "
        "its tag points at now. An environment with no pod answers both empty, and an image the "
        "pod was not composed with at a digest is in neither. Each call asks the registry about "
        "every image, which takes up to about 5 seconds when it is slow and leaves every image "
        "`unchecked` when it does not answer. Off by default, and off `imageDrift` is null."
    ),
]


# --- reply shapes (D265) ------------------------------------------------------------------


class SetupHeadline(BaseModel):
    """A list row's setup: the overall state and the names of the steps that failed."""

    overall: SetupStepStatus
    failed_steps: list[str]


class IssueHeadline(BaseModel):
    severity: IssueSeverity
    title: str


class EnvironmentDetail(Environment):
    """``get_environment``'s reply: ①'s ``Environment`` whole, plus ①'s image-drift answer when the
    caller asked for it and ``None`` when it did not."""

    image_drift: ImageDrift | None


class EnvironmentRow(BaseModel):
    """One ``list_environments`` headline. ``setup`` is ``None`` until the env reports one."""

    env_id: str
    name: str | None
    managed_by: str | None
    repo: str
    status: EnvStatus
    status_reason: str | None
    setup: SetupHeadline | None
    issues: list[IssueHeadline]
    last_env_activity: datetime | None


class EnvironmentList(BaseModel):
    """The fleet list: headline ``items`` beside ``unprojectable``, the ids whose record ① holds
    but could not read on this call (D248)."""

    items: list[EnvironmentRow]
    unprojectable: list[str]


class WaitEnded(StrEnum):
    """How an operation's ``wait`` ended — ①'s ``KubeCoder-Wait`` answer, mapped."""

    reached_ready = "reached-ready"
    reached_settled = "reached-settled"
    failed = "failed"
    expired = "expired"
    no_wait = "no-wait"


class FailedSetupStep(BaseModel):
    name: str
    output: str


class OperationResult(BaseModel):
    """What a create / start / reset / restart did. The failure detail — ``failed_setup_steps`` and
    the titles in ``error_issues`` — is filled whenever the environment carries a failure, whatever
    ``wait_ended`` reads."""

    env_id: str
    name: str | None
    wait_ended: WaitEnded
    status: EnvStatus
    status_reason: str | None
    failed_setup_steps: list[FailedSetupStep]
    error_issues: list[str]


class RenameResult(BaseModel):
    """The display name before and after; ``None`` is no name, which is what a clear leaves."""

    old_name: str | None
    new_name: str | None


class CleanupResult(BaseModel):
    removed_copies: list[DeadWeightCopy]


# ① answers a held wait at once on an env in one of these; an answered wait in any other status
# reached the level asked (EnvWaitOutcome).
_WAIT_FAILED_STATUSES = frozenset({EnvStatus.error, EnvStatus.stopped, EnvStatus.deleting})
_WAIT_REACHED = {EnvWait.ready: WaitEnded.reached_ready, EnvWait.settled: WaitEnded.reached_settled}


def _without_setup_output(env: Environment) -> Environment:
    """``env`` with every setup step's ``output_tail`` blanked, names and statuses untouched — they
    are the failed-step signal. A copy of the same contracts ``Environment``."""
    if env.setup is None:
        return env
    steps = [step.model_copy(update={"output_tail": ""}) for step in env.setup.steps]
    return env.model_copy(update={"setup": env.setup.model_copy(update={"steps": steps})})


def _row(env: Environment) -> EnvironmentRow:
    setup = (
        None
        if env.setup is None
        else SetupHeadline(
            overall=env.setup.overall,
            failed_steps=[s.name for s in env.setup.steps if s.status is SetupStepStatus.failed],
        )
    )
    return EnvironmentRow(
        env_id=env.env_id,
        name=env.name,
        managed_by=env.managed_by,
        repo=env.repo,
        status=env.status,
        status_reason=env.status_reason,
        setup=setup,
        issues=[IssueHeadline(severity=i.severity, title=i.title) for i in env.issues],
        last_env_activity=env.last_env_activity,
    )


def _wait_ended(wait: EnvWait, reply: EnvOpReply) -> WaitEnded:
    if reply.wait_outcome is None:
        return WaitEnded.no_wait
    if reply.wait_outcome is EnvWaitOutcome.not_answered:
        return WaitEnded.expired
    if reply.environment.status in _WAIT_FAILED_STATUSES:
        return WaitEnded.failed
    return _WAIT_REACHED[wait]


def _operation_result(wait: EnvWait, reply: EnvOpReply) -> OperationResult:
    env = reply.environment
    steps = env.setup.steps if env.setup is not None else []
    return OperationResult(
        env_id=env.env_id,
        name=env.name,
        wait_ended=_wait_ended(wait, reply),
        status=env.status,
        status_reason=env.status_reason,
        failed_setup_steps=[
            FailedSetupStep(name=s.name, output=s.output_tail)
            for s in steps
            if s.status is SetupStepStatus.failed
        ],
        error_issues=[i.title for i in env.issues if i.severity is IssueSeverity.error],
    )


def _copies_prose(copies: list[Any]) -> str:
    rendered = [DeadWeightCopy.model_validate(copy) for copy in copies]
    return "; ".join(f"{c.location} ({c.kind.value} copy of {c.repo})" for c in rendered) or "none"


def _cleanup_refusal(exc: ControllerError) -> ToolError:
    """A refused cleanup's tool error. ①'s partial refusal (the ``409`` carrying the
    ``removedCopies`` / ``leftInPlaceCopies`` extensions) does not roll back, so the message names
    both sides; any other refusal renders as every tool's does."""
    error = to_tool_error(exc)
    extensions = exc.problem.model_extra or {}
    if "leftInPlaceCopies" not in extensions:
        return error
    removed = _copies_prose(extensions["removedCopies"])
    left = _copies_prose(extensions["leftInPlaceCopies"])
    return ToolError(f"{error} Removed: {removed}. Left in place: {left}.")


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
        managed_by: Annotated[
            str | None,
            Field(
                description="Optional filter: only the environments this client manages, matched "
                "exactly, case-insensitively — `mcp` for the ones created through this adapter "
                "with `managed`. There is no filter for the unmanaged ones."
            ),
        ] = None,
    ) -> EnvironmentList:
        """List the dev environments, optionally filtered by status, repo and/or managing client —
        headlines only. Returns `{items, unprojectable}`. Each item is
        `{env_id, name, managed_by, repo, status, status_reason, setup, issues, last_env_activity}`:
        `managed_by` is the client that manages the environment, null when none does. Every caller
        of this adapter is the one client `mcp`; an environment another client manages is that
        client's own, created, reset and deleted by it — leave it alone, though nothing enforces
        this. `setup` is `{overall, failed_steps}` (the names of the steps that failed; null until
        the environment reports a setup), `issues` is each open issue's `{severity, title}`, and
        `last_env_activity` is when the environment was last used — the time of this call while it
        is in use (a VS Code window or SSH session connected, or a Claude turn running), otherwise
        the last use recorded, and null when none has been recorded yet. Everything else — pod,
        services, ports, endpoints, capabilities, setup steps and their output, issue detail, the
        logs link — is `get_environment`'s. `unprojectable` holds the ids of environments whose
        record is present but could not be read on this call — they are missing from `items` and
        are not gone. The filters never narrow `unprojectable`."""
        response = await call_controller(
            controller.list_environments(status=status, repo=repo, managed_by=managed_by)
        )
        return EnvironmentList(
            items=[_row(env) for env in response.items], unprojectable=response.unprojectable
        )

    @mcp.tool()
    async def get_environment(
        env: Env,
        wait: Wait = EnvWait.none,
        wait_ms: WaitMs = WAIT_MS_DEFAULT,
        include_setup_output: IncludeSetupOutput = False,
        include_image_drift: IncludeImageDrift = False,
    ) -> EnvironmentDetail:
        """Get one environment's full current state (status, capabilities, ports, storage, …). With
        a `wait` the call is held until the environment reaches that level — the way to join an
        environment someone else brought up. Setup steps come back with their names and statuses but
        an EMPTY output tail unless `include_setup_output` is set, so reading a step's output is a
        deliberate second call. `imageDrift` is null unless `include_image_drift` is set; set, it
        says which of the running pod's images are older than their tag, read after any wait."""
        environment = await call_controller(
            client_for(wait).get_environment(env, wait, clamp_wait_ms(wait_ms))
        )
        drift = (
            await call_controller(controller.get_image_drift(env)) if include_image_drift else None
        )
        shown = environment if include_setup_output else _without_setup_output(environment)
        return EnvironmentDetail(**dict(shown), image_drift=drift)

    @mcp.tool()
    async def create_environment(
        repo: Annotated[str, Field(description="The `owner/name` repo to spin up an env for.")],
        wait: OperationWait = EnvWait.none,
        wait_ms: WaitMs = WAIT_MS_DEFAULT,
        managed: Annotated[
            bool,
            Field(
                description="Record the caller as the new environment's manager (its "
                "`managed_by`), marking it as this automation's own. Every caller of this adapter "
                "is the one client `mcp`, so the manager recorded is `mcp`. It is never changed or "
                "cleared afterwards, and a timer or prompt run never picks a managed environment."
            ),
        ] = False,
        name: Annotated[
            str | None,
            Field(
                description="The new environment's display name, held to `rename_environment`'s "
                "rules: trimmed, at most 64 characters, no control characters. Omitted, null or "
                "blank: none, so the id stands in. A name another environment already shows — its "
                "name, or its id when it has none, case-insensitively — is a `name-conflict` tool "
                "error, and nothing is created."
            ),
        ] = None,
    ) -> OperationResult:
        """Create a new dev environment for a repo — with `managed`, as the client `mcp`'s own;
        with `name`, under that display name from the start. Provisioning is async, so an
        unattended run passes a `wait` and is answered when the environment is there. Returns this
        operation's result, not the environment record:
        `{env_id, name, wait_ended, status, status_reason, failed_setup_steps, error_issues}` —
        `wait` explains `wait_ended`; `failed_setup_steps` (each `{name, output}`) and
        `error_issues` (the error issues' titles) are filled whenever the environment carries a
        failure. `get_environment` reads the rest."""
        reply = await call_controller(
            client_for(wait).create_environment(
                repo, wait, clamp_wait_ms(wait_ms), managed=managed, name=name
            )
        )
        return _operation_result(wait, reply)

    @mcp.tool()
    async def delete_environment(env: Env) -> dict[str, str]:
        """Delete an environment (tear down its pod + objects). Returns `{}`; an environment that is
        already gone is the same success."""
        await call_controller(controller.delete_environment(env))
        return {}

    @mcp.tool()
    async def stop_environment(env: Env) -> dict[str, str]:
        """Stop a running environment gracefully (the pod is scaled down; storage is kept). Returns
        `{}`."""
        await call_controller(controller.stop_environment(env))
        return {}

    @mcp.tool()
    async def kill_environment(env: Env) -> dict[str, str]:
        """Force-stop an environment (force-delete the pod). Use when a graceful stop is stuck.
        Returns `{}`."""
        await call_controller(controller.kill_environment(env))
        return {}

    @mcp.tool()
    async def start_environment(
        env: Env, wait: OperationWait = EnvWait.none, wait_ms: WaitMs = WAIT_MS_DEFAULT
    ) -> OperationResult:
        """Start a stopped environment back up. With a `wait` the answer comes from the bring-up
        this call scheduled, so a reached `ready`/`settled` is one whose new pod is actually there.
        Returns this operation's result, not the environment record:
        `{env_id, name, wait_ended, status, status_reason, failed_setup_steps, error_issues}` —
        `wait` explains `wait_ended`; `failed_setup_steps` (each `{name, output}`) and
        `error_issues` (the error issues' titles) are filled whenever the environment carries a
        failure. `get_environment` reads the rest."""
        reply = await call_controller(
            client_for(wait).start_environment(env, wait, clamp_wait_ms(wait_ms))
        )
        return _operation_result(wait, reply)

    @mcp.tool()
    async def reset_environment(
        env: Env, wait: OperationWait = EnvWait.none, wait_ms: WaitMs = WAIT_MS_DEFAULT
    ) -> OperationResult:
        """Reset an environment — recompose from its manifest and restart it fresh. With a `wait`
        the answer comes from the bring-up this call scheduled, never the pod it replaces. Returns
        this operation's result, not the environment record:
        `{env_id, name, wait_ended, status, status_reason, failed_setup_steps, error_issues}` —
        `wait` explains `wait_ended`; `failed_setup_steps` (each `{name, output}`) and
        `error_issues` (the error issues' titles) are filled whenever the environment carries a
        failure. `get_environment` reads the rest."""
        reply = await call_controller(
            client_for(wait).reset_environment(env, wait, clamp_wait_ms(wait_ms))
        )
        return _operation_result(wait, reply)

    @mcp.tool()
    async def rename_environment(
        env: Env,
        name: Annotated[
            str,
            Field(description="The new display name; the empty string clears it back to the id."),
        ],
    ) -> RenameResult:
        """Set, change, or clear an environment's display name. A name already used by another env
        is rejected (a `name-conflict` tool error). Returns `{old_name, new_name}` — null for no
        name, which is what a clear leaves."""
        before = await call_controller(controller.get_environment(env))
        after = await call_controller(controller.rename_environment(env, name))
        return RenameResult(old_name=before.name, new_name=after.name)

    @mcp.tool()
    async def restart_environment(
        env: Env, wait: OperationWait = EnvWait.none, wait_ms: WaitMs = WAIT_MS_DEFAULT
    ) -> OperationResult:
        """Apply a running environment's current on-disk `.kubecoder/config.yaml` by recreating its
        pod. The controller validates the config first, so a faulty one is refused — with the full
        composition error — while the old pod keeps running. Refused on an environment that is not
        running. Without a `wait` the reported `status` is the pre-restart one, which still reads
        `running` because the old pod is only being deleted; with one, it is the pod this restart
        brought up. Returns this operation's result, not the environment record:
        `{env_id, name, wait_ended, status, status_reason, failed_setup_steps, error_issues}` —
        `wait` explains `wait_ended`; `failed_setup_steps` (each `{name, output}`) and
        `error_issues` (the error issues' titles) are filled whenever the environment carries a
        failure. `get_environment` reads the rest."""
        reply = await call_controller(
            client_for(wait).restart_environment(env, wait, clamp_wait_ms(wait_ms))
        )
        return _operation_result(wait, reply)

    @mcp.tool()
    async def cleanup_repo(env: Env) -> CleanupResult:
        """Delete ALL leftover repository copies an environment currently reports — there is no
        per-copy selector, so one call removes every one of them. The controller re-detects
        immediately before removing, so the call can only reach copies it still reports as leftover
        and never a live working tree. Returns `{removed_copies}`, each `{kind, repo, location}` —
        `[]` when there was nothing to remove, which is a success that changes nothing. A copy whose
        location the controller will not delete is left in place and fails the call; the others are
        removed regardless, and the error names both the copies removed and those left in place."""
        try:
            result = await controller.cleanup_repo(env)
        except ControllerError as exc:
            raise _cleanup_refusal(exc) from exc
        return CleanupResult(removed_copies=result.removed_copies)
