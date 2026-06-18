from __future__ import annotations

import asyncio

from kubecoder_bot.poller import Poller


class _StubDispatcher:
    def __init__(self) -> None:
        self.handled: list[dict] = []

    async def handle_update(self, update: dict) -> None:
        self.handled.append(update)


class _ScriptedTelegram:
    """Yields one batch of updates, then raises ``CancelledError`` to end the loop."""

    def __init__(self, batches: list[list[dict]]) -> None:
        self._batches = batches
        self.offsets: list[int | None] = []

    async def get_updates(self, offset: int | None = None, timeout: int = 50) -> list[dict]:
        self.offsets.append(offset)
        if self._batches:
            return self._batches.pop(0)
        raise asyncio.CancelledError


def test_poller_dispatches_updates_and_advances_offset() -> None:
    telegram = _ScriptedTelegram([[{"update_id": 10}, {"update_id": 11}]])
    dispatcher = _StubDispatcher()
    poller = Poller(telegram, dispatcher)  # type: ignore[arg-type]

    try:
        asyncio.run(poller.run())
    except asyncio.CancelledError:
        pass

    assert [u["update_id"] for u in dispatcher.handled] == [10, 11]
    # first poll has no offset; the second acks past the highest update_id seen (11 → 12)
    assert telegram.offsets[0] is None
    assert telegram.offsets[1] == 12


def test_poller_survives_a_bad_update() -> None:
    class _BoomDispatcher(_StubDispatcher):
        async def handle_update(self, update: dict) -> None:
            if update["update_id"] == 10:
                raise RuntimeError("boom")
            await super().handle_update(update)

    telegram = _ScriptedTelegram([[{"update_id": 10}, {"update_id": 11}]])
    dispatcher = _BoomDispatcher()
    poller = Poller(telegram, dispatcher)  # type: ignore[arg-type]

    try:
        asyncio.run(poller.run())
    except asyncio.CancelledError:
        pass

    assert [u["update_id"] for u in dispatcher.handled] == [11]  # 10 raised but didn't kill loop
