from __future__ import annotations

import pytest

from kubecoder_contracts import EnvStatus
from kubecoder_controller.live import LivePod
from kubecoder_controller.metadata import EnvOp
from kubecoder_controller.status import derive_status

READY = LivePod(phase="Running", ready=True)
NOT_READY = LivePod(phase="Pending", ready=False)
FAILED = LivePod(phase="Failed", ready=False)


@pytest.mark.parametrize(
    ("op", "pod", "expected"),
    [
        (EnvOp.delete, READY, EnvStatus.deleting),
        (EnvOp.delete, None, EnvStatus.deleting),
        (EnvOp.stop, READY, EnvStatus.stopping),
        (EnvOp.stop, None, EnvStatus.stopped),
        (EnvOp.create, None, EnvStatus.provisioning),
        (EnvOp.create, NOT_READY, EnvStatus.provisioning),
        (EnvOp.create, READY, EnvStatus.running),
        (EnvOp.create, FAILED, EnvStatus.error),
        (EnvOp.start, None, EnvStatus.starting),
        (EnvOp.start, NOT_READY, EnvStatus.starting),
        (EnvOp.start, READY, EnvStatus.running),
        (EnvOp.start, FAILED, EnvStatus.error),
    ],
)
def test_derive_status(op: EnvOp, pod: LivePod | None, expected: EnvStatus) -> None:
    assert derive_status(op, pod) == expected


def test_running_counts_against_admission() -> None:
    assert EnvStatus.running.counts_against_admission
    assert EnvStatus.provisioning.counts_against_admission
    assert EnvStatus.starting.counts_against_admission
    assert not EnvStatus.stopped.counts_against_admission
    assert not EnvStatus.error.counts_against_admission


# --- slice 103: the `errored` argument itself (CT-32) ------------------------------------
#
# The table above never passes `errored=True` — `derive_status` is always called two-arg — so the
# branch that reads it had no direct unit coverage. Slice 103 changes what the caller COMPUTES that
# argument from (an `error`-severity entry in the stored issue list, rather than a single stored
# error), so leaving the argument itself unpinned would mean neither half was under test.


@pytest.mark.parametrize(
    ("op", "pod", "expected"),
    [
        # A recorded failure wins over the absent pod — there is no Failed phase to read.
        (EnvOp.create, None, EnvStatus.error),
        (EnvOp.start, None, EnvStatus.error),
        # …and over a live, Ready one: a bring-up can fail after create_pod (the front-Service
        # reconcile, the event reconcile), which is exactly the env the departure detector Retries.
        (EnvOp.create, READY, EnvStatus.error),
        (EnvOp.start, READY, EnvStatus.error),
        (EnvOp.create, NOT_READY, EnvStatus.error),
        # But NOT over the terminal ops: `delete` and `stop` answer before the error is ever read,
        # which is why the upgrade roll must record its failures under a BRING-UP op or they would
        # be invisible and the env would read as a silent `stopped`.
        (EnvOp.delete, None, EnvStatus.deleting),
        (EnvOp.stop, None, EnvStatus.stopped),
        (EnvOp.stop, READY, EnvStatus.stopping),
    ],
)
def test_derive_status_errored(op: EnvOp, pod: LivePod | None, expected: EnvStatus) -> None:
    assert derive_status(op, pod, errored=True) == expected


def test_errored_false_is_the_default_and_reads_the_pod() -> None:
    # The complement: with no recorded failure the pod decides, so a Failed phase still derives
    # `error` on its own (status.py resolves that internally — the caller never feeds it back in).
    assert derive_status(EnvOp.start, FAILED) == EnvStatus.error
    assert derive_status(EnvOp.start, FAILED, errored=False) == EnvStatus.error
    assert derive_status(EnvOp.start, READY, errored=False) == EnvStatus.running


# --- slice 110: the terminal-waiting wedge (CT-02/CT-06/CT-08) ---------------------------
#
# A Pending pod blocked on a definitionally-terminal reason can't start, so it derives `error`
# instead of sitting in provisioning/starting forever. The classifier is `live.wedged_reason` —
# ONE predicate shared with the store's fourth producer (test_store pins the sharing) — and the
# branch sits after the ready check, so every pod below is not-ready Pending.

WEDGED = [
    LivePod(phase="Pending", ready=False, waiting_reason="CreateContainerConfigError"),
    LivePod(phase="Pending", ready=False, waiting_reason="CreateContainerError"),
    LivePod(phase="Pending", ready=False, waiting_reason="InvalidImageName"),
    LivePod(phase="Pending", ready=False, unschedulable=True),
]


@pytest.mark.parametrize("pod", WEDGED)
def test_a_wedged_pending_pod_derives_error(pod: LivePod) -> None:
    assert derive_status(EnvOp.create, pod) == EnvStatus.error
    assert derive_status(EnvOp.start, pod) == EnvStatus.error


@pytest.mark.parametrize(
    "reason",
    ["ContainerCreating", "PodInitializing", "Pulling", "ErrImagePull", "ImagePullBackOff"],
)
def test_a_non_terminal_waiting_reason_stays_pending(reason: str) -> None:
    # The still-coming-up reasons are a healthy bring-up (R2: no false `error`), and
    # `ImagePullBackOff` is excluded BY RULING (qa_log Q3, CT-08): a stuck pull can self-heal, so
    # it keeps `starting` and stays visible through the "Image pull failed: …" status_reason
    # (pinned in test_store) rather than flipping to `error`.
    pod = LivePod(phase="Pending", ready=False, waiting_reason=reason)
    assert derive_status(EnvOp.create, pod) == EnvStatus.provisioning
    assert derive_status(EnvOp.start, pod) == EnvStatus.starting


def test_the_wedge_is_gated_on_the_pending_phase() -> None:
    # Conservative by design: the wedge verdict is scoped to the pod that never got its containers
    # started (#211-B). A pod past Pending keeps today's derivation even when a container is
    # waiting on a terminal reason mid-restart.
    pod = LivePod(phase="Running", ready=False, waiting_reason="CreateContainerConfigError")
    assert derive_status(EnvOp.start, pod) == EnvStatus.starting


def test_the_wedge_branch_is_pure_and_self_clearing() -> None:
    # D046: a pure fn of (op, pod, errored) — no clock, no stored verdict — so a controller
    # restart re-derives the same answer from the same snapshot, and a replaced/unblocked pod
    # clears the verdict by simply no longer deriving it.
    assert derive_status(EnvOp.start, WEDGED[0]) == derive_status(EnvOp.start, WEDGED[0])
    unblocked = LivePod(phase="Pending", ready=False, waiting_reason="ContainerCreating")
    assert derive_status(EnvOp.start, unblocked) == EnvStatus.starting


def test_the_earlier_rows_still_outrank_the_wedge() -> None:
    # The branch sits AFTER the op, errored and ready checks: a terminal op answers first, a
    # recorded error still short-circuits ahead (which is what lets the fourth producer read
    # `not meta.has_error` as "a live path fired"), and a ready pod is running.
    assert derive_status(EnvOp.stop, WEDGED[0]) == EnvStatus.stopping
    assert derive_status(EnvOp.delete, WEDGED[0]) == EnvStatus.deleting
    assert derive_status(EnvOp.start, WEDGED[0], errored=True) == EnvStatus.error
    assert derive_status(EnvOp.start, READY) == EnvStatus.running
