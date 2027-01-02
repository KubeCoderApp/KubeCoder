"""Surface ① request/response models that are not the `Environment` itself:
create request, repo discovery, profiles, capacity, catalog, timers, and the generic list envelope.
See docs/api/controller-api.md.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any

from pydantic import AwareDatetime, BeforeValidator, Field, model_validator

from ._base import CamelModel
from .environment import DeadWeightCopy, Environment, EnvStatus, PortType
from .session import SessionView


class ListResponse[T](CamelModel):
    items: list[T] = Field(default_factory=list)


class EnvironmentListResponse(CamelModel):
    """The fleet list — the answer to `GET /environments`.

    Not a `ListResponse[Environment]`: the fleet is the one list whose envelope must also name what
    it could **not** project. `unprojectable` carries the env-ids whose `metadata.json` is still on
    the share but whose projection faulted — present environments, not departed ones. A client that
    derives departures by diffing what it holds against `items` (the bot's reconnect seed)
    subtracts this set, or a one-shot read fault reads to it as a deletion nothing corrects.

    The set is never narrowed by the route's `status`/`repo` query: an env that did not project
    carries no field either filter could read.
    """

    items: list[Environment] = Field(default_factory=list)
    unprojectable: list[str] = Field(default_factory=list)


class CreateEnvironmentRequest(CamelModel):
    """The create body: a GitHub reference, never the env's configuration (D027) — that comes from
    the repo's own manifest."""

    repo: str  # "owner/Name"
    # Record the calling client as the env's manager (slice 250). The manager is the principal the
    # call authenticated as: nothing in the body can name a client.
    managed: bool = False
    # The env's display name from its first write (slice 250), held to the rename's rules; absent,
    # null or blank: none.
    name: str | None = None


class EnvironmentGone(CamelModel):
    """The fleet stream's departure frame (`event: gone`): the env behind `envId` no longer exists.

    The whole payload — no name, no repo, no last state. A client of that stream holds the env's
    last-known state, so it already has everything a departure would otherwise have to restate.
    """

    env_id: str


class AgentNotification(CamelModel):
    """The fleet stream's notification frame (`event: notification`): the agent in `envId` addressed
    a message to a human.

    The whole payload — no environment and no display name. A client of that stream holds the env's
    last-known state, so it renders the message against what it already has; what the frame carries
    is the one fact no fetch of that state can hand it back.
    """

    env_id: str
    message: str  # the verbatim agent text (may carry Telegram HTML markup)


class EnvironmentSessions(CamelModel):
    """The fleet stream's session frame (`event: sessions`): the whole Claude Code session set of
    the env behind `envId`, both kinds, as the same `SessionView` both session surfaces serve.

    The set rides its own frame rather than the `Environment` projection so the `state` frame keeps
    carrying no field that moves while Claude works. Whole-set, never a delta — a frame replaces
    what a subscriber holds for that env. An env whose set is empty, and one nothing is known
    about, both read as `[]`.

    `SessionListResponse` is not this payload: it carries no env id, and a stream frame must name
    the environment it is about.
    """

    env_id: str
    sessions: list[SessionView] = Field(default_factory=list)


class PendingClientEnrollment(CamelModel):
    """The fleet stream's enrollment frame (`event: enrollment`): a machine holding no credential
    asked to be enrolled under `name`, and the request is parked waiting for an operator's answer.

    Everything the approve/deny prompt renders, so answering needs no follow-up fetch: the id the
    answer is addressed by, the name asked for, the code the operator compares against the asking
    machine's screen, and whether that name already holds a record — approving replaces it, and the
    prompt says so. No credential rides this frame: the mint happens on approval and the credential
    reaches the asking machine's own poll, once (D224).
    """

    request_id: str
    name: str
    verification_code: str
    # True when the name already holds a store record, which approving drops. Every subscriber of
    # the stream sees this frame and authorization on surface ① is flat, so it discloses nothing a
    # subscriber could not already read from `GET /clients`.
    replaces_existing: bool


class ClientSource(StrEnum):
    """Where a named client's credential comes from, which is what says whether it can be revoked
    over this API. A `static` client is chart-provisioned — a Secret arriving as
    `KUBECODER_CLIENT_TOKEN_<NAME>` — and is revoked by dropping that chart entry and redeploying;
    a `minted` one is a record in the controller's durable store and is revoked by
    `DELETE /clients/{name}`.
    """

    static = "static"
    minted = "minted"


class ClientItem(CamelModel):
    """One named client of surface ①, as `GET /clients` lists it. Every named client appears,
    both halves; `source` is what tells them apart, so a caller never infers it from the name."""

    name: str
    source: ClientSource


class MintClientCredentialRequest(CamelModel):
    name: str  # the client's stable name; the controller normalises it (trimmed, lowercased)


class MintedClientCredential(CamelModel):
    """`POST /clients` — the one and only sighting of a minted credential. The store keeps its
    digest and nothing else, so no later read of any surface returns it again (D224).
    """

    name: str  # the normalised name the record is stored under, which may differ from the request
    credential: str
    # True when the name already held a record. That credential stopped working the moment this one
    # was minted, so the caller is told rather than left to discover it.
    replaced: bool


class EnrollClientRequest(CamelModel):
    """`POST /clients/enrollments` — a machine holding no credential asking for one, under the
    name it proposes for itself. Unauthenticated, and it mints nothing: an operator approves every
    credential, in a prompt carrying the ticket's verification code."""

    name: str  # the client's stable name; the controller normalises it (trimmed, lowercased)


class ClientEnrollmentTicket(CamelModel):
    """What the asking machine holds while it waits: the id it polls by and the code it displays.

    It says nothing about the client set — whether the name already holds a record is the
    operator's to see in the prompt, not an unauthenticated caller's to read back out of this.
    """

    request_id: str  # opaque and unguessable: the only secret protecting the one-time handoff
    # Displayed by the asking machine; the operator compares it against the prompt's copy.
    verification_code: str
    name: str  # the normalised name the request is parked under


class EnrollmentState(StrEnum):
    """The four outcomes a polling client tells apart. `gone` is one answer for three histories —
    expired, already collected, never held — so an id that never existed is indistinguishable from
    one that has been spent."""

    pending = "pending"
    approved = "approved"
    denied = "denied"
    gone = "gone"


class ClientEnrollmentStatus(CamelModel):
    """`GET /clients/enrollments/{requestId}` — the poll. The read that answers `approved` carries
    the credential and burns the request, so a second poll answers `gone` and no surface returns
    that credential again (D224)."""

    state: EnrollmentState
    name: str | None = None  # the requested name; absent only when the request is `gone`
    credential: str | None = None  # `approved` only, on that one response


class CheckManifestRequest(CamelModel):
    """`POST /environments/{envId}/manifest-check` — a manifest to run restart's composition check
    on, and the repository to check it as."""

    repo: str  # "owner/Name": the repository the manifest is checked as the primary repo of
    manifest: str  # the `.kubecoder/config.yaml` text, as the file holds it


class RenameEnvironmentRequest(CamelModel):
    name: str  # the new display name; empty string is a valid clear (controller trims/validates)


class RepoSort(StrEnum):
    name = "name"
    last_activity = "last-activity"


class EnvWait(StrEnum):
    """How far a lifecycle call holds before it answers — the `wait` query argument on
    create/start/reset/restart and on the single-env get (slice 216).

    `ready` is status `running`: the worker-proxied gate is open and sessions can start.
    `settled` is that plus `setup` present with `setupRunning` false, so the worker has reported its
    advisory setup sequence and that sequence has finished — succeeded or failed. Both fields ride
    one presence gate, so the flag alone would read "settled" for an env whose setup has not been
    heard from at all. `none` is the surface's own default and the behaviour every caller had
    before: the call answers its snapshot the moment the op is recorded.
    """

    none = "none"
    ready = "ready"
    settled = "settled"


# The response header a create, start, reset or restart held by `wait=ready|settled` answers with;
# a call without a wait, and the single-env get, write none.
ENV_WAIT_OUTCOME_HEADER = "KubeCoder-Wait"


class EnvWaitOutcome(StrEnum):
    """Whether a held create/start/reset/restart's wait was answered — the `KubeCoder-Wait` header.

    It is true of the snapshot the reply carries. `answered`: under the route's bring-up anchor that
    snapshot satisfies the wait — the predicate met, or the env `error`, `stopped` or `deleting`,
    which a wait answers at once. `not-answered`: the budget ran out, or the env stopped projecting
    under the wait.
    """

    answered = "answered"
    not_answered = "not-answered"


class RepoCleanupResult(Environment):
    """`POST /environments/{envId}/repos/cleanup`'s `200`: the updated `Environment` plus the copies
    this call removed — `[]` when nothing was detected. A `200` leaves no copy in place: a refused
    copy answers the `409`, whose problem names the removed and the left-in-place copies instead.
    """

    removed_copies: list[DeadWeightCopy]


# The response header `GET /environments/{envId}/file` carries: the lowercase hex SHA-256 of
# exactly the bytes in the body.
CONTENT_SHA256_HEADER = "KubeCoder-Content-Sha256"


class FileEntry(CamelModel):
    """One entry of an env directory listing. `path` is the entry's absolute in-pod path, ending in
    `/` when `is_directory`."""

    path: str
    is_directory: bool


class FileListing(CamelModel):
    """`GET /environments/{envId}/files`'s `200`: one page of a directory's entries, directories
    first. `total_count` counts every entry of the directory; `limit_hit` is whether entries remain
    past this page."""

    files: list[FileEntry]
    total_count: int
    limit_hit: bool


class FileFindResult(CamelModel):
    """`GET /environments/{envId}/files/find`'s `200`: one page of the absolute in-pod paths of the
    files matching `pattern`, in path order. `total_count` and `limit_hit` are as on
    `FileListing`; `skipped` counts the directories the walk did not enter, and `truncated` is
    whether the walk stopped at its bound, so `total_count` counts only what it reached."""

    pattern: str
    files: list[str]
    total_count: int
    limit_hit: bool
    skipped: int
    truncated: bool


class ImageCarrierKind(StrEnum):
    """What in a pod's spec carries an image: a container that runs it, or an image volume that
    mounts its root."""

    container = "container"
    image_volume = "image-volume"


class ComposedImage(CamelModel):
    """One image a running env's pod was composed with at a digest, named by what carries it."""

    kind: ImageCarrierKind
    # The carrier's name in the pod's spec: the container's, or the volume's.
    name: str
    # The image as its catalog entry wrote it — repository and tag, never a digest.
    image: str


class ImageDrift(CamelModel):
    """`GET /environments/{envId}/image-drift`'s `200`: the env's digest-composed images whose tag
    has moved on (`stale`), and those whose tag the registry did not answer for (`unchecked`).
    Both are empty for an env with no pod."""

    stale: list[ComposedImage] = Field(default_factory=list)
    unchecked: list[ComposedImage] = Field(default_factory=list)


class RepoItem(CamelModel):
    repo: str  # owner/Name
    namespace: str
    name: str
    description: str | None = None
    last_activity_at: datetime | None = None  # repo pushed_at; for sort=last-activity


class ScoredRepoItem(RepoItem):
    # Sum of the per-query-token minimum prefix-anchored Damerau-Levenshtein distances
    # over the repo namespace + name (slice 010 / D076); lower is a closer fuzzy match.
    distance: int


class ProfileItem(CamelModel):
    name: str
    default_memory_limit: str  # from the profile's main-container YAML (D030)


class CapacityEnvironment(CamelModel):
    env_id: str
    status: EnvStatus
    # The live pod's summed container memory limits; the profile's limit when the env has no pod.
    committed_memory: str
    # The pod's measured usage (PodMetrics); null with no pod, no sample, or metrics unavailable.
    used_memory: str | None = None


class CapacityView(CamelModel):
    node: str
    allocatable_memory: str
    # Whole-node measured usage (NodeMetrics) — everything on the node, so it may exceed the env
    # rows' sum; null when the metrics API is unavailable (D190).
    used_memory: str | None = None
    # Summed container limits over every env with a live pod, capacity-exempt ones included. Never
    # null, and may exceed allocatableMemory — the count cap is a deliberate overcommit (D066/D124).
    committed_memory: str
    # The admission gate's own slot count on `node` (D066) — never the length of `environments`: a
    # stopped, pod-less env is a row here that holds no slot.
    running_environments: int
    # The node's cap: its own entry in the controller config's `nodes`, else the deployment's
    # `defaultMaxEnvironments`. Null is "neither is set", which the gate refuses closed on (D140) —
    # an absent cap, never an unlimited one.
    max_environments: int | None = None
    # How many of `running_environments` sit on a timer overflow slot: the slot-occupying envs on
    # `node` whose pod carries the overflow lease (slice 240).
    overflow_environments: int
    # The deployment's timers.overflowSlots — the slots above `max_environments` that only a
    # scheduled timer run may take.
    overflow_slots: int
    # The capacity-exempt envs on `node` that would otherwise hold a slot: counted by the same
    # status-or-pod rule, left out of `running_environments` (slice 246).
    exempt_environments: int
    environments: list[CapacityEnvironment] = Field(default_factory=list)


class CatalogPortView(CamelModel):
    port: int
    type: PortType


class CatalogServiceView(CamelModel):
    """A service's name, description, ports, the ceiling its sidecar runs under — the default a
    ``services:`` ``use:`` entry's own ``resources`` lays over — and whether that sidecar mounts
    ``/work``. `GET /catalog` is unauthenticated and D182's exclusion list governs credentials and
    internal layout — a ceiling is neither.
    """

    name: str
    description: str
    ports: list[CatalogPortView] = Field(default_factory=list)
    # ``resources.limits.memory`` of the service's sidecar. Never empty: a service container
    # without one refuses controller startup (``config.assert_memory_limits``).
    memory_limit: str
    # Whether the service's sidecar mounts the env's ``/work`` (its catalog ``mountWork``).
    mount_work: bool


class CatalogToolchainView(CamelModel):
    """A toolchain's name, description, ports and sidecar ceiling, as a service carries them, plus
    the home paths it already supplies, so a repo author can tell from the catalog what selecting
    the entry brings. `GET /catalog` is unauthenticated and D182's exclusion list governs
    credentials and internal layout — neither a ceiling nor a home path is either.
    """

    name: str
    description: str
    ports: list[CatalogPortView] = Field(default_factory=list)
    # ``resources.limits.memory`` of the toolchain's sidecar. Never empty: a toolchain container
    # without one refuses controller startup (``config.assert_memory_limits``).
    memory_limit: str
    home_overlays: list[str] = Field(default_factory=list)


class CatalogView(CamelModel):
    """`GET /catalog` response — see docs/api/controller-api.md `## Catalog` (D029
    services, D115 toolchains, D031 secret names).
    """

    services: list[CatalogServiceView] = Field(default_factory=list)
    toolchains: list[CatalogToolchainView] = Field(default_factory=list)
    secrets: list[str] = Field(default_factory=list)
    # Catalog key -> every env-var name the deployment-wide ``secrets`` map hands it to every env's
    # dev container as. Its keys are a subset of ``secrets``: an unusable catalog empties both.
    deployment_secrets: dict[str, list[str]] = Field(default_factory=dict)
    profiles: list[str] = Field(default_factory=list)


class ControllerAddress(CamelModel):
    """`GET /address` response — what KubeCoder itself is reached at from outside the cluster.

    Both are null while it has no address yet, and only then: a deployment that sets no
    `externalBaseUrl`, whose own Service the load balancer gave no IPv4 address."""

    # The origin, without a trailing slash: `http://192.0.2.10`, `https://kubecoder.example.com`.
    base_url: str | None
    # The operator manual's address under it.
    manual_url: str | None


def _iso_datetime(value: object) -> object:
    """Parse an ISO 8601 string ahead of the aware-datetime check, so a unix timestamp — which
    pydantic's own datetime parsing would take, number or numeric string — is refused rather than
    read as seconds since the epoch."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    raise ValueError("must be an RFC 3339 date-time with an offset")


class CreateEnvironmentTimerRequest(CamelModel):
    """`POST /environments/{envId}/timers` — a timer for the environment's own project, which the
    route resolves from the environment's record: the body names no repo, and `extra="forbid"`
    refuses one.

    Exactly one of `at` (a one-off) or `cron` (a five-field expression read in the deployment's
    timezone). An absent or empty `model` / `reasoningEffort` leaves the engine's own default.
    The controller applies the content rules — see `docs/api/controller-api.md` § Timers.
    """

    title: str
    prompt: str
    at: Annotated[AwareDatetime, BeforeValidator(_iso_datetime)] | None = None
    cron: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None


class CreateTimerRequest(CreateEnvironmentTimerRequest):
    """`POST /timers` — a timer for any project, named by `repo` in `owner/Name` form. No
    environment of that project needs to exist."""

    repo: str


class TimerFailureOutcome(StrEnum):
    """How a run that did not succeed ended."""

    skipped = "skipped"
    failed = "failed"


class TimerFailureReason(StrEnum):
    """Why a run ended in `lastFailure`. The first three are `skipped` reasons, the rest `failed`
    ones."""

    in_use = "in-use"
    no_environment = "no-environment"
    no_capacity = "no-capacity"
    start = "start"
    worker_unreachable = "worker-unreachable"
    timeout = "timeout"
    controller_restarted = "controller-restarted"
    turn_error = "turn-error"
    controller_error = "controller-error"


class TimerJudgedEnvironment(CamelModel):
    """One environment a run considered and could not use, and why — the evidence a skip carries."""

    env_id: str
    detail: str


class TimerRunning(CamelModel):
    """The run in flight."""

    scheduled_for: datetime
    started_at: datetime
    env_id: str | None = None  # null until the run has picked an environment
    session_name: str | None = None  # null until the run's session exists
    # Whether this run started its environment, which is what makes it the run's to stop again.
    started_environment: bool
    # While a scheduled run waits for an environment slot: when its wait runs out. Null otherwise,
    # and once the run has its environment.
    queued_until: datetime | None = None


class TimerSuccess(CamelModel):
    """The last run whose turn completed without error."""

    scheduled_for: datetime
    started_at: datetime
    ended_at: datetime
    env_id: str
    session_name: str
    result: str  # the turn's final text, clamped
    # The session's conversation, read as the run ends it; null when it could not be read.
    conversation_id: str | None = None


class TimerFailure(CamelModel):
    """The last run that was skipped or failed."""

    scheduled_for: datetime
    started_at: datetime
    ended_at: datetime
    outcome: TimerFailureOutcome
    reason: TimerFailureReason
    env_id: str | None = None  # null when the run never reached an environment
    session_name: str | None = None  # null when the run never created a session
    result: str | None = None  # the turn's final text, clamped; null when there was none
    judged: list[TimerJudgedEnvironment] = Field(default_factory=list)
    # The session's conversation, read as the run ends it; null when the run created no session,
    # the id could not be read, or a controller restart lost the run.
    conversation_id: str | None = None


class TimerForcedStop(CamelModel):
    """The last stop of an environment whose pod carried this timer's overflow lease, made when a
    run there ended, whatever that run's outcome and whichever run it was (slice 240)."""

    stopped_at: datetime
    env_id: str
    # Every session other than the stopping run's own, listed live just before the stop, which
    # ended it; null when they could not be listed.
    sessions_ended: list[str] | None


class TimerLogRecord(StrEnum):
    """Which of a timer's two records a log read names."""

    success = "success"  # `lastSuccess`
    failure = "failure"  # `lastFailure`


class TimerLog(CamelModel):
    """`GET /timers/{timerId}/log` — the condensed log of the run behind one of a timer's
    records."""

    record: TimerLogRecord
    # That record's `startedAt` / `endedAt`, naming the run the log is of.
    started_at: datetime
    ended_at: datetime
    # The run's condensed log lines as the worker answered them; null when the run left none.
    lines: list[str] | None = None


class Timer(CamelModel):
    """A per-project scheduled prompt — the resource `/timers` and `/environments/{envId}/timers`
    serve.

    Exactly one of `at` / `cron` is set. `timezone` is the zone `cron` is read in, the
    deployment's own; `nextRunAt` is computed on every read and never stored. `running`,
    `lastSuccess` and `lastFailure` are null on a timer that has never run. `failedRuns`, `retryAt`
    and `inError` are a one-off's retries — see `docs/api/controller-api.md` § How a timer runs —
    and read null, null and false on a cron timer.
    """

    timer_id: str
    repo: str  # owner/Name; environments match it by slug
    title: str
    prompt: str
    at: datetime | None = None
    cron: str | None = None
    timezone: str
    model: str | None = None  # null: the engine's default
    reasoning_effort: str | None = None  # null: the engine's default
    created_at: datetime
    # The next occurrence after `lastScheduledFor`, else after `createdAt`; a one-off's is its `at`
    # until that occurrence is consumed, then its `retryAt`.
    next_run_at: datetime | None = None
    last_scheduled_for: datetime | None = None  # the last occurrence consumed
    running: TimerRunning | None = None
    last_success: TimerSuccess | None = None
    last_failure: TimerFailure | None = None
    # null until an environment on this timer's overflow lease is stopped at a run's end.
    last_forced_stop: TimerForcedStop | None
    # How many of a one-off's scheduled runs have failed or been skipped in a row, 1 to 4; null
    # when none has, and once a run of it succeeds.
    failed_runs: int | None
    retry_at: datetime | None  # when a one-off's pending retry is due; null when none is pending
    in_error: bool  # a one-off whose retries are used up


class CreatePromptRunRequest(CamelModel):
    """`POST /prompt-runs` — one prompt, run as a timer's run is, in the first available environment
    of the project `repo` names (`owner/Name`). No environment of that project needs to exist. An
    absent, null or empty `model` / `reasoningEffort` leaves the engine's own default. The
    controller applies the content rules — see `docs/api/controller-api.md` § Prompt runs.
    """

    repo: str
    prompt: str
    model: str | None = None
    reasoning_effort: str | None = None
    # An absolute http(s) URL the run's outcome is delivered to, best effort; absent or null: none.
    webhook_url: str | None = None


class PromptRunAccepted(CamelModel):
    """`POST /prompt-runs`'s answer, given at once while the run carries on."""

    run_id: str  # opaque and random, so it never repeats across controller restarts


class PromptRunOutcome(CamelModel):
    """The body a prompt run delivers to its `webhookUrl` once it has ended. Exactly one of
    `success` / `failure` is set: the record a timer's `lastSuccess` / `lastFailure` would hold for
    the same run, `scheduledFor` and `startedAt` both the moment the run was asked for."""

    run_id: str
    repo: str
    success: TimerSuccess | None = None
    failure: TimerFailure | None = None
    # The run's condensed log lines as the worker answered them; null when the run reached no
    # session or the log could not be read.
    log: list[str] | None = None

    @model_validator(mode="after")
    def _one_record(self) -> PromptRunOutcome:
        if (self.success is None) == (self.failure is None):
            raise ValueError("exactly one of success / failure must be set")
        return self


class TimerGone(CamelModel):
    """The fleet stream's timer departure frame (`event: timer-gone`): the timer behind `timerId`
    no longer exists. The whole payload, as `EnvironmentGone` is for an env."""

    timer_id: str


class UsageWindowName(StrEnum):
    """A usage window `GET /usage` reports, by the OAuth usage endpoint's own key."""

    five_hour = "five_hour"
    seven_day = "seven_day"


class UsageStaleReason(StrEnum):
    """Why a usage reading is stale: the outcome of the latest poll, which got no answer the
    controller can read."""

    no_reading_yet = "no-reading-yet"
    no_credential = "no-credential"
    token_expired = "token-expired"
    token_rejected = "token-rejected"
    rate_limited = "rate-limited"
    endpoint_error = "endpoint-error"


class UsageWindow(CamelModel):
    """One window of a usage reading: its share used, as a fraction (the endpoint's percent ÷ 100,
    unclamped), and when it resets, in UTC to the whole second."""

    window: UsageWindowName
    share: float
    resets_at: AwareDatetime


class UsageReading(CamelModel):
    """`GET /usage`'s `200`: the Claude subscription's usage as the controller's poll last read it.

    `takenAt` is when the endpoint answered the figures `windows` carries, `null` while this
    controller process has had no answer it can read. A stale reading keeps the last readable
    answer's `takenAt` and `windows`, and `staleReason` says why the latest poll read none; it is
    `null` exactly when the reading is fresh.

    `answer` is the endpoint's whole answer, a JSON object whose keys and values are opaque here:
    the last one that could be sent on, on a stale reading too, and `null` while there is none.
    `takenAt` does not date it."""

    taken_at: AwareDatetime | None
    stale: bool
    stale_reason: UsageStaleReason | None
    windows: list[UsageWindow]
    answer: dict[str, Any] | None

    @model_validator(mode="after")
    def _reason_iff_stale(self) -> UsageReading:
        if self.stale != (self.stale_reason is not None):
            raise ValueError("staleReason is set exactly when the reading is stale")
        return self
