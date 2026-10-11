import os
import subprocess

from kubecoder_tunnel_reclaim import main


def _read(path):
    if not os.path.isfile(path):
        return None
    with open(path, "rb") as f:
        return f.read()


def _record_run(captured, *, returncode=0, timeout=False):
    """A subprocess.run stand-in that snapshots the scratch dir the sidecar assembled."""

    def fake_run(argv, **kwargs):
        env = kwargs["env"]
        data_dir = env["VSCODE_CLI_DATA_DIR"]
        captured.update(
            argv=list(argv),
            env=env,
            data_dir=data_dir,
            code_tunnel=_read(os.path.join(data_dir, "code_tunnel.json")),
            token=_read(os.path.join(data_dir, "token.json")),
        )
        if timeout:
            raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs.get("timeout"))
        return subprocess.CompletedProcess(argv, returncode, stdout="", stderr="boom")

    return fake_run


def _forbid_run():
    def fake_run(*args, **kwargs):
        raise AssertionError("code tunnel unregister must not run")

    return fake_run


def test_unregister_success_assembles_data_dir(client, shared_token, monkeypatch):
    captured = {}
    monkeypatch.setattr(main.subprocess, "run", _record_run(captured, returncode=0))

    body = b'{"tunnel": {"name": "kubecoder-abc123"}}'
    resp = client.post("/unregister", data=body, content_type="application/json")

    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True}
    # (a) scratch VSCODE_CLI_DATA_DIR holds the posted file verbatim + the shared token
    assert captured["code_tunnel"] == body
    assert captured["token"] == shared_token.read_bytes()
    # (b) keychain env
    assert captured["env"]["VSCODE_CLI_USE_FILE_KEYCHAIN"] == "1"
    assert captured["env"]["VSCODE_CLI_DISABLE_KEYCHAIN_ENCRYPT"] == "1"
    assert captured["env"]["VSCODE_CLI_DATA_DIR"] == captured["data_dir"]
    # (c) argv is `tunnel unregister`, no --name
    assert captured["argv"] == ["code", "tunnel", "unregister"]
    assert "--name" not in captured["argv"]
    # scratch dir cleaned up
    assert not os.path.exists(captured["data_dir"])


def test_unregister_nonzero_exit_is_failure(client, shared_token, monkeypatch):
    captured = {}
    monkeypatch.setattr(main.subprocess, "run", _record_run(captured, returncode=1))

    resp = client.post("/unregister", data=b'{"tunnel": {}}', content_type="application/json")

    assert resp.status_code == 502
    assert resp.get_json()["ok"] is False
    assert not os.path.exists(captured["data_dir"])


def test_unregister_timeout_is_failure(client, shared_token, monkeypatch):
    captured = {}
    monkeypatch.setattr(main.subprocess, "run", _record_run(captured, timeout=True))

    resp = client.post("/unregister", data=b'{"tunnel": {}}', content_type="application/json")

    assert resp.status_code == 502
    assert resp.get_json()["ok"] is False
    assert not os.path.exists(captured["data_dir"])


def test_empty_body_is_rejected_without_running_cli(client, shared_token, monkeypatch):
    monkeypatch.setattr(main.subprocess, "run", _forbid_run())

    resp = client.post("/unregister", data=b"", content_type="application/json")

    assert resp.status_code == 400
    assert resp.get_json()["ok"] is False


def test_malformed_body_is_rejected_without_running_cli(client, shared_token, monkeypatch):
    monkeypatch.setattr(main.subprocess, "run", _forbid_run())

    resp = client.post("/unregister", data=b"not json", content_type="application/json")

    assert resp.status_code == 400
    assert resp.get_json()["ok"] is False


def test_each_request_uses_its_own_scratch_dir(client, shared_token, monkeypatch):
    dirs = []

    def fake_run(argv, **kwargs):
        dirs.append(kwargs["env"]["VSCODE_CLI_DATA_DIR"])
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(main.subprocess, "run", fake_run)

    body = b'{"tunnel": {}}'
    client.post("/unregister", data=body, content_type="application/json")
    client.post("/unregister", data=body, content_type="application/json")

    assert dirs[0] != dirs[1]
    assert not os.path.exists(dirs[0])
    assert not os.path.exists(dirs[1])


def test_healthz(client):
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "ok"}
