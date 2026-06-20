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

from . import render
from .controller_client import ControllerClient, ControllerError
from .messaging import _NO_PREVIEW, send_or_edit
from .state import BotState

logger = logging.getLogger(__name__)

# The native "/" command menu (the blue menu button); registered on startup.
BOT_COMMANDS = [
    ("create", "New environment"),
    ("ls", "List environments"),
    ("capacity", "Node capacity"),
    ("help", "Show the menu"),
    ("start", "Show the menu"),
]

# The one conversation state: in /create, awaiting a repo (typed name or a tap).
AWAITING_REPO = 1

# bot_data keys for the shared services.
_CONTROLLER = "controller"
_STATE = "state"
_SETTINGS = "settings"

_CANDIDATES = "candidates"  # chat_data key: the repo list the index-addressed buttons hit


def _controller(context: ContextTypes.DEFAULT_TYPE) -> ControllerClient:
    return context.bot_data[_CONTROLLER]


def _state(context: ContextTypes.DEFAULT_TYPE) -> BotState:
    return context.bot_data[_STATE]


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
    title = f"<b>Matches</b> for “{render.esc(text)}”"
    await send_or_edit(context.bot, chat_id, render.repo_picker(matches, title=title))
    return AWAITING_REPO


async def pick_repo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Tap a repo → POST /environments; render "creating…" in place and track the message
    so the eventual ready/error event edits it. A blocked create renders the refusal inline
    and stays in the workflow so the operator can retry (R6)."""
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat.id
    message_id = query.message.message_id
    _, _, arg = (query.data or "").partition(":")
    candidates = context.chat_data.get(_CANDIDATES) or []
    try:
        repo = candidates[int(arg)]
    except (ValueError, IndexError):
        repo = None
    if repo is None:  # candidate list lost (e.g. bot restart) → restart the workflow
        return await create_entry(update, context)
    try:
        env = await _controller(context).create_environment(repo.repo)
    except ControllerError as exc:
        await _refuse(context, chat_id, exc)
        return AWAITING_REPO
    _state(context).track_message(env.env_id, chat_id, message_id)
    await send_or_edit(
        context.bot, chat_id, render.env_detail(env, header_word="Creating…"), message_id
    )
    context.chat_data.pop(_CANDIDATES, None)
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
    await send_or_edit(context.bot, chat_id, render.intro(), message_id)
    return ConversationHandler.END


# --- top-level commands -----------------------------------------------------------------


async def cmd_ls(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _show_env_list(context, update.effective_chat.id)


async def cmd_capacity(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _show_capacity(context, update.effective_chat.id)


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
    elif verb == render.CB_STOP:
        await _lifecycle(context, chat_id, message_id, arg, controller.stop_environment)
    elif verb == render.CB_START:
        await _lifecycle(context, chat_id, message_id, arg, controller.start_environment)
    elif verb == render.CB_DELETE:
        await send_or_edit(context.bot, chat_id, render.delete_confirm(arg), message_id)
    elif verb == render.CB_DELETE_OK:
        await _delete(context, chat_id, message_id, arg)
    elif verb == render.CB_TUNNEL:
        await _tunnel(context, chat_id, message_id, arg, start=True)
    elif verb == render.CB_TUNNEL_CHECK:
        await _tunnel(context, chat_id, message_id, arg, start=False)
    elif verb == render.CB_TUNNEL_STOP:
        await _tunnel_stop(context, chat_id, message_id, arg)
    elif verb == render.CB_SESSIONS:
        await _sessions(context, chat_id, message_id, arg)
    elif verb == render.CB_SESSION_START:
        await _session_start(context, chat_id, message_id, arg)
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
    await send_or_edit(context.bot, chat_id, render.env_detail(env), message_id)


async def _lifecycle(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str, action
) -> None:
    env = await action(env_id)
    _state(context).track_message(env_id, chat_id, message_id)
    await send_or_edit(context.bot, chat_id, render.env_detail(env), message_id)


async def _delete(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    env = await _controller(context).delete_environment(env_id)
    if env is None:  # already gone — the controller treats 404-on-delete as success
        _state(context).untrack_env(env_id)
        deleted = render.deleted(env_id)
        rendered = render.RenderedMessage(
            deleted.text,
            [[render.button("«", render.cb(render.CB_MENU, "ls"))]],
        )
        await send_or_edit(context.bot, chat_id, rendered, message_id)
        return
    _state(context).track_message(env_id, chat_id, message_id)
    await send_or_edit(
        context.bot, chat_id, render.env_detail(env, header_word="Deleting…"), message_id
    )


# --- code-tunnel ------------------------------------------------------------------------


async def _tunnel(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str, *, start: bool
) -> None:
    controller = _controller(context)
    status = await controller.start_tunnel(env_id) if start else await controller.get_tunnel(env_id)
    await send_or_edit(context.bot, chat_id, render.tunnel_message(env_id, status), message_id)


async def _tunnel_stop(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    controller = _controller(context)
    await controller.stop_tunnel(env_id)
    env = await controller.get_environment(env_id)
    _state(context).track_message(env_id, chat_id, message_id)
    await send_or_edit(context.bot, chat_id, render.env_detail(env), message_id)


# --- sessions ---------------------------------------------------------------------------


async def _sessions(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    """Open / refresh the Sessions list, and the re-render after every op. Mirrors ``_tunnel``:
    a transient edit-in-place sub-view off the (already-tracked) env-detail message."""
    sessions = await _controller(context).list_sessions(env_id)
    await send_or_edit(context.bot, chat_id, render.sessions_view(env_id, sessions), message_id)


async def _session_start(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    """Start a new session directly (no confirm — a non-destructive append), then re-fetch +
    re-render the list so the new session appears (the op result alone can't render it)."""
    await _controller(context).start_session(env_id)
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
            ],
            states={
                AWAITING_REPO: [
                    MessageHandler(filters.TEXT & ~filters.COMMAND, search_repos),
                    CallbackQueryHandler(pick_repo, pattern="^r:"),
                ],
            },
            fallbacks=[
                CommandHandler(["start", "help"], create_cancel),
                CallbackQueryHandler(create_cancel, pattern="^m:help$"),
            ],
            allow_reentry=True,
            per_message=False,
            name="create",
        )
    application.add_handler(create_conversation)
    application.add_handler(CommandHandler(["start", "help"], show_intro))
    application.add_handler(CommandHandler("ls", cmd_ls))
    application.add_handler(CommandHandler("capacity", cmd_capacity))
    application.add_handler(CallbackQueryHandler(on_callback))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, idle_text))
    # Any unmatched command (incl. a bare "/") re-shows the intro (R1) — the specific
    # command + conversation handlers above run first, so only unknowns reach here.
    application.add_handler(MessageHandler(filters.COMMAND, show_intro))
