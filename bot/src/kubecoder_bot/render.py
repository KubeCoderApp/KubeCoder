"""Pure rendering: turn controller objects/events into Telegram messages + inline
keyboards. No I/O, no state — every function here takes data and returns a
:class:`RenderedMessage`, so the whole presentation layer is trivially unit-testable.

Click-first (D040): everything actionable is a button carrying a compact ``callback_data``
(``<verb>:<arg>``, ≤64 bytes — Telegram's inline-button limit, enforced at construction by
:func:`_guard_callback_data`). Repo picks are addressed ``<verb>:<gentoken>:<index>`` — a per-render
generation token plus an index into the chat's ephemeral candidate list (repo names can be long, and
a superseded picker's tap must miss rather than resolve its index against a rewritten list, #269);
single-arg env actions embed the bounded ``envId``
directly; and the two-argument env sub-item actions (session detail, session stop,
launch-cwd pick) are addressed ``<verb>:<envtok>:<index>`` — a short env-scoping token
(:func:`envtok`) plus an index into a per-chat stash keyed by that token, so a max-slug env id
never overflows 64 bytes and a stale/foreign tap can never resolve to another env (D146).
Buttons are :class:`telegram.InlineKeyboardButton`; :class:`RenderedMessage` carries the rows,
which the send/edit path wraps in an :class:`~telegram.InlineKeyboardMarkup`.
"""

from __future__ import annotations

import hashlib
import html
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, ReplyKeyboardMarkup

from kubecoder_contracts import (
    CapacityView,
    ClientItem,
    ClientSource,
    Environment,
    EnvIssue,
    EnvMode,
    EnvStatus,
    IssueSeverity,
    PendingClientEnrollment,
    Problem,
    ProblemType,
    RepoItem,
    SessionView,
    SetupStatus,
    SetupStepStatus,
    Timer,
    TimerFailure,
    TimerFailureOutcome,
    TimerFailureReason,
    TimerForcedStop,
    TimerSuccess,
    TunnelState,
    TunnelStatus,
    visible_name_key,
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

CB_MENU = "m"  # m:create | m:ls | m:stopped | m:tmr | m:cap | m:home | m:help
CB_REPO = "r"  # r:<gentoken>:<index> — pick a repo from the picker generation `gentoken`
CB_REPO_OK = "rok"  # rok:<gentoken>:<index> — confirmed create of a picked repo
CB_REPO_BACK = "rbk"  # rbk:<gentoken> — back from the confirm to the picker generation it came from
CB_ENV = "e"  # e:<envId> — env detail (back to its card's list, else the active list)
CB_ENV_STOPPED = "es"  # es:<envId> — env detail opened from the Stopped list (back to that list)
CB_STOP = "stop"  # stop:<envId> — ask to confirm a stop
CB_STOP_OK = "stopok"  # stopok:<envId> — confirmed stop
CB_KILL = "kill"  # kill:<envId> — ask to confirm a force-kill (transitional escape hatch)
CB_KILL_OK = "killok"  # killok:<envId> — confirmed force-kill
CB_START = "start"  # start:<envId> (also "retry" from error)
CB_DELETE = "del"  # del:<envId> — ask to confirm
CB_DELETE_OK = "delok"  # delok:<envId> — confirmed delete
CB_RESET = "rst"  # rst:<envId> — ask to confirm a reset
CB_RESET_OK = "rstok"  # rstok:<envId> — confirmed reset (wipe the env's storage + rebuild)
CB_TUNNEL = "tnl"  # tnl:<envId> — start the tunnel (then re-render the env detail)
CB_SESSIONS = "ses"  # ses:<envId> — open the sessions list (env-id inline: entry point)
CB_SESSIONS_HEADLESS = "sesh"  # sesh:<envId> — open the headless screen (env-id inline like ses)
CB_SESSION = "sesd"  # sesd:<envtok>:<ref> — one session's detail (render-only, by stash ref)
CB_SESSION_START = "sesn"  # sesn:<envId> — start a new session (open the launch-folder picker)
CB_SESSION_CWD = "sescw"  # sescw:<envtok>:<index> — pick a launch folder by stash index
CB_SESSION_STOP = "sess"  # sess:<envtok>:<ref> — ask to confirm stop (session by stash ref)
CB_SESSION_STOP_OK = "sessok"  # sessok:<envtok>:<ref> — confirmed stop
CB_RESTART = "rt"  # rt:<envId> — ask to confirm a restart (apply the on-disk config)
CB_RESTART_OK = "rtok"  # rtok:<envId> — confirmed restart
CB_RENAME = "ren"  # ren:<envId> — open the rename free-text capture prompt
CB_RENAME_CLEAR = "renclr"  # renclr:<envId> — clear the display name (rename with an empty name)
# The one control the issues notification carries (D165). Its action is the env-level BULK repo
# cleanup, so there is nothing to select: the env id rides inline like every other single-arg verb,
# and no per-chat stash addresses it. That is what lets the notification stay a fresh, untracked
# broadcast while remaining cross-env safe — a stale tap carries its own env id, so it acts on the
# env the operator saw or, the endpoint being idempotent, on an env with nothing left to remove.
# Deliberately NOT CB_ENV: env-detail nav on this message would re-track the detail card onto the
# notification and orphan the real one.
CB_CLEANUP = "cln"  # cln:<envId> — remove all of the env's dead-weight repo copies
# The clients screen (187). A named client is not scoped by an env — there is none to derive a
# token from — and its name is proposed by the enrolling machine, so it is neither bounded enough
# to ride inline nor addressable by ``envtok``: the three verbs that address ONE client carry a
# per-render GENERATION token plus an index into the list that render stashed, the /create picker's
# form (D146 form 3). The list verb itself addresses nothing and carries no arg at all.
CB_CLIENTS = "cl"  # cl — the clients list (bodyless: the whole named set, nothing to address)
CB_CLIENT = "cld"  # cld:<gentoken>:<index> — one client's detail (render-only, by stash index)
CB_CLIENT_REVOKE = "clrv"  # clrv:<gentoken>:<index> — ask to confirm a revoke
CB_CLIENT_REVOKE_OK = "clrvok"  # clrvok:<gentoken>:<index> — confirmed revoke
# The enrollment prompt's two answers (187). Unlike the clients screen above, these carry the
# enrollment request id INLINE (D146 form 1): the prompt is an unsolicited broadcast that can sit on
# screen across a bot restart, which drops the in-memory ``chat_data`` a stash lives in — and a
# stash miss degrades to :func:`view_expired`, stranding a request the operator is looking at and
# can still answer. The id is bounded by the wire contract (22 chars), so ``<verb>:<id>`` is ~28
# bytes of the 64 available.
CB_ENROLL_OK = "enrok"  # enrok:<requestId> — approve the enrollment (the controller mints)
CB_ENROLL_NO = "enrno"  # enrno:<requestId> — deny it (nothing is minted)
# The Timers screens (228). A timer belongs to a project, not an env, so there is no env to scope a
# token by: a row carries a per-render GENERATION token plus an index into the list that render
# stashed (D146 form 3), and the detail, its confirm and both actions carry the row's address on.
# The list itself is ``m:tmr``, a menu route like the other top-level screens.
CB_TIMER = "tmd"  # tmd:<gentoken>:<index> — one timer's detail
CB_TIMER_RUN = "tmrun"  # tmrun:<gentoken>:<index> — run it now
CB_TIMER_DELETE = "tmdel"  # tmdel:<gentoken>:<index> — ask to confirm a delete
CB_TIMER_DELETE_OK = "tmdlok"  # tmdlok:<gentoken>:<index> — confirmed delete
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


# An env's sessions are shown on two screens — the Sessions list (interactive) and the Headless
# screen — and each addresses its rows by index into the list IT stashed (D146). Both render into
# the same message under the same env token, so a bare index cannot say which of the two lists it
# runs into: a row ref names the screen as well as the position. ``3`` is the Sessions list's
# fourth row, ``h3`` the Headless screen's. The verbs a row leads to — the detail, its stop
# confirm, the confirmed stop — carry the ref through unchanged, so the screen a tap came from
# survives the round trip and the « Back at each step lands on it.
HEADLESS_ROW_PREFIX = "h"


def session_row_ref(index: int, *, headless: bool) -> str:
    """The ``<ref>`` a session row carries as :func:`cb2`'s second argument."""
    return f"{HEADLESS_ROW_PREFIX}{index}" if headless else str(index)


def parse_session_row_ref(ref: str) -> tuple[bool, str]:
    """A row ref split into ``(from the Headless screen?, the index)``. The index half is
    unvalidated — the caller parses and bounds-checks it against the list it resolves."""
    if ref.startswith(HEADLESS_ROW_PREFIX):
        return True, ref[len(HEADLESS_ROW_PREFIX) :]
    return False, ref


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

# The synthesized header word: what the card heads with when no caller supplies one — the
# tap-detail path, and every pushed change the bot has no word of its own for (`fleet.Observation`
# carries `None` then, including for the transient stopping/starting/deleting). The icon comes from
# _env_icon either way — _STATUS_EMOJI, except that a running env carrying a warning heads ⚠️.
_STATUS_WORD = {
    EnvStatus.provisioning: "Provisioning",
    EnvStatus.running: "Running",
    EnvStatus.stopping: "Stopping…",
    EnvStatus.stopped: "Stopped",
    EnvStatus.starting: "Starting…",
    EnvStatus.deleting: "Deleting…",
    EnvStatus.error: "Error",
}


class EnvList(StrEnum):
    """Which env list a message shows, each value the ``m:`` menu arg that opens it. ``active`` is
    every environment not cleanly stopped (:func:`_cleanly_stopped`) and is the list every way in
    opens; ``stopped`` is the rest, behind the active list's ``Stopped`` button."""

    active = "ls"
    stopped = "stopped"


def _list_back(origin: EnvList) -> InlineKeyboardButton:
    """The « Back to the env list ``origin`` names."""
    return button("« Back", cb(CB_MENU, origin.value))


# The repo pickers' « Back: out of the create flow, onto the active list.
_BACK = _list_back(EnvList.active)

# The « Back the four top-level screens carry: the active env list, the Timers list, the capacity
# view and the clients list all exit to the Home hub (:func:`home`).
_HOME_BACK = button("« Back", cb(CB_MENU, "home"))


def _status_emoji(status: EnvStatus) -> str:
    return _STATUS_EMOJI.get(status, "•")


def _status_word(status: EnvStatus) -> str:
    return _STATUS_WORD.get(status, status.value)


# The env's declared MODE as a fact beside its status (D205): `recovery` says the pod is the
# CONSTANT FLOOR rather than the environment the operator declared. Keyed on `Environment.mode`,
# never on the prose of the issue that carries the refusal — that entry renders through the generic
# channel like any other (D165), and this word is what stops a floor pod from reading as a healthy
# env whose services list happens to be empty. It rides after the header word, so a recovery env
# cannot head a card as `Ready` with nothing qualifying it.
_RECOVERY_WORD = "Recovery mode"


# --- intro / menu -----------------------------------------------------------------------


def action_keyboard() -> ReplyKeyboardMarkup:
    """The persistent reply-keyboard action bar (BT-01): one row of three plain-text buttons —
    ``Create``, ``Envs``, ``Home`` — in that order, no emoji and no Help (the minimal-emoji
    rule applies to reply-keyboard labels too; ``/start`` / ``/help`` stay typed commands).
    ``is_persistent`` keeps it shown across messages; ``resize_keyboard`` sizes it to one row.

    ``Home`` opens :func:`home`, the hub that carries Capacity and Clients as inline buttons.
    ``Envs`` stays shortened to fit the row; the hub's button for the same screen spells it
    ``Environments``."""
    return ReplyKeyboardMarkup(
        [["Create", "Envs", "Home"]], is_persistent=True, resize_keyboard=True
    )


def intro(manual_url: str | None) -> RenderedMessage:
    """The intro / help view: guidance text carried by the persistent reply-keyboard action bar
    (BT-04). It has **no** inline action buttons — the action bar is the primary navigation —
    while the typed slash commands still work. The keyboard first appears on its first fresh send
    (``/start`` / ``/help`` / idle text) and persists for the chat; the typed-input placeholders
    below are the only other carriers.

    The manual pointer carries ``manual_url`` — the deployment's own manual address, reaching the
    bot as ``KUBECODER_MANUAL_URL`` — and is **omitted entirely** when that is None, so a bot whose
    Deployment sets no such variable renders an intro without a pointer rather than a dead link.
    The value is deployment configuration, never operator input, so it is written raw into the HTML
    rather than through :func:`esc`. When present it is an **HTML anchor in the text**, not a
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
        "ones you have, <b>Home</b> for everything else. It is the primary way to act.\n\n"
        "/help brings this screen back whenever you want it."
    )
    if manual_url is not None:
        text += f'\n\nFull manual: <a href="{manual_url}">{manual_url}</a>'
    return RenderedMessage(text, reply_keyboard=action_keyboard())


def home() -> RenderedMessage:
    """The Home hub: a short orienting line plus the five inline buttons the action bar has no room
    for — ``Create``, ``Environments``, ``Timers``, ``Capacity``, ``Clients``.

    It is its own screen rather than buttons bolted onto :func:`intro` because Telegram permits one
    ``reply_markup`` per message: the intro carries the action bar and therefore cannot also carry
    these. Splitting them gives the chat both — the bar on every intro/placeholder send, the five
    routes on this screen — and gives the clients list an entry point that is not a typed command.

    ``Environments`` carries the bar's own ``m:ls``, so the two labels are one screen. ``Timers``
    sits between ``Environments`` and ``Capacity``, the order the desktop's views take. The four
    top-level screens' ``« Back`` (``m:home``) returns here."""
    text = (
        "<b>Home</b>\n"
        "Create an environment, open the ones you have, see the timers, check node headroom, or "
        "see which clients hold a credential."
    )
    rows = [
        [button("Create", cb(CB_MENU, "create")), button("Environments", cb(CB_MENU, "ls"))],
        [button("Timers", cb(CB_MENU, "tmr")), button("Capacity", cb(CB_MENU, "cap"))],
        [button("Clients", cb(CB_CLIENTS))],
    ]
    return RenderedMessage(text, rows)


# --- typed-input placeholders (D173) ----------------------------------------------------
#
# The two flows that read **typed** operator text — the rename capture and the /create fuzzy
# search — fresh-send one of these BEFORE the controller call, then fresh-send the result as a
# NEW message below it; the placeholder is left in place. Two things fall out of its fresh send:
#
# 1. It carries the reply keyboard, so the action bar is back the moment the operator hits send
#    (only a fresh send can carry one).
# 2. It lands BELOW the operator's typed message, and the result sent after it lands lower
#    still — instead of the result being edited into a card that has scrolled above what the
#    operator just wrote.
#
# The result cannot land ON the placeholder: a message sent carrying a reply keyboard cannot be
# edited at all (Telegram rejects ``editMessageText`` on it, #301), and Telegram permits one
# ``reply_markup`` per message, so the result's inline keyboard could not share a message with
# the bar anyway. Both placeholders therefore carry the keyboard and **no** inline buttons
# (``send_or_edit`` prefers the reply keyboard, so an inline button here would be silently
# dropped); the result's inline keyboard arrives with the result's own fresh send.
#
# This is a **typed-input-only** pattern: a button flow has a tapped card to edit in place and
# gets no placeholder.


def renaming_placeholder() -> RenderedMessage:
    """The placeholder for a typed rename, sent before ``rename_environment`` and left in place;
    the refreshed env card (or, on a refusal, the refusal) fresh-sends below it."""
    return RenderedMessage("Renaming…", reply_keyboard=action_keyboard())


def searching_placeholder(query: str) -> RenderedMessage:
    """The placeholder for a typed /create fuzzy search, sent before ``search_repos`` and left in
    place; the matches picker (or the refusal) fresh-sends below it. Names the query the same way
    the picker's title does, so the search string reads identically across the two."""
    return RenderedMessage(f"Searching for “{esc(query)}”…", reply_keyboard=action_keyboard())


# --- repo pickers (the /create workflow) ------------------------------------------------


def repo_picker(repos: list[RepoItem], *, title: str, token: str) -> RenderedMessage:
    """Render a list of repos as tappable buttons (recents or fuzzy matches). Buttons address the
    repo by ``token:index`` — a per-render generation ``token`` (the handler mints a fresh one per
    picker render and stashes this list under it) plus the repo's index in ``repos``. A tap resolves
    against the generation the operator saw, so a superseded picker's tap misses (D146; #269).
    callback_data stays tiny."""
    if not repos:
        return RenderedMessage(
            f"{title}\n\nNo matches — type a repo name to search.",
            [[_BACK]],
        )
    rows = [[button(esc(r.repo), cb2(CB_REPO, token, str(i)))] for i, r in enumerate(repos)]
    rows.append([_BACK])
    return RenderedMessage(f"{title}\n\nTap a repo, or type a name to search:", rows)


def repo_create_confirm(repo: str, token: str, index: str) -> RenderedMessage:
    """Confirm creating an environment for a picked repo before launching it — from recents or
    from a fuzzy search alike. Names the exact ``owner/Name`` and offers an explicit confirm + a
    way back to the picker it came from. The candidate is addressed by the picker's generation
    ``token:index`` (the same addressing the repo-pick buttons carry), so a confirm left on screen
    after a new picker render misses its generation and degrades to a restart rather than resolving
    the index against a different list (D146; #269). Minimal copy — creating an env is not
    destructive."""
    text = f"Create an environment for <b>{esc(repo)}</b>?"
    buttons = [
        [
            button("Yes, create", cb2(CB_REPO_OK, token, index)),
            button("« Back", cb(CB_REPO_BACK, token)),
        ]
    ]
    return RenderedMessage(text, buttons)


# --- environment list + detail ----------------------------------------------------------


def _cleanly_stopped(env: Environment) -> bool:
    """Whether ``env`` belongs on the Stopped list: stopped, in normal mode, and carrying no open
    issue, warning or error alike."""
    return env.status == EnvStatus.stopped and env.mode is EnvMode.normal and not env.issues


def env_list(
    envs: list[Environment], unprojectable: Sequence[str] = (), *, view: EnvList = EnvList.active
) -> RenderedMessage:
    """The env list ``view`` names: one row per env of ``envs`` that belongs on it, ordered by the
    name the row shows (:func:`visible_name_key`) rather than by the order the controller answered
    in. The active list ends on a Create, Stopped row over the « Back to Home; the Stopped list on
    a « Back to the active list, and its rows open the card with :data:`CB_ENV_STOPPED`, so the
    card's « Back comes back here.

    ``unprojectable`` is the fleet route's second class (``controller-api.md``): env-ids present on
    the share whose projection faulted, which the fetch carries no state to build a row from. One
    line under the header names them on either list and says the next listing retries, so a read
    fault costs the operator a word rather than an env — and an empty set adds nothing at all. The
    stream-driven refresh (:meth:`~kubecoder_bot.events.EventRenderer._refresh_env_list`) renders
    the fleet the bot holds, which retains a withheld env's last projection, and passes none."""
    withheld = ""
    if unprojectable:
        ids = ", ".join(f"<code>{esc(env_id)}</code>" for env_id in sorted(unprojectable))
        withheld = f"\n⚠️ Not shown: {ids} — record unreadable; the next listing retries."
    if view is EnvList.stopped:
        shown = [env for env in envs if _cleanly_stopped(env)]
        title, empty, verb = "Stopped environments", "No stopped environments.", CB_ENV_STOPPED
        controls = [[_list_back(EnvList.active)]]
    else:
        shown = [env for env in envs if not _cleanly_stopped(env)]
        title, empty, verb = "Environments", "No active environments.", CB_ENV
        controls = [
            [
                button("Create", cb(CB_MENU, "create")),
                button("Stopped", cb(CB_MENU, EnvList.stopped.value)),
            ],
            [_HOME_BACK],
        ]
    if not shown:
        return RenderedMessage(f"{empty}{withheld}", controls)
    rows = [
        [button(_env_row_label(e), cb(verb, e.env_id))]
        for e in sorted(shown, key=lambda env: visible_name_key(display_label(env)))
    ]
    rows.extend(controls)
    return RenderedMessage(f"<b>{title}</b> ({len(shown)}){withheld}", rows)


def _env_row_label(env: Environment) -> str:
    """One env-list row's button text — ``{icon} {label} · {status}``, with ``· recovery`` appended
    for an env in recovery mode. Button text is plain, never ``parse_mode=HTML``, so the row spells
    its facts in the wire's own words: the mode reads BESIDE the status it qualifies rather than
    replacing it, since a recovery env is still stopped or running like any other.

    The icon is :func:`_env_icon` — the same one that env's card header shows — so a warning is
    visible in the list rather than only once the operator opens the card. The ``· {status}`` word
    beside it still names the plain status, so the row says both."""
    text = f"{_env_icon(env)} {display_label(env)} · {env.status.value}"
    if env.mode is EnvMode.recovery:
        text += f" · {env.mode.value}"
    return text


def _port_links(env: Environment) -> list[str]:
    """The exposed-port links to dump on ready (R4): app ports + service exposed ports.
    A URL with a scheme renders as a link; a bare ``host:port`` (the non-URL L4 types
    ``tcp``/``udp``/``tcp/udp``) prints as text.

    Bounded (R5): each line's label + url are clamped with :func:`_clamp_escaped` and the listed
    links are capped at :data:`_PORT_LINKS_CAP` with a single '… and N more' tail — so a
    manifest-rich env stays under Telegram's ~4096 (see the budget block above)."""

    def render(label: str, url: str | None, port: int) -> str:
        label = _clamp_escaped(label, _PORT_LABEL_BUDGET, keep="start")
        if url and url.startswith(("http://", "https://")):
            href = _clamp_escaped(url, _PORT_URL_BUDGET, keep="start")
            return f'• <a href="{href}">{label}</a>'
        if url:
            body = _clamp_escaped(url, _PORT_URL_BUDGET, keep="start")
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
# lines around it are tiny). The failed-step count is uncapped by the contract — one step per
# operator `setup:` hook plus one per checkout the worker sets up at pod start — and
# continue-through-failure lets every step fail — so we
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
# uses (visible "…" marker) so the whole message stays well under Telegram's ~4096: their sum
# (1300) + the already-bounded setup section (~2400) + the tiny fixed markup is < 4096.
#
# The rider takes the two-ended cut, not the keep-start one every other field here takes: what it
# carries is a recorded error's own `detail` promoted onto the header (`_curated_status_reason`),
# and that detail's last sentence is the control the operator has to reach for.
_STATUS_REASON_BUDGET = 200  # the status_reason rider on the header line
_META_FIELD_BUDGET = 100  # each free string of the repo · ref · profile meta line

# The issue channel (D165) is the body's OTHER unbounded contributor, and the reason it needs a
# SECTION ceiling rather than only per-field caps: where the retired `last_error` / `pod.restart`
# lines were two fixed slots, `Environment.issues` is a list the contract puts no length bound on,
# so N per-entry-clamped lines would still scale without limit. The section therefore mirrors
# _setup_section's budget-driven cap exactly — render full detail for as many of the FIRST entries
# as fit under _ISSUES_BUDGET (counting each line's join newline, so the ceiling is a TRUE rendered
# length), then summarize the remainder as one "… and N more" tail. Ordering is the controller's
# (every error precedes every warning), so what a full card drops is always the least severe.
#
# _ISSUES_BUDGET is 800 = exactly the 600 + 200 the retired _ERROR_BUDGET and _RESTART_REASON_BUDGET
# contributed. One entry costs at most `⚠️ <b>Warning:</b> ` (19) + title (120) + " — " (3) + detail
# (400) + a " (YYYY-MM-DD HH:MM UTC)" stamp (24) = 566 < 800, so the first entry — which is shown
# unconditionally, like the setup section's first step — can never alone exceed the ceiling.
#
# THE SECTION'S COST IS CHARGED OFF _SETUP_BUDGET, and that is load-bearing, not tidiness. The old
# per-mechanism lines were affordable because the two branches were MUTUALLY EXCLUSIVE: the error
# line rendered only under `error`, the port section only under `running`, so neither ever paid for
# the other. The channel is not gated on status at all — that is the point of it — so it renders
# alongside the port links, and adding it on top would take the running branch to 4451 rendered
# chars (measured), an unrenderable message. Charging it against the setup ceiling is the same move
# slice 085 made for the Headlamp link, for the same reason and with the same guarantee: the setup
# section is the ELASTIC contributor (a flood of failed steps), the issues are the operator's
# actual signal, so however long the issues run it is the failed STEPS that give way, never the
# 4096 limit. See test_env_detail_worst_case_* for the measured, non-vacuous guards.
_ISSUES_BUDGET = 800  # the whole issues section's rendered ceiling
_ISSUE_TITLE_BUDGET = 120  # each entry's one-line title
# Two-ended (see :func:`_clamp_escaped`): a producer writes the remedy as the detail's LAST
# sentence, which is what a keep-start cut at this budget throws away.
_ISSUE_DETAIL_BUDGET = 400  # each entry's optional longer detail

# The agent-notification degrade budget (R2). A malformed or over-length agent notification is
# re-sent HTML-escaped + clamped to this budget by :func:`agent_notification_degraded` so it fits
# Telegram's ~4096 rendered-char limit under the small `<b>{label}</b>` header (the env id/name is
# a few dozen chars) with generous headroom.
_NOTIFICATION_BUDGET = 3900

# The exposed-port links (R4) are the env-detail body's other unbounded contributor: the manifest
# can expose arbitrarily many app + service ports, and each link's label/url are free strings off
# the contract, so an uncapped section could push env_detail past Telegram's ~4096 (R5 / R-024).
# The section clamps each line's label + url with the _clamp_escaped
# helper and lists at most _PORT_LINKS_CAP ports, summarizing the rest as a single
# "… and N more" tail. One shown line is at most:
#     `• <a href="">` + `</a>` markup (17) + url (90) + label (30)                    = 137
# so _PORT_LINKS_CAP (3) lines + the "… and N more" tail reserve ≈ 425 chars.
#
# That reservation is reconciled against the WHOLE env_detail budget, not merely appended on top:
# the port section renders on a `running` env only (env_detail gates it exactly like the samba line
# — R4's "dump on ready": the ports are reachable only while the pod is up). And _setup_section now
# counts its own inter-line newlines, so _SETUP_BUDGET is a TRUE rendered-length ceiling (a section
# of many tiny failed steps used to overshoot it by ~one char per step) — and it counts BOTH the
# `Open in Headlamp` link (_HEADLAMP_LINK_BUDGET above) and the issue channel (_ISSUES_BUDGET
# above): each cost comes off the step ceiling instead of riding on top of it. Back when the link
# rode on top, it took the error branch to 4205 rendered chars — an unrenderable message.
#
# The two branches used to be MUTUALLY EXCLUSIVE (the error line was error-only, the ports
# running-only, so neither paid for the other). D165 ended that — the issue channel is not gated on
# status at all, which is the point of it — so the running branch now carries ports, samba AND the
# issues. That is exactly why the channel is charged against the setup ceiling: added on top it
# takes the running branch to 4451 (measured). Both branches therefore still close under 4096 with
# real headroom — measured by sweeping every setup-step shape (tiny steps pack the newline overhead
# hardest) and every issue-list shape against every per-field cap maxed simultaneously, across
# every link shape the renderer can produce: one sized exactly at _HEADLAMP_LINK_BUDGET (the
# longest _headlamp_link can emit, since anything past it is dropped whole), the realistic
# ~85-char link the controller mints (`<externalBaseUrl>/logs/<envId>`, D171 — the bot holds no
# template of its own), and no link at all. Neither the link nor the issues raise the maximum,
# since the steps give way by at least what each costs — each branch's maximum is reachable with a
# link and without one alike (the two displacements round against each other, so a given card
# lands a little BELOW the maximum rather than ON it):
#     error branch   (issues, no ports / no samba)                               max 3110  < 4096
#     running branch (issues + ports ≈425 + samba ≈95)                           max 3637  < 4096
# Both are measured on a RECOVERY env — the widest header the card can carry, since the mode rider
# (_RECOVERY_WORD) is 23 rendered chars of fixed chrome a normal env does not pay.
# See test_render.py::test_env_detail_worst_case_* for the measured, non-vacuous guards.
_PORT_LABEL_BUDGET = 30  # each link's "{name} :{port}" label
_PORT_URL_BUDGET = 90  # each link's url (href / <code> body)
_PORT_LINKS_CAP = 3  # max port links listed before the "… and N more" tail

# A session title is free text lifted out of a Claude transcript and the contract bounds it at
# nothing: Claude's own derivation truncates only its prompt-derived levels (at 200 units), so a
# `customTitle` / `aiTitle` arrives at whatever length was written. The binding site is the
# Sessions-list button label (plain text, _clamp_plain), where a long label costs the operator a
# scroll. The 60 counts RAW characters, not escaped ones: the session-detail body line clamps the
# identical raw prefix (_clamp_raw_escaped) and escapes what survives, rather than bounding the
# escaped form the way _clamp_escaped does for every other body field — so the row and its detail
# cut at the same point, byte-identical, instead of merely sharing a number. The one exception is a
# row _session_row_labels disambiguates: it cuts its title shorter to pay for the ` (claude-2)`
# suffix, so it keeps a shorter prefix than its detail does. Escaping after the cut
# only grows the kept text (esc() never shrinks): the worst case is a title of exactly 60 raw chars,
# which fits the budget and is escaped whole, each char expanding 6× (`'` → `&#x27;`, `"` →
# `&quot;`, the widest substitutions html.escape makes) — 360 rendered chars, an order of magnitude
# under Telegram's ~4096 limit.
_SESSION_TITLE_BUDGET = 60


# Which ends of an over-length value survive the clamp. "both" exists because a value whose
# LAST sentence is the operator's instruction loses exactly that instruction to a keep-start cut.
_ClampKeep = Literal["start", "end", "both"]


def _shrink_to_fit(raw: str, budget: int, *, from_start: bool) -> str:
    """The longest suffix (``from_start=True``, shrinking off the front) or prefix
    (``from_start=False``) of ``raw`` whose escaped form fits ``budget`` rendered chars — the
    longest exactly, empty if not even one character fits. The two-ended cut's tail share is
    counted in RENDERED chars, so an approximation here is spent off its closing sentence.

    Binary search on the kept length: esc() is per-character and never shrinks, so the escaped
    length grows monotonically with the slice and a slice that fits bounds every shorter one."""
    lo, hi = 0, len(raw)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        kept = raw[len(raw) - mid :] if from_start else raw[:mid]
        if len(esc(kept)) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return raw[len(raw) - lo :] if from_start else raw[:lo]


def _clamp_escaped(raw: str, budget: int, *, keep: _ClampKeep) -> str:
    """HTML-escape ``raw`` so the result fits ``budget`` rendered chars, marking the cut with
    a literal ``…``. We slice the **raw** string and re-``esc()`` — never the escaped HTML,
    which could split an entity like ``&amp;``. The ``…`` is literal markup, not user data, so
    only the kept body is escaped; ``budget`` reserves room for it.

    Three cuts, one per shape of value:

    * ``"start"`` keeps a command's opening (commands read left-to-right).
    * ``"end"`` keeps an output tail's end, where the error lands.
    * ``"both"`` keeps the opening AND the closing, eliding the middle — for producer-authored
      prose whose LAST sentence is the instruction the operator acts on (an ``EnvIssue.detail``
      and the ``status_reason`` rider that promotes one). A keep-start cut on those drops exactly
      the remedy. The tail takes half the body budget, rounded up: 100 rendered chars at
      :data:`_STATUS_REASON_BUDGET` and 200 at :data:`_ISSUE_DETAIL_BUDGET`, each clearing the
      longest closing sentence any producer writes at that budget (95 and 135 respectively).
    """
    if len(esc(raw)) <= budget:
        return esc(raw)
    body_budget = max(1, budget - 1)  # leave room for the "…" marking the cut
    if keep == "both":
        tail_budget = body_budget - body_budget // 2
        head = _shrink_to_fit(raw, body_budget - tail_budget, from_start=False)
        # The tail is taken from what the head left, so the two halves can never overlap and
        # re-print the same characters on either side of the marker.
        tail = _shrink_to_fit(raw[len(head) :], tail_budget, from_start=True)
        return f"{esc(head)}…{esc(tail)}"
    kept = _shrink_to_fit(raw, body_budget, from_start=keep == "end")
    return f"…{esc(kept)}" if keep == "end" else f"{esc(kept)}…"


def _clamp_plain(raw: str, budget: int) -> str:
    """Clamp a free string for a **button label** to ``budget`` chars, marking the cut with a
    literal ``…``. Telegram button text is plain — never ``parse_mode=HTML`` — so unlike the body
    clamp :func:`_clamp_escaped` this must NOT escape: an escaped label would put a literal
    ``&amp;`` on the button. Same visible contract otherwise — keep the start, one trailing
    ``…``."""
    return raw if len(raw) <= budget else f"{raw[: budget - 1]}…"


def _clamp_raw_escaped(raw: str, budget: int) -> str:
    """Clamp ``raw`` to ``budget`` **raw** characters — the identical cut :func:`_clamp_plain`
    makes — then HTML-escape whatever survives, marking a cut with a literal trailing ``…``. For a
    field that renders on both a button (:func:`_clamp_plain`) and an HTML body under the same
    budget, this is what makes the two sites cut at the same point, byte-identical, rather than
    merely under the same number: :func:`_clamp_escaped` bounds the **escaped** length instead,
    which would let the two sites keep different raw prefixes. Only safe where the raw budget is
    small enough that even the worst-case escape expansion clears the message limit by a wide
    margin — not a general substitute for :func:`_clamp_escaped`."""
    return esc(raw) if len(raw) <= budget else f"{esc(raw[: budget - 1])}…"


def _tail_pre(tail: str, budget: int) -> str:
    """Render an output tail as an HTML-escaped ``<pre>`` block, keeping the **end** (where
    the error lands) and prefixing a ``…`` when the tail is cut so the *rendered* (escaped)
    body fits ``budget``. Display only — never re-fetches."""
    tail = tail.rstrip("\n")
    return f"<pre>{_clamp_escaped(tail, budget, keep='end')}</pre>"


# The two severity levels D165 fixes (there is deliberately no `info`), as the icon + word that
# lead an issue line. The glyph is the operator's ruling of 2026-08-07 (card #477), which OVERRULES
# BT-06's "a WORD, not a glyph" (slice 013 — the env-detail body carried no emoji, the status header
# being the one place an icon appeared): the lead is now `{icon} <b>{Word}:</b>`. The warning
# triangle is the same glyph :func:`_env_icon` puts on the header of a running env that carries a
# warning, which is what ties the header to the line explaining it.
_ISSUE_SEVERITY_ICON = {
    IssueSeverity.error: "❌",
    IssueSeverity.warning: "⚠️",
}
_ISSUE_SEVERITY_WORD = {
    IssueSeverity.error: "Error",
    IssueSeverity.warning: "Warning",
}


def _issue_line(issue: EnvIssue) -> str:
    """One issue rendered as one line: ``{icon} <b>{Severity}:</b> {title} — {detail} ({time})``.

    The renderer is GENERIC and stays that way (CT-20). An entry is pure prose — a severity, a
    title, an optional detail, an optional time — with no ``kind``, no id and no machine-readable
    discriminator, so there is nothing to switch on and reconstructing one by string-matching the
    title would defeat the whole point of the channel. The only thing this branches on is
    **severity** (which is the enum) and **presence** of the two optional fields.

    ``detail`` and ``time`` are each normally absent: a title-only entry is valid, and ``time`` is
    set only for an entry recorded when it happened — a warning re-derived on every read has none,
    where a detection timestamp of "now" would be noise. Both strings are producer-authored prose
    off the wire, so both go through :func:`_clamp_escaped` like every other untrusted body string
    — the title keeping its start, the detail keeping BOTH ends so an over-long one still delivers
    the remedy sentence it closes on.
    """
    line = f"{_ISSUE_SEVERITY_ICON[issue.severity]} <b>{_ISSUE_SEVERITY_WORD[issue.severity]}:</b> "
    line += _clamp_escaped(issue.title, _ISSUE_TITLE_BUDGET, keep="start")
    if issue.detail:
        line += f" — {_clamp_escaped(issue.detail, _ISSUE_DETAIL_BUDGET, keep='both')}"
    if issue.time is not None:
        line += f" ({issue.time.astimezone(UTC).strftime('%Y-%m-%d %H:%M')} UTC)"
    return line


def _issues_section(issues: list[EnvIssue]) -> list[str]:
    """The env's error/warning channel as body-text lines (D165), or NO lines at all when the list
    is empty — ``[]`` is the normal case for a healthy env, and it renders nothing rather than an
    empty section.

    Deliberately NOT gated on ``env.status``: the retired ``last_error`` block only rendered under
    ``error``, and losing that gate is the point — dead weight and a stale worker are warnings on a
    perfectly *running* env, so a running env with a warning must show it.

    Bounded by :data:`_ISSUES_BUDGET` the way :func:`_setup_section` bounds its steps: the first
    entry always renders, then each further entry is added only while the running total (its line
    plus the ``"\\n"`` the join adds) stays under the ceiling, and whatever is left is summarized as
    one ``… and N more`` tail. The controller orders every error ahead of every warning, so an
    over-full card drops the least severe entries, never the fatal one."""
    lines: list[str] = []
    used = 0
    for issue in issues:
        line = _issue_line(issue)
        cost = len(line) + 1
        if lines and used + cost > _ISSUES_BUDGET:
            break
        lines.append(line)
        used += cost
    remaining = len(issues) - len(lines)
    if remaining > 0:
        lines.append(f"… and {remaining} more")
    return lines


def _setup_section(setup: SetupStatus, logs_url: str | None, *, charged: int = 0) -> list[str]:
    """Render the advisory setup status as body-text lines (D040 — pure presentation).

    ``charged`` is the rendered cost of the issues section above this one, subtracted from the step
    ceiling so the two together stay within :data:`_SETUP_BUDGET` — see that constant's preamble
    for why the issue channel is charged here rather than added on top.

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
        command = _clamp_escaped(running.command, _COMMAND_BUDGET, keep="start")
        return [f"Setup running: <code>{command}</code>"]
    if setup.overall == SetupStepStatus.succeeded:
        return ["Setup succeeded"]
    failed = [s for s in setup.steps if s.status == SetupStepStatus.failed]
    link = _headlamp_link(logs_url)
    if not failed:
        return ["Setup failed", *link]
    lines = ["Setup failed:"]
    # The Headlamp link is part of this section, and the issues section above it is charged here
    # too, so both costs come OFF the step ceiling instead of being appended on top of it: however
    # long the surfaced link and the env's issues run, it is the failed steps that give way, never
    # the 4096-char message limit.
    ceiling = _SETUP_BUDGET - charged - sum(len(one) + 1 for one in link)
    # Budget-driven cap, not a fixed step count: render full detail for as many of the FIRST
    # failed steps as fit under the section ceiling, accumulating each step's rendered cost.
    # The first step is always shown (even if alone it would overshoot — its command and tail
    # are each individually bounded, so it can never exceed the ceiling). Stop adding once the
    # next step would push the running total past the ceiling, then summarize the remainder.
    used = 0
    shown = 0
    for step in failed:
        command = _clamp_escaped(step.command, _COMMAND_BUDGET, keep="start")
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


def _tunnel_control(env: Environment) -> InlineKeyboardButton | None:
    """The dynamic tunnel control on a running env's detail keyboard (D089). When the snapshot
    tunnel is ``active`` AND a surfaced https ``url`` is present, it is an "Open tunnel" URL
    button that opens that link directly (no callback, no sub-screen). Otherwise it is a
    "Start tunnel" callback button carrying :data:`CB_TUNNEL`.

    The outer gate is ``capabilities.codeTunnel.enabled`` (slice 171) — deployment-wide, so a
    deployment that composes no tunnel offers the control on no env, whatever ``state`` a stale
    snapshot carries. There the worker holds no tunnel capability and answers the start route 409,
    so the button could not work."""
    tunnel = env.capabilities.code_tunnel
    if not tunnel.enabled:
        return None
    if tunnel.state == TunnelState.active and tunnel.url:
        return url_button("Open tunnel", tunnel.url)
    return button("Start tunnel", cb(CB_TUNNEL, env.env_id))


def _sshd_control(env: Environment) -> InlineKeyboardButton | None:
    """The **Open** control on a running env's detail keyboard (slice 170) — a URL button on the
    controller's https ``ssh/open`` link, which 307-redirects to that env's Remote-SSH deep link
    (D089, the tunnel button's shape). No callback and no start/stop: the transport is
    deployment-wide and always on.

    The gate is the surfaced ``capabilities.sshd.url`` alone — the controller projects it exactly
    while the in-pod sshd is running, so there is nothing to open without it and no second state
    to read."""
    url = env.capabilities.sshd.url
    if not url:
        return None
    return url_button("Open", url)


def _detail_buttons(env: Environment, origin: EnvList) -> list[list[InlineKeyboardButton]]:
    eid = env.env_id
    back = _list_back(origin)
    rename = button("Rename", cb(CB_RENAME, eid))
    if env.status == EnvStatus.running:
        # The ways INTO the env lead — the ssh Open button, the tunnel control — then the
        # destructive pair (Stop + Delete), then Restart + Rename, then Sessions and the back
        # control. Restart is running-only — the controller refuses it on anything else — so it
        # never appears on the stopped/error keyboards.
        #
        # Both entry controls are conditional: Open on a reachable ssh transport (slice 170), the
        # tunnel on a deployment that composes one (slice 171). So the non-back control count runs
        # 5..7, and the back control pairs off with Sessions exactly when that count is odd —
        # leaving at most one lone row on every combination:
        #   both entries → [Open, tunnel] / destructive / housekeeping / [Sessions, « Back]
        #   one entry    → [entry, Sessions] / destructive / housekeeping / [« Back]
        #   neither      → destructive / housekeeping / [Sessions, « Back]
        sessions = button("Sessions", cb(CB_SESSIONS, eid))
        destructive = [button("Stop", cb(CB_STOP, eid)), button("Delete", cb(CB_DELETE, eid))]
        housekeeping = [button("Restart", cb(CB_RESTART, eid)), rename]
        entries = [c for c in (_sshd_control(env), _tunnel_control(env)) if c is not None]
        if len(entries) == 2:
            return [entries, destructive, housekeeping, [sessions, back]]
        if entries:
            return [[entries[0], sessions], destructive, housekeeping, [back]]
        return [destructive, housekeeping, [sessions, back]]
    if env.status == EnvStatus.stopped:
        # Reset (wipe the env's storage + rebuild, reusing the env-id) is offered only on a stopped
        # env; Reset now pairs with Rename and the back control takes its own bottom row (one lone
        # row).
        return [
            [button("Start", cb(CB_START, eid)), button("Delete", cb(CB_DELETE, eid))],
            [button("Reset", cb(CB_RESET, eid)), rename],
            [back],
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
            [back],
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
            [button("Delete", cb(CB_DELETE, eid)), back],
        ]
    # A stopping env is already on its way to stopped (where Delete lives), so it offers only the
    # Kill escape hatch + Rename + back and NO Delete (BT-02) — deleting mid-stop is a needless
    # race. Kill pairs with Rename so the back control takes its own bottom row (one lone row).
    if env.status == EnvStatus.stopping:
        return [
            [button("Kill", cb(CB_KILL, eid)), rename],
            [back],
        ]
    # provisioning / starting → Kill + Delete + (Rename, back), the slice-023 stuck-env escape
    # hatch. Rename pairs with the back control — no lone row (Kill + Delete come in an even count).
    return [
        [button("Kill", cb(CB_KILL, eid)), button("Delete", cb(CB_DELETE, eid))],
        [rename, back],
    ]


def _env_icon(env: Environment) -> str:
    """The icon an env is shown with — on its card header and on its env-list row alike — a function
    of the status AND the issues channel (card #477), not the status alone: a running env carrying a
    warning heads with the same ⚠️ its ``Warning:`` line leads with, instead of ✅, so the icon
    cannot read healthy while the body reports a problem. Every other status keeps its own icon —
    ❌ and the transient/paused icons each say something the triangle would displace."""
    if env.status == EnvStatus.running and any(
        issue.severity is IssueSeverity.warning for issue in env.issues
    ):
        return _ISSUE_SEVERITY_ICON[IssueSeverity.warning]
    return _status_emoji(env.status)


def env_detail(env: Environment, *, origin: EnvList = EnvList.active) -> RenderedMessage:
    """Render the env-detail block (Option A): a single status header line ``{icon} {Word}``
    (the icon from :func:`_env_icon`, the word the env's own status), the de-iconed bold env id,
    the ``repo · ref · profile`` meta line, the env's error/warning channel, and the port links (on
    ready). The status is the header line only — there is no separate status line, so the
    icon and word each appear once.

    An env in recovery mode says so on that header line, after the word and before the reason rider
    (:data:`_RECOVERY_WORD`): a card fact off ``Environment.mode``, not a section — the refusal
    behind it rides the issues channel below like every other entry.

    The problems the card reports all arrive through ONE generic path (:func:`_issues_section`,
    D165): there is no per-mechanism block, because the entries carry nothing to tell them apart
    by. Unlike the ``last_error`` line it replaces, that section is not gated on ``error`` — a
    running env's warnings are exactly what it exists to surface.

    The ``Open in Headlamp`` line on the setup-failed branch comes from ``env.logs_url`` — the
    controller derives that link and surfaces it on the snapshot (D171), so this function needs no
    URL argument and every call site is identical. The bot configures nothing here.

    Every card state's « Back returns to ``origin``, the env list the card was opened from."""
    header = f"{_env_icon(env)} <b>{esc(_status_word(env.status))}</b>"
    if env.mode is EnvMode.recovery:
        header += f" · <b>{_RECOVERY_WORD}</b>"
    if env.status_reason:
        header += f" — {_clamp_escaped(env.status_reason, _STATUS_REASON_BUDGET, keep='both')}"
    # The bold title is the display label (name when set, else env_id, BT-04). When a name is set
    # — so the label differs from the env_id — the env_id rides a secondary identifier line below
    # it; when unset (label == env_id) that line is suppressed so the env_id is not printed twice.
    label = display_label(env)
    parts: list[str] = [header, f"<b>{esc(label)}</b>"]
    if label != env.env_id:
        parts.append(esc(env.env_id))
    meta = _clamp_escaped(env.repo, _META_FIELD_BUDGET, keep="start")
    if env.ref:
        meta += f" · {_clamp_escaped(env.ref, _META_FIELD_BUDGET, keep='start')}"
    meta += f" · {_clamp_escaped(env.profile, _META_FIELD_BUDGET, keep='start')}"
    parts.append(meta)
    issue_lines = _issues_section(env.issues)
    parts.extend(issue_lines)
    if env.setup is not None:
        # The issues section's rendered cost (each line plus the "\n" the join adds) is charged to
        # the setup ceiling — see _ISSUES_BUDGET. The channel is not status-gated, so unlike the
        # error line it replaces it CAN share a card with the port links; the setup steps are what
        # absorb it.
        charged = sum(len(line) + 1 for line in issue_lines)
        parts.extend(_setup_section(env.setup, env.logs_url, charged=charged))
    # Port links render on a running env only — the ports are reachable only while the pod is up
    # (R4, "dump on ready") — so, like the samba line below, they never share a message with the
    # error line (error-only). That keeps the length-budget branches mutually exclusive: see the
    # port budget block above.
    if env.status == EnvStatus.running:
        parts.extend(_port_links(env))
    samba = _samba_line(env)
    if samba is not None:
        parts.append(samba)
    return RenderedMessage("\n".join(parts), _detail_buttons(env, origin))


def delete_confirm(env_id: str, label: str) -> RenderedMessage:
    text = (
        f"Delete <b>{esc(label)}</b>?\n"
        "This removes the pod, the env storage, the LB IP and its DNS. "
        "The shared home is kept."
    )
    buttons = [
        [button("Yes, delete", cb(CB_DELETE_OK, env_id)), button("« Back", cb(CB_ENV, env_id))]
    ]
    return RenderedMessage(text, buttons)


def reset_confirm(env_id: str, label: str) -> RenderedMessage:
    """Confirm a reset before wiping the env's storage. Reset discards the env's whole folder bar
    its identity — the checkout, the persistent home folders and the sidecars' data — rebuilds it
    from the on-disk manifest (reusing the same env-id), then brings the env back up. All three
    consequences are stated so the operator is not surprised. No shared-home line: reset never
    touches the shared home, so naming it would only add noise. The cancel mirrors the other
    confirm dialogs, routing back to the env detail (``cb(CB_ENV, env_id)``) rather than to an env
    list like the card's own ``« Back``: they share the label and differ only in target."""
    text = (
        f"Reset <b>{esc(label)}</b>?\n"
        "This wipes the env's storage — <code>/work</code>, the persistent home folders and "
        "the services' data — and rebuilds from the manifest; any uncommitted changes are lost. "
        "The env then starts back up."
    )
    buttons = [
        [button("Yes, reset", cb(CB_RESET_OK, env_id)), button("« Back", cb(CB_ENV, env_id))]
    ]
    return RenderedMessage(text, buttons)


def stop_confirm(env_id: str, label: str) -> RenderedMessage:
    """Confirm a stop before tearing the env's pod down. Stop is graceful — it removes the pod
    but keeps the env, which can be started again — so the copy names that consequence. The cancel
    routes back to the env detail (``cb(CB_ENV, env_id)``), mirroring the other confirm dialogs."""
    text = f"Stop <b>{esc(label)}</b>?\nThis tears the pod down; the env can be started again."
    buttons = [[button("Yes, stop", cb(CB_STOP_OK, env_id)), button("« Back", cb(CB_ENV, env_id))]]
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
    buttons = [[button("Yes, kill", cb(CB_KILL_OK, env_id)), button("« Back", cb(CB_ENV, env_id))]]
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
    the scoping word; ``repo`` is shown when known; no buttons, so editing a
    tracked message clears its keyboard. ``env_id`` is kept as the tracking/callback key."""
    text = f"🗑️ <b>Deleted</b> {esc(label)}"
    if repo:
        text += f"\n{esc(repo)}"
    return RenderedMessage(text)


def agent_notification(label: str, message: str) -> RenderedMessage:
    """An agent-notification alert: a minimal ``<b>{label}</b>`` scoping label (the display name
    when set, else the env_id, escaped) followed by the agent's ``message`` passed through
    **verbatim** so its own Telegram HTML markup renders. The message body is deliberately *not*
    escaped — malformed HTML from the agent is the agent's problem. No control, no decorative
    emoji."""
    return RenderedMessage(f"<b>{esc(label)}</b>\n{message}")


def agent_notification_degraded(label: str, message: str) -> RenderedMessage:
    """The **degraded** agent-notification fallback (R2), used only when the verbatim send
    raises a Telegram ``BadRequest`` (malformed markup, or an over-length body): the agent's
    ``message`` is HTML-escaped — so broken markup can no longer raise — and clamped to
    :data:`_NOTIFICATION_BUDGET`, under the same ``<b>{label}</b>`` scoping header as
    :func:`agent_notification`. A degraded ping still arrives; a well-formed, in-budget
    notification never reaches here (it took the verbatim path)."""
    body = _clamp_escaped(message, _NOTIFICATION_BUDGET, keep="start")
    return RenderedMessage(f"<b>{esc(label)}</b>\n{body}")


# --- the proactive issues notification (D165) -------------------------------------------

# The terminal body for a notification whose env has nothing left to report — the state a Clean up
# tap lands in once the copies are gone. It says so rather than leaving a bare label on screen.
_NO_ISSUES_LINE = "No outstanding issues."


def issues_notification(env: Environment) -> RenderedMessage:
    """The repo-cleanup alert — sent fresh to the alerts chats when an env starts with a repo
    cleanup pending (``events.py``), and re-rendered in place after a Clean up tap.

    It is the SAME generic renderer the env card uses (:func:`_issues_section`, D165) under the
    env's display label, in the ``<b>{label}</b>`` + body shape :func:`agent_notification` uses —
    there is no bespoke per-mechanism copy here any more, so an issue's prose is the operator's
    only route to what is wrong and what to do about it. The one fact that is not an issue is the
    env's mode (:data:`_RECOVERY_WORD`), which takes the card's header slot here: this message names
    an env too, and the bot renders what it is handed rather than deciding which snapshots can be in
    recovery.

    It carries **one** control, the env-level bulk **Clean up** (:data:`CB_CLEANUP`), and only
    while ``cleanup_pending`` — so the post-cleanup re-render is a terminal, button-less line. The
    env id rides inline in that control's callback data, so — unlike the per-copy tree it replaces
    — nothing is stashed per chat for a tap to resolve, and a stale tap is safe by construction
    rather than by a token lookup. There is deliberately **no env-nav button**: no alert
    navigates."""
    lines = [f"<b>{esc(display_label(env))}</b>"]
    if env.mode is EnvMode.recovery:
        lines.append(f"<b>{_RECOVERY_WORD}</b>")
    lines.extend(_issues_section(env.issues) or [_NO_ISSUES_LINE])
    rows: list[list[InlineKeyboardButton]] = []
    if env.cleanup_pending:
        rows.append([button("Clean up", cb(CB_CLEANUP, env.env_id))])
    return RenderedMessage("\n".join(lines), rows)


# --- the env-failed and involuntary-restart alerts -------------------------------------


def env_failed_notification(env: Environment) -> RenderedMessage:
    """The alert for an env the bot watched arrive at ``error``: ``❌ {label} failed: {reason}``,
    the reason the env's ``status_reason`` (clamped as on the card header, and absent with it),
    then the first error-severity issue line when the env carries one. No control."""
    line = f"❌ {esc(display_label(env))} failed"
    if env.status_reason:
        line += f": {_clamp_escaped(env.status_reason, _STATUS_REASON_BUDGET, keep='both')}"
    lines = [line]
    first_error = next(
        (issue for issue in env.issues if issue.severity is IssueSeverity.error), None
    )
    if first_error is not None:
        lines.append(_issue_line(first_error))
    return RenderedMessage("\n".join(lines))


# The one free string on the restart alert. `PodInfo.restart_reason` is a raw Kubernetes token in
# practice (OOMKilled/Evicted/Error), but the contract bounds neither its length nor its content,
# so it is clamped like every other producer-authored string off the wire.
_RESTART_BROADCAST_BUDGET = 200


def restart_notification(env: Environment) -> RenderedMessage:
    """The involuntary-restart alert (``events.py``), one line:
    ``🔁 {label} restarted: {reason} (exit {code})`` — the reason as the controller reports it, the
    exit code appended only when the pod reported one (an involuntary termination need not carry
    one); the Kubernetes tokens get no curation here. No control.

    Total over the wire model like every renderer here — ``pod`` is optional on ``Environment``
    and neither field is bounded by the contract — so a snapshot carrying no reason renders the
    bare ``restarted`` line. The bot alerts a restart only for a pod that reports one
    (``fleet.FleetView.observe``)."""
    line = f"🔁 {esc(display_label(env))} restarted"
    pod = env.pod
    if pod is not None and pod.restart_reason:
        line += f": {_clamp_escaped(pod.restart_reason, _RESTART_BROADCAST_BUDGET, keep='start')}"
        if pod.restart_exit_code is not None:
            line += f" (exit {pod.restart_exit_code})"
    return RenderedMessage(line)


# --- the timer skip / failure broadcast -------------------------------------------------

_TIMER_OUTCOME_HEAD = {
    TimerFailureOutcome.skipped: "⏭ Timer skipped",
    TimerFailureOutcome.failed: "❌ Timer failed",
}

# The skip reasons' words. They name no environment: the judged lines under the headline do.
_TIMER_SKIP_WORDS = {
    TimerFailureReason.in_use: "every environment was in use",
    TimerFailureReason.no_environment: "the project has no environment",
    TimerFailureReason.no_capacity: "no capacity to start an environment",
}

# The failed reasons' words: with ``{env}``, the visible name of the environment the run reached,
# and without one — a `controller-restarted` or `controller-error` record can carry no `envId`.
_TIMER_FAILED_WORDS = {
    TimerFailureReason.start: ("could not start {env}", "could not start an environment"),
    TimerFailureReason.worker_unreachable: (
        "could not reach the worker in {env}",
        "could not reach the worker",
    ),
    TimerFailureReason.timeout: ("timed out in {env}", "timed out"),
    TimerFailureReason.turn_error: (
        "the turn ended in an error in {env}",
        "the turn ended in an error",
    ),
    TimerFailureReason.controller_restarted: (
        "lost to a controller restart in {env}",
        "lost to a controller restart",
    ),
    TimerFailureReason.controller_error: (
        "the controller hit an unexpected error in {env}",
        "the controller hit an unexpected error",
    ),
}

# The judged environments listed before the "… and N more" tail, and each one's `detail` budget:
# the detail is the controller's prose, and a start refusal's carries a problem title off the wire.
_TIMER_JUDGED_CAP = 5
_TIMER_DETAIL_BUDGET = 200


def timer_reason(failure: TimerFailure, labels: Mapping[str, str]) -> str:
    """A failure record's reason in words, HTML-escaped — the one rendering of a reason, which
    every timer screen shares. ``labels`` maps env_id → display label; an env absent from it is
    named by its env_id. The words name the environment the run reached only when the record
    carries one; a `timeout` states no duration, since nothing on the record bounds the run
    timeout."""
    skip = _TIMER_SKIP_WORDS.get(failure.reason)
    if skip is not None:
        return skip
    reached, unreached = _TIMER_FAILED_WORDS[failure.reason]
    if failure.env_id is None:
        return unreached
    return reached.format(env=esc(labels.get(failure.env_id, failure.env_id)))


def timer_judged_lines(failure: TimerFailure, labels: Mapping[str, str]) -> list[str]:
    """One line per environment the run judged and could not use — its display label (``labels``,
    else its env_id) and the controller's own ``detail`` — capped at :data:`_TIMER_JUDGED_CAP` with
    a single "… and N more" tail."""
    shown = failure.judged[:_TIMER_JUDGED_CAP]
    lines = [
        f"• {esc(labels.get(j.env_id, j.env_id))}: "
        f"{_clamp_escaped(j.detail, _TIMER_DETAIL_BUDGET, keep='start')}"
        for j in shown
    ]
    remaining = len(failure.judged) - len(shown)
    if remaining > 0:
        lines.append(f"… and {remaining} more")
    return lines


def timer_failure_notification(
    timer: Timer, failure: TimerFailure, labels: Mapping[str, str]
) -> RenderedMessage:
    """The standalone message for a timer run the bot watched end in ``lastFailure``
    (``events.py``): "⏭ Timer skipped" or "❌ Timer failed", the timer's title and repo, and the
    reason in words (:func:`timer_reason`), followed by the judged environments when the run judged
    any (:func:`timer_judged_lines`).

    No control: the message is a fresh, UNTRACKED broadcast and names no environment's card."""
    head = (
        f"{_TIMER_OUTCOME_HEAD[failure.outcome]}: {esc(timer.title)} · {esc(timer.repo)}"
        f" — {timer_reason(failure, labels)}"
    )
    judged = timer_judged_lines(failure, labels)
    if judged:
        head += ":"
    return RenderedMessage("\n".join([head, *judged]))


# The forced-stop message's session names, joined, in rendered chars: each name is the worker's,
# and an environment can hold any number of sessions.
_TIMER_SESSIONS_BUDGET = 1000


def timer_forced_stop_notification(
    timer: Timer, stop: TimerForcedStop, labels: Mapping[str, str]
) -> RenderedMessage:
    """The standalone message for an environment on the timer's overflow lease that a run's end
    stopped (ruling D2): the timer's title, the environment by its display label (``labels``, else
    its env_id), and the sessions the stop ended — or, when they could not be listed, that any
    there have ended.

    No control: the message is a fresh, UNTRACKED broadcast and names no environment's card."""
    env = esc(labels.get(stop.env_id, stop.env_id))
    if stop.sessions_ended is None:
        ended = "Its sessions could not be listed; any you had open there have ended."
    else:
        names = _clamp_escaped(", ".join(stop.sessions_ended), _TIMER_SESSIONS_BUDGET, keep="start")
        ended = f"Sessions ended: {names}."
    return RenderedMessage(
        f"⏰ {esc(timer.title)}: stopped {env} after its run. It was started on an overflow slot, "
        f"which is always freed when the run ends. {ended}"
    )


# --- the Timers screens -----------------------------------------------------------------

# A row's icon: a run in flight, else how the more recent of `lastSuccess` / `lastFailure` ended — a
# failure record takes the glyph its broadcast heads with, and a success or a timer never run reads
# as the idle clock.
_TIMER_RUNNING_ICON = "⏳"
_TIMER_IDLE_ICON = "🕒"
_TIMER_FAILURE_ICON = {
    TimerFailureOutcome.skipped: "⏭",
    TimerFailureOutcome.failed: "❌",
}

# The detail's per-field caps. A title is bounded by the controller (64 characters) and a repo by
# GitHub, so neither is clamped. An environment's name is bounded too (64, the rename rule), but it
# escapes up to 6× and the detail can name environments eight times over — the run in flight, both
# records and five judged lines — so each is fitted to _TIMER_LABEL_BUDGET rendered chars here.
# With every cap maxed at once the detail stays under Telegram's ~4096
# (test_render.py::test_the_worst_case_timer_detail_fits_telegram).
_TIMER_LABEL_BUDGET = 100
_TIMER_CRON_BUDGET = 100
_TIMER_RESULT_BUDGET = 200
_TIMER_PROMPT_BUDGET = 800


def _timer_time(at: datetime, zone: ZoneInfo, now: datetime) -> str:
    """``at`` in the timer's own zone — the zone its cron is read in — naming no zone, since the
    timezone is not surfaced: the time alone on the day ``now`` falls on there, its date as well on
    any other day, and the year only when it is not ``now``'s."""
    local = at.astimezone(zone)
    today = now.astimezone(zone)
    clock = f"{local:%H:%M}"
    if local.date() == today.date():
        return clock
    date = f"{local.day} {local:%b}"
    if local.year != today.year:
        date += f" {local.year}"
    return f"{date} {clock}"


def _timer_next(timer: Timer, zone: ZoneInfo, now: datetime) -> str:
    """When the timer next runs."""
    if timer.next_run_at is None:
        return "no next run"
    return _timer_time(timer.next_run_at, zone, now)


def _timer_last_run(timer: Timer) -> TimerSuccess | TimerFailure | None:
    """The more recent of the timer's two records, by when each run started — a timer's runs never
    overlap — or ``None`` on a timer never run."""
    records = [r for r in (timer.last_success, timer.last_failure) if r is not None]
    return max(records, key=lambda record: record.started_at, default=None)


def _timer_icon(timer: Timer) -> str:
    if timer.running is not None:
        return _TIMER_RUNNING_ICON
    last = _timer_last_run(timer)
    if isinstance(last, TimerFailure):
        return _TIMER_FAILURE_ICON[last.outcome]
    return _TIMER_IDLE_ICON


def timers_view(timers: list[Timer], *, token: str, now: datetime) -> RenderedMessage:
    """The Timers list: one tappable row per timer of every project, in the order given, then
    « Back to Home. The order is the caller's because the caller stashes it:
    :func:`kubecoder_bot.timers.render_timer_list` sorts by next run and keeps the row order under
    the generation ``token`` each row carries with its index (D146 form 3), so a tap resolves the
    timer the operator saw.

    A row reads ``{icon} {title} · {repo} · {next}`` (:func:`_timer_icon`, :func:`_timer_time`) —
    the repo because a timer belongs to a project and two projects can hold one titled alike. It
    carries no Refresh: the controller pushes every change to a timer, so the list on screen
    re-renders itself (``events.py``)."""
    rows = [
        [button(_timer_row_label(timer, now), cb2(CB_TIMER, token, str(i)))]
        for i, timer in enumerate(timers)
    ]
    rows.append([_HOME_BACK])
    if not timers:
        return RenderedMessage("<b>No timers</b>\nNo project has a timer.", rows)
    return RenderedMessage(f"<b>Timers</b> ({len(timers)})", rows)


def _timer_row_label(timer: Timer, now: datetime) -> str:
    """One Timers-list row's button text — plain, never ``parse_mode=HTML``, so unescaped."""
    zone = ZoneInfo(timer.timezone)
    return f"{_timer_icon(timer)} {timer.title} · {timer.repo} · {_timer_next(timer, zone, now)}"


def _fit_label(label: str) -> str:
    """An environment's display label cut, raw, to what escapes within :data:`_TIMER_LABEL_BUDGET`
    with a trailing ``…`` — whole when it fits. Raw, because the detail's word renderers escape
    it themselves."""
    if len(esc(label)) <= _TIMER_LABEL_BUDGET:
        return label
    return f"{_shrink_to_fit(label, _TIMER_LABEL_BUDGET - 1, from_start=False)}…"


def _timer_result(result: str | None) -> list[str]:
    """A run's result as one excerpt line — its whitespace collapsed, clamped — or no line when the
    run answered nothing."""
    excerpt = " ".join((result or "").split())
    if not excerpt:
        return []
    return [f"Result: {_clamp_escaped(excerpt, _TIMER_RESULT_BUDGET, keep='start')}"]


def timer_detail(
    timer: Timer, *, token: str, index: str, labels: Mapping[str, str], now: datetime
) -> RenderedMessage:
    """One timer's detail, opened from a Timers-list row: title and repo, schedule, next run, the
    run in flight when there is one, then the last success and the last failure, kept apart — the
    ruling's "like Jenkins does" — each with when it started, where it ran and an excerpt of what
    the turn answered. The failure also says skipped or failed and why, in the broadcast's own
    words (:func:`timer_reason`, :func:`timer_judged_lines`). The prompt closes it, clamped.

    ``labels`` maps env_id → display label, and an env absent from it is named by its env_id; every
    time reads in the timer's own zone (:func:`_timer_time`), and ``now`` is caller-supplied so the
    renderer stays pure. The controls carry on the ``<gentoken>:<index>`` of the row this was
    opened from, so they act on the timer the operator opened; « Back returns to the list."""
    zone = ZoneInfo(timer.timezone)
    fitted = {env_id: _fit_label(label) for env_id, label in labels.items()}

    def where(env_id: str | None) -> str:
        return "" if env_id is None else f" in {esc(fitted.get(env_id, env_id))}"

    if timer.cron is not None:
        cron = _clamp_escaped(timer.cron, _TIMER_CRON_BUDGET, keep="start")
        schedule = f"cron <code>{cron}</code>"
    else:
        schedule = f"at {_timer_time(timer.at, zone, now)}"
    lines = [
        f"<b>{esc(timer.title)}</b> · {esc(timer.repo)}",
        f"Schedule: {schedule}",
        f"Next run: {_timer_next(timer, zone, now)}",
    ]
    running = timer.running
    if running is not None and running.queued_until is not None:
        until = _timer_time(running.queued_until, zone, now)
        lines.append(
            f"{_TIMER_RUNNING_ICON} Queued until {until} — waiting for an environment slot"
        )
    elif running is not None:
        since = _timer_time(running.started_at, zone, now)
        lines.append(f"{_TIMER_RUNNING_ICON} Running since {since}{where(running.env_id)}")
    success = timer.last_success
    if success is None:
        lines.append("Last success: never")
    else:
        started = _timer_time(success.started_at, zone, now)
        lines.append(f"Last success: {started}{where(success.env_id)}")
        lines.extend(_timer_result(success.result))
    failure = timer.last_failure
    if failure is None:
        lines.append("Last failure: never")
    else:
        started = _timer_time(failure.started_at, zone, now)
        judged = timer_judged_lines(failure, fitted)
        head = f"Last failure: {started} — {failure.outcome.value}: {timer_reason(failure, fitted)}"
        lines.append(f"{head}:" if judged else head)
        lines.extend(judged)
        lines.extend(_timer_result(failure.result))
    prompt = _clamp_escaped(timer.prompt, _TIMER_PROMPT_BUDGET, keep="start")
    lines += ["Prompt:", f"<blockquote>{prompt}</blockquote>"]
    rows = [
        [
            button("Run now", cb2(CB_TIMER_RUN, token, index)),
            button("Delete", cb2(CB_TIMER_DELETE, token, index)),
        ],
        [button("« Back", cb(CB_MENU, "tmr"))],
    ]
    return RenderedMessage("\n".join(lines), rows)


def timer_delete_confirm(timer: Timer, *, token: str, index: str) -> RenderedMessage:
    """Confirm deleting a timer, named by its title and its repo — two projects can hold a timer
    titled alike. Both controls carry on the ``<gentoken>:<index>`` of the detail this is raised
    from, so the affirmative deletes the timer the operator saw and the « Back returns to **that
    timer's detail** (the relationship :func:`session_stop_confirm` has to its session)."""
    text = (
        f"Delete timer <b>{esc(timer.title)}</b> · {esc(timer.repo)}?\n"
        "It runs no more, and it can't be restored."
    )
    buttons = [
        [
            button("Yes, delete", cb2(CB_TIMER_DELETE_OK, token, index)),
            button("« Back", cb2(CB_TIMER, token, index)),
        ]
    ]
    return RenderedMessage(text, buttons)


# --- code-tunnel ------------------------------------------------------------------------


def tunnel_login_message(status: TunnelStatus) -> RenderedMessage:
    """The one-off device-login alert (BT-04), sent to the alerts chats when a Start-tunnel tap
    reports ``login_required`` — the live :class:`TunnelStatus` carries the device-login
    ``verification_uri`` + ``user_code`` (and an optional ``expires_at``), which the env
    snapshot does not. Button-less (no Refresh): after logging in the operator taps "Start
    tunnel" again. Operator-facing data is HTML-escaped."""
    text = (
        "<b>Device login required</b> (one-time, shared across all envs)\n"
        f'Open <a href="{esc(status.verification_uri)}">{esc(status.verification_uri)}</a>\n'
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


def _session_row_labels(sessions: list[SessionView]) -> list[str]:
    """The Sessions-list row labels: each session's title clamped to
    :data:`_SESSION_TITLE_BUDGET`, plus a ``" (claude-2)"`` name suffix on every row whose clamped
    label is not unique within this render.

    Two titles agreeing on their first 59 characters clamp to the same string and rendered
    byte-identical rows, against slice 126 R6 — the title is what tells two sessions apart from the
    list alone. The session **name** is the discriminator that always works: the worker allocates
    the lowest free ``claude``, ``claude-2``, … per env, so it is unique across the list by
    construction and the suffixed labels differ even where the titles do not. The suffix comes out
    of the budget rather than past it — the label's cap is unchanged and the title gives way — and
    only a colliding row pays it, so a list of distinct titles renders exactly as before.
    """
    clamped = [_clamp_plain(s.title, _SESSION_TITLE_BUDGET) for s in sessions]
    counts = Counter(clamped)
    labels = []
    for session, label in zip(sessions, clamped, strict=True):
        if counts[label] == 1:
            labels.append(label)
            continue
        suffix = f" ({session.name})"
        labels.append(_clamp_plain(session.title, _SESSION_TITLE_BUDGET - len(suffix)) + suffix)
    return labels


def sessions_view(
    env_id: str, sessions: list[SessionView], *, headless_count: int
) -> RenderedMessage:
    """The Sessions list for a running env: one tappable row per session opening its detail, plus
    Start-new / Back. The env list → env detail shape, one level down (#346) — the row is the whole
    entry, so the body is a count header and nothing per-session.

    ``sessions`` is the env's **interactive** sessions alone (#724) — the headless ones are a
    driven kind the operator neither attaches to nor starts from here, so they live one screen
    across, behind a ``Headless (n)`` control that appears only when ``headless_count`` is
    non-zero. That control takes the bottom row beside the back button, per the operator's
    placement, which pushes Start-new onto a row of its own.

    It carries **no Refresh**, for the reason the env detail carries none: the controller pushes an
    env's whole session set on the fleet stream, so an open list re-renders itself on every change
    and a manual re-list would be redundant chrome.

    **The row's label is the session's title**, which is what tells two sessions apart from the
    list alone (slice 126 R6). It is the wire value itself, bounded by
    :data:`_SESSION_TITLE_BUDGET` through :func:`_clamp_plain` (button text is plain, not
    parse_mode=HTML, so it is clamped without escaping) and carrying its session's name where two
    titles clamp to the same label (:func:`_session_row_labels`); the wire field is required and
    never empty — an untitled session carries its own name — so there is no fallback here. Keeping
    the per-session detail off the body is also what keeps this view's length independent of the
    session count: button labels do not count against Telegram's ~4096-char message limit.

    Each row addresses its session by INDEX into this exact list under the env's token —
    :func:`kubecoder_bot.sessions.render_sessions` stashes ``(env_id, sessions)`` under that token,
    scoped to the message this renders into, in the same act as this render, so a tap resolves the
    session the operator SAW (D146); the env id stays out of the ≤64-byte callback_data."""
    token = envtok(env_id)
    rows: list[list[InlineKeyboardButton]] = [
        [button(label, cb2(CB_SESSION, token, session_row_ref(i, headless=False)))]
        for i, label in enumerate(_session_row_labels(sessions))
    ]
    start_new = button("Start new", cb(CB_SESSION_START, env_id))
    back = button("« Back", cb(CB_ENV, env_id))
    if headless_count:
        rows.append([start_new])
        rows.append(
            [button(f"Headless ({headless_count})", cb(CB_SESSIONS_HEADLESS, env_id)), back]
        )
    else:
        rows.append([start_new, back])
    if not sessions:
        return RenderedMessage(
            "<b>Sessions</b> (0)\nNo interactive sessions — start one below.", rows
        )
    return RenderedMessage(f"<b>Sessions</b> ({len(sessions)})", rows)


def headless_sessions_view(env_id: str, sessions: list[SessionView]) -> RenderedMessage:
    """The Headless screen the Sessions list's ``Headless (n)`` control opens (#724): the env's
    headless sessions, one tappable row each, backing out to the list it was opened from.

    A row offers what an interactive row offers — its detail, and the stop behind that detail's
    confirm — so the rows are laid out and labelled by the same :func:`_session_row_labels` and
    lead to the same verbs. What differs is the ref each carries: these index the list
    :func:`kubecoder_bot.sessions.render_headless` stashes, not the Sessions list's, and
    :func:`session_row_ref` is what keeps the two apart.

    It renders empty rather than refusing to render: the control that opens it is gated on a
    non-zero count, but a pushed set can empty the screen while the operator is on it, and a
    button-less dead end is not a screen to leave them on."""
    token = envtok(env_id)
    rows: list[list[InlineKeyboardButton]] = [
        [button(label, cb2(CB_SESSION, token, session_row_ref(i, headless=True)))]
        for i, label in enumerate(_session_row_labels(sessions))
    ]
    rows.append([button("« Back", cb(CB_SESSIONS, env_id))])
    if not sessions:
        return RenderedMessage("<b>Headless</b> (0)\nNo headless sessions.", rows)
    return RenderedMessage(f"<b>Headless</b> ({len(sessions)})", rows)


def session_detail(
    env_id: str, index: str, session: SessionView, *, now: datetime
) -> RenderedMessage:
    """One session's detail screen, opened from a session row (#346): the session's name and
    state, its title, its cwd and last-activity age, then Stop / « Back to the list. It is
    to :func:`sessions_view` what :func:`env_detail` is to :func:`env_list`, with one difference —
    a :class:`SessionView` only ever arrives as a list element, so this screen is addressed by the
    same ``<envtok>:<ref>`` pair as the row it came from and hands that pair to its action
    (D146), keeping the operator's row resolvable through the confirm and back again.

    Both session screens open this one, so the ``« Back`` reads its target off the ref rather than
    fixing it: a headless row's detail backs out to the Headless screen, an interactive row's to
    the Sessions list (:func:`parse_session_row_ref`).

    The name and the title are separate lines because they answer different questions: which slot
    (``claude``, ``claude-2``, …) and which conversation. ``title`` is the wire value itself, only
    escaped and clamped — the field is required and never empty, an untitled session carrying its
    own name, so the fallback lives in the worker's derivation and is not repeated here (R4); an
    untitled session
    therefore reads the same string twice. ``now`` is caller-supplied so the relative age renders
    deterministically (the renderer stays pure — no wall-clock read)."""
    token = envtok(env_id)
    lines = [
        f"<b>{esc(session.name)}</b> — {esc(session.state.value)}",
        _clamp_raw_escaped(session.title, _SESSION_TITLE_BUDGET),
        f"<code>{esc(_display_cwd(session.cwd))}</code> · "
        f"{esc(_relative_age(session.last_activity_at, now))}",
    ]
    from_headless, _ = parse_session_row_ref(index)
    rows = [
        [
            button("Stop", cb2(CB_SESSION_STOP, token, index)),
            button(
                "« Back",
                cb(CB_SESSIONS_HEADLESS if from_headless else CB_SESSIONS, env_id),
            ),
        ]
    ]
    return RenderedMessage("\n".join(lines), rows)


def launch_cwd_picker(env_id: str, cwds: list[str]) -> RenderedMessage:
    """The launch-folder picker shown when Start-new has candidate folders (BT-01/BT-02). One
    tappable row per candidate, addressed by its **index** into ``cwds`` (the handler stashes the
    list in ``chat_data`` and resolves the index on tap), then a ``« Back`` → the Sessions list
    (``cb(CB_SESSIONS, env_id)``): the picker is opened from the list, so it backs out to it.

    The candidates arrive **already** ``/work``-relative (D087 display form), so each row's button
    label is the candidate path **verbatim** — not passed through ``_display_cwd`` (that helper is
    for the absolute recorded cwd on a session's detail). Button labels are plain text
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
    from the stash for display). Both controls carry the same ``<envtok>:<index>`` addressing as
    the detail screen this is raised from, so the confirmed stop resolves the exact session the
    operator saw and the « Back returns to **that session's detail** — the relationship
    :func:`delete_confirm` has to :func:`env_detail`, one level down (D146)."""
    text = (
        f"Stop session <b>{esc(name)}</b>?\n"
        "This removes the session and its slot; it won't be restored."
    )
    buttons = [
        [
            button("Yes, stop", cb2(CB_SESSION_STOP_OK, envtok(env_id), index)),
            button("« Back", cb2(CB_SESSION, envtok(env_id), index)),
        ]
    ]
    return RenderedMessage(text, buttons)


# --- restart ----------------------------------------------------------------------------


def restart_confirm(env_id: str, label: str) -> RenderedMessage:
    """Confirm a restart before the env's pod is recreated. Restart is how an on-disk config edit
    is applied, and the price is the pod: running sessions and tool-container state go with it, so
    the copy names that consequence. The cancel routes back to the env detail
    (``cb(CB_ENV, env_id)``), mirroring the other confirm dialogs."""
    text = (
        f"Restart <b>{esc(label)}</b>?\n"
        "This applies the on-disk config by recreating the pod; running sessions are lost. "
        "A config the controller refuses is reported without touching the running env."
    )
    buttons = [
        [button("Yes, restart", cb(CB_RESTART_OK, env_id)), button("« Back", cb(CB_ENV, env_id))]
    ]
    return RenderedMessage(text, buttons)


# --- clients (the named holders of a surface-① credential) -------------------------------


def clients_view(clients: list[ClientItem], *, token: str) -> RenderedMessage:
    """The clients list: one tappable row per named client of surface ①, opening its detail. Both
    halves are listed — chart-provisioned and store-minted alike — because the screen answers
    "which names exist", and a name absent from it would read as one nothing holds.

    The row says its ``source`` in the wire's own word beside the name, the way an env row says its
    status: which clients this screen can revoke is a fact about them, not about the keyboard, so
    it is legible before the operator taps.

    Each row addresses its client by INDEX into this exact list under the render's generation
    ``token`` — the handler stashes the list under it — so a tap resolves the client the operator
    SAW, and a tap carrying a superseded generation misses instead of resolving its index against a
    rewritten list (D146). The name never rides in the callback_data: it is proposed by the
    enrolling machine and is not bounded by anything Telegram's 64 bytes can hold."""
    controls = [button("Refresh", cb(CB_CLIENTS)), _HOME_BACK]
    if not clients:
        return RenderedMessage("<b>No clients</b>\nNo client holds a credential.", [controls])
    rows = [
        [button(f"{c.name} · {c.source.value}", cb2(CB_CLIENT, token, str(i)))]
        for i, c in enumerate(clients)
    ]
    rows.append(controls)
    return RenderedMessage(f"<b>Clients</b> ({len(clients)})", rows)


def client_detail(token: str, index: str, client: ClientItem) -> RenderedMessage:
    """One client's detail, opened from a clients-list row: where its credential comes from and
    what that means for revoking it, then « Back to the list. Render-only — the client is the
    stashed row itself.

    Only a **minted** client carries the Revoke control: a static one's credential is deployed with
    the chart, so the controller refuses to revoke it (409) and the screen says how it *is* revoked
    rather than offering a control that cannot work. The keyboard and the copy therefore say the
    same thing, which is what stops a missing button from reading as an omission."""
    back = button("« Back", cb(CB_CLIENTS))
    if client.source is ClientSource.minted:
        text = (
            f"<b>{esc(client.name)}</b> — minted\n"
            "Its credential is a record in the controller's store, and revoking it here takes "
            "effect on the next request."
        )
        rows = [[button("Revoke", cb2(CB_CLIENT_REVOKE, token, index)), back]]
    else:
        text = (
            f"<b>{esc(client.name)}</b> — static\n"
            "Its credential is provisioned by the chart, so it can't be revoked from here: drop "
            "its entry from the chart values and redeploy."
        )
        rows = [[back]]
    return RenderedMessage(text, rows)


def client_revoke_confirm(token: str, index: str, name: str) -> RenderedMessage:
    """Confirm revoking a minted client's credential (its ``name`` is resolved from the stash for
    display). The copy names what the operator loses — the credential stops working at once, and
    the machine holding it has to enrol again to get another — because revoking is destructive and
    there is nothing to restore. Both controls carry the same ``<gentoken>:<index>`` addressing as
    the detail this is raised from, so the affirmative revokes the client the operator saw and the
    « Back returns to **that client's detail** (D146)."""
    text = (
        f"Revoke the credential for <b>{esc(name)}</b>?\n"
        "It stops working on the next request; the machine holding it has to enrol again."
    )
    buttons = [
        [
            button("Yes, revoke", cb2(CB_CLIENT_REVOKE_OK, token, index)),
            button("« Back", cb2(CB_CLIENT, token, index)),
        ]
    ]
    return RenderedMessage(text, buttons)


# --- client enrollment: the approve/deny prompt (187) ------------------------------------
#
# The three terminals below name no client, because the prompt's controls carry the request id and
# nothing else (form 1) and both answer routes are a bodyless 204 — there is no name to render from.
# None is needed: the tapped prompt is edited in place, so which request resolved is the message the
# operator tapped.


def enrollment_prompt(request: PendingClientEnrollment) -> RenderedMessage:
    """The approve/deny prompt for one parked enrollment request (R4 step 3), broadcast fresh and
    untracked to every alerts chat by the stream's ``enrollment`` frame.

    Everything it renders rides the frame, so answering needs no follow-up fetch. The
    **verification code** is the point of the message: the machine asking displays the same code, so
    comparing the two is what binds the credential to the machine actually in front of the operator
    rather than to whichever LAN caller reached the unauthenticated request route. A name that
    already holds a record says so — approving replaces it and the old credential stops working at
    once — because this prompt is the only gate in front of that (there is no second confirm).

    No credential is on this message and none ever will be: the mint happens on approval and the
    credential reaches the asking machine's own poll, once (D224), so nothing here is written into
    Telegram history."""
    lines = [
        "<b>Enrollment request</b>",
        f"<b>{esc(request.name)}</b> is asking for a credential to drive KubeCoder.",
        f"Code: <b>{esc(request.verification_code)}</b>",
    ]
    if request.replaces_existing:
        lines.append(
            "That name already holds a credential — approving mints a new one and the old one "
            "stops working immediately."
        )
    lines.append("Approve only if that code is on the screen of the machine asking.")
    rows = [
        [
            button("Approve", cb(CB_ENROLL_OK, request.request_id)),
            button("Deny", cb(CB_ENROLL_NO, request.request_id)),
        ]
    ]
    return RenderedMessage("\n".join(lines), rows)


def enrollment_approved() -> RenderedMessage:
    """The terminal an approved prompt becomes. Button-less: the request is resolved, and a control
    left on it would only earn the closed line below."""
    return RenderedMessage(
        "<b>Enrollment approved</b>\nThe credential is minted; the machine asking collects it on "
        "its next poll, once."
    )


def enrollment_denied() -> RenderedMessage:
    """The terminal a denied prompt becomes. Nothing was minted, and the copy says the correction
    path — denying is how a wrong name is fixed, since the prompt cannot rename it."""
    return RenderedMessage(
        "<b>Enrollment denied</b>\nNothing was minted. The machine can ask again under another "
        "name."
    )


def enrollment_closed() -> RenderedMessage:
    """The terminal for an answer the controller no longer holds a pending request for: it was
    answered from another chat's copy of this broadcast, or it expired past its TTL. Stated rather
    than swallowed, so a second tap tells the operator what happened instead of doing nothing."""
    return RenderedMessage(
        "<b>Enrollment closed</b>\nThat request was already answered, or it expired. Nothing "
        "changed."
    )


# --- capacity ---------------------------------------------------------------------------

# k8s memory quantities reach the bot in mixed units (Ki / Mi / Gi / a bare byte count) straight
# off the controller — every memory figure on the contract is typed `str` — so the capacity view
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


def _parse_memory(quantity: str) -> float | None:
    """Parse a k8s memory quantity string to a byte count, or ``None`` when it is not a quantity
    this scan can read. Every caller degrades on ``None`` rather than raising, so a surprise value
    from the controller never crashes the capacity view."""
    text = quantity.strip()
    factor: float = 1
    number = text
    for suffix, unit_factor in _MEMORY_UNIT_FACTORS.items():
        if text.endswith(suffix):
            factor = unit_factor
            number = text[: -len(suffix)]
            break
    try:
        return float(number) * factor
    except ValueError:
        return None


def _to_gi(quantity: str) -> str:
    """Normalise a k8s memory quantity string to a uniform ``Gi`` display rounded to one decimal
    (R10). Handles the binary (``Ki``/``Mi``/``Gi``/…) and decimal (``k``/``M``/``G``/…) suffixes
    and a bare byte count. Robust like :func:`display_label_or`: an unparseable or unexpected
    quantity is returned verbatim rather than raising."""
    value = _parse_memory(quantity)
    if value is None:
        return quantity
    return f"{value / _GIB:.1f}Gi"


def _percent_tail(numerator: str, denominator: str) -> str:
    """The trailing ` · <n>%` of the capacity usage line, at one decimal. The ratio is not a wire
    field — it is computed here from the parsed quantities (R3). The tail is empty when either
    quantity is unreadable or the denominator is zero: the line then carries its figures alone
    rather than a guessed or undefined ratio."""
    top = _parse_memory(numerator)
    bottom = _parse_memory(denominator)
    if top is None or bottom is None or bottom == 0:
        return ""
    return f" · {top / bottom * 100:.1f}%"


def _environment_count_line(cap: CapacityView) -> str:
    """The one line on this screen that states a limit: the admission gate's slot count on the node
    against the cap that refuses a create or start (D066). The numerator is the wire's own count,
    not ``len(cap.environments)`` — a stopped env is a row below that holds no slot, so the two
    figures legitimately differ.

    A node with no configured cap has no denominator to render (D140 — the gate refuses everything
    there, so the missing entry is a misconfiguration the refusal names, not a limit this screen can
    state); the count still renders. While any environment sits on a timer overflow slot, the line
    says how many (slice 240)."""
    count = f"Running environments: <b>{cap.running_environments}</b>"
    if cap.max_environments is not None:
        count = f"{count} / <b>{cap.max_environments}</b>"
    if cap.overflow_environments:
        count = f"{count} ({_on_overflow(cap.overflow_environments)})"
    return count


def _on_overflow(count: int) -> str:
    """How many of the node's environments sit on a timer overflow slot (slice 240) — the clause
    the capacity line and the at-capacity refusal both carry while any overflow is in use."""
    if count == 1:
        return "1 on a timer overflow slot"
    return f"{count} on timer overflow slots"


def capacity_view(cap: CapacityView, labels: dict[str, str]) -> RenderedMessage:
    """The node-capacity view: measured usage against the node's allocatable total with a
    percentage, the admission count against the node's cap, then one row per env. ``labels`` maps
    env_id → display label (built by the handler from ``list_environments``, since a
    :class:`CapacityEnvironment` carries no ``name``, A1); a capacity env absent from the map falls
    back to its env_id so a missing join never blanks a row (BT-04). The rows are ordered by the
    label each one shows — :func:`visible_name_key`, the comparison :func:`env_list` sorts by, with
    a fallback env_id ordered as the label it is — so the two screens agree on where an env sits.

    The node-level ``committed_memory`` and the overcommit factor over it are on the wire and
    deliberately unrendered: admission counts environments rather than summing memory (D066), so
    that figure gates nothing. The per-env ``committed_memory`` is still the limits half of a row.

    The header figure is whole-node usage, so it legitimately exceeds the sum of the env rows. The
    remainder is left unnamed: its contributors cannot be enumerated from this view's data — a
    second controller on the same node runs env pods that land in the header with no row here.

    Usage is ``None`` when the metrics read was unavailable, and per env also when the env has no
    pod or no sample (R7). The view then states that usage is unavailable and renders the node, the
    total and every env's limits as usual — it never blanks and never errors. The two env-row forms
    key off ``used_memory`` being null rather than off the status, so an env whose pod carries no
    sample renders like a stopped one and the R7 fallback needs no separate row logic. A ``"0"``
    usage is a measurement, not a missing value, and renders as a figure.

    Every memory figure is normalised to a uniform Gi display via :func:`_to_gi` (R10) — no mixed
    Ki/Mi units."""
    total = esc(_to_gi(cap.allocatable_memory))
    if cap.used_memory is None:
        usage_line = f"Memory usage: unavailable · total <b>{total}</b>"
    else:
        used = esc(_to_gi(cap.used_memory))
        pct = _percent_tail(cap.used_memory, cap.allocatable_memory)
        usage_line = f"Memory usage: <b>{used}</b> / <b>{total}</b>{pct}"
    parts = [
        f"<b>Capacity</b> · {esc(cap.node)}",
        usage_line,
        _environment_count_line(cap),
    ]
    if cap.environments:
        parts.append("")
        parts.append("Environments:")
        rows = sorted(
            ((labels.get(e.env_id, e.env_id), e) for e in cap.environments),
            key=lambda row: visible_name_key(row[0]),
        )
        for label, e in rows:
            limits = esc(_to_gi(e.committed_memory))
            if e.used_memory is None:
                figures = limits
            else:
                figures = f"{esc(_to_gi(e.used_memory))} / {limits}"
            parts.append(f"• {esc(label)} — {esc(e.status.value)} — {figures}")
    return RenderedMessage("\n".join(parts), [[_HOME_BACK]])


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
            figures = f"{esc(running)}/{esc(cap)}"
            overflow = extra.get("overflowEnvironments")
            if overflow:
                figures = f"{figures}, {_on_overflow(overflow)}"
            lines.append(f"Node <b>{esc(node)}</b> is at capacity ({figures}).")
        lines.append("Stop or delete an env, then try again.")
    elif problem.type == "name-conflict":
        # A duplicate display name (BT-09): a bot-authored line alongside the controller's problem
        # detail, mirroring the admission-blocked special case. The rename flow stays awaiting so
        # the next typed name is a retry (handled in the dispatcher).
        lines.append("That name is already used by another environment — try a different one.")
    return "\n".join(lines)


# The banner's frame. No message this bot renders opens with a blockquote and Telegram nests none,
# so a message that opens with this tag carries a banner, and the first close tag ends it.
_BANNER_OPEN = "<blockquote>"
_BANNER_CLOSE = "</blockquote>"


def with_banner(rendered: RenderedMessage, banner: str) -> RenderedMessage:
    """``rendered`` with ``banner`` — a refusal or an error — set above its content in a quote
    block, its buttons kept so a retry works."""
    return replace(rendered, text=f"{_BANNER_OPEN}{banner}{_BANNER_CLOSE}\n{rendered.text}")


def without_banner(text: str) -> str:
    """``text`` — a message's HTML as Telegram hands it back — with the banner :func:`with_banner`
    set on it taken off, or unchanged when it carries none."""
    if not text.startswith(_BANNER_OPEN):
        return text
    return text.partition(_BANNER_CLOSE)[2].removeprefix("\n")


def something_went_wrong() -> str:
    """The last-resort error notice (R1): the text the PTB error handler posts when an otherwise-
    unhandled exception escapes a handler, so a failed action always yields operator-visible
    feedback instead of a silently dismissed spinner. Deliberately generic — a genuine controller
    refusal renders its specific problem via :func:`refusal`; this is only the net for the rest."""
    return f"<b>Something went wrong</b>\n{_RETRY_LINE}"


def view_expired() -> RenderedMessage:
    """The stale-tap recovery terminal for a token-addressed ``cb2`` action whose per-chat stash is
    gone (D146). A two-argument session / launch-cwd button carries only
    ``<envtok>:<index>`` — the env id is out of the inline data — so once the stash that keyed the
    token is evicted or lost (a bot restart drops the in-memory ``chat_data``), the token can no
    longer recover the env id. The tap therefore degrades to a **non-env-specific** recovery — a
    terminal line + an Envs control back to the env list — and NEVER acts (it can't act on the
    wrong env because it resolves to no env at all). This is the accepted 64-byte-fit tradeoff,
    consistent with the bot's stale-tap-recovery posture (R4).

    The clients screen (187) shares this terminal for the same reason: its buttons carry a
    per-render generation token, which addresses no env either, so a miss resolves to nothing."""
    return RenderedMessage(
        "That view has expired — open Envs to continue.",
        [[button("Envs", cb(CB_MENU, "ls"))]],
    )


def workflow_interrupted(flow: str) -> RenderedMessage:
    """The terminal line for a ``/create`` or ``/rename`` ended by a message that is not its typed
    answer — one carrying no text, an edit, a forward (R5's navigation rule) — ``flow`` is the word
    for which, "create" or "rename". Said rather than swallowed: without it the operator would watch
    what they sent do nothing.

    Carries the same Envs control :func:`view_expired` does, and for the same reason — the flow is
    over and the screen it left behind is spent, so the recovery is a route on rather than a
    retry."""
    return RenderedMessage(
        f"Something else arrived, so the {flow} was cancelled — nothing was applied.",
        [[button("Envs", cb(CB_MENU, "ls"))]],
    )
