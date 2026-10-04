# Code style

The mechanical conventions for `bot/src/kubecoder_bot/`. Ruff is configured once at the workspace root
and applies here unchanged.

## Ruff

- `target-version = "py313"`, `line-length = 100`.
- Lint select: `E`, `W`, `F`, `I`, `B`, `C4`, `UP` — pycodestyle, pyflakes, isort, bugbear,
  comprehensions, pyupgrade.
- isort treats `kubecoder_contracts`, `kubecoder_controller`, `kubecoder_bot` and `kubecoder_mcp` as
  first-party, so this app, its siblings and the contracts package form a third import group below
  third-party (`httpx`, `telegram`, `fastapi`, `pydantic`).
- A `[tool.ruff.format]` section at defaults: `ruff format` owns wrapping and layout (D240).
- `uv run ruff check .` and `uv run ruff format --check .` must both be clean before committing.

## Typing

- Every module opens with `from __future__ import annotations`; write modern hints (`str | None`,
  `list[...]`, `dict[...]`) unconditionally.
- Public functions and dataclass fields are fully annotated. `Settings` and `RenderedMessage` are
  `@dataclass(frozen=True)`; `BotContext` is a mutable `@dataclass`.
- Handlers follow PTB's signature exactly:
  `async def name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None | int`, where the `int`
  is a `ConversationHandler` state.

## Async

Everything touching Telegram, the controller or httpx is `async`. There is exactly one outbound
Telegram module (`messaging.py`: send or edit, delete, alert) and one controller path
(`ControllerClient`) — do not add a second of either.

## Error handling

- A controller non-2xx or transport failure becomes a `ControllerError` carrying a parsed `Problem`;
  handlers catch it and set the refusal as a banner on the view through `_refuse` rather than
  letting it escape.
- A blanket `except Exception` is used **only** at the edges where one failure must not sink the whole
  operation: the per-chat loop in `messaging.send_alert`, the stream repaint's render and its edit (a
  bad render or a failed edit must not end the chat's repaints), the fleet subscriber's per-connect
  catch (a failed seed or a bad frame must not end the subscription), the controller client's parse
  of an error body that is not a problem, the cosmetic startup chrome calls, the best-effort
  callback-query ack, the typing chat action, and the last-resort error handler's own banner. Each
  such site carries a `# noqa: BLE001` with a one-line reason. Do not add one anywhere else.
- `send_or_edit` swallows Telegram's benign "message is not modified" `BadRequest` and re-raises
  everything else.

## Logging hygiene

- **Never log anything that embeds the Telegram bot token.** `main.py` pins the `httpx` logger to
  `WARNING` precisely because httpx logs every request URL at INFO and PTB's Telegram URLs embed the
  token (`…/bot<TOKEN>/getUpdates`). Preserve that line; a new HTTP client or a log-level change must
  not let a token-bearing URL reach the pod log.
- Startup logging reports the token as `"set"` or `"MISSING"`, never the value.
- Use a module-level `logger = logging.getLogger(__name__)`. Log operational facts — polling started,
  the fleet subscription connecting or reconnecting, a per-chat post failure — not secrets or
  payloads.

## Comments

Module docstrings explain *why* a module is shaped the way it is and cite the governing decision or
requirement; match that style. Inline comments are for non-obvious intent — the `per_message=False`
warning suppression, the subscribe-then-seed ordering in `stream.py`, the explicit `0 <= i < len`
bounds checks.
Delete replaced code rather than commenting it out.
