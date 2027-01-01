"""Timer MCP tools (R5, D153's second exception class), driven through the real MCP protocol.

Each test drives a tool with a recording ``httpx.MockTransport`` behind the real controller client
and asserts the ① ``/timers`` route it hit, the body or query it built, the operator bearer, the
D265 reply, and that a problem+json refusal surfaces as an MCP tool error (``isError``)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from .conftest import call_tool, list_tool_names, make_context, mcp_session, tool_error_text

EXPECTED_TIMER_TOOLS = sorted(
    [
        "list_timers",
        "get_timer",
        "get_timer_log",
        "create_timer",
        "delete_timer",
        "run_timer",
        "run_prompt",
    ]
)


def timer_json(timer_id: str = "t-1", **extra: Any) -> dict[str, Any]:
    """A minimal valid cron ``Timer`` wire body (camelCase) that has never run."""
    return {
        "timerId": timer_id,
        "repo": "KubeCoderApp/KubeCoder",
        "title": "Nightly triage",
        "prompt": "Triage the open issues.",
        "cron": "0 3 * * *",
        "timezone": "Europe/Amsterdam",
        "createdAt": "2026-09-18T10:00:00+02:00",
        "nextRunAt": "2026-09-19T03:00:00+02:00",
        "lastForcedStop": None,
        "failedRuns": None,
        "retryAt": None,
        "inError": False,
        **extra,
    }


def success_json(started_at: str) -> dict[str, Any]:
    return {
        "scheduledFor": started_at,
        "startedAt": started_at,
        "endedAt": started_at,
        "envId": "e-1",
        "sessionName": "claude-2",
        "result": "Done.",
    }


def failure_json(started_at: str, outcome: str, reason: str) -> dict[str, Any]:
    return {
        "scheduledFor": started_at,
        "startedAt": started_at,
        "endedAt": started_at,
        "outcome": outcome,
        "reason": reason,
        "judged": [{"envId": "e-1", "detail": "session claude-2 is working"}],
    }


def _recorder(response: httpx.Response, seen: list[httpx.Request]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return response

    return handler


def _problem(status: int, type_: str, title: str, detail: str | None = None) -> httpx.Response:
    body: dict[str, Any] = {"type": type_, "title": title, "status": status}
    if detail is not None:
        body["detail"] = detail
    return httpx.Response(status, json=body, headers={"content-type": "application/problem+json"})


def _tools(context: Any) -> dict[str, Any]:
    async def _run() -> dict[str, Any]:
        async with mcp_session(context) as session:
            return {t.name: t for t in (await session.list_tools()).tools}

    return asyncio.run(_run())


def test_registers_the_timer_tools() -> None:
    context = make_context(lambda request: httpx.Response(200, json={"items": []}))
    assert set(EXPECTED_TIMER_TOOLS).issubset(set(list_tool_names(context)))


def test_no_timer_tool_takes_an_env() -> None:  # D153: the family names a repo, not an env
    tools = _tools(make_context(lambda request: httpx.Response(200, json={"items": []})))

    for name in EXPECTED_TIMER_TOOLS:
        assert "env" not in tools[name].inputSchema["properties"], name
    assert set(tools["list_timers"].inputSchema["properties"]) == {"repo"}
    assert tools["create_timer"].inputSchema["required"] == ["repo", "title", "prompt"]
    for name in ("get_timer", "delete_timer", "run_timer"):
        assert set(tools[name].inputSchema["properties"]) == {"timer_id"}, name
    assert set(tools["get_timer_log"].inputSchema["properties"]) == {"timer_id", "record"}
    assert tools["get_timer_log"].inputSchema["required"] == ["timer_id"]
    assert set(tools["run_prompt"].inputSchema["properties"]) == {
        "repo",
        "prompt",
        "model",
        "reasoning_effort",
        "webhook_url",
    }
    assert tools["run_prompt"].inputSchema["required"] == ["repo", "prompt"]


# --- list_timers -------------------------------------------------------------------------


def test_list_timers_gets_every_project_with_the_bearer() -> None:
    seen: list[httpx.Request] = []
    body = {"items": [timer_json("t-1"), timer_json("t-2", repo="pvginkel/HelmCharts")]}
    context = make_context(_recorder(httpx.Response(200, json=body), seen))

    result = call_tool(context, "list_timers", {})

    assert result.isError is False
    [request] = seen
    assert request.method == "GET"
    assert request.url.path == "/timers"
    assert dict(request.url.params) == {}
    assert request.headers["authorization"] == "Bearer api-token"
    assert [row["timer_id"] for row in result.structuredContent["result"]] == ["t-1", "t-2"]


def test_list_timers_passes_the_repo_filter() -> None:
    seen: list[httpx.Request] = []
    context = make_context(_recorder(httpx.Response(200, json={"items": []}), seen))

    result = call_tool(context, "list_timers", {"repo": "KubeCoderApp/KubeCoder"})

    assert result.isError is False
    assert dict(seen[0].url.params) == {"repo": "KubeCoderApp/KubeCoder"}
    assert result.structuredContent["result"] == []


def test_list_timers_rows_are_headlines() -> None:
    body = {"items": [timer_json(lastSuccess=success_json("2026-09-18T03:00:00+02:00"))]}
    context = make_context(lambda request: httpx.Response(200, json=body))

    [row] = call_tool(context, "list_timers", {}).structuredContent["result"]

    # Headlines only (D265): the prompt, the zone and the records' detail are get_timer's.
    assert row == {
        "timer_id": "t-1",
        "title": "Nightly triage",
        "repo": "KubeCoderApp/KubeCoder",
        "schedule": "cron 0 3 * * *",
        "next_run_at": "2026-09-19T03:00:00+02:00",
        "last_run_at": "2026-09-18T03:00:00+02:00",
        "last_outcome": "succeeded",
        "failed_runs": None,
        "retry_at": None,
        "in_error": False,
    }


def test_a_consumed_one_off_lists_its_time_and_no_next_run() -> None:
    body = {
        "items": [
            timer_json(
                cron=None,
                at="2026-09-18T09:00:00+02:00",
                nextRunAt=None,
                lastFailure=failure_json("2026-09-18T09:00:00+02:00", "skipped", "in-use"),
            )
        ]
    }
    context = make_context(lambda request: httpx.Response(200, json=body))

    [row] = call_tool(context, "list_timers", {}).structuredContent["result"]

    assert row["schedule"] == "at 2026-09-18T09:00:00+02:00"
    assert row["next_run_at"] is None
    assert (row["last_run_at"], row["last_outcome"]) == ("2026-09-18T09:00:00+02:00", "skipped")


def _one_off_row(**retries: Any) -> dict[str, Any]:
    """The ``list_timers`` row of a one-off whose ``at`` run was skipped, with ``retries`` on it."""
    timer = timer_json(
        cron=None,
        at="2026-09-18T09:00:00+02:00",
        lastFailure=failure_json("2026-09-18T09:00:00+02:00", "skipped", "in-use"),
        **retries,
    )
    context = make_context(lambda request: httpx.Response(200, json={"items": [timer]}))
    [row] = call_tool(context, "list_timers", {}).structuredContent["result"]
    return row


def test_a_one_off_with_a_retry_pending_lists_which_retry_and_when() -> None:  # 255 V09
    row = _one_off_row(
        nextRunAt="2026-09-18T12:10:00+02:00",
        failedRuns=2,
        retryAt="2026-09-18T12:10:00+02:00",
    )

    assert (row["failed_runs"], row["retry_at"], row["in_error"]) == (
        2,
        "2026-09-18T12:10:00+02:00",
        False,
    )
    assert row["next_run_at"] == row["retry_at"]


def test_a_one_off_in_the_error_state_lists_as_such() -> None:  # 255 V09
    row = _one_off_row(nextRunAt=None, failedRuns=4, inError=True)

    assert (row["failed_runs"], row["retry_at"], row["in_error"]) == (4, None, True)
    assert row["next_run_at"] is None


@pytest.mark.parametrize(
    ("success_at", "failure", "expected"),
    [
        (None, None, (None, None)),
        ("2026-09-18T03:00:00+02:00", None, ("2026-09-18T03:00:00+02:00", "succeeded")),
        (
            None,
            ("2026-09-18T03:00:00+02:00", "failed", "timeout"),
            ("2026-09-18T03:00:00+02:00", "failed"),
        ),
        (
            "2026-09-18T03:00:00+02:00",
            ("2026-09-17T03:00:00+02:00", "failed", "turn-error"),
            ("2026-09-18T03:00:00+02:00", "succeeded"),
        ),
        (
            "2026-09-16T03:00:00+02:00",
            ("2026-09-17T03:00:00+02:00", "skipped", "no-capacity"),
            ("2026-09-17T03:00:00+02:00", "skipped"),
        ),
        # Offsets differ: the later instant wins, not the later wall-clock reading.
        (
            "2026-09-18T04:00:00+02:00",
            ("2026-09-18T03:30:00+00:00", "failed", "controller-error"),
            ("2026-09-18T03:30:00Z", "failed"),
        ),
    ],
)
def test_the_last_run_is_the_more_recent_of_success_and_failure(
    success_at: str | None, failure: tuple[str, str, str] | None, expected: tuple[Any, Any]
) -> None:
    extra: dict[str, Any] = {}
    if success_at is not None:
        extra["lastSuccess"] = success_json(success_at)
    if failure is not None:
        extra["lastFailure"] = failure_json(*failure)
    context = make_context(
        lambda request: httpx.Response(200, json={"items": [timer_json(**extra)]})
    )

    [row] = call_tool(context, "list_timers", {}).structuredContent["result"]

    assert (row["last_run_at"], row["last_outcome"]) == expected


# --- get_timer ---------------------------------------------------------------------------


def test_get_timer_answers_the_whole_timer() -> None:
    seen: list[httpx.Request] = []
    body = timer_json(
        model="opus",
        reasoningEffort="high",
        lastSuccess=success_json("2026-09-17T03:00:00+02:00"),
        lastFailure=failure_json("2026-09-18T03:00:00+02:00", "skipped", "in-use"),
    )
    context = make_context(_recorder(httpx.Response(200, json=body), seen))

    result = call_tool(context, "get_timer", {"timer_id": "t-1"})

    assert result.isError is False
    assert (seen[0].method, seen[0].url.path) == ("GET", "/timers/t-1")
    content = result.structuredContent
    assert content["prompt"] == "Triage the open issues."
    assert content["timezone"] == "Europe/Amsterdam"
    assert content["reasoningEffort"] == "high"
    assert content["lastSuccess"]["result"] == "Done."
    assert content["lastFailure"]["reason"] == "in-use"
    assert content["lastFailure"]["judged"] == [
        {"envId": "e-1", "detail": "session claude-2 is working"}
    ]
    assert (content["failedRuns"], content["retryAt"], content["inError"]) == (None, None, False)


def test_get_timer_unknown_id_is_a_tool_error() -> None:
    context = make_context(lambda request: _problem(404, "not-found", "Timer not found"))

    result = call_tool(context, "get_timer", {"timer_id": "t-9"})

    assert "not-found" in tool_error_text(result)


# --- create_timer ------------------------------------------------------------------------


def test_create_timer_posts_the_camelcase_body_and_reports_id_and_next_run() -> None:
    seen: list[httpx.Request] = []
    context = make_context(_recorder(httpx.Response(200, json=timer_json("t-7")), seen))

    result = call_tool(
        context,
        "create_timer",
        {
            "repo": "KubeCoderApp/KubeCoder",
            "title": "Nightly triage",
            "prompt": "Triage the open issues.",
            "cron": "0 3 * * *",
            "model": "opus",
            "reasoning_effort": "high",
        },
    )

    assert result.isError is False
    [request] = seen
    assert (request.method, request.url.path) == ("POST", "/timers")
    assert request.headers["authorization"] == "Bearer api-token"
    assert json.loads(request.content) == {
        "repo": "KubeCoderApp/KubeCoder",
        "title": "Nightly triage",
        "prompt": "Triage the open issues.",
        "cron": "0 3 * * *",
        "model": "opus",
        "reasoningEffort": "high",
    }
    # The operation's own result, never the Timer (D265).
    assert result.structuredContent == {
        "timer_id": "t-7",
        "next_run_at": "2026-09-19T03:00:00+02:00",
    }


def test_create_timer_one_off_keeps_its_offset_and_omits_what_was_not_given() -> None:
    seen: list[httpx.Request] = []
    body = timer_json(
        cron=None, at="2026-09-20T09:00:00+02:00", nextRunAt="2026-09-20T09:00:00+02:00"
    )
    context = make_context(_recorder(httpx.Response(200, json=body), seen))

    result = call_tool(
        context,
        "create_timer",
        {
            "repo": "KubeCoderApp/KubeCoder",
            "title": "Once",
            "prompt": "p",
            "at": "2026-09-20T09:00:00+02:00",
        },
    )

    assert result.isError is False
    assert json.loads(seen[0].content) == {
        "repo": "KubeCoderApp/KubeCoder",
        "title": "Once",
        "prompt": "p",
        "at": "2026-09-20T09:00:00+02:00",
    }


def test_create_timer_refusal_is_a_tool_error_with_its_detail() -> None:
    context = make_context(
        lambda request: _problem(
            422, "validation-error", "Validation failed", "cron: not a five-field expression"
        )
    )

    result = call_tool(
        context,
        "create_timer",
        {"repo": "KubeCoderApp/KubeCoder", "title": "t", "prompt": "p", "cron": "* * *"},
    )

    text = tool_error_text(result)
    assert "validation-error" in text
    assert "cron: not a five-field expression" in text


def test_create_timer_at_without_an_offset_is_refused_before_the_controller() -> None:
    # The body is the contracts request model, so ①'s own rule for `at` refuses it here.
    seen: list[httpx.Request] = []
    context = make_context(_recorder(httpx.Response(200, json=timer_json()), seen))

    result = call_tool(
        context,
        "create_timer",
        {
            "repo": "KubeCoderApp/KubeCoder",
            "title": "t",
            "prompt": "p",
            "at": "2026-09-20T09:00:00",
        },
    )

    assert "\nat\n  Input should have timezone info" in tool_error_text(result)
    assert seen == []


# --- get_timer_log ---------------------------------------------------------------------


def _log_json(record: str, lines: list[str] | None) -> dict[str, Any]:
    return {
        "record": record,
        "startedAt": "2026-09-18T03:00:00+02:00",
        "endedAt": "2026-09-18T03:10:00+02:00",
        "lines": lines,
    }


def test_get_timer_log_reads_the_latest_run_and_joins_its_lines() -> None:
    seen: list[httpx.Request] = []
    body = _log_json("success", ["● Read file", "  └ 12 lines", ""])
    context = make_context(_recorder(httpx.Response(200, json=body), seen))

    result = call_tool(context, "get_timer_log", {"timer_id": "t-1"})

    assert result.isError is False
    [request] = seen
    assert (request.method, request.url.path) == ("GET", "/timers/t-1/log")
    assert dict(request.url.params) == {}
    assert request.headers["authorization"] == "Bearer api-token"
    assert result.structuredContent == {
        "record": "success",
        "started_at": "2026-09-18T03:00:00+02:00",
        "ended_at": "2026-09-18T03:10:00+02:00",
        "text": "● Read file\n  └ 12 lines\n",
    }


def test_get_timer_log_names_the_record_and_a_run_with_no_log_reads_null() -> None:
    seen: list[httpx.Request] = []
    context = make_context(_recorder(httpx.Response(200, json=_log_json("failure", None)), seen))

    result = call_tool(context, "get_timer_log", {"timer_id": "t-1", "record": "failure"})

    assert result.isError is False
    assert dict(seen[0].url.params) == {"record": "failure"}
    assert (result.structuredContent["record"], result.structuredContent["text"]) == (
        "failure",
        None,
    )


def test_get_timer_log_with_no_such_run_is_a_tool_error() -> None:
    context = make_context(
        lambda request: _problem(404, "not-found", "timer 't-1' has no last success")
    )

    result = call_tool(context, "get_timer_log", {"timer_id": "t-1", "record": "success"})

    text = tool_error_text(result)
    assert "not-found" in text
    assert "has no last success" in text


# --- delete_timer / run_timer ------------------------------------------------------------


def test_delete_timer_deletes_and_replies_with_a_plain_ok() -> None:
    seen: list[httpx.Request] = []
    context = make_context(_recorder(httpx.Response(204), seen))

    result = call_tool(context, "delete_timer", {"timer_id": "t-1"})

    assert result.isError is False
    assert (seen[0].method, seen[0].url.path) == ("DELETE", "/timers/t-1")
    assert seen[0].headers["authorization"] == "Bearer api-token"
    assert result.structuredContent == {}


def test_delete_timer_unknown_id_is_a_tool_error_not_a_success() -> None:
    # Unlike an env's delete, a missing timer is not swallowed: a mistyped id must not read as done.
    context = make_context(lambda request: _problem(404, "not-found", "Timer not found"))

    result = call_tool(context, "delete_timer", {"timer_id": "t-9"})

    assert "not-found" in tool_error_text(result)


def test_run_timer_posts_the_run_and_replies_with_a_plain_ok() -> None:
    seen: list[httpx.Request] = []
    running = {
        "scheduledFor": "2026-09-18T12:00:00+02:00",
        "startedAt": "2026-09-18T12:00:00+02:00",
        "startedEnvironment": False,
    }
    context = make_context(_recorder(httpx.Response(202, json=timer_json(running=running)), seen))

    result = call_tool(context, "run_timer", {"timer_id": "t-1"})

    assert result.isError is False
    assert (seen[0].method, seen[0].url.path) == ("POST", "/timers/t-1/run")
    assert seen[0].content == b""
    assert result.structuredContent == {}


def test_run_timer_while_running_is_a_conflict_tool_error() -> None:
    context = make_context(
        lambda request: _problem(409, "conflict", "Conflict", "the timer's run is in flight")
    )

    result = call_tool(context, "run_timer", {"timer_id": "t-1"})

    text = tool_error_text(result)
    assert "conflict" in text
    assert "the timer's run is in flight" in text


# --- run_prompt ----------------------------------------------------------------------------


def test_run_prompt_posts_the_camelcase_body_and_replies_with_the_run_id() -> None:
    seen: list[httpx.Request] = []
    context = make_context(_recorder(httpx.Response(202, json={"runId": "8c1f4e2a9b7d3c60"}), seen))

    result = call_tool(
        context,
        "run_prompt",
        {
            "repo": "KubeCoderApp/KubeCoder",
            "prompt": "Triage the open issues.",
            "model": "opus",
            "reasoning_effort": "high",
            "webhook_url": "https://hooks.example/prompt-runs",
        },
    )

    assert result.isError is False
    [request] = seen
    assert (request.method, request.url.path) == ("POST", "/prompt-runs")
    assert request.headers["authorization"] == "Bearer api-token"
    assert json.loads(request.content) == {
        "repo": "KubeCoderApp/KubeCoder",
        "prompt": "Triage the open issues.",
        "model": "opus",
        "reasoningEffort": "high",
        "webhookUrl": "https://hooks.example/prompt-runs",
    }
    # The operation's own result: the run id alone (D265).
    assert result.structuredContent == {"run_id": "8c1f4e2a9b7d3c60"}


def test_run_prompt_omits_what_was_not_given() -> None:
    seen: list[httpx.Request] = []
    context = make_context(_recorder(httpx.Response(202, json={"runId": "8c1f4e2a9b7d3c60"}), seen))

    result = call_tool(context, "run_prompt", {"repo": "KubeCoderApp/KubeCoder", "prompt": "p"})

    assert result.isError is False
    assert json.loads(seen[0].content) == {"repo": "KubeCoderApp/KubeCoder", "prompt": "p"}


def test_run_prompt_refusal_is_a_tool_error_with_its_detail() -> None:
    context = make_context(
        lambda request: _problem(
            422, "validation-error", "Validation failed", "webhookUrl: not an absolute http(s) URL"
        )
    )

    result = call_tool(
        context,
        "run_prompt",
        {"repo": "KubeCoderApp/KubeCoder", "prompt": "p", "webhook_url": "/relative"},
    )

    text = tool_error_text(result)
    assert "validation-error" in text
    assert "webhookUrl: not an absolute http(s) URL" in text


def test_transport_failure_is_a_tool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    result = call_tool(make_context(handler), "list_timers", {})

    assert "controller-unreachable" in tool_error_text(result)


# --- descriptions (D265) -----------------------------------------------------------------

REPLY_SHAPES = {
    "list_timers": [
        "timer_id",
        "schedule",
        "next_run_at",
        "last_run_at",
        "last_outcome",
        "failed_runs",
        "retry_at",
        "in_error",
    ],
    "get_timer": ["lastSuccess", "lastFailure", "failedRuns", "retryAt", "inError"],
    "get_timer_log": ["`{record, started_at, ended_at, text}`", "null", "not-found"],
    "create_timer": ["`{timer_id, next_run_at}`"],
    "delete_timer": ["`{}`"],
    "run_timer": ["`{}`", "get_timer"],
    "run_prompt": ["`{run_id}`", "only by webhook", "best effort", "reports to nobody"],
}


def test_every_timer_description_states_its_reply_shape() -> None:
    tools = _tools(make_context(lambda request: httpx.Response(200, json={"items": []})))

    for name, phrases in REPLY_SHAPES.items():
        for phrase in phrases:
            assert phrase in tools[name].description, (name, phrase)
