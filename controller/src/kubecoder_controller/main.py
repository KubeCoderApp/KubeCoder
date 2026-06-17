"""Entrypoint: load + validate config (the memory-limit guard refuses a bad config),
connect to k8s, wire the runtime, and serve the controller REST API (surface ①) on :8080.

The k8s watch + cache warm-up runs from the app lifespan (app.py), so the env cache is
rebuilt before ``/readyz`` reports ready.
"""

from __future__ import annotations

import logging
import sys

import uvicorn

from .app import create_app
from .config import ConfigError, load_config, load_settings
from .context import build_context
from .k8s import K8sClient

logger = logging.getLogger(__name__)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    settings = load_settings()
    try:
        config = load_config(settings.config_path)
    except ConfigError as exc:
        # Acceptance #3: refuse to start on an invalid config (e.g. a missing memory limit).
        logger.error("controller config is invalid; refusing to start: %s", exc)
        sys.exit(1)

    k8s = K8sClient.connect(settings.namespace)
    context = build_context(settings, config, k8s)
    app = create_app(context)

    logger.info(
        "controller config loaded: %d profile(s), %d service(s), %d whitelisted namespace(s)",
        len(config.profiles),
        len(config.services),
        len(config.whitelist),
    )
    uvicorn.run(app, host="0.0.0.0", port=8080)


if __name__ == "__main__":
    main()
