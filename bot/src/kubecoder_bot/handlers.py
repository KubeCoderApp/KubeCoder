"""The bot's brain-free orchestration of inbound Telegram updates: turn taps and typed
commands into surface ① calls, rendered back as messages (D017/D024/D040).

This is the PTB handler layer. It owns no env state — every decision reads from the
controller or edits a remembered message. Shared services (the controller client, the
bot-global :class:`~kubecoder_bot.state.BotState`, and the :class:`Settings`) are stashed
on ``application.bot_data`` at build time and reached through ``context.bot_data``.

Topology (registered by :func:`register_handlers`):

- **Input gate** (group ``-2``) — a :class:`~telegram.ext.TypeHandler` that passes a UI chat (an
  allow-listed private chat) whole and, from an alerts chat, only a tap on an alert's button by an
  allow-listed user; it drops everything else by raising :class:`ApplicationHandlerStop`, so an
  update from a chat in neither list produces no outbound call (R5/AC6).
- **Alert buttons** (group ``-1``) — Clean up, Approve and Deny, answered in whichever chat the
  alert sits; they edit that alert and stop there, so they never reach the handlers below.
- **rename + create** — one :class:`~telegram.ext.ConversationHandler` carrying both the
  ``AWAITING_REPO`` create flow (R3: recents → type-to-search → tap-to-create) and the
  ``AWAITING_NAME`` rename free-text capture. A keyboard press, an inline button the live state
  does not own, or ``/start`` ends the flow and then does what it says, which is R5's navigation
  rule. What names no screen — another command, a non-text message, a forward — re-sends the live
  view and the flow keeps waiting, and an edit is ignored; an alert landing in the chat
  while it waits on typed input ends nothing; a mid-rename ``Create`` tap is a reentry of the same
  conversation's Create entry_point (no cross-conversation handoff).
- **``/start``** — the welcome that installs the action bar, kept in the chat, then Home below it.
  It is the bot's one command.
- **Env actions** — one :class:`~telegram.ext.CallbackQueryHandler` for the per-env detail
  buttons and the remaining menu taps.
- **Anything else sent while idle** — an unknown command, stray text, a non-text message —
  re-sends the live view below it, or Home when none is known. An edited message
  reaches no handler.

A synchronous controller refusal (admission/namespace/validation, the synthesised "Controller
unreachable") and the last-resort error re-render the view the operator acted from with a banner
above it (:func:`_banner`); a stash miss renders the env list under one.

Every view a handler renders is written through :func:`_show`, which makes the message it lands on
the chat's live message (:mod:`kubecoder_bot.state`), the one view message the chat holds beside the
carriers ``/start`` left: a tap edits the tapped message, anything the operator sends is answered by
a silent fresh send below it, and the live message either replaces is deleted. Every UI handler runs
holding its chat's lock (:func:`_holding_chat`), so a stream repaint of the live message never
interleaves with a handler resolving and writing it. An alert's own buttons record nothing: they
edit the alert and stop there.

Every entry point that can reach the controller — typed or tapped — carries
:func:`~kubecoder_bot.typing_indicator.with_typing`, which raises Telegram's typing action once the
action has been running long enough to be worth signalling and holds it up for the rest of it
(slice 085 §3 / D174 — a fast action raises none at all, deliberately). The handler entry point is
the seam because it is the one place that has both the ``Bot`` and the ``chat_id`` in hand;
``start`` / ``auth_gate`` / ``on_error`` make no controller call and are deliberately left out.
"""

from __future__ import annotations

import functools
import logging
import re
import secrets
import warnings
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from telegram import MaybeInaccessibleMessage, Message, Update
from telegram.constants import ChatType
from telegram.error import BadRequest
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
from .messaging import delete_message, is_gone, send_alert, send_or_edit
from .sessions import SessionSets, render_headless, render_sessions
from .stash import (
    CWD_CANDIDATES,
    HEADLESS_STASH,
    SESSION_STASH,
    move_message,
    screen_token,
    stash_get,
    stash_put,
)
from .state import (
    CAPACITY,
    HOME,
    BotState,
    ClientScreen,
    ClientsView,
    CreateView,
    Dialog,
    EnvListView,
    EnvScreen,
    EnvView,
    TimerScreen,
    TimersView,
    View,
)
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
# the label-routing handlers and excluded from the in-create fuzzy-search filter so a tap is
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
# (R5); a forward reaches the message net in ``fallbacks``, which re-sends the live view.
_OPERATOR_TYPED = filters.UpdateType.MESSAGE & ~filters.FORWARDED
# A message as sent, not an edit of an earlier one: the only kind any route but a tap takes, so an
# edit reaches no handler.
_SENT = filters.UpdateType.MESSAGE

# bot_data keys for the shared services.
_CONTROLLER = "controller"
_STATE = "state"
_SETTINGS = "settings"
_SESSION_SETS = "session_sets"
_TIMERS = "timers"

# chat_data key: the current create picker's candidate generation — a single-entry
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
# ``{gentoken: list[ClientItem]}`` stash with the same generation semantics as the create picker
# above, and for the same reason: a named client has no env to scope a token by, and its NAME is
# proposed by the enrolling machine, so neither D146 form that keys on an env applies (form 3,
# `docs/runtime/callback-data.md`). Each list render replaces this wholesale, so only the screen the
# operator is looking at resolves — a revoke confirm left on screen under an older generation misses
# and recovers instead of resolving its index against a rewritten list and revoking a different
# client's credential.
_CLIENT_STASH = "client_stash"
# chat_data keys for the rename capture: the target env_id (NEVER the name — a name can be 64 chars,
# so only the bounded env_id is stashed, BT-05) and the message_id of the prompt itself — the
# tapped path edits the env card into it, the typed path's card replaces it as the live message
# (D173). A re-send of the prompt moves it onto the message sent (:func:`_moved`).
_RENAME_ENV = "rename_env"
_RENAME_MSG = "rename_msg"

# Width (in bytes) of the create picker's per-render generation token. Same width as
# _ENVTOK_HEX (4 bytes → 8 hex chars), so a cross-generation collision across the handful of live
# pickers in a chat is negligible; a collision would let a superseded tap resolve, which the
# fresh-per-render token exists to prevent (#269). Unlike envtok, it is NOT derived from an env id —
# the create picker has no env yet — it is minted fresh per render.
_GENTOKEN_BYTES = 4


def _stash_candidates(context: ContextTypes.DEFAULT_TYPE, candidates, title: str) -> str:
    """Stash ``candidates`` + ``title`` under a FRESH generation token, REPLACING any prior create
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


class Below(int):
    """The id of the chat's live message where its view is rendered again *below* it:
    every stash slot the view keys by message id is keyed by this one, and :func:`_show` sends the
    view fresh, moves those slots onto the message sent and deletes this one."""


async def _show(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int | None,
    view: View,
    rendered: render.RenderedMessage,
    *,
    banner: str | None = None,
) -> int:
    """Write ``rendered`` — ``view``, as the handler just resolved it — and make the message written
    the chat's live message. Returns its id. See :func:`_write`."""
    sent = await _write(context, chat_id, message_id, view, rendered, banner=banner)
    _state(context).chat(chat_id).handler_wrote()
    return sent


async def _write(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int | None,
    view: View,
    rendered: render.RenderedMessage,
    *,
    banner: str | None = None,
) -> int:
    """Write ``rendered``, with ``banner`` above it when one is given, and make the
    message written the chat's live message, showing ``view``. Returns its id. The live message
    records ``rendered`` without the banner, so the next render of it clears the banner.

    A tap edits ``message_id``, the tapped message. Without one, or with a :class:`Below`, the view
    is sent fresh and silent, below what the operator sent; so is an edit Telegram refuses because
    the message is gone. A fresh send carries no action bar: :func:`start` alone installs it. The
    live message this one replaces is deleted.

    Unlike :func:`_show`, it tells the chat's repaint nothing: a write of what the live message
    already showed leaves the stream's pending changes for the repaint to render."""
    bot = context.bot
    shown = rendered if banner is None else render.with_banner(rendered, banner)
    sent = None
    if message_id is not None and not isinstance(message_id, Below):
        try:
            sent = await send_or_edit(bot, chat_id, shown, message_id)
        except BadRequest as exc:
            if not is_gone(exc):
                raise
            logger.info("message %s in chat %s is gone; sending fresh", message_id, chat_id)
    if sent is None:
        sent = await send_or_edit(bot, chat_id, shown, disable_notification=True)
        if message_id is not None:
            _moved(context, message_id, sent)
    await _make_live(context, chat_id, sent, view, rendered)
    return sent


async def _make_live(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    view: View,
    rendered: render.RenderedMessage | None,
) -> None:
    """Make ``message_id`` the chat's live message, showing ``view`` as ``rendered``, and delete the
    live message it replaces. The bot deletes only what it sent: never anything the operator
    did."""
    state = _state(context)
    previous = state.live(chat_id)
    state.show(chat_id, message_id, view, rendered)
    if previous is not None and previous.message_id != message_id:
        await delete_message(context.bot, chat_id, previous.message_id)


def _moved(context: ContextTypes.DEFAULT_TYPE, old: int, new: int) -> None:
    """A view rendered for message ``old`` was written to ``new``: what addresses ``old`` — the
    stash slots its controls resolve against, the rename prompt's id — addresses ``new``."""
    move_message(context.chat_data, old, new)
    if context.chat_data.get(_RENAME_MSG) == old:
        context.chat_data[_RENAME_MSG] = new


def _holding_chat(
    callback: Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[object]],
) -> Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[object]]:
    """Run a UI handler holding its chat's lock (``ChatLive.lock``), the one a stream repaint of the
    chat's live message takes: everything the handler resolves and writes lands as one step against
    a repaint. Wrapped at registration only, so a handler delegating to another never takes the
    lock twice."""

    @functools.wraps(callback)
    async def holding(update: Update, context: ContextTypes.DEFAULT_TYPE) -> object:
        chat = _state(context).chat(update.effective_chat.id)
        async with chat.lock:
            chat.begin_handler()
            try:
                return await callback(update, context)
            finally:
                chat.end_handler()

    return holding


# --- input gate (group -2) and alert buttons (group -1) ----------------------------------

# The alert controls: the only taps an alerts chat answers.
_ALERT_BUTTON = re.compile(f"^({render.CB_CLEANUP}|{render.CB_ENROLL_OK}|{render.CB_ENROLL_NO}):")


async def auth_gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """The input gate. A UI chat — a private chat on the allow-list — passes whole. An
    alerts chat, private or a group, passes only a tap on an alert's button by a user on the
    allow-list (a private chat's id is its user's id); any other tap there is acked and does
    nothing, and anything else is dropped. An update from a chat in neither list is dropped unacked,
    before any handler runs, so it produces no outbound call (AC6)."""
    settings = context.bot_data[_SETTINGS]
    chat = update.effective_chat
    if chat is None:
        raise ApplicationHandlerStop
    if chat.type == ChatType.PRIVATE and chat.id in settings.allowed_chat_ids:
        return
    query = update.callback_query
    if query is None or chat.id not in settings.alert_chat_ids:
        raise ApplicationHandlerStop
    if query.from_user.id in settings.allowed_chat_ids and _ALERT_BUTTON.match(query.data or ""):
        return
    await _ack(query)
    raise ApplicationHandlerStop


@with_typing
async def alert_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A tap on an alert's own control, in any chat the gate let it through: ``[Clean
    up]`` runs the env's bulk repo cleanup with no confirm, ``[Approve]`` / ``[Deny]`` answer the
    enrollment request. Either way the tapped alert is edited with the outcome — the cleanup alert
    re-rendered from the returned env (its button gone once nothing is pending), the enrollment
    alert into its button-less terminal, ``closed`` when the controller no longer holds the request
    pending. Each control carries its env id or request id inline (D146 form 1), so an alert
    answers after a bot restart too.

    It edits that alert and nothing else, then stops the update: in a chat that is also a UI chat
    it ends no flow and leaves the live message as it is."""
    query = update.callback_query
    await _ack(query)
    message = query.message
    verb, _, arg = (query.data or "").partition(":")
    controller = _controller(context)
    try:
        if verb == render.CB_CLEANUP:
            outcome = render.issues_notification(await controller.cleanup_repo(arg))
        elif verb == render.CB_ENROLL_OK:
            approved = await controller.approve_enrollment(arg)
            outcome = render.enrollment_approved() if approved else render.enrollment_closed()
        else:
            denied = await controller.deny_enrollment(arg)
            outcome = render.enrollment_denied() if denied else render.enrollment_closed()
    except ControllerError as exc:
        await _banner_alert(context, message, render.refusal(exc.problem))
    else:
        await send_or_edit(context.bot, message.chat.id, outcome, message.message_id)
    raise ApplicationHandlerStop


def _content(message: MaybeInaccessibleMessage) -> render.RenderedMessage | None:
    """What a tapped message shows, off the message Telegram hands back with the tap, any banner on
    it taken off — ``None`` when Telegram withholds the content of a message it deems too old."""
    if not isinstance(message, Message) or message.text is None:
        return None
    markup = message.reply_markup
    return render.RenderedMessage(
        render.without_banner(message.text_html),
        [list(row) for row in markup.inline_keyboard] if markup else [],
    )


async def _banner_alert(
    context: ContextTypes.DEFAULT_TYPE, message: MaybeInaccessibleMessage, banner: str
) -> None:
    """Edit ``banner`` into the alert ``message`` above its content, its buttons kept so a retry
    works. The content and the buttons come off the tapped message itself: an
    enrollment alert's content exists nowhere else the bot can reach, and the message survives a
    bot restart and a controller outage. A banner an earlier refusal left there is replaced. An
    alert whose content Telegram withholds is left as it is."""
    content = _content(message)
    if content is None:
        logger.warning("cannot banner alert %s: Telegram sent no content", message.message_id)
        return
    await send_or_edit(
        context.bot, message.chat.id, render.with_banner(content, banner), message.message_id
    )


# --- refusals and errors as a banner ----------------------------------------------------


async def _refuse(update: Update, context: ContextTypes.DEFAULT_TYPE, exc: ControllerError) -> None:
    """A synchronous controller refusal: the view the operator acted from, under the refusal."""
    await _banner(update, context, render.refusal(exc.problem))


async def _banner(update: Update, context: ContextTypes.DEFAULT_TYPE, banner: str) -> None:
    """Re-render the view the operator acted from with ``banner`` above it: edited in
    place for a tap, sent below for anything the operator sent. Its buttons stay, so retry
    and « Back work, and it renders as it was last shown: nothing here calls the controller, which
    has just refused or failed.

    A send acted from the live view, rendered again from what the bot last wrote to it. A tap acted
    from the tapped message: the live one is rendered again the same way, any other from what
    Telegram hands back with the tap, and left out of the live record, whose view the bot does not
    know. Home renders under the banner where the content is not known, or the view is a create or
    rename screen whose flow has ended (:func:`_spent`), whose controls would answer nothing."""
    chat_id = update.effective_chat.id
    live = _state(context).live(chat_id)
    tapped = None if update.callback_query is None else update.callback_query.message
    if tapped is None:
        target = None if live is None else Below(live.message_id)
    else:
        target = tapped.message_id
        if live is None or live.message_id != tapped.message_id:
            content = _content(tapped)
            if content is not None:
                await send_or_edit(
                    context.bot, chat_id, render.with_banner(content, banner), target
                )
                return
            live = None
    if live is not None and not _spent(context, live.view):
        content = live.rendered
        if content is None and tapped is not None:
            content = _content(tapped)
        if content is not None:
            await _write(context, chat_id, target, live.view, content, banner=banner)
            return
    await _show(context, chat_id, target, HOME, render.home(), banner=banner)


def _spent(context: ContextTypes.DEFAULT_TYPE, view: View) -> bool:
    """Whether ``view`` is a create or rename screen whose flow has ended: the candidate generation
    a create screen resolves against is gone, or the rename it prompts for is no longer awaited."""
    if isinstance(view, CreateView):
        return stash_get(context.chat_data, _CANDIDATES, view.token) is None
    return (
        isinstance(view, EnvView)
        and view.dialog is Dialog.rename
        and context.chat_data.get(_RENAME_ENV) != view.env_id
    )


def _drop_workflow_stashes(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Forget everything the merged create/rename conversation holds — the create picker's
    candidate generation and the rename's target env_id + prompt message_id. Dropping all three is
    what leaves nothing behind that could resolve a later tap or capture a later line.
    ``rename_cancel`` is the one abandon path that does not come through here: it pops the rename
    pair inline."""
    context.chat_data.pop(_CANDIDATES, None)
    context.chat_data.pop(_RENAME_ENV, None)
    context.chat_data.pop(_RENAME_MSG, None)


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


# --- /start, and the live view re-sent -------------------------------------------------


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """``/start`` — what Telegram's Start button sends on first contact: the welcome that installs
    the action bar, then Home below it. The welcome stays in the chat, and a repeat ``/start`` adds
    another beside the earlier ones: nothing records or deletes it, and it is the one send that
    carries the bar."""
    chat_id = update.effective_chat.id
    carrier = render.keyboard_carrier(await _manual_url(context))
    await send_or_edit(context.bot, chat_id, carrier, disable_notification=True)
    await _show(context, chat_id, None, HOME, render.home())


async def _manual_url(context: ContextTypes.DEFAULT_TYPE) -> str | None:
    """The manual's address: the deployment's own where it sets one, else the controller's answer of
    this moment. ``None`` while KubeCoder has no address, and when the controller doesn't answer —
    the welcome goes out either way."""
    configured = context.bot_data[_SETTINGS].manual_url
    if configured is not None:
        return configured
    try:
        return (await _controller(context).address()).manual_url
    except ControllerError as exc:
        logger.warning("the controller did not say where the manual is: %s", exc)
        return None


@with_typing
async def resend_view(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Anything the operator sends that names no screen — an unknown command, stray text, a sticker
    or any other non-text message — re-sends the live view below it, or Home when no live view is
    known. The keyboard is the way to any other screen."""
    try:
        await _resend(context, update.effective_chat.id)
    except ControllerError as exc:
        await _refuse(update, context, exc)


async def _resend(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
    """Render the chat's live view again, below the live message (:class:`Below`). It only renders:
    nothing here acts."""
    live = _state(context).live(chat_id)
    if live is None:
        await _show_home(context, chat_id)
        return
    below = Below(live.message_id)
    match live.view:
        case EnvListView(which=which):
            await _show_env_list(context, chat_id, below, which)
        case EnvView() as view:
            await _resend_env(context, chat_id, below, view)
        case TimersView(screen=TimerScreen.listing):
            await _show_timers(context, chat_id, below)
        case TimersView(screen=TimerScreen.detail, token=token, index=index):
            await _timer_detail(context, chat_id, below, token, index)
        case TimersView(token=token, index=index):
            await _timer_delete_confirm(context, chat_id, below, token, index)
        case ClientsView(screen=ClientScreen.listing):
            await _show_clients(context, chat_id, below)
        case ClientsView(screen=ClientScreen.detail, token=token, index=index):
            await _client_detail(context, chat_id, below, token, index)
        case ClientsView(token=token, index=index):
            await _client_revoke_confirm(context, chat_id, below, token, index)
        case CreateView() as view:
            await _resend_create(context, chat_id, below, view)
        case view if view == CAPACITY:
            await _show_capacity(context, chat_id, below)
        case _:
            await _show_home(context, chat_id, below)


async def _resend_env(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, below: Below, view: EnvView
) -> None:
    """Render a screen of an env again below the live message. A rename prompt whose flow has ended
    renders the card its « Back leads to."""
    env_id = view.env_id
    if view.screen is EnvScreen.card:
        await _show_env(context, chat_id, below, env_id, view.origin)
    elif view.screen is EnvScreen.sessions:
        await _sessions(context, chat_id, below, env_id)
    elif view.screen is EnvScreen.headless:
        await _sessions_headless(context, chat_id, below, env_id)
    elif view.screen is EnvScreen.session and view.dialog is Dialog.session_stop:
        token = render.envtok(env_id)
        await _session_confirm(
            context, chat_id, below, token, view.ref, render.session_stop_confirm
        )
    elif view.screen is EnvScreen.session:
        await _session_detail(context, chat_id, below, render.envtok(env_id), view.ref)
    elif view.dialog is Dialog.launch:
        await _launch_picker(context, chat_id, below, env_id)
    elif view.dialog is Dialog.rename and context.chat_data.get(_RENAME_ENV) == env_id:
        await _rename_prompt(context, chat_id, below, env_id)
    elif view.dialog in _CONFIRMS:
        await _confirm(context, chat_id, below, env_id, view.dialog)
    else:
        await _show_env(context, chat_id, below, env_id, view.origin)


async def _resend_create(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, below: Below, view: CreateView
) -> None:
    """Render a create screen again from its candidate generation. A generation gone with the flow
    that minted it renders Home, where Create is."""
    gen = stash_get(context.chat_data, _CANDIDATES, view.token)
    repo = _candidate(context, view.token, view.index) if view.index else None
    if gen is None or (view.index and repo is None):
        await _show_home(context, chat_id, below)
        return
    if repo is not None:
        rendered = render.repo_create_confirm(repo.repo, view.token, view.index)
    else:
        candidates, title = gen
        rendered = render.repo_picker(candidates, title=title, token=view.token)
    await _show(context, chat_id, below, view, rendered)


# --- the create conversation (R3) -------------------------------------------------------


@with_typing
async def create_entry(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, already_answered: bool = False
) -> int:
    """Enter the create flow (the ``m:create`` tap or the ``Create`` press): show the last 10 repos
    as buttons and invite a typed name. Stores the candidate list in ``chat_data`` so the
    index-addressed buttons resolve on tap.

    ``already_answered`` is set by the delegating restart paths (``pick_repo`` / ``confirm_create``
    / ``confirm_back`` on a lost candidate stash) — they have already answered the callback query,
    so ``create_entry`` must NOT answer it again (R4): Telegram invalidates a query once answered,
    and a second answer would raise and abort the recovery before the recents re-fetch. A genuine
    entry (the ``m:create`` tap, the Create action-bar label) leaves it ``False`` and acks here.

    Entering the create abandons any in-progress rename: a mid-rename Create tap reenters this same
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
        context.chat_data.pop(_CANDIDATES, None)
        await _refuse(update, context, exc)
        return ConversationHandler.END
    token = _stash_candidates(context, recents, _RECENTS_TITLE)
    picker = render.repo_picker(recents, title=_RECENTS_TITLE, token=token)
    await _show(context, chat_id, message_id, CreateView(token), picker)
    return AWAITING_REPO


@with_typing
async def search_repos(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Typed text during the create → controller fuzzy match (R3.2): the ranked-matches picker is
    sent below the query, and the picker it answers — the live message — is deleted. The typing
    indicator covers a slow search. A refusal re-renders the picker the query answered below it,
    under the refusal, and stays in AWAITING_REPO so the next typed text retries."""
    chat_id = update.effective_chat.id
    text = (update.message.text or "").strip()
    try:
        matches = await _controller(context).search_repos(text)
    except ControllerError as exc:
        await _refuse(update, context, exc)
        return AWAITING_REPO
    title = f"<b>Matches</b> for “{render.esc(text)}”"
    token = _stash_candidates(context, matches, title)
    picker = render.repo_picker(matches, title=title, token=token)
    await _show(context, chat_id, None, CreateView(token), picker)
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
    the create flow on ``None`` rather than crash or mis-resolve. The bounds check is explicit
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
    await _show(context, chat_id, message_id, CreateView(token, idx_str), confirm)
    return AWAITING_REPO


@with_typing
async def confirm_create(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Confirm-create of the picked repo (the ``rok:`` tap), whichever picker it came from: POST
    /environments for the confirmed repo, then the card → end (R4). Runs inside the create flow
    so the token-keyed candidate stash still resolves the index — which is why ``pick_repo`` stays
    in AWAITING_REPO when it raises the confirm. A confirm left on screen after a new picker render
    carries a superseded generation token, so it misses and restarts rather than creating the repo
    the newer list happens to hold at that index (the load-bearing #269 site)."""
    query = update.callback_query
    await _ack(query)
    token, _, idx_str = _candidate_addr(query.data)
    repo = _candidate(context, token, idx_str)
    if repo is None:  # superseded generation / lost list (e.g. bot restart) → restart the workflow
        return await create_entry(update, context, already_answered=True)
    return await _do_create(update, context, repo.repo)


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
    await _show(context, chat_id, message_id, CreateView(token), picker)
    return AWAITING_REPO


async def _do_create(update: Update, context: ContextTypes.DEFAULT_TYPE, repo: str) -> int:
    """POST /environments → render the new env's card in place, live so later state frames repaint
    it, and end the conversation. A blocked create re-renders the confirm under the refusal and
    stays in the workflow so the operator can retry (R6)."""
    message = update.callback_query.message
    try:
        env = await _controller(context).create_environment(repo)
    except ControllerError as exc:
        await _refuse(update, context, exc)
        return AWAITING_REPO
    await _render_card(context, message.chat.id, message.message_id, env)
    context.chat_data.pop(_CANDIDATES, None)
    return ConversationHandler.END


# --- action-bar (reply-keyboard) routing (BT-02) ----------------------------------------


@with_typing
async def action_hub(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Route a top-level (idle) ``Envs`` / ``Home`` action-bar tap to its hub action — the env
    list or the Home hub. ``Create`` is not routed here: it is a conversation
    entry_point (``create_entry``) so a tap enters the create flow."""
    chat_id = update.effective_chat.id
    try:
        if (update.message.text or "").strip() == ACTION_HOME:
            await _show_home(context, chat_id)
        else:
            await _show_env_list(context, chat_id)
    except ControllerError as exc:  # controller down / refusal → operator-visible feedback (R1)
        await _refuse(update, context, exc)


async def action_hub_abandon(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """An ``Envs`` / ``Home`` action-bar tap mid-workflow (BT-02): abandon the half-finished
    create OR rename (drop both workflow stashes) and run the hub action, then end the merged
    conversation — no "are you sure". Only the hub labels reach here; a ``Create`` tap mid-workflow
    re-enters ``create_entry`` instead via the entry_point + ``allow_reentry``."""
    _drop_workflow_stashes(context)
    await action_hub(update, context)
    return ConversationHandler.END


# --- leaving a live create/rename (R5) --------------------------------------------------


def _command_name(text: str | None) -> str:
    """The command word of ``text``, lowercased and stripped of its leading ``/`` and any
    ``@botname`` suffix. A bare ``/`` yields ``""``, which routes like any unknown command."""
    word = (text or "").partition(" ")[0]
    return word[1:].partition("@")[0].lower()


async def workflow_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | None:
    """A command typed while a create/rename is live. ``/start`` ends the flow, drops what it holds
    and lands on Home — nothing asked for confirmation (R5's navigation rule); it runs from here
    because a conversation only ends by CONSUMING the update, and a consumed update never reaches
    the handlers registered after it. Any other command (a bare ``/`` included) names no screen, as
    from idle: the live view is re-sent below it and the flow keeps waiting."""
    if _command_name(update.effective_message.text) == "start":
        _drop_workflow_stashes(context)
        await start(update, context)
        return ConversationHandler.END
    await resend_view(update, context)
    return None


async def workflow_abandon_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Any inline button the live state does not own — a menu tap, another screen's control, an
    older card's: end the flow, drop what it holds, and render the screen the button names (R5's
    navigation rule). Only reached as a fallback, so the state's own controls and the
    conversation's entry points have already claimed their taps by the time an update arrives
    here."""
    _drop_workflow_stashes(context)
    await on_callback(update, context)
    return ConversationHandler.END


# --- rename capture (BT-01/02/03/05) ----------------------------------------------------


@with_typing
async def rename_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Enter the rename capture (the ``ren:`` tap): GET the env to label the prompt, edit the
    detail message in place into the rename prompt (a Clear control + « Back), and stash the
    target env_id + the prompt's message_id — which is what the ``Clear`` tap edits the new env
    card into (D173). Only the bounded env_id is stashed — never the name (BT-05). A GET failure
    re-renders the card under the refusal and ENDs (no prompt).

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
        prompt_id = await _rename_prompt(context, chat_id, message_id, env_id)
    except ControllerError as exc:
        await _refuse(update, context, exc)
        return ConversationHandler.END
    context.chat_data[_RENAME_ENV] = env_id
    context.chat_data[_RENAME_MSG] = prompt_id
    return AWAITING_NAME


async def _rename_prompt(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> int:
    """GET the env to label the rename prompt, write the prompt, and return the id it landed on."""
    env = await _controller(context).get_environment(env_id)
    origin = _state(context).origin(chat_id, message_id, env_id)
    prompt = render.rename_prompt(env_id, render.display_label(env))
    view = EnvView(env_id, origin, EnvScreen.dialog, dialog=Dialog.rename)
    return await _show(context, chat_id, message_id, view, prompt)


@with_typing
async def rename_capture(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """The typed new name (free text in AWAITING_NAME). Sent verbatim — the controller trims,
    validates, and treats whitespace-only as a clear. A lost stash (bot restart) ENDs with no
    controller call."""
    env_id = context.chat_data.get(_RENAME_ENV)
    if env_id is None:
        return ConversationHandler.END
    return await _do_rename(update, context, env_id, update.message.text or "")


@with_typing
async def rename_clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """The Clear control (the ``renclr:`` tap): rename with an empty name (a clear → the title
    falls back to env_id). Resolves the env_id from the callback arg, with the stash as a
    fallback."""
    query = update.callback_query
    await _ack(query)
    _, _, arg = (query.data or "").partition(":")
    env_id = arg or context.chat_data.get(_RENAME_ENV)
    if env_id is None:
        return ConversationHandler.END
    return await _do_rename(update, context, env_id, "")


@with_typing
async def rename_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """The rename prompt's « Back (the ``e:`` tap caught inside the conversation): drop the rename
    stash and re-show the env detail, then END so a later typed text is never captured as a name.
    The « Back carries ``cb(CB_ENV, env_id)``, so it re-renders the detail like any other navigation
    back. (Every other way out of AWAITING_NAME routes elsewhere: a ``Create`` / ``Rename`` tap to
    an entry_point, ``Envs`` / ``Home`` to :func:`action_hub_abandon`, a command to
    :func:`workflow_command`, any other button to :func:`workflow_abandon_callback` — so
    this handler only ever sees an ``e:`` tap, the prompt's own « Back or an older env card.)"""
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
        await _refuse(update, context, exc)
    return ConversationHandler.END


async def _do_rename(
    update: Update, context: ContextTypes.DEFAULT_TYPE, env_id: str, name: str
) -> int:
    """POST the rename and render the refreshed env card, shared by the typed capture and the
    ``Clear`` tap: a typed name's card is sent below it, a Clear's is edited into the
    prompt tapped. The card replaces the prompt as the live message, so a prompt left above the
    typed name is deleted (:func:`_show`)."""
    chat_id = update.effective_chat.id
    prompt_id = context.chat_data.get(_RENAME_MSG)
    try:
        env = await _controller(context).rename_environment(env_id, name)
    except ControllerError as exc:
        return await _rename_refused(update, context, env_id, exc)
    if update.callback_query is None:
        # The new card returns to the list the prompt's card came from.
        origin = (
            render.EnvList.active
            if prompt_id is None
            else _state(context).origin(chat_id, prompt_id, env_id)
        )
        await _render_card(context, chat_id, None, env, origin=origin)
    else:
        # The tapped prompt becomes the env card in place; a lost stash (a bot restart
        # mid-capture) leaves no prompt to edit, and the card is sent fresh.
        await _render_card(context, chat_id, prompt_id, env)
    context.chat_data.pop(_RENAME_ENV, None)
    context.chat_data.pop(_RENAME_MSG, None)
    return ConversationHandler.END


async def _rename_refused(
    update: Update, context: ContextTypes.DEFAULT_TYPE, env_id: str, exc: ControllerError
) -> int:
    """A refused rename. A ``name-conflict`` re-renders the prompt under the refusal —
    below a typed name — and stays in AWAITING_NAME, so the next name is a retry. Any other refusal
    ends the flow and renders the env's card under it in the prompt's place.

    The card is fetched again, so a refusal whose card cannot be fetched lands where every other
    refusal does (:func:`_banner`); so does one whose prompt is no longer live — its env gone, the
    prompt backed out onto the env list — never on a card for an env that no longer exists."""
    chat_id = update.effective_chat.id
    banner = render.refusal(exc.problem)
    prompt_id = context.chat_data.get(_RENAME_MSG)
    live = _state(context).live(chat_id)
    prompt = (
        live.view
        if live is not None
        and live.message_id == prompt_id
        and isinstance(live.view, EnvView)
        and live.view.env_id == env_id
        and live.view.dialog is Dialog.rename
        else None
    )
    if prompt is not None and exc.problem.type == "name-conflict":
        await _banner(update, context, banner)
        return AWAITING_NAME
    context.chat_data.pop(_RENAME_ENV, None)
    context.chat_data.pop(_RENAME_MSG, None)
    if prompt is not None:
        target = None if update.callback_query is None else prompt_id
        try:
            env = await _controller(context).get_environment(env_id)
        except ControllerError:
            logger.info("the card of env %s could not be fetched after its rename refusal", env_id)
        else:
            card = render.env_detail(env, origin=prompt.origin)
            view = EnvView(env_id, prompt.origin, EnvScreen.card)
            await _show(context, chat_id, target, view, card, banner=banner)
            return ConversationHandler.END
    await _banner(update, context, banner)
    return ConversationHandler.END


# --- env actions (callback buttons) -----------------------------------------------------


@with_typing
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Every per-env detail button and the remaining menu taps. (``m:create`` and ``ren:`` are the
    merged conversation's entry points and never reach here; a button tapped mid-flow arrives
    through :func:`workflow_abandon_callback`, which ends the flow before delegating here.) Each
    tap is acked first to dismiss the client-side spinner, then acted on; a controller refusal
    re-renders the tapped view under it (R6)."""
    query = update.callback_query
    await _ack(query)
    chat_id = query.message.chat.id
    message_id = query.message.message_id
    verb, _, arg = (query.data or "").partition(":")
    try:
        await _dispatch_callback(context, chat_id, message_id, verb, arg)
    except ControllerError as exc:
        await _refuse(update, context, exc)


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
        await _confirm(context, chat_id, message_id, arg, Dialog.stop)
    elif verb == render.CB_STOP_OK:
        await _lifecycle(context, chat_id, message_id, arg, controller.stop_environment)
    elif verb == render.CB_KILL:  # confirm only — GET to label, no lifecycle call
        await _confirm(context, chat_id, message_id, arg, Dialog.kill)
    elif verb == render.CB_KILL_OK:
        await _lifecycle(context, chat_id, message_id, arg, controller.kill_environment)
    elif verb == render.CB_START:
        await _lifecycle(context, chat_id, message_id, arg, controller.start_environment)
    elif verb == render.CB_DELETE:
        await _confirm(context, chat_id, message_id, arg, Dialog.delete)
    elif verb == render.CB_DELETE_OK:
        await _delete(context, chat_id, message_id, arg)
    elif verb == render.CB_RESET:  # confirm only — GET to label, no lifecycle call
        await _confirm(context, chat_id, message_id, arg, Dialog.reset)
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
        await _confirm(context, chat_id, message_id, arg, Dialog.restart)
    elif verb == render.CB_RESTART_OK:
        await _lifecycle(context, chat_id, message_id, arg, controller.restart_environment)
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
    # Any other menu arg names no screen: nothing to do (already acked).


async def _show_home(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int | None = None
) -> None:
    """The Home hub — what the action bar's third slot and the four top-level screens' ``« Back``
    (``m:home``) both land on. No frame repaints it."""
    await _show(context, chat_id, message_id, HOME, render.home())


# --- env list / detail / lifecycle ------------------------------------------------------


async def _show_env_list(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int | None = None,
    view: render.EnvList = render.EnvList.active,
    *,
    banner: str | None = None,
) -> None:
    """Render the ``view`` env list, live so every later frame repaints it in place."""
    fleet = await _controller(context).list_environments()
    rendered = render.env_list(fleet.items, fleet.unprojectable, view=view)
    await _show(context, chat_id, message_id, EnvListView(view), rendered, banner=banner)


async def _render_card(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int | None,
    env: Environment,
    *,
    origin: render.EnvList | None = None,
) -> None:
    """Render ``env``'s card onto ``message_id`` (fresh without one), its « Back returning to
    ``origin`` — or, for ``None``, to the list the screen of the env already there came from
    (:meth:`~kubecoder_bot.state.BotState.origin`)."""
    if origin is None:
        origin = (
            render.EnvList.active
            if message_id is None
            else _state(context).origin(chat_id, message_id, env.env_id)
        )
    card = render.env_detail(env, origin=origin)
    await _show(context, chat_id, message_id, EnvView(env.env_id, origin, EnvScreen.card), card)


async def _show_env(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    env_id: str,
    origin: render.EnvList | None = None,
) -> None:
    env = await _controller(context).get_environment(env_id)
    await _render_card(context, chat_id, message_id, env, origin=origin)


# The lifecycle confirm dialogs, by the dialog each is.
_CONFIRMS = {
    Dialog.stop: render.stop_confirm,
    Dialog.kill: render.kill_confirm,
    Dialog.delete: render.delete_confirm,
    Dialog.reset: render.reset_confirm,
    Dialog.restart: render.restart_confirm,
}


async def _confirm(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str, dialog: Dialog
) -> None:
    """Render a lifecycle confirm dialog (stop/kill/delete/reset/restart) in place. The confirm
    body holds the env's display label, so the handler GETs the env first to resolve it and passes
    the label into the (pure) render function (A2). A GET failure raises ``ControllerError``, which
    the outer ``on_callback`` renders inline via ``_refuse`` — no confirm is shown."""
    env = await _controller(context).get_environment(env_id)
    confirm = _CONFIRMS[dialog](env_id, render.display_label(env))
    origin = _state(context).origin(chat_id, message_id, env_id)
    view = EnvView(env_id, origin, EnvScreen.dialog, dialog=dialog)
    await _show(context, chat_id, message_id, view, confirm)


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
        # Backed out as the ``gone`` frame backs a departed env's screens out: onto the env list
        # its card came from.
        origin = _state(context).origin(chat_id, message_id, env_id)
        await _show_env_list(context, chat_id, message_id, origin)
        return
    await _render_card(context, chat_id, message_id, env)


# --- code-tunnel ------------------------------------------------------------------------


async def _tunnel(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    """Tap "Start tunnel" → start the tunnel, then GET the env and re-render the detail in
    place (mirroring the lifecycle op → GET → render flow, since ``start_tunnel`` returns a
    ``TunnelStatus``, not an ``Environment``). On ``login_required`` the detail still shows
    "Start tunnel" (the tunnel isn't active yet), and the live device-login info goes to the
    alerts chats as an alert of its own (BT-04): the login is one-time and shared across all
    envs, so it is no part of the card."""
    controller = _controller(context)
    status = await controller.start_tunnel(env_id)
    env = await controller.get_environment(env_id)
    await _render_card(context, chat_id, message_id, env)
    if status.state == TunnelState.login_required:
        alert_chat_ids = context.bot_data[_SETTINGS].alert_chat_ids
        await send_alert(context.bot, alert_chat_ids, render.tunnel_login_message(status))


# --- sessions ---------------------------------------------------------------------------


async def _sessions(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    """Open the Sessions list — one row per session, each opening that session's detail — edited
    into the env card's message; a pushed session set repaints it under the operator
    (:mod:`kubecoder_bot.events`).

    The rows come from the set the stream pushed, not from a call: an op that just started or
    stopped a session lands the operator on this list, and the session it moved appears when its
    frame does. They are its **interactive** rows alone — the headless ones sit behind the
    ``Headless (n)`` control on :func:`_sessions_headless` (#724)."""
    sessions = _session_sets(context).sessions(env_id)
    rendered = render_sessions(context.chat_data, message_id, env_id, sessions)
    await _show_env_screen(context, chat_id, message_id, env_id, EnvScreen.sessions, rendered)


async def _sessions_headless(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    """Open the Headless screen — the sessions the Sessions list leaves out (#724), one tappable
    row each. The same shape as :func:`_sessions` one screen across: a pushed set repaints it here,
    with rows indexing the list THIS render stashed.

    Reached by an env-id-inline verb like the list itself, so it needs no stash of its own to
    recover the env — it is an entry point, not a row tap."""
    sessions = _session_sets(context).sessions(env_id)
    rendered = render_headless(context.chat_data, message_id, env_id, sessions)
    await _show_env_screen(context, chat_id, message_id, env_id, EnvScreen.headless, rendered)


async def _show_env_screen(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    env_id: str,
    screen: EnvScreen,
    rendered: render.RenderedMessage,
    *,
    ref: str = "",
    session: str = "",
    dialog: Dialog | None = None,
) -> None:
    """Write a screen of ``env_id`` reached from its card, carrying on the list that card came
    from."""
    origin = _state(context).origin(chat_id, message_id, env_id)
    view = EnvView(env_id, origin, screen, ref=ref, session=session, dialog=dialog)
    await _show(context, chat_id, message_id, view, rendered)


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


async def _expired(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int) -> None:
    """A tap whose stash token missed acts on nothing: the env list renders under the expired
    banner."""
    await _show_env_list(context, chat_id, message_id, banner=render.view_expired())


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
    picker = render.launch_cwd_picker(env_id, cwds)
    await _show_env_screen(
        context, chat_id, message_id, env_id, EnvScreen.dialog, picker, dialog=Dialog.launch
    )


async def _launch_picker(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, env_id: str
) -> None:
    """Render the launch-folder picker again from the candidates ``message_id``'s slot holds,
    starting nothing; a slot gone renders the Sessions list its « Back leads to."""
    slot = screen_token(message_id, render.envtok(env_id))
    stashed = stash_get(context.chat_data, CWD_CANDIDATES, slot)
    if stashed is None:
        await _sessions(context, chat_id, message_id, env_id)
        return
    picker = render.launch_cwd_picker(env_id, stashed[1])
    await _show_env_screen(
        context, chat_id, message_id, env_id, EnvScreen.dialog, picker, dialog=Dialog.launch
    )


async def _session_start_cwd(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    token: str,
    idx_str: str,
) -> None:
    """Tap a launch folder → start a new session **with that cwd**, then land back on the Sessions
    list. Resolves ``(env_id, cwds)`` from the token-keyed stash: a token **miss** (stale /
    evicted / post-restart) can't recover the env id, so it degrades to the env list and starts
    nothing (D146); a token **hit** whose index is out of range (candidates shrank) re-opens the
    picker for **that** env via ``_session_start`` (which self-corrects to a direct cwd-less start
    if discovery now returns nothing)."""
    stashed = stash_get(context.chat_data, CWD_CANDIDATES, screen_token(message_id, token))
    if stashed is None:  # token miss → non-env-specific recovery, never an action
        await _expired(context, chat_id, message_id)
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
    # The picker has done its job — drop this token's cwd stash (mirrors the create popping its
    # candidate stash at conversation END). Only on the success path: the misses above re-render
    # (recovery / re-fetch), so nothing stale lingers.
    stash = context.chat_data.get(CWD_CANDIDATES)
    if isinstance(stash, dict):
        stash.pop(screen_token(message_id, token), None)
    await _sessions(context, chat_id, message_id, env_id)


def _shows_session(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, name: str
) -> bool:
    """Whether the tapped message can still be showing session ``name``'s detail or stop confirm.
    Only the live message is known: once its session left the set a repaint backs it out onto the
    list, re-stashing the slot the screen's controls index, so a tap in flight across that repaint
    would otherwise resolve its row into the list put in its place."""
    live = _state(context).live(chat_id)
    if live is None or live.message_id != message_id:
        return True
    view = live.view
    return isinstance(view, EnvView) and view.screen is EnvScreen.session and view.session == name


def _session_ref(
    context: ContextTypes.DEFAULT_TYPE, message_id: int, token: str, ref: str
) -> tuple[str, SessionView | None] | None:
    """Resolve a session tap's ``(env_id, session)`` off the token-keyed session stash — the single
    resolver behind every ``<envtok>:<ref>`` session verb (detail, confirm, op). ``None`` on a
    token **miss** (→ :func:`_expired`); ``(env_id, None)`` on a **hit** whose index is out of
    range (the list shrank → re-render that env's screen). The session comes from the stash —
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
        await _expired(context, chat_id, message_id)
        return
    env_id, session = resolved
    if session is None:
        await _session_screen(context, chat_id, message_id, env_id, ref)
        return
    detail = render.session_detail(env_id, ref, session, now=datetime.now(UTC))
    await _show_env_screen(
        context,
        chat_id,
        message_id,
        env_id,
        EnvScreen.session,
        detail,
        ref=ref,
        session=session.name,
    )


async def _session_confirm(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    token: str,
    ref: str,
    render_fn,
) -> None:
    """Render a session stop confirm in place (no controller call). Resolves the session off
    the token-keyed stash: a token miss recovers (:func:`_expired`); a hit whose session is gone
    re-renders the screen the row came from; otherwise the confirm names the exact session and
    re-uses the same ``<envtok>:<ref>`` addressing so the affirmative resolves the item the
    operator saw (D146) and its « Back returns to that row's detail."""
    resolved = _session_ref(context, message_id, token, ref)
    if resolved is None:
        await _expired(context, chat_id, message_id)
        return
    env_id, session = resolved
    # Env known but the session is gone (list shrank, or its screen backed out) → its list again.
    if session is None or not _shows_session(context, chat_id, message_id, session.name):
        await _session_screen(context, chat_id, message_id, env_id, ref)
        return
    confirm = render_fn(env_id, ref, session.name)
    await _show_env_screen(
        context,
        chat_id,
        message_id,
        env_id,
        EnvScreen.session,
        confirm,
        ref=ref,
        session=session.name,
        dialog=Dialog.session_stop,
    )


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
        await _expired(context, chat_id, message_id)
        return
    env_id, session = resolved
    if session is None or not _shows_session(context, chat_id, message_id, session.name):
        await _session_screen(context, chat_id, message_id, env_id, ref)
        return
    await action(env_id, session.name)
    await _session_screen(context, chat_id, message_id, env_id, ref)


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
    await _show(context, chat_id, message_id, CAPACITY, render.capacity_view(cap, labels))


# --- timers (per-project scheduled prompts, 228) ----------------------------------------
#
# Every Timers screen renders what the bot holds off the fleet stream's timer channel — the bot
# never lists timers — and a pushed change repaints it in place (:mod:`kubecoder_bot.events`). A
# row addresses its timer by index into the list that message rendered (D146 form 3); every
# control past the row carries that address on. A tap that no longer
# resolves — its list re-rendered or lost with a restart, or its timer gone — lands on the list as
# it now stands and acts on nothing.


async def _show_timers(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int) -> None:
    """Open the Timers list — every project's timers, as the bot holds them — in place; each pushed
    timer change repaints it, and the render stashes the rows it lists."""
    now = datetime.now(UTC)
    rendered = render_timer_list(context.chat_data, message_id, _timers(context).timers(), now=now)
    await _show(context, chat_id, message_id, TimersView(TimerScreen.listing), rendered)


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
    """Tap a Timers row → that timer's detail in place; the timer's own frames repaint it. The one
    controller call is the fleet, for the display labels of the environments the timer's records
    name (``_show_capacity``'s lookup); the timer is resolved after it, so a frame landing during
    the call is not rendered over."""
    fleet = await _controller(context).list_environments()
    labels = {env.env_id: render.display_label(env) for env in fleet.items}
    timer = _timer_ref(context, message_id, token, idx_str)
    if timer is None:
        await _show_timers(context, chat_id, message_id)
        return
    view = TimersView(TimerScreen.detail, timer.timer_id, token, idx_str)
    detail = render.timer_detail(
        timer, token=token, index=idx_str, labels=labels, now=datetime.now(UTC)
    )
    await _show(context, chat_id, message_id, view, detail)


async def _timer_delete_confirm(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, token: str, idx_str: str
) -> None:
    """Render the delete confirm in place (no controller call), naming the exact timer and carrying
    its row address on. No frame repaints it; the timer departing backs it out to the list."""
    timer = _timer_ref(context, message_id, token, idx_str)
    if timer is None:
        await _show_timers(context, chat_id, message_id)
        return
    view = TimersView(TimerScreen.confirm, timer.timer_id, token, idx_str)
    confirm = render.timer_delete_confirm(timer, token=token, index=idx_str)
    await _show(context, chat_id, message_id, view, confirm)


async def _timer_delete(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, token: str, idx_str: str
) -> None:
    """The confirmed Delete: delete the exact timer, then land on the list. It re-lists nothing —
    the deleted timer leaves the list when its ``timer-gone`` frame arrives. A refusal re-renders
    the confirm under it (:func:`_refuse`)."""
    timer = _timer_ref(context, message_id, token, idx_str)
    if timer is not None:
        await _controller(context).delete_timer(timer.timer_id)
    await _show_timers(context, chat_id, message_id)


async def _timer_run(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, token: str, idx_str: str
) -> None:
    """Run now: start an extra run of the exact timer and leave the detail where it is — the tapped
    message is made live as that detail without a write (the live message it replaces is deleted),
    and the run's frames repaint it. A run already in flight is the controller's ``409``, which
    re-renders the detail under the refusal (:func:`_refuse`)."""
    timer = _timer_ref(context, message_id, token, idx_str)
    if timer is None:
        await _show_timers(context, chat_id, message_id)
        return
    view = TimersView(TimerScreen.detail, timer.timer_id, token, idx_str)
    live = _state(context).live(chat_id)
    shown = live.rendered if live is not None and live.message_id == message_id else None
    await _make_live(context, chat_id, message_id, view, shown)
    await _controller(context).run_timer(timer.timer_id)


# --- clients (the named holders of a surface-① credential, 187) --------------------------


def _stash_clients(context: ContextTypes.DEFAULT_TYPE, clients: list[ClientItem]) -> str:
    """Stash the clients list under a FRESH generation token, REPLACING any earlier one, and return
    the token the render addresses its rows with. Wholesale replacement (the create picker's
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
    view = ClientsView(ClientScreen.listing)
    await _show(context, chat_id, message_id, view, render.clients_view(clients, token=token))


def _client_ref(context: ContextTypes.DEFAULT_TYPE, token: str, idx_str: str) -> ClientItem | None:
    """Resolve a client tap off the generation-keyed stash — the single resolver behind every
    ``<gentoken>:<index>`` client verb (detail, confirm, revoke). ``None`` on a token **miss**
    (superseded generation / bot restart) and on an out-of-range index alike: unlike the env
    stashes there is no env to degrade *within*, so both recover to the env list
    (:func:`_expired`) and act on nothing. The bounds check is explicit (``0 <= i < len``), never a
    bare ``IndexError``: Python wraps a negative index to the last element, so a
    never-legitimately-emitted ``-1`` would otherwise revoke the last client in the list instead of
    degrading."""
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
        await _expired(context, chat_id, message_id)
        return
    view = ClientsView(ClientScreen.detail, token, idx_str)
    await _show(context, chat_id, message_id, view, render.client_detail(token, idx_str, client))


async def _client_revoke_confirm(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, token: str, idx_str: str
) -> None:
    """Render the revoke confirm in place (no controller call), naming the exact client off the
    stash and carrying the same addressing forward so the affirmative resolves the row the operator
    saw. Only a minted client's detail offers the control that reaches here."""
    client = _client_ref(context, token, idx_str)
    if client is None:
        await _expired(context, chat_id, message_id)
        return
    confirm = render.client_revoke_confirm(token, idx_str, client.name)
    view = ClientsView(ClientScreen.confirm, token, idx_str)
    await _show(context, chat_id, message_id, view, confirm)


async def _client_revoke(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, token: str, idx_str: str
) -> None:
    """The confirmed Revoke: resolve the exact client off the stash, revoke its credential by name,
    then re-render the list from a fresh fetch — the revoked client is gone from it, so the list is
    the screen the operator lands on. A refusal (404 gone, 409 chart-provisioned) re-renders the
    confirm under it (:func:`_refuse`)."""
    client = _client_ref(context, token, idx_str)
    if client is None:
        await _expired(context, chat_id, message_id)
        return
    await _controller(context).revoke_client(client.name)
    await _show_clients(context, chat_id, message_id)


# --- last-resort error handler (R1) -----------------------------------------------------


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Last-resort net (R1): PTB routes any exception a handler let escape to here — anything the
    typed ``ControllerError`` catches missed (a transport slip on a non-guarded path, a bug). The
    generic "something went wrong" banner goes above the view the operator acted from
    — onto the alert itself for a tap on an alert's button — so a failed action never leaves the
    operator with a dismissed spinner and only a pod-log traceback. Best-effort: a failure writing
    the banner is swallowed so PTB's error machinery never loops back into this handler."""
    logger.error("unhandled error while processing an update", exc_info=context.error)
    if not isinstance(update, Update) or update.effective_chat is None:
        return
    query = update.callback_query
    try:
        if query is not None and _ALERT_BUTTON.match(query.data or ""):
            await _banner_alert(context, query.message, render.something_went_wrong())
        else:
            await _holding_chat(_error_banner)(update, context)
    except Exception:  # noqa: BLE001 — the last-resort banner is best-effort; never re-raise
        logger.warning("failed to write the last-resort error banner", exc_info=True)


async def _error_banner(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _banner(update, context, render.something_went_wrong())


# --- registration -----------------------------------------------------------------------


def register_handlers(application) -> None:
    """Wire the handler topology onto ``application`` (see the module docstring). Every UI handler
    is registered holding its chat's lock (:func:`_holding_chat`); the gate and the alert buttons
    are not, since neither writes a live message."""
    application.add_handler(TypeHandler(Update, auth_gate), group=-2)
    application.add_handler(CallbackQueryHandler(alert_button, pattern=_ALERT_BUTTON), group=-1)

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
                CallbackQueryHandler(_holding_chat(create_entry), pattern="^m:create$"),
                # The action-bar Create tap enters the create from idle and, under allow_reentry,
                # re-enters it mid-create AND ends-and-enters it mid-rename (BT-02/BT-05). An edit
                # of an earlier Create is not a tap.
                MessageHandler(
                    _SENT & filters.Regex(f"^{ACTION_CREATE}$"), _holding_chat(create_entry)
                ),
                # The Rename tap opens the free-text capture (→ AWAITING_NAME).
                CallbackQueryHandler(_holding_chat(rename_entry), pattern="^ren:"),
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
                        _holding_chat(search_repos),
                    ),
                    CallbackQueryHandler(_holding_chat(confirm_create), pattern="^rok:"),
                    CallbackQueryHandler(_holding_chat(confirm_back), pattern="^rbk:"),
                    CallbackQueryHandler(_holding_chat(pick_repo), pattern="^r:"),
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
                        _holding_chat(rename_capture),
                    ),
                    CallbackQueryHandler(_holding_chat(rename_clear), pattern="^renclr:"),
                    # The prompt's « Back carries cb(CB_ENV, env_id); the conversation catches it so
                    # it ENDs cleanly (drops the stash) instead of leaking past into on_callback.
                    CallbackQueryHandler(_holding_chat(rename_cancel), pattern="^e:"),
                ],
            },
            fallbacks=[
                # Envs/Home mid-workflow abandon the create/rename and run the hub action. Only
                # the hub labels here — a Create tap is an entry_point (reentry), never a fallback.
                MessageHandler(
                    _OPERATOR_TYPED & filters.Regex(_HUB_LABELS_RE),
                    _holding_chat(action_hub_abandon),
                ),
                # These three match everything of their kind, so they are LAST — PTB takes the
                # first matching fallback, and the hub labels above keep their own behaviour. A
                # button the live state does not own ends the flow and does what it says (R5's
                # navigation rule); a command other than /start ends nothing.
                MessageHandler(_SENT & filters.COMMAND, _holding_chat(workflow_command)),
                CallbackQueryHandler(_holding_chat(workflow_abandon_callback)),
                # Every message the routes above declined — a non-text message, a forward —
                # re-sends the live view, and the flow keeps waiting. An edit matches no route.
                MessageHandler(_SENT, _holding_chat(resend_view)),
            ],
            allow_reentry=True,
            per_message=False,
            name="rename_create",
        )
    application.add_handler(conversation)
    application.add_handler(CommandHandler("start", _holding_chat(start), filters=_SENT))
    # The idle action-bar hub taps (Envs/Home) — registered before the catch-all so the labels
    # route to their hub action. Create from idle is the conversation entry_point above.
    application.add_handler(
        MessageHandler(_SENT & filters.Regex(_HUB_LABELS_RE), _holding_chat(action_hub))
    )
    application.add_handler(CallbackQueryHandler(_holding_chat(on_callback)))
    # Everything else sent while idle — an unknown command (a bare "/" included), stray text, a
    # non-text message — re-sends the live view.
    application.add_handler(MessageHandler(_SENT, _holding_chat(resend_view)))
    # Last-resort net (R1): anything a handler let escape (a transport slip on a non-guarded path,
    # a bug) sets an operator-visible "something went wrong" banner instead of dying silently.
    application.add_error_handler(on_error)
