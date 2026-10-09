"""Surface ① — holding a lifecycle call open until the environment is there (slice 216).

`wait=ready|settled` + `waitMs` on create/start/reset/restart and on the single-env get: the call
answers with the env's own snapshot once the predicate holds, so a caller no longer watches pod
readiness from outside the API. `ready` is status `running` — the worker-proxied gate is open and
sessions can start; `settled` is that plus the worker's own report that its advisory setup sequence
is over. An `error`, `stopped` or `deleting` env is answered at once: nothing is coming to any of
them without a new op, and parking the caller's whole budget to say "not ready" is what the wait
exists to remove — a `deleting` one is forgotten when its teardown ends, so no later projection
would ever arrive to answer with. An expired budget returns the snapshot with the predicate unmet —
an answer, never an error, so the caller's move is another call. A hold reports which it was
(:class:`Held`), and the four op routes carry that in the ``KubeCoder-Wait`` header (slice 223):
their snapshot alone cannot tell an expired restart, which can read ``running`` or ``stopped``, from
an answered one.

**Subscribe; do not poll.** Both predicate fields move through one publisher already
(``ChangeReconciler`` → :class:`~kubecoder_controller.env_state_stream.EnvStateHub`), so a wait is a
subscriber on the env's projections and never a second answer to "did it change?".

**On an op route the predicate is anchored to the bring-up that call scheduled.** A bare read of the
post-call snapshot is wrong there and wrong silently: ``restart`` answers ``start``'s pre-bring-up
snapshot, which still reads ``running`` — the old pod is only *being* deleted, and a terminating pod
is a present, Ready one to ``derive_status`` — while ``setup_running`` is false in that same window.
Both predicates hold before the new pod exists, so an unanchored wait would return immediately and
hand its caller the ``409 conflict, "environment is not running"`` it waited to avoid. The anchor is
``EnvironmentService.job_pending``: no submitted job outstanding, so the pod any predicate reads is
the one that bring-up created. A call that scheduled none — ``get``, and ``start`` against an
already-running env — reads the predicate directly, because the anchor is already satisfied.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass

import anyio.to_thread

from kubecoder_contracts import Environment, EnvStatus, EnvWait, EnvWaitOutcome

from .env_state_stream import EnvStateHub

# ①'s own ceiling on a held call, and the innermost rung of the ladder above it: the controller
# pod's nginx `location /` sits at 65 minutes and the fleet adapter clamps to this same hour, so
# this is the bound a caller ever meets. An over-long ask is CLAMPED here, never refused — a wrong
# number must cost a graceful predicate-unmet snapshot, not a 422.
MAX_WAIT_MS = 60 * 60 * 1000
# What `wait` costs a caller that names no budget of its own.
DEFAULT_WAIT_MS = 15 * 60 * 1000


def resolve_wait_ms(wait_ms: int) -> int:
    """The budget ① will actually hold for: the caller's, clamped to :data:`MAX_WAIT_MS`."""
    return min(wait_ms, MAX_WAIT_MS)


def answerable(env: Environment, wait: EnvWait) -> bool:
    """Is this projection the one to answer with — the predicate met, or the env somewhere no
    predicate will be met from without a new op?

    ``error``, ``stopped`` and ``deleting`` are that second class: a stopped env is not coming up
    on its own, a deleting one ends forgotten (``EnvStateHub.forget``) with no projection after it,
    and ``restart``'s own stop → start passes through a moment that reads ``stopped``, which is why
    an op route's wait holds this behind the bring-up anchor rather than answering from it.

    ``settled`` reads the setup **blob** beside the flag. Both ride one worker-status-cache
    presence gate (``store.py``), so a ``running`` env the controller has pulled no status for
    carries ``setup_running`` false with no blob at all — and that is what every bring-up publishes
    the instant its pod goes Ready, since the advisory sequence never gates readiness and the pull
    that seeds the entry only starts once the env reads ``running``. The flag alone would therefore
    collapse ``settled`` into ``ready`` on every bring-up path; the blob is what separates "the
    sequence is over" from "the worker has not been heard from"."""
    if env.status in (EnvStatus.error, EnvStatus.stopped, EnvStatus.deleting):
        return True
    if env.status != EnvStatus.running:
        return False
    if wait is EnvWait.ready:
        return True
    return env.setup is not None and not env.setup_running


@dataclass(frozen=True)
class Held:
    """What a hold answers: the projection, and whether it answered the wait — ``None`` for
    ``wait=none``, which asked nothing."""

    env: Environment
    outcome: EnvWaitOutcome | None


class EnvWaitService:
    """Holds a route's response open until the env answers the caller's ``wait``."""

    def __init__(
        self,
        hub: EnvStateHub,
        job_pending: Callable[[str], bool],
        read: Callable[[str], Environment | None],
    ) -> None:
        self._hub = hub
        self._job_pending = job_pending
        self._read = read

    async def hold(
        self,
        env_id: str,
        env: Environment,
        wait: EnvWait,
        wait_ms: int,
        *,
        anchored: bool,
    ) -> Held:
        """Answer with ``env_id``'s projection once ``wait`` is satisfied, the budget runs out, or —
        with ``anchored`` — the bring-up the calling route scheduled has finished and left it
        satisfied, together with whether that projection answered the wait. ``wait=none`` answers
        ``env``, the caller's own snapshot, having subscribed to nothing: absent a wait every route
        behaves exactly as it did before this existed. A projection taken from the hub answers
        ``last_env_activity`` as a read at the reply does (:meth:`_activity_now`)."""
        if wait is EnvWait.none:
            return Held(env, None)
        attached = await self._hub.subscribe(env_id)
        if attached is None:
            # The env stopped projecting under the wait; its pre-wait snapshot is all there is.
            return Held(env, EnvWaitOutcome.not_answered)
        sub, state = attached
        answered = False
        try:
            async with asyncio.timeout(resolve_wait_ms(wait_ms) / 1000):
                while not self._settled(env_id, state, wait, anchored=anchored):
                    await sub.wake.wait()
                    # Clear BEFORE taking the slot, as the stream's own loop does: a publish landing
                    # between the two re-sets both, so the next pass reads it instead of losing it.
                    sub.wake.clear()
                    fresh = self._hub.take(sub)
                    if fresh is not None:
                        state = fresh
                answered = True
        except TimeoutError:
            # The deadline can cancel the task after a publish woke it and before the loop took the
            # slot, so the slot is read once more: the outcome is judged on the freshest projection,
            # and that is the one the reply carries.
            fresh = self._hub.take(sub)
            if fresh is not None:
                state = fresh
            answered = self._settled(env_id, state, wait, anchored=anchored)
        finally:
            self._hub.unsubscribe(sub)
        return Held(
            await self._activity_now(env_id, state),
            EnvWaitOutcome.answered if answered else EnvWaitOutcome.not_answered,
        )

    async def _activity_now(self, env_id: str, state: Environment) -> Environment:
        """``state`` with ``last_env_activity`` read now: the hub keeps an in-use env's frame at the
        instant it was handed over until something else about the env moves
        (``ChangeReconciler``)."""
        fresh = await anyio.to_thread.run_sync(self._read, env_id)
        if fresh is None:
            return state
        return state.model_copy(update={"last_env_activity": fresh.last_env_activity})

    def _settled(self, env_id: str, state: Environment, wait: EnvWait, *, anchored: bool) -> bool:
        if anchored and self._job_pending(env_id):
            # Whatever this projection says, it can predate the scheduled bring-up. The gate fires
            # ``job_settled`` when that job ends, which wakes this subscriber even if the projection
            # it published while holding the slot was the last one.
            return False
        return answerable(state, wait)
