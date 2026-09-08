"""The one wait budget every blocking tool on this surface shares.

Two families hold a call open rather than answering at once: the five environment tools carrying
①'s `wait=ready|settled` (slice 216) and `get_session_response`'s turn long-poll. Both take a
budget in milliseconds, both answer an expiry with the current state instead of an error, so both
take their numbers from here — one budget a fleet driver learns once.

The cap is ①'s own `MAX_WAIT_MS` (`controller/src/kubecoder_controller/env_wait.py`), so the
adapter never sends a `waitMs` the controller would have to clamp, and it sits under the call
timeout the fleetAdmin registration carries, so a held call is answered rather than aborted by the
MCP client. An over-long ask is **clamped, never refused**: a wrong number costs a caller a
snapshot, not a rejection.
"""

from __future__ import annotations

WAIT_MS_DEFAULT = 900_000  # 15 minutes
WAIT_MS_MAX = 3_600_000  # 60 minutes — ①'s own ceiling


def clamp_wait_ms(wait_ms: int) -> int:
    return min(wait_ms, WAIT_MS_MAX)
