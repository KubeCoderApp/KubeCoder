"""FastAPI application factory for the worker (surface ③).

Phase 0 skeleton: liveness + readiness only. The real setup sequence (github auth,
setup hooks, render CLAUDE.md + SessionStart hook + launch/resume Claude in tmux, the
shared-identity code-tunnel) and the per-env bearer-token auth land in Phase 2. NOTE:
the controller now clones the repos, so the worker does not clone.
"""

from __future__ import annotations

from fastapi import FastAPI


def create_app() -> FastAPI:
    app = FastAPI(title="KubeCoder worker")

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz() -> dict[str, str]:
        # Skeleton. Real readiness gates on the worker setup steps (Phase 2).
        return {"status": "ok"}

    return app
