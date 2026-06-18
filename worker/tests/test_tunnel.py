from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from fastapi.testclient import TestClient

from kubecoder_contracts import TunnelState
from kubecoder_worker.app import create_app
from kubecoder_worker.capabilities.code_tunnel import CodeTunnel
from kubecoder_worker.context import WorkerContext
from kubecoder_worker.input import WorkerSettings
from kubecoder_worker.steps import SetupState, run_setup

AUTH = {"Authorization": "Bearer env-token"}


def test_parses_device_login_then_active_and_writes_back(
    make_settings: Callable[..., WorkerSettings], tmp_path: Path
) -> None:
    home = tmp_path / "home"
    shared = home / ".vscode-cli-shared"  # derived from the shared home (D061)
    data = tmp_path / "data"
    data.mkdir()
    tunnel = CodeTunnel(make_settings(home=home, vscode_data_dir=data))

    tunnel._handle_line(  # noqa: SLF001 — exercising the parse/state core
        "To grant access to the server, please log into "
        "https://github.com/login/device and use code ABCD-1234"
    )
    status = tunnel.status()
    assert status.state is TunnelState.login_required
    assert status.verification_uri == "https://github.com/login/device"
    assert status.user_code == "ABCD-1234"

    # simulate the token landing in the per-env data dir after login completes
    (data / "token.json").write_text("{}", encoding="utf-8")

    tunnel._handle_line(  # noqa: SLF001
        "Open this link in your browser https://vscode.dev/tunnel/ns-proj-abc123/proj"
    )
    status = tunnel.status()
    assert status.state is TunnelState.active
    assert status.url == "https://vscode.dev/tunnel/ns-proj-abc123/proj"
    # first login was written back to the shared identity dir
    assert (shared / "token.json").exists()


def test_seed_from_shared_copies_existing_auth(
    make_settings: Callable[..., WorkerSettings], tmp_path: Path
) -> None:
    home = tmp_path / "home"
    shared = home / ".vscode-cli-shared"  # derived from the shared home (D061)
    shared.mkdir(parents=True)
    (shared / "token.json").write_text("seed", encoding="utf-8")
    data = tmp_path / "data"
    tunnel = CodeTunnel(make_settings(home=home, vscode_data_dir=data))

    tunnel._seed_from_shared()  # noqa: SLF001
    assert (data / "token.json").read_text(encoding="utf-8") == "seed"


def test_tunnel_name_capped_at_20(make_settings: Callable[..., WorkerSettings]) -> None:
    short = CodeTunnel(make_settings(tunnel_name="ns-proj-abc123"))
    assert short.tunnel_name == "ns-proj-abc123"
    long = CodeTunnel(make_settings(tunnel_name="pvginkel-designassistant-test"))
    assert long.tunnel_name == "pvginkel-designassis"  # 20 chars, hyphen-stripped
    assert len(long.tunnel_name) <= 20


def test_start_stop_require_capability_enabled(
    make_context: Callable[..., WorkerContext],
) -> None:
    ctx = make_context(tunnel=False)
    state = SetupState([])
    run_setup([], state)
    ctx.setup_state = state
    client = TestClient(create_app(ctx))

    assert client.post("/capabilities/code-tunnel/start", headers=AUTH).status_code == 409
    assert client.post("/capabilities/code-tunnel/stop", headers=AUTH).status_code == 409
