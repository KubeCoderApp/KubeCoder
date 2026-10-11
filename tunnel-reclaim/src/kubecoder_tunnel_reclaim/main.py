import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile

from flask import Flask, jsonify, request
from flask.logging import default_handler
from waitress import serve

app = Flask(__name__)
app.logger.setLevel(logging.INFO)
app.logger.removeHandler(default_handler)

# Pod-loopback only; 8092 is free (controller 8080 / manual 8081 / ingress 8090 are taken).
PORT = int(os.environ.get("PORT", "8092"))

# The shared account login, mounted read-only by the chart. No per-env mounts: every env's
# code_tunnel.json arrives in the POST body.
SHARED_TOKEN_PATH = os.environ.get("SHARED_TOKEN_PATH", "/vscode-cli-shared/token.json")

# `code tunnel unregister` has no --name target — it acts on the data dir's code_tunnel.json.
UNREGISTER_ARGV = ["code", "tunnel", "unregister"]

# Bound the CLI so a hung unregister cannot wedge the controller's reaper.
UNREGISTER_TIMEOUT_SECONDS = float(os.environ.get("UNREGISTER_TIMEOUT_SECONDS", "10"))


def _tunnel_env(data_dir):
    env = dict(os.environ)
    env["VSCODE_CLI_DATA_DIR"] = data_dir
    # The worker's tunnelEnv: file keychain, unencrypted.
    env["VSCODE_CLI_USE_FILE_KEYCHAIN"] = "1"
    env["VSCODE_CLI_DISABLE_KEYCHAIN_ENCRYPT"] = "1"
    return env


def _assemble_data_dir(scratch, code_tunnel_bytes):
    with open(os.path.join(scratch, "code_tunnel.json"), "wb") as f:
        f.write(code_tunnel_bytes)
    # The mount is read-only; copy the token so the CLI's file keychain can rewrite it in place.
    shutil.copyfile(SHARED_TOKEN_PATH, os.path.join(scratch, "token.json"))


def _run_code_unregister(data_dir):
    return subprocess.run(
        UNREGISTER_ARGV,
        env=_tunnel_env(data_dir),
        capture_output=True,
        text=True,
        timeout=UNREGISTER_TIMEOUT_SECONDS,
    )


@app.errorhandler(Exception)
def _handle_exception(e):
    app.logger.error("unhandled exception: %s", e, exc_info=True)
    return jsonify(ok=False, detail=str(e)), 500


@app.route("/healthz", methods=["GET"])
def healthz():
    return jsonify(status="ok")


@app.route("/unregister", methods=["POST"])
def unregister():
    raw = request.get_data()
    if not raw:
        return jsonify(ok=False, detail="empty request body"), 400
    try:
        json.loads(raw)
    except ValueError:
        return jsonify(ok=False, detail="request body is not valid JSON"), 400

    scratch = tempfile.mkdtemp(prefix="reclaim-")
    try:
        _assemble_data_dir(scratch, raw)
        try:
            result = _run_code_unregister(scratch)
        except subprocess.TimeoutExpired:
            app.logger.warning(
                "code tunnel unregister timed out after %ss", UNREGISTER_TIMEOUT_SECONDS
            )
            return jsonify(ok=False, detail="code tunnel unregister timed out"), 502
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            app.logger.warning("code tunnel unregister exited %d: %s", result.returncode, detail)
            return (
                jsonify(
                    ok=False,
                    detail=f"code tunnel unregister exited {result.returncode}",
                ),
                502,
            )
        return jsonify(ok=True), 200
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def main():
    # Configured here rather than at import, so importing the module (the workspace suite does)
    # leaves the root logger alone.
    logging.basicConfig(
        stream=sys.stdout,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    logging.getLogger("waitress").setLevel(logging.INFO)
    app.logger.info("listening on 127.0.0.1:%d", PORT)
    serve(app, listen=f"127.0.0.1:{PORT}")


if __name__ == "__main__":
    main()
