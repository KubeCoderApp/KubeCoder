"""The wired-together controller runtime: settings + config + the k8s client, the live
cache the watch feeds, and the services the API delegates to. Built once at startup
(main.py) and shared by every request; tests construct it directly with fakes.
"""

from __future__ import annotations

from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from pathlib import Path

import httpx

from .capacity import CapacityService
from .certificate_authority import CertificateAuthority, build_certificate_authority
from .change_reconciler import ChangeReconciler
from .client_credentials import ClientCredentialStore
from .client_enrollment import PendingEnrollments
from .config import ControllerConfig, Settings
from .dead_weight import DeadWeightDetector
from .departure import DepartureDetector
from .editor import EditorService
from .env_state_stream import EnvStateHub
from .env_wait import EnvWaitService
from .environment_service import EnvironmentService
from .file_service import FileService
from .fleet_stream import FleetStreamHub
from .gitclient import GitClient
from .https_certificates import HttpsCertificateLoop, HttpsCertificateService
from .image_digests import ImageDigestResolver
from .k8s import K8sClient
from .launch_cwds import LaunchCwdService
from .live import LiveCache, WorkerStatusCache
from .metadata import MetadataStore
from .notification_cursors import NotificationCursorStore
from .notifications import STREAM_TIMEOUT, NotificationSubscriptionManager
from .own_address import OwnAddress
from .pod_alive import PodAliveObserver
from .podcomposer import PodComposer, SecretCatalog, deployment_facility_images
from .projects import ProjectService
from .prompt_run import PromptRunner
from .ready_watermark import ReadyWatermarkObserver
from .rename_service import RenameService
from .repo_cleanup_service import RepoCleanupService
from .repos import GithubRepoFetcher, RepoService
from .sessions import SessionService, open_response_stream
from .shutdown import ShutdownMark
from .ssh_identity import SshHostIdentityLoop, SshHostIdentityService, build_step_ca_client
from .standalone_run_store import StandaloneRunStore
from .standalone_runs import StandaloneRunService
from .storage import StorageManager
from .store import EnvironmentStore
from .stuck_env import StuckEnvLoop, StuckEnvService
from .timer_scheduler import TimerLoop, TimerScheduler
from .timer_store import TimerStore
from .timers import TimerService
from .tunnel import TunnelService
from .tunnel_reservations import (
    ReclaimSidecarClient,
    TunnelReservationLoop,
    TunnelReservationService,
)
from .upgrade_roll import UpgradeRollService
from .usage import CREDENTIALS_PATH, USAGE_TIMEOUT_SECONDS, UsagePoller
from .watch import WatchLoop
from .webhooks import WebhookSender
from .worker_client import WorkerClient

GITHUB_TIMEOUT_SECONDS = 15.0
WORKER_TIMEOUT_SECONDS = 15.0
BRINGUP_WORKERS = 4

# `kc project build/test/lint/setup` is the one buffered worker op that blocks for the FULL runtime
# of a user command — a cold-pod `setup` or a real `test` suite runs for minutes, far past the
# shared 15 s worker client (which would abort a still-running command as a spurious `502
# worker-unreachable`). Project commands ride a DEDICATED client with a generous read timeout; the
# worker holds the connection idle (no heartbeat, no worker-side run bound) then returns one
# buffered JSON body, so this read timeout is the only ceiling on a command's duration. connect
# stays short so a genuinely unreachable worker still fails fast → 502.
PROJECT_COMMAND_TIMEOUT = httpx.Timeout(connect=5.0, read=600.0, write=5.0, pool=5.0)


@dataclass
class ControllerContext:
    settings: Settings
    config: ControllerConfig
    k8s: K8sClient
    metadata_store: MetadataStore
    # 187 — the durable store of minted client credentials, the second half of the named-client set
    # the guard resolves a bearer against (the first is the chart-provisioned ``settings.clients``).
    # It hangs off the context rather than the frozen Settings because minting and revoking are
    # live: a record added resolves on the next request and a removed one stops, with no restart.
    client_credentials: ClientCredentialStore
    # 187 — the parked enrollment requests: process state with a TTL and a cap, never the share.
    # A request lives for minutes and a restart legitimately loses it; only the record it mints is
    # durable.
    enrollments: PendingEnrollments
    cache: LiveCache
    # Where KubeCoder itself is reached, and every link to it. One instance: the watch feeds it, and
    # the projection, the pod composer and the routes read it.
    own_address: OwnAddress
    worker_status_cache: WorkerStatusCache
    store: EnvironmentStore
    env_state_hub: EnvStateHub
    # 216 — ①'s held lifecycle calls (`wait=ready|settled`): a subscriber on the same hub the state
    # stream reads, anchored on the lifecycle service's outstanding-job count.
    env_waiter: EnvWaitService
    fleet_stream_hub: FleetStreamHub
    repo_service: RepoService
    capacity: CapacityService
    watch: WatchLoop
    pod_alive: PodAliveObserver
    ready_watermark: ReadyWatermarkObserver
    departure: DepartureDetector
    # 217 — the process's shutdown mark, armed from uvicorn's signal handler (``main.py``) and read
    # by the stuck-env pass. On the context because arming it and reading it are in different
    # modules; nothing else consults it.
    shutdown: ShutdownMark
    stuck_env: StuckEnvService
    stuck_env_loop: StuckEnvLoop
    upgrade_roll: UpgradeRollService
    repo_cleanup_service: RepoCleanupService
    # 245 — the env file surface: an env's /work straight off the share, never via the worker.
    file_service: FileService
    tunnel_reservations: TunnelReservationService
    tunnel_reservation_loop: TunnelReservationLoop
    ssh_identity: SshHostIdentityService
    ssh_identity_loop: SshHostIdentityLoop
    # KubeCoder as its own CA, or ``None`` where the deployment has an HTTPS proxy.
    certificate_authority: CertificateAuthority | None
    # What that CA makes for the environments, and the tick that keeps it right.
    https_certificates: HttpsCertificateService
    https_certificate_loop: HttpsCertificateLoop
    # 227 — the per-project timers, on the share beside the minted client credentials.
    timers: TimerService
    # 237 — runs a prompt as one headless turn in its project's first available environment; it
    # holds every run's environment claim.
    prompt_runner: PromptRunner
    # 227 — runs a due timer through the prompt runner. The loop is started behind the boot upgrade
    # roll (app.py); run-now drives the scheduler directly.
    timer_scheduler: TimerScheduler
    # 237 — runs a prompt asked for through `POST /prompt-runs`, on the same runner.
    standalone_runs: StandaloneRunService
    timer_loop: TimerLoop
    # 251 — the Claude subscription's usage, polled off the OAuth usage endpoint from the lifespan.
    usage: UsagePoller
    env_service: EnvironmentService | None = None
    # The sync httpx client behind the reclaim sidecar actuator — closed by the lifespan.
    # ``None`` in tests, whose fake reclaim client owns no connection pool.
    tunnel_reclaim_client: ReclaimSidecarClient | None = None
    # The sync httpx client behind the registry lookups (D274) — the bring-up's and the image-drift
    # read's — closed by the lifespan.
    image_digests: ImageDigestResolver | None = None
    tunnel_service: TunnelService | None = None
    editor_service: EditorService | None = None
    session_service: SessionService | None = None
    launch_cwd_service: LaunchCwdService | None = None
    project_service: ProjectService | None = None
    project_worker_http_client: httpx.AsyncClient | None = None
    rename_service: RenameService | None = None
    executor: Executor | None = None
    http_client: httpx.AsyncClient | None = None
    worker_http_client: httpx.AsyncClient | None = None
    sessions_stream_http_client: httpx.AsyncClient | None = None
    notifications: NotificationSubscriptionManager | None = None
    notifications_http_client: httpx.AsyncClient | None = None
    webhook_http_client: httpx.AsyncClient | None = None
    usage_http_client: httpx.AsyncClient | None = None

    def readiness(self) -> tuple[bool, dict[str, bool]]:
        """``/readyz`` truth: config loaded (always, since we got here), k8s reachable, the
        env cache rebuilt (the watch's initial sync), and the watch threads alive."""
        k8s_ok = True
        try:
            self.k8s.ping()
        except Exception:  # noqa: BLE001 — any failure means "not reachable right now"
            k8s_ok = False
        checks = {
            "config": True,
            "k8s": k8s_ok,
            "cacheSynced": self.watch.synced,
            "watchAlive": self.watch.is_alive(),
        }
        return all(checks.values()), checks


def build_context(
    settings: Settings, config: ControllerConfig, k8s: K8sClient
) -> ControllerContext:
    cache = LiveCache()
    own_address = OwnAddress(config, settings.external_service)
    # The single in-memory worker-status cache: written by the SSE subscriber's /status pull
    # (wired into the notification manager below) and read by the store's projection. ONE
    # instance shared by both so the projection reads exactly what the SSE path writes (D044).
    worker_status_cache = WorkerStatusCache()
    metadata_store = MetadataStore(Path(config.storage.zfs_mount_path))
    # 187 — the minted half of the named-client set, on the share beside the notification cursors.
    # Seeded with the static names so a chart value added for a name the store already holds drops
    # the shadowed record here rather than leaving the resolver two matches to arbitrate.
    client_credentials = ClientCredentialStore(metadata_store.root, settings.clients.names)
    enrollments = PendingEnrollments()
    storage = StorageManager(config)
    # 058 — the dead-weight detector (shared-repo model): injected into the store so every
    # projection derives its dead-weight warning and `cleanup_pending` from a fresh detection, and
    # reused by the cleanup service (fail-safe union).
    detector = DeadWeightDetector(metadata_store, storage, config.github.clone_host)
    store = EnvironmentStore(
        config, settings, metadata_store, cache, worker_status_cache, detector, own_address
    )

    http_client = httpx.AsyncClient(
        base_url=config.github.api_base_url, timeout=GITHUB_TIMEOUT_SECONDS
    )
    repo_service = RepoService(GithubRepoFetcher(config, settings, http_client), metadata_store)
    capacity = CapacityService(config, settings, store, k8s)

    # 164 — surface ①'s pushed env state, fed from the reconciler (the one change-detection point)
    # and reading the same projection for its connect snapshot.
    env_state_hub = EnvStateHub(store.get)
    # 182 — surface ①'s fleet-wide client stream, fed from the same reconciler: one subscription
    # carrying every env's projection, and no snapshot on connect (the client's own list is its
    # reconcile). The same subscription carries the notification channel, whose per-client position
    # is durable — hence the share, beside the repo MRU rather than in a ConfigMap (D046/D061).
    fleet_stream_hub = FleetStreamHub(NotificationCursorStore(metadata_store.root))
    # 187 — the enrollment announcement's connect seed. Assigned rather than constructed in,
    # because the pending set is composed above this hub; unwired, a reconnecting subscriber would
    # be told nothing about a request still waiting for its answer.
    fleet_stream_hub.pending_enrollments = enrollments.pending
    # 227 — the per-project timers, read off the share once here; the timezone their cron is read
    # in is the deployment's own. Composed after the fleet hub, which the service seeds with every
    # timer here and feeds every change after.
    timers = TimerService(
        TimerStore(metadata_store.root), metadata_store, fleet_stream_hub, timezone=config.timezone
    )
    reconciler = ChangeReconciler(store, env_state_hub, fleet_stream_hub)
    # 063 — a poison ``metadata.json`` is repaired at the read and the REPAIR is what pushes the
    # repaired projection: the reads that most often meet one reconcile nothing afterwards, so
    # nothing else would. Wired after the reconciler exists (the store is composed above it); the
    # testing.py composition root must stay identical.
    metadata_store.on_quarantine = reconciler.publish_repaired

    # 3b — the live create/lifecycle flow.
    executor: Executor = ThreadPoolExecutor(
        max_workers=BRINGUP_WORKERS, thread_name_prefix="env-bringup"
    )
    composer = PodComposer(
        config,
        settings.namespace,
        SecretCatalog(k8s, settings.catalog_secret_name),
        settings.deployment_id,
        settings.fleet_adapter,
        settings.node_name,
        own_address,
    )
    git = GitClient(settings.github_token, config.github.clone_host)
    # 105 — tunnel reservation reclaim: the pod-loopback sidecar actuator + the reclaim brain over
    # the persisted code_tunnel.json ledger (the reaper, the on-start recycle, the delete-time
    # reclaim). Built before the env service, which force-reclaims on delete and recycles on start.
    tunnel_reclaim_client = ReclaimSidecarClient()
    tunnel_reservations = TunnelReservationService(
        metadata_store,
        storage,
        tunnel_reclaim_client,
        tunnel_enabled=config.code_tunnel.enabled,
        max_tunnels=config.max_tunnels,
    )
    tunnel_reservation_loop = TunnelReservationLoop(tunnel_reservations)
    # 231 — the bring-up's facility-image digest lookup and its cache ConfigMap (D274).
    image_digests = ImageDigestResolver(
        config.digest_registries, deployment_facility_images(config), k8s
    )
    env_service = EnvironmentService(
        config=config,
        settings=settings,
        k8s=k8s,
        metadata_store=metadata_store,
        storage=storage,
        composer=composer,
        git=git,
        capacity=capacity,
        store=store,
        reconciler=reconciler,
        executor=executor,
        reservations=tunnel_reservations,
        image_digests=image_digests,
    )
    # 216 — the wait subscribes to the pushed-state hub and anchors on the lifecycle gate's
    # outstanding-job count; the testing.py composition root must stay identical.
    env_waiter = EnvWaitService(env_state_hub, env_service.job_pending, store.get)

    worker_http_client = httpx.AsyncClient(timeout=WORKER_TIMEOUT_SECONDS)
    worker_client = WorkerClient(worker_http_client)
    tunnel_service = TunnelService(store, cache, k8s, worker_client)
    editor_service = EditorService(store, cache, k8s, worker_client)
    # 075 — the headless response-SSE passthrough needs a DEDICATED streaming client whose read
    # timeout (STREAM_TIMEOUT, ~60s ≈ 3× the worker's 20s heartbeat) outlives a quiet-but-alive
    # turn between heartbeats — the shared 15s worker_http_client above would kill it (CT-30).
    sessions_stream_http_client = httpx.AsyncClient(timeout=STREAM_TIMEOUT)
    session_service = SessionService(
        store, cache, k8s, worker_client, open_response_stream(sessions_stream_http_client)
    )
    # 260 — the env's launch-folder list, computed off the share in every status (no worker call).
    launch_cwd_service = LaunchCwdService(config, store, cache, k8s, storage)
    # 076 — the env's project list (read off the share) and the project-command proxy that runs
    # `kc project <verb>` in the pod. The proxy is stateless like the tunnel/session proxies, but on
    # a DEDICATED worker client whose long read timeout (PROJECT_COMMAND_TIMEOUT) outlives a
    # minutes-long build/test/setup — the shared 15 s worker client would abort a still-running
    # command as a spurious 502.
    project_worker_http_client = httpx.AsyncClient(timeout=PROJECT_COMMAND_TIMEOUT)
    project_service = ProjectService(
        store,
        cache,
        k8s,
        WorkerClient(project_worker_http_client),
        storage,
        config.github.clone_host,
    )
    # 052 — the display-name rename flow: validate+persist off-thread, best-effort live push async.
    rename_service = RenameService(
        metadata_store, store, cache, k8s, worker_client, reconcile=reconciler.reconcile
    )

    # 227 / 237 — the prompt runner drives headless sessions in-process on the session service; the
    # timer scheduler and the standalone runs run through it. No run picks before the boot pass
    # over both kinds' lost runs, which the timer loop runs once the lifespan's boot upgrade roll
    # is done.
    prompt_runner = PromptRunner(
        store,
        metadata_store,
        env_service,
        env_waiter,
        session_service,
        timers.record_forced_stop,
        timers.exists,
        run_timeout=timedelta(minutes=config.timers.run_timeout_minutes),
        queue=timedelta(minutes=config.timers.queue_minutes),
    )
    timer_scheduler = TimerScheduler(timers, prompt_runner)
    # 237 — a standalone run's outcome goes to its caller's webhook, on a client of its own: each
    # attempt carries its own timeout (webhooks.py).
    webhook_http_client = httpx.AsyncClient()
    standalone_runs = StandaloneRunService(
        StandaloneRunStore(metadata_store.root), prompt_runner, WebhookSender(webhook_http_client)
    )
    timer_loop = TimerLoop(
        timer_scheduler,
        partial(prompt_runner.recover, timer_scheduler.recover, standalone_runs.recover),
    )

    # 170 — the controller-owned SSH host identity: the key on the share, the step-ca certificate
    # over it, and the surface-③ push. Built before the notification manager, whose /status re-pull
    # is the pod-start trigger for the same push; the renewal tick is the loop's.
    ssh_identity = SshHostIdentityService(
        config,
        metadata_store,
        storage,
        cache,
        worker_status_cache,
        k8s,
        worker_client,
        ca=build_step_ca_client(config, settings),
    )
    ssh_identity_loop = SshHostIdentityLoop(ssh_identity)

    # The environments' HTTPS certificates, where there is no HTTPS proxy. Built before the
    # notification manager for the host identity's reason.
    certificate_authority = build_certificate_authority(config)
    https_certificates = HttpsCertificateService(
        config,
        cache,
        worker_status_cache,
        k8s,
        worker_client,
        authority=certificate_authority,
    )
    https_certificate_loop = HttpsCertificateLoop(https_certificates)

    # 004 — the controller subscribes to each running env's worker /notifications SSE stream.
    # A dedicated streaming client (finite ~60s read, ≈3× the 20s keepalive) keeps a stalled
    # stream from hanging while not killing a healthy idle one (NOT the shared 15s client).
    notifications_http_client = httpx.AsyncClient(timeout=STREAM_TIMEOUT)
    notifications = NotificationSubscriptionManager(
        store,
        metadata_store,
        cache,
        worker_status_cache,
        k8s,
        notifications_http_client,
        worker_client,
        emit=reconciler.publish_agent_notification,
        reconcile=reconciler.reconcile,
        push_ssh_identity=ssh_identity.ensure_pushed,
        push_https_certificate=https_certificates.ensure_pushed,
    )

    # 082 — the pod-alive marker: durably records "under the current op, this env's pod was
    # observed alive". Triggered from the watch's change hook (below) and from the stuck-env pass
    # (the backfill); confirmed against the apiserver (the cache is lossy), hence the k8s client.
    pod_alive = PodAliveObserver(metadata_store, cache, k8s)
    # 184 — the last-Ready restart watermark: durably records where this env's containers' restart
    # counters stood the last time its pod was observed Ready, which is what lets a crash-loop
    # verdict be taken on a pod that HAS served. Same two observation points as the marker above,
    # and the same confirming read, for the same reason.
    ready_watermark = ReadyWatermarkObserver(metadata_store, cache, k8s)
    # 082 — the uncommanded-departure detector: the env's pod was evicted / drained / deleted and
    # KubeCoder did not ask for it. Gated on the marker above (that is what makes every commanded
    # removal structurally quiet) and confirmed against the apiserver. It records an honest error;
    # it never re-drives. The job slot (via the service's read-only in-flight query) is its gate 3.
    # It is composed DISARMED (gate 0, slice 190): the lifespan closes its boot window once the
    # boot stuck-env pass has returned, so the watch's initial list-and-watch cannot record a
    # departure off a re-delivery of what the controller found (app.py).
    departure = DepartureDetector(metadata_store, cache, k8s, env_service)

    # The watch exposes a single on_change hook; compose it so the two observations, the
    # departure check, the reconciler (publishes the env's projection) and the subscription manager
    # (start/stop the per-env SSE task) are all poked. Observation and detection run FIRST — ahead
    # of ``reconciler.reconcile`` — so the reconcile that follows derives the env's status from the
    # state this event carries, not the previous one: that is what makes an uncommanded departure
    # go ``running → error`` in ONE step, with no ``starting`` flicker in between (slice 082; the
    # testing.py composition root must stay identical).
    def on_change(env_id: str) -> None:
        pod_alive.observe(env_id)
        ready_watermark.observe(env_id)
        departure.check(env_id)
        reconciler.reconcile(env_id)
        notifications.on_env_changed(env_id)

    # 063 — the reconnect replay drives the caches ∪ the durably-known env-ids, so a port-less env
    # whose pod vanished during a stream gap still reconciles (the testing.py root must match).
    watch = WatchLoop(
        k8s,
        cache,
        on_change=on_change,
        on_synced=reconciler.baseline,
        known_env_ids=metadata_store.list_env_ids,
        own_address=own_address,
    )

    # 023 — the stuck-env backstop: a startup kick (after the watch warms the cache)
    # plus a periodic daemon, both wired into the app lifespan. It is also the backfill for both
    # durable observations above — 082's marker and 184's watermark.
    shutdown = ShutdownMark()
    stuck_env = StuckEnvService(
        metadata_store,
        cache,
        reconciler,
        storage=storage,
        env_service=env_service,
        pod_alive=pod_alive,
        ready_watermark=ready_watermark,
        shutdown=shutdown,
    )
    stuck_env_loop = StuckEnvLoop(stuck_env)

    # 083 — the boot upgrade roll (D156): restart every env whose live pod was composed by an older
    # deployment, so no env pod ever runs a stale worker against a newer controller, or started with
    # another value of a secret than the cluster holds now. A one-shot pass in the app lifespan
    # (after the watch warms the cache + after the stuck-env kick), spawned as a background task
    # behind the socket bind; it drives the normal stop→start ops, never a raw pod delete.
    upgrade_roll = UpgradeRollService(
        metadata_store,
        cache,
        reconciler,
        env_service,
        k8s,
        deployment_id=settings.deployment_id,
    )

    # 058 — the operator-driven dead-weight cleanup action (EP-01).
    repo_cleanup_service = RepoCleanupService(
        metadata_store=metadata_store,
        store=store,
        storage=storage,
        detector=detector,
        reconcile=reconciler.reconcile,
    )

    file_service = FileService(config, metadata_store, store, storage, env_service.hold_tree)

    # 251 — the usage poll reads the shared home's credential file and never writes it. It feeds
    # the fleet stream's `usage` channel, which seeds a connecting subscriber from its reading.
    usage_http_client = httpx.AsyncClient(timeout=USAGE_TIMEOUT_SECONDS)
    usage = UsagePoller(
        Path(config.storage.home_mount_path) / CREDENTIALS_PATH,
        usage_http_client,
        publish=fleet_stream_hub.publish_usage,
    )
    fleet_stream_hub.current_usage = lambda: usage.reading

    return ControllerContext(
        settings=settings,
        config=config,
        k8s=k8s,
        metadata_store=metadata_store,
        client_credentials=client_credentials,
        enrollments=enrollments,
        cache=cache,
        own_address=own_address,
        worker_status_cache=worker_status_cache,
        store=store,
        env_state_hub=env_state_hub,
        env_waiter=env_waiter,
        fleet_stream_hub=fleet_stream_hub,
        repo_service=repo_service,
        capacity=capacity,
        watch=watch,
        pod_alive=pod_alive,
        ready_watermark=ready_watermark,
        departure=departure,
        shutdown=shutdown,
        stuck_env=stuck_env,
        stuck_env_loop=stuck_env_loop,
        upgrade_roll=upgrade_roll,
        repo_cleanup_service=repo_cleanup_service,
        file_service=file_service,
        tunnel_reservations=tunnel_reservations,
        tunnel_reservation_loop=tunnel_reservation_loop,
        ssh_identity=ssh_identity,
        ssh_identity_loop=ssh_identity_loop,
        certificate_authority=certificate_authority,
        https_certificates=https_certificates,
        https_certificate_loop=https_certificate_loop,
        timers=timers,
        prompt_runner=prompt_runner,
        timer_scheduler=timer_scheduler,
        standalone_runs=standalone_runs,
        timer_loop=timer_loop,
        usage=usage,
        env_service=env_service,
        tunnel_reclaim_client=tunnel_reclaim_client,
        image_digests=image_digests,
        tunnel_service=tunnel_service,
        editor_service=editor_service,
        session_service=session_service,
        launch_cwd_service=launch_cwd_service,
        project_service=project_service,
        project_worker_http_client=project_worker_http_client,
        rename_service=rename_service,
        executor=executor,
        http_client=http_client,
        worker_http_client=worker_http_client,
        sessions_stream_http_client=sessions_stream_http_client,
        notifications=notifications,
        notifications_http_client=notifications_http_client,
        webhook_http_client=webhook_http_client,
        usage_http_client=usage_http_client,
    )
