"""Entrypoint: serve the worker control API on the private control port (surface ③)."""

from __future__ import annotations

import uvicorn

from .app import create_app

app = create_app()


def main() -> None:
    # Private control port (not in the env LB Service). Real value comes from
    # KUBECODER_CONTROL_PORT in Phase 2.
    uvicorn.run(app, host="0.0.0.0", port=9000)


if __name__ == "__main__":
    main()
