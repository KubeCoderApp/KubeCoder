"""The advisory per-env setup-status shape (slice 005).

Surfaced on the worker `/status` response (surface ③ — `WorkerStatus.setup`) and,
**verbatim**, on the controller's `Environment` (surface ① + the surface ② event
payload — `Environment.setup`), and serialized into the worker-owned persisted
`worker-status.json`. Like `session.py`, it spans more than one surface by design, so it
is its own module rather than living in `worker_api.py` or `environment.py`.

It is **observability only** — it does **not** gate readiness. `SetupStepStatus` is a
**new** enum, deliberately separate from the readiness `StepStatus` (`worker_api.py`):
the readiness `failed` is fatal (keeps `ready=false`), whereas this advisory `failed` is
**non-blocking** (it reports a setup command that failed without holding the env back).
`SetupStep.output_tail` carries whatever string the producer writes — the worker owns any
byte cap; **no cap is baked into the contract** (D-3).

See KubeCoderSpecs/api/worker-api.md and KubeCoderSpecs/api/controller-api.md.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import Field

from ._base import CamelModel


class SetupStepStatus(StrEnum):
    """Advisory per-step outcome (D-2) — a NEW enum, separate from the readiness
    `StepStatus`. `failed` here is **non-blocking** (advisory), not fatal."""

    running = "running"
    succeeded = "succeeded"
    failed = "failed"
    skipped = "skipped"


class SetupStep(CamelModel):
    name: str  # stable/human label for the step (e.g. apt-update, apt-install, the command)
    command: str  # the command the step ran
    status: SetupStepStatus
    output_tail: str = ""  # producer-written tail; no byte cap in the contract (D-3)


class SetupStatus(CamelModel):
    """The full advisory setup status: an overall outcome plus the per-step list."""

    # only running/succeeded/failed occur at the overall level; skipped is per-step
    overall: SetupStepStatus
    steps: list[SetupStep] = Field(default_factory=list)
