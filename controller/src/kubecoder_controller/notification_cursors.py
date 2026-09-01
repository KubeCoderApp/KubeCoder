"""Surface ①'s per-client notification cursor on the ZFS share (slice 182).

The fleet stream's notification channel is replayable, and the position each client has been
delivered to is the **controller's** to keep, not the client's — a client-supplied position was
offered and refused. It is one small file beside the repo MRU, the share's idiom for durable state
too small for a database (D046/D061, :mod:`~kubecoder_controller.metadata`)::

    <zfs>/system/notification-cursors.json   # {"cursors": {"<client-name>": <last-delivered id>}}

The key is the client principal's stable ``name``
(:class:`~kubecoder_controller.auth.ClientPrincipal`): it lives in the registry record rather than
in the credential, so re-issuing a client's credential leaves its position untouched.

**Every read degrades to "no cursor"** — absent file, unreadable file, garbage bytes, a non-integer
entry. A connect is never refused over the cursor: a client without a usable position starts at the
head of the log (``fleet_stream.py``), which is also what a brand-new client gets. A file that is
*there* and yielded no cursor map says so in the log (slice 190): the degrade is a fault, not the
empty share an absent file is, and ``record``'s next read-modify-write replaces the file from the
map it read as empty.
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any

from .config import SYSTEM_SUBDIR

logger = logging.getLogger(__name__)

CURSORS_FILENAME = "notification-cursors.json"

# What an unreadable file costs. Every client is one file, so a fault here is fleet-wide: each
# reconnecting client replays from the head of the log, and the first `record` after it writes the
# empty map plus its own position over whatever the file held.
UNREADABLE_CURSORS_CONSEQUENCE = (
    "every client reads as having no delivered position, so each replays the notification log from "
    "its head, and the next recorded cursor replaces the file"
)


class NotificationCursorStore:
    """Reads and writes the notification cursors of every named client, on the mounted share."""

    def __init__(self, zfs_root: Path) -> None:
        self._root = zfs_root
        # ONE shared file holding every client's position, so one lock: `record` is a
        # read-modify-write over the whole map, and two clients advancing at once would otherwise
        # lose one of the two updates.
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._root / SYSTEM_SUBDIR / CURSORS_FILENAME

    def read(self, client: str) -> int | None:
        """The last notification id ``client`` was delivered, or ``None`` when the share holds no
        usable position for it."""
        value = self._read_all().get(client)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    def record(self, client: str, cursor: int) -> None:
        """Record that ``client`` has been sent everything up to and including ``cursor``."""
        with self._lock:
            cursors = self._read_all()
            cursors[client] = cursor
            path = self.path
            path.parent.mkdir(parents=True, exist_ok=True)
            # tmp + rename, like every other write on the share: a concurrent reader sees the old
            # file or the new one, never a partial one.
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps({"cursors": cursors}, indent=2) + "\n", encoding="utf-8")
            tmp.replace(path)

    def _read_all(self) -> dict[str, Any]:
        """Every client's position. Empty for an **absent** file — a share nobody has been
        delivered from yet, and silent — and empty-and-logged when the file is there and no cursor
        map came out of it."""
        path = self.path
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, UnicodeDecodeError):
            logger.error(
                "%s is present and could not be read: %s",
                path,
                UNREADABLE_CURSORS_CONSEQUENCE,
                exc_info=True,
            )
            return {}
        cursors = data.get("cursors") if isinstance(data, dict) else None
        if not isinstance(cursors, dict):
            logger.error("%s holds no cursor map: %s", path, UNREADABLE_CURSORS_CONSEQUENCE)
            return {}
        return dict(cursors)
