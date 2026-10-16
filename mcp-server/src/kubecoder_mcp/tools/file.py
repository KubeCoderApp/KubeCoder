"""File MCP tools — an environment's ``/work``, read and written straight off the share.

``list_files`` / ``read_file`` / ``find_files`` / ``write_file`` / ``delete_file``: gitblit's names,
arguments, defaults and limits, the argument names snake_case like every fleet tool's, over the
surface-① file routes (``docs/api/controller-api.md`` § Files). Each names its ``env`` where
gitblit names a repo (D153), and none takes a ``revision``: the files are the env's working tree as
its dev container sees it, running or stopped. The tools are text: ``read_file`` refuses a file
over gitblit's 128 KB or one that is not UTF-8 text, both of which the raw-bytes REST read serves.
Replies follow D265: list, read and find return their data; write and delete are terse.
"""

from __future__ import annotations

from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field

from kubecoder_contracts import FileFindResult, FileListing

from ..context import AdapterContext
from .environment import Env
from .errors import call_controller

READ_FILE_MAX_BYTES = 128 * 1024
LIST_LIMIT_DEFAULT = 100
LIST_LIMIT_MAX = 1000
FIND_LIMIT_DEFAULT = 50
FIND_LIMIT_MAX = 200

FilePath = Annotated[
    str,
    Field(
        description="The file's absolute path as a process in the environment's dev container "
        "sees it, under `/work` (e.g. `/work/KubeCoder/README.md`). A path inside a shared repo's "
        "mount names the shared clone, as it does in the pod; a path that leaves `/work` is a "
        "`path-outside-work` error."
    ),
]
Offset = Annotated[int, Field(ge=0, description="Results to skip for pagination. Default: 0.")]


# --- reply shapes (D265) ------------------------------------------------------------------


class FileText(BaseModel):
    """The ``read_file`` read: the numbered lines asked for, and the whole file's hash."""

    content: str
    sha256: str


class WrittenFile(BaseModel):
    sha256: str


def _refused(slug: str, message: str) -> ToolError:
    return ToolError(f"adapter refused the request [{slug}]: {message}")


def _rest_read(env: str) -> str:
    return (
        f"read it as raw bytes through the controller's REST route "
        f"`GET /environments/{env}/file?path=<path>`, which serves up to 16 MiB"
    )


def _decode_text(raw: bytes) -> str | None:
    """The file's text, or ``None`` when it is not text: not UTF-8, or holding a NUL byte."""
    if b"\0" in raw:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _numbered(text: str, start: int | None, end: int | None) -> str:
    """Lines ``start``..``end`` (1-based, inclusive) of ``text``, each as ``N: line`` ending in a
    newline — gitblit's ``read_file`` content. A range past the last line is empty."""
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()  # a final newline ends the last line rather than opening another
    first = start or 1
    last = len(lines) if end is None else min(end, len(lines))
    return "".join(f"{number}: {lines[number - 1]}\n" for number in range(first, last + 1))


def register_file_tools(mcp: FastMCP, context: AdapterContext) -> None:
    """Register the file tool family onto ``mcp``, bound to ``context``'s default controller."""
    controller = context.controller

    @mcp.tool()
    async def list_files(
        env: Env,
        path: Annotated[
            str,
            Field(
                description="The directory's absolute path as the environment's dev container "
                "sees it, under `/work`. Default: `/work`."
            ),
        ] = "/work",
        offset: Offset = 0,
        limit: Annotated[
            int,
            Field(
                ge=1,
                description=f"Maximum entries to return. Default: {LIST_LIMIT_DEFAULT}, max: "
                f"{LIST_LIMIT_MAX} — a larger ask is clamped to the max.",
            ),
        ] = LIST_LIMIT_DEFAULT,
    ) -> FileListing:
        """List the files and directories in a directory of an environment's `/work`, as its dev
        container sees it, whether the environment is running or stopped. Directories come first,
        then files. Returns `{files: [{path, isDirectory}], totalCount, limitHit}`: every `path` is
        absolute, so it passes straight to the other file tools, and a directory's ends with `/`;
        `totalCount` counts every entry and `limitHit` says whether more remain past this page
        (page on with `offset`). A shared repo's mount point lists as a directory. A path that is
        not a directory is a `not-a-directory` error."""
        page = min(limit, LIST_LIMIT_MAX)
        return await call_controller(controller.list_files(env, path, offset, page))

    @mcp.tool()
    async def read_file(
        env: Env,
        path: FilePath,
        start_line: Annotated[
            int | None,
            Field(ge=1, description="1-based starting line. Omit to start from line 1."),
        ] = None,
        end_line: Annotated[
            int | None,
            Field(
                ge=1, description="1-based ending line (inclusive). Omit to read to end of file."
            ),
        ] = None,
    ) -> FileText:
        r"""Read a text file in an environment's `/work`, whether the environment is running or
        stopped. Returns `{content, sha256}`: `content` has line numbers prefixed (e.g.
        `"1: line\n2: line\n"`), 1-indexed, holding the lines `start_line`..`end_line` asked for or
        the whole file; `sha256` is the hash of the whole file's bytes — pass it as `write_file`'s
        `expected_sha256` to guard a later write. Maximum file size is 128 KB: a larger file is a
        `file-too-large` error even when a line range is asked for. A file that is not UTF-8 text
        is a `not-text` error. Either can be read as raw bytes through the controller's REST route
        `GET /environments/{env}/file?path=<path>`. A directory is a `not-a-file` error."""
        read = await call_controller(controller.read_file(env, path))
        if len(read.content) > READ_FILE_MAX_BYTES:
            raise _refused(
                "file-too-large",
                f"`{path}` in env '{env}' is {len(read.content)} bytes, over read_file's "
                f"{READ_FILE_MAX_BYTES}-byte (128 KB) cap, which a line range does not lift — "
                f"{_rest_read(env)}.",
            )
        text = _decode_text(read.content)
        if text is None:
            raise _refused(
                "not-text",
                f"`{path}` in env '{env}' is not UTF-8 text, and read_file returns text only — "
                f"{_rest_read(env)}.",
            )
        return FileText(content=_numbered(text, start_line, end_line), sha256=read.sha256)

    @mcp.tool()
    async def find_files(
        env: Env,
        path_pattern: Annotated[
            str,
            Field(
                description="Glob matched against the absolute paths of the files under `/work` "
                "(e.g. `**/README.md`, `/work/KubeCoder/**/*.py`, "
                "`/work/**/{CLAUDE.md,README.md}`). Supports *, **, ?, {a,b}. A pattern that can "
                "match no path under `/work` — a relative `*.md` included — is a "
                "`path-outside-work` error."
            ),
        ],
        offset: Offset = 0,
        limit: Annotated[
            int,
            Field(
                ge=1,
                description=f"Maximum files to return. Default: {FIND_LIMIT_DEFAULT}, max: "
                f"{FIND_LIMIT_MAX} — a larger ask is clamped to the max.",
            ),
        ] = FIND_LIMIT_DEFAULT,
    ) -> FileFindResult:
        """Find the files in an environment's `/work` whose path matches a glob, by walking the
        tree as its dev container sees it, whether the environment is running or stopped. Use it
        to discover files by path or name; it does not search file contents. `*` matches any
        characters except `/`, `**` any path segments, `?` a single character, `{a,b}` either
        alternative (`*`, `**`, `?` work inside; no nesting). Other glob syntax (`[...]` classes,
        `\\` escapes, nested or unbalanced braces) is a `validation-error` naming it, not zero
        results. Returns `{pattern, files, totalCount, limitHit, skipped, truncated}`: `files` are
        the matching absolute paths in path order, `totalCount` counts every match and `limitHit`
        says whether more remain past this page (page on with `offset`); `skipped` counts the
        directories the walk did not enter — it never follows a link to a directory — and
        `truncated` says the walk stopped at its bound, so `totalCount` counts only what it
        reached."""
        page = min(limit, FIND_LIMIT_MAX)
        return await call_controller(controller.find_files(env, path_pattern, offset, page))

    @mcp.tool()
    async def write_file(
        env: Env,
        path: FilePath,
        content: Annotated[
            str,
            Field(description="The file's whole new content, written as UTF-8 exactly as given."),
        ],
        expected_sha256: Annotated[
            str | None,
            Field(
                description="Guard the write with the `sha256` a `read_file` returned: the file "
                "must exist and still hold exactly the bytes that hash was taken of, else the call "
                "is a `conflict` error and nothing is written. Omit to write unconditionally."
            ),
        ] = None,
    ) -> WrittenFile:
        """Write a whole text file in an environment's `/work`, whether the environment is running
        or stopped: overwrite the file, or create it with any missing parent directories. Returns
        `{sha256}`, the hash of the bytes written. The replace is atomic — the environment sees
        the old content or the new, never a partial file — and a link is written through to its
        target. Content over 16 MiB once encoded is a `file-too-large` error, a directory at the
        path a `not-a-file` one. A `conflict` error also refuses a write while the environment is
        being brought up or deleted — retry once it has settled — and a write that would create
        the checkout folder of a repo the environment declares before that repo is cloned."""
        sha256 = await call_controller(
            controller.write_file(env, path, content.encode("utf-8"), expected_sha256)
        )
        return WrittenFile(sha256=sha256)

    @mcp.tool()
    async def delete_file(env: Env, path: FilePath) -> dict[str, str]:
        """Delete one file in an environment's `/work`, whether the environment is running or
        stopped. Returns `{}`. A link is removed itself, never its target. A directory is a
        `not-a-file` error — nothing is ever removed recursively — and nothing at the path a
        `not-found` one. A `conflict` error refuses a delete while the environment is being
        brought up or deleted; retry once it has settled."""
        await call_controller(controller.delete_file(env, path))
        return {}
