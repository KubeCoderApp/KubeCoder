from __future__ import annotations

import asyncio
import json

import httpx

from kubecoder_bot.telegram import Button, TelegramClient, TelegramError


def _client(handler) -> TelegramClient:
    transport = httpx.MockTransport(handler)
    return TelegramClient(
        httpx.AsyncClient(transport=transport), "TOKEN", api_base="https://tg.test"
    )


def test_send_message_posts_html_and_returns_message_id() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 777}})

    mid = asyncio.run(_client(handler).send_message(42, "<b>hi</b>"))

    assert mid == 777
    assert seen["url"] == "https://tg.test/botTOKEN/sendMessage"
    assert seen["body"]["chat_id"] == 42
    assert seen["body"]["parse_mode"] == "HTML"
    assert seen["body"]["disable_web_page_preview"] is True
    assert "reply_markup" not in seen["body"]  # no buttons → no markup


def test_send_message_serialises_inline_keyboard() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    buttons = [[Button("Create", "m:create"), Button("List", "m:ls")]]
    asyncio.run(_client(handler).send_message(1, "menu", buttons))

    kb = seen["body"]["reply_markup"]["inline_keyboard"]
    assert kb == [[
        {"text": "Create", "callback_data": "m:create"},
        {"text": "List", "callback_data": "m:ls"},
    ]]


def test_edit_always_sends_reply_markup_to_clear_buttons() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True, "result": {}})

    asyncio.run(_client(handler).edit_message_text(1, 2, "done", buttons=None))
    assert seen["body"]["reply_markup"] == {"inline_keyboard": []}


def test_edit_swallows_not_modified() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ok": False,
                "description": "Bad Request: message is not modified",
            },
        )

    # must not raise
    asyncio.run(_client(handler).edit_message_text(1, 2, "same text"))


def test_other_api_error_raises() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": False, "description": "chat not found"})

    try:
        asyncio.run(_client(handler).send_message(1, "hi"))
        raise AssertionError("expected TelegramError")
    except TelegramError as exc:
        assert "chat not found" in str(exc)


def test_get_updates_passes_offset_and_timeout() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True, "result": [{"update_id": 5}]})

    updates = asyncio.run(_client(handler).get_updates(offset=10, timeout=3))
    assert updates == [{"update_id": 5}]
    assert seen["body"] == {"timeout": 3, "offset": 10}
