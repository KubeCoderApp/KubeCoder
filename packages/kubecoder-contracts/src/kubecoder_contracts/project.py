"""The curated per-repo build-unit manifest: `.kubecoder/project.yaml` (D148).

This is the author-facing file naming a repo's **stable build/test/lint/setup entry points**,
one set per build unit ("component"). It lives beside `.kubecoder/config.yaml` (the
environment-shape `Manifest`) but owns a distinct concern: `config.yaml` owns the environment's
*shape* (extra repos, apt packages, secrets, toolchain sidecars), `project.yaml` owns *project
automation*. The controller parses it with this model only to list an env's projects; everything
that runs a verb reads it through `kc` (the worker Go binary), which hand-writes its own Go mirror
of this schema — so this model is the **schema of record**, not a codegen source, and is
deliberately kept OUTSIDE the worker Go-codegen closure (the `str | list[str]` verb union has no
faithful Go projection, and `kc` reads YAML the generated json-tagged struct would not serve). See
`docs/project-manifest.md` and `docs/go-codegen.md`.
"""

from __future__ import annotations

from typing import Any

from pydantic import Field, field_validator

from .manifest import ManifestBase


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
        # error), and a YAML-null list item is no statement. A scalar wraps to a single-element
        # list; any other type falls through to the normal `list[str]` type error.
        if value is None:
            return []
        if isinstance(value, str):
            return [value]
        if isinstance(value, list):
            return [item for item in value if item is not None]
        return value


class Autopatch(ManifestBase):
    """Top-level `autopatch:` block — reserved for the out-of-scope Ansible CronJob scheduler.

    Defined so the auto-patch opt-in and cadence travel *with the repo* and avoid a later rename;
    **consumed by nothing** in this package. Today it carries only `cycle`, a cadence string like
    `2w`. Its form is not checked, by this model or by `kc`.
    """

    cycle: str | None = None


class ProjectManifest(ManifestBase):
    """Parsed `.kubecoder/project.yaml` (D148).

    A `projects:` map keyed by component name (`root` special = the repo itself) plus an optional
    top-level `autopatch:` block. Lenient: neither `projects` nor a `root` entry is required (a repo
    may declare only sub-components), but repo-level `description`/`jenkins`, when intended, live
    under `root`. `extra="forbid"` throughout — unknown keys are rejected, never silently dropped.
    """

    projects: dict[str, ProjectComponent] = Field(default_factory=dict)
    autopatch: Autopatch | None = None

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
