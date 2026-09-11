"""Surface ① request/response models that are not the `Environment` itself:
create request, repo discovery, profiles, capacity, catalog, and the generic list envelope.
See docs/api/controller-api.md.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import Field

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
    repo: str  # "owner/Name" — the ONLY field (D027)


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
    over this API. A `static` client is chart-provisioned — an OpenBao leaf arriving as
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
    # Summed container limits over admission-counting envs with a live pod. Never null, and may
    # exceed allocatableMemory — the count cap is a deliberate overcommit (D066/D124).
    committed_memory: str
    # The admission gate's own slot count on `node` (D066) — never the length of `environments`: a
    # stopped, pod-less env is a row here that holds no slot.
    running_environments: int
    # The node's configured maxEnvironments. Null is "this node carries no entry", which the gate
    # refuses closed on (D140) — an absent cap, never an unlimited one.
    max_environments: int | None = None
    environments: list[CapacityEnvironment] = Field(default_factory=list)


class CatalogPortView(CamelModel):
    port: int
    type: PortType


class CatalogServiceView(CamelModel):
    name: str
    description: str
    ports: list[CatalogPortView] = Field(default_factory=list)


class CatalogToolchainView(CamelModel):
    """A service's three fields plus the two a toolchain alone carries: the ceiling its sidecar
    runs under and the home paths it already supplies, so a repo author can tell from the catalog
    what selecting the entry brings. `GET /catalog` is unauthenticated and D182's exclusion list
    governs credentials and internal layout — neither of these two is either.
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
    profiles: list[str] = Field(default_factory=list)
