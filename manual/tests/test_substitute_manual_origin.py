"""The manual image's substitution of the instance's names, run on a fixture tree.

The script ships into /docker-entrypoint.d/ of an nginx:alpine image, so what this suite proves is
the substitution's behaviour, not its portability: it runs here under dash and GNU sed, and only the
image's own build runs it under BusyBox, which is why the script is written to POSIX constructs.
"""

import gzip
import os
import re
import shutil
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

# What an environment is reached at where it has no name, in the two forms the site has it in.
BY_ADDRESS = "<IP address on the environment's card>"
BY_ADDRESS_HTML = "&lt;IP address on the environment's card&gt;"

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
    """Write one file per surface class the built site has, below ``built``.

    The /desktop half is the sibling of the served tree under the same nginx root; its fixture
    carries the placeholder so a walk that escapes the manual's own tree is visible here.
    """
    help_dir = root / "built"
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


def run(root: Path, origin: str | None = None, suffix: str | None = None) -> str:
    """One run over the built tree of ``root``, which serves from ``help``. Returns what it says."""
    env = dict(os.environ)
    for name, value in (("KUBECODER_EXTERNAL_BASE_URL", origin), ("KUBECODER_DNS_SUFFIX", suffix)):
        env.pop(name, None)
        if value is not None:
            env[name] = value
    return subprocess.run(
        [str(SCRIPT), str(root / "built"), str(root / "help")],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def snapshot(root: Path) -> dict[str, bytes]:
    """Every file below ``root``, a .gz as the text it holds: its bytes are the compressor's."""
    return {
        p.relative_to(root).as_posix(): gzip.decompress(p.read_bytes())
        if p.suffix == ".gz"
        else p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def text_of(site: Path) -> str:
    return "\n".join(v.decode("utf-8", "replace") for v in snapshot(site).values())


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


def test_default_directories_are_the_ones_the_image_has() -> None:
    """The stock entrypoint passes no argument, so the defaults are the only directories that ever
    run in the image — and every test below hands its own in explicitly. Nothing else pins them to
    where the Dockerfile puts the site and nginx serves from, or keeps the built site, which has the
    placeholders in it, and the desktop extension's sibling tree out of what is served at /help/.
    """
    site = re.search(
        r"^COPY --from=build /site (\S+)$", (MANUAL / "Dockerfile").read_text(), re.M
    ).group(1)
    root = re.search(r"^ +root (\S+);$", (MANUAL / "nginx.conf").read_text(), re.M).group(1)
    desktop = re.search(r'^served="\$\{2:-(\S+)\}"$', DESKTOP_SCRIPT.read_text(), re.M).group(1)
    built = re.search(r'^built="\$\{1:-(\S+)\}"$', SCRIPT.read_text(), re.M).group(1)
    served = re.search(r'^served="\$\{2:-(\S+)\}"$', SCRIPT.read_text(), re.M).group(1)

    assert built == site
    assert not built.startswith(f"{root}/")
    assert served == f"{root}/help"
    assert not desktop.startswith(f"{served}/")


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
    served = text_of(tree / "help")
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


def test_an_instance_without_a_suffix_leads_to_the_address_on_the_card(tree: Path) -> None:
    """No environment has a name there, so every passage that gives one's address leads to its card.
    What the suffix stands in without an environment's id is no such address, and stays."""
    (tree / "built" / "ports.html").write_text(
        f"<code>http://&lt;env-id&gt;.{PLACEHOLDER_SUFFIX}:&lt;port&gt;</code> and "
        f"<code>https://&lt;name&gt;.&lt;env-id&gt;.{PLACEHOLDER_SUFFIX}</code> as well\n"
        f"# https://web.&lt;env-id&gt;.{PLACEHOLDER_SUFFIX}, TLS terminated at the edge\n"
    )
    (tree / "built" / "ports.md").write_text(
        f"- `https://<env-id>.{PLACEHOLDER_SUFFIX}:<port>`\n"
        f"- **`https://<name>.<env-id>.{PLACEHOLDER_SUFFIX}`**: TLS\n"
        f"- the `<env-id>.<dnsSuffix>` of `dnsSuffix: {PLACEHOLDER_SUFFIX}`\n"
    )
    run(tree, ORIGIN)
    served = tree / "help"

    assert f"ssh ubuntu@{BY_ADDRESS_HTML}<" in (served / "index.html").read_text()
    assert f"`\\\\{BY_ADDRESS}\\work`" in (served / "using" / "files.md").read_text()
    # A port that asks for HTTPS has no name of its own either, and its link the port's number.
    search = (served / "search" / "search_index.json").read_text()
    assert f"kubecoder-dev.home https://{BY_ADDRESS_HTML}:&lt;port&gt;" in search
    assert (served / "ports.html").read_text() == (
        f"<code>http://{BY_ADDRESS_HTML}:&lt;port&gt;</code> and "
        f"<code>https://{BY_ADDRESS_HTML}:&lt;port&gt;</code> as well\n"
        f"# https://{BY_ADDRESS_HTML}:&lt;port&gt;, TLS terminated at the edge\n"
    )
    assert (served / "ports.md").read_text() == (
        f"- `https://{BY_ADDRESS}:<port>`\n"
        f"- **`https://{BY_ADDRESS}:<port>`**: TLS\n"
        f"- the `<env-id>.<dnsSuffix>` of `dnsSuffix: {PLACEHOLDER_SUFFIX}`\n"
    )
    assert f"cmdkey /add:*.{PLACEHOLDER_SUFFIX} /user:" in (served / "llms-full.txt").read_text()


def test_no_page_shows_an_environment_by_name_without_a_suffix(tmp_path: Path) -> None:
    """Over the manual's own pages, so a passage that writes an environment's name in a form the
    script doesn't know is found here."""
    shutil.copytree(MANUAL / "docs", tmp_path / "built", ignore=shutil.ignore_patterns("assets"))
    run(tmp_path, ORIGIN, "")

    left = {
        line.strip()
        for page in (tmp_path / "help").rglob("*.md")
        if page.name != "controller-yaml.md"
        for line in page.read_text().splitlines()
        if PLACEHOLDER_SUFFIX in line
    }
    # The lines for every environment at once, and the passages about them.
    assert [line for line in sorted(left) if "env-id>." in line] == []
    assert {name for line in left for name in re.findall(rf"\S*{PLACEHOLDER_SUFFIX}", line)} == {
        f"*.{PLACEHOLDER_SUFFIX}",
        f"/add:*.{PLACEHOLDER_SUFFIX}",
        f"/delete:*.{PLACEHOLDER_SUFFIX}",
        f"`.{PLACEHOLDER_SUFFIX}",
    }
    served = text_of(tmp_path / "help")
    assert served.count(BY_ADDRESS) == text_of(tmp_path / "built").count(
        f"<env-id>.{PLACEHOLDER_SUFFIX}"
    )


def test_the_suffix_alone_leaves_the_address_placeholder(tree: Path) -> None:
    before = text_of(tree / "built")
    run(tree, suffix=SUFFIX)
    assert text_of(tree / "help") == before.replace(PLACEHOLDER_SUFFIX, SUFFIX)
    assert PLACEHOLDER in before


@pytest.mark.parametrize("origin", [None, "", "/", PLACEHOLDER])
def test_an_instance_without_an_address_serves_the_placeholder(
    tree: Path, origin: str | None
) -> None:
    run(tree, origin, PLACEHOLDER_SUFFIX)
    assert snapshot(tree / "help") == snapshot(tree / "built")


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


def test_a_later_run_writes_the_names_it_is_given(tree: Path) -> None:
    """The container runs it again with each address the controller learns, and the built site is
    what every run starts from."""
    run(tree, None, SUFFIX)
    run(tree, "http://192.0.2.10", SUFFIX)
    once = snapshot(tree / "help")
    run(tree, "http://192.0.2.77", SUFFIX)
    run(tree, "http://192.0.2.10", SUFFIX)
    assert snapshot(tree / "help") == once
    assert 'href="http://192.0.2.10/help/"' in (tree / "help" / "index.html").read_text()


def test_it_leaves_nothing_beside_what_it_serves(tree: Path) -> None:
    run(tree, ORIGIN, SUFFIX)
    assert sorted(p.name for p in tree.iterdir()) == ["built", "desktop", "help"]
    assert snapshot(tree / "help").keys() == snapshot(tree / "built").keys()


def test_nginx_may_read_every_file(tree: Path) -> None:
    """nginx's workers run as a user of their own."""
    run(tree, ORIGIN, SUFFIX)
    for path in (tree / "help").rglob("*"):
        assert path.stat().st_mode & 0o004, path


def test_a_failure_says_so_and_stops_no_container(tree: Path) -> None:
    """The stock entrypoint stops the container on a script that fails, and the controller's pod is
    out of its Service for as long as one of its containers is down."""
    (tree / "help").write_text("a file, where the directory of the site goes")
    assert "failed to write the manual" in run(tree, ORIGIN, SUFFIX)
    assert sorted(p.name for p in tree.iterdir()) == ["built", "desktop", "help"]
