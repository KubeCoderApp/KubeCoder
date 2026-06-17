"""FastAPI application factory for the controller.

Phase 0 skeleton: liveness + readiness only. The real surface ① (environments, repos,
tunnel, profiles, capacity), the k8s watch, pod composition, ESO projection, admission
gate, history archival, and event emission land in Phase 3.
"""

from __future__ import annotations

from fastapi import FastAPI


def create_app() -> FastAPI:
    app = FastAPI(title="KubeCoder controller")

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz() -> dict[str, str]:
        # Skeleton. Real readiness (config loaded + memory-limit assertion, k8s API
        # reachable, env cache rebuilt, watch alive) is wired in Phase 3.
        return {"status": "ok"}

    return app
