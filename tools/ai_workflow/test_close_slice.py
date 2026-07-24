"""Tests for close_slice — the mechanical /run-slice close-out step.

A throwaway specs repo is built per test (real `git init`, a README shaped like
the real one, a slice folder under `slices/`), so the README surgery and the
`git mv` are exercised against git itself. Every precondition test asserts the
tool changed NOTHING.

Run: `uv run pytest tools/ai_workflow/test_close_slice.py`.
"""

import importlib.util
import subprocess
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "close_slice", Path(__file__).resolve().parent / "close_slice.py"
)
close_slice = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(close_slice)
Precondition = close_slice.Precondition


README = """\
# KubeCoder — specs

Source of truth.

## Folder layout

Slices live under `slices/`.

## Pending

These live in `slices/backlog/` or, once planned, directly in `slices/`.

- **063** — Controller metadata hardening: per-env metadata RMW lock + unique tmp,
  store-projection fault isolation; controller only (R-006..R-010; D129).
- **116** — Toolchain home-overlay sweep: single-line entry (#251).
- **121** — `kc env describe`: instruction fields + ports/resource limits (#297).

## Deferred

- **env auto-recreate** (Trello #31) — arch-design chose controller-reconcile.

## Completed

- **001** — Worker contracts → Go codegen: drift-gated Go contracts (D067).
- **002** — Worker Go port: worker rewritten as a static Go binary (#28; D068).
"""


def make_specs(tmp_path, readme=README, slice_name="116_toolchain_sweep",
               location="slices"):
    specs = tmp_path / "KubeCoderSpecs"
    (specs / "slices" / "completed").mkdir(parents=True)
    (specs / "README.md").write_text(readme)
    slice_dir = specs / location / slice_name
    slice_dir.mkdir(parents=True, exist_ok=True)
    (slice_dir / "slice.md").write_text("# slice\n")
    (slice_dir / "state.json").write_text("{}\n")
    subprocess.run(["git", "init", "-q", "-b", "main", str(specs)], check=True)
    for key, value in (("user.email", "t@t"), ("user.name", "t")):
        subprocess.run(["git", "-C", str(specs), "config", key, value],
                       check=True)
    subprocess.run(["git", "-C", str(specs), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(specs), "commit", "-qm", "seed"],
                   check=True)
    return specs, slice_dir


def sections(text):
    """{heading: [lines]} for the README's two lifecycle sections."""
    out, current = {}, None
    for line in text.splitlines():
        if line.startswith("## "):
            current = line.strip()
            out[current] = []
        elif current:
            out[current].append(line)
    return out


def staged(specs):
    return subprocess.run(
        ["git", "-C", str(specs), "diff", "--cached", "--name-only"],
        capture_output=True, text=True, check=True).stdout.split()


def status(specs):
    return subprocess.run(["git", "-C", str(specs), "status", "--porcelain"],
                          capture_output=True, text=True,
                          check=True).stdout.strip()


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------

def test_happy_path_moves_entry_folder_and_stages_readme(tmp_path, capsys):
    specs, slice_dir = make_specs(tmp_path)
    assert close_slice.main([str(slice_dir)]) == 0

    text = (specs / "README.md").read_text()
    parts = sections(text)
    assert not any("**116**" in line for line in parts["## Pending"])
    completed = [line for line in parts["## Completed"] if line.strip()]
    assert completed[-1] == (
        "- **116** — Toolchain home-overlay sweep: single-line entry (#251).")
    # the untouched neighbours keep their order and text
    assert "- **063** — Controller metadata hardening: per-env metadata RMW " \
           "lock + unique tmp," in parts["## Pending"]
    assert "- **121** — `kc env describe`: instruction fields + ports/resource " \
           "limits (#297)." in parts["## Pending"]

    moved = specs / "slices" / "completed" / "116_toolchain_sweep"
    assert (moved / "slice.md").is_file() and (moved / "state.json").is_file()
    assert not slice_dir.exists()

    # README staged by name, the rename staged by `git mv`, nothing committed
    assert set(staged(specs)) == {
        "README.md",
        "slices/completed/116_toolchain_sweep/slice.md",
        "slices/completed/116_toolchain_sweep/state.json",
    }
    assert text.endswith("\n")

    out = capsys.readouterr().out
    assert "git mv slices/116_toolchain_sweep → " \
           "slices/completed/116_toolchain_sweep" in out
    assert "Pending → Completed" in out
    assert "staged README.md" in out


def test_multiline_entry_moves_verbatim(tmp_path):
    specs, slice_dir = make_specs(tmp_path, slice_name="063_metadata")
    assert close_slice.main([str(slice_dir)]) == 0
    parts = sections((specs / "README.md").read_text())
    assert parts["## Completed"][-2:] == [
        "- **063** — Controller metadata hardening: per-env metadata RMW lock "
        "+ unique tmp,",
        "  store-projection fault isolation; controller only (R-006..R-010; "
        "D129).",
    ]
    assert not any("**063**" in line for line in parts["## Pending"])
    assert (specs / "slices" / "completed" / "063_metadata").is_dir()


def test_backlog_slice_closes_out_too(tmp_path):
    specs, slice_dir = make_specs(tmp_path, location="slices/backlog")
    assert close_slice.main([str(slice_dir)]) == 0
    assert (specs / "slices" / "completed" / "116_toolchain_sweep").is_dir()
    assert not any("**116**" in line for line
                   in sections((specs / "README.md").read_text())["## Pending"])


def test_specs_root_resolution_is_robust(tmp_path):
    specs, slice_dir = make_specs(tmp_path, location="slices/backlog")
    assert close_slice.specs_root_for(slice_dir.resolve()) == specs.resolve()
    with pytest.raises(Precondition):
        close_slice.specs_root_for(tmp_path / "elsewhere" / "116_x")


# ---------------------------------------------------------------------------
# Preconditions — each must change nothing
# ---------------------------------------------------------------------------

def assert_untouched(specs, before_readme, before_status):
    assert (specs / "README.md").read_text() == before_readme
    assert status(specs) == before_status


def test_missing_readme_entry_exits_two(tmp_path, capsys):
    specs, slice_dir = make_specs(tmp_path, slice_name="999_unlisted")
    before, before_status = (specs / "README.md").read_text(), status(specs)
    assert close_slice.main([str(slice_dir)]) == 2
    assert "no `- **999**" in capsys.readouterr().err
    assert slice_dir.is_dir()
    assert_untouched(specs, before, before_status)


def test_missing_slice_folder_exits_two(tmp_path, capsys):
    specs, slice_dir = make_specs(tmp_path)
    before, before_status = (specs / "README.md").read_text(), status(specs)
    ghost = specs / "slices" / "121_absent"
    assert close_slice.main([str(ghost)]) == 2
    assert "not found" in capsys.readouterr().err
    assert_untouched(specs, before, before_status)


def test_already_completed_folder_exits_two(tmp_path, capsys):
    specs, slice_dir = make_specs(tmp_path, location="slices/completed")
    before, before_status = (specs / "README.md").read_text(), status(specs)
    assert close_slice.main([str(slice_dir)]) == 2
    assert "already under slices/completed/" in capsys.readouterr().err
    assert slice_dir.is_dir()
    assert_untouched(specs, before, before_status)


def test_entry_already_in_completed_exits_two(tmp_path, capsys):
    readme = README.replace(
        "- **002** — Worker Go port",
        "- **116** — Toolchain home-overlay sweep: already listed.\n"
        "- **002** — Worker Go port")
    specs, slice_dir = make_specs(tmp_path, readme=readme)
    before, before_status = (specs / "README.md").read_text(), status(specs)
    assert close_slice.main([str(slice_dir)]) == 2
    assert "already listed under `## Completed`" in capsys.readouterr().err
    assert slice_dir.is_dir()
    assert_untouched(specs, before, before_status)


def test_destination_already_exists_exits_two(tmp_path, capsys):
    specs, slice_dir = make_specs(tmp_path)
    (specs / "slices" / "completed" / "116_toolchain_sweep").mkdir()
    before = (specs / "README.md").read_text()
    assert close_slice.main([str(slice_dir)]) == 2
    assert "already exists" in capsys.readouterr().err
    assert (slice_dir / "slice.md").is_file()
    assert (specs / "README.md").read_text() == before
    assert staged(specs) == []


def test_missing_readme_exits_two(tmp_path, capsys):
    specs, slice_dir = make_specs(tmp_path)
    (specs / "README.md").unlink()
    assert close_slice.main([str(slice_dir)]) == 2
    assert "specs README not found" in capsys.readouterr().err
    assert slice_dir.is_dir()


def test_readme_without_the_sections_exits_two(tmp_path, capsys):
    specs, slice_dir = make_specs(tmp_path, readme="# specs\n\nno sections\n")
    assert close_slice.main([str(slice_dir)]) == 2
    assert "has no `## Pending` section" in capsys.readouterr().err
    assert slice_dir.is_dir()


def test_unnumbered_slice_folder_exits_two(tmp_path, capsys):
    specs, slice_dir = make_specs(tmp_path, slice_name="scratch_notes")
    assert close_slice.main([str(slice_dir)]) == 2
    assert "does not start with a slice number" in capsys.readouterr().err


def test_slice_outside_a_slices_tree_exits_two(tmp_path, capsys):
    stray = tmp_path / "elsewhere" / "116_stray"
    stray.mkdir(parents=True)
    assert close_slice.main([str(stray)]) == 2
    assert "not inside a slices/ tree" in capsys.readouterr().err
