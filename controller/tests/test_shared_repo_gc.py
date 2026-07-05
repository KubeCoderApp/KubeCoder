"""TS-10 — SharedRepoGCService/Loop: weekly due-based git gc over shared clones, injected clock,
per-clone fault isolation (slice 058, Task 7, CT-14/Q6/REQ-GC-OWN)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from kubecoder_controller.config import ControllerConfig
from kubecoder_controller.shared_repo_gc import (
    GC_STAMP_RELPATH,
    WEEK,
    SharedRepoGCLoop,
    SharedRepoGCService,
)
from kubecoder_controller.storage import StorageManager

from .conftest import SAMPLE_CONFIG, RecordingGit

NOW = datetime(2026, 7, 5, 12, 0, tzinfo=UTC)


def _storage(tmp_path: Path) -> StorageManager:
    config = ControllerConfig.model_validate(
        {**SAMPLE_CONFIG, "storage": {**SAMPLE_CONFIG["storage"], "zfsMountPath": str(tmp_path)}}
    )
    return StorageManager(config)


def _clone(storage: StorageManager, env_id: str, slug: str) -> Path:
    clone = storage.shared_repo_dir(env_id, slug)
    (clone / ".git").mkdir(parents=True)
    return clone


def test_gc_runs_and_stamps_when_marker_absent(tmp_path: Path) -> None:
    # TS-10-01: a clone with no marker is due → git.gc(clone) runs and the marker is rewritten.
    storage = _storage(tmp_path)
    git = RecordingGit()
    clone = _clone(storage, "proj-a1b2c3", "netide-thing")
    SharedRepoGCService(storage, git, clock=lambda: NOW).run_gc_pass()

    assert git.gcs == [str(clone)]
    assert (clone / GC_STAMP_RELPATH).read_text(encoding="utf-8") == NOW.isoformat()


def test_gc_runs_when_marker_older_than_a_week(tmp_path: Path) -> None:
    # TS-10-01: a marker >= WEEK old is due.
    storage = _storage(tmp_path)
    git = RecordingGit()
    clone = _clone(storage, "proj-a1b2c3", "netide-thing")
    (clone / GC_STAMP_RELPATH).write_text(
        (NOW - timedelta(seconds=WEEK + 60)).isoformat(), encoding="utf-8"
    )
    SharedRepoGCService(storage, git, clock=lambda: NOW).run_gc_pass()
    assert git.gcs == [str(clone)]


def test_gc_skips_when_recently_gced(tmp_path: Path) -> None:
    # TS-10-02: a clone GC'd 1 day ago is NOT due (due-based, not per-restart).
    storage = _storage(tmp_path)
    git = RecordingGit()
    clone = _clone(storage, "proj-a1b2c3", "netide-thing")
    stamp = (NOW - timedelta(days=1)).isoformat()
    (clone / GC_STAMP_RELPATH).write_text(stamp, encoding="utf-8")

    SharedRepoGCService(storage, git, clock=lambda: NOW).run_gc_pass()

    assert git.gcs == []  # not due
    assert (clone / GC_STAMP_RELPATH).read_text(encoding="utf-8") == stamp  # marker untouched


def test_gc_pass_is_fault_isolated_per_clone(tmp_path: Path) -> None:
    # TS-10-03: one clone raising during gc never aborts the pass; the others are still GC'd.
    storage = _storage(tmp_path)
    boom = _clone(storage, "proja-a1b2c3", "boom-repo")
    ok = _clone(storage, "projb-b4c5d6", "ok-repo")

    class FlakyGit(RecordingGit):
        def gc(self, dest):
            if str(dest) == str(boom):
                raise RuntimeError("gc boom")
            super().gc(dest)

    git = FlakyGit()
    SharedRepoGCService(storage, git, clock=lambda: NOW).run_gc_pass()

    assert git.gcs == [str(ok)]  # the healthy clone was GC'd despite the other failing
    assert not (boom / GC_STAMP_RELPATH).is_file()  # the failed clone was not stamped


def test_loop_tick_runs_the_pass_and_stop_halts(tmp_path: Path) -> None:
    # TS-10-04: the loop's directly-callable _tick_once runs the pass; start()/stop() manage the
    # daemon (mirrors RecoveryLoop).
    storage = _storage(tmp_path)
    git = RecordingGit()
    clone = _clone(storage, "proj-a1b2c3", "netide-thing")
    service = SharedRepoGCService(storage, git, clock=lambda: NOW)
    loop = SharedRepoGCLoop(service, tick=0.01)

    loop._tick_once()
    assert git.gcs == [str(clone)]

    loop.start()
    loop.stop()
    assert loop._stop.is_set()
