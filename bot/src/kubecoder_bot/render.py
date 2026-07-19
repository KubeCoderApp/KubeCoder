"""Pure rendering: turn controller objects/events into Telegram messages + inline
keyboards. No I/O, no state — every function here takes data and returns a
:class:`RenderedMessage`, so the whole presentation layer is trivially unit-testable.

Click-first (D040): everything actionable is a button carrying a compact ``callback_data``
(``<verb>:<arg>``, ≤64 bytes — Telegram's inline-button limit, enforced at construction by
:func:`_guard_callback_data`). Repo picks are referenced by index into the chat's ephemeral
candidate list (repo names can be long); single-arg env actions embed the bounded ``envId``
directly; and the two-argument env sub-item actions (session stop/clear, launch-cwd pick,
dead-weight cleanup) are addressed ``<verb>:<envtok>:<index>`` — a short env-scoping token
(:func:`envtok`) plus an index into a per-chat stash keyed by that token, so a max-slug env id
never overflows 64 bytes and a stale/foreign tap can never resolve to another env (D146).
Buttons are :class:`telegram.InlineKeyboardButton`; :class:`RenderedMessage` carries the rows,
which the send/edit path wraps in an :class:`~telegram.InlineKeyboardMarkup`.
"""

from __future__ import annotations

import hashlib
import html
from dataclasses import dataclass, field
from datetime import UTC, datetime

from telegram import InlineKeyboardButton, ReplyKeyboardMarkup

from kubecoder_contracts import (
    CapacityView,
    DeadWeightCopy,
    Environment,
    EnvStatus,
    Problem,
    ProblemType,
    RepoItem,
    SessionView,
    SetupStatus,
    SetupStepStatus,
    SyncResult,
    TunnelState,
    TunnelStatus,
)

# Telegram caps inline-button callback_data at 64 bytes; keep verbs short + repos/sub-items indexed.
CALLBACK_DATA_MAX = 64

# The hex width of the env-scoping token (:func:`envtok`) — an 8-hex (32-bit) prefix of a hash of
# the FULL env id. Wide enough that a cross-env token collision across the handful of envs a chat
# interacts with is negligible (birthday ≈ n²/2³³); this is a SAFETY lever, not just a size one — a
# collision would reintroduce the wrong-env risk the token-keyed stash exists to close (D146) — so
# the bare 6-hex env-id suffix (narrower, and shareable between two envs) is deliberately not used.
_ENVTOK_HEX = 8

# --- callback_data verbs ----------------------------------------------------------------

CB_MENU = "m"  # m:create | m:ls | m:cap | m:help
CB_REPO = "r"  # r:<index into the chat's candidate list>
CB_REPO_OK = "rok"  # rok:<index> — confirmed create of a picked repo
CB_REPO_BACK = "rbk"  # rbk — back from the confirm to the picker it came from
CB_ENV = "e"  # e:<envId> — env detail
CB_STOP = "stop"  # stop:<envId> — ask to confirm a stop
CB_STOP_OK = "stopok"  # stopok:<envId> — confirmed stop
CB_KILL = "kill"  # kill:<envId> — ask to confirm a force-kill (transitional escape hatch)
CB_KILL_OK = "killok"  # killok:<envId> — confirmed force-kill
CB_START = "start"  # start:<envId> (also "retry" from error)
CB_DELETE = "del"  # del:<envId> — ask to confirm
CB_DELETE_OK = "delok"  # delok:<envId> — confirmed delete
CB_RESET = "rst"  # rst:<envId> — ask to confirm a reset
CB_RESET_OK = "rstok"  # rstok:<envId> — confirmed reset (wipe /work + rebuild)
CB_TUNNEL = "tnl"  # tnl:<envId> — start the tunnel (then re-render the env detail)
CB_SESSIONS = "ses"  # ses:<envId> — open / refresh the sessions list (env-id inline: entry point)
CB_SESSION_START = "sesn"  # sesn:<envId> — start a new session (open the launch-folder picker)
CB_SESSION_CWD = "sescw"  # sescw:<envtok>:<index> — pick a launch folder by stash index
CB_SESSION_STOP = "sess"  # sess:<envtok>:<index> — ask to confirm stop (session by stash index)
CB_SESSION_STOP_OK = "sessok"  # sessok:<envtok>:<index> — confirmed stop
CB_SESSION_CLEAR = "sesc"  # sesc:<envtok>:<index> — ask to confirm clear (session by stash index)
CB_SESSION_CLEAR_OK = "sescok"  # sescok:<envtok>:<index> — confirmed clear
CB_SYNC = "sync"  # sync:<envId> — fire a safe-sync
CB_SYNC_RESTART = "syncr"  # syncr:<envId> — sync + restart (full-sync)
CB_SYNC_ONLY = "synco"  # synco:<envId> — sync only, no restart (partial-sync)
CB_RENAME = "ren"  # ren:<envId> — open the rename free-text capture prompt
CB_RENAME_CLEAR = "renclr"  # renclr:<envId> — clear the display name (rename with an empty name)
# The dead-weight repo-copy notification (slice 058). Dedicated verbs — never CB_ENV env-detail nav
# (the standalone notification must not re-track/orphan the detail card). Each reported copy is
# addressed ``<envtok>:<index>`` — a short env-scoping token + an index into the per-chat stash the
# notification captured at render, so the on-disk location (an unbounded path) and the env id both
# stay out of the ≤64-byte callback_data and a stale/foreign tap can't hit another env (D146).
CB_DEADWEIGHT = "dw"  # dw:<envtok>:<index> — ask to confirm deleting the stashed dead-weight copy
CB_DEADWEIGHT_OK = "dwok"  # dwok:<envtok>:<index> — confirmed cleanup of the stashed copy
CB_DEADWEIGHT_BACK = "dwbk"  # dwbk:<envId> — back from the confirm → re-render (env-id inline)
CB_NOP = "nop"


def _guard_callback_data(data: str) -> str:
    """Enforce Telegram's 64-byte ``callback_data`` limit at construction time (#100/R9). A value
    over :data:`CALLBACK_DATA_MAX` UTF-8 bytes would silently produce an *unrenderable* button, so
    we fail loudly here instead. This is a universal backstop: every single-arg ``cb`` verb is
    ≤64 bytes at a max-slug (57-char) env id and every two-argument ``cb2`` verb is
    ``<verb>:<envtok>:<index>`` (env id out of the inline data, ~15–25 bytes), so the guard
    provably never fires on a real button — it catches only a construction bug."""
    size = len(data.encode("utf-8"))
    if size > CALLBACK_DATA_MAX:
        raise ValueError(f"callback_data exceeds {CALLBACK_DATA_MAX} bytes ({size}): {data!r}")
    return data


def cb(verb: str, arg: str = "") -> str:
    return _guard_callback_data(f"{verb}:{arg}" if arg else verb)


def envtok(env_id: str) -> str:
    """A short env-scoping token deterministically derived from the **full** ``env_id`` — the
    ``_ENVTOK_HEX``-wide prefix of its SHA-256 digest. It keys the per-chat stash that the
    two-argument ``cb2`` buttons index into (D146): the same env id always yields the same token,
    two different env ids yield different tokens (collision negligible — see :data:`_ENVTOK_HEX`),
    and the token is not reversible to the env id, so a callback carrying it recovers the env only
    via a stash hit (a miss degrades gracefully, never mis-resolves)."""
    return hashlib.sha256(env_id.encode("utf-8")).hexdigest()[:_ENVTOK_HEX]


def cb2(verb: str, token: str, index: str) -> str:
    """A two-argument callback_data ``<verb>:<envtok>:<index>`` (D146). The second colon-joined
    pair rides inside the existing ``<verb>:<arg>`` shape — the dispatcher's first
    ``partition(":")`` peels off the verb and the remaining ``arg`` partitions again on the next
    colon. Neither the hex ``token`` nor the integer ``index`` contains a colon, so the split
    round-trips unambiguously; both are short, so the result is well under
    :data:`CALLBACK_DATA_MAX` for any supported env id (the guard is a backstop, not the bound)."""
    return _guard_callback_data(f"{verb}:{token}:{index}")


def button(text: str, data: str) -> InlineKeyboardButton:
    """One inline-keyboard button: a label and the compact callback_data it carries."""
    return InlineKeyboardButton(text, callback_data=data)


def url_button(text: str, url: str) -> InlineKeyboardButton:
    """One inline-keyboard URL button: a label and the ``url`` it opens client-side (no
    callback to the bot). Telegram URL buttons accept only ``http(s)``/``tg`` URLs, so the
    caller must pass the controller's surfaced https tunnel link (D089)."""
    return InlineKeyboardButton(text, url=url)


# --- rendered-message value type --------------------------------------------------------


@dataclass(frozen=True)
class RenderedMessage:
    text: str
    buttons: list[list[InlineKeyboardButton]] = field(default_factory=list)
    # The persistent reply-keyboard action bar (BT-01). Set by :func:`intro` and by the two
    # typed-input placeholders (:func:`renaming_placeholder` / :func:`searching_placeholder`) —
    # every other producer leaves it ``None``. The fresh-send path attaches it (mutually exclusive
    # with the inline ``buttons``); an edit never carries a reply keyboard. See
    # ``messaging.send_or_edit``.
    reply_keyboard: ReplyKeyboardMarkup | None = None


def esc(value: object) -> str:
    """HTML-escape a value for safe interpolation into a parse_mode=HTML message."""
    return html.escape(str(value))


# --- the display label (BT-08) ----------------------------------------------------------


def display_label_or(name: str | None, env_id: str) -> str:
    """The display label for an env addressed by its ``env_id`` and an optional ``name``: the
    ``name`` when it is set (non-``None``, non-empty) else the ``env_id``. This is the **one**
    place the name-or-``env_id`` fallback rule lives (BT-08) — every render site routes through
    here (via :func:`display_label` when it holds an :class:`Environment`, or directly from an
    event payload's ``name``), so there is no inline ``name or env_id`` conditional anywhere
    else. Both ``None`` and the empty string are treated as unset."""
    return name if name else env_id


def display_label(env: Environment) -> str:
    """The display label for an :class:`Environment` — its ``name`` when set, else its
    ``env_id``. Delegates to :func:`display_label_or` so the fallback rule stays single-sourced."""
    return display_label_or(env.name, env.env_id)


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

# The synthesized header word for the tap-detail path (no surface-② event header). On an
# event edit it is overridden only for event types that have an _EVENT_HEADER_WORD entry
# (e.g. the ready-vs-resumed distinction, which shares the `running` status); event types
# without one — including the transient stopping/starting/deleting — fall through to this
# synthesized word. The icon always comes from _STATUS_EMOJI either way.
_STATUS_WORD = {
    EnvStatus.provisioning: "Provisioning",
    EnvStatus.running: "Running",
    EnvStatus.stopping: "Stopping…",
    EnvStatus.stopped: "Stopped",
    EnvStatus.starting: "Starting…",
    EnvStatus.deleting: "Deleting…",
    EnvStatus.error: "Error",
}

_BACK = button("« Back", cb(CB_MENU, "ls"))


def _status_emoji(status: EnvStatus) -> str:
    return _STATUS_EMOJI.get(status, "•")


def _status_word(status: EnvStatus) -> str:
    return _STATUS_WORD.get(status, status.value)


# --- intro / menu -----------------------------------------------------------------------

# The operator manual's public address (slice 084, D158) — the same literal `kc`'s help footer and
# `mkdocs.yml` carry. The bot has no public-origin setting (``Settings`` holds only the in-cluster
# ``controller_url``), so this is a render-layer constant, not config. It is a constant, never
# operator input, so it is written raw into the intro's HTML rather than through :func:`esc`.
MANUAL_URL = "https://kubecoder.home/help/"


def action_keyboard() -> ReplyKeyboardMarkup:
    """The persistent reply-keyboard action bar (BT-01): one row of three plain-text buttons —
    ``Create``, ``Envs``, ``Capacity`` — in that order, no emoji and no Help (the minimal-emoji
    rule applies to reply-keyboard labels too; ``/start`` / ``/help`` stay typed commands).
    ``is_persistent`` keeps it shown across messages; ``resize_keyboard`` sizes it to one row."""
    return ReplyKeyboardMarkup(
        [["Create", "Envs", "Capacity"]], is_persistent=True, resize_keyboard=True
    )


def intro() -> RenderedMessage:
    """The intro / help view: guidance text carried by the persistent reply-keyboard action bar
    (BT-04). It has **no** inline action buttons — the action bar is the primary navigation —
    while the typed slash commands still work. The keyboard first appears on its first fresh send
    (``/start`` / ``/help`` / idle text) and persists for the chat; the typed-input placeholders
    below are the only other carriers.

    The manual pointer (:data:`MANUAL_URL`, slice 084) is an **HTML anchor in the text**, not a
    :func:`url_button` — deliberately. Telegram permits one ``reply_markup`` per message, and
    ``send_or_edit`` prefers ``reply_keyboard`` over ``buttons`` when both are set, so an inline
    button here would be silently dropped while the action bar survived. The anchor keeps both:
    one message, action bar intact, link still tappable.

    This is also what any unrecognised text gets (``idle_text``), so the copy reads as a friendly
    **introduction** rather than a command reference (slice 085): it says what KubeCoder is, points
    at the three action-bar buttons, and names ``/help`` as the way back to this screen. It
    deliberately enumerates no other commands and does **not** name ``/start`` — the operator who
    lands here by typing something unexpected needs an entry point, not a syntax list."""
    text = (
        "<b>KubeCoder</b>\n"
        "Per-project dev environments running in Kubernetes.\n\n"
        "Use the action bar below — <b>Create</b> a new environment, <b>Envs</b> to list the "
        "ones you have, <b>Capacity</b> to check node headroom. It is the primary way to act.\n\n"
        "/help brings this screen back whenever you want it.\n\n"
        f'Full manual: <a href="{MANUAL_URL}">{MANUAL_URL}</a>'
    )
    return RenderedMessage(text, reply_keyboard=action_keyboard())


# --- typed-input placeholders (D173) ----------------------------------------------------
#
# The two flows that read **typed** operator text — the rename capture and the /create fuzzy
# search — fresh-send one of these BEFORE the controller call, then edit that same message into
# the result. Two things fall out of the fresh send that an in-place edit cannot give:
#
# 1. It carries the reply keyboard, so the action bar is back the moment the operator hits send
#    (an ``editMessageText`` can neither carry nor clear one).
# 2. It lands BELOW the operator's typed message, so the result does too — instead of being
#    edited into a card that now sits above what the operator just wrote.
#
# Both therefore carry the keyboard and **no** inline buttons: Telegram permits one
# ``reply_markup`` per message, and ``send_or_edit`` prefers the reply keyboard, so any inline
# button here would be silently dropped. The result's inline keyboard arrives with the edit.
#
# Each text must differ from the text it is edited into — an edit to identical text is Telegram's
# benign "message is not modified" no-op, which would leave the placeholder on screen forever.
# This is a **typed-input-only** pattern: a button flow has a tapped card to edit in place and
# gets no placeholder.


def renaming_placeholder() -> RenderedMessage:
    """The placeholder for a typed rename, sent before ``rename_environment`` and edited into the
    refreshed env card (or, on a refusal, into the refusal)."""
    return RenderedMessage("Renaming…", reply_keyboard=action_keyboard())


def searching_placeholder(query: str) -> RenderedMessage:
    """The placeholder for a typed /create fuzzy search, sent before ``search_repos`` and edited
    into the matches picker. Names the query the same way the picker's title does, so the search
    string reads identically across the two."""
    return RenderedMessage(f"Searching for “{esc(query)}”…", reply_keyboard=action_keyboard())


# --- repo pickers (the /create workflow) ------------------------------------------------


def repo_picker(repos: list[RepoItem], *, title: str) -> RenderedMessage:
    """Render a list of repos as tappable buttons (recents or fuzzy matches). Buttons
    reference the repo by its index in ``repos`` — the handler stores that list in the
    chat's ephemeral state and resolves the index on tap (callback_data stays tiny)."""
    if not repos:
        return RenderedMessage(
            f"{title}\n\nNo matches — type a repo name to search.",
            [[button("« Back", cb(CB_MENU, "help"))]],
        )
    rows = [[button(esc(r.repo), cb(CB_REPO, str(i)))] for i, r in enumerate(repos)]
    rows.append([button("« Back", cb(CB_MENU, "help"))])
    return RenderedMessage(f"{title}\n\nTap a repo, or type a name to search:", rows)


def repo_create_confirm(repo: str, index: int) -> RenderedMessage:
    """Confirm creating an environment for a picked repo before launching it — from recents or
    from a fuzzy search alike. Names the exact ``owner/Name`` and offers an explicit confirm + a
    way back to the picker it came from (the candidate is addressed by its ``index`` into the
    chat's candidate list, as the repo-pick buttons are). Minimal copy — creating an env is not
    destructive."""
    text = f"Create an environment for <b>{esc(repo)}</b>?"
    buttons = [
        [button("Yes, create", cb(CB_REPO_OK, str(index))), button("« Back", cb(CB_REPO_BACK))]
    ]
    return RenderedMessage(text, buttons)


# --- environment list + detail ----------------------------------------------------------


def env_list(envs: list[Environment]) -> RenderedMessage:
    if not envs:
        return RenderedMessage(
            "No environments yet.",
            [[button("Create", cb(CB_MENU, "create"))]],
        )
    rows = [
        [
            button(
                f"{_status_emoji(e.status)} {display_label(e)} · {e.status.value}",
                cb(CB_ENV, e.env_id),
            )
        ]
        for e in envs
    ]
    rows.append([button("Create", cb(CB_MENU, "create"))])
    return RenderedMessage(f"<b>Environments</b> ({len(envs)})", rows)


def _port_links(env: Environment) -> list[str]:
    """The exposed-port links to dump on ready (R4): app ports + service exposed ports.
    A URL with a scheme renders as a link; a bare ``host:port`` (the non-URL L4 types
    ``tcp``/``udp``/``tcp/udp``) prints as text.

    Bounded (R5): each line's label + url are clamped with :func:`_clamp_escaped` and the listed
    links are capped at :data:`_PORT_LINKS_CAP` with a single '… and N more' tail — the same idiom
    as ``_SYNC_REPO_CAP`` — so a manifest-rich env stays under Telegram's ~4096 (see the budget
    block above)."""

    def render(label: str, url: str | None, port: int) -> str:
        label = _clamp_escaped(label, _PORT_LABEL_BUDGET, keep_end=False)
        if url and url.startswith(("http://", "https://")):
            href = _clamp_escaped(url, _PORT_URL_BUDGET, keep_end=False)
            return f'• <a href="{href}">{label}</a>'
        if url:
            body = _clamp_escaped(url, _PORT_URL_BUDGET, keep_end=False)
            return f"• {label}: <code>{body}</code>"
        return f"• {label}: <code>:{port}</code>"

    entries: list[tuple[str, str | None, int]] = [
        (f"{p.name} :{p.port}", p.url, p.port) for p in env.ports
    ]
    for svc in env.services:
        entries.extend((f"{svc.name} :{ep.port}", ep.url, ep.port) for ep in svc.exposed_ports)
    shown = entries[:_PORT_LINKS_CAP]
    lines = [render(label, url, port) for label, url, port in shown]
    remaining = len(entries) - len(shown)
    if remaining > 0:
        lines.append(f"… and {remaining} more")
    return lines


def _samba_line(env: Environment) -> str | None:
    """The samba ``/work`` share connection line (slice 069): a single copyable ``<code>`` body
    line in the Windows UNC form ``\\\\<dns_name>\\work``, built from the env's existing
    ``endpoints.dns_name``. Like the non-URL L4 port links it is **body text, not a button** — a
    UNC path is not a tappable Telegram URL, no more than the ``smb://`` form it replaced. It
    carries **no username**: the share is authenticated, but the client prompts for the account,
    so baking one into the copyable path only makes it wrong for anyone else (slice 085).

    Three gates, all required. The deployment-wide ``capabilities.samba.enabled`` signal (D170)
    says the controller composed the Samba sidecar into env pods at all — with samba absent
    fleet-wide there is nothing to mount, so the line does not render. On top of that (D170 has
    consumers apply their own gates) the env must be ``running`` — the share is reachable only
    while the pod is up — AND its ``dns_name`` populated, since a just-started env with no DNS
    name would print a broken path. The ``dns_name`` is HTML-escaped like every other
    operator-facing string (a ``\\`` is not an HTML entity, but the host is still untrusted
    input); the share name (``work``) is hard-coded and the default ``:445`` port is omitted."""
    if not env.capabilities.samba.enabled:
        return None
    if env.status != EnvStatus.running or not env.endpoints.dns_name:
        return None
    return f"Files (SMB): <code>\\\\{esc(env.endpoints.dns_name)}\\work</code>"


# The failed-step body's section ceiling: a hard cap on the cumulative rendered length of the
# per-step command + tail lines (well under Telegram's ~4096 hard limit; the meta/status/port
# lines around it are tiny). The failed-step count equals the operator's `setup:` hook count,
# which the contract does NOT cap, and continue-through-failure lets every step fail — so we
# render full detail for as many of the FIRST failed steps as fit under this ceiling (the first
# failures are usually the root cause under continue-through), then summarize the remainder with
# a single `… and N more failed` line. One step's worst case (_COMMAND_BUDGET + _TAIL_BUDGET +
# markup) is comfortably below this ceiling, so the section — header + body + summary + the tiny
# surrounding lines — stays well under 4096 at ANY failure count.
_SETUP_BUDGET = 2400

# The `Open in Headlamp` deep link's own ceiling (R5 / R-024). The link belongs to the setup-failed
# block, and its URL is `Environment.logs_url` — a contract string MINTED BY THE CONTROLLER
# (`<externalBaseUrl>/logs/<envId>`, D171), which 307-redirects to the operator's real Headlamp deep
# link. The bot holds no URL of its own and substitutes nothing: it renders what the snapshot hands
# it. That makes the realistic length small (an origin + `/logs/` + a <=57-char env id), but it is
# still an unvalidated string off the wire, so both safety rules stay: a rendered line longer than
# this ceiling is dropped entirely (a truncated href is a dead link — better no link than a broken
# one), and on the failed-STEPS branch a line that does render comes OFF the step ceiling in
# _setup_section, so that section's total stays within _SETUP_BUDGET. Counting the link in rather
# than appending it on top of _SETUP_BUDGET is what closed the 4096 overshoot in slice 085, and the
# arithmetic below still leans on it. The other branch that carries the link — a bare `Setup failed`
# with no per-step detail to charge anything against — does no such arithmetic: at one 12-char line
# plus a link capped here, it is ~415 chars against a 2400 ceiling with nothing to displace.
_HEADLAMP_LINK_BUDGET = 400

# A modest fixed cap on the per-step command line's rendered length — commands are normally
# short, but the contract puts no bound on them, so we clamp to keep the message bounded.
_COMMAND_BUDGET = 200

# A fixed per-step cap on a failed step's output-tail rendered length — independent of the step
# count, so a single failed step's command + tail can never alone exceed the section ceiling.
_TAIL_BUDGET = 600

# Per-field caps for the env-detail body's remaining free-string contributors (each off the
# contract, none bounded by it). Clamped with the same _clamp_escaped helper the setup section
# uses (keep-start, visible "…" marker) so the whole message stays well under Telegram's ~4096:
# their sum (1300) + the already-bounded setup section (~2400) + the tiny fixed markup is < 4096.
_STATUS_REASON_BUDGET = 200  # the status_reason rider on the header line
_ERROR_BUDGET = 600  # the error detail/title line (in error)
_RESTART_REASON_BUDGET = 200  # the involuntary-restart reason
_META_FIELD_BUDGET = 100  # each free string of the repo · ref · profile meta line

# The agent.notification degrade budget (R2). A malformed or over-length agent notification is
# re-sent HTML-escaped + clamped to this budget by :func:`agent_notification_degraded` so it fits
# Telegram's ~4096 rendered-char limit under the small `<b>{label}</b>` header (the env id/name is
# a few dozen chars) with generous headroom.
_NOTIFICATION_BUDGET = 3900

# The exposed-port links (R4) are the env-detail body's other unbounded contributor: the manifest
# can expose arbitrarily many app + service ports, and each link's label/url are free strings off
# the contract, so an uncapped section could push env_detail past Telegram's ~4096 (R5 / R-024).
# Mirroring the _SYNC_REPO_CAP idiom, the section clamps each line's label + url with the same
# _clamp_escaped helper and lists at most _PORT_LINKS_CAP ports, summarizing the rest as a single
# "… and N more" tail. One shown line is at most:
#     `• <a href="">` + `</a>` markup (17) + url (90) + label (30)                    = 137
# so _PORT_LINKS_CAP (3) lines + the "… and N more" tail reserve ≈ 425 chars.
#
# That reservation is reconciled against the WHOLE env_detail budget, not merely appended on top:
# the port section renders on a `running` env only (env_detail gates it exactly like the samba line
# — R4's "dump on ready": the ports are reachable only while the pod is up), so it can never share a
# message with the error line, which renders only under `env.status == error`. And _setup_section
# now counts its own inter-line newlines, so _SETUP_BUDGET is a TRUE rendered-length ceiling (a
# section of many tiny failed steps used to overshoot it by ~one char per step) — and it counts the
# `Open in Headlamp` link too (_HEADLAMP_LINK_BUDGET above): the link's cost comes off the step
# ceiling instead of riding on top of it. Back when it rode on top, a long link took this very
# error branch to 4205 rendered chars — an unrenderable message. The two mutually-exclusive
# worst-case branches therefore both close under 4096 with real headroom — measured by sweeping
# every setup-step shape (tiny steps pack the newline overhead hardest) against every per-field cap
# maxed simultaneously, across every link shape the renderer can produce: one sized exactly at
# _HEADLAMP_LINK_BUDGET (the longest _headlamp_link can emit, since anything past it is dropped
# whole), the realistic ~85-char link the controller mints (`<externalBaseUrl>/logs/<envId>`, D171 —
# the bot holds no template of its own), and no link at all. The maxima below fall on that last
# shape — the link never raises the maximum, since the steps give way by at least what it costs:
#     error branch   (error line ~600, no ports / no samba)                      max 3914  < 4096
#     running branch (ports ≈425 + samba ≈95, no error line)                     max 3839  < 4096
# See test_render.py::test_env_detail_worst_case_* for the measured, non-vacuous guards.
_PORT_LABEL_BUDGET = 30  # each link's "{name} :{port}" label
_PORT_URL_BUDGET = 90  # each link's url (href / <code> body)
_PORT_LINKS_CAP = 3  # max port links listed before the "… and N more" tail

# A per-path cap + a visible repo cap for the shared sync per-repo report (BT-04). Sync is
# clone-only, so every listed repo is a `cloned` checkout; the contract bounds neither a repo's
# `path` nor the repo count, so a pathological SyncResult could blow past Telegram's ~4096 limit.
# We clamp the path with the same _clamp_escaped helper (keep-start, visible "…") and cap the
# listed repos at _SYNC_REPO_CAP, summarizing the rest as "… and N more". Both the clamp and the
# cap live in the shared _repo_outcome_lines helper so the partial-sync and full-sync views stay
# byte-identical.
#
# Worst-case arithmetic — 15 `cloned` repos, each with a max-length path, plus the
# "Synced {env_id}" header and the "Left unapplied …" line — must sum to < 4096 rendered chars.
# The lines are `"\n".join(...)`-ed, so the joins add (#lines − 1) newline chars on top of the
# per-line bodies; with exactly _SYNC_REPO_CAP shown there is no "… and N more" tail (that line
# only appears beyond the cap, and is shorter than the full cloned line it would stand in for, so
# all-15-listed is the conservative case):
#   per cloned line = "• <b>" (5) + path (≤80) + "</b> — " (7) + "cloned" (6)
#                                                              = 98 chars   (no trailing "\n")
#   15 cloned lines = 15 × 98                                  = 1470
#   header          = "<b>Synced</b> " (14) + env_id           = 77
#                     env_ids are controller-minted Kubernetes resource names, so RFC 1123 bounds
#                     them at ≤ 63 chars; 14 + 63 = 77.
#   "Left unapplied — needs restart: " (32) + every humanized delta (all seven join to 98) = 130
#   "\n" joins      = 17 lines − 1                             = 16
#   total           = 1470 + 77 + 130 + 16 = 1693 < 4096  ✓
#   (the full-sync report omits the "Left unapplied" line and one join: 1470 + 77 + 15 = 1562.)
_SYNC_PATH_BUDGET = 80  # each repo's clamped path
_SYNC_REPO_CAP = 15  # max repos listed before the "… and N more" tail


def _clamp_escaped(raw: str, budget: int, *, keep_end: bool) -> str:
    """HTML-escape ``raw`` so the result fits ``budget`` rendered chars, marking the cut with
    a literal ``…``. We slice the **raw** string and re-``esc()`` — never the escaped HTML,
    which could split an entity like ``&amp;`` — shrinking from one end until the escaped form
    fits. ``keep_end=True`` keeps the tail's end (where an error lands), ``False`` keeps a
    command's start (commands read left-to-right). The ``…`` is literal markup, not user data,
    so only the kept body is escaped; ``budget`` reserves room for it."""
    body_budget = max(1, budget - 1)  # leave room for the leading/trailing "…"
    keep = raw
    if len(esc(keep)) <= budget:
        return esc(keep)
    # Scale the escaped overshoot back to raw chars by the current expansion ratio (esc never
    # shrinks, so the ratio is ≥1) — removing fewer raw chars than escaped overshoot avoids
    # over-trimming a wide-expanding payload (e.g. all `<`→`&lt;`) to almost nothing. Converges
    # in 1–2 passes; the len>1 guard terminates on degenerate input.
    while len(esc(keep)) > body_budget and len(keep) > 1:
        escaped = len(esc(keep))
        ratio = escaped / len(keep)
        over = max(1, min(int((escaped - body_budget) / ratio), len(keep) - 1))
        keep = keep[over:] if keep_end else keep[:-over]
    return f"…{esc(keep)}" if keep_end else f"{esc(keep)}…"


def _tail_pre(tail: str, budget: int) -> str:
    """Render an output tail as an HTML-escaped ``<pre>`` block, keeping the **end** (where
    the error lands) and prefixing a ``…`` when the tail is cut so the *rendered* (escaped)
    body fits ``budget``. Display only — never re-fetches."""
    tail = tail.rstrip("\n")
    return f"<pre>{_clamp_escaped(tail, budget, keep_end=True)}</pre>"


def _setup_section(setup: SetupStatus, logs_url: str | None) -> list[str]:
    """Render the advisory setup status as body-text lines (D040 — pure presentation).

    In-progress vs. terminal keys off **per-step ``running``**, not ``overall`` (V14): the
    worker continues through failures, so ``overall`` flips to ``failed`` the instant a step
    fails while later steps keep running. So while any step is ``running`` we show the
    in-flight command; only once nothing is running do we show the succeeded line or the
    failed steps.

    On the **failed** branch only — and independent of ``env.status`` — when the snapshot carries a
    ``logs_url``, one ``<a href>`` body line deep-links to the env pod's container logs in Headlamp
    (the controller's own short redirect link, HTML-escaped, mirroring ``tunnel_login_message``).
    ``None`` ⇒ no line — which the controller sets exactly when that redirect would 404.
    """
    running = next((s for s in setup.steps if s.status == SetupStepStatus.running), None)
    if running is not None:
        command = _clamp_escaped(running.command, _COMMAND_BUDGET, keep_end=False)
        return [f"Setup running: <code>{command}</code>"]
    if setup.overall == SetupStepStatus.succeeded:
        return ["Setup succeeded"]
    failed = [s for s in setup.steps if s.status == SetupStepStatus.failed]
    link = _headlamp_link(logs_url)
    if not failed:
        return ["Setup failed", *link]
    lines = ["Setup failed:"]
    # The Headlamp link is part of this section, so its rendered cost (its line plus the "\n" the
    # join adds) comes OFF the step ceiling instead of being appended on top of it: however long the
    # surfaced link runs, it is the failed steps that give way, never the 4096-char message limit.
    ceiling = _SETUP_BUDGET - sum(len(one) + 1 for one in link)
    # Budget-driven cap, not a fixed step count: render full detail for as many of the FIRST
    # failed steps as fit under the section ceiling, accumulating each step's rendered cost.
    # The first step is always shown (even if alone it would overshoot — its command and tail
    # are each individually bounded, so it can never exceed the ceiling). Stop adding once the
    # next step would push the running total past the ceiling, then summarize the remainder.
    used = 0
    shown = 0
    for step in failed:
        command = _clamp_escaped(step.command, _COMMAND_BUDGET, keep_end=False)
        step_lines = [f"• <code>{command}</code>"]
        if step.output_tail:
            step_lines.append(_tail_pre(step.output_tail, _TAIL_BUDGET))
        # Count each line's trailing "\n" too: the lines are "\n".join-ed into the message, so a
        # section of MANY tiny steps carries far more newline overhead than the raw line lengths
        # alone — without this, the RENDERED section overshoots _SETUP_BUDGET by ~one char per step
        # (~200 chars at the tiny-step limit), which is what let env_detail exceed 4096 (slice 072
        # review). Counting the join makes _SETUP_BUDGET a true rendered-length ceiling that the
        # per-field, error, and port-links budgets all rely on.
        cost = sum(len(line) + 1 for line in step_lines)
        if shown > 0 and used + cost > ceiling:
            break
        lines.extend(step_lines)
        used += cost
        shown += 1
    remaining = len(failed) - shown
    if remaining > 0:
        lines.append(f"… and {remaining} more failed")
    lines.extend(link)
    return lines


def _headlamp_link(logs_url: str | None) -> list[str]:
    """The one-line ``Open in Headlamp`` deep link for the setup-failed block, or no line when the
    snapshot carries no ``logs_url`` (BT-09/BT-10). Pure presentation (D040): ``logs_url`` is the
    controller's short redirect link, taken verbatim and HTML-escaped (matching
    ``tunnel_login_message``). The bot builds no URL and substitutes no token — the label still says
    Headlamp because that is where the redirect lands, but the Headlamp URL itself never reaches the
    bot.

    The link is still an unvalidated string off the wire, so the rendered line is bounded like every
    other free string in the body: past :data:`_HEADLAMP_LINK_BUDGET` there is no line at all, since
    a clamped href would be a dead link rather than a shorter one. Within the budget the line's cost
    is charged to :data:`_SETUP_BUDGET` by the caller, so the section — and the message — stays
    under Telegram's ~4096-char limit at any surfaced link length."""
    if logs_url is None:
        return []
    line = f'<a href="{esc(logs_url)}">Open in Headlamp</a>'
    if len(line) > _HEADLAMP_LINK_BUDGET:
        return []
    return [line]


def _tunnel_control(env: Environment) -> InlineKeyboardButton:
    """The dynamic tunnel control on a running env's detail keyboard (D089). When the snapshot
    tunnel is ``active`` AND a surfaced https ``url`` is present, it is an "Open tunnel" URL
    button that opens that link directly (no callback, no sub-screen). Otherwise it is a
    "Start tunnel" callback button carrying :data:`CB_TUNNEL`. Gated on tunnel state only —
    unconditional on a running env, never gated on ``code_tunnel.enabled``."""
    tunnel = env.capabilities.code_tunnel
    if tunnel.state == TunnelState.active and tunnel.url:
        return url_button("Open tunnel", tunnel.url)
    return button("Start tunnel", cb(CB_TUNNEL, env.env_id))


def _detail_buttons(env: Environment) -> list[list[InlineKeyboardButton]]:
    eid = env.env_id
    rename = button("Rename", cb(CB_RENAME, eid))
    if env.status == EnvStatus.running:
        # Four rows (BT-01): nav (tunnel control + Sessions), destructive (Stop + Delete), then
        # Sync + Rename, then the back control on its own bottom row (one lone row, allowed —
        # Rename made the non-back control count odd).
        return [
            [_tunnel_control(env), button("Sessions", cb(CB_SESSIONS, eid))],
            [button("Stop", cb(CB_STOP, eid)), button("Delete", cb(CB_DELETE, eid))],
            [button("Sync", cb(CB_SYNC, eid)), rename],
            [_BACK],
        ]
    if env.status == EnvStatus.stopped:
        # Reset (wipe /work + rebuild, reusing the env-id) is offered only on a stopped env; Reset
        # now pairs with Rename and the back control takes its own bottom row (one lone row).
        return [
            [button("Start", cb(CB_START, eid)), button("Delete", cb(CB_DELETE, eid))],
            [button("Reset", cb(CB_RESET, eid)), rename],
            [_BACK],
        ]
    if env.status == EnvStatus.error:
        # An errored env is the case Reset exists for (a wrecked checkout), but Reset is refused
        # unless the env is `stopped`, so the error keyboard offers Kill as the route there: the
        # controller's kill refuses only while op==delete, and it sets op=stop + force-removes the
        # pod, under which the env derives `stopped` as soon as the pod is gone — the error flag
        # does not hold it back (op=stop is read before the errored branch). A bring-up that failed
        # left no pod, so that Kill lands on `stopped` at once; an env errored on a dead pod (a
        # Failed phase) passes briefly through `stopping` while the force-deleted pod goes. Either
        # way it reaches `stopped`, where Reset is offered and clears the error. Kill routes through
        # its own confirm flow (CB_KILL), never an immediate kill. The two recovery controls share
        # the top row and the two housekeeping controls the second, so the back control takes its
        # own bottom row (one lone row — the four non-back controls come in an even count).
        return [
            [button("Retry", cb(CB_START, eid)), button("Kill", cb(CB_KILL, eid))],
            [button("Delete", cb(CB_DELETE, eid)), rename],
            [_BACK],
        ]
    # transient escape hatch (BT-02): a stuck env must be recoverable from the bot. The transitional
    # states (stopping/starting/provisioning) where a graceful stop is what's failing offer Kill
    # (force-remove the pod, slice-023 escape hatch) instead of Stop — as does `error` above, where
    # Kill is the way back to a stopped env. Kill routes through its own confirm flow (CB_KILL),
    # never an immediate kill. Kill is offered only where the controller accepts it — it 409s a Kill
    # while op==delete, so a `deleting` env gets Delete (re-trigger teardown) but no Kill. Delete
    # always routes through the existing confirm flow (CB_DELETE), never an immediate delete. The
    # two controls share one row so no keyboard holds more than one single-button row (BT-05). A
    # `deleting` env offers NO Rename (BT-01).
    if env.status == EnvStatus.deleting:
        return [
            [button("Delete", cb(CB_DELETE, eid)), _BACK],
        ]
    # A stopping env is already on its way to stopped (where Delete lives), so it offers only the
    # Kill escape hatch + Rename + back and NO Delete (BT-02) — deleting mid-stop is a needless
    # race. Kill pairs with Rename so the back control takes its own bottom row (one lone row).
    if env.status == EnvStatus.stopping:
        return [
            [button("Kill", cb(CB_KILL, eid)), rename],
            [_BACK],
        ]
    # provisioning / starting → Kill + Delete + (Rename, back), the slice-023 stuck-env escape
    # hatch. Rename pairs with the back control — no lone row (Kill + Delete come in an even count).
    return [
        [button("Kill", cb(CB_KILL, eid)), button("Delete", cb(CB_DELETE, eid))],
        [rename, _BACK],
    ]


def env_detail(env: Environment, *, header_word: str | None = None) -> RenderedMessage:
    """Render the env-detail block (Option A): a single status header line ``{icon} {Word}``
    (the icon always from :data:`_STATUS_EMOJI`, the word from ``header_word`` when an event
    drives the edit, else synthesized from the env's status), the de-iconed bold env id, the
    ``repo · ref · profile`` meta line, the error detail (in error), and the port links (on
    ready). The status is the header line only — there is no separate status line, so the
    icon and word each appear once.

    The ``Open in Headlamp`` line on the setup-failed branch comes from ``env.logs_url`` — the
    controller derives that link and surfaces it on the snapshot (D171), so this function needs no
    URL argument and every call site is identical. The bot configures nothing here."""
    word = header_word if header_word is not None else _status_word(env.status)
    header = f"{_status_emoji(env.status)} <b>{esc(word)}</b>"
    if env.status_reason:
        header += f" — {_clamp_escaped(env.status_reason, _STATUS_REASON_BUDGET, keep_end=False)}"
    # The bold title is the display label (name when set, else env_id, BT-04). When a name is set
    # — so the label differs from the env_id — the env_id rides a secondary identifier line below
    # it; when unset (label == env_id) that line is suppressed so the env_id is not printed twice.
    label = display_label(env)
    parts: list[str] = [header, f"<b>{esc(label)}</b>"]
    if label != env.env_id:
        parts.append(esc(env.env_id))
    meta = _clamp_escaped(env.repo, _META_FIELD_BUDGET, keep_end=False)
    if env.ref:
        meta += f" · {_clamp_escaped(env.ref, _META_FIELD_BUDGET, keep_end=False)}"
    meta += f" · {_clamp_escaped(env.profile, _META_FIELD_BUDGET, keep_end=False)}"
    parts.append(meta)
    if env.pod and env.pod.restart:
        restart = env.pod.restart
        reason = _clamp_escaped(restart.reason, _RESTART_REASON_BUDGET, keep_end=False)
        if restart.exit_code is not None:
            reason += f" (exit {restart.exit_code})"
        parts.append(f"Last restart: {reason}")
    if env.last_error and env.status == EnvStatus.error:
        detail = env.last_error.detail or env.last_error.title
        parts.append(_clamp_escaped(detail, _ERROR_BUDGET, keep_end=False))
    if env.setup is not None:
        parts.extend(_setup_section(env.setup, env.logs_url))
    # Port links render on a running env only — the ports are reachable only while the pod is up
    # (R4, "dump on ready") — so, like the samba line below, they never share a message with the
    # error line (error-only). That keeps the length-budget branches mutually exclusive: see the
    # port budget block above.
    if env.status == EnvStatus.running:
        parts.extend(_port_links(env))
    samba = _samba_line(env)
    if samba is not None:
        parts.append(samba)
    return RenderedMessage("\n".join(parts), _detail_buttons(env))


def delete_confirm(env_id: str, label: str) -> RenderedMessage:
    text = (
        f"Delete <b>{esc(label)}</b>?\n"
        "This removes the pod, the env storage, the LB IP and <code>.home</code> DNS. "
        "The shared home is kept."
    )
    buttons = [
        [button("Yes, delete", cb(CB_DELETE_OK, env_id)), button("« Back", cb(CB_ENV, env_id))]
    ]
    return RenderedMessage(text, buttons)


def reset_confirm(env_id: str, label: str) -> RenderedMessage:
    """Confirm a reset before wiping the env's working tree. Reset clears ``/work`` and rebuilds
    it from the on-disk manifest (reusing the same env-id), then brings the env back up — both
    consequences are stated so the operator is not surprised. No shared-home line: reset never
    touches the shared home, so naming it would only add noise. The cancel mirrors the other
    confirm dialogs, routing back to the env detail (``cb(CB_ENV, env_id)``) rather than the env
    list like the shared ``_BACK`` (``cb(CB_MENU, "ls")``): they share the ``« Back`` label and
    differ only in target."""
    text = (
        f"Reset <b>{esc(label)}</b>?\n"
        "This wipes <code>/work</code> and rebuilds it from the manifest — any uncommitted "
        "changes are lost. The env then starts back up."
    )
    buttons = [
        [button("Yes, reset", cb(CB_RESET_OK, env_id)), button("« Back", cb(CB_ENV, env_id))]
    ]
    return RenderedMessage(text, buttons)


def stop_confirm(env_id: str, label: str) -> RenderedMessage:
    """Confirm a stop before tearing the env's pod down. Stop is graceful — it removes the pod
    but keeps the env, which can be started again — so the copy names that consequence. The cancel
    routes back to the env detail (``cb(CB_ENV, env_id)``), mirroring the other confirm dialogs."""
    text = (
        f"Stop <b>{esc(label)}</b>?\n"
        "This tears the pod down; the env can be started again."
    )
    buttons = [
        [button("Yes, stop", cb(CB_STOP_OK, env_id)), button("« Back", cb(CB_ENV, env_id))]
    ]
    return RenderedMessage(text, buttons)


def kill_confirm(env_id: str, label: str) -> RenderedMessage:
    """Confirm a force-kill before the controller force-removes the env's pod. Kill is the recovery
    control, raised from two kinds of env: a transitional one a graceful stop can't unstick (the
    slice-023 escape hatch) and an errored one, where Kill is the route back to `stopped` and hence
    to Reset (slice 095). The copy is stronger and distinct from Stop's — it names the forced pod
    removal — and stays generic across both callers. The cancel routes back to the env detail
    (``cb(CB_ENV, env_id)``), mirroring the other confirm dialogs."""
    text = (
        f"Kill <b>{esc(label)}</b>?\n"
        "This force-removes the pod to recover a stuck env; the env can be started again."
    )
    buttons = [
        [button("Yes, kill", cb(CB_KILL_OK, env_id)), button("« Back", cb(CB_ENV, env_id))]
    ]
    return RenderedMessage(text, buttons)


def rename_prompt(env_id: str, label: str) -> RenderedMessage:
    """The rename free-text **capture** prompt (BT-01), edited in place onto the env-detail
    message: a short instruction to send the new name as a message, a **Clear** control (rename
    with an empty name → reset to the env id), and ``« Back`` (cancel → re-show the detail). This
    is a capture, not a ``Yes, <verb>`` gate — there is no affirmative button; the operator's typed
    text is the input. The ``label`` is the env's current display name (or env_id) so the prompt
    names what is being renamed. Plain-text labels (Clear / « Back) per the minimal-emoji rule."""
    text = (
        f"Rename <b>{esc(label)}</b>\n"
        "Send the new name as a message, or Clear to reset to the env id."
    )
    buttons = [
        [
            button("Clear", cb(CB_RENAME_CLEAR, env_id)),
            button("« Back", cb(CB_ENV, env_id)),
        ]
    ]
    return RenderedMessage(text, buttons)


# --- retiring a spent rename prompt (D173) ----------------------------------------------
#
# Both of these replace a rename prompt whose conversation has ended, and both exist because the
# prompt's ``Clear`` is **dead** by then: ``renclr:`` is registered only in the conversation's
# AWAITING_NAME state, so after END it reaches the catch-all callback handler, which has no
# ``renclr`` branch — it acks and does nothing. They differ on whether the prompt's ``« Back``
# also has to go, and that turns on **whether the live view moved off this message**:
#
# - :func:`renamed_line` — a typed rename SUCCEEDED, so the live env card is now the edited
#   placeholder BELOW the operator's typed message and this prompt is stranded above it. Here
#   ``« Back`` (``e:<env_id>``) is not merely spare but harmful: it routes to the env detail,
#   which re-tracks the message it was tapped on, and tracking is latest-wins per chat — one tap
#   would re-point every later lifecycle edit at this stale message above the live card. So the
#   superseded message is **consumed**: button-less, no dead control and nothing that can
#   re-capture the tracking, by construction.
# - :func:`rename_not_applied` — a terminal refusal created NO card, so this message is still the
#   env's only and still-tracked one. Its ``« Back`` re-tracks the id it already holds (a no-op)
#   and re-renders the detail: a working recovery control, not a hazard. Dropping it too would
#   leave the operator on a button-less dead end with no route back to the env, so only the dead
#   ``Clear`` is retired and the navigation is kept.
#
# Nothing is deleted — the bot has no delete path.


def renamed_line(label: str) -> RenderedMessage:
    """The **consumed** rename prompt after a successful typed rename: what happened, and — because
    the live card has moved below it — no controls at all (see the note above). ``label`` is the
    env's new display label (its name when set, else the env_id — so a typed whitespace-only name,
    which the controller treats as a clear, reads as the env_id)."""
    return RenderedMessage(f"Renamed to <b>{esc(label)}</b>.")


def rename_not_applied(env_id: str) -> RenderedMessage:
    """The rename prompt after a **terminal** rename refusal (anything but the ``name-conflict``
    retry, which leaves the prompt live). The refusal itself is rendered separately; this retires
    the prompt's now-dead ``Clear`` while **keeping** its ``« Back`` → that env's detail. Nothing
    superseded this message — no card was created — so it is still the env's tracked view, and
    stripping its navigation would strand the operator (see the note above)."""
    return RenderedMessage("Rename not applied.", [[button("« Back", cb(CB_ENV, env_id))]])


def deleted(env_id: str, label: str, repo: str = "") -> RenderedMessage:
    """The terminal 'deleted' line. The ``label`` (the display name when set, else the env_id) is
    the scoping word; ``repo`` is shown when known (surface ② event); no buttons, so editing a
    tracked message clears its keyboard. ``env_id`` is kept as the tracking/callback key."""
    text = f"🗑️ <b>Deleted</b> {esc(label)}"
    if repo:
        text += f"\n{esc(repo)}"
    return RenderedMessage(text)


def agent_notification(env_id: str, label: str, message: str) -> RenderedMessage:
    """An `agent.notification` broadcast: a minimal ``<b>{label}</b>`` scoping label (the display
    name when set, else the env_id, escaped) followed by the agent's ``message`` passed through
    **verbatim** so its own Telegram HTML markup renders. The message body is deliberately *not*
    escaped — malformed HTML from the agent is the agent's problem. One inline ``Open`` button
    (BT-06) routes to that env's detail (``CB_ENV``, keyed on the env_id, reusing the existing
    env-detail callback), no decorative emoji."""
    return RenderedMessage(
        f"<b>{esc(label)}</b>\n{message}",
        [[button("Open", cb(CB_ENV, env_id))]],
    )


def agent_notification_degraded(env_id: str, label: str, message: str) -> RenderedMessage:
    """The **degraded** ``agent.notification`` fallback (R2), used only when the verbatim send
    raises a Telegram ``BadRequest`` (malformed markup, or an over-length body): the agent's
    ``message`` is HTML-escaped — so broken markup can no longer raise — and clamped to
    :data:`_NOTIFICATION_BUDGET`, under the same ``<b>{label}</b>`` scoping header and single
    ``Open`` button (:data:`CB_ENV`) as :func:`agent_notification`. A degraded ping still
    arrives; a well-formed, in-budget notification never reaches here (it took the verbatim
    path)."""
    body = _clamp_escaped(message, _NOTIFICATION_BUDGET, keep_end=False)
    return RenderedMessage(
        f"<b>{esc(label)}</b>\n{body}",
        [[button("Open", cb(CB_ENV, env_id))]],
    )


# --- dead-weight repo copies (slice 058) ------------------------------------------------


def deadweight_notification(env: Environment) -> RenderedMessage:
    """The standalone dead-weight-copies notification (slice 058) — broadcast fresh when an env
    starts carrying ≥1 reported dead-weight repo copy, and re-rendered in place after each cleanup.
    Distinct from the tracked env-detail card, so it carries its OWN callback verbs, never
    :data:`CB_ENV` env-detail nav (which would re-track/orphan that card).

    One Delete control per reported copy, each addressed ``<envtok>:<index>`` — a short
    env-scoping token + the copy's INDEX into ``env.dead_weight_copies``. The copy's on-disk
    ``location`` is an unbounded path and the env id would overflow 64 bytes at a max-slug env, so
    both stay out of the ``callback_data``: the handler stashes ``(env_id, label, copies)`` keyed
    by the token when this renders and resolves the index against the copies the operator SAW
    (D146). The button label distinguishes the copy by its ``repo`` display identity.

    When no copies remain (re-rendered after the last cleanup) it becomes a terminal 'cleaned' line
    with NO button — an env-detail nav button would re-track the detail card."""
    label = display_label(env)
    copies = env.dead_weight_copies
    if not copies:
        return RenderedMessage(f"Dead-weight repo copies for <b>{esc(label)}</b> — all cleaned up.")
    token = envtok(env.env_id)
    lines = [
        f"<b>Dead-weight repo copies</b> for <b>{esc(label)}</b>",
        "These repo copies are left over and no longer used — delete any you don't need:",
    ]
    rows: list[list[InlineKeyboardButton]] = []
    for i, copy in enumerate(copies):
        lines.append(f"• <b>{esc(copy.repo)}</b> — <code>{esc(copy.location)}</code>")
        rows.append([button(f"Delete {copy.repo}", cb2(CB_DEADWEIGHT, token, str(i)))])
    return RenderedMessage("\n".join(lines), rows)


def deadweight_confirm(env_id: str, index: str, copy: DeadWeightCopy) -> RenderedMessage:
    """Confirm deleting one dead-weight repo copy (slice 058). Names exactly which copy (its
    ``repo`` display identity) and where it is (its ``location``) so the operator is not surprised —
    the affirmative follows the ``Yes, <verb>`` pattern (``Yes, delete``). The copy is addressed
    ``<envtok>:<index>`` (resolved from the per-chat stash at cleanup time, D146); ``« Back`` goes
    back to the notification via the env-id-inline :data:`CB_DEADWEIGHT_BACK`, not env nav."""
    text = (
        f"Delete dead-weight copy <b>{esc(copy.repo)}</b>?\n"
        f"This removes <code>{esc(copy.location)}</code>."
    )
    buttons = [
        [
            button("Yes, delete", cb2(CB_DEADWEIGHT_OK, envtok(env_id), index)),
            button("« Back", cb(CB_DEADWEIGHT_BACK, env_id)),
        ]
    ]
    return RenderedMessage(text, buttons)


def deadweight_gone(label: str) -> RenderedMessage:
    """The terminal 'already cleaned' state (slice 058): the dead-weight copy the operator tapped is
    no longer reported (already cleaned, or its index shifted under a concurrent cleanup). No button
    — a terminal line with no env-detail nav (which would re-track/orphan the detail card)."""
    return RenderedMessage(
        f"That dead-weight copy for <b>{esc(label)}</b> has already been cleaned up."
    )


# --- code-tunnel ------------------------------------------------------------------------


def tunnel_login_message(status: TunnelStatus) -> RenderedMessage:
    """The one-off device-login message (BT-04) posted when a Start-tunnel tap reports
    ``login_required`` — the live :class:`TunnelStatus` carries the device-login
    ``verification_uri`` + ``user_code`` (and an optional ``expires_at``), which the env
    snapshot does not. Button-less (no Refresh): after logging in the operator taps "Start
    tunnel" again. Operator-facing data is HTML-escaped."""
    text = (
        "<b>Device login required</b> (one-time, shared across all envs)\n"
        f"Open <a href=\"{esc(status.verification_uri)}\">{esc(status.verification_uri)}</a>\n"
        f"Enter code: <code>{esc(status.user_code)}</code>"
    )
    if status.expires_at:
        text += f"\nExpires: {esc(status.expires_at.isoformat())}"
    return RenderedMessage(text)


# --- sessions ---------------------------------------------------------------------------


def _relative_age(then: datetime, now: datetime) -> str:
    """A coarse single-unit relative age of ``then`` measured against ``now`` — the largest
    unit that fits (minutes / hours / days), with correct singular/plural and no "ago" suffix;
    "just now" under a minute. Pure: ``now`` is caller-supplied so the result is deterministic
    (still no wall-clock read). A naive (tz-less) ``then``/``now`` is defensively treated as UTC
    so the renderer never crashes on a tz-naive ``last_activity_at`` (the subtraction would
    otherwise raise on mixed naive/aware datetimes). A future ``then`` (negative delta) reads as
    "just now"."""
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    total_seconds = (now - then).total_seconds()
    minutes = int(total_seconds // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} minute" + ("" if minutes == 1 else "s")
    hours = minutes // 60
    if hours < 24:
        return f"{hours} hour" + ("" if hours == 1 else "s")
    days = hours // 24
    return f"{days} day" + ("" if days == 1 else "s")


def _display_cwd(cwd: str) -> str:
    """Render a recorded absolute cwd in the operator-facing relative-under-``/work`` form (D087):
    a cwd beginning with the literal prefix ``/work/`` shows the segment after it
    (``/work/DesignAssistant`` → ``DesignAssistant``, ``/work/a/b`` → ``a/b``); ``/work`` itself
    and any non-``/work`` cwd (``/home/me``, ``/tmp/x``, the non-match ``/workshop``) render the
    absolute path verbatim. The trailing slash on the prefix is load-bearing — it keeps ``/work``
    and ``/workshop`` from being mistaken for children of ``/work``. Display-only: the bot never
    stores, matches, or sends cwd, so this never feeds back into anything. Mirrors the worker's
    ``displayCwd`` (``worker/internal/sessioncli/display.go``), including the degenerate-``/work/``
    guard — strip only when a non-empty segment follows the prefix, so a bare ``/work/`` renders
    verbatim rather than as an empty string."""
    prefix = "/work/"
    if cwd.startswith(prefix):
        rest = cwd[len(prefix) :]
        if rest:
            return rest
    return cwd


def sessions_view(
    env_id: str, sessions: list[SessionView], *, now: datetime
) -> RenderedMessage:
    """The Sessions list for a running env — one block per session + per-session Stop/Clear,
    plus Start-new / Refresh / Back. A transient sub-view edited in place off the env-detail
    message. ``summary`` is never rendered (the controller strips it). Operator data
    (names / cwd) is HTML-escaped in the body; button labels carry the raw name (Telegram button
    text is plain, not parse_mode=HTML). ``now`` is caller-supplied so each session's last-activity
    relative age renders deterministically (the renderer stays pure — no wall-clock read)."""
    back = button("« Back", cb(CB_ENV, env_id))
    start_new = button("Start new", cb(CB_SESSION_START, env_id))
    refresh = button("Refresh", cb(CB_SESSIONS, env_id))
    if not sessions:
        return RenderedMessage(
            "<b>No sessions</b>\nNo sessions yet — start one below.",
            [[start_new, refresh], [back]],
        )
    # Each Stop/Clear addresses its session by INDEX into this exact list, under the env's token —
    # the handler stashes ``(env_id, sessions)`` keyed by that token when it renders, resolving the
    # name from the stash on tap (D146); the env id stays out of the ≤64-byte callback_data.
    token = envtok(env_id)
    lines = [f"<b>Sessions</b> ({len(sessions)})"]
    rows: list[list[InlineKeyboardButton]] = []
    for i, s in enumerate(sessions):
        lines.append(f"• <b>{esc(s.name)}</b> — {esc(s.state.value)}")
        lines.append(
            f"<code>{esc(_display_cwd(s.cwd))}</code> · "
            f"{esc(_relative_age(s.last_activity_at, now))}"
        )
        rows.append(
            [
                button(f"Stop {s.name}", cb2(CB_SESSION_STOP, token, str(i))),
                button(f"Clear {s.name}", cb2(CB_SESSION_CLEAR, token, str(i))),
            ]
        )
    rows.append([start_new, refresh])
    rows.append([back])
    return RenderedMessage("\n".join(lines), rows)


def launch_cwd_picker(env_id: str, cwds: list[str]) -> RenderedMessage:
    """The launch-folder picker shown when Start-new has candidate folders (BT-01/BT-02). One
    tappable row per candidate, addressed by its **index** into ``cwds`` (the handler stashes the
    list in ``chat_data`` and resolves the index on tap), then a ``« Back`` → the Sessions list
    (``cb(CB_SESSIONS, env_id)``, matching the session stop/clear confirms).

    The candidates arrive **already** ``/work``-relative (D087 display form), so each row's button
    label is the candidate path **verbatim** — not passed through ``_display_cwd`` (that helper is
    for the absolute recorded cwds on the session-list lines). Button labels are plain text
    (Telegram button text is not parse_mode=HTML), so the raw path is the label. Candidates render
    in the order given (primary first); there is no synthetic ``/work`` / default entry. The body
    text carries no candidate paths (only the title + prompt), so it needs no per-path escaping."""
    # Each folder is addressed by its INDEX into ``cwds`` under the env's token — the handler
    # stashes ``(env_id, cwds)`` keyed by that token and resolves the index on tap (D146). The
    # « Back is an env-id-inline single-arg verb (an entry point back to the Sessions list).
    token = envtok(env_id)
    text = "\n".join(["<b>Launch folder</b>", "Tap a folder to launch in:"])
    rows = [[button(cwd, cb2(CB_SESSION_CWD, token, str(i)))] for i, cwd in enumerate(cwds)]
    rows.append([button("« Back", cb(CB_SESSIONS, env_id))])
    return RenderedMessage(text, rows)


def session_stop_confirm(env_id: str, index: str, name: str) -> RenderedMessage:
    """Confirm stopping the session at ``index`` in the stashed list (its ``name`` is resolved
    from the stash for display). The affirmative re-uses the same ``<envtok>:<index>`` addressing
    as the list button, so the confirmed stop resolves the exact session the operator saw; the
    « Back is the env-id-inline route to the Sessions list (D146)."""
    text = (
        f"Stop session <b>{esc(name)}</b>?\n"
        "This removes the session and its slot; it won't be restored."
    )
    buttons = [
        [
            button("Yes, stop", cb2(CB_SESSION_STOP_OK, envtok(env_id), index)),
            button("« Back", cb(CB_SESSIONS, env_id)),
        ]
    ]
    return RenderedMessage(text, buttons)


def session_clear_confirm(env_id: str, index: str, name: str) -> RenderedMessage:
    """Confirm clearing the session at ``index`` in the stashed list (its ``name`` resolved from
    the stash for display); addressing mirrors :func:`session_stop_confirm` (D146)."""
    text = (
        f"Clear session <b>{esc(name)}</b>?\n"
        "This abandons the conversation and starts a fresh one with a new id."
    )
    buttons = [
        [
            button("Yes, clear", cb2(CB_SESSION_CLEAR_OK, envtok(env_id), index)),
            button("« Back", cb(CB_SESSIONS, env_id)),
        ]
    ]
    return RenderedMessage(text, buttons)


# --- sync -------------------------------------------------------------------------------

# Lightly humanized labels for the restart-needed field classes (RestartDeltaField slugs).
# Keyed by the slug's STRING value so it resolves both a RestartDeltaField member (a StrEnum
# compares equal to its value, and `.get(member)` hashes to the same key) and the raw `str`
# read off the 409 problem body's `restartNeeded` extension. An unknown/future slug falls back
# to itself (REQ-12) — same `.get(...)`-with-fallback idiom as `_status_word`.
_DELTA_LABEL = {
    "profile": "profile",
    "services": "services / sidecars",
    "ports": "exposed ports",
    "secrets": "secret mappings",
    "github": "GitHub access",
    "memory": "memory",
    "tools": "tool sidecars",
}


def _humanize_delta(slug: object) -> str:
    """A short human label for one restart-needed field class, robust to unknown/future
    slugs (renders an unrecognized slug as itself rather than raising)."""
    return _DELTA_LABEL.get(str(slug), str(slug))


def _humanize_deltas(deltas: list) -> str:
    return ", ".join(_humanize_delta(d) for d in deltas)


def sync_restart_dialog(env_id: str, label: str, restart_needed: list) -> RenderedMessage:
    """The three-option needs-restart dialog (BT-02). States a restart is needed and what is
    changing (the humanized ``restartNeeded`` field classes), with three buttons — sync +
    restart, sync only (no restart), abort. Mirrors ``delete_confirm``'s two-step keyboard
    style; abort reuses ``cb(CB_ENV, env_id)`` (back to the env detail). The ``label`` is the
    display name when set, else the env_id (BT-04); ``env_id`` stays the callback key."""
    text = (
        f"<b>Restart needed</b> for <b>{esc(label)}</b>\n"
        "These manifest changes need a pod restart to take effect:\n"
        f"{esc(_humanize_deltas(restart_needed))}\n\n"
        "Choose how to sync:"
    )
    buttons = [
        [button("Sync + restart", cb(CB_SYNC_RESTART, env_id))],
        [button("Sync only (no restart)", cb(CB_SYNC_ONLY, env_id))],
        [button("« Back", cb(CB_ENV, env_id))],
    ]
    return RenderedMessage(text, buttons)


def _repo_outcome_lines(result: SyncResult) -> list[str]:
    """The per-repo outcome body lines shared by every sync presentation: one line per repo
    (``path`` + ``cloned``, the only outcome — sync is clone-only, a present checkout is omitted
    from the result), or a single 'nothing needed cloning' fallback when the result carries no
    repos. The SINGLE rendering of this data — both the in-place sync-result sub-view and the
    post-restart follow-up emit it, so the operator sees identical lines from a partial-sync and a
    full-sync (no second presentation).

    Bounded (BT-04): each ``path`` is clamped, and the listed repos are capped at
    ``_SYNC_REPO_CAP`` with a '… and N more' tail beyond that — both clamp and cap live here so
    the two callers stay byte-identical."""
    if not result.repos:
        return ["Nothing to clone — all repos already present."]
    lines = []
    shown = result.repos[:_SYNC_REPO_CAP]
    for repo in shown:
        path = _clamp_escaped(repo.path, _SYNC_PATH_BUDGET, keep_end=False)
        lines.append(f"• <b>{path}</b> — {esc(repo.outcome.value)}")
    remaining = len(result.repos) - len(shown)
    if remaining > 0:
        lines.append(f"… and {remaining} more")
    return lines


def sync_result_view(env_id: str, label: str, result: SyncResult) -> RenderedMessage:
    """The in-place sync-result sub-view (BT-04, BT-06). One line per cloned repo (its ``path``
    + ``cloned``) and, when ``restart_needed`` is non-empty (a partial-sync), a 'left unapplied —
    needs restart: …' line listing the humanized field classes. Carries a
    ``« Back → cb(CB_ENV, env_id)`` back control — edited in place off the detail message,
    mirroring ``sessions_view``. The ``label`` heads the view (display name when set, else the
    env_id, BT-04); ``env_id`` stays the back-control callback key."""
    lines = [f"<b>Synced</b> {esc(label)}", *_repo_outcome_lines(result)]
    if result.restart_needed:
        lines.append(
            f"Left unapplied — needs restart: {esc(_humanize_deltas(result.restart_needed))}"
        )
    return RenderedMessage("\n".join(lines), [[button("« Back", cb(CB_ENV, env_id))]])


def sync_outcomes_report(env_id: str, label: str, result: SyncResult) -> RenderedMessage:
    """The button-less per-repo outcomes report a sync-with-restart **consumes its tapped dialog
    message into** (BT-05, D173): the dialog becomes the report in place, and the refreshed env
    card is re-sent below it as the bottom-most, tracked message. It reuses
    :func:`_repo_outcome_lines` so the operator sees the SAME per-repo lines a partial-sync
    already produces. No navigation control — that is what makes it safe to consume a superseded
    message into: a ``« Back`` → ``CB_ENV`` control would route to the env-detail handler and
    re-track this report's message, orphaning the env card below it. The ``label`` heads the
    report (display name when set, else the env_id, BT-04)."""
    lines = [f"<b>Synced</b> {esc(label)}", *_repo_outcome_lines(result)]
    return RenderedMessage("\n".join(lines))


# --- capacity ---------------------------------------------------------------------------

# k8s memory quantities reach the bot in mixed units (Ki / Mi / Gi / a bare byte count) straight
# off the controller — every capacity figure is typed `str` on the contract — so the capacity view
# normalises them to one uniform Gi display (R10 / #102). Binary suffixes are powers of 1024,
# decimal suffixes powers of 1000; a bare number is bytes. Multi-char binary suffixes precede the
# single-char decimal ones so the endswith scan matches `Mi` before `M`, `Ki` before `k`, etc.
_MEMORY_UNIT_FACTORS = {
    "Ki": 1024,
    "Mi": 1024**2,
    "Gi": 1024**3,
    "Ti": 1024**4,
    "Pi": 1024**5,
    "Ei": 1024**6,
    "k": 1000,
    "M": 1000**2,
    "G": 1000**3,
    "T": 1000**4,
    "P": 1000**5,
    "E": 1000**6,
    "m": 1e-3,
    "u": 1e-6,
    "n": 1e-9,
}
_GIB = 1024**3


def _to_gi(quantity: str) -> str:
    """Normalise a k8s memory quantity string to a uniform ``Gi`` display rounded to one decimal
    (R10). Handles the binary (``Ki``/``Mi``/``Gi``/…) and decimal (``k``/``M``/``G``/…) suffixes
    and a bare byte count. Robust like :func:`_humanize_delta` / :func:`display_label_or`: an
    unparseable or unexpected quantity is returned verbatim rather than raising, so a surprise
    value from the controller never crashes the capacity view."""
    text = quantity.strip()
    factor: float = 1
    number = text
    for suffix, unit_factor in _MEMORY_UNIT_FACTORS.items():
        if text.endswith(suffix):
            factor = unit_factor
            number = text[: -len(suffix)]
            break
    try:
        value = float(number)
    except ValueError:
        return quantity
    return f"{value * factor / _GIB:.1f}Gi"


def capacity_view(cap: CapacityView, labels: dict[str, str]) -> RenderedMessage:
    """The node-capacity view. ``labels`` maps env_id → display label (built by the handler from
    ``list_environments``, since a :class:`CapacityEnvironment` carries no ``name``, A1); a
    capacity env absent from the map falls back to its env_id so a missing join never blanks a
    row (BT-04). Every memory figure is normalised to a uniform Gi display via :func:`_to_gi`
    (R10) — no mixed Ki/Mi units."""
    parts = [
        f"<b>Capacity</b> · {esc(cap.node)}",
        f"Allocatable: <b>{esc(_to_gi(cap.allocatable_memory))}</b>",
        f"Running total: <b>{esc(_to_gi(cap.running_total_memory))}</b>",
        f"Available: <b>{esc(_to_gi(cap.available_memory))}</b>",
    ]
    if cap.environments:
        parts.append("")
        parts.append("Environments:")
        for e in cap.environments:
            label = labels.get(e.env_id, e.env_id)
            parts.append(f"• {esc(label)} — {esc(e.status.value)} — {esc(_to_gi(e.memory_limit))}")
    return RenderedMessage("\n".join(parts), [[button("« Back", cb(CB_MENU, "help"))]])


# --- synchronous refusals (R6) ----------------------------------------------------------

# The one "that didn't land, try again" line, shared by the two places where the bot has nothing
# operator-facing to say about a failure: the last-resort error notice and an `internal` refusal,
# whose problem detail is deliberately not shown. One string keeps the two in one voice.
_RETRY_LINE = "That action didn't go through. Please try again in a moment."


def refusal(problem: Problem) -> str:
    """Render a controller problem+json refusal inline (admission 409, namespace 403,
    validation 422, …) directly from the response — not as a separate event.

    Every problem type's ``detail`` is curated operator-facing copy and renders verbatim —
    except ``internal``, the one type whose detail describes what broke *inside* the controller
    (an upstream client's error repr, say) rather than what the operator should do. That detail
    is never rendered: an ``internal`` refusal shows the controller's title plus the generic
    retry line, the same voice :func:`something_went_wrong` uses. The suppression is keyed on the
    type, not on the shape of the text, so it holds for whatever an ``internal`` problem carries
    next; an unrecognised type keeps rendering its detail (the default)."""
    lines = [f"<b>{esc(problem.title)}</b>"]
    if problem.type == ProblemType.internal:
        lines.append(_RETRY_LINE)
    elif problem.detail:
        lines.append(esc(problem.detail))
    extra = problem.model_extra or {}
    if problem.type == "admission-blocked":
        node = extra.get("node")
        running = extra.get("runningEnvironments")
        cap = extra.get("maxEnvironments")
        if node is not None and running is not None and cap is not None:
            lines.append(f"Node <b>{esc(node)}</b> is at capacity ({esc(running)}/{esc(cap)}).")
        lines.append("Stop or delete an env, then try again.")
    elif problem.type == "name-conflict":
        # A duplicate display name (BT-09): a bot-authored line alongside the controller's problem
        # detail, mirroring the admission-blocked special case. The rename flow stays awaiting so
        # the next typed name is a retry (handled in the dispatcher).
        lines.append("That name is already used by another environment — try a different one.")
    return "\n".join(lines)


def something_went_wrong() -> str:
    """The last-resort error notice (R1): the text the PTB error handler posts when an otherwise-
    unhandled exception escapes a handler, so a failed action always yields operator-visible
    feedback instead of a silently dismissed spinner. Deliberately generic — a genuine controller
    refusal renders its specific problem via :func:`refusal`; this is only the net for the rest."""
    return f"<b>Something went wrong</b>\n{_RETRY_LINE}"


def view_expired() -> RenderedMessage:
    """The stale-tap recovery terminal for a token-addressed ``cb2`` action whose per-chat stash is
    gone (D146). A two-argument session / launch-cwd / dead-weight button carries only
    ``<envtok>:<index>`` — the env id is out of the inline data — so once the stash that keyed the
    token is evicted or lost (a bot restart drops the in-memory ``chat_data``), the token can no
    longer recover the env id. The tap therefore degrades to a **non-env-specific** recovery — a
    terminal line + an Envs control back to the env list — and NEVER acts (it can't act on the
    wrong env because it resolves to no env at all). This is the accepted 64-byte-fit tradeoff,
    consistent with the bot's stale-tap-recovery posture (R4)."""
    return RenderedMessage(
        "That view has expired — open Envs to continue.",
        [[button("Envs", cb(CB_MENU, "ls"))]],
    )
