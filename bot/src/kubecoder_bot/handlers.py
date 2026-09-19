"""The bot's brain-free orchestration of inbound Telegram updates: turn taps and typed
commands into surface ① calls, rendered back as messages (D017/D024/D040).

This is the PTB handler layer. It owns no env state — every decision reads from the
controller or edits a remembered message. Shared services (the controller client, the
bot-global :class:`~kubecoder_bot.state.BotState`, and the :class:`Settings`) are stashed
on ``application.bot_data`` at build time and reached through ``context.bot_data``.

Topology (registered by :func:`register_handlers`):

- **Auth gate** (group ``-1``) — a :class:`~telegram.ext.TypeHandler` that drops any update
  not from an allow-listed private chat by raising :class:`ApplicationHandlerStop`, so an
  unauthorised update produces no outbound calls (R5/AC6).
- **rename + create** — one :class:`~telegram.ext.ConversationHandler` carrying both the
  ``AWAITING_REPO`` create flow (R3: recents → type-to-search → tap-to-create) and the
  ``AWAITING_NAME`` rename free-text capture. Anything that is not the live state's own next
  step ends the flow and then does what it says — or says only that it ended, when it names no
  screen (a non-text message, an edit, a forward) — which is R5's navigation rule; and a message
  appearing in the chat while it waits on typed input ends it for its own next step too (R5's
  interleaving rule); a mid-rename ``Create`` tap is a reentry of the same conversation's Create
  entry_point (no cross-conversation handoff).
- **Commands** — ``/start`` ``/help`` (intro), ``/ls``, ``/capacity``, ``/clients``.
- **Env actions** — one :class:`~telegram.ext.CallbackQueryHandler` for the per-env detail
  buttons and the remaining menu taps.
- **Idle text** — any non-command text outside the conversation re-dumps the intro (R1).

Synchronous controller refusals (admission/namespace/validation) render inline (R6).

Every entry point that can reach the controller — typed or tapped — carries
:func:`~kubecoder_bot.typing_indicator.with_typing`, which raises Telegram's typing action once the
action has been running long enough to be worth signalling and holds it up for the rest of it
(slice 085 §3 / D174 — a fast action raises none at all, deliberately). The handler entry point is
the seam because it is the one place that has both the ``Bot`` and the ``chat_id`` in hand;
``show_intro`` / ``idle_text`` / ``auth_gate`` / ``on_error`` make no controller call and are
deliberately left out.
"""

from __future__ import annotations

import functools
import logging
import secrets
import warnings
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from telegram import Update
from telegram.constants import ChatType, ParseMode
from telegram.ext import (
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

from kubecoder_contracts import ClientItem, Environment, SessionView, Timer, TunnelState

from . import render
from .controller_client import ControllerClient, ControllerError
from .messaging import _NO_PREVIEW, send_or_edit
from .sessions import SessionSets, render_headless, render_sessions
from .stash import (
    CWD_CANDIDATES,
    HEADLESS_STASH,
    SESSION_STASH,
    WORKFLOW_INTERRUPTED,
    screen_token,
    stash_get,
    stash_put,
)
from .state import BotState, SessionScreen, TimerClaim, TimerScreen
from .timers import TimerSet, render_timer_list, timer_row
from .typing_indicator import with_typing

logger = logging.getLogger(__name__)

# The create state of the merged rename/create conversation: awaiting a repo (typed name or a tap).
AWAITING_REPO = 1
# The rename state of the merged conversation: awaiting the new display name (typed free text).
# Distinct from AWAITING_REPO so the two states keep independent per-(chat, user) meaning within the
# one handler (BT-05).
AWAITING_NAME = 2

# The persistent reply-keyboard action-bar labels (BT-01/BT-02). They are matched verbatim by
# the label-routing handlers and excluded from the in-/create fuzzy-search filter so a tap is
# never swallowed as a query. Kept in sync with render.action_keyboard().
ACTION_CREATE = "Create"
ACTION_ENVS = "Envs"
ACTION_HOME = "Home"
_ACTION_LABELS_RE = f"^({ACTION_CREATE}|{ACTION_ENVS}|{ACTION_HOME})$"
_HUB_LABELS_RE = f"^({ACTION_ENVS}|{ACTION_HOME})$"

# The one message shape the merged create/rename conversation reads a line off: a FRESH message
# (Telegram delivers an in-place edit as ``edited_message``, so ``update.message`` — which those
# handlers read — is ``None`` on it) that was composed in this chat rather than forwarded in.
# Every route that reads such a line carries this — both states' captures and the hub-label
# fallback — because nothing else is the operator entering the flow's answer and pressing send
# (R5); whatever fails it reaches the class net in ``fallbacks`` and ends the flow. The routes that
# read no typed answer are deliberately left wide: the two create entry_points (an edited or
# forwarded ``/create`` or ``Create`` re-enters the create, the same outcome its tap has) and the
# command fallback (it reads ``effective_message``, so an edited command ends the flow and still
# runs what it names).
_OPERATOR_TYPED = filters.UpdateType.MESSAGE & ~filters.FORWARDED

# bot_data keys for the shared services.
_CONTROLLER = "controller"
_STATE = "state"
_SETTINGS = "settings"
_SESSION_SETS = "session_sets"
_TIMERS = "timers"

# chat_data key: the current /create picker's candidate generation — a single-entry
# ``{gentoken: (candidates, title)}`` stash. Each picker render (``create_entry``, ``search_repos``)
# mints a FRESH gentoken and replaces this wholesale, so only the picker on screen resolves: a tap
# carrying a superseded generation's token misses and degrades to a create restart instead of
# resolving its index against a rewritten list and creating the wrong repo (#269). Unlike the
# env-scoped D146 stashes below (keyed by ``envtok``, one live entry per env), the create picker has
# no env yet, so its key is a per-render generation token and each render supersedes the last. The
# title rides in the stash value — the ONLY thing distinguishing the two pickers ``confirm_back``
# can return to (recents vs fuzzy matches) — so it moves in lockstep with the candidates.
_CANDIDATES = "candidates"
_RECENTS_TITLE = "<b>Recent repos</b>"
# chat_data key: the clients screen's rendered list — a single-entry
# ``{gentoken: list[ClientItem]}`` stash with the same generation semantics as the /create picker
# above, and for the same reason: a named client has no env to scope a token by, and its NAME is
# proposed by the enrolling machine, so neither D146 form that keys on an env applies (form 3,
# `docs/runtime/callback-data.md`). Each list render replaces this wholesale, so only the screen the
# operator is looking at resolves — a revoke confirm left on screen under an older generation misses
# and recovers instead of resolving its index against a rewritten list and revoking a different
# client's credential.
_CLIENT_STASH = "client_stash"
# chat_data keys for the rename capture: the target env_id (NEVER the name — a name can be 64 chars,
# so only the bounded env_id is stashed, BT-05) and the message_id of the prompt itself — the
# tapped path edits the env card into it, the typed path consumes it into a button-less line (D173).
_RENAME_ENV = "rename_env"
_RENAME_MSG = "rename_msg"

# Width (in bytes) of the /create picker's per-render generation token. Same width as
# _ENVTOK_HEX (4 bytes → 8 hex chars), so a cross-generation collision across the handful of live
# pickers in a chat is negligible; a collision would let a superseded tap resolve, which the
# fresh-per-render token exists to prevent (#269). Unlike envtok, it is NOT derived from an env id —
# the create picker has no env yet — it is minted fresh per render.
_GENTOKEN_BYTES = 4


def _stash_candidates(context: ContextTypes.DEFAULT_TYPE, candidates, title: str) -> str:
    """Stash ``candidates`` + ``title`` under a FRESH generation token, REPLACING any prior /create
    picker generation, and return the token the render addresses its buttons with. Wholesale
    replacement (not the LRU append the env stashes use) is what makes a superseded picker's token
    miss: only the current generation is ever present, so a tap carrying an older token degrades to
    a restart rather than resolving its index against this list (#269)."""
    token = secrets.token_hex(_GENTOKEN_BYTES)
    context.chat_data[_CANDIDATES] = {token: (list(candidates), title)}
    return token


def _controller(context: ContextTypes.DEFAULT_TYPE) -> ControllerClient:
    return context.bot_data[_CONTROLLER]


def _state(context: ContextTypes.DEFAULT_TYPE) -> BotState:
    return context.bot_data[_STATE]


def _session_sets(context: ContextTypes.DEFAULT_TYPE) -> SessionSets:
    return context.bot_data[_SESSION_SETS]


def _timers(context: ContextTypes.DEFAULT_TYPE) -> TimerSet:
    return context.bot_data[_TIMERS]


def _manual_url(context: ContextTypes.DEFAULT_TYPE) -> str | None:
    """The manual address the intro points at, from the pod environment — None when the bot's
    Deployment sets no ``KUBECODER_MANUAL_URL``, in which case the intro carries no pointer."""
    return context.bot_data[_SETTINGS].manual_url


# --- auth gate (group -1) ---------------------------------------------------------------


async def auth_gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """DM-only (R5): allow only a private chat whose id is allow-listed; drop everyone else
    before any handler runs (so unauthorised updates produce no outbound calls — AC6)."""
    settings = context.bot_data[_SETTINGS]
    chat = update.effective_chat
    if chat is None or chat.type != ChatType.PRIVATE or chat.id not in settings.allowed_chat_ids:
        raise ApplicationHandlerStop


# --- refusal helper (R6) ----------------------------------------------------------------


async def _refuse(context: ContextTypes.DEFAULT_TYPE, chat_id: int, exc: ControllerError) -> None:
    """Render a synchronous controller refusal inline, as a fresh message so the menu/detail
    it came from stays put (the operator can immediately retry from there)."""
    await context.bot.send_message(
        chat_id,
        render.refusal(exc.problem),
        parse_mode=ParseMode.HTML,
        link_preview_options=_NO_PREVIEW,
    )


async def _consume(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int | None,
    rendered: render.RenderedMessage,
) -> None:
    """Consume a **superseded** prompt/dialog — one the live view has moved off — by editing it
    into ``rendered``, which must be **button-less** (D173). Every control left on such a message
    is either dead (``renclr:`` outside AWAITING_NAME acks and does nothing) or harmful (``e:``
    routes to ``_show_env``, whose ``track_message`` re-points the env's tracking at the stale
    message — latest-wins per chat — so one tap would send every later stream-driven edit to the
    wrong message). A missing ``message_id`` (a lost stash after a restart mid-capture) degrades
    to doing nothing: there is no message to retire.

    **Call this only after the tracking has moved off ``message_id``.** This edit is a full
    Telegram round-trip, and a frame landing inside it renders to whatever
    ``messages_for`` returns — so while this message is still the tracked one, the frame would edit
    it back into a live env card *after* the consume, resurrecting exactly the stale-live-card the
    consume exists to remove. Moving the tracking first makes this edit the guaranteed last write
    to the message. The sibling :func:`_retire_prompt` is for a message nothing superseded."""
    if message_id is None:
        return
    await send_or_edit(context.bot, chat_id, rendered, message_id)


async def _retire_prompt(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int | None,
    rendered: render.RenderedMessage,
) -> None:
    """Replace a spent prompt that **nothing superseded** — the terminal-rename-refusal path, where
    no env card was created and this message therefore stays the env's only, tracked view (D173).
    Deliberately NOT :func:`_consume`: the tracking never moved, so there is no stale-card hazard to
    close and no reason to demand a button-less replacement. Only the prompt's dead ``Clear`` has to
    go; its ``« Back`` re-tracks the id it already holds (a no-op) and re-renders the detail, so
    ``rendered`` keeps it rather than leaving the operator on a dead end. Same ``None`` degrade."""
    if message_id is None:
        return
    await send_or_edit(context.bot, chat_id, rendered, message_id)


def _drop_workflow_stashes(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Forget everything the merged create/rename conversation holds — the create picker's
    candidate generation, the rename's target env_id + prompt message_id, and the flag R5's
    interleaving rule reads. Dropping all four is what leaves nothing behind that could resolve a
    later tap, capture a later line, or refuse the next flow. ``rename_cancel`` is the one abandon
    path that does not come through here: it pops the rename pair inline and leaves the flag to the
    next flow's window, which clears it on the way into waiting."""
    context.chat_data.pop(_CANDIDATES, None)
    context.chat_data.pop(_RENAME_ENV, None)
    context.chat_data.pop(_RENAME_MSG, None)
    context.chat_data.pop(WORKFLOW_INTERRUPTED, None)


async def _ack(query) -> None:
    """Answer a callback query to dismiss the client-side spinner — best-effort (R4). Answering is
    not load-bearing: a stale query (a tap that outlived a bot restart), an already-answered one, or
    a transient Telegram/transport failure raises here, and swallowing it lets the handler go on to
    render the operator's view instead of aborting with the spinner still spinning. The owning
    handler acks exactly once; a delegated restart re-entering ``create_entry`` never re-answers."""
    try:
        await query.answer()
    except Exception:  # noqa: BLE001 — the ack is cosmetic; a failure must never abort the flow
        logger.debug("answering callback query failed", exc_info=True)


# --- a message that landed while the flow waited (R5's interleaving rule) ----------------
#
# A create or rename waiting on typed input is answered by whatever the operator sends next — so a
# message APPEARING in the chat in the meantime moves the prompt off the bottom and the next line
# is no longer an answer to it. The flow is over from that moment, for the typed line and for every
# one of its own controls alike: ``Clear`` is a rename (an empty name resets the title to the env
# id) and ``rok:`` creates an environment, so a control surviving here would land the very mutation
# the cancellation exists to stop.
#
# The two halves are a flag on ``chat_data`` (:data:`~kubecoder_bot.stash.WORKFLOW_INTERRUPTED`):
# :meth:`~kubecoder_bot.events.EventRenderer._note_arrival` raises it on the frame paths' fresh
# sends, and the wrappers below read it where the flow next acts and clear it whenever the flow
# renders and goes back to waiting. Checking at the flow's own handlers rather than at every
# outbound send is what keeps the rule inside the conversation.
#
# The prompt's ``« Back`` (:func:`rename_cancel`) is deliberately NOT guarded: it neither mutates
# nor keeps the flow alive — it drops the stashes and renders the env detail, which is the same
# outcome R5's navigation rule gives every other button. Guarding it would make the one tap that
# already ends the flow the one tap that answers with a refusal instead of its screen.


async def _cancel_interrupted(update: Update, context: ContextTypes.DEFAULT_TYPE, flow: str) -> int:
    """End the flow a message interrupted and say so, instead of acting. A FRESH send, never an
    edit of the prompt or picker the operator acted on: the interruption is a message having
    appeared, so that message — not the flow's screen — is what the chat now ends with, and the
    answer belongs where the operator is looking."""
    _drop_workflow_stashes(context)
    if update.callback_query is not None:
        await _ack(update.callback_query)
    await send_or_edit(context.bot, update.effective_chat.id, render.workflow_interrupted(flow))
    return ConversationHandler.END


def _opens_flow_window(
    handler: Callable[..., Awaitable[Any]],
) -> Callable[..., Awaitable[Any]]:
    """Wrap a handler of the merged conversation so that returning into a waiting state opens a
    FRESH window: the flow has just rendered, so whatever landed before that is behind the
    operator's eyes and interrupts nothing.

    Every path into ``AWAITING_REPO``/``AWAITING_NAME`` runs through one of these wrappers, which is
    what makes a flag left standing by a flow that ENDed harmless — the next flow clears it on its
    way into waiting, before anything can read it."""

    @functools.wraps(handler)
    async def wrapper(
        update: Update, context: ContextTypes.DEFAULT_TYPE, *args: Any, **kwargs: Any
    ) -> Any:
        state = await handler(update, context, *args, **kwargs)
        if state in (AWAITING_REPO, AWAITING_NAME):
            context.chat_data.pop(WORKFLOW_INTERRUPTED, None)
        return state

    return wrapper


def _flow_step(
    flow: str,
) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
    """Wrap one of the live conversation's own steps with the interleaving rule: if a message has
    appeared since the flow last rendered, the step does not act — the flow is cancelled and
    answered, whichever step it was. ``flow`` is the word the answer names it by.

    The conversation's ENTRY points take :func:`_opens_flow_window` alone: they start a flow rather
    than act inside one, so nothing that landed before them is an interruption of anything."""

    def decorate(handler: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        stepped = _opens_flow_window(handler)

        @functools.wraps(handler)
        async def wrapper(
            update: Update, context: ContextTypes.DEFAULT_TYPE, *args: Any, **kwargs: Any
        ) -> Any:
            if context.chat_data.get(WORKFLOW_INTERRUPTED):
                return await _cancel_interrupted(update, context, flow)
            return await stepped(update, context, *args, **kwargs)

        return wrapper

    return decorate


# --- intro / menu -----------------------------------------------------------------------


async def show_intro(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """``/start`` / ``/help`` outside a workflow, and the idle-text fallback (R1)."""
    await send_or_edit(context.bot, update.effective_chat.id, render.intro(_manual_url(context)))


async def idle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Any non-command text received while idle re-dumps the intro (R1). When the create
    conversation is active it consumes the text first (fuzzy search), so this never fires
    mid-workflow."""
    await send_or_edit(context.bot, update.effective_chat.id, render.intro(_manual_url(context)))


# --- /create conversation (R3) ----------------------------------------------------------


@_opens_flow_window
@with_typing
async def create_entry(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, already_answered: bool = False
) -> int:
    """Enter /create (via the command or the ``m:create`` tap): show the last 10 repos as
    buttons and invite a typed name. Stores the candidate list in ``chat_data`` so the
    index-addressed buttons resolve on tap.

    ``already_answered`` is set by the delegating restart paths (``pick_repo`` / ``confirm_create``
    / ``confirm_back`` on a lost candidate stash) — they have already answered the callback query,
    so ``create_entry`` must NOT answer it again (R4): Telegram invalidates a query once answered,
    and a second answer would raise and abort the recovery before the recents re-fetch. A genuine
    entry (the ``/create`` command, the ``m:create`` tap, the Create action-bar label) leaves it
    ``False`` and acks here.

    Entering /create abandons any in-progress rename: a mid-rename Create tap reenters this same
    merged conversation (allow_reentry checks the Create entry_point before AWAITING_NAME's own
    handlers), so this is where the rename stash is dropped — the merged-conversation replacement
    for the old cross-conversation state poke (R6). A no-op when no rename is active."""
    chat_id = update.effective_chat.id
    message_id = None
    if update.callback_query is not None:
        if not already_answered:
            await _ack(update.callback_query)
        message_id = update.callback_query.message.message_id
        # The Create control sits on the env list, so this tap turns that message into the repo
        # picker. Release the chat's list claim BEFORE the edit lands, or a state frame
        # arriving after it would re-render the picker back into the list.
        _state(context).untrack_list_message(chat_id, message_id)
    context.chat_data.pop(_RENAME_ENV, None)
    context.chat_data.pop(_RENAME_MSG, None)
    try:
        recents = await _controller(context).recent_repos()
    except ControllerError as exc:
        await _refuse(context, chat_id, exc)
        return ConversationHandler.END
    token = _stash_candidates(context, recents, _RECENTS_TITLE)
    await send_or_edit(
        context.bot,
        chat_id,
        render.repo_picker(recents, title=_RECENTS_TITLE, token=token),
        message_id,
    )
    return AWAITING_REPO


@_flow_step("create")
@with_typing
async def search_repos(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Typed text during /create → controller fuzzy match (R3.2), rendered by the
    placeholder-then-fresh-send pattern (D173): fresh-send the bar-carrying "Searching…"
    placeholder **before** the call, then fresh-send the ranked-matches picker as a NEW message
    below it. The placeholder's fresh send re-summons the action bar (only a fresh send can carry
    a reply keyboard) and lands below the operator's typed message; it is left in place because a
    bar-carrying message cannot be edited — Telegram rejects ``editMessageText`` on it (#301) —
    and the picker's inline keyboard could not ride it anyway (one ``reply_markup`` per message).
    A refusal likewise fresh-sends below the placeholder and stays in AWAITING_REPO so the next
    typed text retries."""
    chat_id = update.effective_chat.id
    text = (update.message.text or "").strip()
    await send_or_edit(context.bot, chat_id, render.searching_placeholder(text))
    try:
        matches = await _controller(context).search_repos(text)
    except ControllerError as exc:
        await _refuse(context, chat_id, exc)
        return AWAITING_REPO
    title = f"<b>Matches</b> for “{render.esc(text)}”"
    token = _stash_candidates(context, matches, title)
    await send_or_edit(context.bot, chat_id, render.repo_picker(matches, title=title, token=token))
    return AWAITING_REPO


def _candidate_addr(data: str | None) -> tuple[str, str, str]:
    """Peel a create-picker callback ``<verb>:<gentoken>:<index>`` into ``(gentoken, ":", index)``:
    partition off the verb (already matched by the registered pattern), then partition the remainder
    on the next colon — the same two-step colon peel the D146 ``cb2`` dispatch uses."""
    _, _, rest = (data or "").partition(":")
    return rest.partition(":")


def _candidate(context: ContextTypes.DEFAULT_TYPE, token: str, idx_str: str):
    """Resolve the candidate the picker's ``token:index`` button points at, or ``None`` — on a token
    MISS (superseded generation / evicted / bot restart) or an out-of-range index. Callers restart
    the /create workflow on ``None`` rather than crash or mis-resolve. The bounds check is explicit
    (``0 <= i < len``), not a bare ``IndexError``: Python lets a negative index wrap to the last
    candidate (``candidates[-1]``), which would silently resolve a never-legitimately-emitted
    negative index to the wrong repo instead of degrading (mirrors the D146 session/cwd guard)."""
    gen = stash_get(context.chat_data, _CANDIDATES, token)
    if gen is None:
        return None
    candidates, _title = gen
    try:
        i = int(idx_str)
    except ValueError:
        return None
    return candidates[i] if 0 <= i < len(candidates) else None


@_flow_step("create")
@with_typing
async def pick_repo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Tap a repo — from the **recents** list or from a **fuzzy search**, alike: confirm the exact
    ``owner/Name`` first, creating nothing yet (R4). Every route into a create is a single tap on a
    heavyweight action, so every create is confirmed; the recents half of D076 (a recents pick is an
    explicit selection, so it creates on one tap) is overruled — see ``docs/ux/confirmations.md``.
    The confirm replaces the picker in place, so nothing is stranded. It carries the picker's own
    generation ``token:index`` forward, so a stale picker's tap misses rather than resolving against
    a newer list (#269)."""
    query = update.callback_query
    await _ack(query)
    chat_id = query.message.chat.id
    message_id = query.message.message_id
    token, _, idx_str = _candidate_addr(query.data)
    repo = _candidate(context, token, idx_str)
    if repo is None:  # superseded generation / lost list (e.g. bot restart) → restart the workflow
        return await create_entry(update, context, already_answered=True)
    confirm = render.repo_create_confirm(repo.repo, token, idx_str)
    await send_or_edit(context.bot, chat_id, confirm, message_id)
    return AWAITING_REPO


@_flow_step("create")
@with_typing
async def confirm_create(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Confirm-create of the picked repo (the ``rok:`` tap), whichever picker it came from: POST
    /environments for the confirmed repo, then track → "Creating…" → end (R4). Runs inside /create
    so the token-keyed candidate stash still resolves the index — which is why ``pick_repo`` stays
    in AWAITING_REPO when it raises the confirm. A confirm left on screen after a new picker render
    carries a superseded generation token, so it misses and restarts rather than creating the repo
    the newer list happens to hold at that index (the load-bearing #269 site)."""
    query = update.callback_query
    await _ack(query)
    chat_id = query.message.chat.id
    message_id = query.message.message_id
    token, _, idx_str = _candidate_addr(query.data)
    repo = _candidate(context, token, idx_str)
    if repo is None:  # superseded generation / lost list (e.g. bot restart) → restart the workflow
        return await create_entry(update, context, already_answered=True)
    return await _do_create(context, chat_id, message_id, repo.repo)


@_flow_step("create")
@with_typing
async def confirm_back(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Back out of the confirm (the ``rbk:<token>`` tap): re-render the picker the operator came
    from — recents or fuzzy matches — from the candidate generation the token addresses, under its
    stashed title, with no new controller call. Creates nothing (R4). A token miss (superseded
    generation / bot restart) or an empty candidate list — the confirm is only reachable from a
    non-empty picker — restarts the workflow."""
    query = update.callback_query
    await _ack(query)
    chat_id = query.message.chat.id
    message_id = query.message.message_id
    _, _, token = (query.data or "").partition(":")
    gen = stash_get(context.chat_data, _CANDIDATES, token)
    if not gen or not gen[0]:
        return await create_entry(update, context, already_answered=True)
    candidates, title = gen
    picker = render.repo_picker(candidates, title=title, token=token)
    await send_or_edit(context.bot, chat_id, picker, message_id)
    return AWAITING_REPO


async def _do_create(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, repo: str
) -> int:
    """POST /environments → render "Creating…" in place, track the message so the eventual
    ready/error event edits it, and end the conversation. A blocked create renders the
    refusal inline and stays in the workflow so the operator can retry (R6)."""
    try:
        env = await _controller(context).create_environment(repo)
    except ControllerError as exc:
        await _refuse(context, chat_id, exc)
        return AWAITING_REPO
    await _render_card(context, chat_id, message_id, env, header_word="Creating…")
    context.chat_data.pop(_CANDIDATES, None)
    return ConversationHandler.END


# --- top-level commands -----------------------------------------------------------------


@with_typing
async def cmd_ls(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    try:
        await _show_env_list(context, chat_id)
    except ControllerError as exc:  # controller down / refusal → operator-visible feedback (R1)
        await _refuse(context, chat_id, exc)


@with_typing
async def cmd_capacity(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    try:
        await _show_capacity(context, chat_id)
    except ControllerError as exc:  # controller down / refusal → operator-visible feedback (R1)
        await _refuse(context, chat_id, exc)


@with_typing
async def cmd_clients(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """The clients screen's typed entry point (187): which named clients hold a surface-①
    credential, and the way to revoke a minted one. A typed command like ``/capacity`` rather than
    an action-bar label — the bar's three slots are the everyday actions (BT-01); the Home hub's
    ``Clients`` button is the tapped route to the same screen."""
    chat_id = update.effective_chat.id
    try:
        await _show_clients(context, chat_id)
    except ControllerError as exc:  # controller down / refusal → operator-visible feedback (R1)
        await _refuse(context, chat_id, exc)


# --- action-bar (reply-keyboard) routing (BT-02) ----------------------------------------


@with_typing
async def action_hub(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Route a top-level (idle) ``Envs`` / ``Home`` action-bar tap to its hub action — the env
    list (the ``/ls`` view) or the Home hub. ``Create`` is not routed here: it is a conversation
    entry_point (``create_entry``) so a tap enters the ``/create`` flow."""
    chat_id = update.effective_chat.id
    try:
        if (update.message.text or "").strip() == ACTION_HOME:
            await _show_home(context, chat_id)
        else:
            await _show_env_list(context, chat_id)
    except ControllerError as exc:  # controller down / refusal → operator-visible feedback (R1)
        await _refuse(context, chat_id, exc)


async def action_hub_abandon(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """An ``Envs`` / ``Home`` action-bar tap mid-workflow (BT-02): abandon the half-finished
    create OR rename (drop both workflow stashes) and run the hub action, then end the merged
    conversation — no "are you sure". Only the hub labels reach here; a ``Create`` tap mid-workflow
    re-enters ``create_entry`` instead via the entry_point + ``allow_reentry``."""
    _drop_workflow_stashes(context)
    await action_hub(update, context)
    return ConversationHandler.END


# --- leaving a live create/rename (R5) --------------------------------------------------

# The bot's top-level commands, read twice: :func:`register_handlers` registers each as an idle
# ``CommandHandler``, and :func:`workflow_abandon_command` runs the same target mid-flow. One table
# so a command can never gain an idle route without also gaining the mid-flow one. ``/create`` is
# absent deliberately — it is a conversation entry_point, so it re-enters the flow (allow_reentry)
# rather than ending it.
_COMMANDS = {
    "start": show_intro,
    "help": show_intro,
    "ls": cmd_ls,
    "capacity": cmd_capacity,
    "clients": cmd_clients,
}


def _command_name(text: str | None) -> str:
    """The command word of ``text``, lowercased and stripped of its leading ``/`` and any
    ``@botname`` suffix. A bare ``/`` yields ``""``, which routes like any unknown command."""
    word = (text or "").partition(" ")[0]
    return word[1:].partition("@")[0].lower()


async def workflow_abandon_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Any bot command typed while a create/rename is live: end the flow, drop what it holds, and
    run the command anyway — nothing asked for confirmation (R5's navigation rule). The command is
    dispatched off ``_COMMANDS`` here rather than left to the global registration, because a
    conversation only ends by CONSUMING the update and a consumed update never reaches the
    handlers registered after it. An unknown command (a bare ``/`` included) re-shows the intro,
    exactly as it does from idle."""
    _drop_workflow_stashes(context)
    await _COMMANDS.get(_command_name(update.effective_message.text), show_intro)(update, context)
    return ConversationHandler.END


async def workflow_abandon_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Any inline button the live state does not own — a menu tap, another screen's control, an
    older card's: end the flow, drop what it holds, and render the screen the button names (R5's
    navigation rule). Only reached as a fallback, so the state's own controls and the
    conversation's entry points have already claimed their taps by the time an update arrives
    here."""
    _drop_workflow_stashes(context)
    await on_callback(update, context)
    return ConversationHandler.END


def _live_flow(context: ContextTypes.DEFAULT_TYPE) -> str:
    """Which of the merged conversation's two flows a cancellation names: the rename stashes the
    env it targets, the create never does."""
    return "rename" if _RENAME_ENV in context.chat_data else "create"


async def workflow_abandon_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Any message reaching a live create/rename that is **not** the operator typing its answer —
    one carrying no text at all (a photo, sticker, voice note, document, location), an in-place
    edit of an earlier message, or a forward: end the flow, drop what it holds and say so (R5's
    navigation rule). Registered last among the fallbacks, so it sees only what the flow's own
    typed-line routes, the hub labels and the command fallback all declined.

    There is nothing to do afterwards — none of these shapes names a screen the way a command or a
    button does — so the answer IS the screen, the same terminal the interleaving rule renders."""
    return await _cancel_interrupted(update, context, _live_flow(context))


# --- rename capture (BT-01/02/03/05) ----------------------------------------------------


@_opens_flow_window
@with_typing
async def rename_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Enter the rename capture (the ``ren:`` tap): GET the env to label the prompt, edit the
    detail message in place into the rename prompt (a Clear control + « Back), and stash the
    target env_id + this message_id — which is what the ``Clear`` tap edits the new env card into,
    and what the typed path consumes once the fresh-sent card below is tracked (D173). Only the
    bounded env_id is stashed — never the name (BT-05). A GET failure renders the refusal inline
    and ENDs (no prompt).

    Entering the rename abandons any in-progress create, the mirror of ``create_entry``: a Rename
    tap mid-create reenters this same merged conversation through this entry_point (allow_reentry
    checks the entry points before AWAITING_REPO's own handlers), so this is where the candidate
    stash is dropped. A no-op when no create is active."""
    query = update.callback_query
    await _ack(query)
    chat_id = query.message.chat.id
    message_id = query.message.message_id
    _, _, env_id = (query.data or "").partition(":")
    context.chat_data.pop(_CANDIDATES, None)
    try:
        env = await _controller(context).get_environment(env_id)
    except ControllerError as exc:
        await _refuse(context, chat_id, exc)
        return ConversationHandler.END
    context.chat_data[_RENAME_ENV] = env_id
    context.chat_data[_RENAME_MSG] = message_id
    await send_or_edit(
        context.bot, chat_id, render.rename_prompt(env_id, render.display_label(env)), message_id
    )
    return AWAITING_NAME


@_flow_step("rename")
@with_typing
async def rename_capture(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """The typed new name (free text in AWAITING_NAME). Sent verbatim — the controller trims,
    validates, and treats whitespace-only as a clear. This is one of the bot's two typed-input
    flows, so it takes the placeholder-then-fresh-send path (``typed=True``, D173). A lost stash
    (bot restart) ENDs with no controller call — and therefore no placeholder either."""
    env_id = context.chat_data.get(_RENAME_ENV)
    if env_id is None:
        return ConversationHandler.END
    return await _do_rename(update, context, env_id, update.message.text or "", typed=True)


@_flow_step("rename")
@with_typing
async def rename_clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """The Clear control (the ``renclr:`` tap): rename with an empty name (a clear → the title
    falls back to env_id). Resolves the env_id from the callback arg, with the stash as a
    fallback. A **tap**, not typed input, so it gets no placeholder (``typed=False``, D173) — it
    keeps editing the prompt message it was tapped on straight into the new env card."""
    query = update.callback_query
    await _ack(query)
    _, _, arg = (query.data or "").partition(":")
    env_id = arg or context.chat_data.get(_RENAME_ENV)
    if env_id is None:
        return ConversationHandler.END
    return await _do_rename(update, context, env_id, "", typed=False)


@with_typing
async def rename_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """The rename prompt's « Back (the ``e:`` tap caught inside the conversation): drop the rename
    stash and re-show the env detail, then END so a later typed text is never captured as a name.
    The « Back carries ``cb(CB_ENV, env_id)``, so it re-renders the detail like any other navigation
    back. (Every other way out of AWAITING_NAME routes elsewhere: a ``Create`` / ``Rename`` tap to
    an entry_point, ``Envs`` / ``Home`` to :func:`action_hub_abandon`, a command to
    :func:`workflow_abandon_command`, any other button to :func:`workflow_abandon_callback` — so
    this handler only ever sees an ``e:`` tap, the prompt's own « Back or an older env card.)

    The one step of the flow that takes no interleaving guard, for the reason given where that rule
    is implemented: this is already the cancellation, so guarding it would answer a refusal where
    every other button gets its screen."""
    context.chat_data.pop(_RENAME_ENV, None)
    context.chat_data.pop(_RENAME_MSG, None)
    query = update.callback_query
    await _ack(query)
    chat_id = query.message.chat.id
    message_id = query.message.message_id
    _, _, env_id = (query.data or "").partition(":")
    try:
        await _show_env(context, chat_id, message_id, env_id)
    except ControllerError as exc:
        await _refuse(context, chat_id, exc)
    return ConversationHandler.END


async def _do_rename(
    update: Update, context: ContextTypes.DEFAULT_TYPE, env_id: str, name: str, *, typed: bool
) -> int:
    """POST the rename and render the refreshed env card, shared by the typed capture and the
    ``Clear`` tap. ``typed`` selects between the two shapes (D173) — it is the whole difference:

    - **typed** (``rename_capture``): fresh-send the bar-carrying "Renaming…" placeholder BEFORE
      the call, then fresh-send the env card as a NEW message below it, so the bar returns on send
      and the card lands below the operator's typed message. The placeholder is left in place — a
      bar-carrying message cannot be edited (Telegram rejects ``editMessageText`` on it, #301).
      The prompt above is then **consumed** into a button-less line, retiring its dead ``Clear``
      and its tracking-recapturing ``« Back``.
    - **tapped** (``rename_clear``): no placeholder — a tap has a card on screen to edit in place,
      which is exactly what the prompt message becomes. Nothing is superseded, so nothing is
      consumed.

    A ``name-conflict`` refusal stays in AWAITING_NAME so the next typed text is a retry: the
    prompt is still live, so it is left alone entirely, and the next attempt sends its own
    placeholder. Any OTHER refusal ENDs, which kills the prompt's ``Clear`` — but creates no card,
    so the prompt remains the env's tracked view and keeps its ``« Back`` (:func:`_retire_prompt`,
    not :func:`_consume`). Retiring it in place rather than re-rendering the env detail into it
    needs no controller call, and the terminal refusals reaching here include
    ``controller-unreachable`` and 5xx — precisely the cases where a second GET would also fail
    and dump a spurious "Something went wrong" on top of the real reason."""
    chat_id = update.effective_chat.id
    prompt_id = context.chat_data.get(_RENAME_MSG)
    if typed:
        await send_or_edit(context.bot, chat_id, render.renaming_placeholder())
    try:
        env = await _controller(context).rename_environment(env_id, name)
    except ControllerError as exc:
        await _refuse(context, chat_id, exc)
        if exc.problem.type == "name-conflict":
            return AWAITING_NAME
        # No card was created, so the prompt stays the env's tracked view: retire its dead Clear
        # but keep its « Back (see _retire_prompt). The tracking is deliberately left alone.
        await _retire_prompt(context, chat_id, prompt_id, render.rename_not_applied(env_id))
        context.chat_data.pop(_RENAME_ENV, None)
        context.chat_data.pop(_RENAME_MSG, None)
        return ConversationHandler.END
    if typed:
        # Send → track → consume, in that order: the consume is a
        # Telegram round-trip, and while the prompt is still the tracked message a state
        # frame landing inside it would edit the prompt back into a live env card on top of the
        # consumed line — leaving two live cards, the stale one carrying the « Back that
        # re-captures the tracking. Tracking the fresh-sent card first makes the consume the
        # last write to the prompt. The new card returns to the list the prompt's card came from.
        state = _state(context)
        origin = (
            render.EnvList.active
            if prompt_id is None
            else state.card_origin(env_id, chat_id, prompt_id)
        )
        card_id = await send_or_edit(context.bot, chat_id, render.env_detail(env, origin=origin))
        state.track_message(env_id, chat_id, card_id, origin)
        await _consume(context, chat_id, prompt_id, render.renamed_line(render.display_label(env)))
    elif prompt_id is not None:
        # The tapped prompt becomes the env card in place.
        await _render_card(context, chat_id, prompt_id, env)
    else:
        # A lost stash (a bot restart mid-capture) leaves no prompt to edit: the card is sent
        # fresh and left untracked — tracking None would wrongly route the next state frame to
        # the fresh-broadcast path (M-1) — and the next frame broadcasts fresh, the existing
        # harmless behaviour for an untracked env.
        await send_or_edit(context.bot, chat_id, render.env_detail(env))
    context.chat_data.pop(_RENAME_ENV, None)
    context.chat_data.pop(_RENAME_MSG, None)
    return ConversationHandler.END


# --- env actions (callback buttons) -----------------------------------------------------


@with_typing
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Every per-env detail button and the remaining menu taps. (``m:create`` and ``ren:`` are the
    merged conversation's entry points and never reach here; a button tapped mid-flow arrives
    through :func:`workflow_abandon_callback`, which ends the flow before delegating here.) Each
    tap is acked first to dismiss the client-side spinner, then acted on; a controller refusal
    renders inline (R6)."""
    query = update.callback_query
    await _ack(query)
    chat_id = query.message.chat.id
    message_id = query.message.message_id
    verb, _, arg = (query.data or "").partition(":")
    try:
        await _dispatch_callback(context, chat_id, message_id, verb, arg)
    except ControllerError as exc:
        await _refuse(context, chat_id, exc)


async def _dispatch_callback(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, verb: str, arg: str
) -> None:
    controller = _controller(context)
    if verb == render.CB_MENU:
        await _menu(context, chat_id, message_id, arg)
    elif verb == render.CB_ENV:
        await _show_env(context, chat_id, message_id, arg)
    elif verb == render.CB_ENV_STOPPED:
        await _show_env(context, chat_id, message_id, arg, render.EnvList.stopped)
    elif verb == render.CB_STOP:  # confirm only — GET to label, no lifecycle call
        await _confirm(context, chat_id, message_id, arg, render.stop_confirm)
    elif verb == render.CB_STOP_OK:
        await _lifecycle(context, chat_id, message_id, arg, controller.stop_environment)
    elif verb == render.CB_KILL:  # confirm only — GET to label, no lifecycle call
        await _confirm(context, chat_id, message_id, arg, render.kill_confirm)
    elif verb == render.CB_KILL_OK:
        await _lifecycle(context, chat_id, message_id, arg, controller.kill_environment)
    elif verb == render.CB_START:
        await _lifecycle(context, chat_id, message_id, arg, controller.start_environment)
    elif verb == render.CB_DELETE:
        await _confirm(context, chat_id, message_id, arg, render.delete_confirm)
    elif verb == render.CB_DELETE_OK:
        await _delete(context, chat_id, message_id, arg)
    elif verb == render.CB_RESET:  # confirm only — GET to label, no lifecycle call
        await _confirm(context, chat_id, message_id, arg, render.reset_confirm)
    elif verb == render.CB_RESET_OK:
        await _lifecycle(context, chat_id, message_id, arg, controller.reset_environment)
    elif verb == render.CB_TUNNEL:
        await _tunnel(context, chat_id, message_id, arg)
    elif verb == render.CB_SESSIONS:
        await _sessions(context, chat_id, message_id, arg)
    elif verb == render.CB_SESSIONS_HEADLESS:
        await _sessions_headless(context, chat_id, message_id, arg)
    elif verb == render.CB_SESSION:  # render only — the session comes off the stash, no call
        token, _, idx_str = arg.partition(":")
        await _session_detail(context, chat_id, message_id, token, idx_str)
    elif verb == render.CB_SESSION_START:
        await _session_start(context, chat_id, message_id, arg)
    elif verb == render.CB_SESSION_CWD:
        token, _, idx_str = arg.partition(":")
        await _session_start_cwd(context, chat_id, message_id, token, idx_str)
    elif verb == render.CB_SESSION_STOP:  # confirm only — no controller call (the CB_DELETE shape)
        token, _, idx_str = arg.partition(":")
        await _session_confirm(
            context, chat_id, message_id, token, idx_str, render.session_stop_confirm
        )
    elif verb == render.CB_SESSION_STOP_OK:
        token, _, idx_str = arg.partition(":")
        await _session_op(context, chat_id, message_id, token, idx_str, controller.stop_session)
    elif verb == render.CB_RESTART:  # confirm only — GET to label, no lifecycle call
        await _confirm(context, chat_id, message_id, arg, render.restart_confirm)
    elif verb == render.CB_RESTART_OK:
        await _lifecycle(context, chat_id, message_id, arg, controller.restart_environment)
    elif verb == render.CB_CLEANUP:  # arg is the env_id (inline, single-arg verb)
        await _cleanup_repos(context, chat_id, message_id, arg)
    elif verb == render.CB_CLIENTS:  # bodyless — the whole named set, nothing to address
        await _show_clients(context, chat_id, message_id)
    elif verb == render.CB_CLIENT:  # render only — the client comes off the stash, no call
        token, _, idx_str = arg.partition(":")
        await _client_detail(context, chat_id, message_id, token, idx_str)
    elif verb == render.CB_CLIENT_REVOKE:  # confirm only — no controller call
        token, _, idx_str = arg.partition(":")
        await _client_revoke_confirm(context, chat_id, message_id, token, idx_str)
    elif verb == render.CB_CLIENT_REVOKE_OK:
        token, _, idx_str = arg.partition(":")
        await _client_revoke(context, chat_id, message_id, token, idx_str)
    elif verb == render.CB_TIMER:  # the timer comes off the stash; the call labels its envs
        token, _, idx_str = arg.partition(":")
        await _timer_detail(context, chat_id, message_id, token, idx_str)
    elif verb == render.CB_TIMER_RUN:
        token, _, idx_str = arg.partition(":")
        await _timer_run(context, chat_id, message_id, token, idx_str)
    elif verb == render.CB_TIMER_DELETE:  # confirm only — no controller call
        token, _, idx_str = arg.partition(":")
        await _timer_delete_confirm(context, chat_id, message_id, token, idx_str)
    elif verb == render.CB_TIMER_DELETE_OK:
        token, _, idx_str = arg.partition(":")
        await _timer_delete(context, chat_id, message_id, token, idx_str)
    elif verb == render.CB_ENROLL_OK:  # arg is the request id (inline, no stash — D146 form 1)
        await _enrollment_answer(
            context,
            chat_id,
            message_id,
            arg,
            answer=controller.approve_enrollment,
            resolved=render.enrollment_approved(),
        )
    elif verb == render.CB_ENROLL_NO:
        await _enrollment_answer(
            context,
            chat_id,
            message_id,
            arg,
            answer=controller.deny_enrollment,
            resolved=render.enrollment_denied(),
        )
    # render.CB_NOP / render.CB_REPO / unknown verbs: nothing to do (already acked).


async def _menu(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, arg: str
) -> None:
    if arg in (render.EnvList.active, render.EnvList.stopped):
        await _show_env_list(context, chat_id, message_id, render.EnvList(arg))
    elif arg == "tmr":
        await _show_timers(context, chat_id, message_id)
    elif arg == "cap":
        await _show_capacity(context, chat_id, message_id)
    elif arg == "home":
        await _show_home(context, chat_id, message_id)
    else:  # "help" (and any stray menu arg) → the intro
        await send_or_edit(context.bot, chat_id, render.intro(_manual_url(context)), message_id)


async def _show_home(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int | None = None
) -> None:
    """The Home hub — what the action bar's third slot and the four top-level screens' ``« Back``
    (``m:home``) both land on. Nothing re-renders the hub, so the message it lands on gives up every
    claim it held: a list left claimed would be re-rendered over the hub by the next frame."""
    if message_id is not None:
        _state(context).release_message(chat_id, message_id)
    await send_or_edit(context.bot, chat_id, render.home(), message_id)


# --- env list / detail / lifecycle ------------------------------------------------------


async def _show_env_list(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int | None = None,
    view: render.EnvList = render.EnvList.active,
) -> None:
    """Render the ``view`` env list and track the message it lands on as that list, so every later
    frame re-renders it in place. Resolve and write are held under the state's list lock — the
    same lock the stream's refresh takes — so a render that resolved an older fleet can never land
    on top of one that resolved a newer one."""
    state = _state(context)
    async with state.list_lock:
        fleet = await _controller(context).list_environments()
        rendered = render.env_list(fleet.items, fleet.unprojectable, view=view)
        sent = await send_or_edit(context.bot, chat_id, rendered, message_id)
        state.track_list_message(chat_id, sent, view)


async def _render_card(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    env: Environment,
    *,
    origin: render.EnvList | None = None,
    header_word: str | None = None,
) -> None:
    """Track ``message_id`` as ``env``'s card — ``origin`` as
    :meth:`~kubecoder_bot.state.BotState.track_message` takes it — then render the card there with
    the « Back that tracking holds."""
    state = _state(context)
    state.track_message(env.env_id, chat_id, message_id, origin)
    back_to = state.card_origin(env.env_id, chat_id, message_id)
    card = render.env_detail(env, header_word=header_word, origin=back_to)
    await send_or_edit(context.bot, chat_id, card, message_id)


async def _show_env(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    env_id: str,
    origin: render.EnvList | None = None,
) -> None:
    env = await _controller(context).get_environment(env_id)
    await _render_card(context, chat_id, message_id, env, origin=origin)


async def _confirm(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str, render_fn
) -> None:
    """Render a lifecycle confirm dialog (stop/kill/delete/reset/restart) in place. The confirm
    body holds the env's display label, so the handler GETs the env first to resolve it and passes
    the label into the (pure) render function (A2). A GET failure raises ``ControllerError``, which
    the outer ``on_callback`` renders inline via ``_refuse`` — no confirm is shown."""
    env = await _controller(context).get_environment(env_id)
    confirm = render_fn(env_id, render.display_label(env))
    await send_or_edit(context.bot, chat_id, confirm, message_id)


async def _lifecycle(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str, action
) -> None:
    env = await action(env_id)
    await _render_card(context, chat_id, message_id, env)


async def _delete(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    env = await _controller(context).delete_environment(env_id)
    if env is None:  # already gone — the controller treats 404-on-delete as success
        origin = _state(context).card_origin(env_id, chat_id, message_id)
        _state(context).untrack_env(env_id)
        # The env is gone, so there is no name to resolve — the label is the env_id (via the
        # single fallback). The display name only ever appears on the deleted line when the
        # departure is rendered from the stream (events.py), off the fleet the bot holds.
        deleted = render.deleted(env_id, render.display_label_or(None, env_id))
        rendered = render.RenderedMessage(
            deleted.text,
            [[render.button("« Back", render.cb(render.CB_MENU, origin.value))]],
        )
        await send_or_edit(context.bot, chat_id, rendered, message_id)
        return
    await _render_card(context, chat_id, message_id, env)


# --- code-tunnel ------------------------------------------------------------------------


async def _tunnel(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    """Tap "Start tunnel" → start the tunnel, then GET the env and re-render the detail in
    place (mirroring the lifecycle op → GET → render flow, since ``start_tunnel`` returns a
    ``TunnelStatus``, not an ``Environment``). On ``login_required`` the detail still shows
    "Start tunnel" (the tunnel isn't active yet), so additionally post the live device-login
    info as a fresh, button-less one-off message (BT-04)."""
    controller = _controller(context)
    status = await controller.start_tunnel(env_id)
    env = await controller.get_environment(env_id)
    await _render_card(context, chat_id, message_id, env)
    if status.state == TunnelState.login_required:
        await send_or_edit(context.bot, chat_id, render.tunnel_login_message(status))


# --- sessions ---------------------------------------------------------------------------


async def _sessions(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    """Open the Sessions list — one row per session, each opening that session's detail. A
    transient edit-in-place sub-view off the (already tracked) env-detail message, claimed as the
    env's ``listing`` screen so a ``state`` frame leaves it alone and a pushed session set
    re-renders it under the operator (:mod:`kubecoder_bot.events`).

    The rows come from the set the stream pushed, not from a call: an op that just started or
    stopped a session lands the operator on this list, and the session it moved appears when its
    frame does. They are its **interactive** rows alone — the headless ones sit behind the
    ``Headless (n)`` control on :func:`_sessions_headless` (#724)."""
    sessions = _session_sets(context).sessions(env_id)
    _state(context).track_session_screen(env_id, chat_id, message_id, SessionScreen.listing)
    rendered = render_sessions(context.chat_data, message_id, env_id, sessions)
    await send_or_edit(context.bot, chat_id, rendered, message_id)


async def _sessions_headless(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    """Open the Headless screen — the sessions the Sessions list leaves out (#724), one tappable
    row each. The same shape as :func:`_sessions` one screen across: an edit-in-place sub-view on
    the env's tracked message, claimed as its own session screen so a ``state`` frame leaves it
    alone and a pushed set re-renders it here, with rows indexing the list THIS render stashed.

    Reached by an env-id-inline verb like the list itself, so it needs no stash of its own to
    recover the env — it is an entry point, not a row tap."""
    sessions = _session_sets(context).sessions(env_id)
    _state(context).track_session_screen(env_id, chat_id, message_id, SessionScreen.headless)
    rendered = render_headless(context.chat_data, message_id, env_id, sessions)
    await send_or_edit(context.bot, chat_id, rendered, message_id)


async def _session_screen(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str, ref: str
) -> None:
    """Re-render the screen a row ``ref`` came from — the Headless screen for a headless ref, the
    Sessions list otherwise. The degrade every session verb takes when its env is known but its
    row is gone, which must land the operator back where they were rather than one screen over."""
    from_headless, _ = render.parse_session_row_ref(ref)
    if from_headless:
        await _sessions_headless(context, chat_id, message_id, env_id)
    else:
        await _sessions(context, chat_id, message_id, env_id)


async def _session_expired(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int
) -> None:
    """A session verb whose stash token missed: retire the screen to the non-env-specific recovery
    terminal and release its session-screen claim, so the env's next state frame renders its card
    there again."""
    _state(context).untrack_session_screen(chat_id, message_id)
    await send_or_edit(context.bot, chat_id, render.view_expired(), message_id)


async def _session_start(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    """Tap Start-new → ask which folder to launch in (D104/#34). Fetch the env's launch-cwd
    candidates: with **≥1** candidate, stash them keyed by the env's token and render the
    launch-folder picker in place; with **none**, start directly cwd-less and land back on the
    Sessions list (today's behaviour — no empty-picker dead-end), where the new session appears
    when its pushed set does. Reached via the env-id-inline ``CB_SESSION_START`` verb, so
    ``env_id`` is in hand before any stash exists."""
    cwds = await _controller(context).list_session_cwds(env_id)
    if not cwds:
        await _controller(context).start_session(env_id)
        await _sessions(context, chat_id, message_id, env_id)
        return
    stash_put(
        context.chat_data,
        CWD_CANDIDATES,
        screen_token(message_id, render.envtok(env_id)),
        (env_id, cwds),
    )
    _state(context).track_session_screen(env_id, chat_id, message_id, SessionScreen.frozen)
    await send_or_edit(context.bot, chat_id, render.launch_cwd_picker(env_id, cwds), message_id)


async def _session_start_cwd(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    token: str,
    idx_str: str,
) -> None:
    """Tap a launch folder → start a new session **with that cwd**, then land back on the Sessions
    list. Resolves ``(env_id, cwds)`` from the token-keyed stash: a token **miss** (stale /
    evicted / post-restart) can't recover the env id, so it degrades to the non-env-specific
    recovery terminal and starts nothing (D146); a token **hit** whose index is out of range
    (candidates shrank) re-opens the picker for **that** env via ``_session_start`` (which
    self-corrects to a direct cwd-less start if discovery now returns nothing)."""
    stashed = stash_get(context.chat_data, CWD_CANDIDATES, screen_token(message_id, token))
    if stashed is None:  # token miss → non-env-specific recovery, never an action
        await _session_expired(context, chat_id, message_id)
        return
    env_id, cwds = stashed
    try:
        i = int(idx_str)
    except ValueError:
        await _session_start(context, chat_id, message_id, env_id)
        return
    # Explicit bounds check, not a bare try/except IndexError: a negative index would otherwise
    # wrap around (``cwds[-1]`` is the LAST candidate) instead of degrading.
    if not 0 <= i < len(cwds):  # env known, candidate gone → re-open that env's picker
        await _session_start(context, chat_id, message_id, env_id)
        return
    chosen = cwds[i]
    await _controller(context).start_session(env_id, cwd=chosen)
    # The picker has done its job — drop this token's cwd stash (mirrors /create popping its
    # candidate stash at conversation END). Only on the success path: the misses above re-render
    # (recovery / re-fetch), so nothing stale lingers.
    stash = context.chat_data.get(CWD_CANDIDATES)
    if isinstance(stash, dict):
        stash.pop(screen_token(message_id, token), None)
    await _sessions(context, chat_id, message_id, env_id)


def _session_ref(
    context: ContextTypes.DEFAULT_TYPE, message_id: int, token: str, ref: str
) -> tuple[str, SessionView | None] | None:
    """Resolve a session tap's ``(env_id, session)`` off the token-keyed session stash — the single
    resolver behind every ``<envtok>:<ref>`` session verb (detail, confirm, op). ``None`` on a
    token **miss** (→ non-env-specific recovery); ``(env_id, None)`` on a **hit** whose index is out
    of range (the list shrank → re-render that env's screen). The session comes from the stash —
    the exact row the operator saw — so its name reaches the controller intact and its fields
    render without a second GET.

    The ref names the screen it was minted on, which is what picks the stash: the two screens share
    one message slot and hold separate lists, so resolving a headless ref against the Sessions
    list's stash would answer with an interactive session at the same index."""
    from_headless, idx_str = render.parse_session_row_ref(ref)
    key = HEADLESS_STASH if from_headless else SESSION_STASH
    stashed = stash_get(context.chat_data, key, screen_token(message_id, token))
    if stashed is None:
        return None
    env_id, sessions = stashed
    try:
        i = int(idx_str)
    except ValueError:
        return (env_id, None)
    # Explicit bounds check (not a bare try/except IndexError): Python allows negative indices to
    # wrap around (``sessions[-1]`` is the LAST session, not an error), which would let a
    # never-legitimately-emitted negative index silently resolve to the wrong row instead of
    # degrading.
    return (env_id, sessions[i]) if 0 <= i < len(sessions) else (env_id, None)


async def _session_detail(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    token: str,
    ref: str,
) -> None:
    """Tap a session row → render that session's detail in place. Render-only: the session
    is the stashed row itself (surface ①'s per-session GET returns a ``StatusSnapshot``, which
    carries no ``state`` — the field this screen leads with — and a session started or ended since
    the render would shift the rows under the index). Degrades like every other session verb — a
    token miss recovers, a hit whose session is gone re-renders the screen the row came from. The
    ref is handed to the render unchanged, so the detail's own « Back leads back to that screen."""
    resolved = _session_ref(context, message_id, token, ref)
    if resolved is None:
        await _session_expired(context, chat_id, message_id)
        return
    env_id, session = resolved
    if session is None:
        await _session_screen(context, chat_id, message_id, env_id, ref)
        return
    detail = render.session_detail(env_id, ref, session, now=datetime.now(UTC))
    _state(context).track_session_screen(env_id, chat_id, message_id, SessionScreen.frozen)
    await send_or_edit(context.bot, chat_id, detail, message_id)


async def _session_confirm(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    token: str,
    ref: str,
    render_fn,
) -> None:
    """Render a session stop confirm in place (no controller call). Resolves the session off
    the token-keyed stash: a token miss recovers (``view_expired``); a hit whose session is gone
    re-renders the screen the row came from; otherwise the confirm names the exact session and
    re-uses the same ``<envtok>:<ref>`` addressing so the affirmative resolves the item the
    operator saw (D146) and its « Back returns to that row's detail."""
    resolved = _session_ref(context, message_id, token, ref)
    if resolved is None:
        await _session_expired(context, chat_id, message_id)
        return
    env_id, session = resolved
    if session is None:  # env known but the session is gone (list shrank) → re-render its screen
        await _session_screen(context, chat_id, message_id, env_id, ref)
        return
    confirm = render_fn(env_id, ref, session.name)
    _state(context).track_session_screen(env_id, chat_id, message_id, SessionScreen.frozen)
    await send_or_edit(context.bot, chat_id, confirm, message_id)


async def _session_op(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    token: str,
    ref: str,
    action,
) -> None:
    """The confirmed Stop (the ``sessok`` tap): resolve the exact session off the stash, call
    ``action`` with its name intact, then land the operator back on the screen the row came from —
    the Headless screen for a headless row, the Sessions list otherwise. The stopped session leaves
    that screen when the env's next pushed set arrives, not because this re-listed. A token miss
    recovers; a hit whose session is already gone re-renders the screen and calls nothing."""
    resolved = _session_ref(context, message_id, token, ref)
    if resolved is None:
        await _session_expired(context, chat_id, message_id)
        return
    env_id, session = resolved
    if session is None:
        await _session_screen(context, chat_id, message_id, env_id, ref)
        return
    await action(env_id, session.name)
    await _session_screen(context, chat_id, message_id, env_id, ref)


# --- the issues notification's one control (D165) ---------------------------------------


async def _cleanup_repos(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    """The Clean up tap on the issues notification: remove **all** of the env's dead-weight repo
    copies, then re-render the notification in place from the returned env — which drops the Clean
    up control, since the returned snapshot no longer has a cleanup pending.

    The action is env-level and bodyless, so there is nothing to resolve and nothing to stash: the
    env id rides the ``callback_data`` inline, which is what makes a stale tap from an old broadcast
    safe. It acts on the env the operator saw, and the endpoint is idempotent — an env with nothing
    left to remove is a ``200`` with the env unchanged, which re-renders as the button-less terminal
    rather than an error. A ``409`` (a copy whose on-disk location the controller will not delete)
    propagates to the outer ``_refuse`` and renders inline.

    The notification is a fresh, UNTRACKED broadcast, so this edits it in place and deliberately
    does not ``track_message`` — tracking it would orphan the env's real detail card."""
    updated = await _controller(context).cleanup_repo(env_id)
    await send_or_edit(context.bot, chat_id, render.issues_notification(updated), message_id)


# --- capacity ---------------------------------------------------------------------------


async def _show_capacity(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int | None = None
) -> None:
    # A CapacityEnvironment carries no name, so additionally list the environments and build an
    # env_id→display-label map for the capacity rows; a capacity env absent from the map falls back
    # to its env_id inside capacity_view (A1).
    controller = _controller(context)
    cap = await controller.capacity()
    fleet = await controller.list_environments()
    labels = {e.env_id: render.display_label(e) for e in fleet.items}
    await send_or_edit(context.bot, chat_id, render.capacity_view(cap, labels), message_id)


# --- timers (per-project scheduled prompts, 228) ----------------------------------------
#
# Every Timers screen renders what the bot holds off the fleet stream's timer channel — the bot
# never lists timers — and claims its message, so a pushed change re-renders it in place
# (:mod:`kubecoder_bot.events`). A row addresses its timer by index into the list that message
# rendered (D146 form 3); every control past the row carries that address on. A tap that no longer
# resolves — its list re-rendered or lost with a restart, or its timer gone — lands on the list as
# it now stands and acts on nothing.


async def _show_timers(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int) -> None:
    """Open the Timers list — every project's timers, as the bot holds them — in place, claimed as
    the list so each pushed timer change re-renders it; the render stashes the rows it lists."""
    _state(context).track_timer_screen(chat_id, message_id, TimerClaim(TimerScreen.listing))
    now = datetime.now(UTC)
    rendered = render_timer_list(context.chat_data, message_id, _timers(context).timers(), now=now)
    await send_or_edit(context.bot, chat_id, rendered, message_id)


def _timer_ref(
    context: ContextTypes.DEFAULT_TYPE, message_id: int, token: str, idx_str: str
) -> Timer | None:
    """The timer a row address names, as the bot holds it now — ``None`` when the address misses
    (:func:`~kubecoder_bot.timers.timer_row`) or the timer has departed."""
    timer_id = timer_row(context.chat_data, message_id, token, idx_str)
    return None if timer_id is None else _timers(context).timer(timer_id)


async def _timer_detail(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, token: str, idx_str: str
) -> None:
    """Tap a Timers row → that timer's detail in place, claimed as its detail so the timer's own
    frames re-render it. The one controller call is the fleet, for the display labels of the
    environments the timer's records name (``_show_capacity``'s lookup); the timer is resolved
    after it, so a frame landing during the call is not rendered over."""
    fleet = await _controller(context).list_environments()
    labels = {env.env_id: render.display_label(env) for env in fleet.items}
    timer = _timer_ref(context, message_id, token, idx_str)
    if timer is None:
        await _show_timers(context, chat_id, message_id)
        return
    claim = TimerClaim(TimerScreen.detail, timer.timer_id, token, idx_str)
    _state(context).track_timer_screen(chat_id, message_id, claim)
    detail = render.timer_detail(
        timer, token=token, index=idx_str, labels=labels, now=datetime.now(UTC)
    )
    await send_or_edit(context.bot, chat_id, detail, message_id)


async def _timer_delete_confirm(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, token: str, idx_str: str
) -> None:
    """Render the delete confirm in place (no controller call), naming the exact timer and carrying
    its row address on. It stays claimed for that timer, so the timer departing retires it."""
    timer = _timer_ref(context, message_id, token, idx_str)
    if timer is None:
        await _show_timers(context, chat_id, message_id)
        return
    claim = TimerClaim(TimerScreen.confirm, timer.timer_id, token, idx_str)
    _state(context).track_timer_screen(chat_id, message_id, claim)
    confirm = render.timer_delete_confirm(timer, token=token, index=idx_str)
    await send_or_edit(context.bot, chat_id, confirm, message_id)


async def _timer_delete(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, token: str, idx_str: str
) -> None:
    """The confirmed Delete: delete the exact timer, then land on the list. It re-lists nothing —
    the deleted timer leaves the list when its ``timer-gone`` frame arrives. A refusal propagates to
    the dispatcher's ``_refuse`` and the confirm stays put."""
    timer = _timer_ref(context, message_id, token, idx_str)
    if timer is not None:
        await _controller(context).delete_timer(timer.timer_id)
    await _show_timers(context, chat_id, message_id)


async def _timer_run(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, token: str, idx_str: str
) -> None:
    """Run now: start an extra run of the exact timer and leave the detail where it is — the run's
    frames re-render it. A run already in flight is the controller's ``409``, which the
    dispatcher's ``_refuse`` renders as the refusal."""
    timer = _timer_ref(context, message_id, token, idx_str)
    if timer is None:
        await _show_timers(context, chat_id, message_id)
        return
    await _controller(context).run_timer(timer.timer_id)


# --- clients (the named holders of a surface-① credential, 187) --------------------------


def _stash_clients(context: ContextTypes.DEFAULT_TYPE, clients: list[ClientItem]) -> str:
    """Stash the clients list under a FRESH generation token, REPLACING any earlier one, and return
    the token the render addresses its rows with. Wholesale replacement (the /create picker's
    retention, not the env stashes' LRU) is what makes a superseded screen's tap miss: only the
    current generation is ever present, so a revoke confirm left on screen after a newer list
    rendered recovers instead of resolving its index against the newer list (D146)."""
    token = secrets.token_hex(_GENTOKEN_BYTES)
    context.chat_data[_CLIENT_STASH] = {token: list(clients)}
    return token


async def _show_clients(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int | None = None
) -> None:
    """Open / refresh the clients list and stash the exact list rendered. This is where a client's
    ``<gentoken>:<index>`` is MINTED — the detail, the confirm and the revoke all inherit it rather
    than re-listing, so a tap always resolves the client the operator saw, never a row a mint or a
    revoke elsewhere shifted under the index between render and tap."""
    clients = await _controller(context).list_clients()
    token = _stash_clients(context, clients)
    await send_or_edit(context.bot, chat_id, render.clients_view(clients, token=token), message_id)


def _client_ref(context: ContextTypes.DEFAULT_TYPE, token: str, idx_str: str) -> ClientItem | None:
    """Resolve a client tap off the generation-keyed stash — the single resolver behind every
    ``<gentoken>:<index>`` client verb (detail, confirm, revoke). ``None`` on a token **miss**
    (superseded generation / bot restart) and on an out-of-range index alike: unlike the env
    stashes there is no env to degrade *within*, so both recover to the same terminal and act on
    nothing. The bounds check is explicit (``0 <= i < len``), never a bare ``IndexError``: Python
    wraps a negative index to the last element, so a never-legitimately-emitted ``-1`` would
    otherwise revoke the last client in the list instead of degrading."""
    stash = context.chat_data.get(_CLIENT_STASH)
    clients = stash.get(token) if isinstance(stash, dict) else None
    if clients is None:
        return None
    try:
        i = int(idx_str)
    except ValueError:
        return None
    return clients[i] if 0 <= i < len(clients) else None


async def _client_detail(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, token: str, idx_str: str
) -> None:
    """Tap a clients-list row → render that client's detail in place. Render-only: the client is
    the stashed row itself, name and source both, and surface ① has no per-client GET."""
    client = _client_ref(context, token, idx_str)
    if client is None:
        await send_or_edit(context.bot, chat_id, render.view_expired(), message_id)
        return
    await send_or_edit(
        context.bot, chat_id, render.client_detail(token, idx_str, client), message_id
    )


async def _client_revoke_confirm(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, token: str, idx_str: str
) -> None:
    """Render the revoke confirm in place (no controller call), naming the exact client off the
    stash and carrying the same addressing forward so the affirmative resolves the row the operator
    saw. Only a minted client's detail offers the control that reaches here."""
    client = _client_ref(context, token, idx_str)
    if client is None:
        await send_or_edit(context.bot, chat_id, render.view_expired(), message_id)
        return
    confirm = render.client_revoke_confirm(token, idx_str, client.name)
    await send_or_edit(context.bot, chat_id, confirm, message_id)


async def _client_revoke(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, token: str, idx_str: str
) -> None:
    """The confirmed Revoke: resolve the exact client off the stash, revoke its credential by name,
    then re-render the list from a fresh fetch — the revoked client is gone from it, so the list is
    the screen the operator lands on. A refusal (404 gone, 409 chart-provisioned) propagates to the
    dispatcher's ``_refuse`` and renders inline, leaving the screen put."""
    client = _client_ref(context, token, idx_str)
    if client is None:
        await send_or_edit(context.bot, chat_id, render.view_expired(), message_id)
        return
    await _controller(context).revoke_client(client.name)
    await _show_clients(context, chat_id, message_id)


# --- client enrollment: answering the prompt (187) ---------------------------------------


async def _enrollment_answer(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    request_id: str,
    *,
    answer,
    resolved: render.RenderedMessage,
) -> None:
    """Answer one enrollment prompt — Approve or Deny — and edit that prompt into a **button-less**
    terminal, so the message the operator tapped states what happened and cannot be tapped again.

    The request id rides the ``callback_data`` inline (D146 form 1), so nothing is resolved from
    ``chat_data`` here: the prompt is an unsolicited broadcast that outlives a bot restart, which
    drops the in-memory stash while the request is still inside its TTL and still answerable. A
    request the controller no longer holds pending — the second chat's copy of the same broadcast,
    or one that expired — is a terminal outcome rather than a refusal, so ``answer`` reports it as
    ``False`` and the prompt says so. Anything else (the controller down) propagates to the
    dispatcher's ``_refuse``, which leaves this prompt's controls in place to retry from."""
    answered = await answer(request_id)
    terminal = resolved if answered else render.enrollment_closed()
    await send_or_edit(context.bot, chat_id, terminal, message_id)


# --- last-resort error handler (R1) -----------------------------------------------------


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Last-resort net (R1): PTB routes any exception a handler let escape to here — anything the
    typed ``ControllerError`` catches missed (a transport slip on a non-guarded path, a bug). Post
    a generic "something went wrong" message to the effective chat so a failed action never leaves
    the operator with a dismissed spinner and only a pod-log traceback. Best-effort: a failure
    posting the notice (e.g. the send itself failing) is swallowed so PTB's error machinery never
    loops back into this handler."""
    logger.error("unhandled error while processing an update", exc_info=context.error)
    chat = update.effective_chat if isinstance(update, Update) else None
    if chat is None:
        return
    try:
        await context.bot.send_message(
            chat.id,
            render.something_went_wrong(),
            parse_mode=ParseMode.HTML,
            link_preview_options=_NO_PREVIEW,
        )
    except Exception:  # noqa: BLE001 — the last-resort notice is best-effort; never re-raise
        logger.warning("failed to post the last-resort error notice", exc_info=True)


# --- registration -----------------------------------------------------------------------


def register_handlers(application) -> None:
    """Wire the handler topology onto ``application`` (see the module docstring)."""
    application.add_handler(TypeHandler(Update, auth_gate), group=-1)

    with warnings.catch_warnings():
        # Mixed callback/message handlers in the conversation → per_message=False is correct
        # here (PTB warns only that callbacks aren't tracked per message, which we don't need).
        warnings.simplefilter("ignore")
        # ONE ConversationHandler folds both the create flow (AWAITING_REPO) and the rename capture
        # (AWAITING_NAME) into a single per-(chat, user) conversation (R6). Because both states live
        # in one handler, a mid-rename Create tap is just a reentry of THIS conversation's Create
        # entry_point: with allow_reentry, PTB checks the entry_points before the current state's
        # handlers, so ^Create$ claims the tap, ENDs the rename, and enters AWAITING_REPO — no
        # cross-conversation state poke and no registration-order constraint (create_entry drops
        # the rename stash, rename_entry the create's). Envs/Home mid-workflow hit the hub abandon
        # fallback; every command, every button and every message shape neither the live state nor
        # an entry_point claimed hits the class fallbacks below (R5's navigation rule).
        conversation = ConversationHandler(
            entry_points=[
                CommandHandler("create", create_entry),
                CallbackQueryHandler(create_entry, pattern="^m:create$"),
                # The action-bar Create tap enters /create from idle and, under allow_reentry,
                # re-enters it mid-create AND ends-and-enters it mid-rename (BT-02/BT-05).
                MessageHandler(filters.Regex(f"^{ACTION_CREATE}$"), create_entry),
                # The Rename tap opens the free-text capture (→ AWAITING_NAME).
                CallbackQueryHandler(rename_entry, pattern="^ren:"),
            ],
            states={
                AWAITING_REPO: [
                    # The action-bar labels arrive as ordinary text; exclude them from the fuzzy
                    # search so a tap is never swallowed as a query (Create re-enters via the
                    # entry_point, Envs/Home hit the abandon fallback).
                    MessageHandler(
                        _OPERATOR_TYPED
                        & filters.TEXT
                        & ~filters.COMMAND
                        & ~filters.Regex(_ACTION_LABELS_RE),
                        search_repos,
                    ),
                    CallbackQueryHandler(confirm_create, pattern="^rok:"),
                    CallbackQueryHandler(confirm_back, pattern="^rbk:"),
                    CallbackQueryHandler(pick_repo, pattern="^r:"),
                ],
                AWAITING_NAME: [
                    # The typed new name. Exclude the action-bar labels (identical guard to
                    # AWAITING_REPO) so a Create/Envs/Home tap is never captured as a name — a
                    # Create tap falls through to the entry_point (reentry), Envs/Home to the
                    # abandon fallback.
                    MessageHandler(
                        _OPERATOR_TYPED
                        & filters.TEXT
                        & ~filters.COMMAND
                        & ~filters.Regex(_ACTION_LABELS_RE),
                        rename_capture,
                    ),
                    CallbackQueryHandler(rename_clear, pattern="^renclr:"),
                    # The prompt's « Back carries cb(CB_ENV, env_id); the conversation catches it so
                    # it ENDs cleanly (drops the stash) instead of leaking past into on_callback.
                    CallbackQueryHandler(rename_cancel, pattern="^e:"),
                ],
            },
            fallbacks=[
                # Envs/Home mid-workflow abandon the create/rename and run the hub action. Only
                # the hub labels here — a Create tap is an entry_point (reentry), never a fallback.
                MessageHandler(_OPERATOR_TYPED & filters.Regex(_HUB_LABELS_RE), action_hub_abandon),
                # R5's navigation rule as a class: leaving a live flow by any other door ends it
                # and still does what the door says. These three match everything of their kind, so
                # they are LAST — PTB takes the first matching fallback, and the hub labels above
                # keep their own behaviour. /start,/help land on the intro through _COMMANDS.
                MessageHandler(filters.COMMAND, workflow_abandon_command),
                CallbackQueryHandler(workflow_abandon_callback),
                # The message class: every shape the routes above declined — a non-text message,
                # an edit, a forward. filters.ALL only ever sees a message-ish update, so this
                # claims no callback query.
                MessageHandler(filters.ALL, workflow_abandon_message),
            ],
            allow_reentry=True,
            per_message=False,
            name="rename_create",
        )
    application.add_handler(conversation)
    # The idle route for each top-level command, off the same table workflow_abandon_command runs
    # mid-flow. /create is not here: it is a conversation entry_point.
    for name, command in _COMMANDS.items():
        application.add_handler(CommandHandler(name, command))
    # The idle action-bar hub taps (Envs/Home) — registered before the idle-text catch-all so
    # the labels route to their hub action rather than re-dumping the intro. Create from idle is
    # handled by the conversation entry_point above.
    application.add_handler(MessageHandler(filters.Regex(_HUB_LABELS_RE), action_hub))
    application.add_handler(CallbackQueryHandler(on_callback))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, idle_text))
    # Any unmatched command (incl. a bare "/") re-shows the intro (R1) — the specific
    # command + conversation handlers above run first, so only unknowns reach here.
    application.add_handler(MessageHandler(filters.COMMAND, show_intro))
    # Last-resort net (R1): anything a handler let escape (a transport slip on a non-guarded path,
    # a bug) posts an operator-visible "something went wrong" instead of dying silently.
    application.add_error_handler(on_error)
