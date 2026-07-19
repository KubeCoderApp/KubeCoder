# Code style

Conventions are grounded in the actual bot code under `bot/src/kubecoder_bot/`. Ruff is
configured once at the workspace root (`/work/KubeCoder/pyproject.toml`) and applies here.

## Linting / formatting (ruff)

- `target-version = "py313"`, `line-length = 100`.
- Lint select: `E`, `W`, `F`, `I`, `B`, `C4`, `UP` (pycodestyle, pyflakes, isort, bugbear,
  comprehensions, pyupgrade).
- isort treats `kubecoder_bot`, `kubecoder_contracts`, `kubecoder_controller`,
  `kubecoder_worker` as first-party — keep the third import group (this app + siblings +
  contracts) separate from third-party (`httpx`, `telegram`, `fastapi`, `pydantic`).
- Run `uv run ruff check .` before committing.

## Type hints

- Every module starts with `from __future__ import annotations` (see every file in
  `src/kubecoder_bot/`); write modern hints (`str | None`, `list[...]`, `dict[...]`)
  unconditionally.
- Public functions and dataclass fields are fully annotated. `Settings`
  (`config.py`) and `RenderedMessage` (`render.py`) are `@dataclass(frozen=True)`;
  `BotContext` (`context.py`) is a mutable `@dataclass`.
- Handlers follow PTB's signature exactly: `async def name(update: Update, context:
  ContextTypes.DEFAULT_TYPE) -> None | int` (the `int` return is a `ConversationHandler`
  state). See `handlers.py`.

## Async

- Everything touching Telegram, the controller, or httpx is `async`. The single outbound
  Telegram path is `messaging.send_or_edit`; controller calls go through
  `ControllerClient` (`controller_client.py`). Don't add a second send path.

## Error handling

- Controller non-2xx → `ControllerError` carrying a parsed `Problem` (`controller_client.py`);
  handlers catch it and render the refusal inline via `_refuse` (`handlers.py`), they do not
  let it escape. A non-problem error body is synthesised into a `Problem` so rendering never
  crashes.
- A blanket `except Exception` is used **only** at the edges where one failure must not
  sink the whole operation — per-chat broadcast in `events.py`, the cosmetic startup chrome
  calls (`deleteMyCommands` / `setMyDescription` / `setMyShortDescription`), the startup
  reconcile in `context.py`/`app.py`, the best-effort callback-query ack (`_ack`, `handlers.py`),
  the typing chat action (`_send_typing`, `typing_indicator.py`), and the last-resort PTB error
  handler's send (`on_error`, `handlers.py`). Each such site carries a `# noqa: BLE001` with a
  one-line reason; do not add bare `except Exception` elsewhere.
- `send_or_edit` swallows Telegram's benign "message is not modified" `BadRequest` and
  re-raises everything else (`messaging.py`).

## Logging hygiene

- **Never log anything that embeds the Telegram bot token.** `main.py` pins the `httpx`
  logger to `WARNING` precisely because httpx logs every request URL at INFO and PTB's
  Telegram URLs embed the token (`…/bot<TOKEN>/getUpdates`). Preserve that line; if you add
  a new HTTP client or change log levels, make sure no token-bearing URL reaches the logs.
- Startup logging reports the token as `"set"` / `"MISSING"`, never the value (`main.py`).
- Use module-level `logger = logging.getLogger(__name__)`; log operational facts
  (reconcile counts, polling started, per-chat post failures), not secrets or payloads.

## Comments

- Module docstrings explain *why* the module is shaped the way it is and cite the governing
  decision/requirement (e.g. D017/D040, R4/R6) — match that style. Inline comments are
  reserved for non-obvious intent (the `per_message=False` warning suppression in
  `register_handlers`, the ack-fast ordering in the `/callbacks` sink).
- No tombstones: delete replaced code, don't comment it out.
