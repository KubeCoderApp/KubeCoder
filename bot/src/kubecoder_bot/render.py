"""Pure rendering: turn controller objects/events into Telegram messages + inline
keyboards. No I/O, no state — every function here takes data and returns a
:class:`RenderedMessage`, so the whole presentation layer is trivially unit-testable.

Click-first (D040): everything actionable is a button carrying a compact ``callback_data``
(``<verb>:<arg>``, ≤64 bytes — Telegram's inline-button limit). Repo picks are referenced
by index into the chat's ephemeral candidate list (repo names can be long), env actions
embed the bounded ``envId`` directly. Buttons are :class:`telegram.InlineKeyboardButton`;
:class:`RenderedMessage` carries the rows, which the send/edit path wraps in an
:class:`~telegram.InlineKeyboardMarkup`.
"""

from __future__ import annotations

import html
from dataclasses import dataclass, field

from telegram import InlineKeyboardButton

from kubecoder_contracts import (
    CapacityView,
    Environment,
    EnvStatus,
    Problem,
    RepoItem,
    SessionView,
    TunnelState,
    TunnelStatus,
)

# Telegram caps inline-button callback_data at 64 bytes; keep verbs short + repos indexed.
CALLBACK_DATA_MAX = 64

# --- callback_data verbs ----------------------------------------------------------------

CB_MENU = "m"  # m:create | m:ls | m:cap | m:help
CB_REPO = "r"  # r:<index into the chat's candidate list>
CB_ENV = "e"  # e:<envId> — env detail
CB_STOP = "stop"  # stop:<envId>
CB_START = "start"  # start:<envId> (also "retry" from error)
CB_DELETE = "del"  # del:<envId> — ask to confirm
CB_DELETE_OK = "delok"  # delok:<envId> — confirmed delete
CB_TUNNEL = "tnl"  # tnl:<envId> — start/show tunnel
CB_TUNNEL_CHECK = "tnlck"  # tnlck:<envId> — re-poll tunnel status
CB_TUNNEL_STOP = "tnls"  # tnls:<envId> — stop tunnel
CB_SESSIONS = "ses"  # ses:<envId> — open / refresh the sessions list
CB_SESSION_START = "sesn"  # sesn:<envId> — start a new session (direct)
CB_SESSION_STOP = "sess"  # sess:<envId>:<name> — ask to confirm stop
CB_SESSION_STOP_OK = "sessok"  # sessok:<envId>:<name> — confirmed stop
CB_SESSION_CLEAR = "sesc"  # sesc:<envId>:<name> — ask to confirm clear
CB_SESSION_CLEAR_OK = "sescok"  # sescok:<envId>:<name> — confirmed clear
CB_NOP = "nop"


def cb(verb: str, arg: str = "") -> str:
    return f"{verb}:{arg}" if arg else verb


def cb2(verb: str, env_id: str, name: str) -> str:
    """A two-argument callback_data: ``<verb>:<envId>:<name>``. The second colon-joined pair
    rides inside the existing ``<verb>:<arg>`` shape — the dispatcher's first ``partition(":")``
    still peels off the verb, and the remaining ``arg`` partitions again on the next colon.
    Neither an env_id (``[a-z0-9-]``) nor a session name (``claude`` / ``claude-N``) contains a
    colon, so the split round-trips unambiguously and stays under ``CALLBACK_DATA_MAX``."""
    return f"{verb}:{env_id}:{name}"


def button(text: str, data: str) -> InlineKeyboardButton:
    """One inline-keyboard button: a label and the compact callback_data it carries."""
    return InlineKeyboardButton(text, callback_data=data)


# --- rendered-message value type --------------------------------------------------------


@dataclass(frozen=True)
class RenderedMessage:
    text: str
    buttons: list[list[InlineKeyboardButton]] = field(default_factory=list)


def esc(value: object) -> str:
    """HTML-escape a value for safe interpolation into a parse_mode=HTML message."""
    return html.escape(str(value))


# --- status presentation ----------------------------------------------------------------

_STATUS_EMOJI = {
    EnvStatus.provisioning: "🛠️",
    EnvStatus.running: "✅",
    EnvStatus.stopping: "⏳",
    EnvStatus.stopped: "⏸️",
    EnvStatus.starting: "⏳",
    EnvStatus.deleting: "🗑️",
    EnvStatus.error: "❌",
}

# The synthesized header word for the tap-detail path (no surface-② event header). The
# event-edit path overrides this with the event's own word so the ready-vs-resumed
# distinction survives; the icon always comes from _STATUS_EMOJI either way.
_STATUS_WORD = {
    EnvStatus.provisioning: "Provisioning",
    EnvStatus.running: "Running",
    EnvStatus.stopping: "Stopping",
    EnvStatus.stopped: "Stopped",
    EnvStatus.starting: "Starting",
    EnvStatus.deleting: "Deleting",
    EnvStatus.error: "Error",
}

_BACK = button("«", cb(CB_MENU, "ls"))


def _status_emoji(status: EnvStatus) -> str:
    return _STATUS_EMOJI.get(status, "•")


def _status_word(status: EnvStatus) -> str:
    return _STATUS_WORD.get(status, status.value)


# --- intro / menu -----------------------------------------------------------------------


def intro() -> RenderedMessage:
    text = (
        "<b>KubeCoder</b>\n"
        "Per-project dev environments. Tap a command:\n\n"
        "• /create — new environment\n"
        "• /ls — list environments\n"
        "• /capacity — node capacity\n"
        "• /help — show this menu"
    )
    buttons = [
        [button("Create", cb(CB_MENU, "create")), button("List envs", cb(CB_MENU, "ls"))],
        [button("Capacity", cb(CB_MENU, "cap")), button("Help", cb(CB_MENU, "help"))],
    ]
    return RenderedMessage(text, buttons)


# --- repo pickers (the /create workflow) ------------------------------------------------


def repo_picker(repos: list[RepoItem], *, title: str) -> RenderedMessage:
    """Render a list of repos as tappable buttons (recents or fuzzy matches). Buttons
    reference the repo by its index in ``repos`` — the handler stores that list in the
    chat's ephemeral state and resolves the index on tap (callback_data stays tiny)."""
    if not repos:
        return RenderedMessage(
            f"{title}\n\nNo matches — type a repo name to search.",
            [[button("«", cb(CB_MENU, "help"))]],
        )
    rows = [[button(esc(r.repo), cb(CB_REPO, str(i)))] for i, r in enumerate(repos)]
    rows.append([button("«", cb(CB_MENU, "help"))])
    return RenderedMessage(f"{title}\n\nTap a repo, or type a name to search:", rows)


# --- environment list + detail ----------------------------------------------------------


def env_list(envs: list[Environment]) -> RenderedMessage:
    if not envs:
        return RenderedMessage(
            "No environments yet.",
            [[button("Create", cb(CB_MENU, "create"))]],
        )
    rows = [
        [button(f"{_status_emoji(e.status)} {e.env_id} · {e.status.value}", cb(CB_ENV, e.env_id))]
        for e in envs
    ]
    rows.append([button("Create", cb(CB_MENU, "create"))])
    return RenderedMessage(f"<b>Environments</b> ({len(envs)})", rows)


def _port_links(env: Environment) -> list[str]:
    """The exposed-port links to dump on ready (R4): app ports + service exposed ports.
    A URL with a scheme renders as a link; a bare ``host:port`` (type ``other``) prints
    as text."""
    lines: list[str] = []

    def render(label: str, url: str | None, port: int) -> str:
        if url and url.startswith(("http://", "https://")):
            return f"• <a href=\"{esc(url)}\">{esc(label)}</a>"
        if url:
            return f"• {esc(label)}: <code>{esc(url)}</code>"
        return f"• {esc(label)}: <code>:{port}</code>"

    for p in env.ports:
        lines.append(render(f"{p.name} :{p.port}", p.url, p.port))
    for svc in env.services:
        for ep in svc.exposed_ports:
            lines.append(render(f"{svc.name} :{ep.port}", ep.url, ep.port))
    return lines


def _detail_buttons(env: Environment) -> list[list[InlineKeyboardButton]]:
    eid = env.env_id
    if env.status == EnvStatus.running:
        return [
            [button("Tunnel", cb(CB_TUNNEL, eid)), button("Sessions", cb(CB_SESSIONS, eid))],
            [button("Stop", cb(CB_STOP, eid)), button("Delete", cb(CB_DELETE, eid))],
            [_BACK],
        ]
    if env.status == EnvStatus.stopped:
        return [
            [button("Start", cb(CB_START, eid)), button("Delete", cb(CB_DELETE, eid))],
            [_BACK],
        ]
    if env.status == EnvStatus.error:
        return [
            [button("Retry", cb(CB_START, eid)), button("Delete", cb(CB_DELETE, eid))],
            [_BACK],
        ]
    # transient (provisioning / starting / stopping / deleting): the message updates itself
    # off the surface-② event path, so it carries only the back control.
    return [[_BACK]]


def env_detail(env: Environment, *, header_word: str | None = None) -> RenderedMessage:
    """Render the env-detail block (Option A): a single status header line ``{icon} {Word}``
    (the icon always from :data:`_STATUS_EMOJI`, the word from ``header_word`` when an event
    drives the edit, else synthesized from the env's status), the de-iconed bold env id, the
    ``repo · ref · profile`` meta line, the error detail (in error), and the port links (on
    ready). The status is the header line only — there is no separate status line, so the
    icon and word each appear once."""
    word = header_word if header_word is not None else _status_word(env.status)
    header = f"{_status_emoji(env.status)} <b>{esc(word)}</b>"
    if env.status_reason:
        header += f" — {esc(env.status_reason)}"
    parts: list[str] = [header, f"<b>{esc(env.env_id)}</b>"]
    meta = esc(env.repo)
    if env.ref:
        meta += f" · {esc(env.ref)}"
    meta += f" · {esc(env.profile)}"
    parts.append(meta)
    if env.pod and env.pod.restart:
        restart = env.pod.restart
        reason = esc(restart.reason)
        if restart.exit_code is not None:
            reason += f" (exit {restart.exit_code})"
        parts.append(f"Last restart: {reason}")
    if env.last_error and env.status == EnvStatus.error:
        detail = env.last_error.detail or env.last_error.title
        parts.append(esc(detail))
    links = _port_links(env)
    if links:
        parts.append("\n".join(links))
    return RenderedMessage("\n".join(parts), _detail_buttons(env))


def delete_confirm(env_id: str) -> RenderedMessage:
    text = (
        f"Delete <b>{esc(env_id)}</b>?\n"
        "This removes the pod, the env storage, the LB IP and <code>.home</code> DNS. "
        "The shared home is kept."
    )
    buttons = [
        [button("Yes, delete", cb(CB_DELETE_OK, env_id)), button("«", cb(CB_ENV, env_id))]
    ]
    return RenderedMessage(text, buttons)


def deleted(env_id: str, repo: str = "") -> RenderedMessage:
    """The terminal 'deleted' line. ``repo`` is shown when known (surface ② event);
    no buttons, so editing a tracked message clears its keyboard."""
    text = f"🗑️ <b>Deleted</b> {esc(env_id)}"
    if repo:
        text += f"\n{esc(repo)}"
    return RenderedMessage(text)


def agent_notification(env_id: str, message: str) -> RenderedMessage:
    """An `agent.notification` broadcast: a minimal ``<b>{envId}</b>`` scoping label (the env
    id is escaped) followed by the agent's ``message`` passed through **verbatim** so its own
    Telegram HTML markup renders. The message body is deliberately *not* escaped — malformed
    HTML from the agent is the agent's problem. No buttons, no decorative emoji."""
    return RenderedMessage(f"<b>{esc(env_id)}</b>\n{message}")


# --- code-tunnel ------------------------------------------------------------------------


def tunnel_message(env_id: str, status: TunnelStatus) -> RenderedMessage:
    back = button("«", cb(CB_ENV, env_id))
    if status.state == TunnelState.active and status.url:
        text = f"<b>Tunnel active</b>\n<a href=\"{esc(status.url)}\">{esc(status.url)}</a>"
        return RenderedMessage(text, [[button("Stop tunnel", cb(CB_TUNNEL_STOP, env_id)), back]])
    if status.state == TunnelState.login_required:
        text = (
            "<b>Device login required</b> (one-time, shared across all envs)\n"
            f"Open <a href=\"{esc(status.verification_uri)}\">{esc(status.verification_uri)}</a>\n"
            f"Enter code: <code>{esc(status.user_code)}</code>"
        )
        if status.expires_at:
            text += f"\nExpires: {esc(status.expires_at.isoformat())}"
        return RenderedMessage(
            text, [[button("I've logged in — refresh", cb(CB_TUNNEL_CHECK, env_id)), back]]
        )
    if status.state == TunnelState.starting:
        return RenderedMessage(
            "Tunnel starting…",
            [[button("Refresh", cb(CB_TUNNEL_CHECK, env_id)), back]],
        )
    return RenderedMessage(
        "Tunnel inactive.",
        [[button("Start tunnel", cb(CB_TUNNEL, env_id)), back]],
    )


# --- sessions ---------------------------------------------------------------------------


def sessions_view(env_id: str, sessions: list[SessionView]) -> RenderedMessage:
    """The Sessions list for a running env — one block per session + per-session Stop/Clear,
    plus Start-new / Refresh / Back. Mirrors ``tunnel_message``: edited in place off the
    env-detail message. ``summary`` is never rendered (the controller strips it). Operator data
    (names / cwd) is HTML-escaped in the body; button labels carry the raw name (Telegram button
    text is plain, not parse_mode=HTML)."""
    back = button("«", cb(CB_ENV, env_id))
    start_new = button("Start new", cb(CB_SESSION_START, env_id))
    refresh = button("Refresh", cb(CB_SESSIONS, env_id))
    if not sessions:
        return RenderedMessage(
            "<b>No sessions</b>\nNo sessions yet — start one below.",
            [[start_new, refresh], [back]],
        )
    lines = [f"<b>Sessions</b> ({len(sessions)})"]
    rows: list[list[InlineKeyboardButton]] = []
    for s in sessions:
        lines.append(f"• <b>{esc(s.name)}</b> — {esc(s.state.value)}")
        lines.append(f"<code>{esc(s.cwd)}</code> · {esc(s.last_activity_at.isoformat())}")
        rows.append(
            [
                button(f"Stop {s.name}", cb2(CB_SESSION_STOP, env_id, s.name)),
                button(f"Clear {s.name}", cb2(CB_SESSION_CLEAR, env_id, s.name)),
            ]
        )
    rows.append([start_new, refresh])
    rows.append([back])
    return RenderedMessage("\n".join(lines), rows)


def session_stop_confirm(env_id: str, name: str) -> RenderedMessage:
    text = (
        f"Stop session <b>{esc(name)}</b>?\n"
        "This removes the session and its slot; it won't be restored."
    )
    buttons = [
        [
            button("Yes, stop", cb2(CB_SESSION_STOP_OK, env_id, name)),
            button("«", cb(CB_SESSIONS, env_id)),
        ]
    ]
    return RenderedMessage(text, buttons)


def session_clear_confirm(env_id: str, name: str) -> RenderedMessage:
    text = (
        f"Clear session <b>{esc(name)}</b>?\n"
        "This abandons the conversation and starts a fresh one with a new id."
    )
    buttons = [
        [
            button("Yes, clear", cb2(CB_SESSION_CLEAR_OK, env_id, name)),
            button("«", cb(CB_SESSIONS, env_id)),
        ]
    ]
    return RenderedMessage(text, buttons)


# --- capacity ---------------------------------------------------------------------------


def capacity_view(cap: CapacityView) -> RenderedMessage:
    parts = [
        f"<b>Capacity</b> · {esc(cap.node)}",
        f"Allocatable: <b>{esc(cap.allocatable_memory)}</b>",
        f"Running total: <b>{esc(cap.running_total_memory)}</b>",
        f"Available: <b>{esc(cap.available_memory)}</b>",
    ]
    if cap.environments:
        parts.append("")
        parts.append("Environments:")
        for e in cap.environments:
            parts.append(f"• {esc(e.env_id)} — {esc(e.status.value)} — {esc(e.memory_limit)}")
    return RenderedMessage("\n".join(parts), [[button("«", cb(CB_MENU, "help"))]])


# --- synchronous refusals (R6) ----------------------------------------------------------


def refusal(problem: Problem) -> str:
    """Render a controller problem+json refusal inline (admission 409, namespace 403,
    validation 422, …) directly from the response — not as a separate event."""
    lines = [f"<b>{esc(problem.title)}</b>"]
    if problem.detail:
        lines.append(esc(problem.detail))
    extra = problem.model_extra or {}
    if problem.type == "admission-blocked":
        node = extra.get("node")
        running = extra.get("runningEnvironments")
        cap = extra.get("maxEnvironments")
        if node is not None and running is not None and cap is not None:
            lines.append(f"Node <b>{esc(node)}</b> is at capacity ({esc(running)}/{esc(cap)}).")
        lines.append("Stop or delete an env, then try again.")
    return "\n".join(lines)
