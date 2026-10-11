import pytest

from kubecoder_tunnel_reclaim import main


@pytest.fixture
def shared_token(tmp_path, monkeypatch):
    """Point the sidecar at a stand-in read-only shared token for the test."""
    token = tmp_path / "token.json"
    token.write_text('{"account": "shared-login"}')
    monkeypatch.setattr(main, "SHARED_TOKEN_PATH", str(token))
    return token


@pytest.fixture
def client():
    return main.app.test_client()
