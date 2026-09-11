"""Surface ① — holding a lifecycle call open until the environment is there (slice 216).

`wait=ready|settled` + `waitMs` on create/start/reset/restart and on the single-env get: the call
answers with the env's own snapshot once the predicate holds, so a caller no longer watches pod
readiness from outside the API. `ready` is status `running` — the worker-proxied gate is open and
sessions can start; `settled` is that plus the worker's own report that its advisory setup sequence
is over. An `error`, `stopped` or `deleting` env is answered at once: nothing is coming to any of
them without a new op, and parking the caller's whole budget to say "not ready" is what the wait
exists to remove — a `deleting` one is forgotten when its teardown ends, so no later projection
would ever arrive to answer with. An expired budget returns the snapshot with the predicate unmet —
an answer, never an error, so the caller's move is another call.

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

from kubecoder_contracts import Environment, EnvStatus, EnvWait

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


class EnvWaitService:
    """Holds a route's response open until the env answers the caller's ``wait``."""

    def __init__(self, hub: EnvStateHub, job_pending: Callable[[str], bool]) -> None:
        self._hub = hub
        self._job_pending = job_pending

    async def hold(
        self,
        env_id: str,
        env: Environment,
        wait: EnvWait,
        wait_ms: int,
        *,
        anchored: bool,
    ) -> Environment:
        """Answer with ``env_id``'s projection once ``wait`` is satisfied, the budget runs out, or —
        with ``anchored`` — the bring-up the calling route scheduled has finished and left it
        satisfied. ``wait=none`` answers ``env``, the caller's own snapshot, having subscribed to
        nothing: absent a wait every route behaves exactly as it did before this existed."""
        if wait is EnvWait.none:
            return env
        attached = await self._hub.subscribe(env_id)
        if attached is None:
            return env  # the env stopped projecting under the wait; its pre-wait snapshot is all
        sub, state = attached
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
        except TimeoutError:
            pass  # the budget is spent; the snapshot with the predicate unmet IS the answer
        finally:
            self._hub.unsubscribe(sub)
        return state

    def _settled(self, env_id: str, state: Environment, wait: EnvWait, *, anchored: bool) -> bool:
        if anchored and self._job_pending(env_id):
            # Whatever this projection says, it can predate the scheduled bring-up. The gate fires
            # ``job_settled`` when that job ends, which wakes this subscriber even if the projection
            # it published while holding the slot was the last one.
            return False
        return answerable(state, wait)
