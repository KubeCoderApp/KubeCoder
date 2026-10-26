"""File MCP tools (slice 245), driven through the real MCP protocol.

Each test drives a tool with a recording ``httpx.MockTransport`` behind the real controller client
and asserts the ① file route it hit, the query and body it built, the operator bearer, the D265
reply, and that a problem+json refusal — or the adapter's own text-only refusal — surfaces as an MCP
tool error (``isError``)."""

from __future__ import annotations

import asyncio
import hashlib
from typing import Any

import httpx
import pytest

from kubecoder_contracts import CONTENT_SHA256_HEADER

from .conftest import call_tool, list_tool_names, make_context, mcp_session, tool_error_text

EXPECTED_FILE_TOOLS = sorted(["list_files", "read_file", "find_files", "write_file", "delete_file"])
CAP = 128 * 1024

ENV = "e-1"
FILE_PATH = f"/environments/{ENV}/file"
LISTING = {
    "files": [
        {"path": "/work/KubeCoder/", "isDirectory": True},
        {"path": "/work/notes.md", "isDirectory": False},
    ],
    "totalCount": 2,
    "limitHit": False,
}
FOUND = {
    "pattern": "**/README.md",
    "files": ["/work/KubeCoder/README.md"],
    "totalCount": 1,
    "limitHit": False,
    "skipped": 0,
    "truncated": False,
}


def _recorder(response: httpx.Response, seen: list[httpx.Request]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return response

    return handler


def _file(content: bytes) -> httpx.Response:
    return httpx.Response(
        200,
        content=content,
        headers={
            "content-type": "application/octet-stream",
            CONTENT_SHA256_HEADER: hashlib.sha256(content).hexdigest(),
        },
    )


def _written(sha256: str) -> httpx.Response:
    return httpx.Response(204, headers={CONTENT_SHA256_HEADER: sha256})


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


def _read(content: bytes, **arguments: Any) -> Any:
    context = make_context(lambda request: _file(content))
    return call_tool(context, "read_file", {"env": ENV, "path": "/work/a.txt", **arguments})


# --- the family ---------------------------------------------------------------------------


def test_registers_the_file_tools() -> None:
    context = make_context(lambda request: httpx.Response(200, json=LISTING))
    assert set(EXPECTED_FILE_TOOLS).issubset(set(list_tool_names(context)))


def test_every_file_tool_names_its_env_and_none_takes_a_revision() -> None:  # D153, R3
    tools = _tools(make_context(lambda request: httpx.Response(200, json=LISTING)))

    schemas = {name: tools[name].inputSchema for name in EXPECTED_FILE_TOOLS}
    assert {name: set(schema["properties"]) for name, schema in schemas.items()} == {
        "list_files": {"env", "path", "offset", "limit"},
        "read_file": {"env", "path", "start_line", "end_line", "tail_lines"},
        "find_files": {"env", "path_pattern", "offset", "limit"},
        "write_file": {"env", "path", "content", "expected_sha256"},
        "delete_file": {"env", "path"},
    }
    assert {name: schema["required"] for name, schema in schemas.items()} == {
        "list_files": ["env"],
        "read_file": ["env", "path"],
        "find_files": ["env", "path_pattern"],
        "write_file": ["env", "path", "content"],
        "delete_file": ["env", "path"],
    }
    # gitblit's defaults and limits, stated where the caller reads them.
    assert schemas["list_files"]["properties"]["path"]["default"] == "/work"
    assert schemas["list_files"]["properties"]["limit"]["default"] == 100
    assert "max: 1000" in schemas["list_files"]["properties"]["limit"]["description"]
    assert schemas["find_files"]["properties"]["limit"]["default"] == 50
    assert "max: 200" in schemas["find_files"]["properties"]["limit"]["description"]
    # Both kinds of read, their limits and the tail, stated where the caller reads them.
    for limit in ("128 KB", "2,000 lines", "16 MiB", "`tail_lines`", "`limitHit`", "`lineCut`"):
        assert limit in tools["read_file"].description, limit


def test_every_file_tool_rides_the_default_client() -> None:
    default_seen: list[httpx.Request] = []
    other_seen: list[httpx.Request] = []

    def default(request: httpx.Request) -> httpx.Response:
        default_seen.append(request)
        if request.url.path.endswith("/files/find"):
            return httpx.Response(200, json=FOUND)
        if request.url.path.endswith("/files"):
            return httpx.Response(200, json=LISTING)
        if request.method == "GET":
            return _file(b"x\n")
        return _written("0" * 64)

    other = _recorder(httpx.Response(500), other_seen)
    context = make_context(
        default, project_handler=other, stream_handler=other, env_wait_handler=other
    )
    calls = {
        "list_files": {"env": ENV},
        "read_file": {"env": ENV, "path": "/work/a"},
        "find_files": {"env": ENV, "path_pattern": "**/a"},
        "write_file": {"env": ENV, "path": "/work/a", "content": "x"},
        "delete_file": {"env": ENV, "path": "/work/a"},
    }
    for name, arguments in calls.items():
        assert call_tool(context, name, arguments).isError is False, name

    assert len(default_seen) == len(calls)
    assert other_seen == []


@pytest.mark.parametrize(
    ("name", "arguments", "slug", "status"),
    [
        (name, arguments, slug, status)
        for name, arguments in [
            ("list_files", {"env": ENV, "path": "/work/x"}),
            ("read_file", {"env": ENV, "path": "/work/x"}),
            ("read_file", {"env": ENV, "path": "/work/x", "tail_lines": 5}),
            ("find_files", {"env": ENV, "path_pattern": "/work/**/x"}),
            ("write_file", {"env": ENV, "path": "/work/x", "content": "x"}),
            ("delete_file", {"env": ENV, "path": "/work/x"}),
        ]
        for slug, status in [
            ("not-found", 404),
            ("path-outside-work", 403),
            ("not-a-file", 409),
            ("not-a-directory", 409),
            ("conflict", 409),
            ("file-too-large", 413),
            ("validation-error", 422),
            ("environment-unreadable", 503),
        ]
    ],
)
def test_a_refusal_is_a_tool_error_with_its_slug_and_detail(
    name: str, arguments: dict[str, Any], slug: str, status: int
) -> None:
    context = make_context(lambda request: _problem(status, slug, "Refused", f"why: {slug}"))

    text = tool_error_text(call_tool(context, name, arguments))

    assert f"[{slug}, status {status}]" in text
    assert f"why: {slug}" in text


# --- list_files ---------------------------------------------------------------------------


def test_list_files_gets_work_by_default_with_the_bearer() -> None:
    seen: list[httpx.Request] = []
    context = make_context(_recorder(httpx.Response(200, json=LISTING), seen))

    result = call_tool(context, "list_files", {"env": ENV})

    assert result.isError is False
    [request] = seen
    assert request.method == "GET"
    assert request.url.path == f"/environments/{ENV}/files"
    assert dict(request.url.params) == {"path": "/work", "offset": "0", "limit": "100"}
    assert request.headers["authorization"] == "Bearer api-token"
    assert result.structuredContent == LISTING


def test_list_files_passes_its_page_and_clamps_the_limit() -> None:
    seen: list[httpx.Request] = []
    context = make_context(_recorder(httpx.Response(200, json=LISTING), seen))

    call_tool(context, "list_files", {"env": ENV, "path": "/work/a/", "offset": 7, "limit": 20})
    call_tool(context, "list_files", {"env": ENV, "limit": 5000})

    assert dict(seen[0].url.params) == {"path": "/work/a/", "offset": "7", "limit": "20"}
    assert seen[1].url.params["limit"] == "1000"


def test_list_files_refuses_a_limit_under_one_before_the_controller() -> None:
    seen: list[httpx.Request] = []
    context = make_context(_recorder(httpx.Response(200, json=LISTING), seen))

    assert call_tool(context, "list_files", {"env": ENV, "limit": 0}).isError is True
    assert call_tool(context, "list_files", {"env": ENV, "offset": -1}).isError is True
    assert seen == []


# --- read_file ----------------------------------------------------------------------------


def test_read_file_numbers_the_lines_and_carries_the_hash() -> None:
    seen: list[httpx.Request] = []
    content = b"first\nsecond\n"
    context = make_context(_recorder(_file(content), seen))

    result = call_tool(context, "read_file", {"env": ENV, "path": "/work/KubeCoder/a.md"})

    assert result.isError is False
    [request] = seen
    assert request.method == "GET"
    assert request.url.path == FILE_PATH
    assert dict(request.url.params) == {"path": "/work/KubeCoder/a.md"}
    assert request.headers["authorization"] == "Bearer api-token"
    assert result.structuredContent == {
        "content": "1: first\n2: second\n",
        "sha256": hashlib.sha256(content).hexdigest(),
        "totalCount": 2,
        "limitHit": False,
        "lineCut": False,
    }


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (b"", ""),
        (b"one", "1: one\n"),
        (b"one\n", "1: one\n"),
        (b"one\n\n", "1: one\n2: \n"),
        (b"one\r\ntwo\r\n", "1: one\r\n2: two\r\n"),
    ],
)
def test_read_file_splits_lines_on_newline(content: bytes, expected: str) -> None:
    reply = _read(content).structuredContent
    assert reply["content"] == expected
    assert reply["totalCount"] == expected.count("\n")


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"start_line": 2, "end_line": 3}, "2: b\n3: c\n"),
        ({"start_line": 3}, "3: c\n4: d\n"),
        ({"end_line": 1}, "1: a\n"),
        ({"start_line": 4, "end_line": 99}, "4: d\n"),
        ({"start_line": 5}, ""),
        ({"start_line": 3, "end_line": 2}, ""),
    ],
)
def test_read_file_range_is_one_based_and_inclusive(
    arguments: dict[str, int], expected: str
) -> None:
    content = b"a\nb\nc\nd\n"
    reply = _read(content, **arguments).structuredContent

    assert reply["content"] == expected
    # The hash is the whole file's, whatever range was asked — it guards a write of the file.
    assert reply["sha256"] == hashlib.sha256(content).hexdigest()
    assert (reply["totalCount"], reply["limitHit"], reply["lineCut"]) == (4, False, False)


def test_read_file_refuses_a_line_number_under_one_before_the_controller() -> None:
    seen: list[httpx.Request] = []
    context = make_context(_recorder(_file(b"a\n"), seen))

    for argument in ("start_line", "end_line", "tail_lines"):
        arguments = {"env": ENV, "path": "/work/a", argument: 0}
        assert call_tool(context, "read_file", arguments).isError is True, argument
    assert seen == []


@pytest.mark.parametrize(
    "arguments", [{"start_line": 1}, {"end_line": 9}, {"start_line": 2, "end_line": 3}]
)
def test_read_file_refuses_a_tail_with_a_range_before_the_controller(
    arguments: dict[str, int],
) -> None:
    seen: list[httpx.Request] = []
    context = make_context(_recorder(_file(b"a\n"), seen))

    result = call_tool(
        context, "read_file", {"env": ENV, "path": "/work/a", "tail_lines": 1, **arguments}
    )

    assert "pass either `tail_lines` or `start_line`/`end_line`" in tool_error_text(result)
    assert seen == []


# A successor of the pinned 128 KB refusal, for the read that names no range: it stays
# all-or-nothing, so a write of what it returned never drops the file's tail.
def test_read_file_refuses_a_whole_read_over_128_kb_with_its_line_count() -> None:
    at_cap = b"x\n" * (CAP // 2)
    whole = _read(at_cap).structuredContent
    assert whole["content"].count("\n") == whole["totalCount"] == CAP // 2
    assert (whole["limitHit"], whole["lineCut"]) == (False, False)

    over = at_cap + b"y"
    text = tool_error_text(_read(over))
    assert "adapter refused the request [file-too-large]: " in text
    assert f"{len(over)} bytes and {CAP // 2 + 1} lines" in text
    assert "`start_line`/`end_line`" in text
    assert "`tail_lines`" in text


def test_read_file_whole_read_is_not_cut_at_2000_lines() -> None:
    content = b"".join(f"line {n}\n".encode() for n in range(1, 3001))

    reply = _read(content).structuredContent

    assert reply["content"].endswith("3000: line 3000\n")
    assert reply["content"].count("\n") == reply["totalCount"] == 3000
    assert reply["limitHit"] is False


def _large(lines: int = 3000, width: int = 100) -> bytes:
    """A text file over 128 KB: ``lines`` lines of ``width`` bytes, each naming its number."""
    content = b"".join(f"{n:>{width - 1}}\n".encode() for n in range(1, lines + 1))
    assert len(content) > CAP
    return content


def _row(number: int, width: int = 100) -> str:
    return f"{number}: {number:>{width - 1}}\n"


# The other successor of the pinned 128 KB refusal: a range of a file over the cap now reads.
def test_read_file_reads_a_range_of_a_file_over_128_kb() -> None:
    content = _large()

    reply = _read(content, start_line=1500, end_line=1502).structuredContent

    assert reply == {
        "content": _row(1500) + _row(1501) + _row(1502),
        "sha256": hashlib.sha256(content).hexdigest(),
        "totalCount": 3000,
        "limitHit": False,
        "lineCut": False,
    }


def test_read_file_reads_a_tail_of_a_file_over_128_kb_in_one_call() -> None:
    content = _large()

    reply = _read(content, tail_lines=2).structuredContent

    assert reply["content"] == _row(2999) + _row(3000)
    assert reply["sha256"] == hashlib.sha256(content).hexdigest()
    assert (reply["totalCount"], reply["limitHit"], reply["lineCut"]) == (3000, False, False)


@pytest.mark.parametrize(
    ("arguments", "first", "last"),
    [
        ({"start_line": 1}, 1, 2000),
        ({"start_line": 101, "end_line": 2600}, 101, 2100),
        ({"end_line": 2500}, 1, 2000),
        ({"tail_lines": 2500}, 501, 2500),
    ],
)
def test_read_file_cuts_a_range_or_a_tail_at_2000_lines(
    arguments: dict[str, int], first: int, last: int
) -> None:
    content = b"".join(f"{n}\n".encode() for n in range(1, 2501))  # under 128 KB

    reply = _read(content, **arguments).structuredContent

    assert reply["content"] == "".join(f"{n}: {n}\n" for n in range(first, last + 1))
    assert (reply["totalCount"], reply["limitHit"], reply["lineCut"]) == (2500, True, False)


@pytest.mark.parametrize(
    "arguments", [{"start_line": 1, "end_line": 2000}, {"start_line": 501}, {"tail_lines": 2000}]
)
def test_read_file_answers_2000_lines_uncut(arguments: dict[str, int]) -> None:
    content = b"".join(f"{n}\n".encode() for n in range(1, 2501))

    reply = _read(content, **arguments).structuredContent

    assert reply["content"].count("\n") == 2000
    assert reply["limitHit"] is False


def test_read_file_cuts_a_range_at_128_kb_on_a_line_boundary() -> None:
    content = _large(lines=3000, width=1000)

    reply = _read(content, start_line=11, end_line=500).structuredContent

    held = reply["content"]
    kept = held.count("\n")
    assert held == "".join(_row(n, 1000) for n in range(11, 11 + kept))
    assert len(held.encode()) <= CAP < len(held.encode()) + len(_row(11 + kept, 1000).encode())
    assert (reply["totalCount"], reply["limitHit"], reply["lineCut"]) == (3000, True, False)


def test_read_file_tail_past_128_kb_keeps_the_files_end() -> None:
    content = _large(lines=3000, width=1000)

    reply = _read(content, tail_lines=500).structuredContent

    held = reply["content"]
    first = 3001 - held.count("\n")
    assert held == "".join(_row(n, 1000) for n in range(first, 3001))
    assert len(held.encode()) <= CAP < len(held.encode()) + len(_row(first - 1, 1000).encode())
    assert (reply["limitHit"], reply["lineCut"]) == (True, False)


@pytest.mark.parametrize(
    ("arguments", "number", "kept_end"),
    [({"start_line": 2, "end_line": 3}, 2, False), ({"tail_lines": 1}, 3, True)],
)
def test_read_file_cuts_a_line_over_128_kb_on_its_own_rather_than_answer_nothing(
    arguments: dict[str, int], number: int, kept_end: bool
) -> None:
    # A two-byte character throughout, so a cut on a byte count lands inside one.
    huge = "<" + "é" * CAP + ">"
    content = f"a\n{huge}\n{huge}".encode()

    reply = _read(content, **arguments).structuredContent

    held = reply["content"]
    prefix = f"{number}: "
    assert held.startswith(prefix) and held.endswith("\n")
    cut = held[len(prefix) : -1]
    assert len(held.encode()) in (CAP - 1, CAP)  # all the cap allows but half a character
    assert cut == (huge[-len(cut) :] if kept_end else huge[: len(cut)])
    assert (reply["totalCount"], reply["limitHit"], reply["lineCut"]) == (3, True, True)


def test_read_file_range_stops_before_a_line_that_does_not_fit_and_pages_on_to_it() -> None:
    content = b"short\n" + b"x" * CAP + b"\nafter\n"

    first = _read(content, start_line=1).structuredContent
    assert first["content"] == "1: short\n"
    assert (first["limitHit"], first["lineCut"]) == (True, False)

    second = _read(content, start_line=2).structuredContent
    assert second["content"].startswith("2: xxx")
    assert (second["limitHit"], second["lineCut"]) == (True, True)


@pytest.mark.parametrize(("content", "expected"), [(b"", ""), (b"a\nb", "1: a\n2: b\n")])
def test_read_file_tail_longer_than_the_file_is_the_whole_file(
    content: bytes, expected: str
) -> None:
    reply = _read(content, tail_lines=10).structuredContent

    assert reply["content"] == expected
    assert reply["limitHit"] is False


@pytest.mark.parametrize("arguments", [{}, {"start_line": 1}, {"tail_lines": 1}])
def test_read_file_refuses_a_large_file_that_is_not_text_as_not_text(
    arguments: dict[str, int],
) -> None:
    text = tool_error_text(_read(b"\x00" * (CAP + 1), **arguments))

    assert "adapter refused the request [not-text]: " in text


@pytest.mark.parametrize("content", [b"\xff\xfe\x00b", b"caf\xe9\n", b"text\x00more\n"])
def test_read_file_refuses_what_is_not_text_and_points_at_the_rest_read(content: bytes) -> None:
    text = tool_error_text(_read(content))

    assert "adapter refused the request [not-text]: " in text
    assert "`/work/a.txt`" in text
    assert f"GET /environments/{ENV}/file?path=" in text


def test_read_file_reads_utf8_text_beyond_ascii() -> None:
    assert _read("café ✓\n".encode()).structuredContent["content"] == "1: café ✓\n"


# --- find_files ---------------------------------------------------------------------------


def test_find_files_gets_the_glob_with_its_defaults() -> None:
    seen: list[httpx.Request] = []
    context = make_context(_recorder(httpx.Response(200, json=FOUND), seen))

    result = call_tool(context, "find_files", {"env": ENV, "path_pattern": "**/README.md"})

    assert result.isError is False
    [request] = seen
    assert request.method == "GET"
    assert request.url.path == f"/environments/{ENV}/files/find"
    assert dict(request.url.params) == {"pattern": "**/README.md", "offset": "0", "limit": "50"}
    assert request.headers["authorization"] == "Bearer api-token"
    assert result.structuredContent == FOUND


def test_find_files_passes_its_page_and_clamps_the_limit() -> None:
    seen: list[httpx.Request] = []
    context = make_context(_recorder(httpx.Response(200, json=FOUND), seen))

    arguments = {"env": ENV, "path_pattern": "/work/**/{a,b}.py", "offset": 50, "limit": 10}
    call_tool(context, "find_files", arguments)
    call_tool(context, "find_files", {"env": ENV, "path_pattern": "**/x", "limit": 1000})

    assert dict(seen[0].url.params) == {
        "pattern": "/work/**/{a,b}.py",
        "offset": "50",
        "limit": "10",
    }
    assert seen[1].url.params["limit"] == "200"


# --- write_file ---------------------------------------------------------------------------


def test_write_file_puts_the_utf8_text_and_reports_the_new_hash() -> None:
    seen: list[httpx.Request] = []
    context = make_context(_recorder(_written("ab" * 32), seen))

    result = call_tool(
        context, "write_file", {"env": ENV, "path": "/work/new/doc.md", "content": "café\n"}
    )

    assert result.isError is False
    [request] = seen
    assert request.method == "PUT"
    assert request.url.path == FILE_PATH
    assert dict(request.url.params) == {"path": "/work/new/doc.md"}
    assert request.headers["authorization"] == "Bearer api-token"
    assert request.content == "café\n".encode()
    assert result.structuredContent == {"sha256": "ab" * 32}


def test_write_file_passes_the_expected_hash() -> None:
    seen: list[httpx.Request] = []
    context = make_context(_recorder(_written("cd" * 32), seen))

    arguments = {"env": ENV, "path": "/work/a", "content": "", "expected_sha256": "ef" * 32}
    result = call_tool(context, "write_file", arguments)

    assert result.isError is False
    assert dict(seen[0].url.params) == {"path": "/work/a", "expectedSha256": "ef" * 32}
    assert seen[0].content == b""


def test_write_file_hash_mismatch_is_a_conflict_tool_error() -> None:
    context = make_context(
        lambda request: _problem(409, "conflict", "Conflict", "the file has changed")
    )

    arguments = {"env": ENV, "path": "/work/a", "content": "x", "expected_sha256": "00" * 32}
    text = tool_error_text(call_tool(context, "write_file", arguments))

    assert "[conflict, status 409]" in text
    assert "the file has changed" in text
    assert "resume=" not in text  # the session drive tools' `conflict` hint means nothing here


# --- delete_file --------------------------------------------------------------------------


def test_delete_file_deletes_the_path_and_returns_empty() -> None:
    seen: list[httpx.Request] = []
    context = make_context(_recorder(httpx.Response(204), seen))

    result = call_tool(context, "delete_file", {"env": ENV, "path": "/work/old.md"})

    assert result.isError is False
    [request] = seen
    assert request.method == "DELETE"
    assert request.url.path == FILE_PATH
    assert dict(request.url.params) == {"path": "/work/old.md"}
    assert request.headers["authorization"] == "Bearer api-token"
    assert result.structuredContent == {}


def test_delete_file_of_nothing_is_a_not_found_tool_error() -> None:
    # Unlike an environment's delete, a missing file never reads as done.
    context = make_context(lambda request: _problem(404, "not-found", "Not found"))

    text = tool_error_text(call_tool(context, "delete_file", {"env": ENV, "path": "/work/gone"}))

    assert "[not-found, status 404]" in text
