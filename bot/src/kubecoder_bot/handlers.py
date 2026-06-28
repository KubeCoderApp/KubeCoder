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
- **/create** — a :class:`~telegram.ext.ConversationHandler` modelling the multi-step
  create flow (R3): recents → type-to-search → tap-to-create; ``/start`` or ``/help``
  exits back to the intro.
- **Commands** — ``/start`` ``/help`` (intro), ``/ls``, ``/capacity``.
- **Env actions** — one :class:`~telegram.ext.CallbackQueryHandler` for the per-env detail
  buttons and the remaining menu taps.
- **Idle text** — any non-command text outside the conversation re-dumps the intro (R1).

Synchronous controller refusals (admission/namespace/validation) render inline (R6).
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

from kubecoder_contracts import ProblemType, ScoredRepoItem, SyncMode, TunnelState

from . import render
from .config import Settings
from .controller_client import ControllerClient, ControllerError
from .messaging import _NO_PREVIEW, send_or_edit
from .state import BotState

logger = logging.getLogger(__name__)

# The one conversation state: in /create, awaiting a repo (typed name or a tap).
AWAITING_REPO = 1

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
_QUERY = "query"  # chat_data key: the last fuzzy-search query (reproduces the matches title)
# chat_data key: the launch-folder picker's (env_id, cwds) — keyed to its env_id so a stale tap
# from another env's picker can't resolve against the wrong candidate list.
_CWD_CANDIDATES = "cwd_candidates"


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


async def create_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Enter /create (via the command or the ``m:create`` tap): show the last 10 repos as
    buttons and invite a typed name. Stores the candidate list in ``chat_data`` so the
    index-addressed buttons resolve on tap."""
    chat_id = update.effective_chat.id
    message_id = None
    if update.callback_query is not None:
        await update.callback_query.answer()
        message_id = update.callback_query.message.message_id
    try:
        recents = await _controller(context).recent_repos()
    except ControllerError as exc:
        await _refuse(context, chat_id, exc)
        return ConversationHandler.END
    context.chat_data[_CANDIDATES] = list(recents)
    context.chat_data.pop(_QUERY, None)
    await send_or_edit(
        context.bot, chat_id, render.repo_picker(recents, title="<b>Recent repos</b>"), message_id
    )
    return AWAITING_REPO


async def search_repos(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Typed text during /create → controller fuzzy match (R3.2); show ranked candidates as
    a fresh message (the typed text has no inline message to edit)."""
    chat_id = update.effective_chat.id
    text = (update.message.text or "").strip()
    try:
        matches = await _controller(context).search_repos(text)
    except ControllerError as exc:
        await _refuse(context, chat_id, exc)
        return AWAITING_REPO
    context.chat_data[_CANDIDATES] = list(matches)
    context.chat_data[_QUERY] = text
    picker = render.repo_picker(matches, title=_matches_title(text))
    await send_or_edit(context.bot, chat_id, picker)
    return AWAITING_REPO


def _matches_title(query: str) -> str:
    """The fuzzy-matches picker title for ``query`` — shared by the search render and the
    confirm's back-to-matches re-render so the title round-trips identically."""
    return f"<b>Matches</b> for “{render.esc(query)}”"


def _candidate(context: ContextTypes.DEFAULT_TYPE, arg: str):
    """Resolve the candidate the index-addressed button points at, or ``None`` if the list
    was lost (e.g. bot restart) — callers restart the workflow rather than crash."""
    candidates = context.chat_data.get(_CANDIDATES) or []
    try:
        return candidates[int(arg)]
    except (ValueError, IndexError):
        return None


async def pick_repo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Tap a repo. A **recents** pick (``RepoItem``) is an explicit selection → create
    directly (R5). A **fuzzy-search** pick (``ScoredRepoItem``) is a guess → confirm the
    exact ``owner/Name`` first, creating nothing yet (R4)."""
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat.id
    message_id = query.message.message_id
    _, _, arg = (query.data or "").partition(":")
    repo = _candidate(context, arg)
    if repo is None:  # candidate list lost (e.g. bot restart) → restart the workflow
        return await create_entry(update, context)
    if isinstance(repo, ScoredRepoItem):
        confirm = render.repo_create_confirm(repo.repo, int(arg))
        await send_or_edit(context.bot, chat_id, confirm, message_id)
        return AWAITING_REPO
    return await _do_create(context, chat_id, message_id, repo.repo)


async def confirm_create(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Confirm-create of a fuzzy-search match (the ``rok:`` tap): POST /environments for the
    confirmed repo, then run the same create → track → "Creating…" → end tail as a direct
    pick (R4). Runs inside /create so the persisted candidate list still resolves the index."""
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat.id
    message_id = query.message.message_id
    _, _, arg = (query.data or "").partition(":")
    repo = _candidate(context, arg)
    if repo is None:  # candidate list lost (e.g. bot restart) → restart the workflow
        return await create_entry(update, context)
    return await _do_create(context, chat_id, message_id, repo.repo)


async def confirm_back(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Back out of the confirm (the ``rbk`` tap): re-render the search matches from the
    persisted candidate list (no new controller call), reproducing the original
    `Matches for …` title from the stashed query. Creates nothing (R4)."""
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat.id
    message_id = query.message.message_id
    candidates = context.chat_data.get(_CANDIDATES)
    # A missing/empty candidate list here means the candidate state was lost (e.g. bot
    # restart) — the confirm is only reachable from a non-empty match list → restart the
    # workflow.
    if not candidates:
        return await create_entry(update, context)
    title = _matches_title(context.chat_data.get(_QUERY, ""))
    picker = render.repo_picker(candidates, title=title)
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
    context.chat_data.pop(_QUERY, None)
    return ConversationHandler.END


async def create_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """``/start`` / ``/help`` / the ``Back`` tap exit /create at any point and re-show the
    intro (R1/R3.4)."""
    chat_id = update.effective_chat.id
    message_id = None
    if update.callback_query is not None:
        await update.callback_query.answer()
        message_id = update.callback_query.message.message_id
    context.chat_data.pop(_CANDIDATES, None)
    context.chat_data.pop(_QUERY, None)
    await send_or_edit(context.bot, chat_id, render.intro(), message_id)
    return ConversationHandler.END


# --- top-level commands -----------------------------------------------------------------


async def cmd_ls(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _show_env_list(context, update.effective_chat.id)


async def cmd_capacity(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _show_capacity(context, update.effective_chat.id)


# --- action-bar (reply-keyboard) routing (BT-02) ----------------------------------------


async def action_hub(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Route a top-level (idle) ``Envs`` / ``Capacity`` action-bar tap to its hub action — the
    same view as ``/ls`` / ``/capacity``. ``Create`` is not routed here: it is a conversation
    entry_point (``create_entry``) so a tap enters the ``/create`` flow."""
    chat_id = update.effective_chat.id
    if (update.message.text or "").strip() == ACTION_CAPACITY:
        await _show_capacity(context, chat_id)
    else:
        await _show_env_list(context, chat_id)


async def action_hub_abandon(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """An ``Envs`` / ``Capacity`` action-bar tap **mid-``/create``** (BT-02): abandon the
    half-finished create (drop its candidate state) and run the hub action, then end the
    conversation — no "are you sure". ``Create`` mid-create re-enters instead via the
    entry_point + ``allow_reentry``."""
    context.chat_data.pop(_CANDIDATES, None)
    context.chat_data.pop(_QUERY, None)
    await action_hub(update, context)
    return ConversationHandler.END


# --- env actions (callback buttons) -----------------------------------------------------


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Every per-env detail button and the remaining menu taps. (``m:create`` / ``r:`` are
    owned by the conversation and never reach here.) Each tap is acked first to dismiss the
    client-side spinner, then acted on; a controller refusal renders inline (R6)."""
    query = update.callback_query
    await query.answer()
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
    elif verb == render.CB_STOP:  # confirm only — no controller call (the CB_DELETE shape)
        await send_or_edit(context.bot, chat_id, render.stop_confirm(arg), message_id)
    elif verb == render.CB_STOP_OK:
        await _lifecycle(context, chat_id, message_id, arg, controller.stop_environment)
    elif verb == render.CB_KILL:  # confirm only — no controller call (the CB_DELETE shape)
        await send_or_edit(context.bot, chat_id, render.kill_confirm(arg), message_id)
    elif verb == render.CB_KILL_OK:
        await _lifecycle(context, chat_id, message_id, arg, controller.kill_environment)
    elif verb == render.CB_START:
        await _lifecycle(context, chat_id, message_id, arg, controller.start_environment)
    elif verb == render.CB_DELETE:
        await send_or_edit(context.bot, chat_id, render.delete_confirm(arg), message_id)
    elif verb == render.CB_DELETE_OK:
        await _delete(context, chat_id, message_id, arg)
    elif verb == render.CB_RESET:  # confirm only — no controller call (the CB_DELETE shape)
        await send_or_edit(context.bot, chat_id, render.reset_confirm(arg), message_id)
    elif verb == render.CB_RESET_OK:
        await _lifecycle(context, chat_id, message_id, arg, controller.reset_environment)
    elif verb == render.CB_TUNNEL:
        await _tunnel(context, chat_id, message_id, arg)
    elif verb == render.CB_SESSIONS:
        await _sessions(context, chat_id, message_id, arg)
    elif verb == render.CB_SESSION_START:
        await _session_start(context, chat_id, message_id, arg)
    elif verb == render.CB_SESSION_CWD:
        env_id, _, idx_str = arg.partition(":")
        await _session_start_cwd(context, chat_id, message_id, env_id, idx_str)
    elif verb == render.CB_SESSION_STOP:  # confirm only — no controller call (the CB_DELETE shape)
        env_id, _, name = arg.partition(":")
        confirm = render.session_stop_confirm(env_id, name)
        await send_or_edit(context.bot, chat_id, confirm, message_id)
    elif verb == render.CB_SESSION_STOP_OK:
        env_id, _, name = arg.partition(":")
        await _session_stop(context, chat_id, message_id, env_id, name)
    elif verb == render.CB_SESSION_CLEAR:  # confirm only — no controller call
        env_id, _, name = arg.partition(":")
        confirm = render.session_clear_confirm(env_id, name)
        await send_or_edit(context.bot, chat_id, confirm, message_id)
    elif verb == render.CB_SESSION_CLEAR_OK:
        env_id, _, name = arg.partition(":")
        await _session_clear(context, chat_id, message_id, env_id, name)
    elif verb == render.CB_SYNC:
        await _sync(context, chat_id, message_id, arg)
    elif verb == render.CB_SYNC_RESTART:
        await _sync_restart(context, chat_id, message_id, arg)
    elif verb == render.CB_SYNC_ONLY:
        await _sync_only(context, chat_id, message_id, arg)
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
        deleted = render.deleted(env_id)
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
    """Open / refresh the Sessions list, and the re-render after every op. A transient
    edit-in-place sub-view off the (already-tracked) env-detail message."""
    sessions = await _controller(context).list_sessions(env_id)
    view = render.sessions_view(env_id, sessions, now=datetime.now(UTC))
    await send_or_edit(context.bot, chat_id, view, message_id)


async def _session_start(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    """Tap Start-new → ask which folder to launch in (D104/#34). Fetch the env's launch-cwd
    candidates: with **≥1** candidate, stash them (keyed to ``env_id``) and render the
    launch-folder picker in place; with **none**, start directly cwd-less and re-render the list
    (today's behaviour — no empty-picker dead-end). A new session can't render from the op result
    alone, so the cwd-less path re-fetches + re-renders the list."""
    cwds = await _controller(context).list_session_cwds(env_id)
    if not cwds:
        await _controller(context).start_session(env_id)
        await _sessions(context, chat_id, message_id, env_id)
        return
    context.chat_data[_CWD_CANDIDATES] = (env_id, cwds)
    await send_or_edit(
        context.bot, chat_id, render.launch_cwd_picker(env_id, cwds), message_id
    )


def _cwd_candidate(
    context: ContextTypes.DEFAULT_TYPE, env_id: str, idx_str: str
) -> str | None:
    """Resolve the launch-cwd the index-addressed picker button points at, or ``None`` if the
    stash was lost (e.g. bot restart), keyed to a different env, or the index is out of range —
    callers re-fetch + re-render the picker rather than crash."""
    stashed = context.chat_data.get(_CWD_CANDIDATES)
    if not stashed or stashed[0] != env_id:
        return None
    cwds = stashed[1]
    try:
        return cwds[int(idx_str)]
    except (ValueError, IndexError):
        return None


async def _session_start_cwd(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    env_id: str,
    idx_str: str,
) -> None:
    """Tap a launch folder → start a new session **with that cwd**, then re-render the list so it
    appears. A lost/foreign/out-of-range stash (the ``None`` miss) re-fetches + re-renders the
    picker via ``_session_start``, which self-corrects to a direct cwd-less start if discovery now
    returns nothing."""
    chosen = _cwd_candidate(context, env_id, idx_str)
    if chosen is None:
        await _session_start(context, chat_id, message_id, env_id)
        return
    await _controller(context).start_session(env_id, cwd=chosen)
    # The picker has done its job — drop the stash so it doesn't linger in chat_data (the parallel
    # with /create, which pops its candidate stash at conversation END). Only on the success path:
    # the miss above delegates to _session_start, which re-stashes, so we must not pop before it.
    context.chat_data.pop(_CWD_CANDIDATES, None)
    await _sessions(context, chat_id, message_id, env_id)


async def _session_stop(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str, name: str
) -> None:
    await _controller(context).stop_session(env_id, name)
    await _sessions(context, chat_id, message_id, env_id)


async def _session_clear(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str, name: str
) -> None:
    await _controller(context).clear_session(env_id, name)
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
    generic ``_refuse``."""
    controller = _controller(context)
    try:
        result = await controller.sync_environment(env_id, SyncMode.safe_sync)
    except ControllerError as exc:
        if exc.problem.type != ProblemType.restart_required:
            raise
        deltas = (exc.problem.model_extra or {}).get("restartNeeded", [])
        await send_or_edit(
            context.bot, chat_id, render.sync_restart_dialog(env_id, deltas), message_id
        )
        return
    await send_or_edit(
        context.bot, chat_id, render.sync_result_view(env_id, result), message_id
    )


async def _sync_restart(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    """Sync + restart → full-sync (which restarts the pod), then GET the env and re-render the
    (transient) detail in place + track the message, following the op → GET → render flow; the
    existing lifecycle events (stopping/starting → running) land the detail. The
    full-sync's per-repo outcomes are then posted as a fresh, button-less follow-up message so a
    no-clobber skip is visible (BT-05) — a fresh send (not an edit) keeps the tracked detail in
    place; it carries no nav control so it never re-tracks and orphans the detail message. A
    ``ControllerError`` here propagates to the outer ``_refuse`` (a genuine refusal)."""
    controller = _controller(context)
    result = await controller.sync_environment(env_id, SyncMode.full_sync)
    env = await controller.get_environment(env_id)
    _state(context).track_message(env_id, chat_id, message_id)
    await send_or_edit(
        context.bot,
        chat_id,
        render.env_detail(env, headlamp_logs_url=_settings(context).headlamp_logs_url),
        message_id,
    )
    await send_or_edit(context.bot, chat_id, render.sync_outcomes_report(env_id, result))


async def _sync_only(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    """Sync only (no restart) → partial-sync. Render the result sub-view in place; the result
    carries ``restart_needed``, so the view shows the 'left unapplied' line. A
    ``ControllerError`` propagates to the outer ``_refuse``."""
    result = await _controller(context).sync_environment(env_id, SyncMode.partial_sync)
    await send_or_edit(
        context.bot, chat_id, render.sync_result_view(env_id, result), message_id
    )


# --- capacity ---------------------------------------------------------------------------


async def _show_capacity(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int | None = None
) -> None:
    cap = await _controller(context).capacity()
    await send_or_edit(context.bot, chat_id, render.capacity_view(cap), message_id)


# --- registration -----------------------------------------------------------------------


def register_handlers(application) -> None:
    """Wire the handler topology onto ``application`` (see the module docstring)."""
    application.add_handler(TypeHandler(Update, auth_gate), group=-1)

    with warnings.catch_warnings():
        # Mixed callback/message handlers in the conversation → per_message=False is correct
        # here (PTB warns only that callbacks aren't tracked per message, which we don't need).
        warnings.simplefilter("ignore")
        create_conversation = ConversationHandler(
            entry_points=[
                CommandHandler("create", create_entry),
                CallbackQueryHandler(create_entry, pattern="^m:create$"),
                # The action-bar Create tap is an entry_point so it enters /create from idle and,
                # under allow_reentry, re-enters it mid-create (BT-02).
                MessageHandler(filters.Regex(f"^{ACTION_CREATE}$"), create_entry),
            ],
            states={
                AWAITING_REPO: [
                    # The action-bar labels arrive as ordinary text; exclude them from the fuzzy
                    # search so a tap is never swallowed as a query (Envs/Capacity hit the
                    # fallback, Create re-enters via the entry_point).
                    MessageHandler(
                        filters.TEXT & ~filters.COMMAND & ~filters.Regex(_ACTION_LABELS_RE),
                        search_repos,
                    ),
                    CallbackQueryHandler(confirm_create, pattern="^rok:"),
                    CallbackQueryHandler(confirm_back, pattern="^rbk$"),
                    CallbackQueryHandler(pick_repo, pattern="^r:"),
                ],
            },
            fallbacks=[
                CommandHandler(["start", "help"], create_cancel),
                CallbackQueryHandler(create_cancel, pattern="^m:help$"),
                # Envs/Capacity mid-create abandon the create and run the hub action (BT-02).
                MessageHandler(filters.Regex(_HUB_LABELS_RE), action_hub_abandon),
            ],
            allow_reentry=True,
            per_message=False,
            name="create",
        )
    application.add_handler(create_conversation)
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
