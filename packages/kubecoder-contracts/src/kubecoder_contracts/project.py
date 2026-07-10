"""The curated per-repo build-unit manifest: `.kubecoder/project.yaml` (D148).

This is the author-facing file naming a repo's **stable build/test/lint/setup entry points**,
one set per build unit ("component"). It lives beside `.kubecoder/config.yaml` (the
environment-shape `Manifest`) but owns a distinct concern: `config.yaml` owns the environment's
*shape* (extra repos, apt packages, secrets, toolchain sidecars), `project.yaml` owns *project
automation*. Unlike `config.yaml` (controller-parsed), `project.yaml` is read by `kc` (the worker
Go binary), which hand-writes its own Go mirror of this schema — so this model is the **schema of
record**, not a codegen source, and is deliberately kept OUTSIDE the worker Go-codegen closure
(the `str | list[str]` verb union has no faithful Go projection, and `kc` reads YAML the generated
json-tagged struct would not serve). See `docs/project-manifest.md` and `docs/go-codegen.md`.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import Field, field_validator, model_validator

from .manifest import ManifestBase

# An `autopatch.cycle` cadence: a positive integer followed by a unit (h/d/w/m/y), e.g. "2w".
# Reserved for the out-of-scope Ansible scheduler — validated here so a malformed cadence fails
# at parse, but read by nothing in this package. The `> 0` check is enforced separately on the
# captured numeric part (this pattern alone still matches `0w`), mirroring `_SHM_QUANTITY`.
_CYCLE = re.compile(r"^(?P<value>[0-9]+)(?P<unit>[hdwmy])$")


class ProjectComponent(ManifestBase):
    """One build unit in `project.yaml`'s `projects:` map.

    Keyed by component name: `root` means the repo itself, every other key is a folder name
    (e.g. `frontend`, `backend`). Each verb field (`setup`/`build`/`test`/`lint`) accepts a scalar
    string OR a sequence of strings and is normalized to an ordered `list[str]` (empty when
    absent); the statements run in file order. `description` is a human summary (the MCP
    `list_projects` tool consumes it; on `root` it is the repo's own description). `cwd` overrides
    the working directory; when absent the reader defaults it to the component key — the folder
    name — with `root` resolving to the repo root, so the contract stores it verbatim and does not
    resolve the default (it does not know the key). `jenkins` is the pipeline name — repo-level on
    `root`, a rare per-component override elsewhere.
    """

    setup: list[str] = Field(default_factory=list)
    build: list[str] = Field(default_factory=list)
    test: list[str] = Field(default_factory=list)
    lint: list[str] = Field(default_factory=list)
    description: str | None = None
    # Canonical key is `cwd`, matching `Manifest.cwd` — there is deliberately no `path` synonym
    # (a single forbid-clean key). Absent = None; the worker resolves the default (= the component
    # key; `root` = repo root). This is the key task 02's Go reader mirrors exactly.
    cwd: str | None = None
    jenkins: str | None = None

    @field_validator("setup", "build", "test", "lint", mode="before")
    @classmethod
    def _coerce_statements(cls, value: Any) -> Any:
        # A verb accepts a bare string (one statement) or a list of strings (many, in order); an
        # absent or YAML-null field is no statements (empty list — the worker's skip case, not an
        # error). A scalar wraps to a single-element list; a list passes through for element
        # validation; any other type falls through to the normal `list[str]` type error.
        if value is None:
            return []
        if isinstance(value, str):
            return [value]
        return value


class Autopatch(ManifestBase):
    """Top-level `autopatch:` block — reserved for the out-of-scope Ansible CronJob scheduler.

    Defined + validated so the auto-patch opt-in and cadence travel *with the repo* and avoid a
    later rename; **consumed by nothing** in this package. Today it carries only `cycle`, a cadence
    string like `2w`.
    """

    cycle: str

    @model_validator(mode="after")
    def _validate_cycle(self) -> Autopatch:
        # A malformed/empty cadence fails at parse (naming the offending value), matching the
        # `_validate_tool` / shmSize style — even though nothing in this package reads it.
        match = _CYCLE.fullmatch(self.cycle)
        if match is None or int(match.group("value")) <= 0:
            raise ValueError(
                f"autopatch cycle {self.cycle!r} is not a valid cadence "
                "(a positive integer followed by a unit h/d/w/m/y, e.g. '2w')"
            )
        return self


class ProjectManifest(ManifestBase):
    """Parsed `.kubecoder/project.yaml` (D148).

    A `projects:` map keyed by component name (`root` special = the repo itself) plus an optional
    top-level `autopatch:` block. Lenient: neither `projects` nor a `root` entry is required (a repo
    may declare only sub-components), but repo-level `description`/`jenkins`, when intended, live
    under `root`. `extra="forbid"` throughout — unknown keys are rejected, never silently dropped.
    """

    projects: dict[str, ProjectComponent] = Field(default_factory=dict)
    autopatch: Autopatch | None = None
