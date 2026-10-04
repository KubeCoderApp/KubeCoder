"""The fake Telegram every in-process suite runs against (conftest's ``RecordingRequest``) models
what each chat holds the way Telegram does: sends, edits and deletes, and the edits Telegram
refuses. The suites asserting what a chat holds lean on this."""

from __future__ import annotations

import pytest
from telegram.error import BadRequest

from kubecoder_bot import render
from kubecoder_bot.messaging import send_or_edit

from .conftest import CHAT_ID, MANUAL_URL, OTHER_CHAT_ID, drive


def test_a_chat_holds_what_was_sent_there_as_last_written(controller) -> None:
    async def body(d) -> None:
        first = await send_or_edit(d.app.bot, CHAT_ID, render.RenderedMessage("one"))
        await send_or_edit(d.app.bot, OTHER_CHAT_ID, render.RenderedMessage("elsewhere"))
        second = await send_or_edit(d.app.bot, CHAT_ID, render.RenderedMessage("two"))
        await send_or_edit(d.app.bot, CHAT_ID, render.RenderedMessage("one, edited"), first)

        assert {mid: held.text for mid, held in d.rec.held().items()} == {
            first: "one, edited",
            second: "two",
        }
        assert [held.text for held in d.rec.held(OTHER_CHAT_ID).values()] == ["elsewhere"]

    drive(controller, body)


def test_a_deleted_message_is_gone_and_can_be_neither_edited_nor_deleted(controller) -> None:
    async def body(d) -> None:
        sent = await send_or_edit(d.app.bot, CHAT_ID, render.RenderedMessage("one"))
        await d.app.bot.delete_message(CHAT_ID, sent)
        assert d.rec.held() == {}

        with pytest.raises(BadRequest, match="Message to edit not found"):
            await send_or_edit(d.app.bot, CHAT_ID, render.RenderedMessage("two"), sent)
        with pytest.raises(BadRequest, match="Message to delete not found"):
            await d.app.bot.delete_message(CHAT_ID, sent)

    drive(controller, body)


def test_a_message_sent_with_a_reply_keyboard_cannot_be_edited(controller) -> None:  # #301
    async def body(d) -> None:
        bar = await send_or_edit(d.app.bot, CHAT_ID, render.keyboard_carrier(MANUAL_URL))
        assert d.rec.held()[bar].reply_keyboard

        with pytest.raises(BadRequest, match="Message can't be edited"):
            await send_or_edit(d.app.bot, CHAT_ID, render.RenderedMessage("over it"), bar)
        assert d.rec.held()[bar].text == render.keyboard_carrier(MANUAL_URL).text

    drive(controller, body)


def test_a_message_from_before_the_test_is_taken_to_exist(controller) -> None:
    # A test taps message ids the bot never sent here; the first edit is what makes it known.
    async def body(d) -> None:
        await send_or_edit(d.app.bot, CHAT_ID, render.RenderedMessage("edited"), 80)
        assert d.rec.held()[80].text == "edited"
        assert not d.rec.held()[80].reply_keyboard

    drive(controller, body)
