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
  ``AWAITING_NAME`` rename free-text capture; ``/start`` or ``/help`` exits either back to the
  intro. A mid-rename ``Create`` tap is a reentry of the same conversation's Create entry_point
  (no cross-conversation handoff).
- **Commands** — ``/start`` ``/help`` (intro), ``/ls``, ``/capacity``.
- **Env actions** — one :class:`~telegram.ext.CallbackQueryHandler` for the per-env detail
  buttons and the remaining menu taps.
- **Idle text** — any non-command text outside the conversation re-dumps the intro (R1).

Synchronous controller refusals (admission/namespace/validation) render inline (R6).

Every entry point that can reach the controller — typed or tapped — carries
:func:`~kubecoder_bot.typing_indicator.with_typing`, which raises Telegram's typing action once the
action has been running long enough to be worth signalling and holds it up for the rest of it
(slice 085 §3 / D174 — a fast action raises none at all, deliberately). The handler entry point is
the seam because it is the one place that has both the ``Bot`` and the ``chat_id`` in hand;
``show_intro`` / ``idle_text`` / ``workflow_cancel`` / ``auth_gate`` / ``on_error`` make no
controller call and are deliberately left out.
"""

from __future__ import annotations

import logging
import warnings
from datetime import UTC, datetime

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

from kubecoder_contracts import ProblemType, SyncMode, TunnelState

from . import render
from .config import Settings
from .controller_client import ControllerClient, ControllerError
from .messaging import _NO_PREVIEW, send_or_edit
from .state import BotState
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
ACTION_CAPACITY = "Capacity"
_ACTION_LABELS_RE = f"^({ACTION_CREATE}|{ACTION_ENVS}|{ACTION_CAPACITY})$"
_HUB_LABELS_RE = f"^({ACTION_ENVS}|{ACTION_CAPACITY})$"

# bot_data keys for the shared services.
_CONTROLLER = "controller"
_STATE = "state"
_SETTINGS = "settings"

_CANDIDATES = "candidates"  # chat_data key: the repo list the index-addressed buttons hit
# chat_data key: the title the candidate list was rendered under. The confirm's ``« Back``
# re-renders that same picker from the persisted candidates (no controller call), and the title is
# the ONLY thing distinguishing the two pickers it can back out to — recents vs fuzzy matches — so
# it is stashed at render rather than re-derived at tap time. Written and dropped in lockstep with
# _CANDIDATES, so a live candidate list always has one.
_PICKER_TITLE = "picker_title"
_RECENTS_TITLE = "<b>Recent repos</b>"
# chat_data keys for the rename capture: the target env_id (NEVER the name — a name can be 64 chars,
# so only the bounded env_id is stashed, BT-05) and the message_id of the prompt itself — the
# tapped path edits the env card into it, the typed path consumes it into a button-less line (D173).
_RENAME_ENV = "rename_env"
_RENAME_MSG = "rename_msg"

# --- token-keyed per-chat stashes (D146) ------------------------------------------------
#
# The two-argument ``cb2`` buttons (session stop/clear, launch-cwd pick, dead-weight cleanup) carry
# ``<envtok>:<index>`` — the env id is OUT of the ≤64-byte callback_data. Each rendered
# list/notification stashes its ``(env_id, items)`` under its own ``render.envtok(env_id)`` key
# here, captured at render so the ``index`` resolves against the list the operator SAW (not a fresh
# GET, which could reorder sessions or shift dead-weight copies between render and confirm, acting
# on the wrong item). Resolution looks the callback's token up: a hit yields that env's
# ``(env_id, items)``; a miss (stale / evicted / post-restart) degrades gracefully and NEVER
# mis-resolves to another env — the token-keyed dict is exactly what closes the wrong-env hole a
# single slot would open (env B's list would overwrite the slot and a stale env-A tap would then
# stop/clear env B). Each stash is a dict keyed by the token and bounded LRU: an evicted token
# misses and degrades, it never mis-resolves.
_SESSION_STASH = "session_stash"  # chat_data: {envtok: (env_id, list[SessionView])}
_CWD_CANDIDATES = "cwd_candidates"  # chat_data: {envtok: (env_id, list[str])} — picker candidates
# The dead-weight stash also carries the env's display label — its 'already cleaned' terminal names
# the env, and resolving off the stash (not a fresh GET) means the label can't be re-derived at tap
# time, so it rides along captured at render.
_DEADWEIGHT_STASH = "deadweight_stash"  # chat_data: {envtok: (env_id, label, list[DeadWeightCopy])}

# Bound on each token-keyed stash. A single operator interacts with a handful of envs, so this is
# never reached in practice; it only backstops unbounded growth. Eviction is safe (an evicted token
# misses and degrades, never mis-resolves).
_STASH_MAX = 16


def _stash_put(chat_data: dict, key: str, token: str, value: tuple) -> None:
    """Store ``value`` under ``token`` in the ``key`` stash on ``chat_data``, bounding it LRU. Used
    from handlers (``context.chat_data``) and from the surface-② dead-weight broadcast
    (``application.chat_data[chat_id]``, :mod:`kubecoder_bot.events`) — both are plain per-chat
    dicts."""
    stash = chat_data.get(key)
    if not isinstance(stash, dict):
        stash = chat_data[key] = {}
    stash.pop(token, None)  # re-insert last so the oldest token is evicted first
    stash[token] = value
    while len(stash) > _STASH_MAX:
        del stash[next(iter(stash))]


def _stash_get(chat_data: dict, key: str, token: str) -> tuple | None:
    """The ``(env_id, items)`` stashed under ``token`` in the ``key`` stash, or ``None`` on a miss
    (no stash yet / evicted / a foreign or stale token) — the caller degrades to recovery, never
    to another env."""
    stash = chat_data.get(key)
    return stash.get(token) if isinstance(stash, dict) else None


def _controller(context: ContextTypes.DEFAULT_TYPE) -> ControllerClient:
    return context.bot_data[_CONTROLLER]


def _state(context: ContextTypes.DEFAULT_TYPE) -> BotState:
    return context.bot_data[_STATE]


def _settings(context: ContextTypes.DEFAULT_TYPE) -> Settings:
    return context.bot_data[_SETTINGS]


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


async def _refuse_into(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    exc: ControllerError,
    message_id: int | None,
) -> None:
    """Render a refusal **into** an already-sent placeholder (D173), falling back to ``_refuse``'s
    fresh send when there is none. A typed-input flow has put a "Renaming…" / "Searching…" message
    on screen claiming work is in flight *before* the call; on a refusal that message must not be
    left saying so, and a fresh refusal beneath it would orphan it. Editing the refusal into it
    resolves both with no extra message.

    Deliberately a sibling of :func:`_refuse` rather than a change to it: ``_refuse``'s eight other
    call sites have no placeholder and must keep the view the operator acted from put, so they keep
    fresh-sending. ``render.refusal`` returns a ``str``, so it is wrapped to reach the single
    send/edit path."""
    if message_id is None:
        await _refuse(context, chat_id, exc)
        return
    await send_or_edit(
        context.bot, chat_id, render.RenderedMessage(render.refusal(exc.problem)), message_id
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
    message — latest-wins per chat — so one tap would send every later lifecycle edit to the wrong
    message). A missing ``message_id`` (a lost stash after a restart mid-capture) degrades to doing
    nothing: there is no message to retire.

    **Call this only after the tracking has moved off ``message_id``.** This edit is a full
    Telegram round-trip, and a lifecycle event landing inside it renders to whatever
    ``messages_for`` returns — so while this message is still the tracked one, the event would edit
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


# --- intro / menu -----------------------------------------------------------------------


async def show_intro(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """``/start`` / ``/help`` outside a workflow, and the idle-text fallback (R1)."""
    await send_or_edit(context.bot, update.effective_chat.id, render.intro())


async def idle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Any non-command text received while idle re-dumps the intro (R1). When the create
    conversation is active it consumes the text first (fuzzy search), so this never fires
    mid-workflow."""
    await send_or_edit(context.bot, update.effective_chat.id, render.intro())


# --- /create conversation (R3) ----------------------------------------------------------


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
    context.chat_data.pop(_RENAME_ENV, None)
    context.chat_data.pop(_RENAME_MSG, None)
    try:
        recents = await _controller(context).recent_repos()
    except ControllerError as exc:
        await _refuse(context, chat_id, exc)
        return ConversationHandler.END
    context.chat_data[_CANDIDATES] = list(recents)
    context.chat_data[_PICKER_TITLE] = _RECENTS_TITLE
    await send_or_edit(
        context.bot, chat_id, render.repo_picker(recents, title=_RECENTS_TITLE), message_id
    )
    return AWAITING_REPO


@with_typing
async def search_repos(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Typed text during /create → controller fuzzy match (R3.2), rendered by the
    placeholder-then-edit pattern (D173): fresh-send the bar-carrying "Searching…" placeholder
    **before** the call, then edit that same message into the ranked candidates. The fresh send
    re-summons the action bar (an edit cannot carry a reply keyboard) and puts the result below
    the operator's typed message; the edit attaches the picker's inline keyboard. A refusal is
    consumed into the placeholder and stays in AWAITING_REPO so the next typed text retries."""
    chat_id = update.effective_chat.id
    text = (update.message.text or "").strip()
    placeholder_id = await send_or_edit(
        context.bot, chat_id, render.searching_placeholder(text)
    )
    try:
        matches = await _controller(context).search_repos(text)
    except ControllerError as exc:
        await _refuse_into(context, chat_id, exc, placeholder_id)
        return AWAITING_REPO
    context.chat_data[_CANDIDATES] = list(matches)
    title = f"<b>Matches</b> for “{render.esc(text)}”"
    context.chat_data[_PICKER_TITLE] = title
    picker = render.repo_picker(matches, title=title)
    await send_or_edit(context.bot, chat_id, picker, placeholder_id)
    return AWAITING_REPO


def _candidate(context: ContextTypes.DEFAULT_TYPE, arg: str):
    """Resolve the candidate the index-addressed button points at, or ``None`` if the list
    was lost (e.g. bot restart) — callers restart the workflow rather than crash."""
    candidates = context.chat_data.get(_CANDIDATES) or []
    try:
        return candidates[int(arg)]
    except (ValueError, IndexError):
        return None


@with_typing
async def pick_repo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Tap a repo — from the **recents** list or from a **fuzzy search**, alike: confirm the exact
    ``owner/Name`` first, creating nothing yet (R4). Every route into a create is a single tap on a
    heavyweight action, so every create is confirmed; the recents half of D076 (a recents pick is an
    explicit selection, so it creates on one tap) is overruled — see ``docs/ux/confirmations.md``.
    The confirm replaces the picker in place, so nothing is stranded."""
    query = update.callback_query
    await _ack(query)
    chat_id = query.message.chat.id
    message_id = query.message.message_id
    _, _, arg = (query.data or "").partition(":")
    repo = _candidate(context, arg)
    if repo is None:  # candidate list lost (e.g. bot restart) → restart the workflow
        return await create_entry(update, context, already_answered=True)
    confirm = render.repo_create_confirm(repo.repo, int(arg))
    await send_or_edit(context.bot, chat_id, confirm, message_id)
    return AWAITING_REPO


@with_typing
async def confirm_create(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Confirm-create of the picked repo (the ``rok:`` tap), whichever picker it came from: POST
    /environments for the confirmed repo, then track → "Creating…" → end (R4). Runs inside /create
    so the persisted candidate list still resolves the index — which is why ``pick_repo`` stays in
    AWAITING_REPO when it raises the confirm."""
    query = update.callback_query
    await _ack(query)
    chat_id = query.message.chat.id
    message_id = query.message.message_id
    _, _, arg = (query.data or "").partition(":")
    repo = _candidate(context, arg)
    if repo is None:  # candidate list lost (e.g. bot restart) → restart the workflow
        return await create_entry(update, context, already_answered=True)
    return await _do_create(context, chat_id, message_id, repo.repo)


@with_typing
async def confirm_back(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Back out of the confirm (the ``rbk`` tap): re-render the picker the operator came from —
    recents or fuzzy matches — from the persisted candidate list under its stashed title, with no
    new controller call. Creates nothing (R4)."""
    query = update.callback_query
    await _ack(query)
    chat_id = query.message.chat.id
    message_id = query.message.message_id
    candidates = context.chat_data.get(_CANDIDATES)
    # A missing/empty candidate list here means the candidate state was lost (e.g. bot
    # restart) — the confirm is only reachable from a non-empty picker → restart the
    # workflow.
    if not candidates:
        return await create_entry(update, context, already_answered=True)
    picker = render.repo_picker(candidates, title=context.chat_data[_PICKER_TITLE])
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
    _state(context).track_message(env.env_id, chat_id, message_id)
    await send_or_edit(
        context.bot,
        chat_id,
        render.env_detail(
            env,
            header_word="Creating…",
            headlamp_logs_url=_settings(context).headlamp_logs_url,
        ),
        message_id,
    )
    context.chat_data.pop(_CANDIDATES, None)
    context.chat_data.pop(_PICKER_TITLE, None)
    return ConversationHandler.END


async def workflow_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """``/start`` / ``/help`` from either state, and the repo picker's ``« Back`` (``m:help``), exit
    the merged rename/create conversation and re-show the intro (R1/R3.4). Drops BOTH workflow
    stashes — the create candidate list and any in-progress rename — so no stale state survives the
    exit; a callback (the ``m:help`` « Back) edits the intro in place, a typed command sends it
    fresh."""
    chat_id = update.effective_chat.id
    message_id = None
    if update.callback_query is not None:
        await _ack(update.callback_query)
        message_id = update.callback_query.message.message_id
    context.chat_data.pop(_CANDIDATES, None)
    context.chat_data.pop(_PICKER_TITLE, None)
    context.chat_data.pop(_RENAME_ENV, None)
    context.chat_data.pop(_RENAME_MSG, None)
    await send_or_edit(context.bot, chat_id, render.intro(), message_id)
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


# --- action-bar (reply-keyboard) routing (BT-02) ----------------------------------------


@with_typing
async def action_hub(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Route a top-level (idle) ``Envs`` / ``Capacity`` action-bar tap to its hub action — the
    same view as ``/ls`` / ``/capacity``. ``Create`` is not routed here: it is a conversation
    entry_point (``create_entry``) so a tap enters the ``/create`` flow."""
    chat_id = update.effective_chat.id
    try:
        if (update.message.text or "").strip() == ACTION_CAPACITY:
            await _show_capacity(context, chat_id)
        else:
            await _show_env_list(context, chat_id)
    except ControllerError as exc:  # controller down / refusal → operator-visible feedback (R1)
        await _refuse(context, chat_id, exc)


async def action_hub_abandon(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """An ``Envs`` / ``Capacity`` action-bar tap mid-workflow (BT-02): abandon the half-finished
    create OR rename (drop both workflow stashes) and run the hub action, then end the merged
    conversation — no "are you sure". Only the hub labels reach here; a ``Create`` tap mid-workflow
    re-enters ``create_entry`` instead via the entry_point + ``allow_reentry``."""
    context.chat_data.pop(_CANDIDATES, None)
    context.chat_data.pop(_PICKER_TITLE, None)
    context.chat_data.pop(_RENAME_ENV, None)
    context.chat_data.pop(_RENAME_MSG, None)
    await action_hub(update, context)
    return ConversationHandler.END


# --- rename capture (BT-01/02/03/05) ----------------------------------------------------


@with_typing
async def rename_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Enter the rename capture (the ``ren:`` tap): GET the env to label the prompt, edit the
    detail message in place into the rename prompt (a Clear control + « Back), and stash the
    target env_id + this message_id — which is what the ``Clear`` tap edits the new env card into,
    and what the typed path consumes once its own placeholder carries the card (D173). Only the
    bounded env_id is stashed — never the name (BT-05). A GET failure renders the refusal inline
    and ENDs (no prompt)."""
    query = update.callback_query
    await _ack(query)
    chat_id = query.message.chat.id
    message_id = query.message.message_id
    _, _, env_id = (query.data or "").partition(":")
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


@with_typing
async def rename_capture(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """The typed new name (free text in AWAITING_NAME). Sent verbatim — the controller trims,
    validates, and treats whitespace-only as a clear. This is one of the bot's two typed-input
    flows, so it takes the placeholder-then-edit path (``typed=True``, D173). A lost stash (bot
    restart) ENDs with no controller call — and therefore no placeholder either."""
    env_id = context.chat_data.get(_RENAME_ENV)
    if env_id is None:
        return ConversationHandler.END
    return await _do_rename(update, context, env_id, update.message.text or "", typed=True)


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
    back. (The ``/start`` / ``/help`` exit routes to :func:`workflow_cancel`, the merged
    conversation's shared cancel; a mid-rename ``Create`` / ``Envs`` / ``Capacity`` tap routes to
    the Create entry_point / :func:`action_hub_abandon` — so this handler only ever sees the
    callback « Back.)"""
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
      the call and edit *it* into the env card, so the bar returns on send and the card lands
      below the operator's typed message. The prompt left above is then **consumed** into a
      button-less line, retiring its dead ``Clear`` and its tracking-recapturing ``« Back``.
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
    placeholder_id = (
        await send_or_edit(context.bot, chat_id, render.renaming_placeholder()) if typed else None
    )
    try:
        env = await _controller(context).rename_environment(env_id, name)
    except ControllerError as exc:
        await _refuse_into(context, chat_id, exc, placeholder_id)
        if exc.problem.type == "name-conflict":
            return AWAITING_NAME
        # No card was created, so the prompt stays the env's tracked view: retire its dead Clear
        # but keep its « Back (see _retire_prompt). The tracking is deliberately left alone.
        await _retire_prompt(context, chat_id, prompt_id, render.rename_not_applied(env_id))
        context.chat_data.pop(_RENAME_ENV, None)
        context.chat_data.pop(_RENAME_MSG, None)
        return ConversationHandler.END
    # The message the env card lands on: the placeholder on the typed path, the tapped prompt on
    # the Clear path. Track only a real message id — a lost stash (a bot restart mid-capture)
    # leaves the tapped path's target None, in which case send_or_edit degrades to a fresh send;
    # tracking None would wrongly route the next lifecycle event to the fresh-broadcast path (M-1).
    # The fresh send is then left untracked; the next event broadcasts fresh, the existing harmless
    # behaviour for an untracked env.
    #
    # Tracking moves BEFORE the consume, not after: the consume is a Telegram round-trip, and while
    # the prompt is still the tracked message a lifecycle event landing inside it would edit the
    # prompt back into a live env card on top of the consumed line — leaving two live cards, the
    # stale one carrying the « Back that re-captures the tracking. Ordering it this way makes the
    # consume the last write to the prompt.
    target_id = placeholder_id if typed else prompt_id
    if target_id is not None:
        _state(context).track_message(env_id, chat_id, target_id)
    if typed:
        await _consume(context, chat_id, prompt_id, render.renamed_line(render.display_label(env)))
    await send_or_edit(
        context.bot,
        chat_id,
        render.env_detail(env, headlamp_logs_url=_settings(context).headlamp_logs_url),
        target_id,
    )
    context.chat_data.pop(_RENAME_ENV, None)
    context.chat_data.pop(_RENAME_MSG, None)
    return ConversationHandler.END


# --- env actions (callback buttons) -----------------------------------------------------


@with_typing
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Every per-env detail button and the remaining menu taps. (``m:create`` / ``r:`` are
    owned by the conversation and never reach here.) Each tap is acked first to dismiss the
    client-side spinner, then acted on; a controller refusal renders inline (R6)."""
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
    elif verb == render.CB_SESSION_CLEAR:  # confirm only — no controller call
        token, _, idx_str = arg.partition(":")
        await _session_confirm(
            context, chat_id, message_id, token, idx_str, render.session_clear_confirm
        )
    elif verb == render.CB_SESSION_CLEAR_OK:
        token, _, idx_str = arg.partition(":")
        await _session_op(context, chat_id, message_id, token, idx_str, controller.clear_session)
    elif verb == render.CB_SYNC:
        await _sync(context, chat_id, message_id, arg)
    elif verb == render.CB_SYNC_RESTART:
        await _sync_restart(context, chat_id, message_id, arg)
    elif verb == render.CB_SYNC_ONLY:
        await _sync_only(context, chat_id, message_id, arg)
    elif verb == render.CB_DEADWEIGHT:  # confirm only — resolve the stashed copy, no cleanup call
        token, _, idx_str = arg.partition(":")
        await _deadweight_confirm(context, chat_id, message_id, token, idx_str)
    elif verb == render.CB_DEADWEIGHT_OK:
        token, _, idx_str = arg.partition(":")
        await _deadweight_cleanup(context, chat_id, message_id, token, idx_str)
    elif verb == render.CB_DEADWEIGHT_BACK:  # arg is the env_id (inline, single-arg verb)
        await _deadweight_back(context, chat_id, message_id, arg)
    # render.CB_NOP / render.CB_REPO / unknown verbs: nothing to do (already acked).


async def _menu(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, arg: str
) -> None:
    if arg == "ls":
        await _show_env_list(context, chat_id, message_id)
    elif arg == "cap":
        await _show_capacity(context, chat_id, message_id)
    else:  # "help" (and any stray menu arg) → the intro
        await send_or_edit(context.bot, chat_id, render.intro(), message_id)


# --- env list / detail / lifecycle ------------------------------------------------------


async def _show_env_list(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int | None = None
) -> None:
    envs = await _controller(context).list_environments()
    await send_or_edit(context.bot, chat_id, render.env_list(envs), message_id)


async def _show_env(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    env = await _controller(context).get_environment(env_id)
    _state(context).track_message(env_id, chat_id, message_id)
    await send_or_edit(
        context.bot,
        chat_id,
        render.env_detail(env, headlamp_logs_url=_settings(context).headlamp_logs_url),
        message_id,
    )


async def _confirm(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str, render_fn
) -> None:
    """Render a lifecycle confirm dialog (stop/kill/delete/reset) in place. The confirm body holds
    the env's display label, so the handler GETs the env first to resolve it and passes the label
    into the (pure) render function (A2). A GET failure raises ``ControllerError``, which the outer
    ``on_callback`` renders inline via ``_refuse`` — no confirm is shown."""
    env = await _controller(context).get_environment(env_id)
    confirm = render_fn(env_id, render.display_label(env))
    await send_or_edit(context.bot, chat_id, confirm, message_id)


async def _lifecycle(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str, action
) -> None:
    env = await action(env_id)
    _state(context).track_message(env_id, chat_id, message_id)
    await send_or_edit(
        context.bot,
        chat_id,
        render.env_detail(env, headlamp_logs_url=_settings(context).headlamp_logs_url),
        message_id,
    )


async def _delete(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    env = await _controller(context).delete_environment(env_id)
    if env is None:  # already gone — the controller treats 404-on-delete as success
        _state(context).untrack_env(env_id)
        # The env is gone, so there is no name to resolve — the label is the env_id (via the
        # single fallback). The display name only ever appears on the deleted line via a
        # surface-② event payload (events.py), which carries the name.
        deleted = render.deleted(env_id, render.display_label_or(None, env_id))
        rendered = render.RenderedMessage(
            deleted.text,
            [[render.button("« Back", render.cb(render.CB_MENU, "ls"))]],
        )
        await send_or_edit(context.bot, chat_id, rendered, message_id)
        return
    _state(context).track_message(env_id, chat_id, message_id)
    await send_or_edit(
        context.bot,
        chat_id,
        render.env_detail(env, headlamp_logs_url=_settings(context).headlamp_logs_url),
        message_id,
    )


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
    _state(context).track_message(env_id, chat_id, message_id)
    await send_or_edit(
        context.bot,
        chat_id,
        render.env_detail(env, headlamp_logs_url=_settings(context).headlamp_logs_url),
        message_id,
    )
    if status.state == TunnelState.login_required:
        await send_or_edit(context.bot, chat_id, render.tunnel_login_message(status))


# --- sessions ---------------------------------------------------------------------------


async def _sessions(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    """Open / refresh the Sessions list, and the re-render after every op. Stashes
    ``(env_id, sessions)`` keyed by the env's token when it renders (D146), so the list's Stop/Clear
    buttons — which carry only ``<envtok>:<index>`` — resolve the session the operator SAW on tap,
    never a fresh GET (which could reorder). A transient edit-in-place sub-view off the (already
    tracked) env-detail message."""
    sessions = await _controller(context).list_sessions(env_id)
    _stash_put(context.chat_data, _SESSION_STASH, render.envtok(env_id), (env_id, sessions))
    view = render.sessions_view(env_id, sessions, now=datetime.now(UTC))
    await send_or_edit(context.bot, chat_id, view, message_id)


async def _session_start(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    """Tap Start-new → ask which folder to launch in (D104/#34). Fetch the env's launch-cwd
    candidates: with **≥1** candidate, stash them keyed by the env's token and render the
    launch-folder picker in place; with **none**, start directly cwd-less and re-render the list
    (today's behaviour — no empty-picker dead-end). A new session can't render from the op result
    alone, so the cwd-less path re-fetches + re-renders the list. Reached via the env-id-inline
    ``CB_SESSION_START`` verb, so ``env_id`` is in hand before any stash exists."""
    cwds = await _controller(context).list_session_cwds(env_id)
    if not cwds:
        await _controller(context).start_session(env_id)
        await _sessions(context, chat_id, message_id, env_id)
        return
    _stash_put(context.chat_data, _CWD_CANDIDATES, render.envtok(env_id), (env_id, cwds))
    await send_or_edit(
        context.bot, chat_id, render.launch_cwd_picker(env_id, cwds), message_id
    )


async def _session_start_cwd(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    token: str,
    idx_str: str,
) -> None:
    """Tap a launch folder → start a new session **with that cwd**, then re-render the list so it
    appears. Resolves ``(env_id, cwds)`` from the token-keyed stash: a token **miss** (stale /
    evicted / post-restart) can't recover the env id, so it degrades to the non-env-specific
    recovery terminal and starts nothing (D146); a token **hit** whose index is out of range
    (candidates shrank) re-opens the picker for **that** env via ``_session_start`` (which
    self-corrects to a direct cwd-less start if discovery now returns nothing)."""
    stashed = _stash_get(context.chat_data, _CWD_CANDIDATES, token)
    if stashed is None:  # token miss → non-env-specific recovery, never an action
        await send_or_edit(context.bot, chat_id, render.view_expired(), message_id)
        return
    env_id, cwds = stashed
    try:
        i = int(idx_str)
    except ValueError:
        await _session_start(context, chat_id, message_id, env_id)
        return
    # Explicit bounds check, not a bare try/except IndexError: a negative index would otherwise
    # wrap around (``cwds[-1]`` is the LAST candidate) instead of degrading — mirrors
    # ``_deadweight_ref``'s equivalent guard.
    if not 0 <= i < len(cwds):  # env known, candidate gone → re-open that env's picker
        await _session_start(context, chat_id, message_id, env_id)
        return
    chosen = cwds[i]
    await _controller(context).start_session(env_id, cwd=chosen)
    # The picker has done its job — drop this token's cwd stash (mirrors /create popping its
    # candidate stash at conversation END). Only on the success path: the misses above re-render
    # (recovery / re-fetch), so nothing stale lingers.
    stash = context.chat_data.get(_CWD_CANDIDATES)
    if isinstance(stash, dict):
        stash.pop(token, None)
    await _sessions(context, chat_id, message_id, env_id)


def _session_ref(
    context: ContextTypes.DEFAULT_TYPE, token: str, idx_str: str
) -> tuple[str, str | None] | None:
    """Resolve a session tap's ``(env_id, name)`` off the token-keyed session stash. ``None`` on a
    token **miss** (→ non-env-specific recovery); ``(env_id, None)`` on a **hit** whose index is out
    of range (the list shrank → re-render that env's list). The ``name`` comes from the stash — the
    exact identity the operator saw at that row — and is handed to the controller intact."""
    stashed = _stash_get(context.chat_data, _SESSION_STASH, token)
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
    # degrading — mirrors ``_deadweight_ref``'s equivalent guard.
    return (env_id, sessions[i].name) if 0 <= i < len(sessions) else (env_id, None)


async def _session_confirm(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    token: str,
    idx_str: str,
    render_fn,
) -> None:
    """Render a session stop/clear confirm in place (no controller call). Resolves the session off
    the token-keyed stash: a token miss recovers (``view_expired``); a hit whose session is gone
    re-renders that env's list; otherwise the confirm names the exact session and re-uses the same
    ``<envtok>:<index>`` addressing so the affirmative resolves the item the operator saw (D146)."""
    ref = _session_ref(context, token, idx_str)
    if ref is None:
        await send_or_edit(context.bot, chat_id, render.view_expired(), message_id)
        return
    env_id, name = ref
    if name is None:  # env known but the session is gone (list shrank) → re-render its list
        await _sessions(context, chat_id, message_id, env_id)
        return
    await send_or_edit(context.bot, chat_id, render_fn(env_id, idx_str, name), message_id)


async def _session_op(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    token: str,
    idx_str: str,
    action,
) -> None:
    """The confirmed Stop/Clear (``sessok`` / ``sescok`` tap): resolve the exact ``(env_id, name)``
    off the stash and call ``action`` (``stop_session`` / ``clear_session``) with the intact name,
    then re-render the list. A token miss recovers; a hit whose session is gone re-renders the list
    and calls nothing."""
    ref = _session_ref(context, token, idx_str)
    if ref is None:
        await send_or_edit(context.bot, chat_id, render.view_expired(), message_id)
        return
    env_id, name = ref
    if name is None:
        await _sessions(context, chat_id, message_id, env_id)
        return
    await action(env_id, name)
    await _sessions(context, chat_id, message_id, env_id)


# --- sync -------------------------------------------------------------------------------


async def _sync(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    """Tap Sync → fire a safe-sync. On a clean 200, render the result sub-view in place. On a
    ``409 restart-required`` (branch on the problem TYPE slug, never the 409 status), render
    the three-option needs-restart dialog in place. Every other refusal (the not-running 409
    conflict, 404, 422, 5xx) is re-raised so ``on_callback``'s outer ``_refuse`` renders it
    inline (R6, D-Q3). The local catch is required so ``restart-required`` does NOT reach the
    generic ``_refuse``.

    The env is GETted **before** ``sync_environment`` (GET-before-sync, M2): the needs-restart
    dialog — reached only via the ``restart-required`` exception *from* the sync — must already
    carry the display label, so both the clean-200 result view and the dialog are labelled from
    the same GET. A GET failure raises before any sync fires, so it refuses with no side effect."""
    controller = _controller(context)
    label = render.display_label(await controller.get_environment(env_id))
    try:
        result = await controller.sync_environment(env_id, SyncMode.safe_sync)
    except ControllerError as exc:
        if exc.problem.type != ProblemType.restart_required:
            raise
        deltas = (exc.problem.model_extra or {}).get("restartNeeded", [])
        await send_or_edit(
            context.bot, chat_id, render.sync_restart_dialog(env_id, label, deltas), message_id
        )
        return
    await send_or_edit(
        context.bot, chat_id, render.sync_result_view(env_id, label, result), message_id
    )


async def _sync_restart(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    """Sync + restart → full-sync (which restarts the pod), then GET the env, following the op →
    GET → render flow; the existing lifecycle events (stopping/starting → running) land the detail.

    The two messages are ordered so the live card is the bottom-most one (D173). The refreshed env
    card is **re-sent below** the tapped dialog and becomes the tracked message, so every later
    lifecycle edit — and its own ``« Back`` — acts on the bottom-most message; the dialog is then
    **consumed into** the per-repo outcomes report, so a no-clobber skip is visible (BT-05) and its
    three now-answered buttons are gone. The report is button-less by construction, so it can never
    re-track. Exactly one env card exists: the dialog becomes the report, not a second card. This
    is a **button** flow, so there is no placeholder.

    **The send → track → consume order is load-bearing, not stylistic.** This flow restarts the pod
    at the full-sync, so ``stopping`` / ``starting`` / ``ready`` events are *guaranteed* to be in
    flight, and the ``/callbacks`` sink dispatches them with ``background.add_task`` onto this same
    loop — they interleave with every ``await`` here. ``EventRenderer._render_event`` edits whatever
    ``messages_for`` returns, so while the dialog is still tracked an event edits *it*. Consuming
    first would leave a window (the card's whole ``sendMessage`` round-trip) in which such an event
    lands on the dialog **after** the report: it would overwrite the report with a full env card,
    yielding two live cards — the upper one untracked but still carrying a ``« Back`` that
    re-captures the tracking, i.e. the exact bug this task closes — and losing BT-05's outcomes
    entirely. Sending and tracking the card first makes the consume the guaranteed last write to
    the dialog, which is what makes the race genuinely self-correcting: an event absorbed while the
    card send is in flight is simply overwritten by the report, and the transient is a status the
    operator was about to see anyway.

    A ``ControllerError`` here propagates to the outer ``_refuse`` (a genuine refusal)."""
    controller = _controller(context)
    result = await controller.sync_environment(env_id, SyncMode.full_sync)
    env = await controller.get_environment(env_id)
    card_id = await send_or_edit(
        context.bot,
        chat_id,
        render.env_detail(env, headlamp_logs_url=_settings(context).headlamp_logs_url),
    )
    _state(context).track_message(env_id, chat_id, card_id)
    # Only now is the dialog safe to retire — see the docstring. The outcomes report's label comes
    # from the single existing post-full-sync GET above; no new GET is added here (M2), so the
    # exact sync_environment→get_environment call sequence holds.
    await send_or_edit(
        context.bot,
        chat_id,
        render.sync_outcomes_report(env_id, render.display_label(env), result),
        message_id,
    )


async def _sync_only(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    """Sync only (no restart) → partial-sync. Render the result sub-view in place; the result
    carries ``restart_needed``, so the view shows the 'left unapplied' line. The env is GETted
    first to resolve the result view's display label (M2); a GET failure refuses with no sync
    fired. A ``ControllerError`` from the sync propagates to the outer ``_refuse``."""
    controller = _controller(context)
    label = render.display_label(await controller.get_environment(env_id))
    result = await controller.sync_environment(env_id, SyncMode.partial_sync)
    await send_or_edit(
        context.bot, chat_id, render.sync_result_view(env_id, label, result), message_id
    )


# --- dead-weight repo copies (slice 058) ------------------------------------------------


def _deadweight_ref(
    context: ContextTypes.DEFAULT_TYPE, token: str, idx_str: str
) -> tuple[str, str, object | None] | None:
    """Resolve a dead-weight tap's ``(env_id, label, copy)`` off the token-keyed stash (captured at
    render). ``None`` on a token **miss** (→ non-env-specific recovery);
    ``(env_id, label, None)`` on a **hit** whose index is out of range (already cleaned / shifted →
    the terminal 'already cleaned' state, which names the env by ``label``). The copy identity
    ``{kind, location}`` comes from the stash — the exact copy the operator saw — and is handed to
    the controller intact."""
    stashed = _stash_get(context.chat_data, _DEADWEIGHT_STASH, token)
    if stashed is None:
        return None
    env_id, label, copies = stashed
    try:
        i = int(idx_str)
    except ValueError:
        return (env_id, label, None)
    return (env_id, label, copies[i]) if 0 <= i < len(copies) else (env_id, label, None)


async def _deadweight_confirm(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, token: str, idx_str: str
) -> None:
    """Tap a Delete control on the dead-weight notification → render the confirm dialog in place.
    The copy is resolved off the token-keyed stash (D146): a token **miss** degrades to the
    non-env-specific recovery terminal; an out-of-range / already-cleaned index renders the terminal
    'already cleaned' state instead of the confirm."""
    ref = _deadweight_ref(context, token, idx_str)
    if ref is None:  # token miss → non-env-specific recovery, never an action
        await send_or_edit(context.bot, chat_id, render.view_expired(), message_id)
        return
    env_id, label, copy = ref
    if copy is None:
        await send_or_edit(context.bot, chat_id, render.deadweight_gone(label), message_id)
        return
    await send_or_edit(
        context.bot, chat_id, render.deadweight_confirm(env_id, idx_str, copy), message_id
    )


async def _deadweight_cleanup(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, token: str, idx_str: str
) -> None:
    """The confirmed Yes, delete (the ``dwok:`` tap): resolve ``{kind, location}`` off the
    token-keyed stash — the copy the operator saw, never a fresh GET (which could shift the index) —
    call the cleanup action, then re-render the notification in place from the returned env **and
    RE-STASH** so the stash keeps tracking the display (dropping the just-deleted control, or the
    terminal 'cleaned' line when none remain). A token miss recovers; an out-of-range / already-
    cleaned index renders the terminal 'already cleaned' state and calls nothing; a controller
    refusal (409 not-dead-weight / stale) propagates to the outer ``_refuse``, rendered inline."""
    ref = _deadweight_ref(context, token, idx_str)
    if ref is None:  # token miss → non-env-specific recovery, never an action
        await send_or_edit(context.bot, chat_id, render.view_expired(), message_id)
        return
    env_id, label, copy = ref
    if copy is None:
        await send_or_edit(context.bot, chat_id, render.deadweight_gone(label), message_id)
        return
    updated = await _controller(context).cleanup_repo(env_id, copy.kind, copy.location)
    _stash_put(
        context.chat_data,
        _DEADWEIGHT_STASH,
        render.envtok(env_id),
        (env_id, render.display_label(updated), updated.dead_weight_copies),
    )
    await send_or_edit(
        context.bot, chat_id, render.deadweight_notification(updated), message_id
    )


async def _deadweight_back(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    """The confirm dialog's « Back (the ``dwbk:`` tap, env id inline): re-render the notification in
    place from a fresh GET **and RE-STASH** ``(env_id, label, copies)`` under the env's token —
    otherwise a concurrent cleanup could diverge the display from the stash and resolve a later
    Delete to the wrong same-env copy (D146). Back to the per-copy Delete controls (or the terminal
    'cleaned' line if a concurrent cleanup emptied the report)."""
    env = await _controller(context).get_environment(env_id)
    _stash_put(
        context.chat_data,
        _DEADWEIGHT_STASH,
        render.envtok(env_id),
        (env_id, render.display_label(env), env.dead_weight_copies),
    )
    await send_or_edit(context.bot, chat_id, render.deadweight_notification(env), message_id)


# --- capacity ---------------------------------------------------------------------------


async def _show_capacity(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int | None = None
) -> None:
    # A CapacityEnvironment carries no name, so additionally list the environments and build an
    # env_id→display-label map for the capacity rows; a capacity env absent from the map falls back
    # to its env_id inside capacity_view (A1).
    controller = _controller(context)
    cap = await controller.capacity()
    envs = await controller.list_environments()
    labels = {e.env_id: render.display_label(e) for e in envs}
    await send_or_edit(context.bot, chat_id, render.capacity_view(cap, labels), message_id)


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
        # the rename stash). Envs/Capacity mid-workflow hit the shared abandon fallback;
        # /start,/help hit the shared cancel fallback.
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
                    # entry_point, Envs/Capacity hit the abandon fallback).
                    MessageHandler(
                        filters.TEXT & ~filters.COMMAND & ~filters.Regex(_ACTION_LABELS_RE),
                        search_repos,
                    ),
                    CallbackQueryHandler(confirm_create, pattern="^rok:"),
                    CallbackQueryHandler(confirm_back, pattern="^rbk$"),
                    CallbackQueryHandler(pick_repo, pattern="^r:"),
                ],
                AWAITING_NAME: [
                    # The typed new name. Exclude the action-bar labels (identical guard to
                    # AWAITING_REPO) so a Create/Envs/Capacity tap is never captured as a name — a
                    # Create tap falls through to the entry_point (reentry), Envs/Capacity to the
                    # abandon fallback.
                    MessageHandler(
                        filters.TEXT & ~filters.COMMAND & ~filters.Regex(_ACTION_LABELS_RE),
                        rename_capture,
                    ),
                    CallbackQueryHandler(rename_clear, pattern="^renclr:"),
                    # The prompt's « Back carries cb(CB_ENV, env_id); the conversation catches it so
                    # it ENDs cleanly (drops the stash) instead of leaking past into on_callback.
                    CallbackQueryHandler(rename_cancel, pattern="^e:"),
                ],
            },
            fallbacks=[
                # /start,/help exit either state to the intro, dropping both workflow stashes.
                CommandHandler(["start", "help"], workflow_cancel),
                CallbackQueryHandler(workflow_cancel, pattern="^m:help$"),
                # Envs/Capacity mid-workflow abandon the create/rename and run the hub action. Only
                # the hub labels here — a Create tap is an entry_point (reentry), never a fallback.
                MessageHandler(filters.Regex(_HUB_LABELS_RE), action_hub_abandon),
            ],
            allow_reentry=True,
            per_message=False,
            name="rename_create",
        )
    application.add_handler(conversation)
    application.add_handler(CommandHandler(["start", "help"], show_intro))
    application.add_handler(CommandHandler("ls", cmd_ls))
    application.add_handler(CommandHandler("capacity", cmd_capacity))
    # The idle action-bar hub taps (Envs/Capacity) — registered before the idle-text catch-all so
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
