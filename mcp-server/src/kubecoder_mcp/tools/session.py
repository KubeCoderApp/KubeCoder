"""Session MCP tools (CT-08..CT-18) — the shared session lifecycle + the headless drive surface.

Thin clients of the **existing** surface-① session + headless-drive endpoints (slice 075) — this
family adds **no** controller/worker surface. It is **layered** (`slice.md:127-141`):

- **Shared lifecycle** (both kinds): ``start_session`` (interactive) / ``start_headless_session``
  (headless) — **two verbs, not a boolean** — ``list_sessions`` / ``get_session`` / ``end_session``.
  ``start_session`` alone takes ``initial_prompt?``, the launched session's first user turn: an
  interactive session takes no *later* message from here (the drive tools are headless-only), so
  the seed is the one way to give one work. A headless client needs none — it creates, then sends.
- **Headless-only drive** (error on an interactive session — CT-17): ``send_session_message`` /
  ``get_session_response`` (the long-poll delivery path) / ``get_session_log`` (condensed only) /
  ``interrupt_session``.

Every tool carries the explicit ``env`` (CT-20). Delivery is **polling only** — there is no
notification/push tool (CT-18). Reach sessions **only** via surface ① (CT-19).

**Identity (M1).** The MCP ``session_id`` **is** the ① session ``name`` (the stable ``claude`` /
``claude-2`` key, not a Claude UUID): every returned handle is the ① ``name`` and every incoming
``session_id`` is sent as the ① ``{name}`` path param. ``start_session`` returns
``SessionOpResult.name`` (never its interactive-UUID ``session_id`` field);
``start_headless_session`` returns the create ``StatusSnapshot.name`` (never its ``session_id``,
which is the conversation the session is bound to — the ``resume`` id when one was given, else empty
until the first turn mints one); each ``list_sessions`` entry's ``session_id`` is the view's
``name``.

**The conversation id (slice 215).** ``list_sessions``, ``get_session`` and every
``get_session_response`` reply carry that conversation as ``conversation_id``, **beside** the handle
and never in place of it; the reply's lets a driver that only sends and polls hold it without an
extra call. It is headless-only and absent until the session's first turn mints one, unless the
create passed ``resume``, which binds it from create. ``start_headless_session`` takes it back as
``resume`` to carry a conversation on — the transcripts it resumes live on the env's persistent
home, so a conversation outlives the pod that ran it, while the headless registry does not (D149).
A ``/clear`` re-mints the id, which is why it is readable at any time rather than once at create.

**The conversation guard (slice 215).** Every handle-taking tool takes an optional
``expect_conversation_id`` — the conversation the caller believes the handle names. It is checked
against the session holding that name *now*, and the call is refused having done nothing when the
two differ, including when the session holds no conversation yet. That is the stale-handle answer:
the headless registry does not survive a pod restart (D149), so a recycled name can otherwise
address a stranger silently. The guard is **opt-in** — a call that passes none behaves exactly as
one made before it existed.

**Status / mode bridge (M1).** ``mode`` comes straight from ``SessionView.mode`` /
``StatusSnapshot.mode``. ``status`` in ``list_sessions`` is the **coarse** ``SessionView.state``
(``running | stopped`` — the fine enum is not carried on the unified list). ``status`` in
``get_session`` is the fine ``HeadlessStatus`` for a **headless** session and — because
``StatusSnapshot.status`` is ``None`` for an **interactive** one (the fine enum is a headless
concept) — the coarse ``running`` for an interactive session, whether or not it is still live
(never the raw ``None``).

**The launch project (`project?`).** The 075 ① shapes carry ``cwd`` but **no** launch-project field,
and reconstructing it from ``cwd`` is lossy (a cwd may be a sub-path of a component, or shared), so
``project`` is **omitted** from the session outputs — the operator's ``project?`` is optional and
its absence is honest, not a fabricated ``null``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field

from kubecoder_contracts import MessageEvent, SessionMode, SessionState, StatusSnapshot

from ..context import AdapterContext
from ..controller_client import ControllerClient, ControllerError
from ..waits import WAIT_MS_DEFAULT, WAIT_MS_MAX, WAIT_SIZING, clamp_wait_ms
from .environment import Env
from .errors import Hints, call_controller

# `get_session_response` takes its long-poll budget from the adapter's shared wait budget
# (`waits.py`): a **large** default, so one call holds the ① response stream open for the whole turn
# and a headless client burns as few round-trips / tokens as possible, and the same 60-minute cap
# every held call on this surface takes. The worker's 20s heartbeats keep the stream alive under the
# adapter's 60s streaming read timeout with no total ceiling, so the transport bounds nothing here —
# the cap is the surface's one budget, not a limit of this stream (unlike the 10s-capped
# `get_session` wake-on-idle, which the worker caps). A caller that wants to stay responsive passes
# a small `wait_ms` explicitly.


# --- reusable arg annotations ----------------------------------------------------------

SessionId = Annotated[
    str,
    Field(
        description="The session handle — the stable ① session name (e.g. `claude`, `claude-2`) "
        "returned by start_session / start_headless_session and carried as each list_sessions "
        "entry's `session_id`."
    ),
]
ExpectConversationId = Annotated[
    str | None,
    Field(
        description="Optional conversation guard — the `conversation_id` you last read for this "
        "session. The call is refused, having done nothing, when the handle now names a different "
        "conversation, or one that has no conversation yet. Pass it whenever you are holding a "
        "handle across time: a pod restart empties the session registry and the recycled name goes "
        "to whichever session is created next, so an old handle can otherwise address a stranger "
        "silently. A `/clear` in the session re-mints its id too, so a refusal can mean the "
        "conversation moved rather than the handle — re-read `conversation_id` either way. "
        "Absent ⇒ no check."
    ),
]
StartProject = Annotated[
    str | None,
    Field(
        description="Optional project to launch in — a `list_projects` `project` name, resolved to "
        "its cwd. Absent ⇒ the env's root. Mutually exclusive with `cwd`."
    ),
]
StartCwd = Annotated[
    str | None,
    Field(
        description="Optional explicit `/work`-relative or absolute launch directory. Mutually "
        "exclusive with `project`."
    ),
]
StartResume = Annotated[
    str | None,
    Field(
        description="Optional Claude conversation to resume — a `conversation_id` read from "
        "`get_session`, `list_sessions` or a `get_session_response` reply. The new session picks "
        "that conversation up with its history intact instead of starting fresh, which is how work "
        "is carried across a pod restart: the transcript lives on the env's persistent home, but "
        "the session registry does not survive the restart. Absent ⇒ a fresh conversation."
    ),
]
StartAgent = Annotated[
    str | None,
    Field(
        description="Optional agent for the headless session to drive. Absent ⇒ none is passed, "
        "and Claude's own configuration in the environment decides."
    ),
]
StartModel = Annotated[
    str | None,
    Field(
        description="Optional model for the headless session to drive. Absent ⇒ none is passed, "
        "and Claude's own configuration in the environment decides."
    ),
]
StartReasoningEffort = Annotated[
    str | None,
    Field(
        description="Optional reasoning-effort level for the headless session. Absent ⇒ none is "
        "passed, and Claude's own configuration in the environment decides."
    ),
]
StartEnvVars = Annotated[
    list[str] | None,
    Field(
        description="Optional environment variables for the spawned `claude` process — an "
        "ordered list of `NAME=VALUE` strings, merged onto the process environment with these "
        "winning (order and duplicate names preserved). A malformed token, or a NAME beginning "
        "with `KUBECODER_` (the environment's own variable namespace), is refused. It is named "
        "`env_vars` because `env` is the environment id. A headless session backgrounds nothing "
        "unless `CLAUDE_AUTO_BACKGROUND_TASKS` is set in its environment, and KubeCoder sets it "
        "nowhere: pass it here when the session you drive needs it. Absent ⇒ no pass-through "
        "variables."
    ),
]
StartSandbox = Annotated[
    bool,
    Field(
        description="Box the headless session: every turn runs `claude` with every mount "
        "read-only except its write scope — the launch directory, `$HOME`, `/tmp` and each "
        "`sandbox_writable_dirs` entry — enforced by the kernel, `cexec` included. Refused when "
        "the environment's pod was composed without the deployment's sandbox profile. "
        "Implied by the other two sandbox knobs. Default false ⇒ unboxed."
    ),
]
StartSandboxWritableDirs = Annotated[
    list[str] | None,
    Field(
        description="Optional directories the boxed session may also write — each an absolute "
        "path to an existing directory in the environment. The start is refused, naming the "
        "entry, when one is not. Implies `sandbox`. Absent ⇒ none beyond the launch directory, "
        "`$HOME` and `/tmp`."
    ),
]
StartSandboxReadOnlyCwd = Annotated[
    bool,
    Field(
        description="Take the launch directory out of the boxed session's write scope, so it is "
        "read-only to every tool (a `sandbox_writable_dirs` entry inside it stays writable). "
        "Implies `sandbox`. Default false ⇒ the launch directory is writable."
    ),
]
StartDisableFleetAdmin = Annotated[
    bool,
    Field(
        description="Give up the environment's fleet tools for this session: its `claude` gets "
        "neither their registration nor their credential. Needs no sandbox profile; on an "
        "environment without the fleet tools it changes nothing. Default false ⇒ the session "
        "keeps whatever the environment grants."
    ),
]
StartInitialPrompt = Annotated[
    str | None,
    Field(
        description="Optional first instruction for the session — the worker hands it to Claude at "
        "launch as the session's opening user turn, so the session comes up already working on it. "
        "Use it to dispatch work the operator then follows from Telegram, instead of leaving a "
        "started session idle until someone types the first message. One-shot: it is consumed at "
        "launch and never replayed, and there is no follow-up channel — an interactive session "
        "takes no further messages from this adapter. Absent ⇒ no first turn."
    ),
]


# --- tool output shapes (the adapter's own small models) -------------------------------


class StartResult(BaseModel):
    """The start verbs' handle — the ① session ``name`` (M1)."""

    session_id: str


class SessionInfo(BaseModel):
    """A ``list_sessions`` entry / a ``get_session`` view. ``project`` is intentionally omitted (the
    075 ① shapes carry no launch-project field).

    ``title`` is the worker-derived display label, required and never empty on ① (slice 126), so
    both construction sites pass it through verbatim and neither re-derives a fallback.

    ``conversation_id`` is the Claude conversation the session is bound to (slice 215) — headless
    only, and ``None`` until the session's first turn mints one unless the create passed ``resume``.
    It rides beside ``session_id``, which stays the ① handle (M1)."""

    session_id: str
    conversation_id: str | None
    title: str
    cwd: str
    status: str
    mode: str


class HeadlessStartResult(BaseModel):
    """``start_headless_session``'s reply: the handle (M1) and the agent and model the session was
    launched with — the values the create passed, ``None`` for one it did not pass, which leaves the
    choice to Claude's own configuration in the environment."""

    session_id: str
    agent: str | None
    model: str | None


class SessionDetail(SessionInfo):
    """``get_session``'s reply: the ``list_sessions`` row plus the rest of the status snapshot.
    ``attached`` is interactive-only; ``turn``, ``agent`` and ``model`` are headless-only, ``None``
    on the other kind — ``agent`` / ``model`` are the launch values ``start_headless_session``
    reports."""

    last_activity_at: datetime
    attached: bool | None
    turn: int | None
    agent: str | None
    model: str | None


class SessionResponse(BaseModel):
    """The ``get_session_response`` outcome. ``state`` ∈ ``running | done | error | interrupted``;
    ``running`` = the bounded wait expired (or the stream ended) with no terminal result, so
    re-poll, and ``turn`` is ``None``. ``text`` is the turn's messages so far, sections joined by
    :data:`MESSAGE_SEPARATOR` — ``None`` when there are none. ``conversation_id`` is the
    ``SessionInfo`` field as it stands when the reply is made, ``None`` while the session is bound
    to none."""

    turn: int | None
    state: str
    text: str | None
    conversation_id: str | None


class SessionLog(BaseModel):
    """The ``get_session_log`` read — the condensed lines joined into one text blob."""

    text: str


# --- helpers ---------------------------------------------------------------------------


def _snapshot_status(snapshot: StatusSnapshot) -> str:
    """Derive the operator's ``status`` from a status snapshot. Headless ⇒ the fine
    ``HeadlessStatus`` enum verbatim; interactive ⇒ ``StatusSnapshot.status`` is ``None`` (the fine
    enum is headless-only), so report the coarse ``running``. That is a claim about the session
    being TRACKED, not about it being live: the worker returns a snapshot for any tracked name and
    gates on no tmux liveness. Never emit the raw ``None``."""
    if snapshot.status is not None:
        return snapshot.status.value
    return SessionState.running.value


async def _resolve_cwd(
    controller: ControllerClient, env: str, project: str | None, cwd: str | None
) -> str | None:
    """Collapse the start verbs' ``project?`` / ``cwd?`` into the one ① ``cwd`` (M2). The ① start
    bodies accept only ``cwd``, so:

    1. **Neither** ⇒ ``None`` (no ① ``cwd`` ⇒ the worker launches in the env's configured cwd = the
       env root — "missing → root" without synthesising a literal ``root`` path).
    2. **``cwd`` only** ⇒ passed verbatim (the worker resolves it, D091).
    3. **``project`` only** ⇒ resolved against the env's project list: exactly one match ⇒ its cwd;
       none ⇒ unknown-project error; more than one (a name shared across the env's repos — notably
       ``root`` under a multi-repo env) ⇒ a disambiguation error asking for an explicit ``cwd``.
    4. **Both** ⇒ an ambiguity error (both designate the launch directory)."""
    if project is not None and cwd is not None:
        raise ToolError(
            "pass either `project` or `cwd`, not both — they both designate the launch directory."
        )
    if cwd is not None:
        return cwd
    if project is None:
        return None
    response = await call_controller(controller.list_projects(env))
    matches = [view for view in response.projects if view.project == project]
    if not matches:
        raise ToolError(
            f"unknown project '{project}' in env '{env}'. Call list_projects to see the available "
            "projects, or pass an explicit `cwd`."
        )
    if len(matches) > 1:
        raise ToolError(
            f"project '{project}' is ambiguous in env '{env}' — {len(matches)} components share "
            "that name across the env's repos (notably `root` under a multi-repo env). Pass an "
            "explicit `cwd` to choose the launch directory."
        )
    return matches[0].cwd


def _assert_conversation(env: str, snapshot: StatusSnapshot, expected: str | None) -> None:
    """Refuse a call whose handle no longer names the conversation the caller meant (slice 215).

    Opt-in: ``expected is None`` ⇒ no check. A session bound to **no** conversation fails the
    assertion, which is the guard's point rather than a gap in it — after a pod restart the headless
    registry is empty (D149) and the recycled lowest-free name goes to whichever session is created
    next, whose id stays empty until its first turn unless the create resumed one.

    The message carries the ``conversation-mismatch`` slug so a calling agent can tell this refusal
    apart from the ① ``404`` a handle that names nothing at all gets (``docs/error-mapping.md``)."""
    if expected is None:
        return
    current = snapshot.session_id
    if current == expected:
        return
    held = f"is bound to conversation '{current}'" if current else "has no conversation yet"
    raise ToolError(
        f"adapter refused the request [conversation-mismatch]: session '{snapshot.name}' in env "
        f"'{env}' {held}, not the '{expected}' you expected — nothing was done. Either the handle "
        "is stale and now names a different session (a pod restart drops the headless registry and "
        "the name is recycled onto the next session created), or a `/clear` re-minted this "
        "session's conversation id. Re-read `conversation_id` with get_session or list_sessions, "
        "or pick your own conversation back up with start_headless_session(resume=...)."
    )


# What a driver does next when one of the drive tools is refused: the shared gate's two answers for
# an environment that restarts under the session, and the send's busy signal.
DRIVE_HINTS: Hints = {
    "worker-unreachable": "The environment's pod is away, as it is during a restart: call this "
    "again.",
    "conflict": "The environment is not running. Wait for it with `get_environment` and "
    "`wait: settled`. If that answers `error` or `stopped`, it did not come back: report that "
    "instead of retrying. Otherwise this session went with the old pod: carry its conversation on "
    'with `start_headless_session(resume=<conversation_id>)` and send it "continue".',
    "session-busy": "That session is mid-turn and the environment is fine: collect the turn with "
    "`get_session_response` before sending again. A send without `mid_turn` is refused while any "
    "turn is in flight, and `mid_turn: true` adds the message to a running turn instead. A send "
    "with it is refused only while the turn is ending or being interrupted, when it takes no "
    "more.",
}


RESERVED_ENV_PREFIX = "KUBECODER_"


def _validated_env_vars(env_vars: list[str] | None) -> list[str]:
    """Apply the in-pod CLI's two ``-e/--env`` rules to the fleet pass-through: a token is
    ``NAME=VALUE`` with a non-empty NAME (the VALUE may be empty and may itself contain ``=``), and
    NAME does not begin with ``KUBECODER_``, the environment's own variable namespace. The contract
    calls the field already-validated (``HeadlessCreateRequest.env``) and the worker's create route
    checks the prefix alone, accepting a malformed token that the spawn then drops silently.
    Refused before the ① call, naming the token."""
    if not env_vars:
        return []
    for token in env_vars:
        name, separator, _ = token.partition("=")
        if not separator or not name:
            raise ToolError(
                f"invalid env_vars entry '{token}': want NAME=VALUE with a non-empty NAME."
            )
        if name.startswith(RESERVED_ENV_PREFIX):
            raise ToolError(
                f"invalid env_vars entry '{token}': NAME must not begin with "
                f"{RESERVED_ENV_PREFIX} (reserved for the environment's own variables)."
            )
    return list(env_vars)


async def _require_headless(
    controller: ControllerClient, env: str, session_id: str, expect_conversation_id: str | None
) -> StatusSnapshot:
    """Guard the headless-only drive tools (CT-17): look the session's kind up via its status
    snapshot and reject an **interactive** session with a clean tool error rather than forwarding a
    doomed drive call. The one snapshot answers the caller's optional conversation assertion too,
    checked **first**: an interactive session under a handle the caller expected to name its own
    headless conversation is the stale-handle case, not a wrong-kind mistake. Returns the
    snapshot."""
    snapshot = await call_controller(
        controller.get_session_status(env, session_id, None), DRIVE_HINTS
    )
    _assert_conversation(env, snapshot, expect_conversation_id)
    if snapshot.mode != SessionMode.headless:
        raise ToolError(
            f"session '{session_id}' in env '{env}' is an interactive session — the drive tools "
            "(send_session_message / get_session_response / get_session_log / interrupt_session) "
            "are headless-only. Use start_headless_session to create a driveable session."
        )
    return snapshot


async def _conversation_after_read(
    controller: ControllerClient, env: str, session_id: str, before: StatusSnapshot
) -> str | None:
    """The conversation ``session_id`` is bound to once its response stream has been read. The
    guard's snapshot is too early for that: a fresh session's first turn mints its id only as the
    turn's output arrives, and a ``/clear`` re-mints it mid-stream. So the status is read again;
    when that read fails, the guard snapshot's id stands, because the reply carries the turn's text
    and a failed lookup must not cost the caller that."""
    try:
        snapshot = await controller.get_session_status(env, session_id, None)
    except ControllerError:
        return before.session_id
    return snapshot.session_id


# Joins the sections of get_session_response's `text`. The worker's own reply join — the result
# frame's text, `kc session send`'s stdout — is a bare blank line (RESULT_JOIN).
MESSAGE_SEPARATOR = "\n\n---\n\n"
RESULT_JOIN = "\n\n"


def _turn_text(messages: tuple[MessageEvent, ...], turn: int, result: str | None) -> str | None:
    """``turn``'s messages in stream order, joined by :data:`MESSAGE_SEPARATOR`. A ``result`` text
    that is not its ``final`` messages' worker join — text the worker wrote itself, such as why a
    turn ended with no result — closes the text as a section of its own."""
    sections = [message.text for message in messages if message.turn == turn]
    finals = [message.text for message in messages if message.turn == turn and message.final]
    if result and result != RESULT_JOIN.join(finals):
        sections.append(result)
    return MESSAGE_SEPARATOR.join(sections) or None


def register_session_tools(mcp: FastMCP, context: AdapterContext) -> None:
    """Register the session tool family onto ``mcp``. The buffered lifecycle + drive ops ride the
    default controller client; ``get_session_response`` alone rides the dedicated streaming client
    (``sessions_stream_controller``) for its long-poll."""
    controller = context.controller
    stream_controller = context.sessions_stream_controller

    # --- shared lifecycle ---

    @mcp.tool()
    async def start_session(
        env: Env,
        project: StartProject = None,
        cwd: StartCwd = None,
        initial_prompt: StartInitialPrompt = None,
    ) -> StartResult:
        """Launch an **interactive** Claude session in a dev environment (the Telegram-drivable
        one). Give `project` (a list_projects name → its cwd) OR `cwd` to pick the launch directory,
        or neither for the env's root; passing both is an error. Give `initial_prompt` to hand the
        session its first instruction at launch, so it starts working immediately instead of waiting
        for a Telegram message. Returns the session handle."""
        resolved = await _resolve_cwd(controller, env, project, cwd)
        result = await call_controller(controller.start_session(env, resolved, initial_prompt))
        return StartResult(session_id=result.name)

    @mcp.tool()
    async def start_headless_session(
        env: Env,
        project: StartProject = None,
        cwd: StartCwd = None,
        resume: StartResume = None,
        agent: StartAgent = None,
        model: StartModel = None,
        reasoning_effort: StartReasoningEffort = None,
        env_vars: StartEnvVars = None,
        sandbox: StartSandbox = False,
        sandbox_writable_dirs: StartSandboxWritableDirs = None,
        sandbox_read_only_cwd: StartSandboxReadOnlyCwd = False,
        disable_fleet_admin: StartDisableFleetAdmin = False,
    ) -> HeadlessStartResult:
        """Launch a **headless** (non-interactive) Claude session, driven programmatically via the
        drive tools. Give `project` OR `cwd` to pick the launch directory, or neither for the env's
        root; passing both is an error. Give `resume` — a `conversation_id` from `get_session`,
        `list_sessions` or a `get_session_response` reply — to carry that conversation on instead
        of starting a fresh one; that is how work survives a pod restart, which drops the session
        but not the transcript. Give `agent`, `model` and `reasoning_effort` to choose what the
        session drives with — an absent one is left to Claude's own configuration in the
        environment — and `env_vars` to hand its `claude` process environment variables, which
        default to none. Give `sandbox`, `sandbox_writable_dirs` or `sandbox_read_only_cwd` to
        confine where the session can write, and `disable_fleet_admin` to start it without the
        environment's fleet tools; each only narrows what the session can reach. Returns
        `{session_id, agent, model}`: the session handle, and the agent and model it was launched
        with — null for one you did not pass, meaning Claude's own default in that environment."""
        resolved = await _resolve_cwd(controller, env, project, cwd)
        snapshot = await call_controller(
            controller.create_headless_session(
                env,
                resolved,
                resume,
                agent,
                model,
                reasoning_effort,
                _validated_env_vars(env_vars),
                sandbox,
                sandbox_writable_dirs or [],
                sandbox_read_only_cwd,
                disable_fleet_admin,
            )
        )
        return HeadlessStartResult(
            session_id=snapshot.name, agent=snapshot.agent, model=snapshot.model
        )

    @mcp.tool()
    async def list_sessions(env: Env) -> list[SessionInfo]:
        """Enumerate an environment's sessions (both kinds). Each entry is
        `{session_id, conversation_id, title, cwd, status, mode}`; `title` is the session's
        human-readable name, derived by the worker from the Claude transcript and falling back to
        the session name when the transcript yields none; `status` is the coarse `running`/`stopped`
        liveness and `mode` is `interactive`/`headless`. `conversation_id` is the Claude
        conversation a **headless** session is bound to — hand it to `start_headless_session` as
        `resume` to carry that conversation on. It is null for an interactive session, and for a
        headless one until its first turn mints an id (a session created with `resume` carries it
        from create); re-read it whenever you need it, because a `/clear` mints a new one."""
        response = await call_controller(controller.list_sessions(env))
        return [
            SessionInfo(
                session_id=view.name,
                conversation_id=view.session_id,
                title=view.title,
                cwd=view.cwd,
                status=view.state.value,
                mode=view.mode.value,
            )
            for view in response.sessions
        ]

    @mcp.tool()
    async def get_session(
        env: Env,
        session_id: SessionId,
        wait_ms: Annotated[
            int,
            Field(
                description="Wake-on-idle budget in ms: block until the session leaves `busy`, or "
                "until this elapses (worker-capped at 10s). Default 0 = return immediately."
            ),
        ] = 0,
        expect_conversation_id: ExpectConversationId = None,
    ) -> SessionDetail:
        """Get one session's current state, with optional wake-on-idle. `status` for a headless
        session is the fine `starting | idle | busy | interrupting | ended | error`; for an
        interactive session it is the coarse `running`. Returns
        `{session_id, conversation_id, title, cwd, status, mode, last_activity_at, attached, turn,
        agent, model}`, where `title` is the session's human-readable name, derived by the worker
        from the Claude transcript and falling back to the session name when the transcript yields
        none. `conversation_id` is the Claude conversation a **headless** session is bound to — hand
        it to `start_headless_session` as `resume` to carry that conversation on. It is null for an
        interactive session, and for a headless one until its first turn mints an id (a session
        created with `resume` carries it from create); re-read it whenever you need it, because a
        `/clear` in the session mints a new one. `attached` (a terminal is attached) is set for an
        interactive session only; `turn` (the current turn number), `agent` and `model` for a
        headless one only — `agent` and `model` are the values it was launched with, null for one
        not passed, meaning Claude's own default in that environment."""
        snapshot = await call_controller(controller.get_session_status(env, session_id, wait_ms))
        _assert_conversation(env, snapshot, expect_conversation_id)
        return SessionDetail(
            session_id=snapshot.name,
            conversation_id=snapshot.session_id,
            title=snapshot.title,
            cwd=snapshot.cwd,
            status=_snapshot_status(snapshot),
            mode=snapshot.mode.value,
            last_activity_at=snapshot.last_activity_at,
            attached=snapshot.attached,
            turn=snapshot.turn,
            agent=snapshot.agent,
            model=snapshot.model,
        )

    @mcp.tool()
    async def end_session(
        env: Env,
        session_id: SessionId,
        expect_conversation_id: ExpectConversationId = None,
    ) -> dict[str, str]:
        """Tear a session down (either kind). Idempotent — ending an already-gone session succeeds.
        Returns `{}`. With `expect_conversation_id` the session is read first, so a stale handle is
        refused instead of tearing down a stranger; a session that is already gone then errors
        (`404`) rather than succeeding, because there is nothing left to check the handle
        against."""
        if expect_conversation_id is not None:
            snapshot = await call_controller(controller.get_session_status(env, session_id, None))
            _assert_conversation(env, snapshot, expect_conversation_id)
        await call_controller(controller.end_session(env, session_id))
        return {}

    # --- headless-only drive (CT-17: reject an interactive session) ---

    @mcp.tool()
    async def send_session_message(
        env: Env,
        session_id: SessionId,
        text: Annotated[
            str,
            Field(
                description="The prompt text to send. An `idle` or `error` session starts a turn "
                "on it, flipping to `busy` synchronously. A `busy` session errors "
                "(`session-busy`) without `mid_turn`; with it, the text joins the turn in flight, "
                "and errors (`session-busy`) only while that turn is ending or being interrupted "
                "— collect that turn, then send again."
            ),
        ],
        mid_turn: Annotated[
            bool,
            Field(
                description="Add the text to a `busy` session's turn in flight, as its user's own "
                "words, instead of erroring (`session-busy`). That turn's reply then answers it "
                "too; when the running turn takes the text in, the reply arrives about 30 s after "
                "the session's last output. It still errors "
                "(`session-busy`) while that turn is ending or being interrupted. An `idle` or "
                "`error` session starts a turn either way. Default false ⇒ a busy session refuses "
                "the send."
            ),
        ] = False,
        expect_conversation_id: ExpectConversationId = None,
    ) -> dict[str, str]:
        """Send a message to a headless session; returns immediately (`{}`). To an `idle` or
        `error` session it starts a turn, flipping the session to `busy` synchronously. To a `busy`
        session it depends on `mid_turn`: without it the send **errors** (`session-busy` — no
        queue); with it the message joins the turn in flight as its user's own, and that turn's
        reply from `get_session_response` answers it. An opted-in send errors (`session-busy`) only
        while the turn it would join is ending or being interrupted: collect that turn, then send
        again. Headless-only; errors on an interactive session."""
        await _require_headless(controller, env, session_id, expect_conversation_id)
        await call_controller(
            controller.send_session_message(env, session_id, text, mid_turn), DRIVE_HINTS
        )
        return {}

    @mcp.tool()
    async def get_session_response(
        env: Env,
        session_id: SessionId,
        wait_ms: Annotated[
            int,
            Field(
                ge=0,
                description=f"Long-poll budget in ms: hold the response stream open until the "
                f"current turn completes, or until this elapses (→ `state: running`, re-poll). "
                f"Defaults to {WAIT_MS_DEFAULT} (15 min), so one call usually returns the whole "
                f"turn, and is capped at {WAIT_MS_MAX} (60 min) — a larger ask is clamped down to "
                f"the cap, never refused. {WAIT_SIZING}",
            ),
        ] = WAIT_MS_DEFAULT,
        expect_conversation_id: ExpectConversationId = None,
    ) -> SessionResponse:
        """Fetch the response for the current message — the **sole** delivery path (polling only).
        Long-polls: with a large `wait_ms` one call returns the whole turn. Returns
        `{turn, state, text, conversation_id}`, `state` ∈ `running | done | error | interrupted`
        (`running` = the wait expired with no terminal result — re-poll; `turn` is then null).
        `text` is every message the session wrote in the current turn, the intermediate ones and
        the reply alike, in order, separated by `\\n\\n---\\n\\n`; null when there is none.
        Several sections mean several messages, and more than one can be a reply when the session
        backgrounded work — only `state` says the turn is over. On `running` it holds the messages
        so far, and a re-poll returns them all again. A turn that ended with text no message
        carried, such as why it failed, ends `text` with that as its own section.
        `conversation_id` is the Claude conversation the session is bound to as the reply is made —
        hand it to `start_headless_session` as `resume` to carry the conversation on when a pod
        restart drops the session; it is null until the session's first turn mints one, so a
        `running` reply can carry null. Headless-only; errors on an interactive session."""
        snapshot = await _require_headless(controller, env, session_id, expect_conversation_id)
        read = await call_controller(
            stream_controller.stream_session_response(
                env, session_id, clamp_wait_ms(wait_ms), None
            ),
            DRIVE_HINTS,
        )
        conversation_id = await _conversation_after_read(controller, env, session_id, snapshot)
        result = read.result
        if result is None:
            # A headless snapshot always carries `turn`, the count of turns finished when it was
            # read; the stream is read after it, so the turn in flight is the next one.
            assert snapshot.turn is not None
            text = _turn_text(read.messages, snapshot.turn + 1, None)
            return SessionResponse(
                turn=None, state="running", text=text, conversation_id=conversation_id
            )
        if result.interrupted:
            state = "interrupted"
        elif result.is_error:
            state = "error"
        else:
            state = "done"
        text = _turn_text(read.messages, result.turn, result.result)
        return SessionResponse(
            turn=result.turn, state=state, text=text, conversation_id=conversation_id
        )

    @mcp.tool()
    async def get_session_log(
        env: Env,
        session_id: SessionId,
        head: Annotated[
            int | None,
            Field(
                description="Optional line count. With `tail=false`, the first N condensed lines; "
                "with `tail=true`, the last N. Absent ⇒ all lines."
            ),
        ] = None,
        tail: Annotated[
            bool,
            Field(
                description="Read from the tail (last N lines) instead of the head (first N). Only "
                "meaningful with `head`. Default false."
            ),
        ] = False,
        expect_conversation_id: ExpectConversationId = None,
    ) -> SessionLog:
        """Pull the condensed activity log on demand (forensics). Returns `{text}` — the condensed
        `StreamProcessor` lines joined by newlines; **no raw-JSON option**. Headless-only; errors on
        an interactive session."""
        await _require_headless(controller, env, session_id, expect_conversation_id)
        head_count = head if not tail else None
        tail_count = head if tail else None
        response = await call_controller(
            controller.get_session_log(env, session_id, head_count, tail_count), DRIVE_HINTS
        )
        return SessionLog(text="\n".join(response.lines))

    @mcp.tool()
    async def interrupt_session(
        env: Env,
        session_id: SessionId,
        expect_conversation_id: ExpectConversationId = None,
    ) -> dict[str, str]:
        """Stop the in-flight work; the session stays alive and its current message resolves as
        `state: interrupted`. Returns `{}`. Headless-only; errors on an interactive session."""
        await _require_headless(controller, env, session_id, expect_conversation_id)
        await call_controller(controller.interrupt_session(env, session_id), DRIVE_HINTS)
        return {}
