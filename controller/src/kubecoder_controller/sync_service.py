"""SyncService — the per-env sync orchestration (slice 006/030, controller-api.md).

``POST /environments/{envId}/sync`` reconciles a **running** env to its current on-disk
manifest: it clones any newly-declared (missing) extra repo, detects which manifest edits need
a pod restart, and gates the outcome on the request ``mode``. It spans git + the restart
fingerprint + the lifecycle service + the store, so it is its own per-env service alongside
``TunnelService`` / ``SessionService`` (not folded into ``EnvironmentService``).

Sync is a **light touch** (D045/D090): it **never pulls** and **never deletes** an
already-present checkout — a present repo (clean or with in-flight work) is left exactly as it
was, and a checkout dropped from the manifest stays on disk. The only repo mutation a sync
makes is cloning a missing extra. The fixed order is **resolve → detect a restart reason →
(clone missing) → (full-sync) restart**:

1. resolve the running env exactly as the tunnel proxy does (404 unknown / 409 not-running).
2. re-read the on-disk manifest fresh + default ``cwd`` exactly as ``_bring_up``, compose a
   candidate ``ComposedEnv``, read the running pod+Service, and compare their fingerprints into
   a prose restart reason (``None`` when they agree).
3. mode-gate:
   - **safe-sync** with a reason → ``409 restart-required`` (the reason rides the body's
     ``restartReason`` extension); no restart.
   - **safe-sync** with no reason → reconcile the repos + front Services; return the result.
   - **partial-sync** → reconcile the repos + front Services; never restart; return the reason
     detected-but-unapplied.
   - **full-sync** → reconcile the repos, then trigger the existing stop→start restart; return
     ``restartPerformed = true`` (the restart was *initiated*, not awaited).

Only full-sync deletes the pod.

The whole body is blocking (git + disk + k8s), so the route runs it off the event loop via
``anyio.to_thread``.
"""

from __future__ import annotations

import logging
import secrets

from kubecoder_contracts import (
    EnvStatus,
    Manifest,
    ProblemType,
    RepoSyncOutcome,
    RepoSyncResult,
    SyncMode,
    SyncResult,
)

from . import naming
from .config import ControllerConfig
from .environment_service import EnvironmentService
from .errors import ProblemException
from .gitclient import GitClient, github_repo_url, repo_slug
from .k8s import K8sClient
from .manifest_reader import (
    ManifestInvalid,
    ManifestNotFound,
    manifest_path,
    read_manifest,
    repo_checkout_dir,
    repo_dir_name,
)
from .metadata import MetadataStore
from .podcomposer import CATALOG_UNAVAILABLE_TITLE, CatalogUnavailable, PodComposer
from .restart_fingerprint import (
    compute_restart_reason,
    fingerprint,
    fingerprint_from_composed,
)
from .storage import StorageManager
from .store import EnvironmentStore

logger = logging.getLogger(__name__)

_CANDIDATE_TOKEN_BYTES = 32


class SyncService:
    def __init__(
        self,
        *,
        config: ControllerConfig,
        store: EnvironmentStore,
        storage: StorageManager,
        composer: PodComposer,
        git: GitClient,
        k8s: K8sClient,
        env_service: EnvironmentService,
        metadata_store: MetadataStore,
        catalog_secret_name: str,
    ) -> None:
        self._config = config
        self._store = store
        self._storage = storage
        self._composer = composer
        self._git = git
        self._k8s = k8s
        self._env_service = env_service
        self._meta = metadata_store
        self._catalog_secret_name = catalog_secret_name

    def sync(self, env_id: str, mode: SyncMode) -> SyncResult:
        repo = self._resolve(env_id)
        manifest = self._read_manifest(env_id, repo)
        # The current display name (slice 052) rides the candidate too. It is fingerprint-neutral (a
        # plain value var, read by no restart-fingerprint member), so the value is not load-bearing
        # for the no-restart invariant — passing the current name just keeps the candidate honest.
        meta = self._meta.read(env_id)
        # ``compose`` can raise ``ManifestInvalid`` for a controller-reserved-name collision (a
        # tool name shadowing the dev/home-seed container); map it to 422 here as
        # ``_read_manifest`` does for the contract layer, so the sync path returns a clean
        # validation_error, not a 500 (REQ-SYNC). Resolving the admissible secret names off the live
        # catalog Secret — this seam's single read, which composition consumes rather than repeats —
        # can raise ``CatalogUnavailable``: a different fault with a different answer, mapped
        # separately below, which is why it sits inside the same ``try``.
        try:
            candidate = self._composer.compose(
                env_id,
                repo,
                manifest,
                secrets.token_urlsafe(_CANDIDATE_TOKEN_BYTES),
                secrets.token_urlsafe(_CANDIDATE_TOKEN_BYTES),
                meta.name if meta else None,
                catalog_names=self._composer.catalog_names(),
            )
        except ManifestInvalid as exc:
            raise ProblemException(
                422,
                ProblemType.validation_error,
                ".kubecoder/config.yaml is invalid",
                detail=str(exc),
            ) from exc
        except CatalogUnavailable as exc:
            # 503, NOT 422, and never an unhandled 500. The catalog Secret being unreadable (or
            # missing a controller-enumerated key) is an UPSTREAM DEPENDENCY failure — ESO has not
            # materialised it, or the API read failed — not unprocessable input, so a 422 would keep
            # pointing at a request that is fine. The condition is fleet-wide by construction: it
            # hits every running env's next sync, which is why it gets a distinct type naming the
            # CATALOG rather than riding the manifest mapping above (which stays exactly as it is).
            raise ProblemException(
                503,
                ProblemType.secret_catalog_unavailable,
                CATALOG_UNAVAILABLE_TITLE,
                detail=str(exc),
            ) from exc

        pod = self._k8s.get_pod(naming.pod_name(env_id))
        if pod is None:  # raced the status read; treat as not-running
            raise ProblemException(409, ProblemType.conflict, "environment is not running")
        service = self._k8s.get_service(naming.service_name(env_id))

        running_fp = fingerprint(
            pod,
            service,
            catalog_secret_name=self._catalog_secret_name,
            dev_container_name=self._dev_container_name(manifest),
        )
        candidate_fp = fingerprint_from_composed(
            candidate, catalog_secret_name=self._catalog_secret_name
        )
        restart_reason = compute_restart_reason(running_fp, candidate_fp)

        if mode == SyncMode.safe_sync and restart_reason:
            logger.info(
                "env %s safe-sync needs a restart (%s); no mutation", env_id, restart_reason
            )
            raise ProblemException(
                409,
                ProblemType.restart_required,
                "environment needs a restart to apply manifest changes",
                # The refusal's presence of this extension is what tells an ① client a
                # restart-required 409 from the env-not-running one: both are 409s and the
                # worker's `kc env sync` discriminates on the field, not the problem slug.
                extensions={"restartReason": restart_reason},
            )

        repos = self._sync_repos(env_id, repo, manifest)
        logger.info(
            "env %s sync mode=%s: %d repos cloned, restartReason=%s",
            env_id,
            mode,
            len(repos),
            restart_reason,
        )

        restart_performed = False
        if mode == SyncMode.full_sync:
            # Full-sync converges the front Services through the restart's _bring_up (stop→start),
            # so it is NOT reconciled directly here (avoid a double-reconcile).
            self._env_service.stop(env_id)
            self._env_service.start(env_id)
            restart_performed = True
            logger.info("env %s full-sync: restart initiated", env_id)
        else:
            # Every NON-restarting outcome that proceeds past the 409 gate (safe-sync with no
            # delta, partial-sync) converges the HTTPS-offload front Services directly as a
            # Service-layer change — no pod restart, never a fingerprint member (slice 026, C1).
            # A safe-sync blocked by a genuine restart delta returned 409 above, so it never
            # reaches this reconcile. Reuse the already-composed candidate so the set the gate
            # saw is the set applied.
            self._k8s.reconcile_front_services(env_id, candidate.front_services)

        return SyncResult(
            mode=mode,
            repos=repos,
            restart_reason=restart_reason,
            restart_performed=restart_performed,
        )

    # --- helpers -----------------------------------------------------------------------

    def _resolve(self, env_id: str) -> str:
        """The env's repo for a running env, or a mapped ProblemException (D9)."""
        env = self._store.get(env_id)
        if env is None:
            raise ProblemException(
                404, ProblemType.not_found, f"environment {env_id!r} not found"
            )
        if env.status != EnvStatus.running:
            raise ProblemException(409, ProblemType.conflict, "environment is not running")
        return env.repo

    def _read_manifest(self, env_id: str, repo: str) -> Manifest:
        """Re-read the on-disk manifest fresh + default ``cwd`` exactly as ``_bring_up``."""
        work_root = self._storage.work_dir(env_id)
        primary = repo_checkout_dir(work_root, repo)
        try:
            manifest = read_manifest(manifest_path(primary))
        except ManifestNotFound as exc:
            # No `detail=str(exc)` here, unlike the invalid arm below: ManifestNotFound's message
            # is the controller's absolute on-disk path, which means nothing to the operator
            # reading it from inside their pod. Sync refuses rather than falling back to the
            # default manifest — degrading here would drop a running env's repos, services and
            # tools; the bring-up path is the one that degrades.
            raise ProblemException(
                422,
                ProblemType.validation_error,
                ".kubecoder/config.yaml is missing",
                detail=(
                    "the environment is running, but .kubecoder/config.yaml is no longer "
                    "present in the primary repo checkout; restore it and sync again"
                ),
            ) from exc
        except ManifestInvalid as exc:
            raise ProblemException(
                422,
                ProblemType.validation_error,
                ".kubecoder/config.yaml is invalid",
                detail=str(exc),
            ) from exc
        if manifest.cwd is None:
            manifest = manifest.model_copy(update={"cwd": repo_dir_name(repo)})
        return manifest

    def _sync_repos(
        self, env_id: str, repo: str, manifest: Manifest
    ) -> list[RepoSyncResult]:
        """Reconcile the on-disk repos to the freshly-re-read manifest: clone a newly-declared
        missing extra, leave every present checkout exactly as-is (never pull, never delete —
        D045/D090). Reports only the repos it cloned; a present/untouched repo is omitted.

        A ``shared`` extra clones ONCE into the project pool ``<slug>/repos/<repo-slug>`` (NOT
        work/) — deduped by the url-derived slug (D122) — reported keyed by its ``/work`` MOUNT path
        (D7, exactly like a non-shared extra); a fresh shared clone gets a recursive chown to the
        env uid (it lives outside work/, so chown_env_work never reaches it, m3)."""
        work_root = self._storage.work_dir(env_id)
        primary_path = repo_checkout_dir(work_root, repo).name
        # primary + non-shared extras land under work/<path>; shared extras route to the pool below.
        work_targets = [(primary_path, github_repo_url(repo), None)]
        work_targets += [
            (extra.path, extra.url, extra.ref)
            for extra in manifest.repos
            if not extra.shared
        ]

        results: list[RepoSyncResult] = []
        work_cloned = False
        for path, url, ref in work_targets:
            if self._git.sync_repo(url, work_root / path, ref):
                results.append(RepoSyncResult(path=path, outcome=RepoSyncOutcome.cloned))
                work_cloned = True

        for extra in manifest.repos:
            if not extra.shared:
                continue
            slug = repo_slug(extra.url)
            dest = self._storage.shared_repo_dir(env_id, slug)
            if self._git.sync_repo(extra.url, dest, extra.ref):
                self._storage.chown_shared_repo(env_id, slug)
                # Keyed by the /work mount path (D7), like a non-shared extra; a present clone is
                # omitted (light touch).
                results.append(
                    RepoSyncResult(path=extra.path, outcome=RepoSyncOutcome.cloned)
                )

        # A sync-cloned work-tree extra is root-owned (the controller runs as root); hand the work
        # tree to the env uid so the pod can write it, the same way `_bring_up` does. Gate on a WORK
        # clone (a shared clone is chowned via chown_shared_repo above; chown_env_work only walks
        # work/ and never reaches repos/).
        if work_cloned:
            self._storage.chown_env_work(env_id)
        return results

    def _dev_container_name(self, manifest: Manifest) -> str | None:
        """The running pod's dev-container name (the profile's ``mainContainer.name``)."""
        try:
            profile = self._config.profile(manifest.profile)
        except KeyError:
            return None
        return profile.main_container.get("name")
