from __future__ import annotations

import pytest

from kubecoder_bot.config import SettingsError, load_settings

# The one variable startup cannot do without besides what it defaults.
_REQUIRED = {"KUBECODER_ALERT_CHAT_IDS": "-5386349851"}


def test_defaults_when_only_the_required_variable_is_set() -> None:
    s = load_settings(_REQUIRED)
    assert s.bot_token is None
    assert s.client_token is None
    assert s.allowed_chat_ids == frozenset()
    assert s.alert_chat_ids == frozenset({-5386349851})
    assert s.controller_url == "http://kubecoder-controller:8080"
    assert s.telegram_api_base == "https://api.telegram.org"
    assert s.manual_url is None


class _Reads(dict):
    """A pod environment that records every variable read from it."""

    def __init__(self, values: dict[str, str]) -> None:
        super().__init__(values)
        self.read: set[str] = set()

    def get(self, key, default=None):
        self.read.add(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self.read.add(key)
        return super().__getitem__(key)


def test_the_bot_reads_exactly_seven_variables() -> None:
    environ = _Reads(_REQUIRED)
    load_settings(environ)
    assert environ.read == {
        "KUBECODER_BOT_TOKEN",
        "KUBECODER_CONTROLLER_URL",
        "KUBECODER_CLIENT_TOKEN",
        "KUBECODER_ALLOWED_CHAT_IDS",
        "KUBECODER_ALERT_CHAT_IDS",
        "KUBECODER_TELEGRAM_API_BASE",
        "KUBECODER_MANUAL_URL",
    }


@pytest.mark.parametrize("value", [None, "", " , ,"])
def test_an_empty_alerts_list_refuses_startup(value: str | None) -> None:
    environ = {} if value is None else {"KUBECODER_ALERT_CHAT_IDS": value}
    with pytest.raises(SettingsError, match="KUBECODER_ALERT_CHAT_IDS is empty"):
        load_settings(environ)


@pytest.mark.parametrize("value", [None, "", "  "])
def test_an_unset_or_blank_manual_link_starts_and_leaves_it_to_the_controller(
    value: str | None,
) -> None:
    environ = _REQUIRED if value is None else _REQUIRED | {"KUBECODER_MANUAL_URL": value}
    assert load_settings(environ).manual_url is None


def test_a_manual_link_the_deployment_sets_is_carried() -> None:
    s = load_settings(_REQUIRED | {"KUBECODER_MANUAL_URL": " https://kc.example.com/help/ "})
    assert s.manual_url == "https://kc.example.com/help/"


def test_both_lists_parse_as_csv_skipping_blanks() -> None:
    s = load_settings(
        _REQUIRED
        | {
            "KUBECODER_ALLOWED_CHAT_IDS": " 111, 222 ,, 333 ",
            "KUBECODER_ALERT_CHAT_IDS": "444,,555 ",
        }
    )
    assert s.allowed_chat_ids == frozenset({111, 222, 333})
    assert s.alert_chat_ids == frozenset({444, 555})


@pytest.mark.parametrize("variable", ["KUBECODER_ALLOWED_CHAT_IDS", "KUBECODER_ALERT_CHAT_IDS"])
def test_a_bad_entry_in_either_list_refuses_startup_and_is_named(variable: str) -> None:
    environ = _REQUIRED | {variable: "111, nope ,333"}
    with pytest.raises(SettingsError) as raised:
        load_settings(environ)
    assert str(raised.value) == f"{variable}: 'nope' is not a chat id"


def test_negative_group_ids_are_valid_in_both_lists() -> None:
    s = load_settings(
        _REQUIRED
        | {"KUBECODER_ALLOWED_CHAT_IDS": "-100123", "KUBECODER_ALERT_CHAT_IDS": "-5386349851"}
    )
    assert s.allowed_chat_ids == frozenset({-100123})
    assert s.alert_chat_ids == frozenset({-5386349851})


def test_one_chat_id_may_sit_in_both_lists() -> None:
    s = load_settings(
        _REQUIRED
        | {"KUBECODER_ALLOWED_CHAT_IDS": "123456789", "KUBECODER_ALERT_CHAT_IDS": "123456789"}
    )
    assert s.allowed_chat_ids == s.alert_chat_ids == frozenset({123456789})


def test_secret_and_token_passthrough() -> None:
    s = load_settings(
        _REQUIRED
        | {
            "KUBECODER_BOT_TOKEN": "bot-tok",
            "KUBECODER_CLIENT_TOKEN": "api-tok",
            "KUBECODER_CONTROLLER_URL": "http://c:9",
            "KUBECODER_TELEGRAM_API_BASE": "http://tg.local",
        }
    )
    assert (s.bot_token, s.client_token) == ("bot-tok", "api-tok")
    assert s.controller_url == "http://c:9"
    assert s.telegram_api_base == "http://tg.local"
