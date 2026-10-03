"""The slice of `.kubecoder/project.yaml` the controller's project list reads (D148).

`project.yaml` names a repo's build/test/lint/setup entry points, one set per build unit
("component"). Its full schema is the worker's Go reader's (`kc`, the run fan-out and the setup
walk all read it there). The controller parses the file only to list an env's projects, so this
model holds only what a listing row reads — each component's key, `description` and `cwd` — and
ignores every other key. See `docs/project-manifest.md`.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ProjectComponent(BaseModel):
    """One component of `project.yaml`'s `projects:` map, as a listing row reads it.

    `description` is a human summary. `cwd` is the working-directory override, stored verbatim:
    when it is absent the reader resolves the default (the component key; `root` = the repo root).
    """

    model_config = ConfigDict(extra="ignore")

    description: str | None = None
    cwd: str | None = None


class ProjectManifest(BaseModel):
    """Parsed `.kubecoder/project.yaml`: its `projects:` map, keyed by component name."""

    model_config = ConfigDict(extra="ignore")

    projects: dict[str, ProjectComponent] = Field(default_factory=dict)

    @field_validator("projects", mode="before")
    @classmethod
    def _null_is_empty(cls, value: Any) -> Any:
        # A YAML-null `projects:` (every entry commented out) is no components, and a YAML-null
        # component (a bare `docs:`) is one with no fields, as `kc`'s Go reader reads them.
        if value is None:
            return {}
        if isinstance(value, dict):
            return {name: {} if body is None else body for name, body in value.items()}
        return value
