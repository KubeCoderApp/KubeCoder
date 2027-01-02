"""The :class:`EnvironmentStore` — reconstructs the full ``Environment`` projection from
the durable + live sources, with no database (D019/D046).

Sources, per env:

- ``metadata.json`` on ZFS → identity (``envId``/``repo``), ``createdAt``, desired ``op``, the
  recorded last activity.
- the on-disk ``.kubecoder/config.yaml`` → the env's *shape* (profile, services, ports,
  capabilities, ref, the declared repos) — read fresh every time (D045), so an ad-hoc edit
  takes effect on the next read.
- the live pod/service (from the watch cache) → pod phase/ready/node, the LB IP, and the host the
  env is reached at where the deployment has no DNS suffix.
- the in-memory :class:`~kubecoder_controller.live.WorkerStatusCache`, holding the last
  ``WorkerStatus`` the SSE subscriber pulled from the env's worker ``GET /status`` (surface
  ③) → Claude session state + tunnel state + advisory setup + whether the env is in use.
  Worker-derived detail is
  derived from cache-entry *presence*: a stopped/unreachable env has no entry and projects
  none. Pulling ``/status`` (controller → worker, on the SSE channel) is consistent with
  D002 — D002 only forbids a *worker → controller* surface, not the controller reading the
  worker.

``status`` itself is the pure :func:`~kubecoder_controller.status.derive_status` of the op
+ live pod. Building is a pure function of these inputs (:class:`EnvironmentBuilder`); the
store just gathers them.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from kubecoder_contracts import (
    Capabilities,
    CapacityExemptCapability,
    CodeTunnelCapability,
    DeadWeightCopy,
    DeclaredRepo,
    EditorCapability,
    EditorCapabilityState,
    EditorState,
    Endpoints,
    Environment,
    EnvIssue,
    EnvMode,
    EnvStatus,
    FleetAdminCapability,
    GithubCapability,
    GithubLevel,
    HttpsState,
    IssueSeverity,
    Manifest,
    PodInfo,
    Port,
    SambaCapability,
    ServiceStatus,
    ServiceTermination,
    SessionEntry,
    SessionMode,
    SessionState,
    SessionView,
    SetupStatus,
    SetupStepStatus,
    SshdCapability,
    SshdState,
    Storage,
    TunnelState,
    WorkerStatus,
)

from . import layout, naming
from .certificate_authority import may_sign_for
from .config import (
    ControllerConfig,
    ExposureConfig,
    Settings,
    SshdConfig,
    profile_memory_limit,
)
from .dead_weight import DeadWeightDetector, ProjectShare
from .env_shape import (
    application_ports,
    normalized_services,
    normalized_tools,
    reached_at,
    service_exposed_ports,
)
from .gitclient import github_repo_url
from .live import (
    UNSCHEDULABLE_REASON,
    ContainerTermination,
    CrashLoop,
    LiveCache,
    LivePod,
    LiveService,
    WorkerStatusCache,
    crash_loop_kind,
    wedged_reason,
)
from .manifest_reader import (
    ManifestInvalid,
    ManifestNotFound,
    manifest_path,
    read_manifest,
    repo_checkout_dir,
    repo_dir_name,
)
from .metadata import EnvMetadata, MetadataStore
from .own_address import OwnAddress
from .podcomposer import WORK_MOUNT_PATH, shared_repo_mount_path
from .status import derive_status

logger = logging.getLogger(__name__)

# The derived statuses for which a live-pod bring-up phrase is surfaced as status_reason
# (Concern C, #78). Gated on the derived PENDING status — NOT pod.ready — so a Failed-phase
# or wedged-Pending pod (derived `error`) gets no misleading "Starting pod" rider.
_SETUP_PENDING_STATUSES = {EnvStatus.provisioning, EnvStatus.starting}
# Raw k8s `state.waiting.reason` tokens that mean an image pull is in progress / has failed.
_PULLING_REASON = "Pulling"
_PULL_FAILED_REASONS = {"ErrImagePull", "ImagePullBackOff"}
_STARTING_POD_PHRASE = "Starting pod"


def _max_dt(*values: datetime | None) -> datetime | None:
    present = [v for v in values if v is not None]
    return max(present) if present else None


def _composed_profile_name(manifest: Manifest | None, config: ControllerConfig) -> str:
    """The profile the projection may claim — the requested one only when the catalog holds it.

    The projection reads the **on-disk** file, which can diverge from what the pod was composed
    from: an operator mid-edit, or an env in recovery mode whose config names a profile the catalog
    does not have. The fallback is what keeps the env card honest in both cases and, structurally,
    what makes ``EnvironmentBuilder.build``'s deliberate ``profiles[...]`` subscript safe — without
    it the card raises ``KeyError`` for exactly the envs a dangling profile puts on the floor.

    Nothing here diagnoses the divergence: no issue is produced and the catalog Secret is not read.
    This is the same manifest-through-``ControllerConfig`` resolution the projection already
    performs for the ports, the services and the tunnel defaults.

    The membership test is deliberately **falsy-gated**, matching ``ControllerConfig.profile``'s
    ``name or default_profile``: an absent or empty ``profile`` is a legitimate request for the
    default."""
    requested = manifest.profile if manifest else None
    if requested and requested in config.profiles:
        return requested
    return config.default_profile


def _curated_status_reason(meta: EnvMetadata, pod: LivePod | None, status: EnvStatus) -> str | None:
    """The ``status_reason`` rider (slice 031, Concern C, #78).

    A recorded **error**'s detail always wins — the most recently appended one
    (``EnvMetadata.latest_error``), so the newest failure explains the env exactly as it did when
    recording an error overwrote rather than appended. What rides here is therefore whatever prose
    the producer curated and never an exception repr (#268) — this rider is the second surface that
    text used to reach. A **title-only** entry rides no reason at all, which is a valid entry
    rather than a hole to backfill from the title.

    Otherwise, only for a still-coming-up env (the derived pending statuses
    ``provisioning``/``starting`` — NOT ``pod.ready``, so a Failed-phase or wedged-Pending pod
    derived ``error`` gets no rider), the live pod's raw ``waiting`` reason + image is curated into
    a friendly lifecycle phrase. The raw k8s token is never surfaced; a pull reason with no image
    falls back to ``Starting pod`` rather than emit ``Downloading None``.

    **The gate is an error, never merely a stored entry.** A ``warning``-severity entry does not
    take this branch: it is not a failure, so it must neither become the env's ``status_reason``
    nor rob a healthily-provisioning env of its ``Downloading …`` / ``Starting pod`` rider. This is
    the first place a stored warning would otherwise change what the operator sees."""
    recorded = meta.latest_error
    if recorded is not None:
        return recorded.detail
    if status not in _SETUP_PENDING_STATUSES or pod is None:
        return None
    reason = pod.waiting_reason
    if pod.waiting_image:
        if reason == _PULLING_REASON:
            return f"Downloading {pod.waiting_image}"
        if reason in _PULL_FAILED_REASONS:
            return f"Image pull failed: {pod.waiting_image}"
    # ContainerCreating / PodInitializing, a pull reason with no image, or a not-ready
    # container with no informative waiting reason → the generic bring-up phrase.
    return _STARTING_POD_PHRASE


# The issue channel's operator-facing copy (D165). Producers own their own wording: an entry is
# pure prose, so these strings ARE the affordance — there is no `kind` a consumer could branch on.
_DEAD_WEIGHT_TITLE = "Leftover repository copies"
_FAILED_POD_TITLE = "The environment's pod failed"
# Names what happened in the operator's terms — never the raw ``Failed`` phase token. "Will not come
# back on its own" is the meaning of the phase, not a guess: ``FAILED_PHASES`` is the set of phases
# that mean the pod is dead for good (live.py). Starting the env again IS the route out — ``start``
# refuses only a ``deleting`` env (environment_service.py), which is why the bot's error keyboard
# offers Retry.
_FAILED_POD_DETAIL = (
    "The pod terminated and will not come back on its own. "
    "Start the environment again to bring it back up."
)
# The same entry, enriched when the corpse carries a death token (``LivePod.death_reason``,
# ``live._death_reason``, slice 110): it names that Kubernetes reported a terminal reason, in the
# operator's terms — never the raw token (departure.py's curation contract; the log dumps it). The
# generic ``_FAILED_POD_DETAIL`` is kept byte-for-byte where the field is ``None`` (a corpse whose
# terminal token the controller could not read — the #213 posture).
_FAILED_POD_DETAIL_NAMED = (
    "The pod terminated and will not come back on its own; Kubernetes reported a terminal reason "
    "for it. Start the environment again to bring it back up."
)
# The wedge entry (slice 110): a Pending pod blocked on a terminal waiting reason derives `error`
# (status.py) and this producer explains it — one curated detail per token `wedged_reason` can
# return, in the operator's terms plus the remedy (fix the cause, then Start — which recomposes
# and recreates the pod, environment_service.py). NEVER the raw k8s token — test_store pins both
# that and the keyset (a reason cannot join the terminal set without its prose).
_WEDGED_POD_TITLE = "The environment's pod cannot start"
_WEDGED_POD_DETAILS = {
    "CreateContainerConfigError": (
        "A secret or configuration value the pod references is missing, so its container "
        "cannot be created. Fix the missing value and start the environment again."
    ),
    "CreateContainerError": (
        "Kubernetes could not create the environment's container. Fix the underlying "
        "problem and start the environment again."
    ),
    "InvalidImageName": (
        "The environment's container image name is invalid, so the image can never be "
        "pulled. Fix the image reference and start the environment again."
    ),
    UNSCHEDULABLE_REASON: (
        "The environment's pod cannot be scheduled — no node currently satisfies its "
        "resource or placement requirements. Free up capacity or fix the placement, then "
        "start the environment again."
    ),
}
# The crash-loop entry (slice 142, #531; slice 184, #551): a pod that keeps restarting a container
# instead of being Ready derives `error` (status.py, `live.crash_loop_kind`) and this branch is what
# explains it. Curated like the wedge details above — the raw `CrashLoopBackOff` token stays off the
# card — and it names the remedy: fix the cause, then Start, which recomposes and recreates the pod
# (environment_service.py). Each detail carries NO restart count and no other per-read-varying value
# ON PURPOSE: `events._detail_for` compares this assembled prose to decide whether to re-render the
# card, so a counter in this text would re-render it on every crash.
#
# ONE title, one detail per `CrashLoop` member — keyed on the predicate's own answer, like
# `_WEDGED_POD_DETAILS` above, so a member cannot join it without its prose (KeyError otherwise) and
# neither surface can pick a different half than the other. The two halves need their own sentence
# because "never becomes ready" is false of a pod that served, the same way the corpse's "will not
# come back on its own" is false of a pod that is restarting.
_CRASH_LOOP_TITLE = "The environment's container keeps crashing"
_CRASH_LOOP_DETAILS = {
    CrashLoop.never_ready: (
        "The environment's pod started, but one of its containers keeps crashing and being "
        "restarted, so the environment never becomes ready. Check the environment's logs for the "
        "cause, then start the environment again."
    ),
    CrashLoop.was_ready: (
        "The environment was up, but one of its containers has started crashing and being "
        "restarted, so the environment is no longer ready. Check the environment's logs for the "
        "cause, then start the environment again."
    ),
}
# The broken-manifest warning (slice 110): a running env whose on-disk ``.kubecoder/config.yaml`` is
# present but invalid is projected degraded — no services, no ports, ``ref=None`` — because
# ``_load_manifest`` returns a None manifest for it (exactly as for an absent one). This entry is
# the only thing that names the degradation. ``warning``, not ``error``: the pod IS running, D165
# "can't start" demarcation does not apply. Producers own their prose (D165); the file name is the
# operator's route to the fix.
_BROKEN_MANIFEST_TITLE = "The environment's manifest is invalid"
_BROKEN_MANIFEST_DETAIL = (
    "The environment is running with no services or ports because its .kubecoder/config.yaml is "
    "invalid. Fix the file to restore them."
)
# The image-builder gap warning (slice 159, R2): the manifest half of the two-key switch is set
# (`imageBuilder: true`) and the DEPLOYMENT half is absent (`ControllerConfig.kaniko is None`), so
# `podcomposer._image_builder` resolves to None and all five builder sites skip — the environment
# composes with no builder. `warning`, not `error`: the env starts, runs and serves with only its
# builder missing, which is D165's warning side.
#
# The prose names the DEPLOYMENT as the half that cannot provide one and does NOT send the dev to
# `.kubecoder/config.yaml` — that file is already right. It asserts nothing about a pod, which is
# what lets the entry ride an env in any status.
_IMAGE_BUILDER_UNAVAILABLE_TITLE = "This deployment has no image builder"
_IMAGE_BUILDER_UNAVAILABLE_DETAIL = (
    "The environment asks for an image builder (imageBuilder: true), but this KubeCoder deployment "
    "carries no image-builder configuration, so the environment gets none and kaniko cannot build "
    "in it. The environment's own configuration is right — the image builder is the deployment's "
    "to provide."
)
# The fleetAdmin gap warning (slice 213), on the image-builder pair's exact footing: the manifest
# half of the two-key switch is set (`capabilities.fleetAdmin: true`) and the DEPLOYMENT half is
# absent (no adapter endpoint or bearer reference was passed to this controller), so
# `podcomposer._fleet_admin` resolves to None, the dev container carries neither variable and the
# worker registers nothing. `warning`, not `error`: the environment starts, runs and serves with
# only its fleet reach missing — D165's warning side, and never the refusal a missing `github-rw`
# gives (D208), because a missing adapter is not the operator's file being wrong.
#
# The prose names the DEPLOYMENT as the half that cannot provide and does NOT send the dev to
# `.kubecoder/config.yaml` — that file is already right. It asserts nothing about a pod, which is
# what lets the entry ride an env in any status.
_FLEET_ADMIN_UNAVAILABLE_TITLE = "This deployment cannot provide fleet reach"
_FLEET_ADMIN_UNAVAILABLE_DETAIL = (
    "The environment asks for fleet reach (fleetAdmin: true), but this KubeCoder deployment was "
    "given no MCP adapter endpoint or bearer, so the environment gets none and Claude in it can "
    "act only on this environment. The environment's own configuration is right — the adapter is "
    "the deployment's to provide."
)
# The recovery-mode error (slice 151, D205): an env whose own `.kubecoder/config.yaml` the
# controller REFUSED runs the constant floor rather than not at all, and this entry is the only
# thing that says WHY. `error`, unlike the warning above, and the two are mutually exclusive by
# construction (`_load_manifest` answers `manifest_invalid=False` for a recovery env): this pod is
# not running what the operator declared, and only they can fix that — D165's demarcation is
# untouched, because the env that keeps the warning is running the manifest it was composed from.
# LIVE, not stored: a stored error would make `has_error` true and the env would derive `error`
# instead of `running` (status.derive_status).
#
# ONE producer for every situation that reaches recovery — a broken file, a refused declaration, a
# composition refusal, an unusable catalog — because the mode is the one source and the refusal
# itself is what varies. It is NOT gated on `running`: the mode is durable, so a stopped recovery
# env is still in recovery and still owes the operator the reason; the prose is written to stay true
# with no pod under it.
_RECOVERY_MODE_TITLE = "The environment is in recovery mode"


def _recovery_mode_detail(refusal: str) -> str:
    """The recovery-mode error's prose, carrying the controller's REFUSAL verbatim.

    The refusal — the YAML parse error, pydantic's per-field messages, a composition refusal or the
    catalog fault — is what names the offending key, so it belongs on the entry the operator reads
    (VS Code and the bot render the channel) rather than in the controller's log alone. Only a pod
    recreate applies the fixed file: the running pod is the floor.

    The remedy names the file AND the catalog because this prose cannot tell which is at fault:
    ``podcomposer.validate_catalog_names`` joins several checks into one refusal (D208), and one of
    them — a key a selected service's own catalog entry declares — is the catalog's miss, not the
    operator's file.

    The fixed text is held to 307 escaped characters, leaving 93 of the bot's 400-char per-entry
    clamp (``render._ISSUE_DETAIL_BUDGET``) for the refusal, so a short one renders whole instead
    of spending the budget on itself — pinned with every other producer's headroom in the bot's
    ``test_issue_detail_budgets_crossapp``."""
    return (
        "KubeCoder refused this environment's configuration, so it is in recovery mode — a minimal "
        "pod with the repository checkout and none of its services, ports or tools: "
        f"{refusal}. Fix that in .kubecoder/config.yaml or in the catalog, then restart the "
        "environment (or stop and start it again) to leave recovery mode."
    )


# The stale-worker warning (slice 110): a running env whose live pod was composed by a DIFFERENT
# KubeCoder deployment than this controller (D156) — its `deployment_id` stamp differs from
# `Settings.deployment_id`. The upgrade roll recreates every running env's pod under the current
# deployment, but an env whose bring-up was in flight when the roll ran is skipped and left on the
# previous deployment's worker (`upgrade_roll._skip_in_flight`, log-only). This producer derives the
# skew LIVE off the pod stamp, so it catches ANY stale pod, not only the give-up case. `warning`,
# not `error`: the pod is running and serving, so the D165 "can't start" demarcation does not apply.
# A bare Start cannot swap a live pod — `environment_service.start` no-ops a `running` env — so the
# remedy is Stop then Start, the same recreate the roll performs.
_STALE_WORKER_TITLE = "The environment runs an outdated worker"
_STALE_WORKER_DETAIL = (
    "The environment is still running a worker from a previous KubeCoder deployment. Stop it and "
    "then start it again to move it onto the current one."
)

# The no-address warning: the env is up, its Service holds no IPv4 address and there is no DNS name
# to reach it at instead, so its card has no link and no share. `warning`, not `error`: the env
# starts and runs. It names the cause there is on a load balancer that works, a full address range.
_NO_ADDRESS_TITLE = "The environment has no IP address"
_NO_ADDRESS_DETAIL = (
    "The load balancer gave this environment no IPv4 address, so nothing outside the cluster can "
    "reach its ports, SSH or file share. Check that the load balancer is running and that its "
    "address range has a free address: each environment holds one until it is deleted, also while "
    "it is stopped."
)

# The tool-restart warning (slice 218, #894): a tool sidecar that has restarted came back from its
# image, so whatever the advisory setup sequence apt-installed into it is gone — and nothing puts it
# back, because setup runs once per pod (`RunAdvisorySetup` launches at worker start) and this
# producer is report-only. `warning`, never `error`: the pod is up and every other container is
# untouched, so D165's "can't start" demarcation does not apply. Keyed on the RESTART COUNT rather
# than on a termination reason — the count catches every cause, and it is clear of the crash-loop
# verdict, which fires only while the pod is not Ready, after `CRASH_LOOP_RESTART_THRESHOLD`
# restarts with no Ready in between, and so never fires for a single OOMKill on a healthy pod. The
# termination only says WHY, where the pod reports one. No status gate: the signal is the live
# pod's own counter, so the entry rides exactly as long as the pod carrying it and clears when the
# env is recreated.
_TOOL_RESTARTED_TITLE = "A tool container in this environment restarted"
# The `terminated.reason` Kubernetes writes for a container the kernel killed at its memory limit.
_OOM_KILLED_REASON = "OOMKilled"


@dataclass(frozen=True)
class _RestartedTool:
    """One tool sidecar whose restart counter has moved, with what the pod says about it."""

    name: str
    is_selector: bool  # a `use:` entry, else an inline tool's own entry
    termination: ContainerTermination | None  # None where the pod reports none
    memory_limit: str | None

    @property
    def out_of_memory(self) -> bool:
        return self.termination is not None and self.termination.reason == _OOM_KILLED_REASON


def _tool_restart_cause(tool: _RestartedTool) -> str:
    """Why ``tool`` stopped, in the pod's own terms: its reason token and exit code verbatim, an
    out-of-memory kill spelled out with the limit it hit, and no cause at all where the pod reports
    neither."""
    if tool.out_of_memory:
        limit = f", limit {tool.memory_limit}" if tool.memory_limit is not None else ""
        return f"ran out of memory{limit}"
    termination = tool.termination
    parts = []
    if termination is not None and termination.reason is not None:
        parts.append(termination.reason)
    if termination is not None and termination.exit_code is not None:
        parts.append(f"exit code {termination.exit_code}")
    return ", ".join(parts) or "the pod reports no cause"


def _tool_restart_remedy(tools: list[_RestartedTool]) -> str:
    """The warning's closing instruction. A restart alone brings an out-of-memory kill back at the
    same limit, so there it names the key that raises the limit and where that key goes — a
    ``use:`` entry and an inline tool's own entry both carry ``resources``, and both sit under
    ``tools:``."""
    out_of_memory = [tool for tool in tools if tool.out_of_memory]
    if not out_of_memory:
        return "Restart the environment to run setup again."
    all_selectors = all(tool.is_selector for tool in out_of_memory)
    entry = "its use: entry" if all_selectors else "its entry under tools:"
    opening = "Raise" if len(tools) == 1 else "For each tool that ran out of memory, raise"
    return (
        f"{opening} resources.limits.memory on {entry} in .kubecoder/config.yaml, then restart "
        "the environment, which also runs setup again."
    )


def _tool_restarted_detail(tools: list[_RestartedTool]) -> str:
    """The tool-restart warning's prose: each restarted tool container with why it stopped, what
    the restart cost, and what to do.

    Names and causes, never counts: ``events._detail_for`` compares this assembled prose to decide
    whether to re-render the operator's card, so an entry carrying the count (or an age, or the
    termination's timestamp) would push a frame to every subscriber on every restart. The prose
    moves only when a different tool restarts or a tool's cause changes."""
    restarted = ", ".join(f"{tool.name} ({_tool_restart_cause(tool)})" for tool in tools)
    return (
        f"Restarted since the pod started: {restarted}. A restarted tool container comes back "
        f"from its image, without what setup installed into it. {_tool_restart_remedy(tools)}"
    )


# The setup-failure warning (slice 155, #439): the advisory setup sequence reaches the wire on
# `Environment.setup`, which the VS Code extension never reads — its warning surface renders
# `env.issues` and nothing else. So the failure also becomes an entry on the one error/warning
# channel (D165), and every consumer of that channel learns of it. `warning`, never `error`: the
# sequence continues through failures and gates no readiness (worker/internal/setup/advisory.go), so
# D165's "can't start" demarcation does not apply. Carries no status claim — the producer is gated
# on the worker-status entry, not on `running`, and a `stopping` env can still hold one.
_SETUP_FAILED_TITLE = "The environment's setup failed"


def _setup_failed_detail(commands: list[str]) -> str:
    """The setup-failure warning's prose, naming the commands that failed.

    The entry is the whole route to the fact on a consumer that shows nothing else (the VS Code
    extension), so it names WHICH steps failed rather than only that setup did. The commands are the
    failed steps' own command lines — the operator's ``.kubecoder/config.yaml`` text for the apt
    and ``setup:`` steps, ``cd /work/<checkout> && kc project setup`` for a checkout the worker set
    up at pod start — and they go on verbatim like the recovery refusal above; consumers clamp their
    own rendering. The output stays where it already is (the card's setup section, the pod logs).
    """
    return (
        f"These setup commands failed: {'; '.join(commands)}. Whatever they install or configure "
        "is missing from the environment. Fix the file the failing command lives in — "
        ".kubecoder/config.yaml, or that checkout's .kubecoder/project.yaml — then restart the "
        "environment to run setup again."
    )


def _dead_weight_detail(names: str) -> str:
    """The dead-weight warning's prose, naming the leftover copies.

    The entry carries no action and no payload — ``cleanup_pending`` carries the actionability — so
    the prose is the operator's only route to it: it names the copies, and says they go away by an
    operation rather than by hand (nothing removes them automatically — ``repo_cleanup_service`` is
    the only path, CT-13). It names NO control on purpose: this one producer feeds two bot surfaces
    through the same generic renderer, and only the proactive notification carries a Clean up
    button — the env card never has — so an imperative naming one would lie on the card."""
    return f"Left over and no longer used: {names}. Cleaning up this environment removes them."


# The four SSH-transport warnings (slice 170, ssh-transport.md §4.5, which enumerates the first
# three). All `warning`: the transport is a second way in, it gates no readiness and no lifecycle,
# and an env whose sshd is down still runs its workload — D165's "can't start" demarcation does
# not apply to any of them. None of the four claims a status, for the reason the setup warning
# above carries none: they ride the worker-status entry, which a `stopping` env can still hold.
#
# The states are partitioned so that no entry follows the supervisor's restart cycle. A crashing
# sshd alternates `failed` (for the whole backoff, 1s doubling to 30s) and `starting`, so an entry
# keyed on `failed` alone would appear and clear on every pass of that loop; both states are one
# "not accepting connections" condition here and the entry holds steady across it.
_SSHD_DOWN_TITLE = "The environment's SSH transport is down"
_SSHD_DOWN_DETAIL = (
    "The sshd inside this environment is not accepting connections, so ssh, sftp and Remote-SSH "
    "cannot reach it. Everything else about the environment is unaffected. Check the environment's "
    "logs, then restart the environment."
)
_SSHD_NO_IDENTITY_TITLE = "The environment has no SSH host identity"
_SSHD_NO_IDENTITY_DETAIL = (
    "KubeCoder has not delivered this environment's SSH host key, so the sshd inside it is not "
    "accepting connections yet. It keeps trying; check the controller's logs if the environment "
    "stays this way."
)
_SSHD_NO_CERT_TITLE = "The environment's SSH host key is not certified"
_SSHD_NO_CERT_DETAIL = (
    "The environment's sshd is running on a bare host key: no signed certificate for it has "
    "arrived, so clients get an unknown-host prompt instead of trusting the key through the host "
    "CA. Connections still work. KubeCoder keeps trying, and a certificate that arrives later is "
    "applied without dropping sessions. The controller's logs name the signing failure."
)
_SSHD_STALE_CERT_TITLE = "The environment's SSH host certificate is about to expire"
_SSHD_STALE_CERT_DETAIL = (
    "The environment's sshd is running on a host certificate that expires within a day, so "
    "renewal against the certificate authority has been failing. Clients that trust the host CA "
    "reject an expired certificate, so ssh, sftp and Remote-SSH stop reaching this environment "
    "once it lapses. KubeCoder keeps trying; check the controller's logs."
)
# How little validity a certificate may have left before it is reported as stale — negative
# remaining included, so one already past its expiry is covered. Renewal fires at 48h remaining
# (`ssh_identity.RENEW_BEFORE`) and re-runs every `ssh_identity.TICK`, so a healthy env never
# reaches this threshold.
_SSHD_CERT_STALE_WITHIN = timedelta(hours=24)
# How long a pod may have been up before its transport being down is reported. Both pod-start states
# (`awaiting-identity` until the controller's first push, `starting` until sshd's listening banner)
# are passed through by every healthy env, so a grace is what keeps the bring-up window quiet; the
# anchor is the POD's start, which is also why a fault appearing hours later is reported at once.
_SSHD_GRACE = timedelta(minutes=2)


def _sshd_issue(
    sshd: SshdConfig, worker_status: WorkerStatus | None, pod: LivePod | None
) -> EnvIssue | None:
    """The env's SSH-transport warning, or None when the transport has nothing to report.

    At most one: the conditions are keyed on disjoint worker states, and the `running` state's two
    certificate entries — no certificate at all, and one within
    :data:`_SSHD_CERT_STALE_WITHIN` of expiry — are mutually exclusive branches of it.
    Gated on the worker-status **entry** like every other worker-derived projection — a stopped or
    unreachable env has none and reports nothing — and on the deployment switch, so a deployment
    without the transport can carry no sshd entry at all. A worker reporting `disabled` under an
    enabled deployment is an env pod composed before the switch was turned on; it is quiet here on
    purpose (the next roll composes it), and nothing about it is degraded.
    """
    if not sshd.enabled or worker_status is None:
        return None
    state = worker_status.sshd.state
    if state is SshdState.running:
        # A bare host key is a running transport, not a failure — so these fire only where a
        # certificate was actually asked for, i.e. where `stepCa` is configured.
        if sshd.step_ca is None:
            return None
        not_after = worker_status.sshd.certificate_not_after
        if not_after is None:
            return EnvIssue(
                severity=IssueSeverity.warning,
                title=_SSHD_NO_CERT_TITLE,
                detail=_SSHD_NO_CERT_DETAIL,
            )
        if not_after - datetime.now(UTC) >= _SSHD_CERT_STALE_WITHIN:
            return None
        # A certificate the worker still holds but that has run down, its expiry included. Its own
        # entry rather than the uncertified one, whose "Connections still work" is exactly what
        # stops being true here.
        return EnvIssue(
            severity=IssueSeverity.warning,
            title=_SSHD_STALE_CERT_TITLE,
            detail=_SSHD_STALE_CERT_DETAIL,
        )
    if state is SshdState.disabled:
        return None
    # `started_at` is set by the kubelet on every pod the worker reports status from, so the None
    # branch is a type-narrowing guard; it stays quiet either way rather than reporting a fault
    # whose age nothing can bound.
    if pod is None or pod.started_at is None:
        return None
    if datetime.now(UTC) - pod.started_at < _SSHD_GRACE:
        return None
    if state is SshdState.awaiting_identity:
        return EnvIssue(
            severity=IssueSeverity.warning,
            title=_SSHD_NO_IDENTITY_TITLE,
            detail=_SSHD_NO_IDENTITY_DETAIL,
        )
    return EnvIssue(
        severity=IssueSeverity.warning,
        title=_SSHD_DOWN_TITLE,
        detail=_SSHD_DOWN_DETAIL,
    )


# The web editor's warning. A `warning` on sshd's footing: the editor gates no readiness and no
# lifecycle, and an env whose editor is down still runs everything else. Its states are partitioned
# as sshd's are, so the entry does not follow the supervisor's restart cycle: `failed` alternates
# with `starting` for as long as the editor keeps exiting, and both are one "not answering"
# condition here. It names no product that frames the editor.
_EDITOR_DOWN_TITLE = "The environment's web editor is down"
_EDITOR_DOWN_DETAIL = (
    "VS Code's server for the browser is not answering in this environment. Everything else about "
    "the environment is unaffected. Check the environment's logs, then restart the environment."
)
# How long a pod may have been up before its editor not answering is reported — sshd's grace, on
# the same anchor: every healthy env passes through `starting`, and a fault appearing hours after
# the pod's start is reported at once.
_EDITOR_GRACE = timedelta(minutes=2)


def _editor_issue(worker_status: WorkerStatus | None, pod: LivePod | None) -> EnvIssue | None:
    """The env's web-editor warning, or None while the editor answers or is still in its grace.

    Gated on the worker-status entry like the SSH-transport warning: a stopped or unreachable env,
    and one whose worker predates the editor, holds none and reports nothing. Derived on every read
    from the worker's report, so the entry goes on the first read after the editor answers.
    """
    if worker_status is None or worker_status.editor.state is EditorState.running:
        return None
    # `started_at` is set on every pod the worker reports status from; the None branch narrows the
    # type and stays quiet rather than report a fault whose age nothing bounds.
    if pod is None or pod.started_at is None:
        return None
    if datetime.now(UTC) - pod.started_at < _EDITOR_GRACE:
        return None
    return EnvIssue(
        severity=IssueSeverity.warning,
        title=_EDITOR_DOWN_TITLE,
        detail=_EDITOR_DOWN_DETAIL,
    )


# The three HTTPS warnings, of an env with a port that asks for HTTPS and no HTTPS proxy in front of
# it. All `warning`, on sshd's footing, and none claims a status. Without a certificate such a port
# gives out nothing of the program, in plain neither, so the first two name the way back to plain.
_HTTPS_PUBLIC_ADDRESS_TITLE = "The environment's address can't have HTTPS"
_HTTPS_PUBLIC_ADDRESS_DETAIL = (
    "The environment's ports that ask for HTTPS don't open: KubeCoder makes certificates for "
    "private addresses alone. Give the load balancer a range in 10.0.0.0/8, 172.16.0.0/12 or "
    "192.168.0.0/16, or set a DNS suffix for KubeCoder. To open such a port in plain HTTP instead, "
    "take sslOffload off it in .kubecoder/config.yaml and restart the environment."
)
_HTTPS_NO_CERT_TITLE = "The environment has no HTTPS certificate"
_HTTPS_NO_CERT_DETAIL = (
    "The environment's ports that ask for HTTPS don't open until it has one. KubeCoder keeps "
    "trying, and its own log says what is wrong. To open such a port in plain HTTP instead, take "
    "sslOffload off it in .kubecoder/config.yaml and restart the environment."
)
_HTTPS_STALE_CERT_TITLE = "The environment's HTTPS certificate is about to end"
_HTTPS_STALE_CERT_DETAIL = (
    "It ends within a day, so KubeCoder has been failing to replace it. After that the "
    "environment's ports that ask for HTTPS don't open. KubeCoder keeps trying, and its own log "
    "says what is wrong."
)
# Another one is due two days before the end (`https_certificates.RENEW_BEFORE`) and tried for every
# minute, so a healthy env never gets here.
_HTTPS_CERT_STALE_WITHIN = timedelta(hours=24)
# sshd's grace, on the same anchor: every healthy env waits for its certificate at first.
_HTTPS_GRACE = timedelta(minutes=2)


def _https_issue(
    exposure: ExposureConfig,
    host: str | None,
    worker_status: WorkerStatus | None,
    pod: LivePod | None,
) -> EnvIssue | None:
    """The env's HTTPS warning, or None while its HTTPS is right, or there is none to have.

    At most one. Gated on the worker-status entry like the SSH-transport warning, and on the
    deployment having no HTTPS proxy. An env without a ``host`` has the no-address warning already.
    A certificate for another host than that, and one that has ended, count as none."""
    if exposure.has_https_proxy or host is None or worker_status is None:
        return None
    https = worker_status.https
    if https.state is HttpsState.disabled:
        return None
    if not may_sign_for(host):
        return EnvIssue(
            severity=IssueSeverity.warning,
            title=_HTTPS_PUBLIC_ADDRESS_TITLE,
            detail=_HTTPS_PUBLIC_ADDRESS_DETAIL,
        )
    now = datetime.now(UTC)
    held = https.certificate
    if held is not None and held.host == host and held.not_after > now:
        if held.not_after - now >= _HTTPS_CERT_STALE_WITHIN:
            return None
        return EnvIssue(
            severity=IssueSeverity.warning,
            title=_HTTPS_STALE_CERT_TITLE,
            detail=_HTTPS_STALE_CERT_DETAIL,
        )
    if pod is None or pod.started_at is None or now - pod.started_at < _HTTPS_GRACE:
        return None
    return EnvIssue(
        severity=IssueSeverity.warning,
        title=_HTTPS_NO_CERT_TITLE,
        detail=_HTTPS_NO_CERT_DETAIL,
    )


def _editor_capability(
    env_id: str, worker_status: WorkerStatus | None, pod: LivePod | None
) -> EditorCapability:
    """The env's web editor on the read: the worker's report of it and where it is published.

    The worker-derived half needs both the worker-status entry and the pod's address the gate
    listens on, so an env missing either reads ``none`` — the address can never be half there.
    The base path is the env id's alone and rides every read. The gate's port is the worker's own
    report, so the controller holds no copy of it.
    """
    base_path = naming.editor_base_path(env_id)
    if worker_status is None or pod is None or pod.pod_ip is None:
        return EditorCapability(
            state=EditorCapabilityState.none, address=None, base_path=base_path, opens=None
        )
    editor = worker_status.editor
    return EditorCapability(
        state=EditorCapabilityState(editor.state.value),
        address=f"{pod.pod_ip}:{editor.port}" if editor.port is not None else None,
        base_path=base_path,
        opens=editor.opens,
    )


# The one login the in-pod sshd accepts (``sshdUser``, worker/internal/capability/sshd.go). Named in
# the deep link's authority, so the link needs no client-side ``Host`` stanza.
_SSHD_USER = "ubuntu"


def _assemble_issues(
    meta: EnvMetadata,
    pod: LivePod | None,
    status: EnvStatus,
    manifest_invalid: bool,
    image_builder_unavailable: bool,
    fleet_admin_unavailable: bool,
    dead_weight_copies: list[DeadWeightCopy],
    deployment_id: str,
    setup: SetupStatus | None,
    no_address: bool,
    sshd_issue: EnvIssue | None,
    editor_issue: EnvIssue | None,
    https_issue: EnvIssue | None,
    restarted_tools: list[_RestartedTool],
) -> list[EnvIssue]:
    """The env's whole error/warning channel (D165, slice 103), assembled **per read**.

    Two families feed one list, each classified by the one demarcation ``IssueSeverity`` encodes —
    ``error`` = the env can't start, everything else = ``warning``:

    1. **The stored list** (``meta.issues``) — what the env's last attempt has to say about itself,
       projected **as recorded**: its severities and its ``time`` values pass through untouched. See
       [storage-and-metadata](../../docs/state/storage-and-metadata.md) for its clear rules.
    2. **Live dead-weight detection** → one ``warning``, ``time=None``.

    Family 2 is **re-derived on every read and deliberately not tied to startup**: a copy the
    operator has just cleaned up must stop being reported now, not at the next bring-up.

    A **broken-manifest warning** joins the live producers on a **running** env whose on-disk
    manifest is present but invalid (``manifest_invalid`` — slice 110): the env projects degraded
    (no services, no ports, ``ref=None``, exactly as an absent manifest does), and this ``warning``
    names it. Gated on ``running`` so its "it is running…" prose stays true — a stopped env keeps
    its ``work/`` manifest across a stop (D099) and may carry the signal, but must not carry the
    entry. It is re-derived every read like family 2 (the manifest is re-read every projection,
    D045), so fixing the file clears it on the next read.

    An **image-builder-gap warning** joins them for an env whose manifest sets ``imageBuilder:
    true`` on a deployment carrying no ``kaniko`` block (slice 159): both halves of that switch must
    hold for a builder to compose, and the deployment half is the one missing, so the entry names
    the deployment rather than the file. It takes **no** status gate — the fault is a property of
    the manifest and the deployment, not of a pod, and its prose claims nothing about one — and it
    is re-derived every read, so a deployment that regains the block clears it with no stored state
    to reconcile. It cannot coincide with the broken-manifest warning: an invalid manifest projects
    as no manifest at all, and this condition needs one to read the key off.

    A **recovery-mode error** joins them on an env whose declared mode is ``recovery`` (D205): its
    pod is the constant floor, because the controller refused the env's own configuration, and
    ``meta.recovery_refusal`` says what it refused. An ``error`` on a running env by the operator's
    ruling: the pod is up, but nothing they declared is in effect and only they can restore it. It
    replaces the broken-manifest warning for that population rather than joining it —
    ``_load_manifest`` reports such an env as not-invalid, because the file it reads describes a
    composition that was never applied — and it is deliberately live: stored, it would make
    ``has_error`` true and derive ``error`` for an environment that is running. Unlike the warnings
    below it takes **no** ``running`` gate: the mode is durable state, so a stopped recovery env is
    still in recovery and its entry (whose prose claims no pod) says so.

    A **stale-worker warning** joins them on a **running** env whose live pod carries a
    ``deployment_id`` other than this controller's ``deployment_id`` (D156, slice 110) — including a
    ``None`` (pre-stamp) pod, which is not this controller's id either and is stale for the same
    reason ``upgrade_roll`` treats a missing stamp as stale. It is the projection's own, more robust
    read of the skew the upgrade roll surfaces only at its log-only give-up site: derived live off
    the stamp, it catches any stale pod and self-clears the moment the pod is recreated under the
    current id (Stop → Start, or the next roll). Gated on ``running`` so the pod is present and
    Ready and its "still running…" prose is true.

    A **no-address warning** joins them on a **running** env that has a Service and is reached at
    nothing (``no_address``): no DNS name, and no IPv4 address from the load balancer. Gated on
    ``running`` because an env still starting may yet be given one. Derived off the live Service, so
    it clears the moment the address is there.

    A **tool-restart warning** joins them for an env whose live pod has a tool sidecar with a
    restart count above zero (``restarted_tools``, slice 218): that container came back from its
    image and the setup product inside it went with the old one. It names why each one stopped,
    where the pod reports it. Report only — nothing re-runs setup — and no status gate, because the
    counter it reads is the pod's own.

    A **setup-failure warning** joins them for an env whose ``setup`` blob — the same value the
    projection puts on ``Environment.setup``, and its whole input here — holds a failed step (slice
    155). It carries the SAME lifetime as that blob: no worker-status entry, no ``setup``, no entry.
    Keyed on the failed steps rather than on ``overall`` so the prose can always name them; the two
    agree by the worker's own reduction (``computeOverall``: ``failed`` iff some step is). It takes
    no ``running`` gate — a stopping env still holding a cache entry projects the blob, so it
    projects the entry too — and no status is derived from it.

    An **SSH-transport warning** joins them for an env whose worker reports a degraded sshd
    (:func:`_sshd_issue` derives which of the three, or None). It rides the worker-status entry's
    lifetime like the setup warning above it, and it takes no ``running`` gate for the same reason.

    A **web-editor warning** joins them for an env whose worker reports an editor that has not
    answered past its grace (:func:`_editor_issue`), on the SSH-transport warning's lifetime.

    An **HTTPS warning** joins them on that lifetime too, for an env with a port that asks for HTTPS
    whose certificate is missing or about to end (:func:`_https_issue`).

    The **error producer** rides in family 2's shape: when the env derives ``error`` and nothing
    recorded it, it files the explaining entry, branching on which live shape fired (a Failed-phase
    corpse, a wedged-Pending pod — slice 110 — or a crash-looping one, either half: slice 142's pod
    that never served and slice 184's that did). It and the
    recovery-mode error above are the only live producers that file an ``error``; a recovery env
    whose floor pod is itself failing carries both, and both are true of it.

    **Ordering (CT-34): every error precedes every warning**, so the operator reads the fatal thing
    first. Within a severity the order is source order — stored entries in append order, then the
    live ones in the fixed order they are derived above — so identical state re-reads identically
    and the card never reshuffles under the operator.
    """
    live: list[EnvIssue] = []

    # THE ERROR PRODUCER, and the invariant it exists for (CT-11): `status == error` must imply at
    # least one `error`-severity entry, so an env can never read `error` and explain nothing.
    # `derive_status` has exactly four paths to `error` — a recorded error (family 1 already
    # carries its entry) and three LIVE pod shapes that record NOTHING: a Failed-phase corpse, a
    # wedged-Pending pod (slice 110) and a crash-looping one (slice 142). `not meta.has_error` is
    # precisely "a live path is the one that fired": the recorded-error branch short-circuits ahead
    # of every pod check (status.py), so a stored error can never double up with a live-filed entry.
    #
    # All three entries are LIVE re-derived, like the two warnings and unlike the stored list: no
    # `time` (a timestamp of "now" on a value recomputed every read is noise, CT-20), no storage,
    # and they clear the moment the condition stops being derived — the pod replaced (corpse),
    # unblocked/replaced (wedge), or Ready (crash loop). Not by an attempt, and not by /reset.
    if status is EnvStatus.error and not meta.has_error:
        # WHICH live path fired is re-derived from the live pod through the SAME shared predicates
        # that drove `derive_status` (never from `status`, which only says `error`) — one
        # detection, both surfaces (slice 110, Q5), so the status and its explanation cannot
        # disagree.
        wedge = wedged_reason(pod) if pod is not None else None
        loop = crash_loop_kind(pod, meta.restarts_at_last_ready) if pod is not None else None
        if wedge is not None:
            # The wedge: curated prose naming the blocking reason + the Start remedy, never the
            # raw token. `status_reason` stays None for it by construction —
            # `_curated_status_reason` is gated on the PENDING statuses and this env derives
            # `error` — mirroring the failed-phase precedent (issue-only, qa_log Q6).
            live.append(
                EnvIssue(
                    severity=IssueSeverity.error,
                    title=_WEDGED_POD_TITLE,
                    detail=_WEDGED_POD_DETAILS[wedge],
                )
            )
        elif loop is not None:
            # The crash loop: a pod that is up and restarting a container over and over, so the
            # Failed-phase prose below ("the pod terminated and will not come back on its own")
            # would be false of it. Which half fired picks the detail, off the same answer that
            # derived the status. Its rider stays silent for the wedge's reason — this env derives
            # `error`, and `_curated_status_reason` is gated on the PENDING statuses.
            live.append(
                EnvIssue(
                    severity=IssueSeverity.error,
                    title=_CRASH_LOOP_TITLE,
                    detail=_CRASH_LOOP_DETAILS[loop],
                )
            )
        else:
            # The Failed-phase corpse — the only other live path. Name the terminal cause where it
            # carries one (`pod.death_reason`, slice 110), keeping the generic detail where it does
            # not: a corpse whose terminal token the controller could not read still gets the
            # generic entry rather than prose naming a cause nobody has.
            named_cause = pod is not None and pod.death_reason is not None
            live.append(
                EnvIssue(
                    severity=IssueSeverity.error,
                    title=_FAILED_POD_TITLE,
                    detail=_FAILED_POD_DETAIL_NAMED if named_cause else _FAILED_POD_DETAIL,
                )
            )

    # THE RECOVERY-MODE ERROR (slice 151), argued in the docstring above. Derived from the DECLARED
    # mode and from nothing else — never from the presence of a refusal string, never from the
    # env's status — so the entry rides for exactly as long as the env is in recovery, a stopped one
    # included. It can sit beside the error producer above (a floor pod can fail like any other),
    # and both are true when it does. The refusal comes off the record unguarded: a `recovery`
    # record without one does not validate (`EnvMetadata._mode_carries_its_refusal`).
    if meta.mode is EnvMode.recovery:
        live.append(
            EnvIssue(
                severity=IssueSeverity.error,
                title=_RECOVERY_MODE_TITLE,
                detail=_recovery_mode_detail(meta.recovery_refusal),
            )
        )

    # The broken-manifest warning, first among the live warnings. Gated on `running`:
    # `_load_manifest` is pod-state-agnostic (it reads `work/`, which survives a stop, D099), so a
    # STOPPED env whose on-disk manifest is invalid also carries `manifest_invalid` — but "it is
    # running with no services or ports" would be false there, so suppressing it is the projection's
    # job, not `_load_manifest`'s. An ABSENT manifest is `manifest_invalid=False` (the D060 default,
    # stays quiet); only a present-but-invalid one surfaces.
    if manifest_invalid and status is EnvStatus.running:
        live.append(
            EnvIssue(
                severity=IssueSeverity.warning,
                title=_BROKEN_MANIFEST_TITLE,
                detail=_BROKEN_MANIFEST_DETAIL,
            )
        )

    # The image-builder gap, next among the live warnings and beside the broken manifest because
    # both name a configuration fault the composition already acted on. NO status gate: the two
    # halves it reads are the on-disk manifest and this deployment's config, neither of which a
    # stopped env loses, and a dev who stops the env still owes nothing to make the entry true.
    if image_builder_unavailable:
        live.append(
            EnvIssue(
                severity=IssueSeverity.warning,
                title=_IMAGE_BUILDER_UNAVAILABLE_TITLE,
                detail=_IMAGE_BUILDER_UNAVAILABLE_DETAIL,
            )
        )

    # The fleetAdmin gap, beside the image-builder one and gated the same way — no status gate, for
    # the same reason: the two halves it reads are the on-disk manifest and what this deployment was
    # handed, neither of which a stopped env loses.
    if fleet_admin_unavailable:
        live.append(
            EnvIssue(
                severity=IssueSeverity.warning,
                title=_FLEET_ADMIN_UNAVAILABLE_TITLE,
                detail=_FLEET_ADMIN_UNAVAILABLE_DETAIL,
            )
        )

    # The stale-worker warning, gated on `running` (a running env's pod is present and Ready, so
    # `pod is not None` here is a type-narrowing guard, never a live case). A `None` stamp — a pod
    # composed before the deployment-id stamp existed — differs too and is stale by the same rule:
    # it is not this controller's id. Re-derived every read, so it clears the instant the pod is
    # recreated under the current id.
    if status is EnvStatus.running and pod is not None and pod.deployment_id != deployment_id:
        live.append(
            EnvIssue(
                severity=IssueSeverity.warning,
                title=_STALE_WORKER_TITLE,
                detail=_STALE_WORKER_DETAIL,
            )
        )

    if status is EnvStatus.running and no_address:
        live.append(
            EnvIssue(
                severity=IssueSeverity.warning,
                title=_NO_ADDRESS_TITLE,
                detail=_NO_ADDRESS_DETAIL,
            )
        )

    # The tool-restart warning, last of the pod-derived warnings. `restarted_tools` is already the
    # intersection of the manifest's tool names with the pod's own restart counters, so this site
    # only places it in the fixed order.
    if restarted_tools:
        live.append(
            EnvIssue(
                severity=IssueSeverity.warning,
                title=_TOOL_RESTARTED_TITLE,
                detail=_tool_restarted_detail(restarted_tools),
            )
        )

    # The setup-failure warning, after the pod-derived warnings and before dead weight. Read off
    # the STEPS, so an entry can never claim a failure it cannot name; that set is also the only
    # per-read-varying thing in the prose, and it moves only when a step's outcome does — the
    # `events._detail_for` gate compares this assembled prose, so a value that changed every read
    # would re-render the card every read.
    if setup is not None:
        failed_commands = [
            step.command for step in setup.steps if step.status is SetupStepStatus.failed
        ]
        if failed_commands:
            live.append(
                EnvIssue(
                    severity=IssueSeverity.warning,
                    title=_SETUP_FAILED_TITLE,
                    detail=_setup_failed_detail(failed_commands),
                )
            )

    # The SSH-transport warning, after the setup failure and before dead weight. Derived whole by
    # `_sshd_issue` (its conditions read the deployment switch and the worker's sshd block, neither
    # of which any other producer here touches), so this site only places it in the fixed order.
    if sshd_issue is not None:
        live.append(sshd_issue)

    # The web-editor warning, after the SSH transport's and before dead weight; derived whole by
    # `_editor_issue`, so this site only places it.
    if editor_issue is not None:
        live.append(editor_issue)

    if https_issue is not None:
        live.append(https_issue)

    if dead_weight_copies:
        live.append(
            EnvIssue(
                severity=IssueSeverity.warning,
                title=_DEAD_WEIGHT_TITLE,
                detail=_dead_weight_detail(", ".join(copy.repo for copy in dead_weight_copies)),
            )
        )

    entries = [*meta.issues, *live]
    # A stable partition, not a sort with a comparator: both halves keep their source order, so the
    # only thing that moves is a warning that sat ahead of an error.
    return [i for i in entries if i.severity is IssueSeverity.error] + [
        i for i in entries if i.severity is not IssueSeverity.error
    ]


def _restarted_tools(manifest: Manifest | None, pod: LivePod | None) -> list[_RestartedTool]:
    """The env's tool sidecars whose restart counter has moved, in ``tools`` declaration order,
    each with its most recent termination and its memory limit as the pod carries them.

    WHICH containers are the tool ones comes off the manifest: nothing on the pod marks them (no
    annotation lists them), and the composer names a tool sidecar after the tool
    (:func:`normalized_tools`) — so intersecting the declared names with the pod's own per-container
    counters is what separates a tool sidecar's restart from the dev container's, a service's or the
    samba one's. A declared tool the pod does not carry (a ``tools:`` entry added after compose)
    contributes nothing, the same divergence rule :meth:`EnvironmentBuilder._build_services`
    applies to a service."""
    if manifest is None or pod is None:
        return []
    restarted = {name for name, count in pod.container_restarts if count > 0}
    terminations = dict(pod.sidecar_terminations)
    memory_limits = dict(pod.container_memory_limits)
    return [
        _RestartedTool(
            name=name,
            is_selector=is_selector,
            termination=terminations.get(name),
            memory_limit=memory_limits.get(name),
        )
        for name, _expose, is_selector in normalized_tools(manifest)
        if name in restarted
    ]


def _service_termination(termination: ContainerTermination | None) -> ServiceTermination | None:
    """The pod's record of a service container's most recent termination, field for field."""
    if termination is None:
        return None
    return ServiceTermination(
        reason=termination.reason,
        exit_code=termination.exit_code,
        finished_at=termination.finished_at,
    )


def _declared_repos(repo: str, manifest: Manifest | None, clone_host: str) -> list[DeclaredRepo]:
    """The repos the env declares: the primary as the controller clones it, then the manifest's
    extras in declared order. A manifest-less env (recovery, absent, invalid) declares its primary
    alone. ``dir`` is the in-pod path the pod composer checks each one out or mounts it at."""
    primary = DeclaredRepo(
        url=github_repo_url(repo, clone_host),
        dir=f"{WORK_MOUNT_PATH}/{repo_dir_name(repo)}",
        shared=False,
        ref=manifest.ref if manifest else None,
    )
    extras = manifest.repos if manifest else []
    return [primary] + [
        DeclaredRepo(
            url=extra.url,
            dir=shared_repo_mount_path(extra.path)
            if extra.shared
            else f"{WORK_MOUNT_PATH}/{extra.path}",
            shared=extra.shared,
            ref=extra.ref,
        )
        for extra in extras
    ]


class EnvironmentBuilder:
    """Pure assembly of an ``Environment`` from already-gathered inputs."""

    def __init__(
        self, config: ControllerConfig, settings: Settings, own_address: OwnAddress
    ) -> None:
        self._config = config
        self._settings = settings
        self._own_address = own_address

    def build(
        self,
        meta: EnvMetadata,
        manifest: Manifest | None,
        manifest_invalid: bool,
        pod: LivePod | None,
        service: LiveService | None,
        worker_status: WorkerStatus | None,
        dead_weight_copies: list[DeadWeightCopy],
        last_env_activity: datetime | None,
    ) -> Environment:
        status = derive_status(meta.op, pod, meta.restarts_at_last_ready, errored=meta.has_error)
        profile_name = _composed_profile_name(manifest, self._config)
        # Indexed, not ``.get`` — ``_composed_profile_name`` returns either a name it just found in
        # ``profiles`` or ``default_profile``, whose membership ``load_config`` checks at startup.
        # There is no third case, so there is no fallback to write.
        profile_cfg = self._config.profiles[profile_name]

        # The two halves of the image-builder switch, read where both are already in hand — the
        # same pair `podcomposer._image_builder` gates on. Only the deployment-side gap is a fault:
        # a manifest that asks for nothing gets nothing by design, and a deployment that can build
        # composes a builder for the env that asks.
        image_builder_unavailable = (
            manifest is not None and manifest.image_builder and self._config.kaniko is None
        )
        # The same pair for fleet reach (slice 213), read where both are already in hand — the
        # deployment half is a settings value rather than a config block, because the chart passes
        # it as a Deployment variable (`Settings.fleet_adapter`). Splitting the env's ask out first
        # is what makes the capability leaf below and the gap warning mutually exclusive by
        # construction rather than by two expressions agreeing.
        fleet_admin_asked = manifest is not None and manifest.capabilities.fleet_admin
        fleet_admin = fleet_admin_asked and self._settings.fleet_adapter is not None
        fleet_admin_unavailable = fleet_admin_asked and self._settings.fleet_adapter is None

        # Derived, never read back off the live Service (slice 201/R3): the same value is stamped
        # onto the Service on every reconcile, so an env with no Service yet and a running one
        # report the same name.
        dns_name = naming.dns_name(meta.env_id, dns_suffix=self._config.exposure.dns_suffix)
        lb_ip = service.load_balancer_ip if service else None
        host = self._reached_at(meta.env_id, service)
        ws = worker_status

        # The trust level the env's POD holds — TWO-WAY, not three (slice 151, R6): a manifest the
        # projection could read answers it, and every manifest-less env is `none`. A RECOVERY env is
        # manifest-less by construction (`_load_manifest` never reads its file) and `none` is the
        # grant its floor pod was composed with, so the answer is a table lookup rather than an
        # inference — nothing here re-derives a level from deployment config that could differ from
        # the one the running pod holds. The other manifest-less envs (a `config.yaml` deleted, or
        # gone invalid, AFTER compose) hold their COMPOSE-TIME grant, which nothing records: `none`
        # under-reports it, and that residual is accepted rather than guessed around (D045).
        github_level = manifest.capabilities.github if manifest else GithubLevel.none

        # Worker-derived detail is gated on cache-entry *presence* (no status gate): a stopped /
        # unreachable env has no entry (``ws is None``) and projects no tunnel/setup detail; a
        # present entry projects them straight from the pulled ``WorkerStatus`` (slice 044).
        capabilities = Capabilities(
            # The repository's own word, with no deployment half; manifest-less is false on
            # `github_level`'s footing — the file must be there for the env to be exempt.
            capacity_exempt=CapacityExemptCapability(
                enabled=manifest is not None and manifest.capabilities.capacity_exempt
            ),
            # Deployment-wide like samba and sshd, and on sshd's shape: the block's own `enabled`
            # is the switch (`config.code_tunnel` is never None), so the flag is identical on every
            # env and says a tunnel is composed rather than that one is up.
            code_tunnel=CodeTunnelCapability(
                enabled=self._config.code_tunnel.enabled,
                auto_start=self._config.code_tunnel.auto_start,
                state=ws.code_tunnel.state if ws else TunnelState.inactive,
                # Surface the link the controller 307-redirects to the raw vscode:// deep link
                # (D089); the raw ``code_tunnel.url`` is consumed only as the presence signal.
                # This seam also covers the pushed state (a frame is the full Environment).
                url=(
                    self._own_address.tunnel_open_url(meta.env_id)
                    if (ws and ws.code_tunnel.url is not None)
                    else None
                ),
            ),
            # Every env's, with no switch: the worker runs the editor in every pod.
            editor=_editor_capability(meta.env_id, ws, pod),
            # The resolved two-half answer computed above, not the manifest key: an env that asked
            # on a deployment that cannot provide reads false here and carries the gap warning.
            # Manifest-less is false on `github_level`'s footing beside it.
            fleet_admin=FleetAdminCapability(enabled=fleet_admin),
            github=GithubCapability(level=github_level),
            # Deployment-wide (D170 surfaces D139's switch): the sidecar is composed into every
            # env pod iff the ``controllerConfig.samba`` block is present, so the presence of that
            # block IS the signal — identical on every env, never gated on status or pod readiness.
            samba=SambaCapability(enabled=self._config.samba is not None),
            # Deployment-wide like samba, but the block's own `enabled` is the switch rather than
            # its presence (`config.sshd` is never None). `state` and `url` are worker-derived and
            # ride the same cache-entry presence gate as the tunnel's: an env the controller holds
            # no status for reads the resting `disabled`. The surfaced url is the controller's own
            # `ssh/open` redirect, present exactly while that route has a deep link to redirect to
            # and KubeCoder has an address — never the raw vscode:// link itself (D089).
            sshd=SshdCapability(
                enabled=self._config.sshd.enabled,
                state=ws.sshd.state if ws else SshdState.disabled,
                url=(
                    self._own_address.ssh_open_url(meta.env_id)
                    if self.ssh_deep_link(meta.env_id, service, ws) is not None
                    else None
                ),
            ),
        )

        services = self._build_services(manifest, pod, host)
        ports = self._build_ports(manifest, meta.env_id, host)

        memory_limit = profile_memory_limit(profile_cfg)

        pod_info = (
            PodInfo(
                phase=pod.phase,
                ready=pod.ready,
                node_name=pod.node_name,
                started_at=pod.started_at,
                restart_count=pod.restart_count,
                restart_reason=pod.restart_reason,
                restart_exit_code=pod.restart_exit_code,
            )
            if pod is not None
            else None
        )

        updated_at = _max_dt(meta.created_at, pod.started_at if pod else None) or meta.created_at

        # Setup is presence-derived (slice 044): a cache entry → its setup blob, no entry → None. A
        # stopped/unreachable env (entry evicted) can no longer show a stale "Setup succeeded" line
        # — absence is structural, not a status-keyed suppression. One value feeds both the blob and
        # the issue channel's setup-failure warning, so the two can never disagree.
        setup = ws.setup if ws else None
        # The setup-running flag rides the same presence gate as the blob above it: a cache entry
        # that has not claimed finality is a sequence still running, and an env with no entry (a
        # stopped or unreachable one) is running none. It reads the worker's `setupFinal` claim and
        # never `setup.overall`, which reads `succeeded` in every gap between one step's outcome and
        # the next step being appended.
        setup_running = ws is not None and not ws.setup_final

        return Environment(
            env_id=meta.env_id,
            name=meta.name,
            managed_by=meta.managed_by,
            repo=meta.repo,
            ref=manifest.ref if manifest else None,
            repos=_declared_repos(meta.repo, manifest, self._config.github.clone_host),
            profile=profile_name,
            status=status,
            # The DECLARED mode, straight off the record — the projection reports it, never derives
            # it (D205). Every consumer's recovery banner keys off this field.
            mode=meta.mode,
            pod=pod_info,
            capabilities=capabilities,
            services=services,
            ports=ports,
            endpoints=Endpoints(host=host, dns_name=dns_name, load_balancer_ip=lb_ip),
            # The short link that 307-redirects to the operator's Headlamp container logs (D171) —
            # derived from KubeCoder's own address + our own route, so no consumer configures it.
            # None iff headlampLogsUrl is unset, which is exactly when the route would 404, or
            # KubeCoder has no address (the builder owns both rules). Unlike the tunnel link this is
            # NOT gated on status or on a worker-cache entry: logs are what the operator wants when
            # the env is unhealthy, which is why consumers render it on the setup-failed block. This
            # seam also covers the pushed state (a frame is the full Environment).
            logs_url=self._own_address.logs_redirect_url(meta.env_id),
            memory_limit=memory_limit,
            storage=Storage(
                env_folder=(
                    f"{self._config.storage.zfs_host_path}/{layout.env_rel_path(meta.env_id)}"
                )
            ),
            created_at=meta.created_at,
            updated_at=updated_at,
            status_reason=_curated_status_reason(meta, pod, status),
            # The one error/warning channel (D165) and the actionability its entries deliberately
            # do not carry. `issues` is ALWAYS present — `[]` when the env has none (CT-01).
            # `cleanup_pending` is true exactly when the bulk cleanup has something to remove,
            # derived from the SAME detection that feeds the dead-weight warning so the flag and
            # the prose can never disagree.
            issues=_assemble_issues(
                meta,
                pod,
                status,
                manifest_invalid,
                image_builder_unavailable,
                fleet_admin_unavailable,
                dead_weight_copies,
                self._settings.deployment_id,
                setup,
                service is not None and host is None,
                _sshd_issue(self._config.sshd, ws, pod),
                _editor_issue(ws, pod),
                _https_issue(self._config.exposure, host, ws, pod),
                _restarted_tools(manifest, pod),
            ),
            cleanup_pending=bool(dead_weight_copies),
            setup=setup,
            setup_running=setup_running,
            last_env_activity=last_env_activity,
        )

    def _reached_at(self, env_id: str, service: LiveService | None) -> str | None:
        return reached_at(
            env_id,
            dns_suffix=self._config.exposure.dns_suffix,
            address=service.ipv4 if service else None,
        )

    def ssh_deep_link(
        self, env_id: str, service: LiveService | None, worker_status: WorkerStatus | None
    ) -> str | None:
        """The raw Remote-SSH deep link the env's ``ssh/open`` redirects to (D089), or ``None``
        while there is nothing to open: no host, no worker status, or an sshd that is not
        ``running``, which is the one state whose report carries the path.

        ``windowId=_blank`` opens the path in a new window whatever the operator's own VS Code
        setting says."""
        host = self._reached_at(env_id, service)
        if host is None or worker_status is None or worker_status.sshd.opens is None:
            return None
        return (
            f"vscode://vscode-remote/ssh-remote+{_SSHD_USER}@{host}"
            f"{worker_status.sshd.opens}?windowId=_blank"
        )

    def _build_services(
        self, manifest: Manifest | None, pod: LivePod | None, host: str | None
    ) -> list[ServiceStatus]:
        """The env's service sidecars, as the running pod actually holds them.

        The on-disk manifest is what this reads, and it is never guaranteed to describe the pod: the
        dev edits the file mid-session, and a recovery env's file names by definition something the
        catalog does not hold. So both guards below are about DIVERGENCE, not about anything the
        compose side decides.

        A ``services`` entry naming no catalog entry is **skipped**, for the same reason
        ``_composed_profile_name`` falls back — the alternative is a ``KeyError`` out of the env
        card for exactly the population whose card is the surface they have to read to fix it.

        The pod filter (slice 142) is the second half: a service is listed only when the pod's spec
        declares the container composition emits for it, which is the catalog container's own
        ``name`` where it declares one (``_service_sidecar`` ``setdefault``s the service name
        otherwise). Re-deriving what the pod holds is not an option here — resolving the catalog is
        a cluster read and the read path deliberately holds no k8s client. An env with **no** pod is
        not filtered: there is no composition to disagree with, and such an env claims neither
        ``ready`` nor a reachable port link."""
        if manifest is None:
            return []
        state = "ready" if (pod is not None and pod.ready) else "pending"
        terminations = dict(pod.sidecar_terminations) if pod is not None else {}
        result: list[ServiceStatus] = []
        for name, expose in normalized_services(manifest):
            catalog = self._config.services.get(name)
            if catalog is None:
                continue
            composed_name = catalog.container.get("name", name)
            if pod is not None and composed_name not in pod.container_names:
                continue
            result.append(
                ServiceStatus(
                    name=name,
                    state=state,
                    exposed_ports=service_exposed_ports(catalog, expose, host),
                    last_termination=_service_termination(terminations.get(composed_name)),
                )
            )
        return result

    def _build_ports(self, manifest: Manifest | None, env_id: str, host: str | None) -> list[Port]:
        if manifest is None:
            return []
        return application_ports(manifest, env_id, host=host, exposure=self._config.exposure)


def _registry_row_view(row: SessionEntry) -> SessionView:
    """Project one worker registry row onto the live session view (slice 217).

    ``state`` is **``running`` for both registry statuses**. The view's ``state`` is live liveness
    and the registry's ``status`` is the boot restore's disambiguator — deliberately disjoint
    closed sets, so a projection has to map one onto the other, and ``was-running`` means "ran when
    the pod went down", i.e. exactly what comes back. Mapping it to ``stopped`` would read as
    "dead", the opposite of the row's meaning; the consumer that renders a row for an env with no
    live worker already tints it by the env's own status.

    ``title`` falls back to ``name`` — the worker's own never-empty rule — for a row written before
    the field existed or one whose derivation resolved no label. ``mode`` is ``interactive`` by
    construction: the registry holds no headless row. ``sessionId`` stays unset, headless-only on
    the view. ``working`` is ``False``: the registry holds no live verdict to report. The row's
    stat pair is worker-internal and does not go north.
    """
    return SessionView(
        name=row.name,
        title=row.title or row.name,
        state=SessionState.running,
        mode=SessionMode.interactive,
        cwd=row.cwd,
        last_activity_at=row.last_activity_at,
        working=False,
    )


@dataclass(frozen=True, slots=True)
class Projection:
    """One env's projected ``Environment`` beside whether it projected as in use.

    ``in_use`` is read off the same worker-status cache entry the projection was built from, so the
    two cannot disagree: when it holds, ``environment.last_env_activity`` is the instant of
    assembly rather than a recorded value, and two projections of one unchanged in-use env differ
    in that instant alone."""

    environment: Environment
    in_use: bool


@dataclass(frozen=True, slots=True)
class EnvironmentListing:
    """What :meth:`EnvironmentStore.list` projected, beside what it could not.

    ``unprojectable`` holds the env-ids whose record is still on the share and whose projection
    faulted — present, not gone. It is the store-side half of ``EnvironmentListResponse``."""

    items: list[Environment]
    unprojectable: list[str]


class EnvironmentStore:
    """Gathers the durable + live sources and projects ``Environment`` objects."""

    def __init__(
        self,
        config: ControllerConfig,
        settings: Settings,
        metadata_store: MetadataStore,
        cache: LiveCache,
        worker_status_cache: WorkerStatusCache,
        detector: DeadWeightDetector,
        own_address: OwnAddress,
    ) -> None:
        self._builder = EnvironmentBuilder(config, settings, own_address)
        self._meta = metadata_store
        self._cache = cache
        self._worker_status_cache = worker_status_cache
        self._detector = detector

    def live_pod(self, env_id: str) -> LivePod | None:
        """The env's live pod as the controller observes it, or ``None`` when it has none.

        The controller's OWN view, deliberately not the projected ``Environment.pod``: it carries
        fields the projection drops (``deleting``, ``pod_ip``, the death/waiting tokens) and is read
        at the same cache the projection reads (D044). A controller-internal consumer that needs to
        *decide* on a restart — the event reconciler's restart trigger — reads it from here rather
        than round-tripping through a projection it would then have to re-derive.
        """
        return self._cache.get_pod(env_id)

    def ssh_deep_link(self, env_id: str) -> str | None:
        """The raw deep link ``ssh/open`` redirects to, on the host the env is reached at **now** —
        the same answer the projection's ``capabilities.sshd.url`` is present by, so the card never
        offers a link this route would refuse. In-memory reads alone: no projection, no share."""
        return self._builder.ssh_deep_link(
            env_id, self._cache.get_service(env_id), self._worker_status_cache.get(env_id)
        )

    def sessions(self, env_id: str) -> list[SessionView]:
        """The env's whole Claude Code session set as the controller knows it.

        Read from the same worker-status cache entry the projection reads (D044), and deliberately
        NOT projected onto ``Environment``: the set moves on every Claude turn where the projection
        does not, so it rides the fleet stream as its own frame.

        An env with no cache entry — every env that is not running-and-reachable — falls back to
        the worker's own session registry off the share (slice 217), which is the set its next boot
        restores. The entry's presence is what makes the live set win: while the worker answers,
        the file is not read at all.

        The two sources differ in kind, and that is the point. The live set carries **both** kinds;
        the registry carries tmux rows only, because a headless session is an in-memory reservation
        the worker never persists — so a stopped env stops promising headless rows that would never
        come back. The same rule runs the other way for a **running** env whose worker is
        unreachable: it too shows no headless rows until that worker answers."""
        status = self._worker_status_cache.get(env_id)
        if status is not None:
            return list(status.sessions)
        return [_registry_row_view(row) for row in self._meta.read_session_registry(env_id)]

    def _load_manifest(self, env_id: str, meta: EnvMetadata) -> tuple[Manifest | None, bool]:
        """The env's on-disk manifest, plus whether it was **present but invalid**.

        Both an absent manifest (``ManifestNotFound`` — the D060 default case) and a malformed one
        (``ManifestInvalid``) project a ``None`` manifest and degrade the env; the second element is
        how the projection tells them apart. A ``(None, True)`` result is precisely "present but
        invalid" — the running-env case the issue channel surfaces as a warning — distinct from
        ``(None, False)`` "absent (default)", which stays quiet.

        An env in ``recovery`` mode (D205) is answered ``(None, False)`` **without reading the file
        at all**: its pod is the constant floor, so projecting the file's declarations would
        describe a pod that does not exist, and the file is no evidence either way — a manifest
        refused by a validator or by ``compose`` parses perfectly here. The warning is suppressed
        with it: that env's entry is the ``error`` ``_assemble_issues`` derives from the mode, and
        the two must not both fire."""
        if meta.mode is EnvMode.recovery:
            return None, False
        work_root = self._meta.env_dir(env_id) / "work"
        path = manifest_path(repo_checkout_dir(work_root, meta.repo))
        try:
            return read_manifest(path), False
        except ManifestNotFound:
            return None, False
        except ManifestInvalid:
            logger.warning("env %s has an invalid on-disk manifest; projecting degraded", env_id)
            return None, True

    def _project_env_ids(self, env_id: str) -> list[str]:
        """Every env-id of ``env_id``'s project (same ``<slug>``) — the scope of the shared-repo
        union a single ``get`` builds. O(envs); negligible at homelab scale (Q5)."""
        slug, _hash = naming.split_env_id(env_id)
        return [eid for eid in self._meta.list_env_ids() if naming.split_env_id(eid)[0] == slug]

    def get(self, env_id: str, index: dict[str, ProjectShare] | None = None) -> Environment | None:
        """Project one ``Environment`` — :meth:`project`'s, without the in-use bit."""
        projection = self.project(env_id, index)
        return None if projection is None else projection.environment

    def project(
        self, env_id: str, index: dict[str, ProjectShare] | None = None
    ) -> Projection | None:
        """Project one env. ``index`` is the pre-built project shared-union (passed by
        :meth:`list` so it is computed ONCE across all envs, Q5); when ``None`` (a single get) it is
        built over this env's project. The detected dead-weight copies are gathered here (impure)
        and passed into the pure builder.

        ``last_env_activity`` (slice 243) is decided here, off the one worker-status entry the
        projection reads: the env is in use while that entry says so, and then it reads the instant
        of this projection; otherwise it reads the metadata record's recorded value."""
        meta = self._meta.read(env_id)
        if meta is None:
            return None
        manifest, manifest_invalid = self._load_manifest(env_id, meta)
        if index is None:
            index = self._detector.build_index(self._project_env_ids(env_id))
        dead_weight_copies = self._detector.detect(env_id, meta, index)
        worker_status = self._worker_status_cache.get(env_id)
        in_use = worker_status is not None and worker_status.activity.in_use
        environment = self._builder.build(
            meta,
            manifest,
            manifest_invalid,
            self._cache.get_pod(env_id),
            self._cache.get_service(env_id),
            worker_status,
            dead_weight_copies,
            datetime.now(UTC) if in_use else meta.last_env_activity,
        )
        return Projection(environment, in_use)

    def has_record(self, env_id: str) -> bool:
        """Whether ``env_id``'s ``metadata.json`` is still on the share — the discriminator
        :meth:`get`'s ``None`` does not carry.

        ``get`` answers ``None`` for a record that is absent AND for one whose read faulted
        (``MetadataStore._read_bytes`` conflates the two by design). Four callers may not confuse
        them: ``ChangeReconciler``'s vanish arm, which turns that ``None`` into a departure its
        subscribers act on; :meth:`list`, whose caller derives departures from what it did not
        answer; and the env resource's two ``read`` routes — ``GET /environments/{env_id}`` and its
        ``/state`` stream, whose connect snapshot is this same ``get`` — which answer
        ``503 environment-unreadable`` instead of ``404`` for a record that is still there.
        **A record it cannot stat is present, not absent** — answering ``False`` on an EIO or a
        permission fault is exactly the fault this rules out, so only a plain not-found is genuine
        absence.

        Takes no lock — a bare ``stat``, like ``MetadataStore.list_env_ids`` — so the vanish arm
        calls it under ``ChangeReconciler._lock`` without adding an edge to the per-env metadata
        lock (that class's ordering invariant).
        """
        if not naming.is_valid_env_id(env_id):
            return False  # can never name a real env, as in MetadataStore.read
        try:
            self._meta.metadata_path(env_id).stat()
        except FileNotFoundError:
            return False  # the one answer that is genuine absence
        except OSError:
            pass  # unstattable, not absent
        return True

    def list(
        self,
        status: EnvStatus | None = None,
        repo: str | None = None,
        *,
        managed_by: str | None = None,
    ) -> EnvironmentListing:
        """Every env this store can project, and — separately — every env it could not.

        A ``get`` that answers ``None`` is two different facts: the record is gone, or the record is
        there and its read faulted (``MetadataStore._read_bytes`` conflates them by design). Both
        classes leave ``items``, so a caller that only counts sees no change; the class is what a
        caller deriving departures from ``items`` needs, since a read fault must not read as one.
        :meth:`has_record` is the discriminator, and it is only consulted on the ``None`` path.

        ``unprojectable`` ignores every filter: an env that did not project carries no field one
        could read."""
        projections, unprojectable = self._project_all()
        envs = [
            p.environment
            for p in projections
            if (status is None or p.environment.status == status)
            and (repo is None or p.environment.repo == repo)
            and (managed_by is None or p.environment.managed_by == managed_by)
        ]
        envs.sort(key=lambda e: e.created_at)
        return EnvironmentListing(items=envs, unprojectable=unprojectable)

    def projections(self) -> list[Projection]:
        """Every env this store can project, each with its in-use bit — the change reconciler's
        baseline. An env that did not project is left out, logged as :meth:`list` logs it."""
        return self._project_all()[0]

    def _project_all(self) -> tuple[list[Projection], list[str]]:
        """Project every env on the share: the projections, and the ids still on the share that did
        not project. Every withheld env is named in the log with the class it was assigned — this
        is the decision point, and nothing downstream of it can still tell the two apart."""
        # Build the per-project shared-union ONCE across every env (Q5: the list stays O(envs), not
        # O(envs²)); each projection reuses it for its own project's slug.
        env_ids = self._meta.list_env_ids()
        index = self._detector.build_index(env_ids)
        projections: list[Projection] = []
        unprojectable: list[str] = []
        for env_id in env_ids:
            projection = self.project(env_id, index=index)
            if projection is not None:
                projections.append(projection)
            elif self.has_record(env_id):
                unprojectable.append(env_id)
                logger.warning(
                    "env %s is still on the share but did not project; withholding it from "
                    "the list as unprojectable, NOT as gone",
                    env_id,
                )
            else:
                logger.info(
                    "env %s has no record on the share; withholding it from the list as absent",
                    env_id,
                )
        return projections, unprojectable
