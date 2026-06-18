"""Entrypoint: load the per-env input, kick off setup in the background, and serve the
control API on the private control port (surface ③) — holding the pod open.
"""

from __future__ import annotations

import logging
import threading

import uvicorn

from .app import create_app
from .context import build_context
from .input import load_settings
from .setup import build_steps
from .status import StatusWriter
from .steps import SetupState, run_setup

logger = logging.getLogger(__name__)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    settings = load_settings()
    context = build_context(settings)
    steps = build_steps(context)
    context.setup_state = SetupState([step.name for step in steps])

    app = create_app(context)

    # Setup shells out to git/tmux/the VS Code CLI; run it off the event loop so the API
    # (and the /readyz progress it reports) stays responsive while bring-up proceeds.
    threading.Thread(
        target=run_setup,
        args=(steps, context.setup_state),
        name="setup",
        daemon=True,
    ).start()

    # Keep the ZFS status file current for the controller's archival reconcile (D034).
    StatusWriter(context).start()

    # No credential sync (D061): the one shared claude.ai credential lives directly in the
    # shared ZFS home (~/.claude/.credentials.json) and Claude refreshes it in place.

    logger.info("worker serving env %s on :%d", settings.env.env_id, settings.control_port)
    uvicorn.run(app, host="0.0.0.0", port=settings.control_port)


if __name__ == "__main__":
    main()
