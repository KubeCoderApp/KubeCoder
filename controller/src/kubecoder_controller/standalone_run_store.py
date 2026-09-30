"""The in-flight records of standalone prompt runs, on the ZFS share (slice 237): how far each run
has got, which the controller's memory would lose to a restart and its boot pass needs::

    <zfs>/system/prompt-runs/<runId>.json
    # {"runId", "repo", "askedAt", "envId", "sessionName", "startedEnvironment"}

One file per run in flight: written as the run is accepted, rewritten each time it reports how far
it got, and removed once it has ended. A file still there at startup is a run a previous controller
lost. Each write is whole, tmp-then-replace, so a reader sees the old file or the new one. A file
that does not read as a record is logged as an error and left where it is.
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError
from pydantic.alias_generators import to_camel

from .config import SYSTEM_SUBDIR

logger = logging.getLogger(__name__)

PROMPT_RUNS_DIRNAME = "prompt-runs"


class StoredRun(BaseModel):
    """A standalone run in flight, as the share holds it."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="ignore", frozen=True
    )

    run_id: str
    repo: str
    asked_at: datetime
    env_id: str | None = None  # None until the run has picked or started an environment
    session_name: str | None = None  # None until the run's session exists
    started_environment: bool = False  # the run started env_id, which makes it the run's to stop


class StandaloneRunStore:
    """The in-flight records of every standalone run, one file each."""

    def __init__(self, zfs_root: Path) -> None:
        self._root = zfs_root

    @property
    def directory(self) -> Path:
        return self._root / SYSTEM_SUBDIR / PROMPT_RUNS_DIRNAME

    def in_flight(self) -> list[StoredRun]:
        """Every record on the share, in the order the runs were asked for."""
        runs: list[StoredRun] = []
        for path in self.directory.glob("*.json"):
            try:
                runs.append(StoredRun.model_validate_json(path.read_bytes()))
            except (OSError, ValidationError):
                logger.error(
                    "%s does not read as a standalone run in flight; no restart cleans up after it",
                    path,
                    exc_info=True,
                )
        return sorted(runs, key=lambda run: (run.asked_at, run.run_id))

    def write(self, run: StoredRun) -> None:
        path = self._path(run.run_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(run.model_dump_json(by_alias=True), encoding="utf-8")
        tmp.replace(path)

    def remove(self, run_id: str) -> None:
        self._path(run_id).unlink(missing_ok=True)

    def _path(self, run_id: str) -> Path:
        return self.directory / f"{run_id}.json"
