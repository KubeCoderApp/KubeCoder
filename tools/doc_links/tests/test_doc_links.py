"""The design-doc dead-link gate (`python -m tools.doc_links`): which links it checks, how it
resolves anchors, and which Markdown files it reads."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from tools.doc_links.__main__ import check, markdown_files, slug


def write(root: Path, files: dict[str, str]) -> list[str]:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return list(files)


def dead(root: Path, files: dict[str, str]) -> list[tuple[str, int, str]]:
    _, found = check(root, write(root, files))
    return [(link.source, link.line, link.destination) for link in found]


def test_links_to_existing_files_and_anchors_pass(tmp_path: Path) -> None:
    checked, found = check(
        tmp_path,
        write(
            tmp_path,
            {
                "docs/a.md": (
                    "# A\n\n## The routes\n\nSee [b](sub/b.md#the-rules) and [here](#the-routes).\n"
                ),
                "docs/sub/b.md": "# B\n\n## The rules\n\nBack to [a](../a.md).\n",
            },
        ),
    )
    assert (checked, found) == (3, [])


def test_a_missing_file_or_anchor_is_dead(tmp_path: Path) -> None:
    assert dead(
        tmp_path,
        {
            "a.md": "# A\n\n[gone](gone.md)\n[stale](b.md#renamed)\n[self](#nowhere)\n",
            "b.md": "# B\n",
        },
    ) == [("a.md", 3, "gone.md"), ("a.md", 4, "b.md#renamed"), ("a.md", 5, "#nowhere")]


def test_the_report_names_the_source_line_and_the_reason(tmp_path: Path) -> None:
    _, found = check(tmp_path, write(tmp_path, {"a.md": "x\n[b](b.md#x)\n", "b.md": "# B\n"}))
    assert [str(link) for link in found] == ["a.md:2: b.md#x — no such anchor in b.md"]


@pytest.mark.parametrize(
    ("heading", "expected"),
    [
        ("The write-scope hook", "the-write-scope-hook"),
        (
            "Viewer-presence claim channel ([D202](../decisions.md#d202))",
            "viewer-presence-claim-channel-d202",
        ),
        (
            "`POST /environments/{envId}/rename` — set or clear the display name",
            "post-environmentsenvidrename--set-or-clear-the-display-name",
        ),
        ("**Bold** <code>tag</code> and snake_case", "bold-tag-and-snake_case"),
    ],
)
def test_slug_is_githubs(heading: str, expected: str) -> None:
    assert slug(heading) == expected


def test_repeated_headings_are_numbered_as_github_numbers_them(tmp_path: Path) -> None:
    assert dead(
        tmp_path,
        {
            "a.md": "[1](b.md#notes) [2](b.md#notes-1) [3](b.md#notes-2) [4](b.md#notes-3)\n",
            "b.md": "## Notes\n\n## Notes\n\n## Notes\n",
        },
    ) == [("a.md", 1, "b.md#notes-3")]


def test_html_anchors_count(tmp_path: Path) -> None:
    assert (
        dead(
            tmp_path,
            {
                "a.md": "[1](b.md#turn-boundary-poke) [2](b.md#legacy)\n",
                "b.md": 'Text <a id="turn-boundary-poke"></a> and <a name="legacy"></a>.\n',
            },
        )
        == []
    )


def test_code_is_not_prose(tmp_path: Path) -> None:
    assert dead(
        tmp_path,
        {
            "a.md": (
                "# A\n\n"
                "```markdown\n[fenced](gone.md)\n```\n\n"
                "~~~~\n[tilde](gone.md)\n```\n~~~~\n\n"
                "Paragraph.\n\n"
                "    [indented](gone.md)\n\n"
                "Inline `[span](gone.md)` and ``[double ` span](gone.md)``.\n"
                "[headings in code declare nothing](b.md#hidden)\n"
            ),
            "b.md": "```\n## Hidden\n```\n",
        },
    ) == [("a.md", 17, "b.md#hidden")]


def test_a_list_items_indented_paragraph_is_prose(tmp_path: Path) -> None:
    assert dead(
        tmp_path,
        {
            "a.md": (
                "- Item.\n\n"
                "    [continued](gone.md)\n"
                "\n"
                "Paragraph.\n"
                "    [lazy continuation](gone.md)\n"
            ),
        },
    ) == [("a.md", 3, "gone.md"), ("a.md", 6, "gone.md")]


def test_links_outside_the_check_are_skipped(tmp_path: Path) -> None:
    assert (
        dead(
            tmp_path,
            {
                "docs/a.md": (
                    "[web](https://example.com/x.md#y) [mail](mailto:a@b.c) "
                    "[code](../src/missing.py) [image](missing.png) ![img](missing.png)\n"
                ),
            },
        )
        == []
    )


def test_a_link_that_leaves_the_repository_is_refused(tmp_path: Path) -> None:
    # Every target exists beside the repository, as a sibling checkout does.
    write(tmp_path, {"Specs/decisions.md": "## D001\n", "Specs/run.sh": ""})
    root = tmp_path / "repo"
    write(
        root,
        {
            "README.md": "[sibling](../Specs)\n",
            "docs/a.md": (
                "[page](../../Specs/decisions.md#d001)\n"
                "[folder](../../Specs/) [file](../../Specs/run.sh)\n"
                "[inside](../docs/a.md) [root](..) `[code](../../Specs/decisions.md)`\n"
            ),
        },
    )
    checked, links = check(root, ["README.md", "docs/a.md"])
    assert checked == 5
    assert [(link.source, link.line, link.destination, link.reason) for link in links] == [
        ("README.md", 1, "../Specs", "leaves the repository"),
        ("docs/a.md", 1, "../../Specs/decisions.md#d001", "leaves the repository"),
        ("docs/a.md", 2, "../../Specs/", "leaves the repository"),
        ("docs/a.md", 2, "../../Specs/run.sh", "leaves the repository"),
    ]


def test_encoded_and_angle_bracketed_destinations_resolve(tmp_path: Path) -> None:
    assert (
        dead(
            tmp_path,
            {
                "a.md": "[1](<my doc.md#a-b>) [2](my%20doc.md#a-b)\n",
                "my doc.md": "## A b\n",
            },
        )
        == []
    )


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_markdown_files_are_gits_outside_the_manual(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            ".gitignore": "ignored.md\n",
            "tracked.md": "",
            "untracked.md": "",
            "ignored.md": "",
            "deleted.md": "",
            "manual/docs/page.md": "",
            "notes.txt": "",
        },
    )
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "tracked.md", "deleted.md", "manual"], cwd=tmp_path, check=True)
    (tmp_path / "deleted.md").unlink()
    assert markdown_files(tmp_path) == ["tracked.md", "untracked.md"]
