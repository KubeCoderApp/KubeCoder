"""The process's shutdown mark — armed when the controller is **signalled**, read by the stuck-env
pass so an outgoing controller drives no environment on its way out (slice 217).

**Why the signal and not the lifespan.** uvicorn sends the lifespan's shutdown event only after its
connection drain has finished (``uvicorn/server.py``, ``_wait_tasks_to_complete``), while
``StuckEnvLoop``'s daemon thread ticks throughout that drain (``stuck_env.py``) — so a mark taken at
lifespan shutdown, or in the teardown that stops the loop, is late by exactly the window it exists
to cover. ``main.py`` arms it from uvicorn's own ``handle_exit``, because uvicorn owns the signal
handlers for the whole of ``Server.run``: it installs its own for SIGINT/SIGTERM and restores the
originals on the way out, so a handler installed around ``uvicorn.run`` never fires.

**What the mark buys.** Suppressing the planned-eviction error (``departure.py``, slice 217) removes
``has_error`` — until then the only thing holding a signalled controller's own stuck-env pass off
the env it just watched depart. Unguarded, that pass's bring-back issues a start whose ``set_op``
clears
the pod-alive marker and refreshes ``op_set_at``; the start is accepted (``CapacityGate`` checks the
per-node env count, never cordon state) and then killed mid-bring-up by ``executor.shutdown``, and
the replacement controller waits a fresh grace window and records a *"no pod"* error on an env that
would otherwise have been brought straight back.

Armed once and never disarmed: the mark's lifetime is the process's. A fresh process starts with
nothing marked, so the replacement controller's boot pass runs in full.
"""

from __future__ import annotations

import threading


class ShutdownMark:
    """A one-way flag: set on the signal handler's thread, read on the stuck-env daemon thread —
    hence an ``Event`` rather than a bare bool."""

    def __init__(self) -> None:
        self._marked = threading.Event()

    def mark(self) -> None:
        self._marked.set()

    @property
    def marked(self) -> bool:
        return self._marked.is_set()
