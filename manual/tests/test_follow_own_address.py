"""The manual and the desktop extension following KubeCoder's own address while the container runs.

The three start scripts run here as the image's entrypoint runs them, on fixture trees, and the
address is the real controller app's, asked over a real socket. The trees are small and nginx is not
here: that the scripts run in the image is for its own build and a running instance to show.
"""

import json
import os
import signal
import socket
import subprocess
import threading
import time
import zipfile
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path

import pytest
import uvicorn

from kubecoder_controller.config import ControllerConfig
from kubecoder_controller.testing import SAMPLE_CONFIG, ControllerApp, build_controller_app

SCRIPTS = Path(__file__).resolve().parents[1] / "docker-entrypoint.d"

PLACEHOLDER = "https://kubecoder.example.com"
CONTROLLER_URL = "kubecoderDesktop.controllerUrl"
UPDATE_MANIFEST_URL = "kubecoderDesktop.updateManifestUrl"
VSIX = "kubecoder-desktop.vsix"

# Large enough that a page or a package takes more than one write.
FILLER = "x" * 300_000


def page(origin: str) -> str:
    link = f'href="{origin}/help/">'
    return f'<link rel="canonical" {link}\n{FILLER}\n<a {link}top</a>\n'


def settings_of(package: Path) -> dict[str, str]:
    with zipfile.ZipFile(package) as vsix:
        assert vsix.testzip() is None
        manifest = json.loads(vsix.read("extension/package.json"))
    properties = manifest["contributes"]["configuration"]["properties"]
    return {name: setting["default"] for name, setting in properties.items()}


def wait_for(holds: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + 30
    while not holds():
        assert time.monotonic() < deadline, f"never: {what}"
        time.sleep(0.02)


class Controller:
    """The real controller app, which goes on a port of its own when ``start`` is called and off it
    again with ``stop``."""

    def __init__(self, root: Path) -> None:
        config = ControllerConfig.model_validate(
            {**SAMPLE_CONFIG, "externalBaseUrl": "", "exposure": {}}
        )
        self.built: ControllerApp = build_controller_app(root=root, config=config)
        # Bound and never listening, so the port refuses until ``start`` and stays this test's own.
        self._held = self._bind(0)
        self._port: int = self._held.getsockname()[1]
        self.url = f"http://127.0.0.1:{self._port}"
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    @staticmethod
    def _bind(port: int) -> socket.socket:
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        sock.bind(("127.0.0.1", port))
        return sock

    def has_address(self, ipv4: str | None) -> None:
        self.built.context.own_address.observe(ipv4)

    def start(self) -> None:
        server = uvicorn.Server(uvicorn.Config(self.built.app, lifespan="off", ws="none"))
        sockets = [self._bind(self._port)]
        self._thread = threading.Thread(target=server.run, args=(sockets,), daemon=True)
        self._thread.start()
        self._server = server
        wait_for(lambda: server.started, "the controller answers")

    def stop(self) -> None:
        if self._server is None:
            return
        self._server.should_exit = True
        self._thread.join(timeout=10)
        assert not self._thread.is_alive()
        self._server = None

    def close(self) -> None:
        self.stop()
        self._held.close()


class Container:
    """What one container start leaves: the served trees, and the process that stays behind."""

    def __init__(self, root: Path, controller_url: str) -> None:
        self.manual = root / "html" / "help"
        self.desktop = root / "html" / "desktop"
        self.log = root / "log.txt"
        self._site = root / "site"
        self._staged = root / "staged"
        self._controller_url = controller_url
        self._group: int | None = None

        self.manual.parent.mkdir()
        self._site.mkdir()
        (self._site / "index.html").write_text(page(PLACEHOLDER))
        self._staged.mkdir()
        manifest = {
            "name": "kubecoder-desktop",
            "contributes": {
                "configuration": {
                    "properties": {
                        CONTROLLER_URL: {"default": PLACEHOLDER},
                        UPDATE_MANIFEST_URL: {"default": f"{PLACEHOLDER}/desktop/latest.json"},
                    }
                }
            },
        }
        with zipfile.ZipFile(self._staged / VSIX, "w") as vsix:
            vsix.writestr("extension/package.json", json.dumps(manifest, indent=2))
            vsix.writestr("extension/out/extension.js", FILLER)
        (self._staged / "latest.json").write_text(json.dumps({"version": "0.0.42", "url": VSIX}))

    def start(self, address: str = "") -> None:
        """The start scripts in the entrypoint's order, each waited for as the entrypoint waits."""
        site = [self._site, self.manual]
        package = [self._staged, self.desktop]
        arguments = {
            "40-substitute-manual-origin.sh": site,
            "50-publish-desktop-extension.sh": package,
            "60-follow-own-address.sh": [self._controller_url, "0.05", *site, *package],
        }
        scripts = sorted(SCRIPTS.glob("*.sh"))
        assert [script.name for script in scripts] == list(arguments)
        env = os.environ | {"KUBECODER_EXTERNAL_BASE_URL": address, "KUBECODER_DNS_SUFFIX": ""}
        with self.log.open("w") as log:
            for script in scripts:
                # A group of its own, which outlives the script for as long as a process is left.
                run = subprocess.Popen(
                    [script, *arguments[script.name]],
                    env=env,
                    stdout=log,
                    stderr=log,
                    start_new_session=True,
                )
                assert run.wait(timeout=30) == 0, self.log.read_text()
                self._group = run.pid

    @property
    def follows(self) -> bool:
        """Whether the last script left a process behind."""
        try:
            os.killpg(self._group, 0)
        except ProcessLookupError:
            return False
        return True

    def stop(self) -> None:
        if self._group is not None and self.follows:
            os.killpg(self._group, signal.SIGKILL)

    def serves(self, origin: str) -> bool:
        """Whether the page and the package both have ``origin`` in them."""
        return (
            (self.manual / "index.html").read_text() == page(origin)
            and (self.desktop / "latest.json").exists()
            and settings_of(self.desktop / VSIX)
            == {
                CONTROLLER_URL: origin,
                UPDATE_MANIFEST_URL: f"{origin}/desktop/latest.json",
            }
        )

    def serves_no_address(self) -> bool:
        return (self.manual / "index.html").read_text() == page(
            PLACEHOLDER
        ) and not self.desktop.exists()


@pytest.fixture
def controller(tmp_path: Path) -> Iterator[Controller]:
    controller = Controller(tmp_path / "controller")
    yield controller
    controller.close()


@pytest.fixture
def container(tmp_path: Path, controller: Controller) -> Iterator[Container]:
    container = Container(tmp_path, controller.url)
    yield container
    container.stop()


def test_dockerfile_ships_the_follower() -> None:
    dockerfile = (SCRIPTS.parent / "Dockerfile").read_text()
    for name in ("60-follow-own-address.sh", "follow_own_address.py"):
        assert f"COPY manual/docker-entrypoint.d/{name} /docker-entrypoint.d/\n" in dockerfile
    assert (SCRIPTS / "60-follow-own-address.sh").stat().st_mode & 0o111


def test_an_address_that_comes_late_or_changes_is_written_without_a_restart(
    container: Container, controller: Controller
) -> None:
    # The container starts first, and serves meanwhile.
    container.start()
    assert container.serves_no_address()
    wait_for(lambda: "trying again" in container.log.read_text(), "it has asked in vain")

    # A controller that has no address yet changes nothing.
    controller.start()
    time.sleep(0.5)
    assert container.serves_no_address()
    assert container.follows

    controller.has_address("192.0.2.10")
    wait_for(lambda: container.serves("http://192.0.2.10"), "the first address is served")

    controller.has_address("192.0.2.77")
    wait_for(lambda: container.serves("http://192.0.2.77"), "the second address is served")


def test_an_address_that_is_gone_is_offered_no_longer(
    container: Container, controller: Controller
) -> None:
    controller.start()
    controller.has_address("192.0.2.10")
    container.start()
    wait_for(lambda: container.serves("http://192.0.2.10"), "the address is served")

    controller.has_address(None)
    wait_for(container.serves_no_address, "the address is gone")


def test_a_controller_that_restarts_takes_nothing_away(
    container: Container, controller: Controller
) -> None:
    controller.start()
    controller.has_address("192.0.2.10")
    container.start()
    wait_for(lambda: container.serves("http://192.0.2.10"), "the address is served")

    controller.stop()
    wait_for(lambda: "trying again" in container.log.read_text(), "it notices")
    time.sleep(0.5)
    assert container.serves("http://192.0.2.10")
    # Once, however often it asked.
    assert container.log.read_text().count("trying again") == 1

    controller.has_address("192.0.2.77")
    controller.start()
    wait_for(lambda: container.serves("http://192.0.2.77"), "the next address is served")


def test_a_configured_address_is_written_at_the_start_and_nobody_is_asked(
    container: Container, controller: Controller
) -> None:
    controller.start()
    controller.has_address("192.0.2.10")
    container.start("http://kubecoder.internal")
    assert container.serves("http://kubecoder.internal")
    assert not container.follows


def test_whoever_loads_a_file_during_a_change_gets_a_whole_one(
    container: Container, controller: Controller
) -> None:
    """Both files are read without a pause over a row of changes: each read gets one address's page
    or package whole, and none finds the file gone."""
    addresses = [f"192.0.2.{last}" for last in range(10, 16)]
    pages = {page(f"http://{address}") for address in addresses}
    controller.start()
    controller.has_address(addresses[0])
    container.start()
    wait_for(lambda: container.serves(f"http://{addresses[0]}"), "the first address is served")

    wrong: list[str] = []
    reads = 0
    over = threading.Event()

    def read() -> None:
        nonlocal reads
        while not over.is_set():
            try:
                if (container.manual / "index.html").read_text() not in pages:
                    wrong.append("a page that no address has")
                if not settings_of(container.desktop / VSIX)[CONTROLLER_URL].startswith(
                    "http://192"
                ):
                    wrong.append("a package without an address")
                json.loads((container.desktop / "latest.json").read_text())
            except Exception as exc:
                wrong.append(repr(exc))
            reads += 1

    reader = threading.Thread(target=read)
    reader.start()
    try:
        for address in addresses[1:]:
            controller.has_address(address)
            serves_it = partial(container.serves, f"http://{address}")
            wait_for(serves_it, f"{address} is served")
    finally:
        over.set()
        reader.join()
    assert wrong == []
    assert reads > len(addresses)
