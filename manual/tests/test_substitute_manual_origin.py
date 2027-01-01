"""The manual image's start-time substitution of the instance's names, run on a fixture tree.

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
DESKTOP_SCRIPT = MANUAL / "docker-entrypoint.d" / "50-publish-desktop-extension.sh"

# The two placeholders the manual is written with: its own address, and the suffix environments are
# named under.
PLACEHOLDER_HOST = "kubecoder.example.com"
PLACEHOLDER = f"https://{PLACEHOLDER_HOST}"
PLACEHOLDER_SUFFIX = "envs.example.com"

ORIGIN = "https://kubecoder-dev.home"
SUFFIX = "home"

# A made-up name, which reads the same in the source and in every served copy.
REGISTRY = "registry.example.com:5000"

# No placeholder, and no trailing newline: sed run over this file would append one.
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256))

SITEMAP = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    f"<urlset><url><loc>{PLACEHOLDER}/help/</loc></url>"
    f"<url><loc>{PLACEHOLDER}/help/using/instances/</loc></url></urlset>\n"
)


def build_tree(root: Path) -> None:
    """Write one file per surface class the served site has.

    The /desktop half is the sibling tree under the same nginx root; its fixture carries the
    placeholder so a walk that escapes the manual's own tree is visible here.
    """
    help_dir = root / "help"
    (help_dir / "using").mkdir(parents=True)
    (help_dir / "assets").mkdir(parents=True)
    (help_dir / "search").mkdir(parents=True)

    (help_dir / "index.html").write_text(
        f'<link rel="canonical" href="{PLACEHOLDER}/help/">\n'
        f'<a href="{PLACEHOLDER}/help/using/instances/">instances</a>\n'
        f"<code>ssh ubuntu@&lt;env-id&gt;.{PLACEHOLDER_SUFFIX}</code>\n"
        f"<code>--insecure-registry={REGISTRY}</code>\n"
    )
    (help_dir / "using" / "index.md").write_text(
        f"See [the tunnel]({PLACEHOLDER}/help/behavior/tunnel/index.md).\n"
        f"The certificate your browser trusts for `{PLACEHOLDER_HOST}` is the one VS Code uses.\n"
    )
    # The one file with the suffix and no address in it.
    (help_dir / "using" / "files.md").write_text(
        f"The share is `\\\\<env-id>.{PLACEHOLDER_SUFFIX}\\work`.\n"
    )
    (help_dir / "llms.txt").write_text(f"- [Instances]({PLACEHOLDER}/help/using/instances/)\n")
    (help_dir / "llms-full.txt").write_text(
        f"{PLACEHOLDER}/help/using/files/index.md\n"
        f"it is never reachable at `{PLACEHOLDER_HOST}`.\n"
        f"cmdkey /add:*.{PLACEHOLDER_SUFFIX} /user:<username> /pass\n"
    )
    (help_dir / "search" / "search_index.json").write_text(
        f'{{"docs": [{{"location": "{PLACEHOLDER}/help/", "text": "{PLACEHOLDER_HOST}'
        f' https://web.&lt;env-id&gt;.{PLACEHOLDER_SUFFIX}"}}]}}\n'
    )
    (help_dir / "sitemap.xml").write_text(SITEMAP)
    (help_dir / "sitemap.xml.gz").write_bytes(gzip.compress(SITEMAP.encode()))
    (help_dir / "assets" / "kubecoder.png").write_bytes(PNG)

    (root / "desktop").mkdir(parents=True)
    (root / "desktop" / "latest.json").write_text(f'{{"url": "{PLACEHOLDER}/desktop/kc.vsix"}}\n')


def run(root: Path, origin: str | None = None, suffix: str | None = None) -> None:
    env = dict(os.environ)
    for name, value in (("KUBECODER_EXTERNAL_BASE_URL", origin), ("KUBECODER_DNS_SUFFIX", suffix)):
        env.pop(name, None)
        if value is not None:
            env[name] = value
    subprocess.run(
        [str(SCRIPT), str(root / "help")], env=env, check=True, capture_output=True, text=True
    )


def snapshot(root: Path) -> dict[str, bytes]:
    """Every file below ``root``, a .gz as the text it holds: its bytes are the compressor's."""
    return {
        p.relative_to(root).as_posix(): gzip.decompress(p.read_bytes())
        if p.suffix == ".gz"
        else p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def text_of(root: Path) -> str:
    return "\n".join(v.decode("utf-8", "replace") for v in snapshot(root / "help").values())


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
    Dockerfile puts the site, or keeps the desktop extension's sibling tree out of the walk.
    """
    dockerfile = (MANUAL / "Dockerfile").read_text()
    site = re.search(r"^COPY --from=build /site (\S+)$", dockerfile, re.M).group(1)
    desktop = re.search(r'^served="\$\{2:-(\S+)\}"$', DESKTOP_SCRIPT.read_text(), re.M).group(1)
    default = re.search(r'^docroot="\$\{1:-(\S+)\}"$', SCRIPT.read_text(), re.M).group(1)

    assert default == site
    assert not desktop.startswith(f"{default}/")


def test_every_build_mints_the_address_the_script_rewrites() -> None:
    """The image takes its address from the Dockerfile's default and a local build from
    mkdocs.yml's; one that is not the script's placeholder is served as it stands."""
    minted = f"{PLACEHOLDER}/help/"
    assert f"ARG MANUAL_URL={minted}\n" in (MANUAL / "Dockerfile").read_text()
    assert f"!ENV [KUBECODER_MANUAL_URL, '{minted}']" in (MANUAL / "mkdocs.yml").read_text()


def test_no_other_name_in_the_manual_contains_a_placeholder() -> None:
    """The script replaces text, so a sample host built on a placeholder is served half rewritten:
    ``registry.envs.example.com`` would come out as ``registry.home``."""
    placeholders = {PLACEHOLDER_HOST, PLACEHOLDER_SUFFIX}
    either = "|".join(re.escape(name) for name in placeholders)
    found = {
        (page.relative_to(MANUAL).as_posix(), name.strip("."))
        for page in (MANUAL / "docs").rglob("*.md")
        for name in re.findall(rf"[\w.-]*(?:{either})[\w.-]*", page.read_text())
    }

    assert {name for _, name in found} == placeholders
    assert [hit for hit in sorted(found) if hit[1] not in placeholders] == []


def test_every_surface_takes_both_names(tree: Path) -> None:
    run(tree, ORIGIN, SUFFIX)
    served = text_of(tree)
    # The bare host subsumes the scheme-ful form, so this covers both.
    assert PLACEHOLDER_HOST not in served
    assert PLACEHOLDER_SUFFIX not in served
    for surface in ("index.html", "using/index.md", "llms.txt", "llms-full.txt", "sitemap.xml"):
        assert f"{ORIGIN}/help/" in (tree / "help" / surface).read_text()
    html = (tree / "help" / "index.html").read_text()
    assert f'<link rel="canonical" href="{ORIGIN}/help/">' in html
    assert "ssh ubuntu@&lt;env-id&gt;.home<" in html
    assert "`\\\\<env-id>.home\\work`" in (tree / "help" / "using" / "files.md").read_text()
    assert "/add:*.home /user:" in (tree / "help" / "llms-full.txt").read_text()
    search = (tree / "help" / "search" / "search_index.json").read_text()
    assert "kubecoder-dev.home https://web.&lt;env-id&gt;.home" in search


def test_the_address_alone_leaves_the_suffix_placeholder(tree: Path) -> None:
    before = text_of(tree)
    run(tree, ORIGIN)
    assert text_of(tree) == before.replace(PLACEHOLDER, ORIGIN).replace(
        PLACEHOLDER_HOST, "kubecoder-dev.home"
    )
    assert PLACEHOLDER_SUFFIX in before


def test_the_suffix_alone_leaves_the_address_placeholder(tree: Path) -> None:
    before = text_of(tree)
    run(tree, suffix=SUFFIX)
    assert text_of(tree) == before.replace(PLACEHOLDER_SUFFIX, SUFFIX)
    assert PLACEHOLDER in before


@pytest.mark.parametrize(
    ("origin", "suffix"),
    [(None, None), ("", ""), (PLACEHOLDER, PLACEHOLDER_SUFFIX)],
    ids=["unset", "empty", "the-placeholders-themselves"],
)
def test_an_instance_with_no_names_of_its_own_serves_the_placeholders(
    tree: Path, origin: str | None, suffix: str | None
) -> None:
    before = snapshot(tree)
    run(tree, origin, suffix)
    assert snapshot(tree) == before


def test_a_made_up_name_is_served_as_written(tree: Path) -> None:
    run(tree, ORIGIN, SUFFIX)
    assert f"--insecure-registry={REGISTRY}<" in (tree / "help" / "index.html").read_text()


def test_gzipped_sitemap_is_substituted(tree: Path) -> None:
    run(tree, ORIGIN, SUFFIX)
    unzipped = gzip.decompress((tree / "help" / "sitemap.xml.gz").read_bytes()).decode()
    assert unzipped == SITEMAP.replace(PLACEHOLDER, ORIGIN)


def test_bare_hostname_takes_the_host_alone(tree: Path) -> None:
    run(tree, ORIGIN, SUFFIX)
    md = (tree / "help" / "using" / "index.md").read_text()
    assert "trusts for `kubecoder-dev.home` is" in md
    assert "reachable at `kubecoder-dev.home`." in (tree / "help" / "llms-full.txt").read_text()


@pytest.mark.parametrize(
    ("origin", "suffix"),
    [
        # Each name contains its own placeholder.
        ("https://help.kubecoder.example.com", "dev.envs.example.com"),
        # Each name contains the other's.
        ("https://kubecoder.envs.example.com", "kubecoder.example.com"),
    ],
)
def test_names_that_contain_a_placeholder_are_written_once(
    tree: Path, origin: str, suffix: str
) -> None:
    run(tree, origin, suffix)
    html = (tree / "help" / "index.html").read_text()
    assert f'<link rel="canonical" href="{origin}/help/">' in html
    assert f"ssh ubuntu@&lt;env-id&gt;.{suffix}<" in html
    md = (tree / "help" / "using" / "index.md").read_text()
    assert f"trusts for `{origin.removeprefix('https://')}` is" in md


def test_trailing_slash_is_stripped(tree: Path) -> None:
    run(tree, f"{ORIGIN}/", SUFFIX)
    assert f'href="{ORIGIN}/help/"' in (tree / "help" / "index.html").read_text()


def test_desktop_tree_is_untouched(tree: Path) -> None:
    before = snapshot(tree / "desktop")
    run(tree, ORIGIN, SUFFIX)
    assert snapshot(tree / "desktop") == before


def test_images_are_untouched(tree: Path) -> None:
    run(tree, ORIGIN, SUFFIX)
    assert (tree / "help" / "assets" / "kubecoder.png").read_bytes() == PNG


def test_a_second_run_changes_nothing(tree: Path) -> None:
    run(tree, ORIGIN, SUFFIX)
    once = text_of(tree)
    run(tree, ORIGIN, SUFFIX)
    assert text_of(tree) == once
