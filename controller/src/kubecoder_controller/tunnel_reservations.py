"""Tunnel-reservation reclaim — the controller-owned lifecycle of VS Code tunnel slots
(slice 105, design §6/§7/§9).

An env's tunnel identity (``code_tunnel.json``) persists in its ``.vscode-cli-data`` home overlay,
so the set of persisted files across all envs **is** the authoritative ledger of the reservations
KubeCoder holds — VS Code exposes no "list my reservations" API, so the files are the only
orphan-tolerant source of truth. The controller owns all reclaim timing (B6 revises D123: the
worker no longer unregisters on shutdown); the actuator is the reclaim sidecar in the controller
pod (``POST /unregister`` on pod loopback), which is handed a file's raw bytes and runs
``code tunnel unregister`` against the shared account login.

Three reclaim behaviours, one service:

- **R2 — delayed delete** (:meth:`TunnelReservationService.run_reaper_pass`): a stopped env keeps
  its reservation for :data:`RECLAIM_DELAY`, so a restart inside the window reuses the same tunnel
  id with no client popup churn; past the window the reaper reclaims it. R3's "cancel the timer" is
  implicit — ``start`` re-stamps ``op``/``op_set_at`` (``metadata.set_op``), so a restarted env no
  longer matches ``op == stop && age >= delay`` and there is no timer to cancel.
- **the orphan sweep** (same pass): a ``code_tunnel.json`` inside a metadata-less env dir has no
  owner left to ever reclaim it — unregister it. The backstop for the residual R2 and the inline
  delete-time reclaim miss, NOT the primary drain: a killed/grace-0 env stamps ``op = stop`` and is
  R2's, and a still-live env still has metadata and is never swept.
- **R4 — recycle on start** (:meth:`TunnelReservationService.recycle_for_start`): at the cap with
  no free slot, the shut-down env with the oldest ``op_set_at`` loses its reservation to the
  newcomer — never a running env's. Nothing recyclable → the env still starts, degraded (§10b: a
  ``warning`` issue, never a refusal).

Wipe-ordering (B5) is the fourth consumer (:meth:`TunnelReservationService.reclaim_before_wipe`,
called from ``EnvironmentService`` immediately before either path that clears the env folder — a
delete's teardown and a reset's re-provision).

Reclaim is **best-effort and confirmation-gated**: a persisted ``code_tunnel.json`` is deleted only
after the sidecar confirms the unregister. Never the other way around — a deleted file with a live
reservation is an orphan the account can never shed, while a kept file with a dead reservation
costs one redundant unregister on a later pass.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

import httpx

from kubecoder_contracts import EnvIssue, IssueSeverity

from . import layout
from .metadata import EnvOp, MetadataStore
from .podcomposer import VSCODE_DATA_DIRNAME
from .storage import ENV_HOME_SUBDIR, StorageManager

logger = logging.getLogger(__name__)

# How long a stopped env keeps its tunnel reservation before the reaper reclaims it (R2) — the
# window in which a restart reuses the same tunnel id with no client popup churn. Deliberately NOT
# a controller-config field (operator ruling 2026-07-21, design §10a): the delay shapes the user
# experience, so it is a considered, baked-in default — the ``stuck_env.GRACE`` posture. Measured
# from ``op_set_at``, which every ``set_op`` re-stamps.
RECLAIM_DELAY = 600.0
# How often the periodic loop runs the pass. Module-level constant in the style of
# ``stuck_env.TICK`` — deliberately not a controller-config field.
TICK = 60.0

# The reclaim sidecar (the kube-coder-tunnel-reclaim container in the controller pod): pod-loopback
# only, no auth (§10c). Request body = one env's raw ``code_tunnel.json`` bytes; response
# ``{"ok": bool}``.
SIDECAR_UNREGISTER_URL = "http://127.0.0.1:8092/unregister"
# Outlives the sidecar's own cap on the ``code tunnel unregister`` invocation, so the sidecar's
# verdict — not this client's timeout — is what normally decides a slow unregister.
SIDECAR_TIMEOUT_SECONDS = 15.0

# The persisted tunnel identity, relative to the env dir: ``.vscode-cli-data`` is a per-env
# persistent home overlay (D096 tier), and ``code_tunnel.json`` is the CLI's tunnel-state file
# inside it — the filename is the VS Code CLI's, not ours.
CODE_TUNNEL_RELPATH = PurePosixPath(ENV_HOME_SUBDIR) / VSCODE_DATA_DIRNAME / "code_tunnel.json"


class ReclaimSidecarClient:
    """The HTTP client for the reclaim sidecar's ``POST /unregister``.

    Sync ``httpx`` — every caller runs on a plain thread (the reaper daemon, the bring-up/teardown
    pool, the off-loop request path). Answers a plain bool: ``True`` iff the sidecar confirmed the
    unregister (``200 {"ok": true}``); every other outcome — transport error, non-200,
    ``ok: false``, a garbled body — is "not confirmed", logged here so callers branch without
    re-deriving HTTP semantics. ``http`` is the test seam (an ``httpx.MockTransport`` client)."""

    def __init__(self, http: httpx.Client | None = None) -> None:
        self._http = http or httpx.Client(timeout=SIDECAR_TIMEOUT_SECONDS)

    def unregister(self, code_tunnel: bytes) -> bool:
        try:
            response = self._http.post(
                SIDECAR_UNREGISTER_URL,
                content=code_tunnel,
                headers={"Content-Type": "application/json"},
            )
        except httpx.RequestError as exc:
            logger.warning("tunnel reclaim sidecar unreachable: %s", exc)
            return False
        if response.status_code != 200:
            logger.warning(
                "tunnel reclaim sidecar answered %d: %s", response.status_code, response.text
            )
            return False
        try:
            body = response.json()
        except ValueError:
            logger.warning("tunnel reclaim sidecar answered 200 with a non-JSON body")
            return False
        return body.get("ok") is True

    def close(self) -> None:
        self._http.close()


def _no_tunnel_slot_detail(max_tunnels: int) -> str:
    """The degrade warning's prose (§10b): the env starts normally and only its code tunnel goes
    short, so the entry says what is missing without claiming the environment is broken."""
    return (
        f"all {max_tunnels} tunnel reservations KubeCoder may hold are taken and none belongs to a "
        "shut-down environment, so no slot could be recycled for this environment's code tunnel. "
        "The environment starts normally; its code tunnel may not get a reservation until a slot "
        "frees up."
    )


class TunnelReservationService:
    """The reclaim brain over the persisted ``code_tunnel.json`` ledger (module docstring)."""

    def __init__(
        self,
        metadata_store: MetadataStore,
        storage: StorageManager,
        sidecar: ReclaimSidecarClient,
        *,
        tunnel_enabled: bool,
        max_tunnels: int,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._meta = metadata_store
        self._storage = storage
        self._sidecar = sidecar
        # ``controllerConfig.codeTunnel.enabled`` (slice 171). Gates R4 only: a deployment that
        # composes no tunnel claims no slot at start. The reaper, the orphan sweep and the
        # wipe-time reclaim run regardless — the reservations envs took while the tunnel was on
        # are exactly what they exist to free.
        self._tunnel_enabled = tunnel_enabled
        self._max_tunnels = max_tunnels
        # Wall-clock seam (injected for tests): the R2 age compare is ``clock() - op_set_at``,
        # both wall-clock datetimes on one timebase — the ``stuck_env`` shape.
        self._clock = clock

    def reservation_path(self, env_id: str) -> Path:
        """The env's persisted identity ``<env-dir>/home/.vscode-cli-data/code_tunnel.json``."""
        return self._storage.env_dir(env_id) / CODE_TUNNEL_RELPATH

    # --- the reaper pass: R2 + the orphan sweep ----------------------------------------

    def run_reaper_pass(self) -> None:
        """Reclaim every reservation held by a stopped-past-the-delay env (R2), then sweep the
        metadata-less orphans. One env's failure never aborts the tick."""
        now = self._clock()
        for env_id in self._meta.list_env_ids():
            try:
                self._reap_one(env_id, now)
            except Exception:  # noqa: BLE001 — one env's failure must not abort the pass
                logger.exception("tunnel reservation reap failed for env %s", env_id)
        self._sweep_orphans()

    def _reap_one(self, env_id: str, now: datetime) -> None:
        meta = self._meta.read(env_id)
        if meta is None or meta.op != EnvOp.stop:
            # Not stopped: a live/bring-up env keeps its reservation, and an ``op=delete`` env's
            # reclaim happens inline in its teardown (B5). A restarted env lands here too —
            # ``start`` re-stamped its op — which IS R3's timer-cancel: nothing else to implement.
            return
        if (now - meta.op_set_at).total_seconds() < RECLAIM_DELAY:
            return  # stopped, but inside the linger window — the restart-friendly reservation
        path = self.reservation_path(env_id)
        if path.is_file():
            self._reclaim(env_id, path)

    def _sweep_orphans(self) -> None:
        """Reclaim any reservation left in a metadata-less env dir — a remnant whose env can never
        be started, stopped, or deleted again, so no other path will ever free its slot. Runs
        with no age gate: the stuck-env pass's orphan-*folder* sweep removes such a remnant once
        it is past the stuck-env grace, and this file must be reclaimed before that removal
        deletes its only copy of the identity (the lifespan orders the two startup kicks
        accordingly)."""
        for env_dir in self._meta.orphan_env_dirs():
            try:
                path = env_dir / CODE_TUNNEL_RELPATH
                if path.is_file():
                    self._reclaim(layout.env_id_from_env_path(env_dir), path)
            except Exception:  # noqa: BLE001 — one folder's failure never aborts the sweep
                logger.exception("tunnel reservation sweep failed for %s", env_dir)

    # --- R4 + §10b: the start-funnel hook ----------------------------------------------

    def recycle_for_start(self, env_id: str) -> EnvIssue | None:
        """Make room for ``env_id``'s tunnel at start (R4). Returns ``None`` when the env needs no
        slot or one was freed, else the §10b degrade warning for the bring-up to record — the
        caller appends it AFTER the attempt's own issue-list clear, or the clear would erase it.

        Only shut-down (``op == stop``) envs are candidates — never a live env's reservation. The
        caller runs after its own ``set_op(start)``, so the starting env cannot pick itself."""
        if not self._tunnel_enabled:
            # The env is composed with no ``codeTunnel`` block, so it registers no tunnel and needs
            # no slot: nothing is recycled and no §10b degrade is recorded for a tunnel the
            # environment was never going to get.
            return None
        if self.reservation_path(env_id).is_file():
            # A restart: the env's persisted identity is reused (design §4), so it already holds
            # its slot and the cap needs no headroom for it.
            return None
        if self._count_ledger() < self._max_tunnels:
            return None  # a free slot exists
        candidate = self._oldest_stopped_reservation()
        if candidate is not None:
            candidate_id, path, stopped_at = candidate
            logger.info(
                "env %s needs a tunnel slot at the cap (%d): recycling env %s's reservation "
                "(stopped since %s)",
                env_id,
                self._max_tunnels,
                candidate_id,
                stopped_at,
            )
            # Best-effort like every reclaim: an unconfirmed unregister leaves the file (and the
            # slot) for a later pass; the newcomer's registration is then up to the account's real
            # headroom, which the cap never claims to know (§7).
            self._reclaim(candidate_id, path)
            return None
        # §10b — degrade, never refuse: the env starts normally; only its code tunnel goes short.
        logger.warning(
            "env %s: all %d tunnel reservations are taken and none belongs to a shut-down "
            "environment — nothing to recycle; the environment starts without a slot",
            env_id,
            self._max_tunnels,
        )
        return EnvIssue(
            severity=IssueSeverity.warning,
            title="no code-tunnel slot is available",
            detail=_no_tunnel_slot_detail(self._max_tunnels),
            time=self._clock(),
        )

    # --- B5: the wipe-ordering reclaim -------------------------------------------------

    def reclaim_before_wipe(self, env_id: str) -> bool:
        """Force-reclaim ``env_id``'s reservation ahead of the env-folder wipe (B5). Returns
        ``False`` only when a present reservation could not be confirmed unregistered — the one
        reclaim miss no later pass can repair (the identity file is about to be wiped), so the
        caller logs it loud and proceeds. A missing file is success: nothing to reclaim."""
        path = self.reservation_path(env_id)
        if not path.is_file():
            return True
        return self._reclaim(env_id, path)

    # --- internals ----------------------------------------------------------------------

    def _count_ledger(self) -> int:
        """How many reservations KubeCoder currently holds: every persisted ``code_tunnel.json``,
        the metadata-less orphan dirs INCLUDED — a leaked file still pins a slot on the account, so
        skipping orphans would over-count free slots. ``list_env_ids`` and ``orphan_env_dirs``
        partition the env dirs by ``metadata.json`` presence, so nothing is counted twice."""
        count = sum(
            1 for env_id in self._meta.list_env_ids() if self.reservation_path(env_id).is_file()
        )
        count += sum(
            1
            for env_dir in self._meta.orphan_env_dirs()
            if (env_dir / CODE_TUNNEL_RELPATH).is_file()
        )
        return count

    def _oldest_stopped_reservation(self) -> tuple[str, Path, datetime] | None:
        """The R4 candidate: the ``op == stop`` env with the oldest ``op_set_at`` that still holds
        a reservation. ``op_set_at`` is re-stamped under the env lock on every ``set_op`` (no two
        successive recordings share a timestamp), so it is a durable per-env total order; a
        cross-env tie is an accepted coin-flip (the first-seen env wins), not a blocker."""
        best: tuple[datetime, str, Path] | None = None
        for env_id in self._meta.list_env_ids():
            meta = self._meta.read(env_id)
            if meta is None or meta.op != EnvOp.stop:
                continue
            path = self.reservation_path(env_id)
            if not path.is_file():
                continue
            if best is None or meta.op_set_at < best[0]:
                best = (meta.op_set_at, env_id, path)
        if best is None:
            return None
        return best[1], best[2], best[0]

    def _reclaim(self, env_id: str, path: Path) -> bool:
        """Unregister ``env_id``'s reservation via the sidecar and — only on confirmed success —
        delete the persisted ``code_tunnel.json``, freeing the slot in the ledger."""
        try:
            payload = path.read_bytes()
        except FileNotFoundError:
            return True  # raced a teardown's wipe — nothing left to reclaim
        if not self._sidecar.unregister(payload):
            # The client already logged the failure; the file (and the slot) stays for a later
            # pass — never delete a file the sidecar did not confirm unregistered.
            return False
        path.unlink(missing_ok=True)
        logger.info("env %s: tunnel reservation reclaimed", env_id)
        return True


class TunnelReservationLoop:
    """Periodic daemon running :meth:`TunnelReservationService.run_reaper_pass` (the stuck-env-loop
    shape): a ``_stop`` Event, a daemon thread, a ``_stop.wait(tick)`` loop, and a
    directly-callable ``_tick_once`` for deterministic tests. A one-shot startup kick is wired in
    the app lifespan."""

    def __init__(self, service: TunnelReservationService, *, tick: float = TICK) -> None:
        self._service = service
        self._tick = tick
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        logger.info(
            "tunnel reservation loop starting (tick=%.0fs, delay=%.0fs)", self._tick, RECLAIM_DELAY
        )
        self._thread = threading.Thread(target=self._loop, name="tunnel-reservations", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        logger.info("tunnel reservation loop stopping")
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self._tick):
            self._tick_once()

    def _tick_once(self) -> None:
        try:
            self._service.run_reaper_pass()
        except Exception:  # noqa: BLE001 — a pass failure must never kill the loop
            logger.exception("tunnel reservation pass raised")
