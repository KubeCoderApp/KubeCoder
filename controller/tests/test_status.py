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
