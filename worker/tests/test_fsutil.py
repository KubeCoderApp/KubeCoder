from __future__ import annotations

from pathlib import Path

from kubecoder_worker.fsutil import mirror_dir


def test_mirror_dir_copies_tree_and_mode(tmp_path: Path) -> None:
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "token.json").write_text("auth", encoding="utf-8")
    (src / "sub" / "nested").write_text("x", encoding="utf-8")
    exe = src / "run.sh"
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)

    dst = tmp_path / "dst"
    mirror_dir(src, dst)

    assert (dst / "token.json").read_text(encoding="utf-8") == "auth"
    assert (dst / "sub" / "nested").read_text(encoding="utf-8") == "x"
    assert (dst / "run.sh").stat().st_mode & 0o111  # mode preserved
