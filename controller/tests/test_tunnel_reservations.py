"""Tunnel-reservation reclaim (slice 105): the R2 reaper + orphan sweep, the R4 recycle / §10b
degrade decision, the confirmation-gated reclaim, and the sidecar client's response mapping — all
over a temp ZFS tree, a recording sidecar stub, and an injected clock (no cluster, no network).
The start/delete funnel wiring is pinned in ``test_environment_service.py``."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from kubecoder_contracts import IssueSeverity
from kubecoder_controller.config import ControllerConfig
from kubecoder_controller.metadata import EnvOp, MetadataStore, new_metadata
from kubecoder_controller.storage import StorageManager
from kubecoder_controller.tunnel_reservations import (
    CODE_TUNNEL_RELPATH,
    RECLAIM_DELAY,
    SIDECAR_UNREGISTER_URL,
    ReclaimSidecarClient,
    TunnelReservationLoop,
    TunnelReservationService,
)

from .conftest import SAMPLE_CONFIG, RecordingReclaimClient, storage_aligned_config

NOW = datetime(2026, 7, 22, 12, 0, tzinfo=UTC)
REPO = "pvginkel/DesignAssistant"
PAYLOAD = b'{"tunnel": "kubecoder-abc"}'
PAST_DELAY = NOW - timedelta(seconds=RECLAIM_DELAY + 1)


def _service(
    tmp_path: Path,
    client: RecordingReclaimClient | None = None,
    *,
    tunnel_enabled: bool = True,
    max_tunnels: int = 10,
) -> tuple[MetadataStore, TunnelReservationService, RecordingReclaimClient]:
    # `tunnel_enabled` defaults to True — a deployment that composes tunnels, which is the only
    # deployment with reservations to recycle (slice 171). The reaper and the sweep run whatever
    # the switch says, so only the R4 tests care.
    config = storage_aligned_config(ControllerConfig.model_validate(SAMPLE_CONFIG), tmp_path)
    meta = MetadataStore(tmp_path)
    client = client or RecordingReclaimClient()
    service = TunnelReservationService(
        meta,
        StorageManager(config),
        client,
        tunnel_enabled=tunnel_enabled,
        max_tunnels=max_tunnels,
        clock=lambda: NOW,
    )
    return meta, service, client


def _holder(
    meta: MetadataStore,
    service: TunnelReservationService,
    env_id: str,
    *,
    op: EnvOp,
    op_set_at: datetime | None = None,
    payload: bytes = PAYLOAD,
) -> Path:
    """An env holding a reservation: metadata (op + explicit op_set_at) plus the persisted
    ``code_tunnel.json`` a tunnel-running pod left in its ``.vscode-cli-data`` overlay."""
    record = new_metadata(env_id, REPO, op)
    if op_set_at is not None:
        record = record.model_copy(update={"op_set_at": op_set_at})
    meta.write(record)
    path = service.reservation_path(env_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def _orphan_reservation(tmp_path: Path, payload: bytes = PAYLOAD) -> Path:
    """A reservation file in a metadata-less env dir — the leaked remnant the sweep drains."""
    path = tmp_path / "pvginkel-gone" / "envs" / "aaaaaa" / CODE_TUNNEL_RELPATH
    path.parent.mkdir(parents=True)
    path.write_bytes(payload)
    return path


# --- R2: the delayed delete -------------------------------------------------------------


def test_reaper_reclaims_a_stopped_env_past_the_delay(tmp_path: Path) -> None:
    meta, service, client = _service(tmp_path)
    path = _holder(meta, service, "pvginkel-enva-aaaaaa", op=EnvOp.stop, op_set_at=PAST_DELAY)

    service.run_reaper_pass()

    assert client.calls == [PAYLOAD]  # the sidecar was handed the persisted identity...
    assert not path.exists()  # ...and only on its confirmation was the file deleted (slot freed)


def test_reaper_keeps_a_stopped_env_inside_the_window(tmp_path: Path) -> None:
    meta, service, client = _service(tmp_path)
    path = _holder(
        meta,
        service,
        "pvginkel-enva-aaaaaa",
        op=EnvOp.stop,
        op_set_at=NOW - timedelta(seconds=RECLAIM_DELAY - 1),
    )

    service.run_reaper_pass()

    assert client.calls == [] and path.exists()  # the restart-friendly linger window


def test_reaper_skips_a_restarted_env(tmp_path: Path) -> None:
    # R3: `start` re-stamps op (=start) + op_set_at, so a restarted env no longer matches the
    # reaper's ``op == stop`` predicate — the "timer" is cancelled by the predicate, not machinery.
    meta, service, client = _service(tmp_path)
    path = _holder(
        meta,
        service,
        "pvginkel-enva-aaaaaa",
        op=EnvOp.start,
        op_set_at=NOW - timedelta(hours=6),
    )

    service.run_reaper_pass()

    assert client.calls == [] and path.exists()


def test_unconfirmed_unregister_leaves_the_file(tmp_path: Path) -> None:
    meta, service, client = _service(tmp_path, RecordingReclaimClient(ok=False))
    path = _holder(meta, service, "pvginkel-enva-aaaaaa", op=EnvOp.stop, op_set_at=PAST_DELAY)

    service.run_reaper_pass()

    assert client.calls == [PAYLOAD]
    assert path.exists()  # never delete a file the sidecar did not confirm unregistered


def test_reaper_is_fault_isolated_per_env(tmp_path: Path) -> None:
    class FlakyReclaim(RecordingReclaimClient):
        def unregister(self, code_tunnel: bytes) -> bool:
            if code_tunnel == b'{"boom": 1}':
                raise RuntimeError("sidecar boom")
            return super().unregister(code_tunnel)

    meta, service, client = _service(tmp_path, FlakyReclaim())
    # Sorted enumeration visits the raising env FIRST, proving the pass continues past it.
    boom = _holder(
        meta,
        service,
        "pvginkel-aboom-aaaaaa",
        op=EnvOp.stop,
        op_set_at=PAST_DELAY,
        payload=b'{"boom": 1}',
    )
    ok = _holder(meta, service, "pvginkel-zok-bbbbbb", op=EnvOp.stop, op_set_at=PAST_DELAY)

    service.run_reaper_pass()

    assert client.calls == [PAYLOAD]  # the later env was still reclaimed
    assert boom.exists() and not ok.exists()


# --- the orphan sweep -------------------------------------------------------------------


def test_reaper_sweeps_an_orphan_reservation(tmp_path: Path) -> None:
    # A code_tunnel.json with no metadata.json left beside it has no owner to ever free its slot:
    # the sweep unregisters it (no age gate — the stuck-env folder sweep would otherwise remove the
    # remnant, and with it the only copy of the identity).
    _meta, service, client = _service(tmp_path)
    orphan = _orphan_reservation(tmp_path)

    service.run_reaper_pass()

    assert client.calls == [PAYLOAD] and not orphan.exists()


# --- R4: recycle on start + §10b ---------------------------------------------------------


def test_recycle_noop_below_the_cap(tmp_path: Path) -> None:
    meta, service, client = _service(tmp_path, max_tunnels=10)
    held = _holder(meta, service, "pvginkel-held-aaaaaa", op=EnvOp.stop)
    meta.write(new_metadata("pvginkel-new-bbbbbb", REPO, EnvOp.start))

    assert service.recycle_for_start("pvginkel-new-bbbbbb") is None

    assert client.calls == [] and held.exists()  # a free slot exists — nothing reclaimed


def test_recycle_picks_the_oldest_stopped_holder_at_the_cap(tmp_path: Path) -> None:
    meta, service, client = _service(tmp_path, max_tunnels=2)
    older = _holder(
        meta,
        service,
        "pvginkel-older-aaaaaa",
        op=EnvOp.stop,
        op_set_at=NOW - timedelta(hours=2),
        payload=b'{"id": "older"}',
    )
    newer = _holder(
        meta,
        service,
        "pvginkel-newer-bbbbbb",
        op=EnvOp.stop,
        op_set_at=NOW - timedelta(hours=1),
        payload=b'{"id": "newer"}',
    )
    meta.write(new_metadata("pvginkel-new-cccccc", REPO, EnvOp.start))  # the starter, post-stamp

    assert service.recycle_for_start("pvginkel-new-cccccc") is None

    assert client.calls == [b'{"id": "older"}']  # "deleted longest ago" wins
    assert not older.exists() and newer.exists()


def test_recycle_never_touches_a_live_envs_reservation(tmp_path: Path) -> None:
    # §10b: at the cap with every reservation held by a non-stopped env there is nothing to
    # recycle — the decision degrades to a warning issue, and no live env loses its slot.
    meta, service, client = _service(tmp_path, max_tunnels=1)
    held = _holder(meta, service, "pvginkel-live-aaaaaa", op=EnvOp.start)
    meta.write(new_metadata("pvginkel-new-bbbbbb", REPO, EnvOp.start))

    warning = service.recycle_for_start("pvginkel-new-bbbbbb")

    assert warning is not None and warning.severity is IssueSeverity.warning
    assert warning.title == "no code-tunnel slot is available"
    assert client.calls == [] and held.exists()


def test_recycle_claims_nothing_where_the_deployment_composes_no_tunnel(tmp_path: Path) -> None:
    # Slice 171: with `controllerConfig.codeTunnel.enabled` false the env is composed with no
    # tunnel block, so it registers no tunnel and needs no slot — at the cap, with every
    # reservation held by a live env, the start neither recycles nor degrades.
    meta, service, client = _service(tmp_path, tunnel_enabled=False, max_tunnels=1)
    held = _holder(meta, service, "pvginkel-live-aaaaaa", op=EnvOp.start)
    meta.write(new_metadata("pvginkel-new-bbbbbb", REPO, EnvOp.start))

    assert service.recycle_for_start("pvginkel-new-bbbbbb") is None

    assert client.calls == [] and held.exists()


def test_the_reaper_reclaims_a_stopped_env_with_the_tunnel_switched_off(tmp_path: Path) -> None:
    # Slice 171: turning the deployment switch off strands the reservations envs took while it was
    # on. The reaper is what frees them (the operator's ruling: no cut-over cleanup), so it runs on
    # the same R2 window whatever the switch says.
    meta, service, client = _service(tmp_path, tunnel_enabled=False)
    held = _holder(meta, service, "pvginkel-old-aaaaaa", op=EnvOp.stop, op_set_at=PAST_DELAY)

    service.run_reaper_pass()

    assert client.calls == [PAYLOAD] and not held.exists()


def test_recycle_skips_an_env_holding_its_own_reservation(tmp_path: Path) -> None:
    # A restart at the cap: the env's persisted identity IS its slot (identity reuse), so no
    # recycle and no degrade even though the ledger is full.
    meta, service, client = _service(tmp_path, max_tunnels=1)
    own = _holder(meta, service, "pvginkel-mine-aaaaaa", op=EnvOp.start)

    assert service.recycle_for_start("pvginkel-mine-aaaaaa") is None

    assert client.calls == [] and own.exists()


def test_ledger_counts_orphans(tmp_path: Path) -> None:
    # A leaked file still pins an account slot: with the cap at 1 and only a metadata-less
    # reservation on the share, a newcomer finds no free slot (and nothing stopped to recycle) —
    # the degrade warning, not an over-counted free slot.
    meta, service, client = _service(tmp_path, max_tunnels=1)
    _orphan_reservation(tmp_path)
    meta.write(new_metadata("pvginkel-new-bbbbbb", REPO, EnvOp.start))

    assert service.recycle_for_start("pvginkel-new-bbbbbb") is not None
    assert client.calls == []


# --- the sidecar client -----------------------------------------------------------------


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> ReclaimSidecarClient:
    return ReclaimSidecarClient(httpx.Client(transport=httpx.MockTransport(handler)))


def test_client_posts_the_raw_bytes_and_maps_ok_true() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    assert _client(handler).unregister(PAYLOAD) is True
    (request,) = seen
    assert str(request.url) == SIDECAR_UNREGISTER_URL
    assert request.content == PAYLOAD  # the file's raw bytes, not re-encoded
    assert request.headers["content-type"] == "application/json"


def test_client_maps_every_non_confirmation_to_false() -> None:
    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    assert _client(lambda _r: httpx.Response(200, json={"ok": False})).unregister(PAYLOAD) is False
    assert (
        _client(lambda _r: httpx.Response(502, json={"ok": False, "detail": "exit 1"})).unregister(
            PAYLOAD
        )
        is False
    )
    assert _client(lambda _r: httpx.Response(200, text="not json")).unregister(PAYLOAD) is False
    assert _client(refused).unregister(PAYLOAD) is False


# --- the loop ----------------------------------------------------------------------------


def test_loop_tick_runs_the_pass_and_stop_halts(tmp_path: Path) -> None:
    # The stuck-env-loop shape: a directly-callable _tick_once for deterministic tests; start()/
    # stop() manage the daemon.
    meta, service, _client_ = _service(tmp_path)
    path = _holder(meta, service, "pvginkel-enva-aaaaaa", op=EnvOp.stop, op_set_at=PAST_DELAY)
    loop = TunnelReservationLoop(service, tick=0.01)

    loop._tick_once()
    assert not path.exists()

    loop.start()
    loop.stop()
    assert loop._stop.is_set()


def test_loop_tick_survives_a_raising_pass(tmp_path: Path) -> None:
    _meta, service, _client_ = _service(tmp_path)

    def boom() -> None:
        raise RuntimeError("pass boom")

    service.run_reaper_pass = boom  # type: ignore[method-assign]
    TunnelReservationLoop(service)._tick_once()  # must not raise
