from __future__ import annotations

from kubecoder_bot.config import load_settings


def test_defaults_when_env_empty() -> None:
    s = load_settings({})
    assert s.bot_token is None
    assert s.client_token is None
    assert s.allowed_chat_ids == frozenset()
    assert s.controller_url == "http://kubecoder-controller:8080"
    assert s.telegram_api_base == "https://api.telegram.org"
    assert s.manual_url is None  # no KUBECODER_MANUAL_URL ⇒ the intro renders no pointer


def test_chat_ids_csv_parsed_skipping_junk() -> None:
    s = load_settings({"KUBECODER_ALLOWED_CHAT_IDS": " 111, 222 ,,nope, 333 "})
    assert s.allowed_chat_ids == frozenset({111, 222, 333})


def test_negative_chat_id_supported() -> None:
    # group/channel ids are negative; the parser keeps them even though the bot is DM-only.
    s = load_settings({"KUBECODER_ALLOWED_CHAT_IDS": "-100123"})
    assert s.allowed_chat_ids == frozenset({-100123})


def test_secret_and_token_passthrough() -> None:
    s = load_settings(
        {
            "KUBECODER_BOT_TOKEN": "bot-tok",
            "KUBECODER_CLIENT_TOKEN": "api-tok",
            "KUBECODER_CONTROLLER_URL": "http://c:9",
            "KUBECODER_TELEGRAM_API_BASE": "http://tg.local",
            "KUBECODER_MANUAL_URL": "https://kc.example/help/",
        }
    )
    assert (s.bot_token, s.client_token) == ("bot-tok", "api-tok")
    assert s.controller_url == "http://c:9"
    assert s.telegram_api_base == "http://tg.local"
    assert s.manual_url == "https://kc.example/help/"
