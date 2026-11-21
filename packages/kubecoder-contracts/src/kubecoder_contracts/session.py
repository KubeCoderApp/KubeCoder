"""Session shapes — the per-env runtime-state registry plus the live session
list/op types served on surface ③ (worker) and proxied on surface ① (controller).
See docs/api/worker-api.md and docs/api/controller-api.md.

KubeCoder tracks **many** Claude sessions per env, all restored on the next boot.
The persisted ``runtime-state.json`` registry (``RuntimeState`` / ``SessionEntry``)
carries the restore-disambiguating ``status`` ({running, was-running}), the optional
``wasWorking`` restore-nudge evidence (slice 133) with its ``wasWorkingShell`` qualifier and the
``nudgeExclusion`` that keeps a background-shell nudge out of the environment's use (slice 243),
and the optional display fields a stopped env's rows are read from (slice 217: ``title`` plus the
transcript stat that dates it); the
live wire view (``SessionView``) reports the derived liveness ``state`` ({running, stopped}) — the
two are deliberately disjoint closed sets (D2): ``was-running`` must never surface on a
live list. The shared ``SessionView`` is reused by both the surface-③ list and the
localhost list/connect-info; its required ``title`` is the
worker-derived display label a session is named by (slice 126). The ops are mostly
path-parameterized and response-only, but the **create** op now carries a request input
(``SessionStartRequest``) — the launch-cwd-picker widening of the original response-only
stance (D104 amends D4), plus the optional ``initialPrompt`` first instruction the launched
session carries; the other ops stay path-parameterized.

Slice 075 adds a second **session kind** alongside the interactive tmux sessions: a
**headless** drive surface (create / send / response-stream / log / status / end). The
unified list and the cross-kind status snapshot now carry a **required** ``mode``
discriminator (``SessionMode`` — ``interactive | headless``); the queue-less headless
engine reports a ``HeadlessStatus`` status machine
(``starting | idle | busy | interrupting | ended | error``). The SSE response stream frames
three **flat** event payloads (not a discriminated union — the type is named by the SSE
``event:`` field, mirroring the ``AgentNotificationForward`` flat-projectable precedent):
``LogEvent`` per condensed line and ``MessageEvent`` per main-thread assistant message (slice
245), each with the on-disk byte ``offset`` reconnect cursor, then a terminal ``ResultEvent``
carrying the monotonic ``turn``. ``StatusSnapshot`` is the one flat
cross-kind status shape returned by create-headless and the unified get-status;
``SessionLogResponse`` is the condensed-lines-only head/tail read. The two input bodies
(``HeadlessCreateRequest`` / ``HeadlessSendRequest``) are parsed, never emitted. See
docs/api/worker-api.md + controller-api.md (surfaces ③ and ①).
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import Field

from ._base import CamelModel


class SessionRegistryStatus(StrEnum):
    """Persisted registry status — the restore disambiguator (D2)."""

    running = "running"
    was_running = "was-running"


class SessionState(StrEnum):
    """Live session liveness derived by the worker from registry ⨝ live tmux (D2)."""

    running = "running"
    stopped = "stopped"


class SessionMode(StrEnum):
    """The session-kind discriminator on the unified list + the cross-kind status snapshot.

    ``interactive`` is a tmux-backed Claude session; ``headless`` is a driven, queue-less
    engine session (slice 075). Required (never defaulted) on the wire — its natural default
    ``interactive`` is a non-Go-zero string, so a defaulted projection would trip the codegen
    non-Go-zero-default guard; both projections set it explicitly.
    """

    interactive = "interactive"
    headless = "headless"


class HeadlessStatus(StrEnum):
    """The queue-less headless engine's status machine (slice 075).

    ``starting`` → ``idle`` once the engine is ready; a ``send`` flips ``idle`` → ``busy``
    synchronously (a second send while ``busy`` is a 409 ``session-busy``, never enqueued, unless
    it sets ``mid_turn`` and joins the turn in flight);
    ``interrupting`` is the transient teardown of an in-flight turn back to ``idle``;
    ``ended`` is a cleanly finished engine and ``error`` a failed one.
    """

    starting = "starting"
    idle = "idle"
    busy = "busy"
    interrupting = "interrupting"
    ended = "ended"
    error = "error"


class NudgeExclusion(CamelModel):
    """A registry row's exclusion of a background-shell restore nudge from the environment's use.

    ``lastUsedAt`` is the newest use the session had before the excluded nudge: what the session
    contributes to the environment's use while the exclusion holds. Null when that use is unknown,
    in which case the session contributes none.
    """

    last_used_at: datetime | None = None


class SessionEntry(CamelModel):
    """One persisted registry row (the worker owns the file path + IO).

    ``wasWorking`` is the restore-nudge evidence (slice 133): true when the session was
    still working at the moment the pod went down. It names the evidence, not the
    consequence — the restore applies a second condition before it actually nudges. It is
    optional because absence is a real value rather than a compatibility concession — a row
    written before the field existed and a row whose evidence could not be established both
    read as "was not working", which is what makes every failure mode degrade to *no* nudge
    instead of a false one. Worker-internal like ``status`` itself: never projected onto
    ``SessionView`` or any other northbound shape.

    ``nudgeQueued`` is the session's own request for a nudge at the next boot (slice 200),
    set ahead of a restart it expects to cause. It is optional on the same terms as
    ``wasWorking``: absent means no nudge is queued, so a row written before the field
    existed degrades to no nudge. The boot restore consumes and clears both; it is
    worker-internal and never projected northbound either.

    ``title`` is the row's derived display label (slice 217) — the durable copy of what the live
    ``SessionView.title`` carries, and unlike the two evidence fields it *is* read north of the
    registry: it is what a stopped env's rows are titled by. Optional on the same terms —
    absent means no title has been established, and the reader falls back to ``name``, the
    worker's own never-empty rule — so a row written before the field existed reads as
    name-titled until the worker rewrites it.

    ``transcriptMtime`` / ``transcriptSize`` are the transcript file's modification time and byte
    size as of the derivation this row's ``title`` came out of — the same pair the worker's
    in-memory title memo is keyed on, so a stored title can be told stale against a stat alone
    rather than by re-parsing a transcript that has no size bound. They date the derivation, not
    the title, so they are meaningful beside an absent ``title`` too: a derivation that resolved
    no label is still a derivation, and re-running it at the same stat resolves no label again.
    Absent means the row cannot be qualified and is re-derived. Worker-internal like the evidence
    fields: never projected northbound.

    ``wasWorkingShell`` qualifies a true ``wasWorking`` (slice 243): true when the evidence was a
    finished turn with a background shell still running, false when it was a turn in flight. Absent
    reads as a turn in flight, so a verdict written before the field existed, or by a worker that
    could not tell the two apart, counts like the work it resumes.

    ``nudgeExclusion`` is present while a restore nudge for a background shell is kept out of the
    environment's use (slice 243), from that nudge until the session's next turn of its own. Absent
    means no exclusion is in effect. Both are worker-internal like the evidence fields: never
    projected northbound.
    """

    name: str  # stable key: claude, claude-2, …
    session_id: str
    cwd: str
    last_activity_at: datetime
    status: SessionRegistryStatus
    was_working: bool | None = None  # restore-nudge evidence; absent ⇒ was not working
    nudge_queued: bool | None = None  # self-queued nudge; absent ⇒ no nudge queued
    title: str | None = None  # derived display label; absent ⇒ the reader falls back to `name`
    transcript_mtime: datetime | None = None  # the transcript stat `title` was derived at …
    transcript_size: int | None = None  # … both absent ⇒ the title cannot be told fresh
    was_working_shell: bool | None = None  # evidence was a background shell; absent ⇒ a turn
    nudge_exclusion: NudgeExclusion | None = None  # absent ⇒ no exclusion in effect


class RuntimeState(CamelModel):
    """The whole ``runtime-state.json`` file shape (D-C)."""

    sessions: list[SessionEntry] = Field(default_factory=list)


class SessionView(CamelModel):
    """The live wire view shared by the surface-③ list + the localhost list (D3).

    The list is unified across both session kinds (slice 075): every entry carries a
    **required** ``mode`` discriminator (``SessionMode``) that both the tmux projection and
    the headless projection set explicitly.

    ``title`` is the worker-derived display label (slice 126). It is required and never empty,
    so a consumer renders it verbatim; the worker owns what it resolves to.

    ``session_id`` mirrors ``StatusSnapshot.session_id`` exactly, so the conversation is readable
    from the list path as well as the status path (slice 215): headless-only, and the conversation
    the session is bound to — the ``resume`` id when one was given, else empty until the first turn
    mints one. It rides **beside** the handle and never replaces it: ``name`` stays the id every
    caller passes back.

    ``working`` says whether the session is working right now — one verdict for both kinds, taken
    when the list is served. A producer with no live worker to ask reports it not working.
    """

    name: str
    title: str  # required display label (slice 126); the worker derives it, never empty
    state: SessionState
    mode: SessionMode  # required kind discriminator (slice 075); both projections set it
    cwd: str
    last_activity_at: datetime
    working: bool
    session_id: str | None = None  # headless-only: the conversation the session is bound to


class SessionListResponse(CamelModel):
    """Concrete (non-generic) list envelope — generics do not project to Go."""

    sessions: list[SessionView] = Field(default_factory=list)


class SessionOpResult(CamelModel):
    """The result of ``start`` — the affected session's identity (D4)."""

    name: str
    state: SessionState
    session_id: str


class SessionStartRequest(CamelModel):
    """The optional create-op input — the operator's chosen launch cwd (D104 amends D4) and the
    optional first instruction the launched session carries.

    ``cwd`` is a ``/work``-relative or absolute path the worker resolves through its single
    rule (D091) and records as the session's cwd (D081). Absent ⇒ today's cwd-less behaviour
    (launch in the env's configured cwd).

    ``initial_prompt`` is a one-shot instruction the worker hands the launched process as the
    session's first user turn. Absent ⇒ the session comes up with no first turn. It is **not**
    a channel to a running session: it is consumed at launch, never recorded on the session and
    never replayed by a resume or a boot restore.

    ``cwd`` and ``initialPrompt`` ONLY — the worker-local localhost create body's
    ``suppressEmit`` is localhost-only and is rejected here by ``extra="forbid"``.
    """

    cwd: str | None = None
    initial_prompt: str | None = None


class SessionCwdsResponse(CamelModel):
    """The launch-cwd candidates plus the env's configured folder — ``/work``-relative (D087).

    Each ``cwds`` entry is a candidate launch directory in the D087 display form (e.g.
    ``DesignAssistant``, ``DesignAssistant/docs``). ``configured_cwd`` is the cwd a **cwd-less**
    start resolves to — the worker's own ``config.LaunchCwd()`` — rendered through that same display
    rule, so a consumer compares it against ``cwds`` as a plain string and offers it beside them.
    One response answers both the render and the compare. Returned by the worker's surface-③ +
    localhost candidate endpoints and proxied by the controller on surface ①.
    """

    cwds: list[str] = Field(default_factory=list)
    # Required, no default: every env resolves a launch cwd, and a defaulted "" would read as a
    # folder that is not among the candidates — the picker would offer an empty row rather than
    # fail. It is also the presence the Go projection delivers only for a required field.
    configured_cwd: str


class StatusSnapshot(CamelModel):
    """The one flat cross-kind status snapshot (slice 075) — worker output.

    Returned by ``POST /sessions/headless`` (create, with the assigned name and the initial
    ``starting`` → ``idle`` status) and by the unified ``GET /sessions/{name}`` (both kinds).
    One **flat** model, not a union: unions do not project to Go (the codegen
    ``collapse_nullables`` raises on ``anyOf`` arity). ``name``,
    ``title``, ``mode``, ``cwd``, ``last_activity_at`` are present for both kinds (parity with
    ``SessionView`` so the status render has real fields); ``attached`` is interactive-only (a
    tmux client is attached) and ``status`` / ``turn`` / ``session_id`` / ``agent`` / ``model``
    are headless-only. Every kind-specific field is optional and defaults to ``None`` (a
    Go-zero nil pointer — never a non-Go-zero default, per the codegen guard).

    ``session_id`` is the conversation the session is bound to — the ``resume`` id when one was
    given, else empty until the first turn mints one (slice 215). ``SessionView`` carries the same
    field with the same meaning, so the status path and the list path can never disagree about it.
    """

    name: str
    title: str  # required display label (slice 126); the worker derives it, never empty
    mode: SessionMode
    cwd: str
    last_activity_at: datetime
    attached: bool | None = None  # interactive-only: a tmux client is attached
    status: HeadlessStatus | None = None  # headless-only: the engine status machine
    turn: int | None = None  # headless-only: the monotonic turn number
    session_id: str | None = None  # headless-only: the conversation the session is bound to
    agent: str | None = None  # headless-only: the launched agent
    model: str | None = None  # headless-only: the launched model


class HeadlessCreateRequest(CamelModel):
    """The create-headless request body (slice 075) — worker input, all fields optional.

    ``cwd`` is a ``/work``-relative or absolute launch path the worker resolves through its
    single rule (D091); ``resume`` is a prior ``sessionId`` to resume; ``agent`` / ``model`` /
    ``reasoning_effort`` select the driven agent's parameters (``reasoning_effort`` → the
    ``claude`` reasoning-effort flag). ``env`` is an ordered list of already-validated
    ``NAME=VALUE`` strings passed through to the spawned ``claude`` process environment (slice
    079) — it maps 1:1 to the ``os.Environ()`` form, so order and duplicate names are preserved;
    the CLI validates each token before the request, so downstream code trusts the shape.

    ``disable_slash_commands`` / ``strict_mcp_config`` / ``mcp_config`` carry the same-named
    ``claude`` flags into the spawned argv (slice 179). The two booleans are ``False``-defaulted
    rather than optional: ``False`` means "do not pass the flag". ``mcp_config`` is an ordered list
    of ``--mcp-config`` values, each a path or inline JSON — never comma-split, order and
    duplicates preserved, and unvalidated anywhere below ``claude`` itself.

    ``enable_cross_session_messaging`` is the same shape with the opposite polarity (slice 194):
    ``False`` — the default, and what an absent field means — leaves the protection ON, and the
    worker passes ``claude``'s refusing cross-session settings on every turn of the session, so an
    idle headless session cannot be handed an unsolicited turn by a peer. ``True`` suppresses that
    payload, restoring Claude Code's own peer messaging.

    ``sandbox`` / ``sandbox_writable_dirs`` / ``sandbox_read_only_cwd`` box the session (slice
    249): every turn's ``claude`` runs in a user and mount namespace the worker builds, in which
    every mount but ``/proc``, ``/sys`` and ``/dev`` is read-only outside the write scope — the
    cwd, each ``sandbox_writable_dirs`` entry, ``$HOME`` and ``/tmp``. ``sandbox_writable_dirs``
    is an ordered list of absolute paths to existing directories in the dev container, order and
    duplicates preserved and unvalidated here — the worker refuses the create naming a bad entry.
    ``sandbox_read_only_cwd`` takes the cwd out of the scope. A non-empty
    ``sandbox_writable_dirs`` or a true ``sandbox_read_only_cwd`` implies ``sandbox``; ``sandbox``
    alone keeps the cwd writable and everything else outside the scope read-only.

    ``disable_fleet_admin`` gives up the environment's fleet tools for the session (slice 249): the
    worker prepends no fleet ``--mcp-config`` registration and strips the fleet credential from the
    spawned ``claude`` environment. It does not imply ``sandbox``, and on an environment without
    the ``fleetAdmin`` capability it changes nothing. Every one of the four is
    ``False``/``[]``-defaulted, and each non-default value only narrows what the session can reach.

    An absent ``cwd`` launches in the env's configured cwd; an absent ``agent`` / ``model`` /
    ``reasoning_effort`` passes no flag, so ``claude``'s own configuration decides; an
    absent/empty ``env`` adds no pass-through vars, an absent/empty ``mcp_config`` adds no
    ``--mcp-config`` flags, and absent sandbox knobs run the session unboxed.
    """

    cwd: str | None = None
    resume: str | None = None  # a prior sessionId to resume
    agent: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None  # → reasoningEffort; the claude reasoning-effort flag
    env: list[str] = Field(default_factory=list)  # ordered NAME=VALUE pass-through vars
    disable_slash_commands: bool = False  # → disableSlashCommands; pass claude's flag when true
    strict_mcp_config: bool = False  # → strictMcpConfig; pass claude's flag when true
    mcp_config: list[str] = Field(default_factory=list)  # ordered --mcp-config path/inline values
    enable_cross_session_messaging: bool = False  # → enableCrossSessionMessaging; absent ⇒ refused
    sandbox: bool = False  # box the session in a kernel-enforced write scope
    sandbox_writable_dirs: list[str] = Field(default_factory=list)  # → sandboxWritableDirs
    sandbox_read_only_cwd: bool = False  # → sandboxReadOnlyCwd; the cwd leaves the write scope
    disable_fleet_admin: bool = False  # → disableFleetAdmin; no fleet tools, no fleet credential


class HeadlessSendRequest(CamelModel):
    """The send-a-turn request body (slice 075) — worker input.

    ``message`` is the prompt text, delivered to the engine as one stream-json user envelope. A
    send to an ``idle`` or ``error`` session flips it ``busy`` synchronously, starting a turn, and
    returns ``202`` with no body. ``mid_turn`` decides a send to a ``busy`` session: ``False`` —
    the default, and what an absent field means — is a ``409 session-busy`` (never enqueued);
    ``True`` takes the message into the turn in flight as its user's own, ``202``, until that turn
    has decided it is over, and is a ``409 session-busy`` after. Either send to an
    ``interrupting`` session is a ``409 session-busy``.
    """

    message: str
    mid_turn: bool = False  # → midTurn; a busy session takes the message into its turn in flight


class LogEvent(CamelModel):
    """One condensed-log SSE event (slice 075) — the ``data:`` payload for ``event: log``.

    Emitted **unconditionally** on the response stream. ``line`` is one condensed log line;
    ``offset`` is the on-disk condensed-log file **byte offset after that line** — a
    reconnecting client passes its last-seen ``offset`` to resume exactly. A flat contract
    model (not a union member); the SSE ``event:`` field names the type.
    """

    line: str
    offset: int  # the on-disk condensed-log byte offset AFTER this line (the reconnect cursor)


class MessageEvent(CamelModel):
    """One main-thread assistant message SSE event (slice 245) — the ``data:`` payload for
    ``event: message``.

    ``text`` is one assistant message's text whole — every text block it carries, never split
    across frames; sub-agents' messages get no frame. ``final`` is true when that text is one of
    the turn's results (the text the terminal ``ResultEvent.result`` joins), false otherwise; a
    turn can carry several ``final`` messages, and only the ``ResultEvent`` ends it. ``turn`` is
    the number the turn's ``ResultEvent.turn`` carries. ``offset`` is the on-disk condensed-log
    byte offset after the message's line — the same reconnect cursor as ``LogEvent.offset``. A
    flat contract model (not a union member); the SSE ``event:`` field names the type.
    """

    text: str
    final: bool
    turn: int  # equals the turn's ResultEvent.turn
    offset: int  # the on-disk condensed-log byte offset AFTER this message's line


class ResultEvent(CamelModel):
    """The terminal turn-result SSE event (slice 075) — the ``data:`` payload for
    ``event: result``.

    Ends an unbounded response stream. ``turn`` is the monotonic turn number (output-side
    freshness); ``result`` is the turn's whole text — every result the turn produced, in
    order, blank-line separated, less the worker's own system interactions with the session
    (a result the worker knows answers its nudge about background tasks left running, and any
    whole-text ``WAITING`` once a nudge has been written) — and ``is_error`` /
    ``interrupted`` are the terminal-condition flags. All three are optional and default to
    ``None`` (a Go-zero nil).
    """

    turn: int  # monotonic; output-side freshness
    result: str | None = None
    is_error: bool | None = None  # → isError
    interrupted: bool | None = None


class SessionLogResponse(CamelModel):
    """The condensed-log head/tail read (slice 075) — worker output for ``GET .../log``.

    ``lines`` is an ordered list of condensed log-line strings — **condensed lines only, no
    raw-JSON option**. The head/tail read for the MCP ``get_log`` tool; no ``totalLines``
    cursor (reconnect uses the ``LogEvent.offset`` instead).
    """

    lines: list[str] = Field(default_factory=list)
