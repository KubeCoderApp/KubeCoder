"""FastAPI application factory for the bot.

Phase 0 skeleton: liveness + readiness only. The real BotFather-style menu, the surface-②
callback sink (`POST /callbacks`), and reconciliation via `GET /environments` land in
Phase 4.
"""

from __future__ import annotations

from fastapi import FastAPI


def create_app() -> FastAPI:
    app = FastAPI(title="KubeCoder bot")

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz() -> dict[str, str]:
        return {"status": "ok"}

    return app
