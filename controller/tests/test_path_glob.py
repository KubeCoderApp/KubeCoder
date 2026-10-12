"""The find's path glob (slice 245): gitblit ``find_files``' syntax, and the prefix test the walk
prunes on."""

from __future__ import annotations

import pytest

from kubecoder_controller.path_glob import GlobSyntaxError, PathGlob


def _matches(pattern: str, path: str) -> bool:
    glob = PathGlob(pattern)
    return glob.accepts(glob.advance(glob.start, path))


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        # `*` stays inside one segment.
        ("/work/*.md", "/work/README.md", True),
        ("/work/*.md", "/work/docs/README.md", False),
        # `**/` is any number of whole directories, none included.
        ("/work/**/plan.md", "/work/plan.md", True),
        ("/work/**/plan.md", "/work/a/b/c/plan.md", True),
        ("/work/**/plan.md", "/work/a/b/xplan.md", False),
        # A bare `**` crosses segments.
        ("/work/Repo/**", "/work/Repo/a/b.txt", True),
        ("/work/a**z", "/work/a/b/z", True),
        # A leading `**/` reaches the absolute path's own leading slash.
        ("**/*.md", "/work/a/b.md", True),
        # `?` is one character, never `/`.
        ("/work/?.md", "/work/a.md", True),
        ("/work/?.md", "/work/ab.md", False),
        ("/work/a?b", "/work/a/b", False),
        # `{a,b}`: alternatives, globs and `/` allowed inside, an empty one too.
        ("/work/{docs,src}/*.py", "/work/src/x.py", True),
        ("/work/{docs,src}/*.py", "/work/lib/x.py", False),
        ("/work/{a/b,c}/x", "/work/a/b/x", True),
        ("/work/{a/b,c}/x", "/work/a/x", False),
        ("/work/**/{CLAUDE.md,README.*}", "/work/r/README.rst", True),
        ("/work/x{,.bak}", "/work/x", True),
        ("/work/x{,.bak}", "/work/x.bak", True),
        # Anything else is a literal, a comma outside braces included.
        ("/work/a,b!(c)", "/work/a,b!(c)", True),
        # Exact text, and nothing past it.
        ("/work/Repo/x.md", "/work/Repo/x.md", True),
        ("/work/Repo/x.md", "/work/Repo/x.mdx", False),
    ],
)
def test_matching(pattern: str, path: str, expected: bool) -> None:
    assert _matches(pattern, path) is expected


def test_a_pathological_pattern_does_not_backtrack() -> None:
    # The automaton reads each character once per state set, so stacked stars cost nothing extra.
    assert _matches("/work/" + "*a" * 30 + "b", "/work/" + "a" * 200) is False


@pytest.mark.parametrize(
    ("pattern", "message"),
    [
        ("/work/[ab].md", "character class '[' at index 6"),
        ("/work/a].md", "character class ']' at index 7"),
        ("/work/a\\*.md", "backslash escape '\\' at index 7"),
        ("/work/{a,{b,c}}", "nested braces '{' at index 9"),
        ("/work/a}", "unbalanced '}' at index 7"),
        ("/work/{a,b", "unbalanced '{' at index 6"),
    ],
)
def test_unsupported_syntax_is_an_error_naming_it(pattern: str, message: str) -> None:
    with pytest.raises(GlobSyntaxError) as raised:
        PathGlob(pattern)
    assert message in str(raised.value)
    assert "supported: *, **, ?, {a,b}" in str(raised.value)


def test_a_state_set_after_a_directory_says_whether_a_match_can_lie_beneath() -> None:
    glob = PathGlob("/work/Repo/docs/*.md")
    work = glob.advance(glob.start, "/work/")
    assert glob.advance(work, "Repo/")
    assert not glob.advance(work, "Other/")
    # A directory that is itself a final segment's prefix, but no directory of the pattern.
    assert not glob.advance(glob.advance(work, "Repo/docs/a"), "/")
