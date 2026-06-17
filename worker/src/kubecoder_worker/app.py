"""FastAPI application factory for the worker control API (surface ③).

Wires the routes against a :class:`~kubecoder_worker.context.WorkerContext`:
- ``/healthz`` / ``/readyz`` are unauthenticated (k8s probes); ``/readyz`` is the
  load-bearing env-ready signal and is 503 until setup completes.
- ``/status`` and the capability endpoints require the per-env bearer token.
See KubeCoderSpecs/api/worker-api.md.
"""

from __future__ import annotations

from fastapi import Depends, FastAPI, Response

from kubecoder_contracts import (
    ClaudeCodeStatus,
    ProblemType,
    ReadyzReport,
    TunnelStatus,
    WorkerStatus,
)

from .auth import make_token_dependency
from .context import WorkerContext
from .errors import ProblemException, problem_exception_handler


def create_app(context: WorkerContext) -> FastAPI:
    app = FastAPI(title="KubeCoder worker")
    app.add_exception_handler(ProblemException, problem_exception_handler)
    require_token = make_token_dependency(context.settings.control_token)

    def _setup_report() -> ReadyzReport:
        state = context.setup_state
        if state is None:  # not yet wired (should not happen once serving)
            return ReadyzReport(ready=False, phase="setting-up", steps=[])
        return state.snapshot()

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", response_model=ReadyzReport)
    def readyz(response: Response) -> ReadyzReport:
        report = _setup_report()
        if not report.ready:
            response.status_code = 503
        return report

    @app.get("/status", response_model=WorkerStatus, dependencies=[Depends(require_token)])
    def status() -> WorkerStatus:
        return WorkerStatus(
            env_id=context.settings.env.env_id,
            phase=_setup_report().phase,
            claude_code=context.claude_code.status(),
            code_tunnel=context.code_tunnel.status(),
        )

    @app.get(
        "/capabilities/claude-code",
        response_model=ClaudeCodeStatus,
        dependencies=[Depends(require_token)],
    )
    def claude_code_status() -> ClaudeCodeStatus:
        return context.claude_code.status()

    def _require_tunnel_enabled() -> None:
        if not context.code_tunnel.enabled:
            raise ProblemException(
                409,
                ProblemType.capability_unavailable,
                "code-tunnel is not enabled for this environment",
            )

    @app.get(
        "/capabilities/code-tunnel",
        response_model=TunnelStatus,
        dependencies=[Depends(require_token)],
    )
    def code_tunnel_status() -> TunnelStatus:
        _require_tunnel_enabled()
        return context.code_tunnel.status()

    @app.post(
        "/capabilities/code-tunnel/start",
        response_model=TunnelStatus,
        dependencies=[Depends(require_token)],
    )
    def code_tunnel_start() -> TunnelStatus:
        _require_tunnel_enabled()
        return context.code_tunnel.start()

    @app.post(
        "/capabilities/code-tunnel/stop",
        status_code=204,
        dependencies=[Depends(require_token)],
    )
    def code_tunnel_stop() -> Response:
        _require_tunnel_enabled()
        context.code_tunnel.stop()
        return Response(status_code=204)

    return app
