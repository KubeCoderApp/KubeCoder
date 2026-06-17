from __future__ import annotations

import json
from pathlib import Path

from kubecoder_worker.input import load_settings

ENV_JSON = {
    "envId": "pvginkel-designassistant-a3efb1",
    "cwd": "DesignAssistant",
    "github": {"level": "ro"},
    "codeTunnel": {"autoStart": True, "tunnelName": "pvginkel-designassistant-a3efb1"},
    "preamble": {"facts": ["serves on :5000"]},
    "setup": ["uv sync"],
    "controlPort": 9000,
}


def _write(tmp_path: Path, payload: dict[str, object]) -> str:
    p = tmp_path / "env.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    return str(p)


def test_loads_contract_and_pod_env(tmp_path: Path) -> None:
    path = _write(tmp_path, ENV_JSON)
    environ = {
        "KUBECODER_CONTROL_TOKEN": "tok",
        "KUBECODER_CONTROL_PORT": "9100",  # pod env wins over the contract default
        "HOME": "/zfs/env/claude",
        "GH_TOKEN": "ghp_x",
    }
    s = load_settings(environ, env_json_path=path)

    assert s.env.env_id == "pvginkel-designassistant-a3efb1"
    assert s.control_token == "tok"
    assert s.control_port == 9100
    assert s.home == Path("/zfs/env/claude")
    assert s.gh_token == "ghp_x"
    assert s.launch_cwd == Path("/work/DesignAssistant")
    assert s.tunnel_enabled is True


def test_port_falls_back_to_contract(tmp_path: Path) -> None:
    path = _write(tmp_path, ENV_JSON)
    s = load_settings({}, env_json_path=path)
    assert s.control_port == 9000  # from controlPort
    assert s.control_token is None


def test_tunnel_disabled_when_absent(tmp_path: Path) -> None:
    payload = {k: v for k, v in ENV_JSON.items() if k != "codeTunnel"}
    path = _write(tmp_path, payload)
    s = load_settings({}, env_json_path=path)
    assert s.tunnel_enabled is False
