"""The surface-② callback sink (``POST /callbacks``) — AC7, end to end.

Driven through ``TestClient`` so the real auth/dedup/ack path runs and the lifespan
initialises the PTB Application; the background render task executes (capturing the outbound
Telegram payload on the application's :class:`RecordingRequest`) before the test client
returns.
"""

from __future__ import annotations

from fastapi.testclient import TestClient
from telegram.ext import Application, Updater

from kubecoder_bot import render
from kubecoder_bot.app import create_app
from kubecoder_contracts import EnvStatus, EventType

from .conftest import (
    CHAT_ID,
    RecordingRequest,
    drive,
    event,
    make_sink_context,
    ready_env,
    restarted_env,
)

_HEADERS = {"Authorization": "Bearer cb-secret"}


def _event_json() -> dict:
    return event(EventType.ready, ready_env()).model_dump(by_alias=True, mode="json")


def test_missing_secret_is_401(controller) -> None:
    context, rec = make_sink_context(controller)
    with TestClient(create_app(context)) as client:
        resp = client.post("/callbacks", json=_event_json())
    assert resp.status_code == 401
    assert rec.of("sendMessage") == []  # nothing rendered


def test_wrong_secret_is_401(controller) -> None:
    context, rec = make_sink_context(controller)
    with TestClient(create_app(context)) as client:
        resp = client.post("/callbacks", json=_event_json(), headers={"Authorization": "Bearer x"})
    assert resp.status_code == 401


def test_valid_secret_accepts_and_renders(controller) -> None:
    context, rec = make_sink_context(controller)
    with TestClient(create_app(context)) as client:
        resp = client.post("/callbacks", json=_event_json(), headers=_HEADERS)
    assert resp.status_code == 200
    assert resp.json() == {"status": "accepted"}
    # untracked env → broadcast to the one allow-listed chat
    sends = rec.of("sendMessage")
    assert [p["chat_id"] for p in sends] == [CHAT_ID]
    assert "Ready" in sends[0]["text"]


def test_duplicate_event_id_renders_once(controller) -> None:
    context, rec = make_sink_context(controller)
    body = _event_json()
    with TestClient(create_app(context)) as client:
        first = client.post("/callbacks", json=body, headers=_HEADERS)
        second = client.post("/callbacks", json=body, headers=_HEADERS)
    assert first.json() == {"status": "accepted"}
    assert second.json() == {"status": "duplicate"}
    assert len(rec.of("sendMessage")) == 1  # rendered exactly once


def test_malformed_body_is_400(controller) -> None:
    context, _ = make_sink_context(controller)
    with TestClient(create_app(context)) as client:
        resp = client.post("/callbacks", json={"not": "an event"}, headers=_HEADERS)
    assert resp.status_code == 400


def test_restarted_event_broadcasts_naming_env_and_reason(controller) -> None:  # BT-01
    # Never-seen env → the card broadcasts to the allow-listed chat with the distinct "Restarted"
    # header word, and the standalone restart message follows it in the same chat.
    env = restarted_env("e-1", reason="OOMKilled", exit_code=137)
    body = event(EventType.restarted, env).model_dump(by_alias=True, mode="json")
    context, rec = make_sink_context(controller)
    with TestClient(create_app(context)) as client:
        resp = client.post("/callbacks", json=body, headers=_HEADERS)
    assert resp.status_code == 200
    sends = rec.of("sendMessage")
    assert [p["chat_id"] for p in sends] == [CHAT_ID, CHAT_ID]
    text = sends[0]["text"]
    assert "Restarted" in text  # distinct header word
    assert "e-1" in text  # names the env
    assert "OOMKilled" not in text  # the reason is the broadcast's, never the card's (#349)
    # slice-013 invariant: header emoji stays the running status emoji (keyed on env.status),
    # and no per-event ♻️ glyph is introduced.
    assert render._STATUS_EMOJI[EnvStatus.running] in text
    assert "♻️" not in text
    assert sends[1]["text"] == "<b>e-1</b>\nRestarted: OOMKilled (exit 137)"


def test_restarted_event_edits_the_card_and_still_broadcasts_the_reason(
    controller,
) -> None:  # BT-01 / #349
    # Tracked env → the card is edited in place, and the restart still reaches the operator as its
    # own fresh message: the transient fact is the point of the second send (R3).
    async def body(d) -> None:
        d.state.track_message("e-1", CHAT_ID, 88)
        await d.event(event(EventType.restarted, restarted_env("e-1", reason="Evicted",
                                                               exit_code=None)))
        edits = d.rec.of("editMessageText")
        assert edits[-1]["message_id"] == 88
        text = edits[-1]["text"]
        assert "Restarted" in text  # distinct header word
        assert "e-1" in text  # names the env
        sends = d.rec.of("sendMessage")
        assert [p["text"] for p in sends] == ["<b>e-1</b>\nRestarted: Evicted"]
        assert "(exit" not in sends[0]["text"]  # exit code omitted cleanly when absent
        # the broadcast is UNTRACKED — the env's card is still the only message lifecycle edits
        # follow, so the next event does not overwrite this one
        assert d.state.messages_for("e-1") == [(CHAT_ID, 88)]

    drive(controller, body)


# --- BT-03/BT-05: startup chrome + no slash-command menu --------------------------------


def test_startup_sets_descriptions_and_no_command_menu(controller) -> None:  # TS-03-01
    from kubecoder_bot.app import _BOT_DESCRIPTION, _BOT_SHORT_DESCRIPTION

    context, rec = make_sink_context(controller)
    with TestClient(create_app(context)):
        pass  # the lifespan runs the startup chrome on enter
    # the native slash-command menu is NOT registered
    assert "setMyCommands" not in rec.endpoints
    # but any stale "/" menu left by an earlier build IS cleared at startup (R8)
    assert "deleteMyCommands" in rec.endpoints
    # both description endpoints are called with the confirmed copy
    assert _BOT_DESCRIPTION in [p.get("description") for p in rec.of("setMyDescription")]
    assert _BOT_SHORT_DESCRIPTION in [
        p.get("short_description") for p in rec.of("setMyShortDescription")
    ]


def test_startup_delete_commands_failure_is_non_fatal(controller) -> None:  # R8
    # deleteMyCommands failing at the transport must not block startup — same non-fatal treatment
    # as the description chrome (log on failure, never block boot).
    rec = RecordingRequest(fail_endpoints=frozenset({"deleteMyCommands"}))
    context, rec = make_sink_context(controller, rec=rec)
    with TestClient(create_app(context)) as client:
        resp = client.get("/healthz")
    assert "deleteMyCommands" in rec.endpoints  # the clear was attempted
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_polling_startup_pulls_nothing_from_the_controller(controller, monkeypatch) -> None:  # #521
    # D024: the bot is an adapter — it reconciles on demand (`Envs` / `/ls`) and from each event's
    # snapshot, so the polling branch of the lifespan issues no controller call of its own. The two
    # calls that would reach Telegram's long-poll are stubbed; everything else runs for real.
    async def noop(self, *args, **kwargs) -> None:
        return None

    monkeypatch.setattr(Application, "start", noop)
    monkeypatch.setattr(Updater, "start_polling", noop)
    context, rec = make_sink_context(controller)
    context.enable_polling = True
    with TestClient(create_app(context)) as client:
        resp = client.post("/callbacks", json=_event_json(), headers=_HEADERS)
    assert controller.calls == []  # nothing pulled at startup, nothing pulled to render the event
    assert "deleteMyCommands" in rec.endpoints  # the startup chrome still ran
    assert resp.status_code == 200  # and the sink still serves
    assert len(rec.of("sendMessage")) == 1  # the event rendered from its own snapshot


def test_startup_chrome_failure_is_non_fatal(controller) -> None:  # TS-03-02
    # The chrome calls fail at the transport — startup must still complete (non-fatal), matching
    # the prior set_my_commands treatment.
    rec = RecordingRequest(fail_endpoints=frozenset({"setMyDescription"}))
    context, rec = make_sink_context(controller, rec=rec)
    with TestClient(create_app(context)) as client:
        resp = client.get("/healthz")
        ready = client.get("/readyz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
    assert ready.status_code == 200  # readyz still serves (polling disabled in the sink context)
