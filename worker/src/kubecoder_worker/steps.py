"""The setup state machine that gates ``/readyz`` (D033, worker.md R2).

Setup runs once at pod startup, in order, in a background thread (the steps shell out
to git/tmux/the VS Code CLI). ``/readyz`` reports per-step progress and is 200 only
after every applicable step is done. A failed step stops the run and leaves the worker
not-ready (503) — so the pod never becomes Ready, which is the correct signal.

Post-D045 the worker does NOT clone (the controller does); the steps are github-auth →
setup-hooks → render-claude-md → launch-claude → (optional) start-tunnel.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass

from kubecoder_contracts import ReadyStep, ReadyzReport, StepStatus

logger = logging.getLogger(__name__)

PHASE_SETTING_UP = "setting-up"
PHASE_READY = "ready"
PHASE_ERROR = "error"


@dataclass
class Step:
    """One ordered setup step. ``enabled=False`` → reported as ``skipped``."""

    name: str
    run: Callable[[], None]
    enabled: bool = True


class SetupState:
    """Thread-safe view of setup progress, snapshotted by ``/readyz`` and ``/status``."""

    def __init__(self, step_names: list[str]) -> None:
        self._lock = threading.Lock()
        self._steps: dict[str, ReadyStep] = {
            name: ReadyStep(name=name, status=StepStatus.pending) for name in step_names
        }
        self._order = list(step_names)
        self._phase = PHASE_SETTING_UP
        self._ready = False

    def _set(self, name: str, status: StepStatus, error: str | None = None) -> None:
        with self._lock:
            self._steps[name] = ReadyStep(name=name, status=status, error=error)

    def start(self, name: str) -> None:
        self._set(name, StepStatus.in_progress)

    def done(self, name: str) -> None:
        self._set(name, StepStatus.done)

    def skip(self, name: str) -> None:
        self._set(name, StepStatus.skipped)

    def fail(self, name: str, error: str) -> None:
        self._set(name, StepStatus.failed, error)
        with self._lock:
            self._phase = PHASE_ERROR

    def complete(self) -> None:
        with self._lock:
            self._phase = PHASE_READY
            self._ready = True

    def snapshot(self) -> ReadyzReport:
        with self._lock:
            return ReadyzReport(
                ready=self._ready,
                phase=self._phase,
                steps=[self._steps[name] for name in self._order],
            )


def run_setup(steps: list[Step], state: SetupState) -> None:
    """Execute ``steps`` in order, updating ``state``. Stops on the first failure."""

    for step in steps:
        if not step.enabled:
            state.skip(step.name)
            continue
        state.start(step.name)
        try:
            step.run()
        except Exception as exc:  # noqa: BLE001 — any failure must surface on /readyz
            logger.exception("setup step %s failed", step.name)
            state.fail(step.name, f"{type(exc).__name__}: {exc}")
            return
        state.done(step.name)
    state.complete()
