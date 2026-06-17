"""Entrypoint: serve the controller on the API port (surface ①)."""

from __future__ import annotations

import uvicorn

from .app import create_app

app = create_app()


def main() -> None:
    uvicorn.run(app, host="0.0.0.0", port=8080)


if __name__ == "__main__":
    main()
