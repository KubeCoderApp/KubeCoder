"""The manual image's start-time origin substitution, executed against a fixture tree.

The script ships into /docker-entrypoint.d/ of an nginx:alpine image, so what this suite proves is
the substitution's behaviour, not its portability: it runs here under dash and GNU sed, and the
script is written to POSIX constructs because no gate exercises it under BusyBox.
"""

import gzip
import os
import re
import subprocess
from pathlib import Path

import pytest

MANUAL = Path(__file__).resolve().parents[1]
SCRIPT = MANUAL / "docker-entrypoint.d" / "40-substitute-manual-origin.sh"

SENTINEL_HOST = "kubecoder.home"
SENTINEL = f"https://{SENTINEL_HOST}"
DEV = "https://kubecoder-dev.home"

# No sentinel, and no trailing newline: sed run over this file would append one.
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256))

SITEMAP = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    "<urlset><url><loc>https://kubecoder.home/help/</loc></url>"
    "<url><loc>https://kubecoder.home/help/using/instances/</loc></url></urlset>\n"
)


def build_tree(root: Path) -> None:
    """Write one file per absolute-URL surface class the served site has.

    The /desktop half is the sibling tree under the same nginx root; its fixture carries the
    sentinel so a walk that escapes the manual's own tree is visible here.
    """
    help_dir = root / "help"
    (help_dir / "using").mkdir(parents=True)
    (help_dir / "assets").mkdir(parents=True)
    (help_dir / "search").mkdir(parents=True)

    (help_dir / "index.html").write_text(
        f'<link rel="canonical" href="{SENTINEL}/help/">\n'
        f'<a href="{SENTINEL}/help/using/instances/">instances</a>\n'
    )
    (help_dir / "using" / "index.md").write_text(
        f"See [the tunnel]({SENTINEL}/help/behavior/tunnel/index.md).\n"
        "The certificate your browser trusts for `kubecoder.home` is the one VS Code uses.\n"
    )
    (help_dir / "llms.txt").write_text(f"- [Instances]({SENTINEL}/help/using/instances/)\n")
    (help_dir / "llms-full.txt").write_text(
        f"{SENTINEL}/help/using/files/index.md\nit is never reachable at `kubecoder.home`.\n"
    )
    (help_dir / "search" / "search_index.json").write_text(
        f'{{"docs": [{{"location": "{SENTINEL}/help/", "text": "kubecoder.home"}}]}}\n'
    )
    (help_dir / "sitemap.xml").write_text(SITEMAP)
    (help_dir / "sitemap.xml.gz").write_bytes(gzip.compress(SITEMAP.encode()))
    (help_dir / "assets" / "kubecoder.png").write_bytes(PNG)

    (root / "desktop").mkdir(parents=True)
    (root / "desktop" / "latest.json").write_text(f'{{"url": "{SENTINEL}/desktop/kc.vsix"}}\n')


def run(root: Path, origin: str | None) -> None:
    env = dict(os.environ)
    env.pop("KUBECODER_EXTERNAL_BASE_URL", None)
    if origin is not None:
        env["KUBECODER_EXTERNAL_BASE_URL"] = origin
    subprocess.run(
        [str(SCRIPT), str(root / "help")], env=env, check=True, capture_output=True, text=True
    )


def snapshot(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def text_of(root: Path) -> str:
    served = snapshot(root / "help")
    served["sitemap.xml.gz"] = gzip.decompress(served["sitemap.xml.gz"])
    return "\n".join(v.decode("utf-8", "replace") for v in served.values())


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    build_tree(tmp_path)
    return tmp_path


def test_script_is_executable() -> None:
    """The stock nginx entrypoint skips a /docker-entrypoint.d/*.sh without the bit."""
    assert SCRIPT.stat().st_mode & 0o111


def test_dockerfile_ships_the_script() -> None:
    dockerfile = (MANUAL / "Dockerfile").read_text()
    assert f"COPY manual/docker-entrypoint.d/{SCRIPT.name} /docker-entrypoint.d/" in dockerfile


def test_default_docroot_is_the_site_the_image_serves() -> None:
    """The stock entrypoint passes no argument, so the default is the only docroot that ever runs
    in the image — and every test below hands one in explicitly. Nothing else pins it to where the
    Dockerfile puts the site, or keeps the sibling /desktop tree out of the walk.
    """
    dockerfile = (MANUAL / "Dockerfile").read_text()
    site = re.search(r"^COPY --from=build /site (\S+)$", dockerfile, re.M).group(1)
    desktop = re.search(r"^COPY vscode-desktop/build (\S+)$", dockerfile, re.M).group(1)
    default = re.search(r'^docroot="\$\{1:-(\S+)\}"$', SCRIPT.read_text(), re.M).group(1)

    assert default == site
    assert not desktop.startswith(f"{default}/")


def test_every_surface_takes_the_serving_origin(tree: Path) -> None:
    run(tree, DEV)
    served = text_of(tree)
    # The bare host subsumes the scheme-ful form, so this covers both.
    assert SENTINEL_HOST not in served
    for surface in ("index.html", "using/index.md", "llms.txt", "llms-full.txt", "sitemap.xml"):
        assert f"{DEV}/help/" in (tree / "help" / surface).read_text()
    html = (tree / "help" / "index.html").read_text()
    assert f'<link rel="canonical" href="{DEV}/help/">' in html


def test_gzipped_sitemap_is_substituted(tree: Path) -> None:
    run(tree, DEV)
    unzipped = gzip.decompress((tree / "help" / "sitemap.xml.gz").read_bytes()).decode()
    assert unzipped == SITEMAP.replace(SENTINEL, DEV)


def test_bare_hostname_takes_the_host_alone(tree: Path) -> None:
    run(tree, DEV)
    md = (tree / "help" / "using" / "index.md").read_text()
    assert "trusts for `kubecoder-dev.home` is" in md
    assert "reachable at `kubecoder-dev.home`." in (tree / "help" / "llms-full.txt").read_text()


def test_origin_whose_host_ends_in_the_sentinel_host(tree: Path) -> None:
    run(tree, "https://help.kubecoder.home")
    html = (tree / "help" / "index.html").read_text()
    assert '<link rel="canonical" href="https://help.kubecoder.home/help/">' in html


def test_trailing_slash_is_stripped(tree: Path) -> None:
    run(tree, f"{DEV}/")
    assert f'href="{DEV}/help/"' in (tree / "help" / "index.html").read_text()


def test_desktop_tree_is_untouched(tree: Path) -> None:
    before = snapshot(tree / "desktop")
    run(tree, DEV)
    assert snapshot(tree / "desktop") == before


def test_images_are_untouched(tree: Path) -> None:
    run(tree, DEV)
    assert (tree / "help" / "assets" / "kubecoder.png").read_bytes() == PNG


def test_unset_variable_leaves_the_tree_unchanged(tree: Path) -> None:
    before = snapshot(tree)
    run(tree, None)
    assert snapshot(tree) == before


def test_the_sentinel_origin_is_a_no_op(tree: Path) -> None:
    """prd sets no externalBaseUrl override, so there the chart value is the sentinel itself."""
    before = snapshot(tree)
    run(tree, SENTINEL)
    assert snapshot(tree) == before


def test_a_second_run_changes_nothing(tree: Path) -> None:
    run(tree, DEV)
    once = text_of(tree)
    run(tree, DEV)
    assert text_of(tree) == once
