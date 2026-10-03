"""The bot's lifespan and its inbound surface — the successor to the ``/callbacks`` sink suite.

Driven through ``TestClient`` so the real lifespan runs: the PTB Application initialises, the
startup chrome goes out, and the fleet subscription is started against a scripted stream. Nothing
dials the bot any more, so what is asserted here is what it serves (the probes, and nothing else)
and what it does on the way up (subscribe, then seed, then render what arrives).
"""

from __future__ import annotations

from fastapi.testclient import TestClient
from telegram.ext import Application, Updater

from kubecoder_bot.app import create_app
from kubecoder_contracts import EnvStatus

from .conftest import (
    ALERT_CHAT_ID,
    CHAT_ID,
    FakeStream,
    RecordingRequest,
    controller_down_error,
    dead_weight_issue,
    make_app_context,
    make_env,
    make_settings,
    state_frame_lines,
)


def test_the_bot_serves_its_probes_and_nothing_inbound(controller) -> None:  # V01
    # Surface ② is gone: the sink it was delivered to answers 404, and no route on this app takes
    # a POST at all — the controller pushes nothing here, the bot subscribes instead.
    context, _ = make_app_context(controller)
    app = create_app(context)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz").status_code == 200
        assert client.post("/callbacks", json={"any": "body"}).status_code == 404
    assert [r.path for r in app.routes if "POST" in getattr(r, "methods", set())] == []


def test_the_subscription_opens_before_the_fleet_is_fetched(controller) -> None:  # V03
    # "Subscribe first, then fetch": the seed runs with the stream already open, so a change
    # landing between the two rides the stream instead of being lost.
    stream = FakeStream(park=True)
    open_at_fetch: list[bool] = []
    controller.on_call = lambda call: open_at_fetch.append(stream.dialed.is_set())
    context, _ = make_app_context(controller, stream=stream)
    with TestClient(create_app(context)):
        assert stream.drained.wait(2)  # past the seed
    assert open_at_fetch == [True]


def test_a_frame_arriving_on_the_subscription_renders(controller) -> None:  # V01/V02
    # End to end through the real subscriber: an env the stream reports arriving at error becomes
    # an alert in the alerts chat.
    failed = make_env("e-1", status=EnvStatus.error).model_copy(
        update={"status_reason": "image pull failed"}
    )
    stream = FakeStream(state_frame_lines(failed), park=True)
    context, rec = make_app_context(controller, stream=stream)
    with TestClient(create_app(context)):
        assert stream.drained.wait(2)
    sends = rec.of("sendMessage")
    assert [p["chat_id"] for p in sends] == [ALERT_CHAT_ID]
    assert sends[0]["text"] == "❌ e-1 failed: image pull failed"


def test_the_boot_sends_nothing_to_either_chat(controller) -> None:  # 241 §5
    # No startup message: the startup chrome and the seed send nothing to a UI chat or an alerts
    # chat — one chat in both roles included — and an env already failed at the seed is adopted
    # silently rather than alerted.
    controller.list_result = [make_env("e-1", status=EnvStatus.error)]
    stream = FakeStream(park=True)
    settings = make_settings(alert_chat_ids=frozenset({CHAT_ID, ALERT_CHAT_ID}))
    context, rec = make_app_context(controller, settings=settings, stream=stream)
    with TestClient(create_app(context)):
        assert stream.drained.wait(2)  # past the seed
    assert "setMyDescription" in rec.endpoints  # the profile description is still set on boot
    assert rec.of("sendMessage") == []


def test_a_seed_the_controller_refuses_does_not_fail_the_boot(controller) -> None:
    # The successor to "a seed the controller refuses fails the boot": the seed now runs on the
    # subscriber's task, where a controller that will not answer is a reconnect. What the old test
    # protected still holds — nothing is rendered against an empty baseline, because the subscriber
    # reads no frame until its seed has returned.
    controller.raise_on["list_environments"] = controller_down_error()
    stream = FakeStream(park=True)
    context, rec = make_app_context(controller, stream=stream)
    with TestClient(create_app(context)) as client:
        assert stream.dialed.wait(2)  # it did connect…
        assert client.get("/healthz").status_code == 200  # …and the bot is up and serving
    assert not stream.drained.is_set()  # but read no frame: the seed never returned
    assert rec.of("sendMessage") == []  # so nothing was announced


# --- BT-03/BT-05: startup chrome + no slash-command menu --------------------------------


def test_startup_sets_descriptions_and_no_command_menu(controller) -> None:  # TS-03-01
    from kubecoder_bot.app import _BOT_DESCRIPTION, _BOT_SHORT_DESCRIPTION

    context, rec = make_app_context(controller)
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
    context, rec = make_app_context(controller, rec=rec)
    with TestClient(create_app(context)) as client:
        resp = client.get("/healthz")
    assert "deleteMyCommands" in rec.endpoints  # the clear was attempted
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_startup_chrome_failure_is_non_fatal(controller) -> None:  # TS-03-02
    # The chrome calls fail at the transport — startup must still complete (non-fatal), matching
    # the prior set_my_commands treatment.
    rec = RecordingRequest(fail_endpoints=frozenset({"setMyDescription"}))
    context, rec = make_app_context(controller, rec=rec)
    with TestClient(create_app(context)) as client:
        resp = client.get("/healthz")
        ready = client.get("/readyz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
    assert ready.status_code == 200  # readyz still serves (polling disabled in this context)


def test_polling_startup_seeds_the_fleet_and_pulls_nothing_else(controller, monkeypatch) -> None:
    # #521's successor: the startup pull is the fleet seed and nothing else — one list, no per-env
    # read — and rendering a frame still pulls nothing, from the card to the list refresh. D024
    # holds: the seed is a fetch the bot keeps in memory, not a store. The two calls that would
    # reach Telegram's long-poll are stubbed; everything else runs for real.
    async def noop(self, *args, **kwargs) -> None:
        return None

    monkeypatch.setattr(Application, "start", noop)
    monkeypatch.setattr(Updater, "start_polling", noop)
    controller.list_result = [make_env("e-1", status=EnvStatus.stopped)]
    arrived = make_env("e-1", cleanup_pending=True, issues=[dead_weight_issue()])
    stream = FakeStream(state_frame_lines(arrived), park=True)
    context, rec = make_app_context(controller, stream=stream)
    context.enable_polling = True
    with TestClient(create_app(context)):
        assert stream.drained.wait(2)
    assert controller.calls == [("list_environments",)]  # the seed, and nothing more
    assert "deleteMyCommands" in rec.endpoints  # the startup chrome still ran
    assert len(rec.of("sendMessage")) == 1  # the frame's alert, rendered from its own snapshot
