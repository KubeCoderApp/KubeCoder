from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta, timezone

import pytest

from kubecoder_bot import render
from kubecoder_bot.render import cb, cb2
from kubecoder_contracts import (
    CapacityEnvironment,
    CapacityView,
    ClientSource,
    Endpoints,
    Environment,
    EnvMode,
    EnvStatus,
    ExposedPort,
    IssueSeverity,
    PodInfo,
    Port,
    PortType,
    Problem,
    ServiceStatus,
    SessionMode,
    SessionState,
    SessionView,
    SetupStatus,
    SetupStep,
    SetupStepStatus,
    TimerFailureReason,
    TunnelState,
    TunnelStatus,
)

from .conftest import (
    dead_weight_issue,
    env_issue,
    make_client,
    make_enrollment,
    make_env,
    make_one_off,
    make_session,
    make_timer,
    ready_env,
    repo_item,
    restarted_env,
    scored,
    timer_failure,
    timer_forced_stop,
    timer_running,
    timer_success,
)


def _headless(name: str = "agent", *, title: str | None = None) -> SessionView:
    """One headless row of a pushed set — the kind the Sessions list leaves out (#724)."""
    return make_session(name, mode=SessionMode.headless, title=title)


def _flat_data(msg: render.RenderedMessage) -> list[str]:
    return [b.callback_data for row in msg.buttons for b in row]


def _flat_text(msg: render.RenderedMessage) -> list[str]:
    return [b.text for row in msg.buttons for b in row]


# A fixed reference "now" for the deterministic relative-age renderer (sessions list). The
# conftest builders' default last_activity_at is 2026-06-16 18:25:40 UTC, so this is +5 minutes.
_NOW = datetime(2026, 6, 16, 18, 30, 40, tzinfo=UTC)


def test_callback_verb_slugs_are_unique() -> None:  # slice 030 — verb-uniqueness guard
    # Every CB_* callback-verb string constant must carry a distinct slug; a duplicate would
    # silently shadow an existing route. Discover them programmatically so the guard auto-covers
    # any verb added later (slice 030 added CB_RESET / CB_RESET_OK).
    verbs = {
        name: value
        for name in dir(render)
        if name.startswith("CB_") and isinstance((value := getattr(render, name)), str)
    }
    seen: dict[str, str] = {}
    for name, slug in verbs.items():
        assert slug not in seen, f"duplicate callback slug {slug!r}: {seen[slug]} and {name}"
        seen[slug] = name
    assert len(set(verbs.values())) == len(verbs)


# --- the 64-byte callback_data guard + envtok addressing (R9 / #100 / D146) -------------

# A max-slug env id is the TRUE controller-minted worst case: MAX_SLUG_LEN (50) + "-<6hex>" = 57.
_MAX_ENV_ID = "x" * 50 + "-a3efb1"

# Every two-argument cb2 verb (the four env sub-item verbs) — the set that would overflow 64 bytes
# with an inline env id, so each is re-addressed by <envtok>:<idx>. The two dead-weight verbs used
# to belong here; their replacement, the issues notification's Clean up, addresses a WHOLE env, so
# it is a plain single-arg verb with the env id inline and is covered by the cb guard below.
_CB2_VERBS = [
    render.CB_SESSION,
    render.CB_SESSION_STOP,
    render.CB_SESSION_STOP_OK,
    render.CB_SESSION_CWD,
]


def test_callback_data_guard_raises_over_64_bytes() -> None:  # R9
    # A synthetic over-limit value fails LOUDLY at construction rather than silently producing an
    # unrenderable button. Measured in UTF-8 bytes.
    assert len("x" * 65) == 65
    with pytest.raises(ValueError, match="callback_data exceeds 64 bytes"):
        render.cb("verb", "x" * 61)  # "verb:" (5) + 61 = 66 bytes
    with pytest.raises(ValueError, match="exceeds 64 bytes"):
        render.cb2("dwok", "x" * 60, "0")  # 4 + 1 + 60 + 1 + 1 = 67 bytes
    # A multibyte payload is measured in bytes, not chars: 33 × 2-byte chars + "v:" = 68 bytes.
    with pytest.raises(ValueError, match="exceeds 64 bytes"):
        render.cb("v", "é" * 33)


def test_callback_data_guard_allows_exactly_64_bytes() -> None:  # R9
    # 64 bytes is valid (the raise is strictly OVER the limit): "renclr:" (7) + 57 = 64.
    assert render.cb(render.CB_RENAME_CLEAR, _MAX_ENV_ID) == f"renclr:{_MAX_ENV_ID}"
    assert len(render.cb(render.CB_RENAME_CLEAR, _MAX_ENV_ID).encode()) == 64


def test_guard_never_fires_on_a_real_button_at_max_slug() -> None:  # R9
    # Every single-arg cb verb (env id inline) at the max-slug env id is ≤64 bytes.
    single_arg = [
        v
        for name in dir(render)
        if name.startswith("CB_") and isinstance((v := getattr(render, name)), str)
    ]
    for verb in single_arg:
        assert len(render.cb(verb, _MAX_ENV_ID).encode()) <= render.CALLBACK_DATA_MAX
    # Every two-argument cb2 verb, token-addressed, stays far under even at a 3-digit index.
    tok = render.envtok(_MAX_ENV_ID)
    for verb in _CB2_VERBS:
        for idx in ("0", "9", "10", "99", "100", "999"):
            assert len(render.cb2(verb, tok, idx).encode()) <= render.CALLBACK_DATA_MAX


def test_envtok_is_deterministic_distinct_and_not_the_bare_suffix() -> None:  # R9 / D146
    a = render.envtok("pvginkel-designassistant-a3efb1")
    assert a == render.envtok("pvginkel-designassistant-a3efb1")  # deterministic
    assert render.envtok("e-1") != render.envtok("e-2")  # distinct env ids → distinct tokens
    assert len(a) == render._ENVTOK_HEX and all(c in "0123456789abcdef" for c in a)  # hex prefix
    # NOT the bare 6-hex env-id suffix (two envs can share that; the token is a hash of the FULL id)
    assert render.envtok("slug-a3efb1") != "a3efb1"
    assert render.envtok("other-a3efb1") != render.envtok("slug-a3efb1")


def test_every_env_sub_item_view_fits_64_bytes_at_max_slug_env() -> None:  # R9 — max-slug fixture
    # The whole point: the Sessions view, the session detail, the stop confirm, the launch-cwd
    # picker — every cb2 verb — produce callback_data ≤64 UTF-8 bytes for a fully supported
    # (57-char) env id, where the old inline-env-id shape overflowed. The issues notification
    # rides along because it is the view that REPLACED a cb2 one: its Clean up carries the env id
    # inline, and 57 chars + "cln:" fits.
    env = make_env(
        _MAX_ENV_ID,
        status=EnvStatus.running,
        issues=[dead_weight_issue("pvginkel/A")],
        cleanup_pending=True,
    )
    views = [
        render.sessions_view(_MAX_ENV_ID, [make_session("claude")], headless_count=2),
        render.headless_sessions_view(_MAX_ENV_ID, [_headless("agent")]),
        render.session_detail(_MAX_ENV_ID, "0", make_session("claude"), now=_NOW),
        # a headless row's ref is one byte wider than an interactive one's, all the way through
        render.session_detail(_MAX_ENV_ID, "h999", _headless("agent"), now=_NOW),
        render.session_stop_confirm(_MAX_ENV_ID, "0", "claude"),
        render.session_stop_confirm(_MAX_ENV_ID, "h999", "agent"),
        render.launch_cwd_picker(_MAX_ENV_ID, ["DesignAssistant"]),
        render.issues_notification(env),
    ]
    for msg in views:
        for d in _flat_data(msg):
            assert len(d.encode()) <= render.CALLBACK_DATA_MAX, (d, len(d.encode()))


def test_view_expired_is_a_banner_naming_no_env() -> None:  # spec §3.7 / D146
    # The stale-tap recovery is a banner over the env list, not a screen of its own: it names no
    # env, since the tap it answers resolved to none.
    banner = render.view_expired()
    assert banner == "<b>That view expired</b>"
    shown = render.with_banner(render.env_list([make_env("e-1")]), banner)
    assert shown.text.startswith(f"<blockquote>{banner}</blockquote>\n")
    assert shown.buttons == render.env_list([make_env("e-1")]).buttons


def test_the_keyboard_carrier_carries_the_action_bar_and_nothing_else() -> None:  # spec §3.6
    msg = render.keyboard_carrier("https://kubecoder-dev.home/help/")
    assert msg.buttons == []
    assert msg.reply_keyboard is not None
    labels = [b.text for row in msg.reply_keyboard.keyboard for b in row]
    assert labels == ["Create", "Envs", "Home"]
    assert msg.reply_keyboard.is_persistent


def test_the_keyboard_carrier_is_the_signed_off_welcome_linking_the_manual() -> None:  # 242 V03
    # The operator's signed-off copy, two paragraphs, with the configured link in place of the prd
    # one: shown as written, as the text of an anchor to itself.
    msg = render.keyboard_carrier("https://kubecoder-dev.home/help/")
    assert msg.text == (
        "I can help you create and manage your KubeCoder environments. If you're new to "
        'KubeCoder, please see the manual (<a href="https://kubecoder-dev.home/help/">'
        "https://kubecoder-dev.home/help/</a>).\n\n"
        "You can use the bar below to get around."
    )


def test_the_keyboard_carrier_without_an_address_leaves_out_its_sentence_on_the_manual() -> None:
    # All else of the signed-off copy stays word for word, the bar with it.
    msg = render.keyboard_carrier(None)
    assert msg.text == (
        "I can help you create and manage your KubeCoder environments.\n\n"
        "You can use the bar below to get around."
    )
    assert (
        msg.reply_keyboard == render.keyboard_carrier("https://kc.example.com/help/").reply_keyboard
    )


def test_the_keyboard_carrier_escapes_its_link() -> None:  # 242 V03
    msg = render.keyboard_carrier('https://kc.example/help/?a=1&b="2"')
    assert '<a href="https://kc.example/help/?a=1&amp;b=&quot;2&quot;">' in msg.text
    assert ">https://kc.example/help/?a=1&amp;b=&quot;2&quot;</a>" in msg.text


def test_home_hub_carries_the_five_routes_and_no_reply_keyboard() -> None:  # 211 V02/V03, 228 V06
    # The hub is a screen of its own precisely because Telegram permits one reply_markup per
    # message: it carries the five inline routes the action bar has no room for, and NO reply
    # keyboard — one set here would win over the buttons in send_or_edit and drop them. Timers
    # sits between Environments and Capacity, as the desktop's views do.
    msg = render.home()
    assert "Home" in msg.text
    assert msg.reply_keyboard is None
    assert [[b.text for b in row] for row in msg.buttons] == [
        ["Create", "Environments"],
        ["Timers", "Capacity"],
        ["Clients"],
    ]
    assert _flat_data(msg) == [
        cb(render.CB_MENU, "create"),
        cb(render.CB_MENU, "ls"),
        cb(render.CB_MENU, "tmr"),
        cb(render.CB_MENU, "cap"),
        cb(render.CB_CLIENTS),
    ]


def test_home_spells_out_what_the_action_bar_shortens() -> None:  # 211 V03
    # The bar keeps "Envs" to fit its row; the hub's button reads "Environments". Both land on the
    # same screen, so the two labels must not become two destinations.
    bar = [b.text for row in render.action_keyboard().keyboard for b in row]
    assert bar == ["Create", "Envs", "Home"]
    hub = dict(zip(_flat_text(render.home()), _flat_data(render.home()), strict=True))
    assert hub["Environments"] == cb(render.CB_MENU, "ls")


@pytest.mark.parametrize(
    "msg",
    [
        render.env_list([make_env("e-1")]),
        render.env_list([]),
        render.clients_view([make_client("vscode-laptop")], token="ab12cd34"),
        render.clients_view([], token="ab12cd34"),
        render.timers_view([make_timer()], token="ab12cd34", now=_NOW),
        render.timers_view([], token="ab12cd34", now=_NOW),
    ],
)
def test_top_level_screens_back_out_to_home(msg: render.RenderedMessage) -> None:  # 211 V01/V04
    # Each of the top-level screens ends on a « Back to the hub, so none of them is a dead end.
    assert msg.buttons[-1][-1].text == "« Back"
    assert msg.buttons[-1][-1].callback_data == cb(render.CB_MENU, "home")


def test_capacity_view_backs_out_to_home() -> None:  # 211 V04
    cap = CapacityView(
        node="srvk8s4",
        allocatable_memory="60Gi",
        committed_memory="8Gi",
        running_environments=1,
        overflow_environments=0,
        exempt_environments=0,
        overflow_slots=0,
        max_environments=5,
        environments=[],
    )
    assert _flat_data(render.capacity_view(cap, {})) == [cb(render.CB_MENU, "home")]


def test_repo_picker_back_exits_the_workflow_to_the_env_list() -> None:  # 211 V06 · 220 V08
    # Both picker shapes carry the shared env-list « Back (_BACK, m:ls) — not the hub the three
    # TOP-LEVEL screens carry.
    msg = render.repo_picker([repo_item("a/b")], title="Recents", token="gen1")
    assert msg.buttons[-1][-1].callback_data == cb(render.CB_MENU, "ls")
    assert render.repo_picker([], title="Recents", token="gen1").buttons[-1][-1].callback_data == (
        cb(render.CB_MENU, "ls")
    )


def test_action_keyboard_shape_persistence_no_emoji_no_help() -> None:  # TS-01-01 / BT-01
    kb = render.action_keyboard()
    from telegram import ReplyKeyboardMarkup

    assert isinstance(kb, ReplyKeyboardMarkup)
    labels = [[b.text for b in row] for row in kb.keyboard]
    assert labels == [["Create", "Envs", "Home"]]  # exact order, single row
    assert kb.is_persistent is True
    assert kb.resize_keyboard is True
    assert "Help" not in [b.text for row in kb.keyboard for b in row]  # no Help button (#35)


def test_action_keyboard_labels_carry_no_emoji() -> None:  # TS-01-03 / BT-01
    # The minimal-emoji invariant extends to the reply-keyboard labels: only the status-icon +
    # « back-control glyphs are ever allowed on a button, and these labels carry none.
    allowed = set(render._STATUS_EMOJI.values()) | {"«"}

    def _glyphs(text: str) -> set[str]:
        return {ch for ch in text if ord(ch) > 0x2000 and ch not in {"·", "—", "“", "”", "…"}}

    kb = render.action_keyboard()
    labels = [b.text for row in kb.keyboard for b in row]
    assert labels == ["Create", "Envs", "Home"]
    for label in labels:
        assert _glyphs(label) <= allowed, label


def test_repo_picker_indexes_candidates() -> None:
    repos = [repo_item("pvginkel/DesignAssistant"), repo_item("pvginkel/Other")]
    msg = render.repo_picker(repos, title="Recent", token="gen1")
    data = _flat_data(msg)
    assert cb2(render.CB_REPO, "gen1", "0") in data
    assert cb2(render.CB_REPO, "gen1", "1") in data
    assert "DesignAssistant" in _flat_text(msg)[0]


def test_repo_picker_empty_prompts_to_type() -> None:
    msg = render.repo_picker([], title="Matches", token="gen1")
    assert "type a repo name" in msg.text.lower()


def test_search_scored_repos_render_as_buttons() -> None:
    msg = render.repo_picker([scored("pvginkel/DesignAssistant", 2)], title="Matches", token="gen1")
    assert cb2(render.CB_REPO, "gen1", "0") in _flat_data(msg)


def test_env_list_empty_offers_create() -> None:
    msg = render.env_list([])
    assert _flat_data(msg) == [
        cb(render.CB_MENU, "create"),
        cb(render.CB_MENU, "stopped"),
        cb(render.CB_MENU, "home"),
    ]


def test_env_list_one_button_per_env() -> None:
    msg = render.env_list([make_env("e-1"), make_env("e-2")])
    data = _flat_data(msg)
    assert cb(render.CB_ENV, "e-1") in data
    assert cb(render.CB_ENV, "e-2") in data


def test_env_list_sorts_by_visible_name_case_insensitively_and_naturally() -> None:  # V18/V19
    scrambled = ["Zed", "envx", "env10", "repo", "env", "Repo", "env2", "aRepo"]
    msg = render.env_list([make_env(env_id) for env_id in scrambled])
    # `aRepo` before `Zed` (case-insensitive), `env2` before `env10` (digit runs read as numbers),
    # `env` before both (a prefix before its extensions), `envx` after them (a digit run beside a
    # non-digit falls back to the folded text) and `Repo` before `repo` (the raw tie-break).
    assert _flat_data(msg) == [
        cb(render.CB_ENV, env_id)
        for env_id in ["aRepo", "env", "env2", "env10", "envx", "Repo", "repo", "Zed"]
    ] + [cb(render.CB_MENU, "create"), cb(render.CB_MENU, "stopped"), cb(render.CB_MENU, "home")]


def test_env_list_sorts_by_the_display_name_not_the_env_id() -> None:  # V18
    envs = [
        make_env("a-env", name="Zulu"),
        make_env("z-env", name="Alpha"),
        make_env("m-env", name=None),
    ]
    msg = render.env_list(envs)
    # The key is what the row renders: the display name where one is set, the env id where none is.
    assert _flat_data(msg)[:3] == [cb(render.CB_ENV, e) for e in ("z-env", "m-env", "a-env")]


def test_env_list_names_the_environments_the_fetch_withheld() -> None:  # V03
    msg = render.env_list([make_env("e-1")], ["e-3", "e-2"])
    assert "<code>e-2</code>, <code>e-3</code>" in msg.text  # named in one line, id-ordered
    assert "record unreadable" in msg.text
    # named, not rendered as a row: the fetch carries no state to build one from
    assert _flat_data(msg) == [
        cb(render.CB_ENV, "e-1"),
        cb(render.CB_MENU, "create"),
        cb(render.CB_MENU, "stopped"),
        cb(render.CB_MENU, "home"),
    ]


def test_env_list_with_nothing_withheld_renders_as_it_did() -> None:  # V03
    envs = [make_env("e-1"), make_env("e-2")]
    assert render.env_list(envs, []).text == "<b>Environments</b> (2)"


def test_env_list_of_a_wholly_withheld_fleet_still_names_it() -> None:  # V03
    msg = render.env_list([], ["e-1"])
    assert "No active environments." in msg.text
    assert "<code>e-1</code>" in msg.text  # the empty line alone would read as a deleted fleet


# --- slice 229 R5: the active list, and the stopped environments behind "Stopped" ------------

# Every status once, plus the three stopped envs that are not cleanly stopped (ruling D2).
_EVERY_STATUS = [make_env(f"{status.value}-env", status=status) for status in EnvStatus]
_NOT_CLEANLY_STOPPED = [
    make_env("warned", status=EnvStatus.stopped, issues=[env_issue(IssueSeverity.warning)]),
    make_env("errored", status=EnvStatus.stopped, issues=[env_issue(IssueSeverity.error)]),
    make_env("recovering", status=EnvStatus.stopped, mode=EnvMode.recovery),
]


def _rows(msg: render.RenderedMessage) -> list[str]:
    """The env ids a list's rows open, whichever list's verb they carry."""
    return [
        data.partition(":")[2]
        for data in _flat_data(msg)
        if data.partition(":")[0] in (render.CB_ENV, render.CB_ENV_STOPPED)
    ]


def test_the_active_list_holds_every_env_not_cleanly_stopped() -> None:  # 229 V10
    msg = render.env_list([*_EVERY_STATUS, *_NOT_CLEANLY_STOPPED])
    expected = [e.env_id for e in [*_EVERY_STATUS, *_NOT_CLEANLY_STOPPED]]
    assert sorted(_rows(msg)) == sorted(e for e in expected if e != "stopped-env")
    assert msg.text == f"<b>Environments</b> ({len(expected) - 1})"


def test_the_stopped_list_holds_the_rest_and_backs_out_to_the_active_list() -> None:  # 229 V11
    msg = render.env_list([*_EVERY_STATUS, *_NOT_CLEANLY_STOPPED], view=render.EnvList.stopped)
    assert msg.text == "<b>Stopped environments</b> (1)"
    # Its rows open the card with their own verb, so the card knows which list to go back to.
    assert _flat_data(msg) == [cb(render.CB_ENV_STOPPED, "stopped-env"), cb(render.CB_MENU, "ls")]
    assert _flat_text(msg)[-1] == "« Back"


def test_the_active_list_ends_on_create_and_stopped_over_back() -> None:  # 229 V11
    msg = render.env_list(_EVERY_STATUS)
    assert [[b.text for b in row] for row in msg.buttons[-2:]] == [
        ["Create", "Stopped"],
        ["« Back"],
    ]
    assert [[b.callback_data for b in row] for row in msg.buttons[-2:]] == [
        [cb(render.CB_MENU, "create"), cb(render.CB_MENU, "stopped")],
        [cb(render.CB_MENU, "home")],
    ]


def test_an_empty_active_list_says_so_and_still_offers_stopped() -> None:  # 229 V13
    msg = render.env_list([make_env("e-1", status=EnvStatus.stopped)])
    assert msg.text == "No active environments."
    assert [[b.text for b in row] for row in msg.buttons] == [["Create", "Stopped"], ["« Back"]]


def test_an_empty_stopped_list_says_so_and_backs_out() -> None:  # 229 V11
    msg = render.env_list([make_env("e-1")], view=render.EnvList.stopped)
    assert msg.text == "No stopped environments."
    assert _flat_data(msg) == [cb(render.CB_MENU, "ls")]


_CARD_STATES = [
    *_EVERY_STATUS,
    make_env(
        "both-entries",
        sshd_url="https://ssh.example/open",
        tunnel_state="active",
        tunnel_url="https://vscode.dev/tunnel/x",
    ),
    make_env("one-entry", sshd_url="https://ssh.example/open", tunnel_enabled=False),
]


@pytest.mark.parametrize("env", _CARD_STATES, ids=lambda env: env.env_id)
@pytest.mark.parametrize("origin", list(render.EnvList))
def test_every_card_state_backs_out_to_the_list_it_came_from(env, origin) -> None:  # 229 V15
    backs = [
        b.callback_data
        for row in render.env_detail(env, origin=origin).buttons
        for b in row
        if b.text == "« Back"
    ]
    assert backs == [cb(render.CB_MENU, origin.value)]


def test_a_card_with_no_origin_backs_out_to_the_active_list() -> None:  # 229 V15
    backs = [
        b for row in render.env_detail(make_env("e-1")).buttons for b in row if b.text == "« Back"
    ]
    assert [b.callback_data for b in backs] == [cb(render.CB_MENU, "ls")]


def test_running_detail_has_tunnel_start_stop_delete() -> None:
    env = ready_env()
    msg = render.env_detail(env)
    data = _flat_data(msg)
    # a non-active tunnel renders the "Start tunnel" control carrying CB_TUNNEL
    assert cb(render.CB_TUNNEL, env.env_id) in data
    assert cb(render.CB_STOP, env.env_id) in data
    assert cb(render.CB_DELETE, env.env_id) in data
    # R4/AC2: ready dumps the .home port links.
    assert "designassistant-a3efb1.home:5000" in msg.text


def test_running_detail_keyboard_is_four_rows() -> None:  # BT-01 (slice 052)
    # The running env-detail keyboard is now four rows: row 1 tunnel control + Sessions, row 2 Stop
    # + Delete, row 3 Restart + Rename, row 4 « Back on its own (Rename made the non-back
    # control count odd, so back takes a lone bottom row — allowed). A non-active tunnel renders
    # the "Start tunnel" control carrying CB_TUNNEL.
    env = ready_env("e-1")
    rows = render.env_detail(env).buttons
    assert len(rows) == 4
    assert rows[0][0].text == "Start tunnel"
    assert [b.callback_data for b in rows[0]] == [
        cb(render.CB_TUNNEL, "e-1"),
        cb(render.CB_SESSIONS, "e-1"),
    ]
    assert [b.callback_data for b in rows[1]] == [
        cb(render.CB_STOP, "e-1"),
        cb(render.CB_DELETE, "e-1"),
    ]
    assert [b.callback_data for b in rows[2]] == [
        cb(render.CB_RESTART, "e-1"),
        cb(render.CB_RENAME, "e-1"),
    ]
    assert [b.text for b in rows[2]] == ["Restart", "Rename"]
    assert [b.callback_data for b in rows[3]] == [cb(render.CB_MENU, "ls")]
    assert [b.text for b in rows[3]] == ["« Back"]


def test_running_detail_active_tunnel_renders_open_url_button() -> None:  # BT-01
    # An active tunnel WITH a surfaced https url renders an "Open tunnel" URL button: the button
    # carries the url directly, has no callback_data, and stays in row 1 (with Sessions). Three
    # rows still.
    url = "https://kubecoder-a3efb1.home/tunnel"
    env = make_env("e-1", status=EnvStatus.running, tunnel_state="active", tunnel_url=url)
    rows = render.env_detail(env).buttons
    assert len(rows) == 4  # slice 052: Rename added a row
    open_btn = rows[0][0]
    assert open_btn.text == "Open tunnel"
    assert open_btn.url == url
    assert open_btn.callback_data is None  # URL button — no callback to the bot
    assert rows[0][1].callback_data == cb(render.CB_SESSIONS, "e-1")


def test_running_detail_active_tunnel_without_url_falls_back_to_start() -> None:  # BT-01
    # Active state but NO surfaced url → not an Open URL button; the "Start tunnel" callback
    # control is shown instead (the Open button needs a tappable https url).
    env = make_env("e-1", status=EnvStatus.running, tunnel_state="active", tunnel_url=None)
    rows = render.env_detail(env).buttons
    assert rows[0][0].text == "Start tunnel"
    assert rows[0][0].callback_data == cb(render.CB_TUNNEL, "e-1")
    assert rows[0][0].url is None


@pytest.mark.parametrize(
    "tunnel_state", [TunnelState.inactive, TunnelState.starting, TunnelState.login_required]
)
def test_running_detail_non_active_tunnel_renders_start(tunnel_state: TunnelState) -> None:  # BT-01
    # Enum-member comparison (slice 061): every non-active tunnel state (inactive / starting /
    # login_required) renders the "Start tunnel" callback control — unchanged from the raw-string
    # comparison. Together with the two active-state tests above this covers every valid
    # TunnelState through _tunnel_control / env_detail.
    env = make_env("e-1", status=EnvStatus.running, tunnel_state=tunnel_state.value)
    rows = render.env_detail(env).buttons
    assert rows[0][0].text == "Start tunnel"
    assert rows[0][0].callback_data == cb(render.CB_TUNNEL, "e-1")
    assert rows[0][0].url is None


def test_standalone_tunnel_screen_and_dropped_controls_are_gone() -> None:  # BT-03
    # The standalone tunnel screen renderer and the stop/refresh tunnel verbs are deleted
    # clean (no tombstones).
    assert not hasattr(render, "tunnel_message")
    assert not hasattr(render, "CB_TUNNEL_CHECK")
    assert not hasattr(render, "CB_TUNNEL_STOP")
    # No running env keyboard offers a stop-tunnel or tunnel-refresh control, for any tunnel
    # state (active-with-url, active-no-url, login_required, starting, inactive).
    for state, url in (
        ("active", "https://x/tunnel"),
        ("active", None),
        ("login_required", None),
        ("starting", None),
        ("inactive", None),
    ):
        env = make_env("e-1", status=EnvStatus.running, tunnel_state=state, tunnel_url=url)
        data = _flat_data(render.env_detail(env))
        assert "tnls" not in [d for d in data if d is not None]  # the old stop-tunnel verb
        assert not any(d and d.startswith("tnlck") for d in data)  # the old refresh verb


@pytest.mark.parametrize("port_type", [PortType.tcp, PortType.udp, PortType.tcp_udp])
def test_l4_port_renders_as_non_link_text(port_type: PortType) -> None:  # BT-01 (#49)
    # The L4 types (tcp/udp/tcp/udp) carry no URL, so they render as bare non-link text
    # (`:{port}`) — a port with no URL is never rendered as an <a href> link.
    env = make_env(
        status=EnvStatus.running,
        ports=[Port(name="db", port=7000, type=port_type, url=None)],
    )
    msg = render.env_detail(env)
    assert "<code>:7000</code>" in msg.text
    assert "<a href" not in msg.text


# --- slice 072 R5: port-links cap + budget ---------------------------------------------


def _http_ports(count: int) -> list[Port]:
    return [
        Port(name=f"svc{i}", port=5000 + i, type=PortType.http, url=f"http://e-1.home:{5000 + i}")
        for i in range(count)
    ]


def test_port_links_capped_with_summary_and_under_budget() -> None:  # R5
    # A manifest-rich env (more exposed ports than the cap) renders the first _PORT_LINKS_CAP ports
    # plus a single "… and N more" summary line, and the whole env_detail stays under Telegram's
    # 4096-char limit.
    extra = 7
    env = make_env(
        "e-1", status=EnvStatus.running, ports=_http_ports(render._PORT_LINKS_CAP + extra)
    )
    msg = render.env_detail(env)
    assert "http://e-1.home:5000" in msg.text  # first port still rendered
    assert msg.text.count("<a href") == render._PORT_LINKS_CAP  # only the cap is listed
    assert f"… and {extra} more" in msg.text
    assert len(msg.text) < 4096


def test_port_links_under_cap_show_all_without_summary() -> None:  # R5
    # An env with fewer ports than the cap lists every port and no summary line — no behavior
    # change for the common case.
    env = make_env("e-1", status=EnvStatus.running, ports=_http_ports(render._PORT_LINKS_CAP - 1))
    msg = render.env_detail(env)
    assert msg.text.count("<a href") == render._PORT_LINKS_CAP - 1
    assert "… and" not in msg.text


def test_port_links_count_spans_ports_and_services() -> None:  # R5
    # The cap applies across app ports AND service exposed ports together (both feed the section),
    # so a mix that exceeds the cap is still summarized as one "… and N more" tail. 3 app ports + a
    # cap's worth of service ports = cap + 3 entries → cap shown, 3 summarized.
    app_ports = 3
    services = [
        ServiceStatus(
            name=f"db{i}",
            state="ready",
            exposed_ports=[
                ExposedPort(port=6000 + i, type=PortType.http, url=f"http://e-1.home:{6000 + i}")
            ],
            last_termination=None,
        )
        for i in range(render._PORT_LINKS_CAP)
    ]
    env = make_env("e-1", status=EnvStatus.running, ports=_http_ports(app_ports)).model_copy(
        update={"services": services}
    )
    msg = render.env_detail(env)
    assert msg.text.count("<a href") == render._PORT_LINKS_CAP
    assert f"… and {app_ports} more" in msg.text


def _maxed_env(status: EnvStatus, *, nports: int, logs_url: str | None = None) -> Environment:
    # An adversarially maxed env for the whole-message budget guards: every per-field clamp is fed
    # a value past its ceiling, and the setup section is packed with its TRUE worst-case shape —
    # a flood of empty-command / no-tail failed steps. Round-2 review flagged that many *tiny*
    # steps pack the section tighter than a few large ones, because each step line carries a "\n"
    # the budget must account for; this shape drives the setup-section rendered length to its
    # maximum (~150 one-char lines fill the ceiling), the exact axis the earlier tests missed.
    # nports app + nports service ports each carry an absurdly long url; the env_id + name make both
    # the label line and its secondary env_id line render, and the host feeds the samba line.
    long_url = "http://" + "h" * 4000
    ports = [
        Port(name="p" * 60, port=5000 + i, type=PortType.http, url=long_url) for i in range(nports)
    ]
    services = [
        ServiceStatus(
            name="s" * 60,
            state="ready",
            exposed_ports=[ExposedPort(port=6000 + i, type=PortType.http, url=long_url)],
            last_termination=None,
        )
        for i in range(nports)
    ]
    setup = SetupStatus(
        overall=SetupStepStatus.failed,
        steps=[
            SetupStep(name=f"s{i}", command="", status=SetupStepStatus.failed, output_tail="")
            for i in range(1500)
        ],
    )
    # The ISSUES list is the slot that can now overflow the card: it is the body's one contributor
    # with no length bound on the wire (the retired last_error / pod.restart lines were two fixed
    # slots), so the fixture floods it — far more entries than can fit, each with a maxed title, a
    # maxed detail and a `time` stamp — to drive the section to its rendered ceiling and force the
    # "… and N more" tail. Errors first, matching the order the controller projects.
    issues = [
        env_issue(
            IssueSeverity.error if i == 0 else IssueSeverity.warning,
            "T" * 300,
            "D" * 800,
            datetime(2026, 6, 16, tzinfo=UTC),
        )
        for i in range(40)
    ]
    # The env_id is the TRUE controller-minted maximum — a 50-char slug (MAX_SLUG_LEN) + "-<6hex>"
    # = 57 chars — not the 63-char RFC-1123 label ceiling (the controller never mints that long).
    # 57 is what the 64-byte callback_data guard is calibrated for, so every detail button stays
    # within the limit while the body still stresses the 4096-char text budget.
    #
    # The mode is `recovery` (D205) because that is the card's WIDEST header: the mode rider is
    # fixed chrome the normal env does not pay for, so a normal-mode fixture would pin the maxima
    # below what the renderer can actually emit.
    return make_env(
        "x" * 50 + "-abcdef",
        repo="r" * 100,
        status=status,
        name="n" * 60,
        mode=EnvMode.recovery,
    ).model_copy(
        update={
            "logs_url": logs_url,
            "ref": "f" * 100,
            "profile": "p" * 100,
            "status_reason": "S" * 300,
            "ports": ports,
            "services": services,
            "setup": setup,
            "issues": issues,
            "pod": PodInfo(phase="Running", ready=True),
        }
    )


# The REAL bounded logs link the controller mints for a max-length env id (D171):
# `<externalBaseUrl>/logs/<envId>`. Since the bot no longer holds a free-form operator template,
# the worst-case guards exercise this actual shape rather than a fabricated long template — the
# premise changed with the mechanism (slice 085 follow-up).
_MAXED_ENV_ID = "x" * 50 + "-abcdef"
_MINTED_LOGS_URL = f"https://kubecoder.home/logs/{_MAXED_ENV_ID}"

# The longest link `_headlamp_link` will ever RENDER: anything whose rendered line exceeds
# _HEADLAMP_LINK_BUDGET is dropped whole, so a line sized exactly at the budget is the true upper
# bound the setup-section arithmetic must absorb. `logs_url` is a controller-minted contract string
# and will not realistically reach this, but it is unvalidated input off the wire, and this is the
# bound the budget actually promises — so the guards below pin it rather than the realistic value
# alone. Derived from the budget so it tracks any change to it.
_LINK_MARKUP_LEN = len('<a href="">Open in Headlamp</a>')
_LOGS_URL_PREFIX = "https://h.home/logs/"
_MAX_RENDERED_LOGS_URL = _LOGS_URL_PREFIX + "q" * (
    render._HEADLAMP_LINK_BUDGET - _LINK_MARKUP_LEN - len(_LOGS_URL_PREFIX)
)

# How many issue entries `_maxed_env` floods the channel with — far more than fit, so the section
# always renders at its ceiling with a summarizing tail.
_MAXED_ISSUE_COUNT = 40

# What leads an issue line since card #477 — the severity glyph before the bold word. The glyphs
# themselves are pinned literally in test_env_detail_severity_leads_carry_the_glyph_and_the_word.
_ERROR_LEAD = f"{render._ISSUE_SEVERITY_ICON[IssueSeverity.error]} <b>Error:</b>"
_WARNING_LEAD = f"{render._ISSUE_SEVERITY_ICON[IssueSeverity.warning]} <b>Warning:</b>"


def _issue_lines(text: str) -> list[str]:
    """The rendered issue lines of a card — every line the generic issues renderer emitted."""
    return [ln for ln in text.splitlines() if ln.startswith((_ERROR_LEAD, _WARNING_LEAD))]


def test_env_detail_worst_case_error_stays_under_budget() -> None:  # R5 / slice 085 (§6)
    # The adversarial ERROR branch: every per-field cap maxed + the setup section packed to its
    # TRUE ceiling (tiny-step flood) + a many-port manifest + the longest link the renderer can
    # emit. Port links are gated to running, so the error line renders WITHOUT the port section —
    # the two never stack — and the Headlamp link is counted INSIDE the setup ceiling rather than
    # appended on top of it, which is what used to push this branch past 4096.
    text = render.env_detail(
        _maxed_env(EnvStatus.error, nports=40, logs_url=_MAX_RENDERED_LOGS_URL)
    ).text
    assert text.count("<a href") == 1  # the Headlamp link only — ports are not rendered here
    assert "Open in Headlamp" in text  # and it IS rendered (dropping it would make this vacuous)
    assert "… and" in text and "more failed" in text  # setup IS packed to its cap (non-vacuous)
    # and so is the issues section — the body's OTHER unbounded slot since D165 (non-vacuous:
    # entries render, and the flood is capped rather than dumped whole)
    assert 0 < len(_issue_lines(text)) < _MAXED_ISSUE_COUNT
    assert len(text) < 4096


def test_env_detail_worst_case_running_stays_under_budget() -> None:  # R5 / slice 085 (§6)
    # The adversarial RUNNING branch: every per-field cap maxed + the setup section packed to its
    # TRUE ceiling + the samba line + a many-port manifest (capped + clamped) + the longest link
    # the renderer can emit. No error line renders on a running env, so the bounded port section
    # takes the error line's place; stays under 4096.
    text = render.env_detail(
        _maxed_env(EnvStatus.running, nports=40, logs_url=_MAX_RENDERED_LOGS_URL)
    ).text
    # the capped port links plus the one Headlamp link
    assert text.count("<a href") == render._PORT_LINKS_CAP + 1
    assert "Open in Headlamp" in text
    assert "more failed" in text  # setup IS packed to its cap (non-vacuous guard)
    assert 0 < len(_issue_lines(text)) < _MAXED_ISSUE_COUNT  # issues packed to their cap too
    assert "Files (SMB):" in text  # samba line present (samba enabled + running + host)
    assert len(text) < 4096


def test_env_detail_worst_case_with_realistically_minted_logs_link() -> None:  # slice 085 (§6)
    # The same two adversarial branches against the link the controller ACTUALLY mints — an origin
    # plus `/logs/` plus a max-length (57-char) env id. This is the shape prod will carry, and it
    # is far shorter than the rendered ceiling above, so both branches keep headroom.
    for status in (EnvStatus.error, EnvStatus.running):
        text = render.env_detail(_maxed_env(status, nports=40, logs_url=_MINTED_LOGS_URL)).text
        assert f'<a href="{_MINTED_LOGS_URL}">Open in Headlamp</a>' in text  # non-vacuous
        assert "more failed" in text  # setup IS packed to its cap
        assert 0 < len(_issue_lines(text)) < _MAXED_ISSUE_COUNT
        assert len(text) < 4096


def test_env_detail_worst_case_without_logs_link() -> None:  # R5 / slice 085 (§6)
    # The fourth shape the guards must cover: no Headlamp link at all, i.e. _maxed_env's
    # `logs_url=None` default. The three guards above each pass an explicit link, so without this
    # one the tightest shape the renderer can emit rides unpinned. Both the link and — since D165 —
    # the issue channel are counted INSIDE the setup ceiling rather than appended on top, so the
    # failed steps give way by at least what each costs. Charging the channel there is not
    # tidiness: it is NOT status-gated, so unlike the error line it replaced it shares the running
    # branch with the port links, and adding it on top takes that branch past 4096.
    #
    # Note this shape is NO LONGER the branch maximum, as it was before the channel was charged
    # here: the two displacements round against each other, so the max-link card measures one char
    # ABOVE these. The maxima are pinned in render.py's _PORT_LABEL_BUDGET preamble (3110 / 3637,
    # swept across setup shapes, link lengths and issue-list shapes) — reachable with or without a
    # link, so a link still never RAISES the bound.
    for status, rendered in ((EnvStatus.error, 3095), (EnvStatus.running, 3622)):
        text = render.env_detail(_maxed_env(status, nports=40)).text
        assert "Open in Headlamp" not in text  # the no-link shape really is the one under test
        assert "more failed" in text  # setup IS still packed to its cap (non-vacuous)
        assert 0 < len(_issue_lines(text)) < _MAXED_ISSUE_COUNT  # …and so is the issues section
        # Exact, not merely `< 4096`: this IS the fixture's rendered length, so a regression eating
        # headroom in this otherwise unguarded band stays visible, not silent.
        assert len(text) == rendered
        assert len(text) < 4096


def test_port_links_hidden_on_non_running_env() -> None:  # R5
    # Port links render on a running env only (R4 "dump on ready", like the samba line): a
    # non-running env that still carries ports in its snapshot shows none of them.
    ports = _http_ports(3)
    for status in (
        EnvStatus.stopped,
        EnvStatus.error,
        EnvStatus.provisioning,
        EnvStatus.deleting,
    ):
        env = make_env("e-1", status=status, ports=ports)
        assert "<a href" not in render.env_detail(env).text


# --- slice 069 / 085: the samba /work share line ----------------------------------------


def test_env_detail_running_renders_samba_work_line() -> None:  # slice 069 (BT-01) / 085 (§5)
    # A running env of a samba-composed deployment surfaces the /work share as a single copyable
    # <code> body line (not a button) in the Windows UNC form \\<host>\work — no username and
    # no smb:// scheme. (The escaping of the host is pinned by the next test.)
    env = ready_env("e-1")
    assert env.endpoints.host == "e-1.home"
    assert env.capabilities.samba.enabled
    msg = render.env_detail(env)
    assert "Files (SMB): <code>\\\\e-1.home\\work</code>" in msg.text
    assert "smb://" not in msg.text
    assert "pvginkel@" not in msg.text


def test_env_detail_samba_line_is_on_the_address_of_an_env_without_a_dns_name() -> None:
    # The line goes by the one host the controller says the env is reached at, never by the name: an
    # env without one is reached at its address.
    env = ready_env("e-1").model_copy(
        update={
            "endpoints": Endpoints(host="192.0.2.37", dns_name=None, loadBalancerIP="2001:db8::37")
        }
    )
    assert "Files (SMB): <code>\\\\192.0.2.37\\work</code>" in render.env_detail(env).text


def test_env_detail_samba_line_escapes_the_host() -> None:  # slice 085 (§5)
    # The line's delimiters changed, not its escaping: the host is still untrusted text going into
    # an HTML message, so it goes through esc() like every other body string. A `\` is not an HTML
    # entity, which is exactly why this needs pinning — the previous smb:// form was never covered
    # either, so a future edit could drop the escape from the f-string with the suite still green.
    env = ready_env("e-1").model_copy(
        update={
            "endpoints": Endpoints(host="a&b<c>.home", dns_name=None, loadBalancerIP="192.0.2.37")
        }
    )
    msg = render.env_detail(env)
    assert "Files (SMB): <code>\\\\a&amp;b&lt;c&gt;.home\\work</code>" in msg.text
    assert "a&b<c>" not in msg.text  # never the raw form


def test_env_detail_samba_absent_when_capability_disabled() -> None:  # slice 085 (§5, D170)
    # The deployment-wide signal is the first gate: when the controller composed no Samba sidecar
    # into env pods there is nothing to mount, so a running env that is reached at a host still
    # shows no line at all — the line is absent, not dead.
    env = make_env("e-1", status=EnvStatus.running, samba_enabled=False)
    assert env.endpoints.host  # the two older gates would both pass
    msg = render.env_detail(env)
    assert "Files (SMB)" not in msg.text
    assert "\\\\" not in msg.text


def test_env_detail_samba_absent_on_non_running_env() -> None:  # slice 069 (BT-01)
    # The share is only reachable while the pod is up, so the samba line stays gated on `running`
    # on top of the capability signal — a stopped env (which keeps its host) shows no line.
    env = make_env("e-1", status=EnvStatus.stopped)
    assert env.capabilities.samba.enabled  # the capability gate would pass
    assert env.endpoints.host  # a stopped env is still reached at its host
    msg = render.env_detail(env)
    assert "\\\\" not in msg.text
    assert "Files (SMB)" not in msg.text


def test_env_detail_samba_absent_on_a_running_env_without_a_host() -> None:  # slice 069 (BT-01)
    # The additional guard: on a running env that is reached at nothing yet, the block is skipped
    # rather than rendering a broken/half UNC path.
    env = ready_env("e-1").model_copy(update={"endpoints": Endpoints(host=None, dns_name=None)})
    assert env.capabilities.samba.enabled  # the capability gate would pass
    msg = render.env_detail(env)
    assert "\\\\" not in msg.text
    assert "Files (SMB)" not in msg.text


# --- slice 170: the Open button --------------------------------------------------------

_SSH_OPEN_URL = "https://kubecoder.home/environments/e-1/ssh/open"


def _ssh_env(status: EnvStatus = EnvStatus.running, url: str | None = _SSH_OPEN_URL) -> Environment:
    """An env of an sshd-composed deployment whose transport is up: the controller surfaces the
    https `ssh/open` redirect exactly while the in-pod sshd is `running`."""
    return make_env(
        "e-1",
        status=status,
        sshd_enabled=True,
        sshd_state="running" if url else "failed",
        sshd_url=url,
    )


def test_running_detail_with_ssh_renders_open_url_button() -> None:  # slice 170 (V01)
    # The Open control is a URL button on the controller's surfaced https redirect — no callback,
    # so the tap opens the Remote-SSH deep link client-side and never reaches the bot.
    rows = render.env_detail(_ssh_env()).buttons
    open_btn = rows[0][0]
    assert open_btn.text == "Open"
    assert open_btn.url == _SSH_OPEN_URL
    assert open_btn.callback_data is None
    assert not any(b.url and b.url.startswith("ssh://") for row in rows for b in row)


def test_running_detail_with_ssh_reshapes_the_rows() -> None:  # slice 170 (BT-06)
    # The seventh non-back control flips the keyboard's parity, so the back control pairs off:
    # Open sits beside the tunnel button (the two ways in) and Sessions rides the bottom row with
    # « Back. The destructive and housekeeping pairs are untouched, and no row stands alone.
    msg = render.env_detail(_ssh_env())
    assert [[b.text for b in row] for row in msg.buttons] == [
        ["Open", "Start tunnel"],
        ["Stop", "Delete"],
        ["Restart", "Rename"],
        ["Sessions", "« Back"],
    ]
    assert [b.callback_data for b in msg.buttons[3]] == [
        cb(render.CB_SESSIONS, "e-1"),
        cb(render.CB_MENU, "ls"),
    ]
    assert [row for row in msg.buttons if len(row) == 1] == []


def test_running_detail_without_ssh_url_keeps_todays_keyboard() -> None:  # slice 170
    # No surfaced url — the transport is down, or the deployment carries no sshd at all — and the
    # keyboard is exactly the one a pre-slice env renders: no Open control, Sessions back in the
    # top row, « Back on its own.
    for env in (_ssh_env(url=None), make_env("e-1", status=EnvStatus.running)):
        msg = render.env_detail(env)
        assert [[b.text for b in row] for row in msg.buttons] == [
            ["Start tunnel", "Sessions"],
            ["Stop", "Delete"],
            ["Restart", "Rename"],
            ["« Back"],
        ]


def test_no_detail_keyboard_with_ssh_has_more_than_one_single_button_row() -> None:  # BT-06
    # The layout invariant holds with the transport up too: a stale snapshot can carry the url on
    # any status, and only the running keyboard renders the control at all.
    for status in EnvStatus:
        msg = render.env_detail(_ssh_env(status=status))
        assert len([row for row in msg.buttons if len(row) == 1]) <= 1, status
        if status != EnvStatus.running:
            assert "Open" not in [b.text for row in msg.buttons for b in row], status


# --- slice 171: the tunnel control follows the deployment switch ------------------------


def _tunnel_texts(msg: render.RenderedMessage) -> list[str]:
    return [t for t in _flat_text(msg) if "tunnel" in t.lower()]


def test_running_detail_without_the_tunnel_offers_no_control() -> None:  # slice 171 (V06)
    # A deployment that composes no tunnel — the default both stages run after this slice —
    # renders no tunnel control on any env card: the start route would answer 409 there, so the
    # button could not work. The four remaining controls plus Sessions come to an odd count, so
    # Sessions pairs off with « Back and the keyboard is three rows.
    msg = render.env_detail(make_env("e-1", status=EnvStatus.running, tunnel_enabled=False))
    assert cb(render.CB_TUNNEL, "e-1") not in _flat_data(msg)
    assert _tunnel_texts(msg) == []
    assert [[b.text for b in row] for row in msg.buttons] == [
        ["Stop", "Delete"],
        ["Restart", "Rename"],
        ["Sessions", "« Back"],
    ]


@pytest.mark.parametrize("state", list(TunnelState))
def test_disabled_tunnel_hides_the_control_in_every_state(state: TunnelState) -> None:  # V06
    # The deployment switch is the outer gate: a stale snapshot carrying any tunnel state — an
    # `active` one with a surfaced url included — still renders no control once the deployment
    # composes none.
    env = make_env(
        "e-1",
        status=EnvStatus.running,
        tunnel_enabled=False,
        tunnel_state=state.value,
        tunnel_url="https://kubecoder-a3efb1.home/tunnel",
    )
    msg = render.env_detail(env)
    assert _tunnel_texts(msg) == []
    assert cb(render.CB_TUNNEL, "e-1") not in _flat_data(msg)
    # non-vacuous: the same snapshot on an enabled deployment does render a control
    enabled = make_env(
        "e-1",
        status=EnvStatus.running,
        tunnel_state=state.value,
        tunnel_url="https://kubecoder-a3efb1.home/tunnel",
    )
    assert _tunnel_texts(render.env_detail(enabled)) != []


def test_running_detail_without_the_tunnel_keeps_open_beside_sessions() -> None:  # slice 171
    # With the ssh transport up and no tunnel, Open is the single entry control, so it takes the
    # top row beside Sessions — the shape the tunnel control held before this slice — and « Back
    # goes back to its lone bottom row.
    env = make_env(
        "e-1",
        status=EnvStatus.running,
        tunnel_enabled=False,
        sshd_enabled=True,
        sshd_state="running",
        sshd_url=_SSH_OPEN_URL,
    )
    msg = render.env_detail(env)
    assert [[b.text for b in row] for row in msg.buttons] == [
        ["Open", "Sessions"],
        ["Stop", "Delete"],
        ["Restart", "Rename"],
        ["« Back"],
    ]


@pytest.mark.parametrize("ssh_up", [True, False])
@pytest.mark.parametrize("tunnel_enabled", [True, False])
def test_running_keyboard_never_has_two_lone_rows(ssh_up: bool, tunnel_enabled: bool) -> None:
    # The layout invariant across all four entry-control combinations (slice 170's Open × slice
    # 171's tunnel switch): at most one row holds a single button, and every non-back control is
    # still offered exactly once.
    env = make_env(
        "e-1",
        status=EnvStatus.running,
        tunnel_enabled=tunnel_enabled,
        sshd_enabled=ssh_up,
        sshd_state="running" if ssh_up else "disabled",
        sshd_url=_SSH_OPEN_URL if ssh_up else None,
    )
    msg = render.env_detail(env)
    assert len([row for row in msg.buttons if len(row) == 1]) <= 1
    texts = _flat_text(msg)
    assert len(texts) == len(set(texts))
    assert {"Stop", "Delete", "Restart", "Rename", "Sessions", "« Back"} <= set(texts)
    assert ("Open" in texts) is ssh_up
    assert bool(_tunnel_texts(msg)) is tunnel_enabled


def test_stopped_detail_has_start_delete() -> None:
    msg = render.env_detail(make_env(status=EnvStatus.stopped))
    data = _flat_data(msg)
    assert any(d.startswith(render.CB_START) for d in data)
    assert any(d.startswith(render.CB_DELETE + ":") for d in data)
    assert not any(d.startswith(render.CB_STOP + ":") for d in data)


def test_stopped_detail_bottom_row_is_reset_and_back() -> None:  # BT-01 (slice 052)
    # The stopped keyboard keeps its top row (Start + Delete); Reset now pairs with Rename, and the
    # back control takes its own bottom row (one lone row — allowed).
    msg = render.env_detail(make_env("e-1", status=EnvStatus.stopped))
    rows = [[b.callback_data for b in row] for row in msg.buttons]
    assert rows == [
        [cb(render.CB_START, "e-1"), cb(render.CB_DELETE, "e-1")],
        [cb(render.CB_RESET, "e-1"), cb(render.CB_RENAME, "e-1")],
        [cb(render.CB_MENU, "ls")],
    ]


def test_reset_offered_only_on_stopped() -> None:  # BT-01
    # Reset is offered on the stopped keyboard and NO other status (running, error,
    # provisioning, starting, stopping, deleting all omit it).
    for status in EnvStatus:
        env = make_env("e-1", status=status)
        data = _flat_data(render.env_detail(env))
        has_reset = any(d.startswith(render.CB_RESET + ":") for d in data)
        assert has_reset == (status == EnvStatus.stopped), status


def test_error_detail_has_retry_and_shows_reason() -> None:
    env = make_env(
        status=EnvStatus.error,
        issues=[env_issue(IssueSeverity.error, "Bring-up failed", "clone failed")],
    )
    msg = render.env_detail(env)
    assert "clone failed" in msg.text
    assert any(d.startswith(render.CB_START) for d in _flat_data(msg))  # Retry == start


@pytest.mark.parametrize(
    "status",
    [EnvStatus.provisioning, EnvStatus.starting],
)
def test_transient_detail_offers_kill_delete_back(status: EnvStatus) -> None:  # BT-02 / RE-01
    # Escape hatch: a stuck provisioning/starting env exposes Kill + Delete + back so the operator
    # can recover from the bot (Kill force-removes the pod, which the controller accepts from these
    # states). Stop is NOT offered here — it is replaced by Kill. No manual-refresh callback — the
    # message updates off the stream path.
    env = make_env("e-1", status=status)
    data = _flat_data(env_detail := render.env_detail(env))
    assert cb(render.CB_KILL, "e-1") in data  # Kill control present
    assert cb(render.CB_STOP, "e-1") not in data  # Stop replaced by Kill on a transitional state
    assert cb(render.CB_DELETE, "e-1") in data  # Delete control present
    assert cb(render.CB_MENU, "ls") in data  # « Back to the env list
    assert cb(render.CB_ENV, "e-1") not in data  # no manual-refresh re-fetch
    # two rows: [Kill, Delete] / [Rename, « Back] — three non-back controls, so the back control
    # pairs off rather than taking a lone row (pinned exactly in the row-shape test below).
    assert len(env_detail.buttons) == 2


def test_stopping_detail_offers_kill_back_no_delete() -> None:  # BT-02 (slice 052)
    # A stopping env is already on its way to stopped (where Delete lives), so it offers only the
    # Kill escape hatch + Rename and NO Delete — deleting mid-stop is a needless race. Kill pairs
    # with Rename so the back control takes its own bottom row. provisioning / starting still offer
    # Delete (asserted above).
    env = make_env("e-1", status=EnvStatus.stopping)
    msg = render.env_detail(env)
    rows = [[b.callback_data for b in row] for row in msg.buttons]
    assert rows == [
        [cb(render.CB_KILL, "e-1"), cb(render.CB_RENAME, "e-1")],
        [cb(render.CB_MENU, "ls")],
    ]
    data = _flat_data(msg)
    assert not any(d.startswith(render.CB_DELETE) for d in data)  # no Delete on a stopping env
    assert not any(d.startswith(render.CB_STOP) for d in data)  # Stop replaced by Kill
    assert cb(render.CB_ENV, "e-1") not in data  # no manual-refresh re-fetch


def test_provisioning_starting_still_offer_delete() -> None:  # BT-02
    # The split of stopping out of the shared fallthrough must leave provisioning / starting
    # unchanged — they keep Delete as the slice-023 stuck-env escape hatch.
    for status in (EnvStatus.provisioning, EnvStatus.starting):
        data = _flat_data(render.env_detail(make_env("e-1", status=status)))
        assert cb(render.CB_DELETE, "e-1") in data, status


def test_running_detail_keeps_stop_not_kill() -> None:  # BT-02
    # A running env keeps Stop (now the confirm trigger) and never offers Kill — a graceful stop is
    # what a healthy env wants, and Kill belongs where that stop is failing (the transitional
    # states) or where the env must reach `stopped` to be repaired (error, slice 095).
    data = _flat_data(render.env_detail(make_env("e-1", status=EnvStatus.running)))
    assert cb(render.CB_STOP, "e-1") in data
    assert not any(d.startswith(render.CB_KILL) for d in data)


def test_kill_offered_on_transitional_states_and_error() -> None:  # BT-02 / TS-03 (slice 095)
    # Kill appears on exactly stopping/starting/provisioning (the stuck-env escape hatch) AND error
    # (the route back to a stopped env, from where Reset is offered), and NO other status: running
    # keeps Stop, a stopped env has nothing to kill, and a deleting env would only be refused (the
    # controller 409s a Kill while op==delete).
    offered = {
        EnvStatus.stopping,
        EnvStatus.starting,
        EnvStatus.provisioning,
        EnvStatus.error,
    }
    for status in EnvStatus:
        env = make_env("e-1", status=status)
        data = _flat_data(render.env_detail(env))
        has_kill = any(d.startswith(render.CB_KILL + ":") for d in data)
        assert has_kill == (status in offered), status


def test_deleting_detail_offers_delete_back_no_kill() -> None:  # BT-02 / RE-01
    # A `deleting` env gets Delete (re-trigger teardown) + back on ONE row, but NO Kill: the
    # controller 409s a Kill while op==delete, so a Kill button there could only refuse. The two
    # controls share a row so the keyboard holds no single-button row (BT-05).
    env = make_env("e-1", status=EnvStatus.deleting)
    msg = render.env_detail(env)
    rows = [[b.callback_data for b in row] for row in msg.buttons]
    assert rows == [[cb(render.CB_DELETE, "e-1"), cb(render.CB_MENU, "ls")]]
    data = _flat_data(msg)
    assert not any(d.startswith(render.CB_KILL) for d in data)  # no Kill on a deleting env
    assert not any(d.startswith(render.CB_STOP) for d in data)  # no Stop on a deleting env
    assert cb(render.CB_ENV, "e-1") not in data  # no manual-refresh re-fetch


def test_no_detail_keyboard_has_more_than_one_single_button_row() -> None:  # BT-06
    # General layout rule: an env-detail keyboard holds AT MOST one single-button row. The
    # deleting keyboard (the one that used to violate this) now reads [Delete, « Back].
    for status in EnvStatus:
        env = make_env("e-1", status=status)
        msg = render.env_detail(env)
        single_button_rows = [row for row in msg.buttons if len(row) == 1]
        assert len(single_button_rows) <= 1, status
    # the deleting keyboard specifically reads [Delete, « Back] — one two-button row, no lone rows.
    deleting = render.env_detail(make_env("e-1", status=EnvStatus.deleting))
    labels = [[b.text for b in row] for row in deleting.buttons]
    assert labels == [["Delete", "« Back"]]


# --- slice 052: the Rename control + display label -------------------------------------


def test_error_detail_rows_are_recovery_then_housekeeping() -> None:  # TS-03 (slice 095)
    # The error keyboard offers Kill (slice 095): the two recovery controls (Retry, Kill) take the
    # top row, the two housekeeping controls (Delete, Rename) the second, and the back control its
    # own bottom row — one lone row, allowed (the four non-back controls come in an even count).
    env = make_env("e-1", status=EnvStatus.error)
    msg = render.env_detail(env)
    rows = [[b.callback_data for b in row] for row in msg.buttons]
    assert rows == [
        [cb(render.CB_START, "e-1"), cb(render.CB_KILL, "e-1")],
        [cb(render.CB_DELETE, "e-1"), cb(render.CB_RENAME, "e-1")],
        [cb(render.CB_MENU, "ls")],
    ]
    assert [[b.text for b in row] for row in msg.buttons] == [
        ["Retry", "Kill"],
        ["Delete", "Rename"],
        ["« Back"],
    ]


def test_error_kill_routes_to_confirm_flow() -> None:  # TS-03 (slice 095)
    # The Kill control on the error keyboard carries CB_KILL (which raises the kill confirmation),
    # NOT CB_KILL_OK — so tapping Kill on an errored env never kills it outright; it inherits the
    # existing confirm dialog, exactly as Kill does on the transitional states.
    data = _flat_data(render.env_detail(make_env("e-1", status=EnvStatus.error)))
    assert cb(render.CB_KILL, "e-1") in data
    assert not any(d.startswith(render.CB_KILL_OK) for d in data)


@pytest.mark.parametrize("status", [EnvStatus.provisioning, EnvStatus.starting])
def test_transient_detail_pairs_rename_with_back(status: EnvStatus) -> None:  # TS-03-01 (slice 052)
    # provisioning / starting → [Kill, Delete] / [Rename, « Back]: Rename pairs with the back
    # control so there is no lone row (Kill + Delete come in an even count).
    msg = render.env_detail(make_env("e-1", status=status))
    rows = [[b.callback_data for b in row] for row in msg.buttons]
    assert rows == [
        [cb(render.CB_KILL, "e-1"), cb(render.CB_DELETE, "e-1")],
        [cb(render.CB_RENAME, "e-1"), cb(render.CB_MENU, "ls")],
    ]


def test_rename_offered_on_every_status_except_deleting() -> None:  # TS-03-01 / TS-03-02
    # A Rename control (CB_RENAME) is reachable from the env detail in every non-deleting status;
    # the deleting keyboard offers no Rename (it stays [Delete, « Back]).
    for status in EnvStatus:
        env = make_env("e-1", status=status)
        data = _flat_data(render.env_detail(env))
        has_rename = cb(render.CB_RENAME, "e-1") in data
        assert has_rename == (status != EnvStatus.deleting), status


def test_rename_prompt_is_clear_and_back_row() -> None:  # TS-03-03 (slice 052)
    # The rename prompt is a CAPTURE (no affirmative Yes button): one two-button row
    # [Clear, « Back]; Clear carries CB_RENAME_CLEAR, the back reads « Back and routes to detail.
    msg = render.rename_prompt("e-1", "My Env")
    assert [[b.text for b in row] for row in msg.buttons] == [["Clear", "« Back"]]
    assert [b.callback_data for b in msg.buttons[0]] == [
        cb(render.CB_RENAME_CLEAR, "e-1"),
        cb(render.CB_ENV, "e-1"),
    ]
    assert len([row for row in msg.buttons if len(row) == 1]) == 0  # no lone rows
    assert "My Env" in msg.text  # the prompt names what is being renamed


def test_display_label_named_returns_name() -> None:  # TS-01-01
    assert render.display_label(make_env("e-1", name="My Env")) == "My Env"


def test_display_label_unnamed_falls_back_to_env_id() -> None:  # TS-01-02
    assert render.display_label(make_env("e-1", name=None)) == "e-1"


def test_display_label_or_treats_empty_string_as_unset() -> None:  # TS-01-03
    # The fallback rule lives ONLY here: both None and the empty string resolve to the env_id.
    assert render.display_label_or("", "e-1") == "e-1"
    assert render.display_label_or(None, "e-1") == "e-1"
    assert render.display_label_or("My Env", "e-1") == "My Env"


def test_env_list_label_is_name_or_env_id() -> None:  # TS-02-01
    named = make_env("e-1", name="My Env")
    unnamed = make_env("e-2", name=None)
    msg = render.env_list([named, unnamed])
    # the named env's button shows its name; the unnamed env's shows its env_id; both buttons still
    # carry cb(CB_ENV, env_id).
    texts = _flat_text(msg)
    assert any("My Env" in t for t in texts)
    assert any("e-2" in t for t in texts)
    data = _flat_data(msg)
    assert cb(render.CB_ENV, "e-1") in data
    assert cb(render.CB_ENV, "e-2") in data


def test_env_detail_named_shows_name_title_and_secondary_env_id() -> None:  # TS-02-02
    msg = render.env_detail(make_env("e-1", name="My Env", status=EnvStatus.running))
    assert "<b>My Env</b>" in msg.text  # the bold title is the name
    assert "e-1" in msg.text  # env_id carried on a secondary identifier line
    # the repo · ref · profile meta line is unchanged
    assert "pvginkel/DesignAssistant · develop · claude-dev" in msg.text


def test_env_detail_unnamed_suppresses_secondary_env_id_line() -> None:  # TS-02-03
    # An unnamed env's title is the env_id, and the env_id is NOT printed twice — there is exactly
    # one bold env_id line and no separate secondary identifier line. (The env_id also rides inside
    # the running env's samba host, which is not a duplicate bare-identifier line.)
    msg = render.env_detail(make_env("e-1", name=None, status=EnvStatus.running))
    lines = msg.text.splitlines()
    assert "<b>e-1</b>" in lines  # the bold env-id title line
    assert "e-1" not in lines  # no separate bare secondary identifier line


def test_confirms_name_the_resolved_label() -> None:  # TS-02-04
    # Each confirm body names the passed-in resolved label; the cancel still routes to the detail.
    for render_fn in (
        render.delete_confirm,
        render.reset_confirm,
        render.stop_confirm,
        render.kill_confirm,
    ):
        msg = render_fn("e-1", "My Env")
        assert "My Env" in msg.text
        assert cb(render.CB_ENV, "e-1") in _flat_data(msg)


def test_agent_notification_scoping_label_is_resolved() -> None:  # TS-02-06
    named = render.agent_notification("My Env", "build done")
    assert named.text == "<b>My Env</b>\nbuild done"  # message body verbatim
    unnamed = render.agent_notification("e-1", "build done")
    assert "<b>e-1</b>" in unnamed.text


def test_agent_notification_degraded_escapes_markup_and_keeps_chrome() -> None:  # R2
    # The degrade fallback HTML-escapes the agent body (so broken markup can't raise) while
    # keeping the same scoping header as the verbatim view, and no control either.
    msg = render.agent_notification_degraded("My Env", "oops <b>unterminated")
    assert "<b>My Env</b>" in msg.text  # scoping header still uses real markup
    assert "&lt;b&gt;unterminated" in msg.text  # agent markup neutralised
    assert "<b>unterminated" not in msg.text  # raw agent tag is gone
    assert msg.buttons == []  # no Open: no alert navigates


def test_agent_notification_degraded_clamps_over_length_body() -> None:  # R2
    # An over-length agent body is clamped to the notification budget so the whole message fits
    # Telegram's ~4096-char limit; the clamp marks the cut with a literal "…".
    msg = render.agent_notification_degraded("e-1", "x" * 8000)
    assert len(msg.text) < 4096
    assert msg.text.endswith("…")


# --- the two-ended clamp: EnvIssue.detail + the status_reason rider ----------------------


def test_clamp_both_ends_keeps_the_opening_and_the_closing() -> None:
    # A producer writes its remedy as the detail's LAST sentence, so a keep-start cut drops exactly
    # the instruction the operator came for while the environment is failing. The two-ended cut
    # keeps both ends and elides the middle, marking that one cut.
    raw = "L" * 200 + "M" * 5000 + "R" * 150
    out = render._clamp_escaped(raw, 400, keep="both")
    assert len(out) <= 400
    assert out.count("…") == 1
    head, tail = out.split("…")
    assert raw.startswith(head) and raw.endswith(tail)
    assert "M" * 5000 not in out


def test_shrink_to_fit_keeps_the_longest_slice_that_fits() -> None:
    # The fit is exact, not an estimate: esc() grows monotonically with the slice, so the longest
    # prefix (or suffix) fitting the budget is well defined and that is what comes back. Scaling
    # the escaped overshoot back to raw chars instead under-keeps on this payload — the ten
    # 6x-expanding quotes are charged against the plain characters taken off the other end, and
    # what the two-ended cut spends that imprecision on is its closing sentence.
    raw = "a" * 100 + '"' * 10
    assert render._shrink_to_fit(raw, 100, from_start=False) == "a" * 100
    assert render._shrink_to_fit(raw[::-1], 100, from_start=True) == "a" * 100


def test_clamp_both_ends_gives_the_tail_half_the_budget() -> None:
    # How much of the budget the tail keeps is the decision the mode turns on. The tail takes half
    # the body budget, and the binding cases are the two budgets it ships under: a 95-char remedy
    # on the 200-char status_reason rider (`upgrade_roll._undeletable_pod_error`, the longest an
    # EnvIssue.detail promoted there closes on) and a 135-char one on the 400-char per-entry detail
    # budget (`store._recovery_mode_detail`). Each survives WHOLE, which is the point of the mode.
    # The elided middle is run both plain and escape-heavy: the tail share is counted in RENDERED
    # chars, so how far the middle expands must not come off the remedy.
    for budget, remedy_len in (
        (render._STATUS_REASON_BUDGET, 95),
        (render._ISSUE_DETAIL_BUDGET, 135),
    ):
        remedy = "R" * remedy_len
        for middle in ("x" * 5000, '<&"' * 1600):
            out = render._clamp_escaped(middle + remedy, budget, keep="both")
            assert out.endswith(remedy)
            assert len(out) <= budget


def test_clamp_both_ends_is_entity_safe() -> None:
    # The escaping discipline is unchanged from the one-ended cuts: slice the RAW string and
    # re-escape, never cut escaped HTML — a cut inside `&quot;` would put garbage on the card. Fed
    # a payload where every character expands 6x, both kept ends hold whole entities only, and the
    # ESCAPED result still fits the budget.
    out = render._clamp_escaped('"' * 5000, 400, keep="both")
    assert len(out) <= 400
    assert out.count("…") == 1
    assert out.replace("&quot;", "") == "…"


# --- D165: the generic issues renderer on the env card ----------------------------------


def test_env_detail_renders_error_and_warning_entries() -> None:  # CT-08
    # Both severities render through the ONE generic path, each as a `<b>{Severity}:</b> {title}`
    # line with its optional detail after an em-dash.
    env = make_env(
        "e-1",
        status=EnvStatus.error,
        issues=[
            env_issue(IssueSeverity.error, "Bring-up failed", "image pull backoff"),
            env_issue(IssueSeverity.warning, "Leftover repository copies", "Lib, Shared"),
        ],
    )
    lines = _issue_lines(render.env_detail(env).text)
    assert lines == [
        f"{_ERROR_LEAD} Bring-up failed — image pull backoff",
        f"{_WARNING_LEAD} Leftover repository copies — Lib, Shared",
    ]


def test_env_detail_issue_without_detail_renders_title_only() -> None:  # CT-08
    # `detail` omitted is normal — a title-only entry renders cleanly, with no dangling separator.
    env = make_env("e-1", status=EnvStatus.running, issues=[env_issue(title="Pod restarted")])
    assert _issue_lines(render.env_detail(env).text) == [f"{_WARNING_LEAD} Pod restarted"]


def test_env_detail_issue_time_rendered_only_when_present() -> None:  # CT-20
    # `time` is set for a RECORDED entry and null for a live re-derived one; a renderer that
    # assumed it present would crash on every warning the controller re-derives per read.
    recorded = env_issue(
        IssueSeverity.error, "Bring-up failed", "boom", datetime(2026, 7, 18, 10, 5, tzinfo=UTC)
    )
    env = make_env("e-1", status=EnvStatus.error, issues=[recorded, env_issue()])
    lines = _issue_lines(render.env_detail(env).text)
    assert lines[0] == f"{_ERROR_LEAD} Bring-up failed — boom (2026-07-18 10:05 UTC)"
    assert lines[1] == f"{_WARNING_LEAD} Pod restarted"  # no stamp, no empty parens


def test_env_detail_issue_time_is_normalised_to_utc() -> None:
    # An entry's `time` is a wire datetime that may carry any offset; the stamp says UTC, so it is
    # converted rather than formatted in whatever offset arrived.
    at = datetime(2026, 7, 18, 12, 5, tzinfo=timezone(timedelta(hours=2)))
    env = make_env("e-1", status=EnvStatus.error, issues=[env_issue(title="T", time=at)])
    assert "(2026-07-18 10:05 UTC)" in render.env_detail(env).text


def test_env_detail_no_issues_renders_no_section() -> None:  # CT-01 render side
    # `[]` is the normal empty case: no section, no header, no empty-state line.
    text = render.env_detail(make_env("e-1", status=EnvStatus.running)).text
    assert _issue_lines(text) == []
    assert "Error:" not in text and "Warning:" not in text


def test_env_detail_warning_shows_on_a_running_env() -> None:  # CT-08 — the dropped-gate net
    # The retired `last_error` block was gated on `status == error`. Losing that gate is the POINT:
    # dead weight and pod restarts are warnings on a perfectly healthy env, so a running env with a
    # warning must show it.
    env = make_env("e-1", status=EnvStatus.running, issues=[dead_weight_issue("Lib")])
    text = render.env_detail(env).text
    assert text.startswith(f"{render._ISSUE_SEVERITY_ICON[IssueSeverity.warning]} <b>Running</b>")
    assert f"{_WARNING_LEAD} Leftover repository copies" in text


def test_env_detail_severity_leads_carry_the_glyph_and_the_word() -> None:  # #477
    # The operator's ruling (2026-08-07) overrules BT-06's word-only lead: each issue line leads
    # with its severity glyph AND the bold word. Pinned as code points, because the warning
    # triangle's emoji variation selector is invisible in the source.
    env = make_env(
        "e-1",
        status=EnvStatus.error,
        issues=[
            env_issue(IssueSeverity.error, "Bring-up failed"),
            env_issue(IssueSeverity.warning, "Pod restarted"),
        ],
    )
    assert _issue_lines(render.env_detail(env).text) == [
        "❌ <b>Error:</b> Bring-up failed",
        "⚠️ <b>Warning:</b> Pod restarted",
    ]


def test_env_detail_warning_heads_the_card_with_the_triangle() -> None:  # #477
    # The header icon is a function of the status AND the issues channel: a running env carrying a
    # warning must not head its card with the healthy ✅ while the body reports a problem. The
    # header's glyph is the same one the Warning line leads with.
    env = make_env("e-1", status=EnvStatus.running, issues=[dead_weight_issue("Lib")])
    text = render.env_detail(env).text
    assert text.splitlines()[0] == "⚠️ <b>Running</b>"
    assert render._STATUS_EMOJI[EnvStatus.running] not in text
    assert _issue_lines(text)[0].startswith("⚠️ ")


def test_env_detail_header_icon_keeps_the_status_where_no_warning_rides_it() -> None:  # #477
    # The triangle replaces the healthy ✅ and nothing else: the paused and the errored icons each
    # say something it would displace, and an error-only channel carries no warning to raise.
    def icon(env: Environment) -> str:
        return render.env_detail(env).text.split(" ", 1)[0]

    warned = [dead_weight_issue("Lib")]
    assert (
        icon(make_env("e-1", status=EnvStatus.stopped, issues=warned))
        == (render._STATUS_EMOJI[EnvStatus.stopped])
    )
    assert (
        icon(make_env("e-2", status=EnvStatus.error, issues=warned))
        == (render._STATUS_EMOJI[EnvStatus.error])
    )
    error_only = [env_issue(IssueSeverity.error, "Bring-up failed")]
    assert (
        icon(make_env("e-3", status=EnvStatus.running, issues=error_only))
        == (render._STATUS_EMOJI[EnvStatus.running])
    )


def test_env_list_row_heads_a_warning_env_with_the_same_triangle_its_card_does() -> None:  # #641
    # The row and the card read from one icon rule: a running env carrying a warning lists as
    # ⚠️, not ✅, because the list is where a warning would otherwise stay invisible until the
    # operator opens the card. The plain status still rides beside it as the row's word.
    env = make_env("e-1", status=EnvStatus.running, issues=[dead_weight_issue("Lib")])
    label = _flat_text(render.env_list([env]))[0]
    assert label.startswith("⚠️ ")
    assert label.endswith(" · running")
    assert label.split(" ", 1)[0] == render.env_detail(env).text.split(" ", 1)[0]


def test_env_list_row_icon_keeps_the_status_where_no_warning_rides_it() -> None:  # #641
    # The triangle displaces the healthy ✅ and nothing else — the same substitution the card
    # header makes, so the two never disagree.
    def icon(env: Environment) -> str:
        return _flat_text(render.env_list([env]))[0].split(" ", 1)[0]

    warned = [dead_weight_issue("Lib")]
    assert (
        icon(make_env("e-1", status=EnvStatus.stopped, issues=warned))
        == (render._STATUS_EMOJI[EnvStatus.stopped])
    )
    assert (
        icon(make_env("e-2", status=EnvStatus.error, issues=warned))
        == (render._STATUS_EMOJI[EnvStatus.error])
    )
    # An error-only channel on a running env carries no warning to raise: the row heads ✅, as its
    # card does, and the ❌ stays on the line that explains it.
    error_only = [env_issue(IssueSeverity.error, "Bring-up failed")]
    assert (
        icon(make_env("e-3", status=EnvStatus.running, issues=error_only))
        == (render._STATUS_EMOJI[EnvStatus.running])
    )
    assert (
        icon(make_env("e-4", status=EnvStatus.running)) == (render._STATUS_EMOJI[EnvStatus.running])
    )


def test_env_detail_issues_render_through_one_path_regardless_of_prose() -> None:  # CT-20
    # The renderer must not branch on issue IDENTITY — there is no `kind` to switch on, and
    # reconstructing one by string-matching titles would defeat the slice. Two entries differing
    # ONLY in their prose therefore render byte-identically apart from that prose.
    def line(title: str) -> str:
        issue = env_issue(IssueSeverity.warning, title, "Lib")
        env = make_env("e-1", status=EnvStatus.running, issues=[issue])
        return _issue_lines(render.env_detail(env).text)[0]

    for title in ("Leftover repository copies", "Pod restarted", "Anything at all"):
        assert line(title) == f"{_WARNING_LEAD} {title} — Lib"


def test_env_detail_issue_strings_are_escaped_and_clamped() -> None:
    # Both strings are producer-authored prose off the wire, so both go through _clamp_escaped like
    # every other untrusted body string: HTML-escaped, and clamped with the visible "…" marker.
    env = make_env(
        "e-1",
        status=EnvStatus.error,
        issues=[env_issue(IssueSeverity.error, "a<b>&", "p<a>th")],
    )
    assert f"{_ERROR_LEAD} a&lt;b&gt;&amp; — p&lt;a&gt;th" in render.env_detail(env).text

    # The two cuts differ, and that is the point: the title keeps its START, while the detail keeps
    # BOTH ends so the remedy sentence a producer closes on still reaches the operator.
    long = make_env(
        "e-1",
        status=EnvStatus.error,
        issues=[
            env_issue(
                IssueSeverity.error,
                "t" * 5000 + "TITLE-END",
                "OPENS HERE. " + "d" * 5000 + " CLOSES HERE.",
            )
        ],
    )
    line = _issue_lines(render.env_detail(long).text)[0]
    assert "t" * 5000 not in line and "d" * 5000 not in line
    assert line.count("…") == 2  # both the title and the detail carry the truncation marker
    assert "TITLE-END" not in line  # the title's end is what its keep-start cut drops
    assert "OPENS HERE." in line and line.endswith("CLOSES HERE.")


def test_env_detail_error_entry_adds_no_further_duplicate_of_the_rider() -> None:  # CT-26
    # The KNOWN, pre-existing wart: an errored env prints the recorded error's detail TWICE — once
    # as the header rider (the controller's `_curated_status_reason` returns that very detail) and
    # once in the body. Out of scope to fix, but this task must not make it a THIRD copy: the
    # retired body line printed `detail or title` (ONE string), so a renderer that printed the
    # error entry's title AND detail on separate lines would put the same text on screen again.
    # It prints them on one line, so the count stays at today's two.
    detail = "clone of pvginkel/Lib failed: exit 128"
    env = make_env(
        "e-1",
        status=EnvStatus.error,
        issues=[
            env_issue(IssueSeverity.error, "environment bring-up failed", detail),
        ],
    ).model_copy(update={"status_reason": detail})  # what _curated_status_reason returns
    text = render.env_detail(env).text
    assert text.count(detail) == 2
    assert text.splitlines()[0].endswith(f"— {detail}")  # the rider, untouched by this slice


def test_env_detail_many_issues_are_capped_with_a_tail() -> None:
    # The channel is a list the contract puts no length bound on, so the section carries its own
    # ceiling and summarizes the remainder — the card must not grow without limit.
    env = make_env(
        "e-1",
        status=EnvStatus.error,
        issues=[env_issue(IssueSeverity.warning, f"issue {i}", "d" * 300) for i in range(60)],
    )
    text = render.env_detail(env).text
    shown = len(_issue_lines(text))
    assert 0 < shown < 60
    assert f"… and {60 - shown} more" in text
    assert len(text) < 4096


# --- D165: the proactive issues notification --------------------------------------------


def test_issues_notification_renders_issues_with_one_cleanup_button() -> None:  # CT-15
    env = make_env(
        "e-1",
        status=EnvStatus.running,
        name="My Env",
        issues=[dead_weight_issue("pvginkel/A, pvginkel/B")],
        cleanup_pending=True,
    )
    msg = render.issues_notification(env)
    # exactly ONE control — the env-level bulk cleanup, env id inline
    assert _flat_data(msg) == [cb(render.CB_CLEANUP, "e-1")]
    assert _flat_text(msg) == ["Clean up"]
    # and NO env-detail nav: no alert navigates
    assert cb(render.CB_ENV, "e-1") not in _flat_data(msg)
    # the body heads with the display label and carries the SAME generic issue lines as the card
    assert msg.text.splitlines()[0] == "<b>My Env</b>"
    assert _issue_lines(msg.text) == [
        f"{_WARNING_LEAD} Leftover repository copies — Left over and no longer used: "
        "pvginkel/A, pvginkel/B. Cleaning up this environment removes them."
    ]


def test_issues_notification_without_cleanup_pending_is_terminal_no_button() -> None:  # CT-15
    # The post-cleanup re-render: nothing pending → no control at all. A terminal, button-less
    # message, exactly as the retired notification's 'cleaned' line was.
    env = make_env(
        "e-1",
        status=EnvStatus.running,
        name="My Env",
        issues=[env_issue(title="Pod restarted", detail="OOMKilled (exit 137)")],
    )
    msg = render.issues_notification(env)
    assert msg.buttons == []
    assert "My Env" in msg.text
    assert f"{_WARNING_LEAD} Pod restarted — OOMKilled (exit 137)" in msg.text


def test_issues_notification_with_nothing_left_says_so() -> None:
    # Cleaning up the last copy can empty the channel entirely; the re-render then says there is
    # nothing outstanding rather than leaving a bare label on screen.
    msg = render.issues_notification(make_env("e-1", status=EnvStatus.running, name="My Env"))
    assert msg.buttons == []
    assert msg.text == "<b>My Env</b>\nNo outstanding issues."


def test_issues_notification_escapes_operator_strings() -> None:
    env = make_env(
        "e-1",
        status=EnvStatus.running,
        name="a<b>&",
        issues=[env_issue(IssueSeverity.warning, "t<i>", "p<a>th")],
        cleanup_pending=True,
    )
    text = render.issues_notification(env).text
    assert "<b>a&lt;b&gt;&amp;</b>" in text  # the display label HTML-escaped
    assert "t&lt;i&gt; — p&lt;a&gt;th" in text  # the issue prose HTML-escaped


def test_issues_notification_stays_under_the_message_limit() -> None:
    # Bot-rendered alerts are escaped + budgeted at the source (there is no degrade path for
    # them), so a flooded channel must not produce an unsendable notification.
    env = make_env(
        "e-1",
        status=EnvStatus.running,
        issues=[env_issue(IssueSeverity.warning, "t" * 500, "d" * 2000) for _ in range(50)],
        cleanup_pending=True,
    )
    assert len(render.issues_notification(env).text) < 4096


# --- D205: the recovery mode as a fact beside the status --------------------------------


def test_env_detail_says_recovery_mode_beside_the_status() -> None:  # V12
    # A floor pod derives `running` like any healthy env, so the card's header is where the operator
    # learns it is NOT running what they declared.
    icon = render._STATUS_EMOJI[EnvStatus.running]
    header = render.env_detail(
        make_env("e-1", status=EnvStatus.running, mode=EnvMode.recovery)
    ).text.splitlines()[0]
    assert header == f"{icon} <b>Running</b> · <b>Recovery mode</b>"


def test_env_detail_normal_env_carries_no_mode_fact() -> None:  # V12
    header = render.env_detail(make_env("e-1", status=EnvStatus.running)).text.splitlines()[0]
    assert header == f"{render._STATUS_EMOJI[EnvStatus.running]} <b>Running</b>"


def test_env_detail_mode_fact_keys_off_the_field_not_the_issue_prose() -> None:  # V07 / CT-20
    # Both halves of "never off issue text": the fact rides an env whose channel is EMPTY — the mode
    # alone puts it there — and does NOT ride a normal env whose issue prose happens to name
    # recovery mode. Nothing here reconstructs a mechanism by string-matching an entry.
    bare = make_env("e-1", status=EnvStatus.running, mode=EnvMode.recovery, issues=[])
    assert "<b>Recovery mode</b>" in render.env_detail(bare).text
    impostor = make_env(
        "e-2",
        status=EnvStatus.running,
        issues=[
            env_issue(
                IssueSeverity.error,
                "The environment is in recovery mode",
                "KubeCoder refused this environment's configuration",
            )
        ],
    )
    assert "<b>Recovery mode</b>" not in render.env_detail(impostor).text


def test_env_detail_mode_fact_rides_the_status_word() -> None:  # V12
    # A running recovery env heads `Running` — true of a floor pod, and exactly the pretence the
    # mode ends. The rider sits after the status word.
    env = make_env("e-1", status=EnvStatus.running, mode=EnvMode.recovery)
    header = render.env_detail(env).text.splitlines()[0]
    icon = render._STATUS_EMOJI[EnvStatus.running]
    assert header == f"{icon} <b>Running</b> · <b>Recovery mode</b>"


def test_env_detail_mode_fact_survives_a_stopped_env_and_precedes_the_reason() -> None:  # V07
    # The mode is DURABLE state, not a property of the pod: a stopped recovery env still says so.
    # The status_reason rider follows it rather than displacing it.
    env = make_env("e-1", status=EnvStatus.stopped, mode=EnvMode.recovery).model_copy(
        update={"status_reason": "node drained"}
    )
    header = render.env_detail(env).text.splitlines()[0]
    assert header == (
        f"{render._STATUS_EMOJI[EnvStatus.stopped]} <b>Stopped</b> · <b>Recovery mode</b>"
        " — node drained"
    )


def test_env_list_row_marks_a_recovery_env_beside_its_status() -> None:  # V12
    labels = _flat_text(
        render.env_list(
            [
                make_env("e-1", status=EnvStatus.running),
                make_env("e-2", status=EnvStatus.stopped, mode=EnvMode.recovery),
            ]
        )
    )
    assert labels[0].endswith(" · running")
    assert "recovery" not in labels[0]
    # the mode reads BESIDE the status, not instead of it — a recovery env is still stopped
    assert labels[1].endswith(" · stopped · recovery")


def test_issues_notification_says_recovery_mode_under_the_label() -> None:  # V12
    env = make_env(
        "e-1",
        name="My Env",
        status=EnvStatus.running,
        mode=EnvMode.recovery,
        issues=[
            env_issue(IssueSeverity.error, "The environment is in recovery mode", "refused: x")
        ],
        cleanup_pending=True,
    )
    text = render.issues_notification(env).text
    assert text.splitlines()[:2] == ["<b>My Env</b>", "<b>Recovery mode</b>"]
    # and the refusal still arrives through the ONE generic channel below it, not a bespoke block
    assert _issue_lines(text) == [f"{_ERROR_LEAD} The environment is in recovery mode — refused: x"]


def test_issues_notification_normal_env_carries_no_mode_line() -> None:  # V12
    msg = render.issues_notification(make_env("e-1", name="My Env", status=EnvStatus.running))
    assert msg.text == "<b>My Env</b>\nNo outstanding issues."


# --- the env-failed and involuntary-restart alerts ---------------------------------------


def test_env_failed_notification_is_one_line_with_the_reason() -> None:  # 241 §4.1 P2
    env = make_env("e-1", status=EnvStatus.error, name="My Env").model_copy(
        update={"status_reason": "image pull failed"}
    )
    msg = render.env_failed_notification(env)
    assert msg.text == "❌ My Env failed: image pull failed"
    assert msg.buttons == []


def test_env_failed_notification_adds_the_first_error_issue_line() -> None:  # 241 §4.1 P2
    # Only the first ERROR-severity entry, whatever warnings precede or follow it.
    env = make_env(
        "e-1",
        status=EnvStatus.error,
        issues=[
            env_issue(IssueSeverity.warning, "Pod restarted"),
            env_issue(IssueSeverity.error, "Bring-up failed", "clone failed"),
            env_issue(IssueSeverity.error, "Second error"),
        ],
    ).model_copy(update={"status_reason": "bring-up failed"})
    msg = render.env_failed_notification(env)
    assert msg.text.splitlines() == [
        "❌ e-1 failed: bring-up failed",
        f"{_ERROR_LEAD} Bring-up failed — clone failed",
    ]


def test_env_failed_notification_without_a_reason_or_an_error_is_the_bare_line() -> None:
    env = make_env("e-1", status=EnvStatus.error, issues=[env_issue(IssueSeverity.warning)])
    assert render.env_failed_notification(env).text == "❌ e-1 failed"


def test_env_failed_notification_escapes_and_clamps_the_reason() -> None:
    env = make_env("e-1", status=EnvStatus.error, name="<i>x</i>").model_copy(
        update={"status_reason": "<b>" + "R" * 5000}
    )
    text = render.env_failed_notification(env).text
    assert text.startswith("❌ &lt;i&gt;x&lt;/i&gt; failed: &lt;b&gt;")
    assert len(text) < 4096


def test_restart_notification_states_the_reason_on_one_line() -> None:  # #349 / 241 §4.1 P4
    msg = render.restart_notification(restarted_env("e-1", reason="OOMKilled", exit_code=137))
    # the label + the controller's own reason wording, no curation of the k8s token
    assert msg.text == "🔁 e-1 restarted: OOMKilled (exit 137)"
    assert msg.buttons == []  # no Open: no alert navigates


def test_restart_notification_omits_an_absent_exit_code() -> None:  # #349
    # An involuntary termination need not report an exit code — the reason renders alone rather
    # than with an empty "(exit )".
    msg = render.restart_notification(restarted_env("e-1", reason="Evicted", exit_code=None))
    assert msg.text == "🔁 e-1 restarted: Evicted"


def test_restart_notification_without_a_reason_still_renders() -> None:  # #349
    # The bot alerts a restart only for a pod reporting a reason, but it renders what arrives: a
    # snapshot with no pod at all (a stopped env) must not raise — it states the event.
    env = make_env("e-1", status=EnvStatus.running, name="My Env")
    assert env.pod is None
    msg = render.restart_notification(env)
    assert msg.text == "🔁 My Env restarted"
    assert msg.buttons == []


def test_restart_notification_escapes_and_clamps_the_reason() -> None:  # #349
    # The reason is producer-authored prose off the wire like any other: escaped, and bounded so a
    # pathological value cannot produce an unsendable message.
    assert (
        "restarted: &lt;b&gt;boom"
        in render.restart_notification(restarted_env("e-1", reason="<b>boom", exit_code=None)).text
    )
    long = render.restart_notification(restarted_env("e-1", reason="R" * 5000, exit_code=137))
    assert len(long.text) < 4096
    assert long.text.endswith("… (exit 137)")


def test_restart_confirm_heads_with_the_label() -> None:  # TS-02-07
    confirm = render.restart_confirm("e-1", "My Env")
    assert "My Env" in confirm.text
    assert cb(render.CB_ENV, "e-1") in _flat_data(confirm)  # back still keyed on env_id


def test_capacity_view_maps_labels_with_env_id_fallback() -> None:  # TS-02-08
    cap = CapacityView(
        node="srvk8s4",
        allocatable_memory="60Gi",
        used_memory="21Gi",
        committed_memory="56Gi",
        running_environments=2,
        overflow_environments=0,
        exempt_environments=0,
        overflow_slots=0,
        max_environments=5,
        environments=[
            CapacityEnvironment(env_id="e-1", status=EnvStatus.running, committed_memory="8Gi"),
            CapacityEnvironment(env_id="e-2", status=EnvStatus.running, committed_memory="8Gi"),
        ],
    )
    # e-1 has a mapped label; e-2 is absent from the map → falls back to its env_id.
    msg = render.capacity_view(cap, {"e-1": "My Env"})
    assert "My Env" in msg.text
    assert "e-2" in msg.text


def test_refusal_name_conflict_adds_bot_line_alongside_detail() -> None:  # TS-06 render side
    problem = Problem(
        type="name-conflict",
        title="Name already in use",
        status=409,
        detail="another environment already uses that name",
    )
    text = render.refusal(problem)
    assert "Name already in use" in text  # the controller's problem title
    assert "another environment already uses that name" in text  # the problem detail
    assert "already used by another environment" in text  # the bot-authored line


def test_transient_delete_routes_to_confirm_flow() -> None:  # BT-01
    # Wherever a Delete control lives on a transient state it reuses the existing confirm flow
    # (CB_DELETE, which raises the delete confirmation), NOT an immediate delete (CB_DELETE_OK).
    # stopping is excluded — it offers no Delete control at all (BT-05).
    for status in (
        EnvStatus.provisioning,
        EnvStatus.starting,
        EnvStatus.deleting,
    ):
        data = _flat_data(render.env_detail(make_env("e-1", status=status)))
        assert cb(render.CB_DELETE, "e-1") in data
        assert not any(d.startswith(render.CB_DELETE_OK) for d in data)


def test_no_detail_keyboard_offers_a_refresh() -> None:  # BT-02
    # Across every status, the env-detail keyboard contains no manual-refresh callback (a
    # re-fetch of the same env detail). CB_ENV only appears as the env-list tap target.
    for status in EnvStatus:
        env = make_env("e-1", status=status)
        data = _flat_data(render.env_detail(env))
        assert cb(render.CB_ENV, "e-1") not in data


def test_env_detail_header_carries_single_status_icon_and_word() -> None:  # BT-04 / BT-06
    # The header line is `{icon} {Word}`, the env-id line is
    # de-iconed, and there is no separate `status:` line — so the status appears exactly once.
    msg = render.env_detail(make_env("e-1", status=EnvStatus.stopped))
    icon = render._STATUS_EMOJI[EnvStatus.stopped]
    assert msg.text.startswith(f"{icon} <b>Stopped</b>")
    assert msg.text.count(icon) == 1  # icon not repeated in the body
    assert "<b>e-1</b>" in msg.text  # env id present, de-iconed
    assert f"{icon} <b>e-1</b>" not in msg.text  # the env-id line carries no status icon
    assert "status:" not in msg.text  # the old separate status line is gone


def test_env_detail_header_is_the_status_word_alone() -> None:  # BT-04 / 241 §3.2
    # The card heads with the env's own status word — no caller can push another onto it — and the
    # icon from the status-icon map, shown once.
    env = ready_env("e-1")
    icon = render._STATUS_EMOJI[EnvStatus.running]
    card = render.env_detail(env)
    assert card.text.startswith(f"{icon} <b>Running</b>")
    assert card.text.count(icon) == 1
    assert "header_word" not in inspect.signature(render.env_detail).parameters


def test_env_detail_keeps_essential_lines() -> None:  # BT-06
    env = ready_env("e-1")
    msg = render.env_detail(env)
    assert "<b>e-1</b>" in msg.text  # env id
    assert "pvginkel/DesignAssistant · develop · claude-dev" in msg.text  # repo · ref · profile
    assert "e-1.home:5000" in msg.text  # port links on ready


def test_env_detail_body_glyphs_are_the_severity_leads_only() -> None:  # BT-06, overruled by #477
    # BT-06 kept the body glyph-free, the status header being the one place an icon appeared. The
    # operator's ruling (2026-08-07) overrules that for the SEVERITY LEADS and only those: each
    # issue line leads with its severity's glyph — the same ❌ the errored header carries — and
    # nothing else on the card is decorated.
    env = make_env(
        "e-1",
        status=EnvStatus.error,
        issues=[
            env_issue(IssueSeverity.error, "Bring-up failed", "clone failed"),
            env_issue(IssueSeverity.warning, "Pod restarted", "OOMKilled (exit 137)"),
        ],
    )
    msg = render.env_detail(env)
    icon = render._STATUS_EMOJI[EnvStatus.error]
    assert msg.text.startswith(f"{icon} <b>Error</b>")
    assert "clone failed" in msg.text  # error detail preserved
    assert msg.text.count(icon) == 2  # the header and the Error line's lead, nowhere else
    assert msg.text.count("⚠️") == 1  # the Warning line's lead, nowhere else


def test_env_detail_reason_rides_on_header() -> None:  # BT-06
    env = make_env("e-1", status=EnvStatus.error)
    env = env.model_copy(update={"status_reason": "node drained"})
    msg = render.env_detail(env)
    first_line = msg.text.splitlines()[0]
    assert "node drained" in first_line  # reason rides on the header line


@pytest.mark.parametrize("reason", ["Downloading kubecoder/dev:latest", "Starting pod"])
def test_env_detail_curated_status_reason_rides_after_status_word(reason: str) -> None:  # BT-03
    # Concern C: the controller's curated provisioning/starting phrase ("Downloading <image>" /
    # "Starting pod") rides the env-detail header line AFTER the status word, separated by " — ".
    env = make_env("e-1", status=EnvStatus.provisioning).model_copy(
        update={"status_reason": reason}
    )
    header = render.env_detail(env).text.splitlines()[0]
    word = render._status_word(EnvStatus.provisioning)
    assert header.startswith(f"{render._STATUS_EMOJI[EnvStatus.provisioning]} <b>{word}</b>")
    assert f"<b>{word}</b> — {reason}" in header  # the curated phrase rides after the status word


def test_env_detail_no_status_reason_renders_no_rider() -> None:  # BT-03
    # status_reason=None → the header is just "{icon} {Word}" with no " — <reason>" rider.
    env = make_env("e-1", status=EnvStatus.provisioning)
    assert env.status_reason is None
    header = render.env_detail(env).text.splitlines()[0]
    word = render._status_word(EnvStatus.provisioning)
    assert header == f"{render._STATUS_EMOJI[EnvStatus.provisioning]} <b>{word}</b>"
    assert " — " not in header  # no rider when the reason is absent


def test_env_detail_normal_length_fields_unchanged() -> None:  # BT-03 (no over-clamping)
    # Ordinary short free-string fields render verbatim — no truncation marker creeps in.
    env = make_env(
        "e-1",
        status=EnvStatus.error,
        issues=[
            env_issue(IssueSeverity.error, "Bring-up failed", "clone failed"),
            env_issue(IssueSeverity.warning, "Pod restarted", "OOMKilled (exit 137)"),
        ],
    ).model_copy(update={"status_reason": "node drained"})
    msg = render.env_detail(env)
    assert "node drained" in msg.text
    assert "pvginkel/DesignAssistant · develop · claude-dev" in msg.text
    assert f"{_WARNING_LEAD} Pod restarted — OOMKilled (exit 137)" in msg.text
    assert f"{_ERROR_LEAD} Bring-up failed — clone failed" in msg.text
    assert "…" not in msg.text  # nothing was clamped


def test_env_detail_all_long_contributors_stay_under_4096() -> None:  # BT-03 / BT-04
    # Worst case: every un-clamped free-string contributor set absurdly long AND HTML-expanding —
    # a quote run, where each char escapes to "&quot;" (6x), the genuine adversarial payload (a
    # plain "x" is not expanded by html.escape, so it would understate the rendered length). The
    # whole message must stay under Telegram's 4096-char limit (the clamps budget against the
    # *escaped* length, so the bound holds) and each clamped field shows the "…" marker.
    long = '"' * 6000
    setup_steps = [
        _step(f"step-{i}", '"' * 6000, SetupStepStatus.failed, tail='"' * 6000) for i in range(50)
    ]
    env = make_env(
        "e-1",
        repo=long,
        status=EnvStatus.error,
        issues=[env_issue(IssueSeverity.error, "t" * 6000, long) for _ in range(20)],
    ).model_copy(
        update={
            "ref": long,
            "profile": long,
            "status_reason": long,
            "setup": SetupStatus(overall=SetupStepStatus.failed, steps=setup_steps),
        }
    )
    msg = render.env_detail(env)
    assert len(msg.text) < 4096
    # the truncation marker appears (fields were clamped) and no raw 6000-char run survives
    assert "…" in msg.text
    assert long not in msg.text


def test_env_detail_clamps_status_reason_with_marker() -> None:  # BT-04
    env = make_env("e-1", status=EnvStatus.running).model_copy(update={"status_reason": "r" * 5000})
    msg = render.env_detail(env)
    header = msg.text.splitlines()[0]
    assert "…" in header  # the status_reason rider is clamped with the visible marker
    assert "r" * 5000 not in header
    assert len(msg.text) < 4096


def test_env_detail_status_reason_rider_keeps_the_remedy() -> None:
    # The rider promotes a recorded error's own `detail` onto the header (the controller's
    # `_curated_status_reason` returns that very string), and that detail's last sentence names the
    # control the operator has to reach for. At 200 chars the keep-start cut dropped it.
    reason = (
        "the pod could not be deleted, " + "x" * 500 + ". Kill the environment and then Start it."
    )
    env = make_env("e-1", status=EnvStatus.error).model_copy(update={"status_reason": reason})
    header = render.env_detail(env).text.splitlines()[0]
    assert "the pod could not be deleted," in header
    assert header.endswith("Kill the environment and then Start it.")
    assert "x" * 500 not in header


def test_env_detail_carries_no_restart_line() -> None:  # BT-02 / CT-05 / #349
    # A restart reaches the operator as its own alert (`restart_notification`), never as a card
    # line: the reason sits on `PodInfo`, which the card does not render, and the controller files
    # no issue for it — so a just-restarted env's card says nothing about the restart at all.
    restarted = render.env_detail(restarted_env("e-1", reason="OOMKilled", exit_code=137)).text
    assert "OOMKilled" not in restarted
    assert "Warning:" not in restarted  # `issues == []` renders NO section, not an empty one
    # pod absent entirely (stopped) → still nothing, no crash.
    stopped = render.env_detail(make_env("e-1", status=EnvStatus.stopped)).text
    assert "Warning:" not in stopped and "Error:" not in stopped


# --- advisory setup section (BT-01) -----------------------------------------------------


def _with_setup(env_id: str, overall: SetupStepStatus, steps: list[SetupStep]):
    return ready_env(env_id).model_copy(update={"setup": SetupStatus(overall=overall, steps=steps)})


def _step(name: str, command: str, status: SetupStepStatus, tail: str = "") -> SetupStep:
    return SetupStep(name=name, command=command, status=status, output_tail=tail)


def test_env_detail_setup_running_names_in_flight_command() -> None:  # BT-01
    env = _with_setup(
        "e-1",
        SetupStepStatus.running,
        [
            _step("apt-update", "apt-get update", SetupStepStatus.succeeded),
            _step("apt-install", "apt-get install -y openjdk-8-jdk", SetupStepStatus.running),
        ],
    )
    msg = render.env_detail(env)
    assert "Setup running" in msg.text
    assert "apt-get install -y openjdk-8-jdk" in msg.text  # the in-flight command
    assert "Setup failed" not in msg.text
    assert "Setup succeeded" not in msg.text
    assert "apt-get update" not in msg.text  # already-succeeded steps are not listed


def test_env_detail_setup_succeeded_single_line_no_step_noise() -> None:  # BT-01
    env = _with_setup(
        "e-1",
        SetupStepStatus.succeeded,
        [
            _step("apt-update", "apt-get update", SetupStepStatus.succeeded),
            _step("apt-install", "apt-get install -y", SetupStepStatus.skipped),
        ],
    )
    msg = render.env_detail(env)
    assert "Setup succeeded" in msg.text
    assert "Setup failed" not in msg.text
    assert "apt-get update" not in msg.text  # no per-step list on success
    assert "apt-get install -y" not in msg.text  # skipped steps stay hidden


def test_env_detail_setup_failed_renders_every_failed_step_and_tail() -> None:  # BT-01 / Q1
    env = _with_setup(
        "e-1",
        SetupStepStatus.failed,
        [
            _step("apt-update", "apt-get update", SetupStepStatus.succeeded),
            _step("setup-1", "pip install thing", SetupStepStatus.failed, "ERR: no thing"),
            _step("setup-2", "npm ci", SetupStepStatus.failed, "npm ERR! peer dep conflict"),
        ],
    )
    msg = render.env_detail(env)
    assert "Setup failed" in msg.text
    # every failed step's command + tail appears
    assert "pip install thing" in msg.text
    assert "ERR: no thing" in msg.text
    assert "npm ci" in msg.text
    assert "npm ERR! peer dep conflict" in msg.text
    # the succeeded step is not listed
    assert "apt-get update" not in msg.text


def test_env_detail_setup_failed_overall_but_still_running_shows_in_progress() -> None:  # V14
    # The V14 case: continue-through-failure flips `overall` to failed while a later step is
    # still running — keying off per-step `running` must render the in-progress view, NOT failed.
    env = _with_setup(
        "e-1",
        SetupStepStatus.failed,  # overall already failed…
        [
            _step("setup-1", "pip install broken", SetupStepStatus.failed, "boom"),
            # …but a later step is still running
            _step("setup-2", "apt-get install -y curl", SetupStepStatus.running),
        ],
    )
    msg = render.env_detail(env)
    assert "Setup running" in msg.text
    assert "apt-get install -y curl" in msg.text  # the in-flight command
    assert "Setup failed" not in msg.text  # NOT the terminal failed view
    assert "boom" not in msg.text  # the earlier failure's tail is not dumped while running


def test_env_detail_setup_failed_truncates_large_tail_keeping_the_end() -> None:  # BT-01
    head = "HEAD-MARKER " + ("x" * 5000)
    tail_end = " TAIL-END-MARKER"
    big = head + tail_end
    env = _with_setup(
        "e-1",
        SetupStepStatus.failed,
        [_step("setup-1", "run big", SetupStepStatus.failed, big)],
    )
    msg = render.env_detail(env)
    # the message stays well within Telegram's ~4096-char hard limit
    assert len(msg.text) < 4096
    # the END of the tail (where the error lands) is what survives; the head is dropped
    assert "TAIL-END-MARKER" in msg.text
    assert "HEAD-MARKER" not in msg.text
    assert "…" in msg.text  # leading ellipsis marks the truncation


def test_env_detail_setup_failed_few_steps_show_every_step_and_tail() -> None:  # BT-01
    # The realistic case: a small handful of failed steps with modest tails fits under the
    # section ceiling, so every step's command AND tail render in full, with NO summary line.
    steps = [_step(f"setup-{i}", f"cmd-{i}", SetupStepStatus.failed, f"err-{i}") for i in range(3)]
    env = _with_setup("e-1", SetupStepStatus.failed, steps)
    msg = render.env_detail(env)
    assert len(msg.text) < 4096
    for i in range(3):
        assert f"cmd-{i}" in msg.text  # every failed command appears
        assert f"err-{i}" in msg.text  # …with its tail
    assert "more failed" not in msg.text  # nothing was capped, so no summary line


def test_env_detail_setup_failed_multi_step_stays_within_budget() -> None:  # BT-01
    # Fat tails push the section past its ceiling, so the budget-driven cap kicks in: the FIRST
    # failed steps render in full and the remainder collapses to a `… and N more failed`
    # summary line, keeping the whole message under Telegram's hard limit.
    steps = [_step(f"setup-{i}", f"cmd-{i}", SetupStepStatus.failed, "y" * 5000) for i in range(8)]
    env = _with_setup("e-1", SetupStepStatus.failed, steps)
    msg = render.env_detail(env)
    assert len(msg.text) < 4096  # the whole section is bounded even with many fat tails
    assert "cmd-0" in msg.text  # the first failed command always appears
    assert "more failed" in msg.text  # the remainder is summarized, not dumped
    assert "cmd-7" not in msg.text  # a late step beyond the budget is capped out


def test_env_detail_setup_failed_html_heavy_tail_stays_within_budget() -> None:  # BT-01
    # The adversarial case the raw-length budget missed: a contract-valid tail of HTML-
    # significant chars expands ~5x under html.escape, so the budget must bound the RENDERED
    # length. The `&`-flood is trimmed from the front; the end (TAIL-END) survives with a `…`.
    env = _with_setup(
        "e-1",
        SetupStepStatus.failed,
        [_step("setup-1", "run big", SetupStepStatus.failed, "&" * 5000 + " TAIL-END")],
    )
    msg = render.env_detail(env)
    assert len(msg.text) < 4096  # bounded on the escaped length, not the raw length
    assert "TAIL-END" in msg.text  # the end (where the error lands) survives
    assert "…" in msg.text  # the front-trim is marked


def test_env_detail_setup_failed_multi_step_html_heavy_stays_within_budget() -> None:  # BT-01
    # Many failed steps, each with an HTML-heavy tail that expands ~5x under html.escape: the
    # per-step tail budget bounds each on its RENDERED length, and the section ceiling caps the
    # count — the first commands appear, the remainder is summarized, all under the hard limit.
    steps = [_step(f"setup-{i}", f"cmd-{i}", SetupStepStatus.failed, "<" * 5000) for i in range(8)]
    env = _with_setup("e-1", SetupStepStatus.failed, steps)
    msg = render.env_detail(env)
    assert len(msg.text) < 4096  # bounded on the escaped length, not the raw length
    assert "cmd-0" in msg.text  # the first failed command appears
    assert "more failed" in msg.text  # the remainder is summarized, not dumped


def test_env_detail_setup_failed_long_command_stays_within_budget() -> None:  # BT-01
    # A pathological, HTML-heavy command is itself unbounded by the contract; the command line
    # is clamped on its rendered length (keeping the START), so the message stays bounded.
    big_command = "run-" + "<" * 5000
    env = _with_setup(
        "e-1",
        SetupStepStatus.failed,
        [_step("setup-1", big_command, SetupStepStatus.failed, "boom")],
    )
    msg = render.env_detail(env)
    assert len(msg.text) < 4096
    assert "run-" in msg.text  # the start of the command (commands read left-to-right) survives
    assert "boom" in msg.text  # the tail still renders


def test_env_detail_setup_running_long_command_stays_within_budget() -> None:  # BT-01
    # The in-progress command is itself unbounded by the contract; the in-flight command line
    # is clamped on its rendered length (keeping the START), so the message stays bounded.
    big_command = "run-" + "<" * 5000
    env = _with_setup(
        "e-1",
        SetupStepStatus.running,
        [_step("setup-1", big_command, SetupStepStatus.running, "")],
    )
    msg = render.env_detail(env)
    assert len(msg.text) < 4096
    assert "Setup running" in msg.text  # the in-progress wording
    assert "run-" in msg.text  # the start of the command (commands read left-to-right) survives


def test_env_detail_setup_failed_many_steps_caps_with_summary() -> None:  # BT-01 (count cap)
    # ~60 failed ASCII steps (short commands + short tails). The failed-step count equals the
    # operator's uncapped `setup:` hook count, and continue-through-failure lets them all fail;
    # without a count cap this renders past Telegram's 4096 limit. The budget-driven cap shows
    # the first failures in full and summarizes the rest, keeping the message sendable.
    steps = [
        _step(
            f"setup-{i}",
            f"pip install some-package-number-{i} --no-cache-dir",  # ~50 ASCII chars
            SetupStepStatus.failed,
            f"ERROR: could not find a version of some-package-number-{i}",  # ~60 ASCII chars
        )
        for i in range(60)
    ]
    env = _with_setup("e-1", SetupStepStatus.failed, steps)
    msg = render.env_detail(env)
    assert len(msg.text) < 4096
    assert "more failed" in msg.text  # the remainder is summarized
    assert "some-package-number-0" in msg.text  # the first failed command appears (root cause)
    assert "some-package-number-59" not in msg.text  # a late step beyond the budget does NOT


def test_env_detail_setup_failed_thousand_steps_stays_within_budget() -> None:  # BT-01
    # The orchestrator's "even at 1000" non-negotiable: the 4096 bound wins at any failure count.
    steps = [
        _step(f"setup-{i}", f"cmd-{i}", SetupStepStatus.failed, f"err-{i}") for i in range(1000)
    ]
    env = _with_setup("e-1", SetupStepStatus.failed, steps)
    msg = render.env_detail(env)
    assert len(msg.text) < 4096
    assert "more failed" in msg.text  # the vast remainder is summarized


def test_env_detail_setup_failed_single_step_blows_budget_stays_within_limit() -> None:  # BT-01
    # The "one step alone can never exceed the section ceiling" non-negotiable: a single failed
    # step whose command AND output_tail are each huge is still shown, with the command's start
    # and the tail's end surviving (both individually bounded), and the message stays sendable.
    env = _with_setup(
        "e-1",
        SetupStepStatus.failed,
        [_step("setup-1", "run-" + "<" * 5000, SetupStepStatus.failed, "&" * 8000)],
    )
    msg = render.env_detail(env)
    assert len(msg.text) < 4096
    assert "Setup failed" in msg.text
    assert "run-" in msg.text  # the START of the huge command survives (commands read L→R)
    assert "more failed" not in msg.text  # the one and only failed step is shown, not summarized


def test_env_detail_no_setup_renders_as_before() -> None:  # BT-01 / BT-02
    env = ready_env("e-1")
    assert env.setup is None
    msg = render.env_detail(env)
    assert "Setup" not in msg.text  # no setup section at all
    # the detail still renders its essential lines
    assert "<b>e-1</b>" in msg.text
    assert "e-1.home:5000" in msg.text


def test_env_detail_setup_advancing_snapshots_show_current_step_not_stale() -> None:  # BT-01
    # Concern A: when the controller re-renders on a setup change, successive Environment snapshots
    # carry a later running step. The renderer must show the CURRENT in-flight command, never a
    # stale earlier one — each render reads the snapshot it is handed, so the second snapshot's
    # in-flight command appears and the first snapshot's does not.
    first = _with_setup(
        "e-1",
        SetupStepStatus.running,
        [
            _step("step-1", "apt-get update", SetupStepStatus.running),
            _step("step-2", "pip install thing", SetupStepStatus.skipped),
        ],
    )
    second = _with_setup(
        "e-1",
        SetupStepStatus.running,
        [
            _step("step-1", "apt-get update", SetupStepStatus.succeeded),
            _step("step-2", "pip install thing", SetupStepStatus.running),
        ],
    )
    first_msg = render.env_detail(first)
    assert "Setup running" in first_msg.text
    assert "apt-get update" in first_msg.text  # the first snapshot's in-flight step

    second_msg = render.env_detail(second)
    assert "Setup running" in second_msg.text
    assert "pip install thing" in second_msg.text  # the advanced step is now in flight
    assert "apt-get update" not in second_msg.text  # the now-succeeded earlier step is not stale


def test_env_detail_setup_advancing_then_terminal_then_absent() -> None:  # BT-01 / BT-02
    # The full lifecycle the controller drives through the in-place re-render: a running snapshot
    # names the in-flight step; the terminal succeeded snapshot collapses to the "Setup succeeded"
    # line (no per-step noise); and the controller's restart-suppression case — an Environment
    # whose setup is absent (None) — renders NO setup line at all.
    steps = [
        _step("step-1", "apt-get update", SetupStepStatus.succeeded),
        _step("step-2", "pip install thing", SetupStepStatus.running),
    ]
    running = render.env_detail(_with_setup("e-1", SetupStepStatus.running, steps))
    assert "Setup running: <code>pip install thing</code>" in running.text
    assert "Setup succeeded" not in running.text

    done_steps = [
        _step("step-1", "apt-get update", SetupStepStatus.succeeded),
        _step("step-2", "pip install thing", SetupStepStatus.succeeded),
    ]
    succeeded = render.env_detail(_with_setup("e-1", SetupStepStatus.succeeded, done_steps))
    assert "Setup succeeded" in succeeded.text
    assert "Setup running" not in succeeded.text
    assert "pip install thing" not in succeeded.text  # no per-step list on success

    absent = ready_env("e-1")
    assert absent.setup is None
    assert "Setup" not in render.env_detail(absent).text  # restart-suppression → no setup line


def test_env_detail_setup_advancing_then_terminal_failed() -> None:  # BT-01 / BT-02
    # The advancing-to-failed variant of the lifecycle: a running snapshot names the in-flight
    # step, then the terminal failed snapshot renders the failed section with the failing step's
    # command + tail (and not the now-succeeded earlier step).
    running = render.env_detail(
        _with_setup(
            "e-1",
            SetupStepStatus.running,
            [
                _step("step-1", "apt-get update", SetupStepStatus.succeeded),
                _step("step-2", "pip install broken", SetupStepStatus.running),
            ],
        )
    )
    assert "Setup running: <code>pip install broken</code>" in running.text

    failed = render.env_detail(
        _with_setup(
            "e-1",
            SetupStepStatus.failed,
            [
                _step("step-1", "apt-get update", SetupStepStatus.succeeded),
                _step("step-2", "pip install broken", SetupStepStatus.failed, "ERR: no broken"),
            ],
        )
    )
    assert "Setup failed" in failed.text
    assert "pip install broken" in failed.text  # the failing step's command
    assert "ERR: no broken" in failed.text  # …and its tail
    assert "Setup running" not in failed.text
    assert "apt-get update" not in failed.text  # the succeeded earlier step is not listed


# --- Open in Headlamp link on the setup-failed block (BT-09..BT-11) ---------------------
#
# The link's URL comes off the SNAPSHOT (`Environment.logs_url`, D171) — the controller derives
# `<externalBaseUrl>/logs/<envId>` and surfaces it. The bot holds no template and substitutes no
# token, so these tests put the link on the fixture env; there is no settings knob to set.

_LOGS_URL = "https://kubecoder.home/logs/e-1"


def _failed_setup(env_id: str = "e-1", *, logs_url: str | None = None):
    env = _with_setup(
        env_id,
        SetupStepStatus.failed,
        [_step("setup-1", "pip install thing", SetupStepStatus.failed, "ERR: no thing")],
    )
    return env.model_copy(update={"logs_url": logs_url})


def test_headlamp_link_present_when_snapshot_carries_it() -> None:  # TS-06-01 / BT-09
    msg = render.env_detail(_failed_setup(logs_url=_LOGS_URL))
    assert f'<a href="{_LOGS_URL}">Open in Headlamp</a>' in msg.text
    assert "Setup failed" in msg.text  # the link sits inside the failed block


def test_headlamp_link_rendered_verbatim_no_token_substitution() -> None:  # BT-09 (derived link)
    # The bot renders the surfaced link as-is. It performs no `{env_id}` substitution any more —
    # a snapshot value carrying that literal is passed straight through, which is the observable
    # proof the templating is gone rather than merely unused.
    literal = "https://kubecoder.home/logs/{env_id}"
    msg = render.env_detail(_failed_setup(logs_url=literal))
    assert f'<a href="{literal}">Open in Headlamp</a>' in msg.text


def test_headlamp_link_absent_when_snapshot_logs_url_is_null() -> None:  # TS-06-02 / BT-10
    # `logs_url` is null exactly when the controller has no headlampLogsUrl configured — the
    # pre-chart state — so the failed block renders with no link and no error.
    msg = render.env_detail(_failed_setup())  # logs_url defaults to None on the fixture
    assert "Headlamp" not in msg.text
    assert "Setup failed" in msg.text  # the failed block still renders


def test_headlamp_link_only_on_failed_branch_not_running_or_succeeded() -> None:  # TS-06-03 / BT-11
    running = render.env_detail(
        _with_setup(
            "e-1",
            SetupStepStatus.running,
            [_step("s", "pip install thing", SetupStepStatus.running)],
        ).model_copy(update={"logs_url": _LOGS_URL})
    )
    succeeded = render.env_detail(
        _with_setup(
            "e-1",
            SetupStepStatus.succeeded,
            [_step("s", "pip install thing", SetupStepStatus.succeeded)],
        ).model_copy(update={"logs_url": _LOGS_URL})
    )
    assert "Headlamp" not in running.text  # the in-flight setup line carries no link
    assert "Headlamp" not in succeeded.text  # nor the succeeded line


def test_headlamp_link_status_independent_running_env_with_failed_setup() -> None:  # TS-06-04/BT-11
    # A RUNNING-status env whose advisory setup nevertheless FAILED still gets the link — the
    # gate is the failed setup branch, independent of env.status (a failed advisory setup does
    # not kill the pod). The controller projects logs_url status-independently to match.
    env = _failed_setup(logs_url=_LOGS_URL)  # _with_setup builds a running-status env
    assert env.status == EnvStatus.running
    assert "Open in Headlamp" in render.env_detail(env).text


def test_headlamp_link_keeps_message_under_4096() -> None:  # TS-06-05
    assert len(render.env_detail(_failed_setup(logs_url=_LOGS_URL)).text) < 4096


def test_headlamp_link_omitted_when_surfaced_link_is_absurdly_long() -> None:  # slice 085 (§6)
    # logs_url is a contract string the controller mints, but it is still unvalidated input off the
    # wire, so it keeps a ceiling like every other free string. Past it the line is dropped whole —
    # a clamped href would be a dead link, not a shorter one — and the failed block still renders.
    msg = render.env_detail(_failed_setup(logs_url="https://h.home/logs/" + "q" * 5000))
    assert "Open in Headlamp" not in msg.text
    assert "Setup failed" in msg.text
    assert len(msg.text) < 4096


def test_headlamp_link_url_escaped() -> None:  # TS-06 — HTML safety, mirrors tunnel_login_message
    msg = render.env_detail(_failed_setup(logs_url="https://h.home/logs/e-1?a=1&b=2"))
    assert "&amp;" in msg.text  # the & in the query string is HTML-escaped


# --- the agent notification alert --------------------------------------------------------


def test_agent_notification_carries_no_control_and_a_verbatim_body() -> None:  # TS-04-01
    msg = render.agent_notification("e-1", "Build <b>done</b>")
    assert msg.buttons == []  # no Open: no alert navigates
    assert msg.text == "<b>e-1</b>\nBuild <b>done</b>"  # agent markup passed through verbatim


def test_status_icon_map_covers_all_seven_statuses() -> None:  # BT-04
    for status in EnvStatus:
        assert status in render._STATUS_EMOJI
        # every status resolves to a non-placeholder header icon
        assert render._status_emoji(status) == render._STATUS_EMOJI[status]


def test_every_status_renders_with_one_header_icon() -> None:  # BT-04
    for status in EnvStatus:
        msg = render.env_detail(make_env("e-1", status=status))
        icon = render._STATUS_EMOJI[status]
        assert msg.text.startswith(icon)
        # the deleting status icon (🗑️) must not be double-counted, so check per-status
        assert msg.text.count(icon) == 1


def test_back_buttons_use_laquo_label() -> None:  # BT-04 / BT-05 (D094)
    # D094: EVERY env-flow back/cancel control reads "« Back" (the word), not the bare « glyph.
    # Assert the label on every such control, and that NONE renders a bare « without the word —
    # the clean-break "no mix" rule (a control reading "«" alone would fail the second assert).
    env = ready_env("e-1")
    back_label_views = [
        render.env_detail(env),  # env-detail back (running)
        render.env_detail(make_env("e-1", status=EnvStatus.stopped)),  # stopped back
        render.env_detail(make_env("e-1", status=EnvStatus.error)),  # error back
        render.env_detail(make_env("e-1", status=EnvStatus.deleting)),  # deleting back
        render.env_detail(make_env("e-1", status=EnvStatus.stopping)),  # stopping back
        render.env_detail(make_env("e-1", status=EnvStatus.provisioning)),  # provisioning back
        render.env_detail(make_env("e-1", status=EnvStatus.starting)),  # starting back
        render.repo_picker([repo_item("a/b")], title="t", token="gen1"),  # repo-picker back (rows)
        render.repo_picker([], title="t", token="gen1"),  # repo-picker back (no-matches path)
        render.repo_create_confirm("a/b", "gen1", "0"),  # repo-create-confirm cancel
        render.delete_confirm("e-1", "e-1"),  # delete-confirm cancel
        render.reset_confirm("e-1", "e-1"),  # reset-confirm cancel
        render.stop_confirm("e-1", "e-1"),  # stop-confirm cancel
        render.kill_confirm("e-1", "e-1"),  # kill-confirm cancel
        render.rename_prompt("e-1", "e-1"),  # rename-prompt « Back (slice 052)
        render.sessions_view("e-1", [make_session("claude")], headless_count=0),  # sessions back
        render.sessions_view("e-1", [], headless_count=0),  # empty sessions-list back
        render.sessions_view("e-1", [make_session("claude")], headless_count=1),  # with Headless
        render.headless_sessions_view("e-1", [_headless("agent")]),  # headless-screen back
        render.headless_sessions_view("e-1", []),  # emptied headless screen
        render.session_detail("e-1", "0", make_session("claude"), now=_NOW),  # detail back
        render.session_stop_confirm("e-1", "0", "claude"),  # session stop-confirm cancel
        render.restart_confirm("e-1", "e-1"),  # restart-confirm cancel
        render.capacity_view(
            CapacityView(
                node="srvk8s4",
                allocatable_memory="60Gi",
                committed_memory="56Gi",
                running_environments=0,
                overflow_environments=0,
                exempt_environments=0,
                overflow_slots=0,
                max_environments=5,
                environments=[],
            ),
            {},
        ),  # capacity back
    ]
    for msg in back_label_views:
        labels = _flat_text(msg)
        assert "« Back" in labels, labels  # the back/cancel control reads the word
        # no env-flow back control renders a bare « without the word (clean-break, no mix)
        assert "«" not in labels, labels


def test_back_button_navigation_targets() -> None:  # BT-04
    # Every back/cancel control's callback navigation TARGET, pinned against the routing table in
    # docs/ux/navigation.md: a confirm cancels back to the screen it was raised from, and a
    # sub-view backs out one level. Changing a row here is changing that table.
    cases = [
        (render.env_detail(ready_env("e-1")), cb(render.CB_MENU, "ls")),  # → env list
        (render.repo_picker([repo_item("a/b")], title="t", token="g"), cb(render.CB_MENU, "ls")),
        (render.repo_picker([], title="t", token="g"), cb(render.CB_MENU, "ls")),
        (render.repo_create_confirm("a/b", "g", "0"), cb(render.CB_REPO_BACK, "g")),  # → picker
        (render.delete_confirm("e-1", "e-1"), cb(render.CB_ENV, "e-1")),  # → env detail
        (render.reset_confirm("e-1", "e-1"), cb(render.CB_ENV, "e-1")),  # → env detail
        (render.stop_confirm("e-1", "e-1"), cb(render.CB_ENV, "e-1")),  # → env detail
        (render.kill_confirm("e-1", "e-1"), cb(render.CB_ENV, "e-1")),  # → env detail
        (render.rename_prompt("e-1", "e-1"), cb(render.CB_ENV, "e-1")),  # → env detail (slice 052)
        (
            render.sessions_view("e-1", [make_session("claude")], headless_count=0),
            cb(render.CB_ENV, "e-1"),
        ),
        # the Headless screen backs out to the list that opened it, and a headless row's detail
        # backs out to the Headless screen — not to the list its interactive twin came from
        (
            render.headless_sessions_view("e-1", [_headless("agent")]),
            cb(render.CB_SESSIONS, "e-1"),
        ),
        (
            render.session_detail("e-1", "h0", _headless("agent"), now=_NOW),
            cb(render.CB_SESSIONS_HEADLESS, "e-1"),
        ),
        # the session detail backs out to the list; its confirm backs out to IT (the
        # delete_confirm → env_detail relationship, one level down)
        (
            render.session_detail("e-1", "0", make_session("claude"), now=_NOW),
            cb(render.CB_SESSIONS, "e-1"),
        ),
        (
            render.session_stop_confirm("e-1", "0", "claude"),
            cb2(render.CB_SESSION, render.envtok("e-1"), "0"),
        ),
        # a headless row's confirm cancels to ITS detail: the ref reaches both of the confirm's
        # controls whole, or the cancel opens the interactive row at the same index
        (
            render.session_stop_confirm("e-1", "h0", "agent"),
            cb2(render.CB_SESSION, render.envtok("e-1"), "h0"),
        ),
        (
            render.launch_cwd_picker("e-1", ["DesignAssistant"]),
            cb(render.CB_SESSIONS, "e-1"),
        ),
        (render.restart_confirm("e-1", "e-1"), cb(render.CB_ENV, "e-1")),  # → env detail
    ]
    for msg, target in cases:
        back = next(b for row in msg.buttons for b in row if b.text == "« Back")
        assert back.callback_data == target, (back.callback_data, target)


def test_action_button_labels_are_plain_text() -> None:  # BT-06
    # The retained glyphs are exactly: the icon an env is shown with — the per-status one, or the
    # warning triangle where `_env_icon` raises it (#641) — and the « back button. Every action
    # button is otherwise plain text.
    # Taken a character at a time, since an icon can be a base glyph plus a variation selector.
    icons = (*render._STATUS_EMOJI.values(), render._ISSUE_SEVERITY_ICON[IssueSeverity.warning])
    allowed = {ch for icon in icons for ch in icon} | {"«"}

    def _glyphs(text: str) -> set[str]:
        return {ch for ch in text if ord(ch) > 0x2000 and ch not in {"·", "—", "“", "”", "…"}}

    # The action-bar labels live on the reply keyboard, scanned separately so the no-emoji rule
    # still pins them.
    action_bar_labels = [b.text for row in render.action_keyboard().keyboard for b in row]
    for label in action_bar_labels:
        assert _glyphs(label) <= allowed, label

    keyboards = [
        render.env_list(
            [
                make_env("e-1", status=EnvStatus.running),
                make_env("e-2", status=EnvStatus.running, issues=[dead_weight_issue("Lib")]),
            ]
        ),
        render.env_detail(ready_env("e-1")),
        render.env_detail(make_env("e-1", status=EnvStatus.stopped)),
        render.delete_confirm("e-1", "e-1"),
        render.stop_confirm("e-1", "e-1"),
        render.kill_confirm("e-1", "e-1"),
        render.rename_prompt("e-1", "e-1"),  # slice 052: Clear / « Back plain text
        render.sessions_view("e-1", [make_session("claude")], headless_count=0),
        render.sessions_view("e-1", [make_session("claude")], headless_count=2),
        render.headless_sessions_view("e-1", [_headless("agent")]),
        render.session_detail("e-1", "0", make_session("claude"), now=_NOW),
        render.session_stop_confirm("e-1", "0", "claude"),
        render.restart_confirm("e-1", "e-1"),
        render.issues_notification(
            make_env(
                "e-1",
                status=EnvStatus.running,
                issues=[dead_weight_issue("pvginkel/A")],
                cleanup_pending=True,
            )
        ),  # D165: the Clean up button is plain text
    ]
    for msg in keyboards:
        for label in _flat_text(msg):
            assert _glyphs(label) <= allowed, label


def test_action_bar_labels_are_plain_text() -> None:  # TS-01-03 / BT-06
    kb = render.action_keyboard()
    assert [b.text for row in kb.keyboard for b in row] == ["Create", "Envs", "Home"]


def test_delete_confirm_yes_and_cancel() -> None:
    msg = render.delete_confirm("e-1", "e-1")
    data = _flat_data(msg)
    assert cb(render.CB_DELETE_OK, "e-1") in data
    assert cb(render.CB_ENV, "e-1") in data  # cancel → back to detail


def test_reset_confirm_yes_and_cancel() -> None:  # BT-02
    msg = render.reset_confirm("e-1", "e-1")
    data = _flat_data(msg)
    assert cb(render.CB_RESET_OK, "e-1") in data  # confirm
    assert cb(render.CB_ENV, "e-1") in data  # cancel → back to the env detail (not the list)


def test_reset_confirm_copy_names_every_consequence_and_omits_shared_home() -> None:  # BT-02
    text = render.reset_confirm("e-1", "e-1").text
    assert "e-1" in text
    assert "/work" in text  # the working-tree wipe
    assert "persistent home" in text  # …and the per-env home overlays go with it
    assert "services' data" in text  # …as does the sidecars' data (slice 064: the whole folder)
    assert "uncommitted" in text  # uncommitted changes are lost
    assert "starts back up" in text  # the come-back-up consequence
    assert "shared home" not in text  # reset never touches the shared home — no noise line


def test_stop_confirm_yes_and_cancel() -> None:  # BT-01 / BT-05
    msg = render.stop_confirm("e-1", "e-1")
    data = _flat_data(msg)
    assert cb(render.CB_STOP_OK, "e-1") in data  # confirm
    assert cb(render.CB_ENV, "e-1") in data  # cancel → back to the env detail


def test_stop_confirm_copy_names_what_stop_does() -> None:  # BT-01
    text = render.stop_confirm("e-1", "e-1").text
    assert "e-1" in text
    assert "tears the pod down" in text  # stop tears the pod down
    assert "can be started again" in text  # the env can be started again


def test_kill_confirm_yes_and_cancel() -> None:  # BT-03 / BT-05
    msg = render.kill_confirm("e-1", "e-1")
    data = _flat_data(msg)
    assert cb(render.CB_KILL_OK, "e-1") in data  # confirm
    assert cb(render.CB_ENV, "e-1") in data  # cancel → back to the env detail


def test_kill_confirm_copy_names_force_removal() -> None:  # BT-03
    text = render.kill_confirm("e-1", "e-1").text
    assert "e-1" in text
    assert "force-removes the pod" in text  # the distinct, stronger force-removal message
    assert "stuck env" in text  # the recovery escape-hatch framing


def test_tunnel_login_message_shows_uri_code_and_is_button_less() -> None:  # BT-04
    status = TunnelStatus(
        state=TunnelState.login_required,
        verification_uri="https://github.com/login/device",
        user_code="ABCD-1234",
    )
    msg = render.tunnel_login_message(status)
    assert "ABCD-1234" in msg.text
    assert "github.com/login/device" in msg.text
    assert msg.buttons == []  # one-off button-less message (no Refresh)


def test_tunnel_login_message_includes_expiry_when_present() -> None:  # BT-04
    expires = datetime(2026, 6, 16, 18, 40, 0, tzinfo=UTC)
    status = TunnelStatus(
        state=TunnelState.login_required,
        verification_uri="https://github.com/login/device",
        user_code="ABCD-1234",
        expires_at=expires,
    )
    msg = render.tunnel_login_message(status)
    assert expires.isoformat() in msg.text  # expiry rendered as .isoformat()
    # absent expiry → no Expires line
    no_expiry = render.tunnel_login_message(
        TunnelStatus(
            state=TunnelState.login_required,
            verification_uri="https://github.com/login/device",
            user_code="ABCD-1234",
        )
    )
    assert "Expires" not in no_expiry.text


def test_tunnel_login_message_escapes_operator_data() -> None:  # BT-04
    status = TunnelStatus(
        state=TunnelState.login_required,
        verification_uri="https://x/login?a=1&b=2",
        user_code="<code>",
    )
    msg = render.tunnel_login_message(status)
    assert "&amp;" in msg.text  # the & in the uri is HTML-escaped
    assert "&lt;code&gt;" in msg.text  # the user_code markup is escaped
    assert "<code>&lt;code&gt;</code>" in msg.text


# --- sessions ---------------------------------------------------------------------------


def test_running_detail_offers_sessions() -> None:  # TR-01
    env = ready_env()
    data = _flat_data(render.env_detail(env))
    assert cb(render.CB_SESSIONS, env.env_id) in data
    # alongside the existing running-branch actions + Back
    assert cb(render.CB_TUNNEL, env.env_id) in data
    assert cb(render.CB_STOP, env.env_id) in data
    assert cb(render.CB_DELETE, env.env_id) in data
    assert cb(render.CB_ENV, env.env_id) not in data  # Back goes to the env list, not env detail


def test_not_running_detail_omits_sessions() -> None:  # TR-02
    ses = render.CB_SESSIONS
    for status in (EnvStatus.stopped, EnvStatus.error, EnvStatus.provisioning):
        data = _flat_data(render.env_detail(make_env(status=status)))
        assert not any(d == ses or d.startswith(ses + ":") for d in data)


def test_sessions_view_rows_are_titles_opening_the_detail() -> None:  # TR-03 / CT-13 / CT-14
    # One row per session, labelled with the session's TITLE (R6: the list alone tells two
    # sessions apart), each opening that session's detail addressed <envtok>:<index>. The titles
    # differ from the names, so a row rendering only the name would fail this.
    sessions = [
        make_session("claude", title="Port the resume algorithm", state=SessionState.running),
        make_session("claude-2", title="Rework the Sessions UX", state=SessionState.stopped),
    ]
    msg = render.sessions_view("e-1", sessions, headless_count=0)
    assert _flat_text(msg)[:2] == ["Port the resume algorithm", "Rework the Sessions UX"]
    tok = render.envtok("e-1")
    data = _flat_data(msg)
    assert data[:2] == [cb2(render.CB_SESSION, tok, "0"), cb2(render.CB_SESSION, tok, "1")]
    # the body is a count header only — no per-session block, and no per-session Stop control
    assert msg.text == "<b>Sessions</b> (2)"
    assert not any(d.startswith(render.CB_SESSION_STOP + ":") for d in data)
    # the bottom row is exactly [Start new, « Back] — the list is push-updated, so it carries no
    # Refresh (the env detail's own reason)
    assert msg.buttons[-1] == [
        render.button("Start new", cb(render.CB_SESSION_START, "e-1")),
        render.button("« Back", cb(render.CB_ENV, "e-1")),
    ]
    assert cb(render.CB_SESSIONS, "e-1") not in data  # no Refresh


def test_sessions_view_row_label_is_capped_and_not_html_escaped() -> None:  # CT-14
    # A title is free text off a transcript: the row label is bounded by _SESSION_TITLE_BUDGET with
    # a visible "…", and — button text being plain, not parse_mode=HTML — is NOT escaped, so an
    # ampersand reaches the operator as itself rather than as "&amp;".
    long_title = "A&B <fix> " + "x" * 200
    msg = render.sessions_view("e-1", [make_session("claude", title=long_title)], headless_count=0)
    label = _flat_text(msg)[0]
    assert len(label) == render._SESSION_TITLE_BUDGET
    assert label.endswith("…")
    assert label.startswith("A&B <fix> ")
    assert "&amp;" not in label and "&lt;" not in label


def test_sessions_view_untitled_session_rows_read_as_the_name() -> None:  # CT-06 / R4
    # R4's outcome, observed at the surface: the worker substitutes the session name when the
    # transcript resolves nothing, so an untitled session's title IS its name and the row reads
    # exactly as it did before titles existed. The bot writes no `title or name` fallback.
    row = [make_session("claude-3", title="claude-3")]
    msg = render.sessions_view("e-1", row, headless_count=0)
    assert _flat_text(msg)[0] == "claude-3"


def test_sessions_view_colliding_labels_carry_the_session_name() -> None:  # card #484 / R6
    # Two titles agreeing on their first 59 chars used to clamp to the SAME label, rendering
    # byte-identical rows. Each colliding row now carries its session name in parentheses, paid for
    # out of the same budget (the title gives way), and the row that collides with nothing is
    # untouched.
    shared = "x" * 59
    sessions = [
        make_session("claude", title=shared + "AAAA"),
        make_session("claude-2", title=shared + "BBBB"),
        make_session("claude-3", title="Rework the Sessions UX"),
    ]
    msg = render.sessions_view("e-1", sessions, headless_count=0)
    labels = _flat_text(msg)[:3]
    assert len(set(labels)) == 3
    assert labels[0].endswith(" (claude)") and labels[1].endswith(" (claude-2)")
    assert labels[2] == "Rework the Sessions UX"  # no collision, no suffix
    assert all(len(label) <= render._SESSION_TITLE_BUDGET for label in labels)
    assert labels[0].startswith("x" * 40)  # the kept title prefix, trimmed to make room
    tok = render.envtok("e-1")
    assert _flat_data(msg)[:3] == [  # rows stay addressed by index into this list
        cb2(render.CB_SESSION, tok, str(i)) for i in range(3)
    ]


def test_sessions_view_identical_short_titles_read_as_title_and_name() -> None:  # card #484
    # The same rule where nothing is clamped at all: two sessions sharing one short title read as
    # that title plus the name, with no "…" — the suffix is what distinguishes them, not a cut.
    sessions = [
        make_session("claude", title="Fix the roll"),
        make_session("claude-2", title="Fix the roll"),
    ]
    assert _flat_text(render.sessions_view("e-1", sessions, headless_count=0))[:2] == [
        "Fix the roll (claude)",
        "Fix the roll (claude-2)",
    ]


def test_session_detail_shows_name_title_cwd_and_age() -> None:  # CT-13
    # The three things card #346 names — the session name, the title, and Stop / « Back —
    # plus the cwd and relative age the list gave up. The title differs from the name, so a screen
    # rendering only the name would fail.
    session = make_session(
        "claude-2",
        title="Rework the Sessions UX",
        state=SessionState.running,
        cwd="/work/DesignAssistant",
    )
    msg = render.session_detail("e-1", "1", session, now=_NOW)
    assert "<b>claude-2</b>" in msg.text  # the slot name
    assert "running" in msg.text
    assert "Rework the Sessions UX" in msg.text  # the title
    assert "<code>DesignAssistant</code>" in msg.text  # cwd, /work-relative (D087)
    assert "5 minutes" in msg.text  # _NOW is +5 minutes from the default last_activity_at
    assert session.last_activity_at.isoformat() not in msg.text  # never an ISO timestamp
    tok = render.envtok("e-1")
    assert _flat_text(msg) == ["Stop", "« Back"]
    assert _flat_data(msg) == [
        cb2(render.CB_SESSION_STOP, tok, "1"),  # the action carries the row's own index
        cb(render.CB_SESSIONS, "e-1"),  # Back to the Sessions list
    ]


def test_session_detail_keyboard_is_one_row() -> None:  # #692
    # The session detail is laid out to the env-detail shaping rules by hand
    # (docs/ux/button-rows.md): one non-back control is an odd count, so rule 2 pairs the back
    # control with it and rule 1's "at most one single-button row" is met. Splitting the row again
    # turns this red.
    for session in (make_session("claude"), make_session("claude-2", title="Rework the UX")):
        msg = render.session_detail("e-1", "0", session, now=_NOW)
        assert [[b.text for b in row] for row in msg.buttons] == [["Stop", "« Back"]]


def test_session_detail_untitled_session_shows_the_name_twice() -> None:  # CT-06 / R4
    # The stated rule ("if it's empty, just show the session name") has ONE implementation, in the
    # worker: the wire title of an untitled session IS its name, and the detail renders it
    # verbatim. Both lines therefore read the same string — the operator's rule, not a defect.
    msg = render.session_detail("e-1", "0", make_session("claude", title="claude"), now=_NOW)
    assert msg.text.startswith("<b>claude</b> — running\nclaude\n")


def test_session_detail_title_is_escaped_and_capped() -> None:  # CT-13
    # The body line is HTML, so a markup-hostile title is escaped there (unlike the plain-text row
    # label). The clamp cuts the same RAW prefix _clamp_plain would (task 04a) and escapes what
    # survives — so the *rendered* line can run past _SESSION_TITLE_BUDGET when escaping expands it;
    # what stays bounded is the kept raw prefix, asserted here directly.
    long_title = "<b>a&b</b> " + "y" * 200
    msg = render.session_detail("e-1", "0", make_session("claude", title=long_title), now=_NOW)
    assert "&lt;b&gt;a&amp;b&lt;/b&gt;" in msg.text
    assert "<b>a&b</b>" not in msg.text
    title_line = msg.text.split("\n")[1]
    assert title_line.endswith("…")
    kept_raw = long_title[: render._SESSION_TITLE_BUDGET - 1]
    assert title_line == f"{render.esc(kept_raw)}…"


def test_session_list_and_detail_title_cut_at_the_same_raw_point() -> None:  # consult 5 / task 04a
    # A markup-dense title used to show 59 raw chars on the row (_clamp_plain, raw-measured) but
    # only 26 on the detail it opens (_clamp_escaped, escaped-measured) — this reds under that old
    # measure mismatch. Both sites now cut the identical raw prefix; only the detail escapes it.
    title = "A&B" * 25  # 75 raw chars; each "&" quintuples once escaped
    session = make_session("claude", title=title)  # name distinct from title (CT-17 pattern)
    row_label = _flat_text(render.sessions_view("e-1", [session], headless_count=0))[0]
    title_line = render.session_detail("e-1", "0", session, now=_NOW).text.split("\n")[1]
    assert row_label.endswith("…")
    assert title_line.endswith("…")
    kept_raw = row_label.removesuffix("…")
    assert kept_raw == title[: render._SESSION_TITLE_BUDGET - 1]  # the row's own cut point
    assert title_line == f"{render.esc(kept_raw)}…"  # the detail escapes that SAME raw prefix


def test_session_title_clamp_rendered_length_bound() -> None:  # task 04a
    # Pins the 360 that _SESSION_TITLE_BUDGET's comment and length-budgets.md quote as this line's
    # maximum. It falls on the UNCLAMPED branch — a title of exactly 60 raw chars fits the budget
    # and is escaped whole (60 × 6) — where a longer one is cut to 59 kept chars plus the "…" (355).
    for ch in ("'", '"'):  # html.escape's two widest substitutions, six chars each
        rendered = {
            n: len(
                render.session_detail(
                    "e-1", "0", make_session("claude", title=ch * n), now=_NOW
                ).text.split("\n")[1]
            )
            # from 1: make_session maps an empty title back to the name
            for n in [*range(1, 200), 500]
        }
        assert max(rendered.values()) == 360, ch  # over every title length, not just a long one
        assert rendered[60] == 360, ch
        assert rendered[61] == 355, ch  # the cut branch renders SHORTER than the uncut one
        assert rendered[500] == 355, ch


def test_session_detail_cwd_renders_relative_under_work() -> None:  # BT-01 (D087)
    # A cwd under the literal /work/ prefix shows the segment after it; a nested path keeps the
    # remaining segments. Pass explicit absolute cwds (the production shape) — the shared
    # make_session default stays untouched.
    for cwd, shown in (("/work/DesignAssistant", "DesignAssistant"), ("/work/a/b", "a/b")):
        text = render.session_detail("e-1", "0", make_session(cwd=cwd), now=_NOW).text
        assert f"<code>{shown}</code>" in text
        assert cwd not in text  # the absolute prefix is gone, never the full path


def test_session_detail_cwd_verbatim_cases() -> None:  # BT-01 (D087)
    # /work itself, a non-/work path, the non-match /workshop, and a bare degenerate /work/
    # all render the absolute path verbatim (the trailing-slash guard mirrors the worker).
    for cwd in ("/work", "/home/me", "/workshop", "/work/"):
        text = render.session_detail("e-1", "0", make_session(cwd=cwd), now=_NOW).text
        assert f"<code>{cwd}</code>" in text, cwd
    # The /work prefix-test is the literal "/work/" with trailing slash, so /workshop is never
    # mistaken for a child of /work and stripped to its tail.
    text = render.session_detail("e-1", "0", make_session(cwd="/workshop"), now=_NOW).text
    assert "<code>shop</code>" not in text


def test_session_detail_cwd_is_html_escaped() -> None:  # BT-01 (D087)
    # The transformed cwd is still HTML-escaped exactly as the raw value was: an under-/work
    # segment carrying markup-significant chars is escaped after the prefix is stripped.
    text = render.session_detail("e-1", "0", make_session(cwd="/work/a&b/<x>"), now=_NOW).text
    assert "<code>a&amp;b/&lt;x&gt;</code>" in text
    assert "a&b/<x>" not in text


def test_session_detail_relative_age_units() -> None:  # BT-01
    # The coarse single-unit relative age picks the largest unit that fits; correct sing/plural;
    # no "ago" suffix; "just now" under a minute. Each case is a known delta before _NOW.
    cases = [
        (timedelta(seconds=30), "just now"),
        (timedelta(seconds=0), "just now"),
        (timedelta(minutes=1), "1 minute"),
        (timedelta(minutes=5), "5 minutes"),
        (timedelta(minutes=59), "59 minutes"),
        (timedelta(hours=1), "1 hour"),
        (timedelta(hours=3), "3 hours"),
        (timedelta(hours=23, minutes=59), "23 hours"),
        (timedelta(days=1), "1 day"),
        (timedelta(days=2), "2 days"),
    ]
    for delta, expected in cases:
        session = make_session("claude", last_activity_at=_NOW - delta)
        text = render.session_detail("e-1", "0", session, now=_NOW).text
        # the activity line is "<code>{cwd}</code> · {age}" — assert the exact age phrase + no "ago"
        assert f"· {expected}" in text, (delta, expected, text)
        assert "ago" not in text


def test_session_detail_relative_age_naive_last_activity_does_not_crash() -> None:  # M1
    # A tz-naive last_activity_at (no offset) must not crash the session-detail render: the
    # renderer treats a naive datetime as UTC. Build a naive datetime 5 minutes before _NOW's
    # wall-clock and assert a sensible age renders (no TypeError on mixed naive/aware subtraction).
    naive = datetime(2026, 6, 16, 18, 25, 40)  # _NOW minus 5 minutes, tz-naive
    session = make_session("claude", last_activity_at=naive)
    assert "· 5 minutes" in render.session_detail("e-1", "0", session, now=_NOW).text


def test_session_two_arg_callback_round_trips_index_addressing() -> None:  # TR-04
    # A hyphenated session name no longer rides the callback_data — every session button carries
    # only <verb>:<envtok>:<index>, so the name (any length) can't overflow 64 bytes and the
    # dispatcher's colon partition still splits cleanly into (verb, envtok:index) → (envtok, index)
    # (D146). Pinned on the row that opens the detail and on the detail's own action.
    tok = render.envtok("e-1")
    session = make_session("claude-2")
    data = _flat_data(render.sessions_view("e-1", [session], headless_count=0))
    data += _flat_data(render.session_detail("e-1", "0", session, now=_NOW))
    assert f"sesd:{tok}:0" in data  # the row → detail, the 2-arg envtok:index shape
    assert f"sess:{tok}:0" in data  # Stop
    assert cb2(render.CB_SESSION, tok, "0") in data  # same, via the helper
    # the round-trip the dispatcher depends on: verb peels off, arg partitions into envtok:index
    verb, _, arg = f"sesd:{tok}:0".partition(":")
    assert verb == render.CB_SESSION
    assert arg.partition(":") == (tok, ":", "0")
    for candidate in data:
        assert len(candidate.encode()) <= render.CALLBACK_DATA_MAX


def test_sessions_view_empty_offers_start_and_back() -> None:  # TR-05
    msg = render.sessions_view("e-1", [], headless_count=0)
    assert "no interactive sessions" in msg.text.lower()
    data = _flat_data(msg)
    # the empty list is the same one row, [Start new, « Back] — it loses Refresh with the rest
    assert msg.buttons == [
        [
            render.button("Start new", cb(render.CB_SESSION_START, "e-1")),
            render.button("« Back", cb(render.CB_ENV, "e-1")),
        ]
    ]
    assert cb(render.CB_SESSIONS, "e-1") not in data  # no Refresh
    # no per-session rows
    assert not any(d.startswith(render.CB_SESSION + ":") for d in data)


def test_sessions_view_keyboard_shapes_with_and_without_headless() -> None:  # V10 / V11
    # The two shapes the operator's placement settles: the Headless control rides the bottom row
    # to the LEFT of « Back, which pushes Start-new onto a row of its own; with no headless
    # sessions the control is absent and the bottom row is the pair it has always been.
    rows = [make_session("claude"), make_session("claude-2")]
    with_headless = render.sessions_view("e-1", rows, headless_count=2)
    assert with_headless.buttons[-2:] == [
        [render.button("Start new", cb(render.CB_SESSION_START, "e-1"))],
        [
            render.button("Headless (2)", cb(render.CB_SESSIONS_HEADLESS, "e-1")),
            render.button("« Back", cb(render.CB_ENV, "e-1")),
        ],
    ]
    without = render.sessions_view("e-1", rows, headless_count=0)
    assert without.buttons[-1:] == [
        [
            render.button("Start new", cb(render.CB_SESSION_START, "e-1")),
            render.button("« Back", cb(render.CB_ENV, "e-1")),
        ]
    ]
    assert render.CB_SESSIONS_HEADLESS + ":e-1" not in _flat_data(without)
    # the count is the headless one, not the row count — the rows here are interactive
    assert with_headless.text == "<b>Sessions</b> (2)"


def test_sessions_view_with_no_interactive_rows_still_reaches_the_headless_screen() -> None:  # V10
    # An env running only headless sessions: the list is empty and says so about the kind it
    # shows, and the control that reaches the other kind is still on it.
    msg = render.sessions_view("e-1", [], headless_count=3)
    assert "no interactive sessions" in msg.text.lower()
    assert "Headless (3)" in _flat_text(msg)
    assert cb(render.CB_SESSIONS_HEADLESS, "e-1") in _flat_data(msg)


def test_headless_view_rows_are_titles_addressed_by_their_own_ref() -> None:  # V10
    # One row per headless session, labelled by title like an interactive row, but addressed by an
    # "h"-prefixed ref so the tap resolves against the list THIS screen stashed.
    sessions = [_headless("agent", title="Sweep the backlog"), _headless("agent-2", title="Lint")]
    msg = render.headless_sessions_view("e-1", sessions)
    assert _flat_text(msg)[:2] == ["Sweep the backlog", "Lint"]
    tok = render.envtok("e-1")
    assert _flat_data(msg)[:2] == [
        cb2(render.CB_SESSION, tok, "h0"),
        cb2(render.CB_SESSION, tok, "h1"),
    ]
    assert msg.text == "<b>Headless</b> (2)"
    # the only other control is the way back to the list that opened it
    assert msg.buttons[-1] == [render.button("« Back", cb(render.CB_SESSIONS, "e-1"))]


def test_headless_view_emptied_by_a_frame_is_not_a_dead_end() -> None:
    # The control that opens this screen is gated on a non-zero count, but a pushed set can empty
    # it under the operator: it renders the fact and keeps the way out.
    msg = render.headless_sessions_view("e-1", [])
    assert "no headless sessions" in msg.text.lower()
    assert msg.buttons == [[render.button("« Back", cb(render.CB_SESSIONS, "e-1"))]]


def test_session_row_ref_round_trips_and_names_its_screen() -> None:  # D146
    # The ref is what carries "which list" through the detail, the confirm and the confirmed stop.
    assert render.session_row_ref(3, headless=False) == "3"
    assert render.session_row_ref(3, headless=True) == "h3"
    assert render.parse_session_row_ref("3") == (False, "3")
    assert render.parse_session_row_ref("h3") == (True, "3")


def test_session_detail_back_target_follows_the_row_ref() -> None:  # V10
    # One detail screen serves both lists, so its « Back reads the ref rather than assuming.
    interactive = render.session_detail("e-1", "0", make_session("claude"), now=_NOW)
    headless = render.session_detail("e-1", "h0", _headless("agent"), now=_NOW)
    tok = render.envtok("e-1")
    assert _flat_data(interactive) == [
        cb2(render.CB_SESSION_STOP, tok, "0"),
        cb(render.CB_SESSIONS, "e-1"),
    ]
    # a headless row keeps the SAME verbs — the detail and the stop behind its confirm — and only
    # the ref and the screen it returns to differ
    assert _flat_data(headless) == [
        cb2(render.CB_SESSION_STOP, tok, "h0"),
        cb(render.CB_SESSIONS_HEADLESS, "e-1"),
    ]


def test_session_stop_confirm_yes_and_cancel() -> None:  # TR-06
    msg = render.session_stop_confirm("e-1", "0", "claude")
    assert "claude" in msg.text  # the name is resolved from the stash for display
    data = _flat_data(msg)
    tok = render.envtok("e-1")
    assert cb2(render.CB_SESSION_STOP_OK, tok, "0") in data  # confirmed Stop, same envtok:index
    assert cb2(render.CB_SESSION, tok, "0") in data  # Cancel → that session's detail


def test_launch_cwd_picker_renders_candidates_in_order() -> None:  # BT-01
    cwds = ["DesignAssistant", "DesignAssistant/docs", "Other"]
    msg = render.launch_cwd_picker("e-1", cwds)
    # title + prompt; no candidate paths in the body (they live only on button labels)
    assert "<b>Launch folder</b>" in msg.text
    assert "Tap a folder to launch in:" in msg.text
    # one <envtok>:<index>-addressed tap per candidate, in discovery order; no synthetic entry
    data = _flat_data(msg)
    tok = render.envtok("e-1")
    assert [d for d in data if d.startswith(render.CB_SESSION_CWD + ":")] == [
        cb2(render.CB_SESSION_CWD, tok, "0"),
        cb2(render.CB_SESSION_CWD, tok, "1"),
        cb2(render.CB_SESSION_CWD, tok, "2"),
    ]
    # button labels are the verbatim /work-relative paths (plain text), in order
    assert _flat_text(msg)[:3] == cwds
    # « Back → the Sessions list (matching the session stop confirm)
    assert cb(render.CB_SESSIONS, "e-1") in data
    # every callback_data stays under Telegram's limit
    for d in data:
        assert len(d.encode()) <= render.CALLBACK_DATA_MAX


def test_launch_cwd_picker_single_candidate_is_a_one_row_picker() -> None:  # BT-01 (1-candidate)
    msg = render.launch_cwd_picker("e-1", ["DesignAssistant"])
    data = _flat_data(msg)
    tok = render.envtok("e-1")
    assert data == [cb2(render.CB_SESSION_CWD, tok, "0"), cb(render.CB_SESSIONS, "e-1")]


def test_launch_cwd_picker_label_is_verbatim_unescaped() -> None:  # BT-01 (verbatim-label contract)
    # A candidate path with HTML metacharacters renders VERBATIM as a button label (plain text, NOT
    # HTML-escaped): Telegram button text is not parse_mode=HTML, so the raw path is the label.
    cwds = ["a<b>/c", "a&b"]
    msg = render.launch_cwd_picker("e-1", cwds)
    assert _flat_text(msg)[:2] == cwds  # the metacharacters are NOT escaped to &lt; / &amp;


# --- restart ----------------------------------------------------------------------------


def test_running_detail_offers_restart() -> None:  # TS-01-01 / BT-01
    env = ready_env()
    data = _flat_data(render.env_detail(env))
    assert cb(render.CB_RESTART, env.env_id) in data
    # alongside the existing running-branch actions + Back
    assert cb(render.CB_TUNNEL, env.env_id) in data
    assert cb(render.CB_SESSIONS, env.env_id) in data
    assert cb(render.CB_STOP, env.env_id) in data
    assert cb(render.CB_DELETE, env.env_id) in data
    assert cb(render.CB_MENU, "ls") in data  # « Back to the env list


def test_not_running_detail_omits_restart() -> None:  # TS-01-02 / BT-01
    # The controller refuses restart on anything but a running env, so offering the button
    # elsewhere would only ever produce a 409 card.
    restart = render.CB_RESTART
    for status in (
        EnvStatus.stopped,
        EnvStatus.error,
        EnvStatus.provisioning,
        EnvStatus.starting,
        EnvStatus.stopping,
        EnvStatus.deleting,
    ):
        data = _flat_data(render.env_detail(make_env(status=status)))
        assert not any(d == restart or d.startswith(restart + ":") for d in data)


def test_restart_confirm_offers_one_confirmation_and_a_way_back() -> None:  # BT-02
    # ONE dialog with two controls, mirroring the stop/kill/delete/reset confirm shape exactly.
    msg = render.restart_confirm("e-1", "My Env")
    data = _flat_data(msg)
    assert data == [cb(render.CB_RESTART_OK, "e-1"), cb(render.CB_ENV, "e-1")]
    assert "restart" in msg.text.lower()


def test_restart_confirm_names_the_cost_of_the_pod_recreate() -> None:  # BT-02
    # The price R11 accepts is what the operator is being asked to accept, so the copy says it:
    # the pod is recreated and running sessions go with it.
    text = render.restart_confirm("e-1", "My Env").text
    assert "sessions" in text.lower()


def test_restart_confirm_escapes_the_label() -> None:  # M-1
    # The label is the env's display NAME — free operator text — and Telegram parses the message as
    # HTML, so an unescaped `<` breaks the whole send, not just the line.
    msg = render.restart_confirm("e-1", "<b>My Env</b>")
    assert "&lt;b&gt;My Env&lt;/b&gt;" in msg.text


def test_capacity_renders_the_operator_format() -> None:  # R3 / CT-03 / card #508
    # The whole operator-provided layout, end to end: the usage header with its percentage, the
    # admission pair, a row carrying usage / limits and one carrying limits alone. The wire's
    # node-level committed figure is present and renders nowhere.
    cap = CapacityView(
        node="srvk8s4",
        allocatable_memory="60Gi",
        used_memory="21Gi",
        committed_memory="56Gi",
        running_environments=1,
        overflow_environments=0,
        exempt_environments=0,
        overflow_slots=0,
        max_environments=5,
        environments=[
            CapacityEnvironment(
                env_id="e-1", status=EnvStatus.running, committed_memory="8Gi", used_memory="2Gi"
            ),
            CapacityEnvironment(env_id="e-2", status=EnvStatus.stopped, committed_memory="4Gi"),
        ],
    )
    msg = render.capacity_view(cap, {"e-1": "KubeCoderTestRepo-1"})
    assert msg.text.splitlines() == [
        "<b>Capacity</b> · srvk8s4",
        "Memory usage: <b>21.0Gi</b> / <b>60.0Gi</b> · 35.0%",
        # slice 155 R3: the count is the wire's, so it reads 1 over two rows — the stopped env is
        # a row that holds no slot.
        "Running environments: <b>1</b> / <b>5</b>",
        "",
        "Environments:",
        # rows read by label, so the fallback `e-2` heads the running `KubeCoderTestRepo-1` (#643)
        "• e-2 — stopped — 4.0Gi",
        "• KubeCoderTestRepo-1 — running — 2.0Gi / 8.0Gi",
    ]


def _capacity_rows(cap: CapacityView, labels: dict[str, str]) -> list[str]:
    return [
        line for line in render.capacity_view(cap, labels).text.splitlines() if line.startswith("•")
    ]


def _capacity_of(*env_ids: str) -> CapacityView:
    return CapacityView(
        node="srvk8s4",
        allocatable_memory="60Gi",
        used_memory="21Gi",
        committed_memory="56Gi",
        running_environments=len(env_ids),
        overflow_environments=0,
        exempt_environments=0,
        overflow_slots=0,
        max_environments=5,
        environments=[
            CapacityEnvironment(env_id=e, status=EnvStatus.running, committed_memory="8Gi")
            for e in env_ids
        ],
    )


def test_capacity_rows_read_in_the_env_lists_order() -> None:  # #643
    # /capacity sorts on the label each row shows, by the same comparison the env list uses — case
    # insensitively, digit runs as numbers — so the two screens put an env in the same place. The
    # wire hands both of them creation order.
    labels = {"c-1": "Zed", "c-2": "env10", "c-3": "env2", "c-4": "aRepo"}
    assert _capacity_rows(_capacity_of("c-1", "c-2", "c-3", "c-4"), labels) == [
        "• aRepo — running — 8.0Gi",
        "• env2 — running — 8.0Gi",
        "• env10 — running — 8.0Gi",
        "• Zed — running — 8.0Gi",
    ]
    listed = render.env_list([make_env(env_id, name=name) for env_id, name in labels.items()])
    assert _flat_text(listed)[:-3] == [  # the trailing rows are [Create, Stopped] / [« Back]
        f"✅ {name} · running" for name in ("aRepo", "env2", "env10", "Zed")
    ]


def test_capacity_row_missing_from_the_label_map_sorts_on_its_env_id() -> None:  # #643 / BT-04
    # A capacity env absent from the label map still renders, still falls back to its env_id — and
    # sorts on that fallback, since it is the label the row shows.
    labels = {"c-1": "zeta", "c-2": "alpha"}
    assert _capacity_rows(_capacity_of("c-1", "c-2", "m-9"), labels) == [
        "• alpha — running — 8.0Gi",
        "• m-9 — running — 8.0Gi",
        "• zeta — running — 8.0Gi",
    ]


def test_capacity_usage_unavailable_keeps_the_total_and_the_limits() -> None:  # R7 / CT-07
    # The day-one state: the controller could not read metrics, so every usage field is null. The
    # view says so and still carries the node, the total and each env's limit.
    cap = CapacityView(
        node="srvk8s4",
        allocatable_memory="60Gi",
        committed_memory="56Gi",
        running_environments=1,
        overflow_environments=0,
        exempt_environments=0,
        overflow_slots=0,
        max_environments=5,
        environments=[
            CapacityEnvironment(env_id="e-1", status=EnvStatus.running, committed_memory="8Gi"),
        ],
    )
    msg = render.capacity_view(cap, {"e-1": "My Env"})
    assert msg.text.splitlines() == [
        "<b>Capacity</b> · srvk8s4",
        "Memory usage: unavailable · total <b>60.0Gi</b>",
        # the count is not a metrics reading, so it answers whatever the metrics API did
        "Running environments: <b>1</b> / <b>5</b>",
        "",
        "Environments:",
        # a running env with no sample takes the limits-only form — the row keys off the null
        # usage, not off the status
        "• My Env — running — 8.0Gi",
    ]


def test_capacity_never_states_the_node_wide_commitment() -> None:  # card #508
    # Admission counts environments (D066), so the summed limits and the overcommit factor over
    # them gate nothing and are not shown — not even here, where they sit above the node's total.
    cap = CapacityView(
        node="srvk8s4",
        allocatable_memory="60Gi",
        used_memory="30Gi",
        committed_memory="90Gi",
        running_environments=0,
        overflow_environments=0,
        exempt_environments=0,
        overflow_slots=0,
        max_environments=5,
    )
    text = render.capacity_view(cap, {}).text
    assert "Memory usage: <b>30.0Gi</b> / <b>60.0Gi</b> · 50.0%" in text
    assert "Committed" not in text and "90.0Gi" not in text and "×" not in text
    assert "Environments:" not in text  # no envs → no env section, as before
    # …and the admission pair is a header line, not part of that section: an empty node still
    # states how much room it has.
    assert "Running environments: <b>0</b> / <b>5</b>" in text


# --- the admission pair (slice 155 R3) ---------------------------------------------------


def test_capacity_states_the_wires_count_not_the_row_count() -> None:  # slice 155 R3
    # The numerator is the admission gate's slot count as the controller resolved it. Three rows,
    # one slot: re-deriving the figure from the rows below would render 3 and misstate the gate.
    cap = CapacityView(
        node="srvk8s4",
        allocatable_memory="60Gi",
        used_memory="21Gi",
        committed_memory="8Gi",
        running_environments=1,
        overflow_environments=0,
        exempt_environments=0,
        overflow_slots=0,
        max_environments=5,
        environments=[
            CapacityEnvironment(env_id="e-1", status=EnvStatus.running, committed_memory="8Gi"),
            CapacityEnvironment(env_id="e-2", status=EnvStatus.stopped, committed_memory="8Gi"),
            CapacityEnvironment(env_id="e-3", status=EnvStatus.stopped, committed_memory="8Gi"),
        ],
    )
    text = render.capacity_view(cap, {}).text
    assert "Running environments: <b>1</b> / <b>5</b>" in text
    assert "<b>3</b>" not in text


def test_capacity_uncapped_node_renders_the_count_with_no_denominator() -> None:  # D140
    # The node carries no maxEnvironments entry, so there is no cap to state — the gate refuses
    # everything there and the refusal is where the operator learns that. The count still renders.
    cap = CapacityView(
        node="srvk8s4",
        allocatable_memory="60Gi",
        used_memory="21Gi",
        committed_memory="8Gi",
        running_environments=2,
        overflow_environments=0,
        exempt_environments=0,
        overflow_slots=0,
    )
    text = render.capacity_view(cap, {}).text
    assert "Running environments: <b>2</b>" in text
    assert "Running environments: <b>2</b> /" not in text  # no denominator, and none invented
    assert "None" not in text


def test_capacity_zero_total_omits_the_percentage() -> None:  # CT-14
    # A zero allocatable total must not divide by zero: the ratio drops and every figure that is
    # still meaningful stays.
    cap = CapacityView(
        node="srvk8s4",
        allocatable_memory="0",
        used_memory="2Gi",
        committed_memory="4Gi",
        running_environments=1,
        overflow_environments=0,
        exempt_environments=0,
        overflow_slots=0,
        max_environments=5,
    )
    text = render.capacity_view(cap, {}).text
    assert "Memory usage: <b>2.0Gi</b> / <b>0.0Gi</b>" in text
    assert "%" not in text


def test_capacity_zero_usage_is_a_measurement() -> None:  # CT-16
    # "0" is a measured value, not a missing one: it renders as a usage figure at both levels.
    cap = CapacityView(
        node="srvk8s4",
        allocatable_memory="60Gi",
        used_memory="0",
        committed_memory="8Gi",
        running_environments=1,
        overflow_environments=0,
        exempt_environments=0,
        overflow_slots=0,
        max_environments=5,
        environments=[
            CapacityEnvironment(
                env_id="e-1", status=EnvStatus.running, committed_memory="8Gi", used_memory="0"
            ),
        ],
    )
    text = render.capacity_view(cap, {}).text
    assert "Memory usage: <b>0.0Gi</b> / <b>60.0Gi</b> · 0.0%" in text
    assert "• e-1 — running — 0.0Gi / 8.0Gi" in text
    assert "unavailable" not in text


@pytest.mark.parametrize(
    ("quantity", "expected"),
    [
        ("60Gi", "60.0Gi"),  # already Gi
        ("61440Mi", "60.0Gi"),  # Mi → Gi
        ("62914560Ki", "60.0Gi"),  # Ki → Gi
        ("64424509440", "60.0Gi"),  # bare bytes → Gi
        ("512Mi", "0.5Gi"),  # sub-Gi rounds to one decimal
        ("64G", "59.6Gi"),  # decimal G (1000-based) → binary Gi
        ("2Ti", "2048.0Gi"),  # Ti → Gi
        ("not-a-quantity", "not-a-quantity"),  # unparseable → verbatim, no raise
        ("Gi", "Gi"),  # suffix with no number → verbatim
    ],
)
def test_to_gi_normalises_and_degrades(quantity: str, expected: str) -> None:  # R10
    assert render._to_gi(quantity) == expected


def test_capacity_normalises_mixed_source_units_to_gi() -> None:  # R10
    # A CapacityView whose figures arrive in MIXED source units (Ki, Mi, Gi, bare bytes) renders
    # every one in Gi to one decimal — no Ki/Mi leaks into the operator-facing text.
    cap = CapacityView(
        node="srvk8s4",
        allocatable_memory="62914560Ki",  # 60 Gi expressed in Ki
        used_memory="4Gi",
        committed_memory="57344Mi",  # 56 Gi expressed in Mi
        running_environments=1,
        overflow_environments=0,
        exempt_environments=0,
        overflow_slots=0,
        max_environments=5,
        environments=[
            CapacityEnvironment(
                env_id="e-1",
                status=EnvStatus.running,
                committed_memory="8192Mi",
                used_memory="2097152Ki",  # 2 Gi expressed in Ki
            ),
        ],
    )
    msg = render.capacity_view(cap, {})
    assert "60.0Gi" in msg.text
    assert "4.0Gi" in msg.text
    assert "• e-1 — running — 2.0Gi / 8.0Gi" in msg.text  # both per-env figures normalised
    assert "Ki" not in msg.text and "Mi" not in msg.text  # no mixed units survive


def test_capacity_unparseable_memory_does_not_raise() -> None:  # R10 / CT-14
    # An unexpected / unparseable quantity string degrades gracefully (rendered verbatim) rather
    # than crashing the whole capacity view.
    cap = CapacityView(
        node="srvk8s4",
        allocatable_memory="unknown",
        used_memory="21Gi",
        committed_memory="56Gi",
        running_environments=1,
        overflow_environments=0,
        exempt_environments=0,
        overflow_slots=0,
        max_environments=5,
        environments=[
            CapacityEnvironment(
                env_id="e-1", status=EnvStatus.running, committed_memory="???", used_memory="!!!"
            ),
        ],
    )
    msg = render.capacity_view(cap, {})
    assert "unknown" in msg.text  # verbatim fallback, no exception
    assert "21.0Gi" in msg.text  # the parseable figures still normalise
    assert "• e-1 — running — !!! / ???" in msg.text  # both env figures degrade verbatim
    # an unreadable total yields no ratio rather than a guessed one
    assert "%" not in msg.text


def test_refusal_admission_renders_capacity_numbers_and_hint() -> None:
    problem = Problem(
        type="admission-blocked",
        title="Node at capacity",
        status=409,
        node="srvk8s4",
        runningEnvironments=5,
        overflowEnvironments=0,
        overflowSlots=0,
        maxEnvironments=5,
    )
    text = render.refusal(problem)
    assert "srvk8s4" in text
    assert "5/5" in text
    assert "Stop or delete" in text


@pytest.mark.parametrize(
    ("running", "overflow", "exempt", "line"),
    [
        (9, 1, 0, "Running environments: <b>9</b> / <b>8</b> (1 on a timer overflow slot)"),
        (9, 2, 0, "Running environments: <b>9</b> / <b>8</b> (2 on timer overflow slots)"),
        # slice 246 V11: the exempt envs follow inside the same parentheses, the overflow clause
        # worded as it is without them.
        (5, 0, 2, "Running environments: <b>5</b> / <b>8</b> (+2 exempt)"),
        (
            9,
            1,
            2,
            "Running environments: <b>9</b> / <b>8</b> (1 on a timer overflow slot, +2 exempt)",
        ),
        (
            10,
            2,
            1,
            "Running environments: <b>10</b> / <b>8</b> (2 on timer overflow slots, +1 exempt)",
        ),
    ],
)
def test_capacity_line_names_the_overflow_and_the_exempt_envs(
    running: int, overflow: int, exempt: int, line: str
) -> None:  # 240 V13 / 246 V11
    cap = CapacityView(
        node="srvk8s4",
        allocatable_memory="60Gi",
        committed_memory="56Gi",
        running_environments=running,
        overflow_environments=overflow,
        overflow_slots=2,
        exempt_environments=exempt,
        max_environments=8,
        environments=[],
    )
    assert line in render.capacity_view(cap, {}).text.splitlines()


def test_capacity_line_reads_r11s_verbatim_exempt_line() -> None:  # 246 V11
    cap = CapacityView(
        node="srvk8s4",
        allocatable_memory="60Gi",
        committed_memory="56Gi",
        running_environments=5,
        overflow_environments=0,
        overflow_slots=0,
        exempt_environments=2,
        max_environments=5,
        environments=[],
    )
    lines = render.capacity_view(cap, {}).text.splitlines()
    assert "Running environments: <b>5</b> / <b>5</b> (+2 exempt)" in lines


@pytest.mark.parametrize(
    ("overflow", "exempt", "line"),
    [
        (0, 0, "Node <b>srvk8s4</b> is at capacity (8/8)."),
        (1, 0, "Node <b>srvk8s4</b> is at capacity (9/8, 1 on a timer overflow slot)."),
        (2, 0, "Node <b>srvk8s4</b> is at capacity (10/8, 2 on timer overflow slots)."),
        # slice 246 V11: the exempt envs after the overflow clause, inside the same parentheses.
        (0, 2, "Node <b>srvk8s4</b> is at capacity (8/8, +2 exempt)."),
        (1, 2, "Node <b>srvk8s4</b> is at capacity (9/8, 1 on a timer overflow slot, +2 exempt)."),
        (2, 2, "Node <b>srvk8s4</b> is at capacity (10/8, 2 on timer overflow slots, +2 exempt)."),
    ],
)
def test_refusal_admission_names_the_overflow_and_the_exempt_envs(
    overflow: int, exempt: int, line: str
) -> None:  # 240 V13 / 246 V11
    problem = Problem(
        type="admission-blocked",
        title="Node at capacity",
        status=409,
        node="srvk8s4",
        runningEnvironments=8 + overflow,
        maxEnvironments=8,
        overflowEnvironments=overflow,
        overflowSlots=2,
        exemptEnvironments=exempt,
    )
    lines = render.refusal(problem).splitlines()
    assert line in lines
    assert lines[-1] == "Stop or delete an env, then try again."


def test_refusal_admission_reads_r11s_verbatim_exempt_line() -> None:  # 246 V11
    problem = Problem(
        type="admission-blocked",
        title="Node at capacity",
        status=409,
        node="srvk8s4",
        runningEnvironments=5,
        maxEnvironments=5,
        overflowEnvironments=0,
        overflowSlots=0,
        exemptEnvironments=2,
    )
    assert "Node <b>srvk8s4</b> is at capacity (5/5, +2 exempt)." in render.refusal(problem)


def test_refusal_admission_without_the_exempt_extension_reads_as_today() -> None:  # 246 V11
    # A controller that predates the extension sends none: the line is the count and overflow alone.
    problem = Problem(
        type="admission-blocked",
        title="Node at capacity",
        status=409,
        node="srvk8s4",
        runningEnvironments=9,
        maxEnvironments=8,
        overflowEnvironments=1,
        overflowSlots=2,
    )
    assert "Node <b>srvk8s4</b> is at capacity (9/8, 1 on a timer overflow slot)." in (
        render.refusal(problem)
    )


def test_refusal_generic_uses_title_and_detail() -> None:
    problem = Problem(
        type="namespace-not-whitelisted",
        title="Namespace not whitelisted",
        status=403,
        detail="owner 'acme' is not whitelisted",
    )
    text = render.refusal(problem)
    assert "Namespace not whitelisted" in text
    assert "acme" in text


def test_refusal_internal_never_renders_its_detail() -> None:  # slice 085 (§4c)
    # An `internal` problem's detail says what broke INSIDE the controller, not what the operator
    # should do — here the raw httpx failure a failed worker call used to hand straight to the
    # chat. The refusal keeps the controller's title and swaps the detail for the retry line, so
    # neither the exception repr nor the URL it carries reaches the operator.
    problem = Problem(
        type="internal",
        title="Worker call failed",
        status=500,
        detail=(
            'ConnectError("[Errno -2] Name or service not known") — '
            "https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/500"
        ),
    )
    text = render.refusal(problem)
    assert "Worker call failed" in text  # the curated title still reaches the operator
    assert "http" not in text
    assert "developer.mozilla.org" not in text
    assert "ConnectError" not in text
    assert "try again" in text.lower()


def test_refusal_internal_without_detail_renders_cleanly() -> None:  # slice 085 (§4c)
    # What the controller sends today (it pins detail=None on the internal outcomes): title plus
    # the retry line, and nothing else — no blank line, no dangling separator.
    problem = Problem(type="internal", title="Something failed", status=500)
    text = render.refusal(problem)
    assert text.splitlines() == ["<b>Something failed</b>", render._RETRY_LINE]


def test_refusal_suppression_is_internal_only_not_type_blind() -> None:  # slice 085 (§4c)
    # Only `internal` loses its detail. Every other type's detail is operator-facing copy and
    # still renders — including a type refusal() has no special case for.
    problem = Problem(
        type="capability-unavailable",
        title="Tunnel unavailable",
        status=409,
        detail="the code tunnel is not enabled for this environment",
    )
    text = render.refusal(problem)
    assert "the code tunnel is not enabled for this environment" in text


def test_a_banner_sits_above_the_content_in_a_quote_block_and_keeps_the_buttons() -> None:
    # 241 §4.2 — the refusal above the alert's content, the buttons kept so a retry works.
    content = render.issues_notification(
        make_env("e-1", issues=[dead_weight_issue()], cleanup_pending=True)
    )
    banner = render.refusal(Problem(type="conflict", title="Refused", status=409, detail="why"))
    bannered = render.with_banner(content, banner)
    assert bannered.text == f"<blockquote>{banner}</blockquote>\n{content.text}"
    assert bannered.buttons == content.buttons


def test_without_banner_takes_off_exactly_the_banner() -> None:  # 241 §4.2
    # What makes a second refusal replace the banner rather than stack a second one: the content
    # comes back whole, including a quote block of its own further down.
    content = "<b>Timer</b>\nPrompt:\n<blockquote>do it</blockquote>"
    rendered = render.RenderedMessage(content)
    banner = render.refusal(Problem(type="conflict", title="Refused", status=409, detail="why"))
    assert render.without_banner(render.with_banner(rendered, banner).text) == content
    assert render.without_banner(content) == content  # no banner: unchanged


def test_no_alert_with_buttons_opens_with_a_quote_block() -> None:  # 241 §4.2
    # The invariant without_banner rests on: a message that opens with a quote block carries a
    # banner. Both alerts that can take one open with their bold header.
    alerts = [
        render.issues_notification(make_env(issues=[dead_weight_issue()], cleanup_pending=True)),
        render.enrollment_prompt(make_enrollment()),
    ]
    for alert in alerts:
        assert alert.buttons
        assert not alert.text.startswith("<blockquote>")


def test_esc_escapes_html() -> None:
    assert render.esc("<b>&") == "&lt;b&gt;&amp;"


# --- clients (187) ----------------------------------------------------------------------


def test_clients_view_rows_carry_name_and_source_opening_the_detail() -> None:  # 187 V08
    # One row per named client, both halves listed, each row saying which it is beside the name —
    # the way an env row says its status — and opening that client's detail addressed
    # <gentoken>:<index>. Refresh re-lists.
    clients = [
        make_client("bot", source=ClientSource.static),
        make_client("vscode-laptop"),
    ]
    msg = render.clients_view(clients, token="ab12cd34")
    assert msg.text == "<b>Clients</b> (2)"
    assert _flat_text(msg)[:2] == ["bot · static", "vscode-laptop · minted"]
    data = _flat_data(msg)
    assert data[:2] == [
        cb2(render.CB_CLIENT, "ab12cd34", "0"),
        cb2(render.CB_CLIENT, "ab12cd34", "1"),
    ]
    assert cb(render.CB_CLIENTS) in data  # Refresh


def test_client_callback_data_never_carries_the_name() -> None:  # 187 P4 / D146 form 3
    # The name is proposed by the enrolling machine and bounded by nothing Telegram's 64 bytes can
    # hold, so it rides the STASH, never the callback_data — at a 40-char name (the controller's
    # own maximum) every button is still addressed by index and stays inside the cap.
    name = "m" * 40
    msg = render.clients_view([make_client(name)], token="ab12cd34")
    detail = render.client_detail("ab12cd34", "0", make_client(name))
    confirm = render.client_revoke_confirm("ab12cd34", "0", name)
    data = _flat_data(msg) + _flat_data(detail) + _flat_data(confirm)
    assert not any(name in d for d in data)
    assert all(len(d.encode("utf-8")) <= render.CALLBACK_DATA_MAX for d in data)


def test_clients_view_empty_offers_refresh_and_the_way_home() -> None:
    msg = render.clients_view([], token="ab12cd34")
    assert "No clients" in msg.text
    assert _flat_data(msg) == [cb(render.CB_CLIENTS), cb(render.CB_MENU, "home")]


def test_client_detail_minted_offers_revoke() -> None:  # 187 V08
    msg = render.client_detail("ab12cd34", "1", make_client("vscode-laptop"))
    assert "<b>vscode-laptop</b> — minted" in msg.text
    assert _flat_text(msg) == ["Revoke", "« Back"]
    assert _flat_data(msg) == [
        cb2(render.CB_CLIENT_REVOKE, "ab12cd34", "1"),
        cb(render.CB_CLIENTS),
    ]


def test_client_detail_static_says_how_instead_of_offering_revoke() -> None:  # 187 V08 / R1
    # A chart-provisioned client keeps 182b's restart-to-revoke, which this API cannot perform —
    # so the screen states how it IS revoked rather than offering a control that would 409. The
    # copy is what stops the missing button from reading as an omission.
    msg = render.client_detail("ab12cd34", "0", make_client("bot", source=ClientSource.static))
    assert "chart" in msg.text and "redeploy" in msg.text
    assert _flat_data(msg) == [cb(render.CB_CLIENTS)]
    assert not any(d.startswith(render.CB_CLIENT_REVOKE + ":") for d in _flat_data(msg))


def test_client_revoke_confirm_names_the_client_and_backs_to_its_detail() -> None:  # 187 V08
    # The affirmative follows the `Yes, <verb>` pattern (docs/ux/confirmations.md), the copy names
    # what is lost, and both controls carry the detail's own <gentoken>:<index> so the confirmed
    # revoke resolves the row the operator saw and « Back returns to THAT client's detail.
    msg = render.client_revoke_confirm("ab12cd34", "1", "vscode-laptop")
    assert "Revoke the credential for <b>vscode-laptop</b>?" in msg.text
    assert "next request" in msg.text
    assert _flat_text(msg) == ["Yes, revoke", "« Back"]
    assert _flat_data(msg) == [
        cb2(render.CB_CLIENT_REVOKE_OK, "ab12cd34", "1"),
        cb2(render.CB_CLIENT, "ab12cd34", "1"),
    ]


def test_client_name_is_escaped_in_the_body_not_in_the_row_label() -> None:
    # Body copy is parse_mode=HTML and button text is plain, the split every other renderer keeps.
    detail = render.client_detail("ab12cd34", "0", make_client("a&b"))
    assert "a&amp;b" in detail.text
    assert _flat_text(render.clients_view([make_client("a&b")], token="ab12cd34"))[0] == (
        "a&b · minted"
    )


# --- client enrollment: the approve/deny prompt (187) ------------------------------------


def test_enrollment_prompt_carries_the_code_and_both_answers() -> None:  # 187 V11
    # The verification code is the whole point of the message — it is what the operator compares
    # against the screen of the machine asking — and both answers address the request id INLINE
    # (form 1), so the prompt survives the bot restart that would drop a stash.
    request = make_enrollment("vscode-laptop", verification_code="418293")
    msg = render.enrollment_prompt(request)
    assert "<b>vscode-laptop</b>" in msg.text
    assert "418293" in msg.text
    assert _flat_text(msg) == ["Approve", "Deny"]
    assert _flat_data(msg) == [
        cb(render.CB_ENROLL_OK, request.request_id),
        cb(render.CB_ENROLL_NO, request.request_id),
    ]


def test_enrollment_prompt_says_a_re_enrolment_replaces_the_old_credential() -> None:  # 187 V18
    # There is no second confirm in front of approving, so the prompt IS the gate: a name that
    # already holds a record has to say that approving kills the old credential, and a name that
    # does not must not say it.
    replacing = render.enrollment_prompt(make_enrollment(replaces_existing=True))
    assert "already holds a credential" in replacing.text
    assert "stops working immediately" in replacing.text
    assert "already holds a credential" not in render.enrollment_prompt(make_enrollment()).text


def test_enrollment_prompt_fits_the_callback_budget_at_a_max_name() -> None:  # 187 V15/R8
    # R8's wire-contract fact, asserted where it bites: the id rides inline, so its width is what
    # the 64-byte cap is spent on. The name — up to the controller's 40 characters — never touches
    # the callback_data, so no name can make a prompt unrenderable.
    request = make_enrollment("m" * 40, request_id="Jx7q2fL0aQ9vBn3wRt8sYz")
    data = _flat_data(render.enrollment_prompt(request))
    assert all(len(d.encode("utf-8")) <= render.CALLBACK_DATA_MAX for d in data)
    assert not any("m" * 40 in d for d in data)


def test_enrollment_name_is_escaped_in_the_body() -> None:
    assert "a&amp;b" in render.enrollment_prompt(make_enrollment("a&b")).text


def test_enrollment_terminals_carry_no_controls() -> None:  # 187 V11
    # All three terminals are button-less: the request is resolved (or was already), so a control
    # left on the message would only invite a tap that changes nothing.
    for msg in (
        render.enrollment_approved(),
        render.enrollment_denied(),
        render.enrollment_closed(),
    ):
        assert msg.buttons == []
    assert "approved" in render.enrollment_approved().text
    assert "denied" in render.enrollment_denied().text
    assert "already answered" in render.enrollment_closed().text


# --- 228: a timer failure record's words ------------------------------------------------------

_LABELS = {"e-1": "KubeCoder-1"}


@pytest.mark.parametrize(
    ("reason", "reached", "unreached"),
    [
        (TimerFailureReason.in_use, "every environment was in use", None),
        (TimerFailureReason.no_environment, "the project has no environment a run may take", None),
        (TimerFailureReason.no_capacity, "no capacity to start an environment", None),
        (TimerFailureReason.start, "could not start KubeCoder-1", "could not start an environment"),
        (
            TimerFailureReason.worker_unreachable,
            "could not reach the worker in KubeCoder-1",
            "could not reach the worker",
        ),
        (TimerFailureReason.timeout, "timed out in KubeCoder-1", "timed out"),
        (
            TimerFailureReason.turn_error,
            "the turn ended in an error in KubeCoder-1",
            "the turn ended in an error",
        ),
        (
            TimerFailureReason.controller_restarted,
            "lost to a controller restart in KubeCoder-1",
            "lost to a controller restart",
        ),
        (
            TimerFailureReason.controller_error,
            "the controller hit an unexpected error in KubeCoder-1",
            "the controller hit an unexpected error",
        ),
    ],
)
def test_every_timer_failure_reason_has_its_words(reason, reached, unreached) -> None:  # 228 V12
    # A skip's words never name an environment — its judged lines do; a failure's name the one the
    # run reached, and read whole without one (a controller-error before the pick carries none).
    assert render.timer_reason(timer_failure(reason, env_id="e-1"), _LABELS) == reached
    assert render.timer_reason(timer_failure(reason), _LABELS) == (unreached or reached)


def test_the_reason_table_covers_every_reason_on_the_wire() -> None:  # 228 V12
    worded = set(render._TIMER_SKIP_WORDS) | set(render._TIMER_FAILED_WORDS)
    assert worded == set(TimerFailureReason)


@pytest.mark.parametrize(
    ("reason", "head"),
    [
        (TimerFailureReason.no_environment, "⏭ Timer skipped"),
        (TimerFailureReason.controller_error, "❌ Timer failed"),
    ],
)
def test_the_notification_heads_with_the_outcome(reason, head) -> None:  # 228 V03 / V12
    msg = render.timer_failure_notification(
        make_timer(), timer_failure(reason), {}, retries_used_up=False
    )
    assert msg.text == f"{head}: Nightly triage · KubeCoderApp/KubeCoder — " + render.timer_reason(
        timer_failure(reason), {}
    )
    assert msg.buttons == []


def test_a_start_failure_lists_its_judged_environment() -> None:  # 228 V12
    failure = timer_failure(
        TimerFailureReason.start, env_id="e-1", judged=[("e-1", "error after its start")]
    )
    msg = render.timer_failure_notification(make_timer(), failure, _LABELS, retries_used_up=False)
    assert msg.text == (
        "❌ Timer failed: Nightly triage · KubeCoderApp/KubeCoder — could not start KubeCoder-1:\n"
        "• KubeCoder-1: error after its start"
    )


def test_the_notification_that_enters_the_error_state_says_the_retries_are_used_up() -> None:
    # 255 V05: the line closes the message, under the judged environments when there are any.
    used_up = "Its retries are used up: it runs again only on Run now."
    plain = render.timer_failure_notification(
        make_one_off(failed_runs=4),
        timer_failure(TimerFailureReason.timeout, env_id="e-1"),
        _LABELS,
        retries_used_up=True,
    )
    assert plain.text == (
        "❌ Timer failed: Nightly triage · KubeCoderApp/KubeCoder — timed out in KubeCoder-1\n"
        f"{used_up}"
    )
    assert plain.buttons == []
    judged = render.timer_failure_notification(
        make_one_off(failed_runs=4),
        timer_failure(judged=[("e-1", "session claude-2 is working")]),
        _LABELS,
        retries_used_up=True,
    )
    assert judged.text == (
        "⏭ Timer skipped: Nightly triage · KubeCoderApp/KubeCoder — every environment was in use:\n"
        "• KubeCoder-1: session claude-2 is working\n"
        f"{used_up}"
    )


def test_the_judged_lines_are_capped_with_a_tail() -> None:  # 228 V03 — "and N more"
    judged = [(f"e-{i}", "not running (stopped)") for i in range(1, 9)]
    lines = render.timer_judged_lines(timer_failure(judged=judged), _LABELS)
    assert len(lines) == render._TIMER_JUDGED_CAP + 1
    assert lines[0] == "• KubeCoder-1: not running (stopped)"
    assert lines[-1] == f"… and {8 - render._TIMER_JUDGED_CAP} more"


def test_the_timer_notification_escapes_and_clamps_what_rides_the_wire() -> None:  # 228 V03
    long_detail = "x" * 1000
    failure = timer_failure(judged=[("e-1", long_detail)])
    msg = render.timer_failure_notification(
        make_timer(title="<b>&"), failure, {"e-1": "<i>"}, retries_used_up=False
    )
    assert msg.text.startswith("⏭ Timer skipped: &lt;b&gt;&amp; · ")
    assert "• &lt;i&gt;: " in msg.text
    assert len(msg.text.splitlines()[1]) < 250  # the detail is clamped


def test_the_worst_case_timer_notification_fits_telegram() -> None:  # 228 V03
    # Every free string at its bound, each one escaping at the widest substitution: a 64-char title
    # and display names (the rename rule), a GitHub-maximal repo, capped judged lines whose details
    # overrun their budget, and the line that closes the one entering the error state.
    wide = "'" * 64
    judged = [(f"e-{i}", "'" * 1000) for i in range(10)]
    labels = {f"e-{i}": wide for i in range(10)}
    failure = timer_failure(TimerFailureReason.in_use, env_id="e-0", judged=judged)
    timer = make_timer(title=wide, repo=f"{'o' * 39}/{'n' * 100}")
    msg = render.timer_failure_notification(timer, failure, labels, retries_used_up=True)
    assert len(msg.text) < 4096


# --- 240: the forced-stop notification -----------------------------------------------------------


def test_the_forced_stop_notification_names_the_sessions_ended() -> None:  # 240 V07 / ruling D2
    msg = render.timer_forced_stop_notification(
        make_timer(), timer_forced_stop(["claude", "claude-2"]), _LABELS
    )
    assert msg.text == (
        "⏰ Nightly triage: stopped KubeCoder-1 after its run. It was started on an overflow slot,"
        " which is always freed when the run ends. Sessions ended: claude, claude-2."
    )
    assert msg.buttons == []


def test_the_forced_stop_notification_says_when_the_sessions_could_not_be_listed() -> None:
    # 240 V07 / ruling D2's variant; an environment the bot does not hold is named by its env id.
    msg = render.timer_forced_stop_notification(
        make_timer(), timer_forced_stop(None, env_id="e-9"), _LABELS
    )
    assert msg.text == (
        "⏰ Nightly triage: stopped e-9 after its run. It was started on an overflow slot, which is"
        " always freed when the run ends. Its sessions could not be listed; any you had open there"
        " have ended."
    )


def test_the_worst_case_forced_stop_notification_escapes_and_fits_telegram() -> None:  # 240 V07
    wide = "'" * 64
    stop = timer_forced_stop(["<s>" * 100 for _ in range(100)], env_id="e-1")
    msg = render.timer_forced_stop_notification(make_timer(title=wide), stop, {"e-1": wide})
    assert "&lt;s&gt;" in msg.text and "<s>" not in msg.text
    assert len(msg.text) < 4096


# --- 228: the Timers screens --------------------------------------------------------------------

# The fixture timer runs at 01:00 UTC on 19 Sep — 03:00 in Amsterdam, the zone its cron is read in.
# This "now" is 02:30 there on the same day.
_TIMER_NOW = datetime(2026, 9, 19, 0, 30, tzinfo=UTC)
_TIMER_LABELS = {"e-1": "KubeCoder-1", "e-2": "KubeCoder-2"}


def _row(timer, now: datetime = _TIMER_NOW) -> str:
    return _flat_text(render.timers_view([timer], token="ab12cd34", now=now))[0]


@pytest.mark.parametrize(
    ("now", "shown"),
    [
        (_TIMER_NOW, "03:00"),
        # 22:30 UTC on the 18th is already the 19th in Amsterdam: "today" is the timer's zone's
        (datetime(2026, 9, 18, 22, 30, tzinfo=UTC), "03:00"),
        (datetime(2026, 9, 18, 12, 0, tzinfo=UTC), "19 Sep 03:00"),
        (datetime(2025, 12, 31, 12, 0, tzinfo=UTC), "19 Sep 2026 03:00"),
    ],
)
def test_a_timer_time_reads_in_its_own_zone_unlabelled(now, shown) -> None:  # 228 V14
    # A `0 3 * * *` timer reads 03:00 — no zone named — with its date when it is not today there.
    assert _row(make_timer(), now) == f"🕒 Nightly triage · KubeCoderApp/KubeCoder · {shown}"


def test_a_timer_with_no_next_run_says_so() -> None:  # 228 V08
    assert _row(make_timer(next_run_at=None)).endswith(" · no next run")


_EARLIER = datetime(2026, 9, 18, 1, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("timer", "icon"),
    [
        (make_timer(), "🕒"),
        (make_timer(last_success=timer_success()), "🕒"),
        (make_timer(last_failure=timer_failure()), "⏭"),
        (make_timer(last_failure=timer_failure(TimerFailureReason.timeout, env_id="e-1")), "❌"),
        # the more recent record decides, by when each run started
        (
            make_timer(
                last_success=timer_success(),
                last_failure=timer_failure().model_copy(update={"started_at": _EARLIER}),
            ),
            "🕒",
        ),
        (
            make_timer(
                last_success=timer_success().model_copy(update={"started_at": _EARLIER}),
                last_failure=timer_failure(TimerFailureReason.turn_error),
            ),
            "❌",
        ),
        (make_timer(running=timer_running(), last_failure=timer_failure()), "⏳"),
    ],
)
def test_a_timer_row_icon_follows_its_latest_run(timer, icon) -> None:  # 228 V06 / V08
    assert _row(timer).startswith(f"{icon} Nightly triage · ")


# --- 255: a one-off's retries and error state on the Timers screens -----------------------------

# 07:00 UTC on the fixture's day: 09:00 in Amsterdam.
_RETRY_AT = datetime(2026, 9, 19, 7, 0, tzinfo=UTC)


def test_a_pending_retry_reads_its_number_and_when_it_is_due() -> None:  # 255 V09
    # The row keeps the icon of the failure the retry follows; the retry's time is the next run.
    retry = make_one_off(failed_runs=2, retry_at=_RETRY_AT, last_failure=timer_failure())
    assert _row(retry) == "⏭ Nightly triage · KubeCoderApp/KubeCoder · retry 2 at 09:00"
    lines = _detail(retry).text.splitlines()
    assert lines[1:4] == [
        "Schedule: at 03:00",
        "Next run: retry 2 at 09:00",
        "Last success: never",
    ]


def test_a_retry_due_on_another_day_reads_its_date() -> None:  # 255 V09
    retry = make_one_off(failed_runs=1, retry_at=_RETRY_AT, last_failure=timer_failure())
    yesterday = datetime(2026, 9, 18, 12, 0, tzinfo=UTC)
    assert _row(retry, yesterday).endswith(" · retry 1 at 19 Sep 09:00")


def test_a_retry_in_flight_is_no_next_run() -> None:  # 255 V09 / the attachment's assertion 4
    # The retry was consumed as its run started: the count stays, nothing reads as a pending retry.
    in_flight = make_one_off(failed_runs=2, running=timer_running(), last_failure=timer_failure())
    assert _row(in_flight) == "⏳ Nightly triage · KubeCoderApp/KubeCoder · no next run"
    assert "Next run: no next run" in _detail(in_flight).text.splitlines()
    assert "retry" not in _detail(in_flight).text


def test_the_error_state_reads_apart_from_an_ordinary_failure() -> None:  # 255 V09
    failure = timer_failure(TimerFailureReason.timeout, env_id="e-1")
    errored = make_one_off(failed_runs=4, last_failure=failure)
    assert _row(errored) == "⛔ Nightly triage · KubeCoderApp/KubeCoder · in error"
    msg = _detail(errored)
    assert msg.text.splitlines()[2:5] == [
        "Next run: no next run",
        "⛔ In error. Its retries are used up: it runs again only on Run now.",
        "Last success: never",
    ]
    # Run now and Delete stay where they are
    assert [[b.text for b in row] for row in msg.buttons] == [["Run now", "Delete"], ["« Back"]]
    # a one-off whose last run failed outside its retries reads as any failed timer
    plain = make_one_off(last_failure=failure)
    assert _row(plain) == "❌ Nightly triage · KubeCoderApp/KubeCoder · no next run"
    assert "In error" not in _detail(plain).text


def test_a_run_now_in_flight_in_the_error_state_reads_both() -> None:  # 255 V09
    running = make_one_off(
        failed_runs=4, running=timer_running("e-1"), last_failure=timer_failure()
    )
    assert _row(running) == "⏳ Nightly triage · KubeCoderApp/KubeCoder · in error"
    assert _detail(running).text.splitlines()[3:5] == [
        "⛔ In error. Its retries are used up: it runs again only on Run now.",
        "⏳ Running since 03:00 in KubeCoder-1",
    ]


def test_a_cron_timer_never_reads_a_retry_or_the_error_state() -> None:  # 255 V03
    failed = make_timer(last_failure=timer_failure(TimerFailureReason.timeout, env_id="e-1"))
    assert _row(failed) == "❌ Nightly triage · KubeCoderApp/KubeCoder · 03:00"
    text = _detail(failed).text
    assert "Next run: 03:00" in text.splitlines()
    assert "retry" not in text and "In error" not in text


def test_the_timers_list_addresses_each_row_by_index_under_its_generation() -> None:  # 228 V06
    # D146 form 3, the clients screen's shape: the row carries the render's generation token and its
    # index, never the timer id; the list backs out to Home and carries no Refresh — the stream
    # re-renders it.
    timers = [make_timer("a1"), make_timer("b2", title="Weekly", repo="pvginkel/Other")]
    msg = render.timers_view(timers, token="ab12cd34", now=_TIMER_NOW)
    assert msg.text == "<b>Timers</b> (2)"
    assert _flat_data(msg) == [
        cb2(render.CB_TIMER, "ab12cd34", "0"),
        cb2(render.CB_TIMER, "ab12cd34", "1"),
        cb(render.CB_MENU, "home"),
    ]
    assert _flat_text(msg)[1] == "🕒 Weekly · pvginkel/Other · 03:00"
    assert "Refresh" not in _flat_text(msg)


def test_an_empty_timers_list_says_so_and_backs_out() -> None:  # 228 V06
    msg = render.timers_view([], token="ab12cd34", now=_TIMER_NOW)
    assert msg.text == "<b>No timers</b>\nNo project has a timer."
    assert _flat_data(msg) == [cb(render.CB_MENU, "home")]


def _detail(timer, labels=_TIMER_LABELS) -> render.RenderedMessage:
    return render.timer_detail(timer, token="ab12cd34", index="1", labels=labels, now=_TIMER_NOW)


def test_the_timer_detail_splits_the_last_success_from_the_last_failure() -> None:  # 228 V06/V08
    # "The last-run record is split over successful and failed/skipped, like Jenkins does": each
    # record says when it started, where, and what the turn answered; the failure also says how it
    # ended and why, in the alert's words, judged environments and all.
    success = timer_success("e-1").model_copy(update={"started_at": _EARLIER})
    failure = timer_failure(
        judged=[("e-1", "session claude-2 is working"), ("e-2", "its setup is still running")]
    )
    msg = _detail(make_timer(last_success=success, last_failure=failure))
    assert msg.text == (
        "<b>Nightly triage</b> · KubeCoderApp/KubeCoder\n"
        "Schedule: cron <code>0 3 * * *</code>\n"
        "Next run: 03:00\n"
        "Last success: 18 Sep 03:00 in KubeCoder-1\n"
        "Result: Triaged four issues.\n"
        "Last failure: 03:00 — skipped: every environment was in use:\n"
        "• KubeCoder-1: session claude-2 is working\n"
        "• KubeCoder-2: its setup is still running\n"
        "Prompt:\n"
        "<blockquote>Triage the open issues.</blockquote>"
    )
    assert [[b.text for b in row] for row in msg.buttons] == [["Run now", "Delete"], ["« Back"]]
    assert _flat_data(msg) == [
        cb2(render.CB_TIMER_RUN, "ab12cd34", "1"),
        cb2(render.CB_TIMER_DELETE, "ab12cd34", "1"),
        cb(render.CB_MENU, "tmr"),
    ]


def test_a_timer_never_run_and_one_running_read_as_such() -> None:  # 228 V08
    msg = _detail(make_timer(running=timer_running("e-2")))
    lines = msg.text.splitlines()
    assert lines[3:6] == [
        "⏳ Running since 03:00 in KubeCoder-2",
        "Last success: never",
        "Last failure: never",
    ]
    # a run that has not picked its environment yet names none
    assert "⏳ Running since 03:00\n" in _detail(make_timer(running=timer_running())).text


def test_a_run_waiting_for_a_slot_reads_queued_until_in_the_timers_zone() -> None:  # 240 V14
    run = timer_running()
    waiting = run.model_copy(update={"queued_until": run.started_at + timedelta(minutes=30)})
    lines = _detail(make_timer(running=waiting)).text.splitlines()
    assert lines[3] == "⏳ Queued until 03:30 — waiting for an environment slot"


def test_a_failed_run_names_where_it_failed_and_what_it_answered() -> None:  # 228 V12
    failure = timer_failure(TimerFailureReason.turn_error, env_id="e-1").model_copy(
        update={"result": "Tool\n  call   failed."}
    )
    lines = _detail(make_timer(last_failure=failure)).text.splitlines()
    assert lines[4:6] == [
        "Last failure: 03:00 — failed: the turn ended in an error in KubeCoder-1",
        "Result: Tool call failed.",
    ]


@pytest.mark.parametrize("reason", list(TimerFailureReason))
def test_the_detail_words_every_reason_as_the_broadcast_does(reason) -> None:  # 228 V12
    failure = timer_failure(reason, env_id="e-1")
    words = render.timer_reason(failure, _TIMER_LABELS)
    head = f"Last failure: 03:00 — {failure.outcome.value}: {words}"
    assert head in _detail(make_timer(last_failure=failure)).text.splitlines()


def test_a_one_off_reads_its_instant() -> None:  # 228 V02
    at = datetime(2026, 9, 20, 7, 0, tzinfo=UTC)
    timer = make_timer(next_run_at=at).model_copy(update={"cron": None, "at": at})
    lines = _detail(timer).text.splitlines()
    assert lines[1:3] == ["Schedule: at 20 Sep 09:00", "Next run: 20 Sep 09:00"]


def test_the_timer_detail_escapes_and_clamps_what_rides_the_wire() -> None:  # 228 V06
    timer = make_timer(title="<b>&", repo="a/<i>").model_copy(update={"prompt": "<" * 5000})
    msg = _detail(timer, labels={})
    assert msg.text.startswith("<b>&lt;b&gt;&amp;</b> · a/&lt;i&gt;\n")
    prompt = msg.text.split("<blockquote>", 1)[1].removesuffix("</blockquote>")
    assert prompt.endswith("…")
    assert len(prompt) <= render._TIMER_PROMPT_BUDGET


def test_an_environment_name_is_fitted_in_the_detail() -> None:  # 228 V06
    name = "&" * 64
    msg = _detail(make_timer(last_success=timer_success("e-1")), labels={"e-1": name})
    line = msg.text.splitlines()[3]
    shown = line.removeprefix("Last success: 03:00 in ")
    assert shown.endswith("…")
    assert len(shown) <= render._TIMER_LABEL_BUDGET


def test_the_worst_case_timer_detail_fits_telegram() -> None:  # 228 V06
    # Every free string at its bound at once, escaping at the widest substitution: a 64-char title
    # and display names (the rename rule), a GitHub-maximal repo, a run in flight, both records
    # with overlong results, a failure that names its environment AND carries a full judged list,
    # an overlong cron and the controller's maximal prompt.
    wide = "'" * 64
    labels = {f"e-{i}": wide for i in range(10)}
    judged = [(f"e-{i}", "'" * 1000) for i in range(10)]
    long = "'" * 5000
    failure = timer_failure(
        TimerFailureReason.controller_error, env_id="e-0", judged=judged
    ).model_copy(update={"started_at": datetime(2025, 9, 18, 1, 0, tzinfo=UTC), "result": long})
    success = timer_success("e-1").model_copy(
        update={"started_at": datetime(2025, 9, 17, 1, 0, tzinfo=UTC), "result": long}
    )
    timer = make_timer(
        title=wide,
        repo=f"{'o' * 39}/{'n' * 100}",
        next_run_at=datetime(2027, 9, 19, 1, 0, tzinfo=UTC),
        running=timer_running("e-2"),
        last_success=success,
        last_failure=failure,
    ).model_copy(update={"cron": "'" * 400, "prompt": "'" * 65_536})
    assert len(_detail(timer, labels=labels).text) < 4096
    # 255: a one-off in the error state adds its line, and one with a retry pending its number
    one_off = {"cron": None, "at": timer.next_run_at}
    errored = timer.model_copy(update={**one_off, "failed_runs": 4, "in_error": True})
    assert len(_detail(errored, labels=labels).text) < 4096
    retrying = timer.model_copy(
        update={**one_off, "failed_runs": 3, "retry_at": timer.next_run_at, "running": None}
    )
    assert len(_detail(retrying, labels=labels).text) < 4096


def test_the_timer_delete_confirm_names_the_timer_and_returns_to_its_detail() -> None:  # V06
    msg = render.timer_delete_confirm(make_timer(), token="ab12cd34", index="1")
    assert msg.text == (
        "Delete timer <b>Nightly triage</b> · KubeCoderApp/KubeCoder?\n"
        "It runs no more, and it can't be restored."
    )
    assert [b.text for b in msg.buttons[0]] == ["Yes, delete", "« Back"]
    assert _flat_data(msg) == [
        cb2(render.CB_TIMER_DELETE_OK, "ab12cd34", "1"),
        cb2(render.CB_TIMER, "ab12cd34", "1"),
    ]
