#!/usr/bin/env python3
"""Dead-link gate for the design docs: every relative `.md` link in a Markdown file outside
`manual/` must name a file that exists, and its `#anchor` a heading or an `<a id>` / `<a name>` in
that file, and no relative link, whatever it names, may leave the repository. The manual has its
own gate, `mkdocs build --strict`.

Anchors are GitHub's heading slugs, so a link that resolves here resolves on GitHub too. Code is not
prose: fenced and indented code blocks and inline code spans are skipped, both for the links they
would carry and for the headings they would declare. A link that leaves the repository is dead even
where its target lies in a checkout beside this one: a reader who has this repository alone can't
open it. Such a page names the other repository's file in code marks instead.

The files are git's: tracked plus untracked-but-not-ignored, so a doc written and not yet staged is
checked too.

Usage:
    uv run --no-sync python -m tools.doc_links          # exit 1 on a dead link
"""

from __future__ import annotations

import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

REPO_ROOT = Path(__file__).resolve().parents[2]

FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
LIST_ITEM = re.compile(r"^(\s*)([-*+]|\d{1,9}[.)])([ \t]+|$)")
HEADING = re.compile(r"^ {0,3}#{1,6}(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*$")
HTML_ANCHOR = re.compile(r"""<a\s[^>]*?\b(?:id|name)\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
# A backtick run closed by a run of the same length, within one paragraph.
CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)((?:[^\n]|\n(?![ \t]*\n))+?)(?<!`)\1(?!`)")
LINK_DESTINATION = re.compile(r"\]\(\s*(<[^>\n]*>|[^\s)]+)")
RENDERED_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
SCHEME = re.compile(r"^(?:[A-Za-z][A-Za-z0-9+.-]*:|//)")


@dataclass(frozen=True)
class DeadLink:
    source: str
    line: int
    destination: str
    reason: str

    def __str__(self) -> str:
        return f"{self.source}:{self.line}: {self.destination} — {self.reason}"


def _indent(line: str) -> int:
    expanded = line.expandtabs(4)
    return len(expanded) - len(expanded.lstrip(" "))


def prose_lines(text: str) -> list[str]:
    """The text's lines with every fenced and indented code block blanked, so line numbers survive.

    Indented code is CommonMark's: indented four columns past the enclosing list item's content (or
    the margin), and never continuing a paragraph — so a list item's indented paragraph stays prose.
    """
    out: list[str] = []
    fence = ""
    items: list[int] = []  # content columns of the open list items, innermost last
    code_base: int | None = None
    paragraph_open = False
    for line in text.splitlines():
        if fence:
            out.append("")
            body = line.strip()
            if body and set(body) == {fence[0]} and len(body) >= len(fence):
                fence = ""
            continue
        blank = not line.strip()
        indent = _indent(line)
        if code_base is not None and (blank or indent >= code_base):
            out.append("")
            continue
        code_base = None
        if not blank and not paragraph_open:
            while items and indent < items[-1]:
                items.pop()
            base = (items[-1] if items else 0) + 4
            if indent >= base:
                code_base = base
                out.append("")
                continue
        if opening := FENCE.match(line):
            fence = opening.group(1)
            paragraph_open = False
            out.append("")
            continue
        if item := LIST_ITEM.match(line):
            column = _indent(item.group(1))
            while items and column < items[-1]:
                items.pop()
            gap = len(item.group(3).expandtabs(4))
            items.append(column + len(item.group(2)) + (gap if 1 <= gap <= 4 else 1))
        paragraph_open = not blank and not HEADING.match(line)
        out.append(line)
    return out


def prose(text: str) -> str:
    """The text with code blocks and code spans blanked, offsets and line numbers intact."""
    return CODE_SPAN.sub(
        lambda span: re.sub(r"[^\n]", " ", span.group(0)), "\n".join(prose_lines(text))
    )


def slug(heading: str) -> str:
    """GitHub's slug of a heading: its rendered text lowercased, punctuation dropped, each space a
    hyphen."""
    text = re.sub(r"<[^>]+>", "", RENDERED_LINK.sub(r"\1", heading))
    return re.sub(r"[^\w\- ]", "", text.lower()).replace(" ", "-")


def anchors(text: str) -> set[str]:
    """Every anchor a link may name in the text: its heading slugs, numbered on repeats as GitHub
    numbers them, and its `<a id>` / `<a name>` values."""
    occurrences: dict[str, int] = {}
    for line in prose_lines(text):
        if not (heading := HEADING.match(line)):
            continue
        base = result = slug(heading.group(1) or "")
        while result in occurrences:
            occurrences[base] += 1
            result = f"{base}-{occurrences[base]}"
        occurrences[result] = 0
    return set(occurrences) | set(HTML_ANCHOR.findall(prose(text)))


def check(root: Path, files: list[str]) -> tuple[int, list[DeadLink]]:
    """Check every relative link in `files` (paths relative to `root`) that names a `.md` file or
    leaves `root`: the number of links checked, and the dead ones."""
    root = root.resolve()
    targets: dict[Path, set[str]] = {}
    checked = 0
    dead: list[DeadLink] = []
    for name in files:
        source = root / name
        text = prose(source.read_text(encoding="utf-8"))
        for link in LINK_DESTINATION.finditer(text):
            destination = link.group(1).removeprefix("<").removesuffix(">")
            if SCHEME.match(destination):
                continue
            path, _, fragment = destination.partition("#")
            path = unquote(path.split("?", 1)[0])
            target = (source.parent / path).resolve() if path else source
            leaves = not target.is_relative_to(root)
            if path and not path.endswith(".md") and not leaves:
                continue
            checked += 1
            line = text.count("\n", 0, link.start()) + 1
            if leaves:
                dead.append(DeadLink(name, line, destination, "leaves the repository"))
                continue
            if not target.is_file():
                dead.append(DeadLink(name, line, destination, "no such file"))
                continue
            if not fragment:
                continue
            if target not in targets:
                targets[target] = anchors(target.read_text(encoding="utf-8"))
            if unquote(fragment) not in targets[target]:
                where = target.relative_to(root).as_posix()
                dead.append(DeadLink(name, line, destination, f"no such anchor in {where}"))
    return checked, dead


def markdown_files(root: Path) -> list[str]:
    """The Markdown files git knows outside `manual/`: tracked and present, or untracked and not
    ignored."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "*.md"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return sorted(
        {
            name
            for name in listed.split("\0")
            if name and not name.startswith("manual/") and (root / name).is_file()
        }
    )


def main() -> int:
    files = markdown_files(REPO_ROOT)
    checked, dead = check(REPO_ROOT, files)
    for link in dead:
        print(link)
    if dead:
        print(f"{len(dead)} dead of {checked} relative links checked in {len(files)} files")
        return 1
    print(f"All {checked} relative links checked in {len(files)} files resolve")
    return 0


if __name__ == "__main__":
    sys.exit(main())
