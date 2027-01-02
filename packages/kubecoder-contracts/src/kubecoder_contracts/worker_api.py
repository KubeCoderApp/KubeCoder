"""Surface ③ — the worker REST API responses (served by the worker, parsed by the
controller). See docs/api/worker-api.md.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import Field

from ._base import CamelModel
from .session import SessionView
from .setup_status import SetupStatus


class TunnelState(StrEnum):
    inactive = "inactive"
    starting = "starting"
    login_required = "login_required"
    active = "active"


class TunnelStatus(CamelModel):
    state: TunnelState
    # a link that 307-redirects (through the controller) to the vscode://
    # deep link, so it is tappable in clients like Telegram; the worker emits the
    # raw vscode:// value, which the controller rewrites to this form before
    # surfacing it (D089)
    url: str | None = None
    # present only on the first-ever device login across all envs (D042)
    verification_uri: str | None = None
    user_code: str | None = None
    expires_at: datetime | None = None


class SshdState(StrEnum):
    """The in-pod sshd's lifecycle, as the worker reports it (slice 170).

    Hyphenated slugs, ``StepStatus``'s spelling rather than ``TunnelState.login_required``'s
    underscore. ``disabled`` is the env-config-carries-no-sshd-block answer;
    ``awaiting-identity`` is the window before the controller's first host-identity push, and a
    bare host key with no certificate is ``running``, not ``failed``.
    """

    disabled = "disabled"
    awaiting_identity = "awaiting-identity"
    starting = "starting"
    running = "running"
    failed = "failed"


class SshdStatus(CamelModel):
    """`GET /capabilities/sshd` and the `sshd` member of `/status` — one shape, always present."""

    state: SshdState
    # the folder on disk a Remote-SSH window opens, or the one `.code-workspace` file at that
    # folder's top level; present iff `state` is `running`. The controller builds the deep link of
    # its `ssh/open` redirect from it (D089): the host in that link is the controller's to know
    opens: str | None = None
    # the delivered host certificate's expiry; null while none is in play
    certificate_not_after: datetime | None = None


class SshdHostIdentity(CamelModel):
    """`PUT /capabilities/sshd/host-identity` — the env's whole host identity, every time.

    No partial update and no read-back: the controller owns the key and its certificate and
    pushes both, so a certificate that arrives after the key is a second full push. The key is the
    env's own where the deployment configures a ``stepCa``, and the one key every env shares where
    it configures none.
    """

    private_key: str
    # null when the controller holds none — no stepCa configured, or a signing failure with no
    # certificate in hand; a bare key still yields a running sshd
    certificate: str | None = None


class EditorState(StrEnum):
    """The environment's web editor, `code serve-web`, as the worker reports it.

    The worker runs it from the pod's start in every environment, so there is no ``disabled``.
    ``failed`` alternates with ``starting`` while the worker restarts an editor that keeps exiting.
    """

    starting = "starting"
    running = "running"
    failed = "failed"


class EditorStatus(CamelModel):
    """The `editor` member of `/status` — always present."""

    state: EditorState
    # the folder on disk the editor opens for a frame that names none, or the one
    # `.code-workspace` file at that folder's top level; present iff `state` is `running`
    opens: str | None = None
    # the port the editor's gate listens on, on the pod's address; present iff `state` is `running`
    port: int | None = None


class EditorToken(CamelModel):
    """`GET /capabilities/editor/token` — the environment's editor token, which the editor's gate
    checks in the `X-Editor-Token` header."""

    token: str


class HttpsState(StrEnum):
    """Whether the worker ends the HTTPS of the environment's ports.

    ``disabled`` is an environment without such a port, which one on a deployment with an HTTPS
    proxy always is. A certificate that has ended counts as none, so ``serving`` goes back to
    ``awaiting-certificate`` at its end.
    """

    disabled = "disabled"
    awaiting_certificate = "awaiting-certificate"
    serving = "serving"


class HeldCertificate(CamelModel):
    """The certificate the worker ends HTTPS with, by what tells whether it is the right one."""

    host: str  # the one DNS name or IP address it is for
    not_after: datetime
    # which root it is from: the root's Subject Key Identifier, in lower-case hex
    root: str


class HttpsStatus(CamelModel):
    """The `https` member of `/status` — always present."""

    state: HttpsState
    certificate: HeldCertificate | None = None  # present iff `state` is `serving`


class HttpsCertificate(CamelModel):
    """`PUT /capabilities/https/certificate` — the env's certificate and its key, whole every time.

    One certificate does for every port of the env. The worker keeps both in memory alone, so a
    restarted one waits for them again.
    """

    private_key: str  # PEM
    # PEM: the env's own certificate, then the one that signed it, which a browser doesn't know
    certificate_chain: str


class StepStatus(StrEnum):
    pending = "pending"
    in_progress = "in-progress"
    done = "done"
    skipped = "skipped"
    failed = "failed"


class ReadyStep(CamelModel):
    name: str
    status: StepStatus
    error: str | None = None  # populated when status == failed


class ReadyzReport(CamelModel):
    """`/readyz` — the load-bearing env-ready signal (worker setup only, no services)."""

    ready: bool
    phase: str
    steps: list[ReadyStep] = Field(default_factory=list)


class EnvActivity(CamelModel):
    """The environment's use as the worker sees it (slice 243).

    ``inUse`` says whether the environment is in use right now: a VS Code window connected, an SSH
    or SFTP session open, or a Claude turn in flight in any session, interactive or headless, save
    one whose registry row carries a ``nudgeExclusion``. It is not any session's ``working`` (D269),
    the timers' verdict, which counts a background shell after a finished turn.

    ``lastUsedAt`` is the newest instant of real use the worker has seen, in or out of use: the
    last window report, the end of the last SSH or SFTP session, or the newest session message —
    for a session under a ``nudgeExclusion``, the use the exclusion records instead. Null when the
    worker has seen none. Presence history is the worker's process memory, so a fresh
    pod reports only what its sessions' messages carry.
    """

    in_use: bool
    last_used_at: datetime | None = None


class WorkerStatus(CamelModel):
    env_id: str
    phase: str
    code_tunnel: TunnelStatus
    sshd: SshdStatus
    editor: EditorStatus
    https: HttpsStatus
    setup: SetupStatus | None = None  # advisory setup status; absent until the worker writes it
    # whether `setup` is the advisory sequence's LAST status. The controller cannot derive this
    # from `setup.overall`, which reads `succeeded` in every gap between one step's outcome and
    # the next step being appended.
    setup_final: bool
    # the env's WHOLE Claude Code session set, both kinds, as the same `SessionView` the session
    # list serves. A worker with no sessions sends no `sessions` key at all — surface ③ drops
    # the empty list (`omitempty`), the same absence-is-the-empty-list rule `GET /sessions`
    # states, and the absent key reads back here as `[]`.
    sessions: list[SessionView] = Field(default_factory=list)
    activity: EnvActivity
