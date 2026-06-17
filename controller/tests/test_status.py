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
