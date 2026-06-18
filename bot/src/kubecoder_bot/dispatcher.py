"""The bot's brain-free orchestration: turn Telegram updates into surface ① calls, and
surface ② events into Telegram messages.

It owns no env state — every decision either reads from the controller or edits a
remembered message (D017/D024/D040). Two entry points:

- :meth:`handle_update` — a Telegram update (a typed message or a button tap), after an
  allow-list + DM-only auth check (R5). Commands are parameterless; tapping replies with
  more buttons. Synchronous controller refusals (admission/namespace/validation) render
  inline (R6).
- :meth:`handle_event` — a surface ② lifecycle event; edits the env's tracked message in
  place, or posts a fresh one to the allow-listed chats if the env isn't tracked yet (R4).
"""

from __future__ import annotations

import logging

from kubecoder_contracts import EnvironmentDeletedData, EventEnvelope, EventType

from . import render
from .config import Settings
from .controller_client import ControllerClient, ControllerError
from .render import RenderedMessage, esc
from .state import BotState
from .telegram import Button, TelegramClient

logger = logging.getLogger(__name__)

# Surface ② event → the header line prepended to the env detail (deleted is special-cased).
_EVENT_HEADER = {
    EventType.provisioning: "🛠️ Creating…",
    EventType.ready: "✅ <b>Ready</b>",
    EventType.started: "▶️ <b>Resumed</b>",
    EventType.stopped: "⏸️ <b>Stopped</b>",
    EventType.error: "❌ <b>Failed</b>",
}

BOT_COMMANDS = [
    ("create", "New environment"),
    ("ls", "List environments"),
    ("capacity", "Node capacity"),
    ("help", "Show the menu"),
    ("start", "Show the menu"),
]


class Dispatcher:
    def __init__(
        self,
        settings: Settings,
        telegram: TelegramClient,
        controller: ControllerClient,
        state: BotState,
    ) -> None:
        self.settings = settings
        self.telegram = telegram
        self.controller = controller
        self.state = state

    # --- auth --------------------------------------------------------------------------

    def _authorized(self, chat: dict | None) -> bool:
        """DM-only (R5): a private chat whose id is allow-listed. Everyone else ignored."""
        if not chat or chat.get("type") != "private":
            return False
        return chat.get("id") in self.settings.allowed_chat_ids

    # --- entry points ------------------------------------------------------------------

    async def handle_update(self, update: dict) -> None:
        if "callback_query" in update:
            await self._handle_callback(update["callback_query"])
        elif "message" in update:
            await self._handle_message(update["message"])
        # edited_message / channel_post / group messages etc. are ignored.

    async def handle_event(self, envelope: EventEnvelope) -> None:
        if envelope.type == EventType.deleted:
            data = envelope.data
            repo = data.repo if isinstance(data, EnvironmentDeletedData) else ""
            text = f"🗑️ <b>Deleted</b> {esc(envelope.env_id)}"
            if repo:
                text += f"\n{esc(repo)}"
            await self._render_event(envelope.env_id, RenderedMessage(text), broadcast=False)
            self.state.untrack_env(envelope.env_id)
            return
        env = envelope.data  # full Environment snapshot for every non-deleted event
        rendered = render.env_detail(env, header=_EVENT_HEADER.get(envelope.type))  # type: ignore[arg-type]
        await self._render_event(envelope.env_id, rendered, broadcast=True)

    async def reconcile(self) -> None:
        """Startup reconcile (R7/D024): pull current state so we're consistent after any
        downtime. We don't broadcast it (that would be noise) — it primes nothing visible,
        and on-demand ``/ls`` + subsequent events render the live picture."""
        try:
            envs = await self.controller.list_environments()
            logger.info("reconciled %d environment(s) from the controller", len(envs))
        except Exception:  # noqa: BLE001 — controller may not be up yet; the poll path retries
            logger.warning("startup reconcile failed (controller unreachable?)", exc_info=True)

    # --- Telegram messages -------------------------------------------------------------

    async def _handle_message(self, message: dict) -> None:
        chat = message.get("chat") or {}
        if not self._authorized(chat):
            return
        chat_id = int(chat["id"])
        text = (message.get("text") or "").strip()
        if not text:
            return
        if text.startswith("/"):
            await self._handle_command(chat_id, text)
        elif self.state.is_awaiting_repo(chat_id):
            await self._search_repos(chat_id, text)
        else:
            await self._send_intro(chat_id)  # any idle message re-dumps the intro (R1)

    async def _handle_command(self, chat_id: int, text: str) -> None:
        parts = text[1:].split(maxsplit=1)  # "/create foo" → ["create", "foo"]; "/" → []
        cmd = parts[0].split("@")[0].lower() if parts else ""  # strip @botname for group-style
        if cmd == "create":
            await self._begin_create(chat_id)
        elif cmd == "ls":
            await self._show_env_list(chat_id)
        elif cmd == "capacity":
            await self._show_capacity(chat_id)
        else:  # /start, /help, and anything unknown → drop the workflow, show the intro
            self.state.reset_workflow(chat_id)
            await self._send_intro(chat_id)

    # --- button taps -------------------------------------------------------------------

    async def _handle_callback(self, query: dict) -> None:
        message = query.get("message") or {}
        chat = message.get("chat") or {}
        if not self._authorized(chat):
            return
        chat_id = int(chat["id"])
        message_id = int(message["message_id"])
        data = query.get("data") or ""
        # Ack the tap first so Telegram drops the client-side spinner regardless of outcome.
        await self._safe_answer(query["id"])
        verb, _, arg = data.partition(":")
        try:
            await self._dispatch_callback(chat_id, message_id, verb, arg)
        except ControllerError as exc:
            await self._show_refusal(chat_id, exc)

    async def _dispatch_callback(
        self, chat_id: int, message_id: int, verb: str, arg: str
    ) -> None:
        if verb == render.CB_MENU:
            await self._menu(chat_id, message_id, arg)
        elif verb == render.CB_REPO:
            await self._pick_repo(chat_id, message_id, arg)
        elif verb == render.CB_ENV:
            await self._show_env(chat_id, message_id, arg)
        elif verb == render.CB_STOP:
            await self._lifecycle(chat_id, message_id, arg, self.controller.stop_environment)
        elif verb == render.CB_START:
            await self._lifecycle(chat_id, message_id, arg, self.controller.start_environment)
        elif verb == render.CB_DELETE:
            await self._show(chat_id, render.delete_confirm(arg), message_id)
        elif verb == render.CB_DELETE_OK:
            await self._delete(chat_id, message_id, arg)
        elif verb == render.CB_TUNNEL:
            await self._tunnel(chat_id, message_id, arg, start=True)
        elif verb == render.CB_TUNNEL_CHECK:
            await self._tunnel(chat_id, message_id, arg, start=False)
        elif verb == render.CB_TUNNEL_STOP:
            await self._tunnel_stop(chat_id, message_id, arg)
        # render.CB_NOP / unknown verbs: nothing to do.

    async def _menu(self, chat_id: int, message_id: int, arg: str) -> None:
        if arg == "create":
            await self._begin_create(chat_id, message_id)
        elif arg == "ls":
            await self._show_env_list(chat_id, message_id)
        elif arg == "cap":
            await self._show_capacity(chat_id, message_id)
        else:  # "help"
            self.state.reset_workflow(chat_id)
            await self._show(chat_id, render.intro(), message_id)

    # --- /create workflow --------------------------------------------------------------

    async def _begin_create(self, chat_id: int, message_id: int | None = None) -> None:
        recents = await self.controller.recent_repos()
        self.state.begin_create(chat_id, recents)
        picker = render.repo_picker(recents, title="<b>Recent repos</b>")
        await self._show(chat_id, picker, message_id)

    async def _search_repos(self, chat_id: int, text: str) -> None:
        matches = await self.controller.search_repos(text)
        self.state.set_candidates(chat_id, matches)
        title = f"<b>Matches</b> for “{esc(text)}”"
        await self._show(chat_id, render.repo_picker(matches, title=title))

    async def _pick_repo(self, chat_id: int, message_id: int, arg: str) -> None:
        try:
            repo = self.state.candidate(chat_id, int(arg))
        except ValueError:
            repo = None
        if repo is None:  # candidate list lost (e.g. bot restart) → restart the workflow
            await self._begin_create(chat_id, message_id)
            return
        env = await self.controller.create_environment(repo.repo)
        self.state.reset_workflow(chat_id)
        self.state.track_message(env.env_id, chat_id, message_id)
        await self._show(chat_id, render.env_detail(env, header="🛠️ Creating…"), message_id)

    # --- env list / detail / lifecycle -------------------------------------------------

    async def _show_env_list(self, chat_id: int, message_id: int | None = None) -> None:
        envs = await self.controller.list_environments()
        await self._show(chat_id, render.env_list(envs), message_id)

    async def _show_env(self, chat_id: int, message_id: int, env_id: str) -> None:
        env = await self.controller.get_environment(env_id)
        self.state.track_message(env_id, chat_id, message_id)
        await self._show(chat_id, render.env_detail(env), message_id)

    async def _lifecycle(self, chat_id: int, message_id: int, env_id: str, action) -> None:
        env = await action(env_id)
        self.state.track_message(env_id, chat_id, message_id)
        await self._show(chat_id, render.env_detail(env), message_id)

    async def _delete(self, chat_id: int, message_id: int, env_id: str) -> None:
        env = await self.controller.delete_environment(env_id)
        if env is None:  # already gone — the controller treats 404-on-delete as success
            self.state.untrack_env(env_id)
            await self._show(
                chat_id,
                RenderedMessage(
                    f"🗑️ <b>Deleted</b> {esc(env_id)}",
                    [[Button("⬅️ Back", render.cb(render.CB_MENU, "ls"))]],
                ),
                message_id,
            )
            return
        self.state.track_message(env_id, chat_id, message_id)
        await self._show(chat_id, render.env_detail(env, header="🗑️ Deleting…"), message_id)

    # --- code-tunnel -------------------------------------------------------------------

    async def _tunnel(self, chat_id: int, message_id: int, env_id: str, *, start: bool) -> None:
        status = (
            await self.controller.start_tunnel(env_id)
            if start
            else await self.controller.get_tunnel(env_id)
        )
        await self._show(chat_id, render.tunnel_message(env_id, status), message_id)

    async def _tunnel_stop(self, chat_id: int, message_id: int, env_id: str) -> None:
        await self.controller.stop_tunnel(env_id)
        env = await self.controller.get_environment(env_id)
        self.state.track_message(env_id, chat_id, message_id)
        await self._show(chat_id, render.env_detail(env), message_id)

    # --- capacity ----------------------------------------------------------------------

    async def _show_capacity(self, chat_id: int, message_id: int | None = None) -> None:
        cap = await self.controller.capacity()
        await self._show(chat_id, render.capacity_view(cap), message_id)

    # --- low-level send/edit -----------------------------------------------------------

    async def _send_intro(self, chat_id: int) -> None:
        await self._show(chat_id, render.intro())

    async def _show(
        self, chat_id: int, rendered: RenderedMessage, message_id: int | None = None
    ) -> int:
        """Edit ``message_id`` in place when present (button-driven navigation), else post a
        new message (typed commands have no inline message to edit). Returns the message id."""
        if message_id is not None:
            await self.telegram.edit_message_text(
                chat_id, message_id, rendered.text, rendered.buttons
            )
            return message_id
        return await self.telegram.send_message(chat_id, rendered.text, rendered.buttons)

    async def _show_refusal(self, chat_id: int, exc: ControllerError) -> None:
        """R6: render a synchronous refusal inline, as a fresh message so the menu/detail it
        came from stays put (the operator can immediately retry from there)."""
        await self.telegram.send_message(chat_id, render.refusal(exc.problem))

    async def _safe_answer(self, query_id: str) -> None:
        try:
            await self.telegram.answer_callback_query(query_id)
        except Exception:  # noqa: BLE001 — a failed ack is cosmetic; never abort the handler
            logger.debug("answerCallbackQuery failed", exc_info=True)

    # --- event fan-out to Telegram -----------------------------------------------------

    async def _render_event(
        self, env_id: str, rendered: RenderedMessage, *, broadcast: bool
    ) -> None:
        targets = self.state.messages_for(env_id)
        if targets:
            for chat_id, message_id in targets:
                await self._edit_safe(chat_id, message_id, rendered)
        elif broadcast:
            # Env we've never rendered (created out-of-band, or seen post-restart): announce
            # it to every allow-listed chat and remember the message for future edits.
            for chat_id in self.settings.allowed_chat_ids:
                try:
                    mid = await self.telegram.send_message(
                        chat_id, rendered.text, rendered.buttons
                    )
                    self.state.track_message(env_id, chat_id, mid)
                except Exception:  # noqa: BLE001 — one chat failing must not block the rest
                    logger.warning("failed to post event to chat %s", chat_id, exc_info=True)

    async def _edit_safe(self, chat_id: int, message_id: int, rendered: RenderedMessage) -> None:
        try:
            await self.telegram.edit_message_text(
                chat_id, message_id, rendered.text, rendered.buttons
            )
        except Exception:  # noqa: BLE001 — message may be gone/old; reconcile handles drift
            logger.warning(
                "failed to edit message %s in chat %s", message_id, chat_id, exc_info=True
            )
