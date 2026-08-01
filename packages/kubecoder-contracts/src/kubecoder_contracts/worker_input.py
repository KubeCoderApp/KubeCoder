"""The worker input contract (mounted), non-HTTP half of surface ③.

The controller authors a per-env ConfigMap (this model, e.g. at
`/etc/kubecoder/env.json`) + pod-spec env vars; the worker reads them and does not
fetch from the controller (D003).

NOTE: the worker still **never clones** — the controller clones the repos itself onto the
ZFS share before composing the pod (D045). The `repo_dirs` field carries **only the
directory names of those already-cloned checkouts** so the worker knows which repos the
env was configured with; it is deliberately named `repo_dirs`, **not** `repos`, and
reintroduces no cloning. The worker's job is: wire github auth, run `setup`, render CLAUDE.md +
launch/resume Claude in `cwd`, and run the tunnel. (Refines worker.md R2 / D005.)
"""

from __future__ import annotations

from pydantic import Field

from ._base import CamelModel
from .environment import GithubLevel


class WorkerGithub(CamelModel):
    level: GithubLevel


class WorkerCodeTunnel(CamelModel):
    auto_start: bool = True  # always-on by default (D057)
    tunnel_name: str


class WorkerClaudeCode(CamelModel):
    # Defaults to suppressed: the env does NOT auto-seed the default `claude` session
    # unless a profile sets this true (deployment-wide, no manifest override).
    auto_start: bool = False


class WorkerPreamble(CamelModel):
    # Env-level free-text guidance the controller projects from `manifest.preamble.instructions`
    # (D147); the worker renders it into the container-local CLAUDE.md. Empty ("") is the normal
    # absent state — it serializes to the Go-zero/omitted shape. Replaces the retired `facts`.
    instructions: str = ""


class InstructionSection(CamelModel):
    """One per-service/per-tool instruction block projected into the env-pod CLAUDE.md (D147).

    The controller emits one entry per in-use service/tool whose resolved `instructions` is
    non-empty (task 02); the worker renders `name` as a heading and `instructions` as the body
    (task 03). Both fields are required — an entry with an empty name or body would render an
    empty section, so a section only exists when it has content.
    """

    name: str  # the CLAUDE.md heading (the service/tool name)
    instructions: str  # the section body


class WorkerEnvConfig(CamelModel):
    """Content of the per-env ConfigMap the worker reads at startup."""

    env_id: str
    cwd: str  # relative to /work; Claude launches here (D041)
    github: WorkerGithub
    # None when the code-tunnel capability is not enabled for this env → the tunnel
    # endpoints answer 409 capability-unavailable.
    code_tunnel: WorkerCodeTunnel | None = None
    # Always present (Claude is never an absent capability) — the block always carries a
    # defined `autoStart`; defaults suppressed (no default `claude` session auto-seeded).
    claude_code: WorkerClaudeCode = Field(default_factory=WorkerClaudeCode)
    preamble: WorkerPreamble = Field(default_factory=WorkerPreamble)
    # Per-service/per-tool instruction blocks the controller projects from the resolved catalog
    # (D147): one entry per in-use service/tool whose `instructions` is non-empty, in a
    # controller-chosen deterministic order (task 02 populates; task 03 renders). Empty by default
    # (nothing to render); omitted on the wire when empty. wire: instructionSections
    instruction_sections: list[InstructionSection] = Field(default_factory=list)
    packages: list[str] = Field(default_factory=list)  # apt packages installed before `setup`
    setup: list[str] = Field(default_factory=list)
    # Ordered repo directory names (relative to /work) of the already-cloned checkouts — the
    # primary repo's dir first, then each manifest extra repo in configured order. It is the
    # worker's `kc project` fan-out set outright, and the ordered start of its launch-cwd
    # discovery, which goes on to scan the work root for repos this list does not name
    # (D045: the controller clones, this only names the dirs).
    repo_dirs: list[str] = Field(default_factory=list)  # wire: repoDirs
    # Present-flags (D085): whether each elevated write kubeconfig is projected for this env
    # (~/.kube/config-dev-write, ~/.kube/config-prd-write). The worker uses them only to
    # decide whether to list each write file in CLAUDE.md (declarative, no fetch — D003).
    kube_dev_write: bool = False
    kube_prd_write: bool = False
    control_port: int = 44555
