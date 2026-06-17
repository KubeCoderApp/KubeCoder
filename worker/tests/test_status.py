from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from kubecoder_worker.context import WorkerContext
from kubecoder_worker.status import StatusWriter
from kubecoder_worker.steps import SetupState, run_setup


def test_write_once_emits_status_json(
    make_context: Callable[..., WorkerContext], tmp_path: Path
) -> None:
    status_file = tmp_path / "env" / "worker-status.json"
    ctx = make_context(status_file=status_file)
    state = SetupState([])
    run_setup([], state)
    ctx.setup_state = state

    writer = StatusWriter(ctx)
    writer.write_once()

    data = json.loads(status_file.read_text(encoding="utf-8"))
    assert data["envId"] == "ns-proj-abc123"
    assert data["phase"] == "ready"
    assert data["tunnel"]["state"] == "inactive"
    assert "updatedAt" in data
    # no leftover temp file
    assert not status_file.with_suffix(".json.tmp").exists()
