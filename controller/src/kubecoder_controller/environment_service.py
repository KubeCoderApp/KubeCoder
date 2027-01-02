"""EnvironmentService — the live create/lifecycle orchestration (R1/R13, Phase 3b).

The mutating half of surface ①. Each operation validates **synchronously** (so the caller
gets an immediate 4xx for a bad request) and then executes the slow work **asynchronously**
on a worker thread, returning a ``202`` with the env in its pending state; the k8s watch
drives convergence to ``running`` and the reconciler publishes the terminal projection.

- **create** — validate (namespace whitelist → admission gate), write ``metadata.json``
  (op=create), schedule bring-up. Bring-up clones the repos (D045), drops in a default
  manifest if absent (D060) — and composes the constant RECOVERY floor when the repo's own
  manifest is REFUSED, rather than leaving the env dead (D205) — then applies the per-env objects.
- **start** — re-check admission, recompose + recreate the pod (Claude ``--resume``). Reuses the
  same bring-up, which **reuses** the env's existing control Secret — both tokens and the checksum
  key, minted fresh only on a first create (D128) — and a present checkout that is never pulled
  (D045), so a kept (AlreadyExists no-op) pod's ``secretKeyRef``s stay valid.
- **stop** — delete the pod; keep the folder, Service, and LB IP. The watch sees the pod go
  and derives ``stopped``.
- **restart** — the way an on-disk config edit is applied: validate the fresh manifest and compose
  a candidate, pre-check admission, then ``stop`` → ``start``. Every refusal lands before any
  mutation, so a faulty config is reported while the old pod is still running.
- **reset** — clear the env folder down to ``metadata.json`` then re-run the same bring-up under
  the same env-id (stopped envs only, reuses ``EnvOp.start``). Only that identity and the shared
  ZFS home survive; the wiped checkout is re-cloned and the manifest's folders come back empty.
- **delete** — tear down pod (waiting for it to be actually gone before touching the folder) →
  Service (releases the LB IP + DNS) → Secret/ConfigMap → the env's ZFS folder, with
  ``metadata.json`` removed **last** so an interrupted teardown stays resumable (D131). The shared
  ZFS home is untouched (D061).

The six lifecycle ops are serialized against the async bring-up/teardown pool by a per-env
:class:`~kubecoder_controller.env_gate.EnvGate` (owned + private here, D127): stop/kill/delete
``supersede`` an in-flight bring-up (which aborts at its next safe point), and a bring-up/teardown
holds the env's single job slot for its whole run (at most one async job per env).

A pre-pod bring-up/teardown failure is recorded on ``metadata.json`` (no pod exists to read a
Failed phase from) so status derives ``error`` and the env is retained for inspection.
"""

from __future__ import annotations

import base64
import logging
import secrets
from collections.abc import Callable
from concurrent.futures import Executor
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from kubecoder_contracts import (
    Environment,
    EnvIssue,
    EnvMode,
    EnvStatus,
    IssueSeverity,
    Manifest,
    ProblemType,
    ServiceSelector,
)

from . import naming
from .auth import (
    make_self_action_token,
    read_control_secret_or_raise,
)
from .capacity import CapacityService
from .config import ControllerConfig, Settings
from .env_gate import EnvGate, JobKind, SafePoint
from .errors import ProblemException, cause_text
from .gitclient import GitClient, github_repo_url, repo_slug
from .image_digests import ImageDigestResolver
from .k8s import K8sClient
from .manifest_reader import (
    ManifestInvalid,
    ManifestNotFound,
    ensure_manifest,
    manifest_path,
    parse_manifest,
    read_manifest_text,
    repo_checkout_dir,
    repo_dir_name,
)
from .metadata import EnvMetadata, EnvOp, MetadataStore, new_metadata
from .podcomposer import (
    CATALOG_UNAVAILABLE_TITLE,
    CatalogUnavailable,
    ComposedEnv,
    PodComposer,
    persistent_overlay_dirs,
    recovery_manifest,
    validate_catalog_names,
    validate_home_overlays,
    validate_https_ports,
    validate_primary_repo_path,
    validate_shared_repos,
)
from .rename_service import normalize_display_name, require_unique_label
from .secret_checksums import stamp_secret_checksums
from .storage import StorageManager
from .store import EnvironmentStore
from .tunnel_reservations import TunnelReservationService

if TYPE_CHECKING:
    from .change_reconciler import ChangeReconciler

logger = logging.getLogger(__name__)


def require_repo_format(repo: str) -> None:
    """Refuse ``422 validation-error`` unless ``repo`` is an ``owner/Name`` reference — the rule
    every surface-① body naming a repository applies."""
    owner, _, name = repo.partition("/")
    if not owner or not name or "/" in name:
        raise ProblemException(
            422, ProblemType.validation_error, "repo must be in 'owner/Name' form"
        )


CONTROL_TOKEN_BYTES = 32
# The self-action token is minted with the same machinery as the control token but is a distinct,
# independent credential (surface ① env-scoped bearer vs surface ③ worker bearer), so it gets its
# own named byte length — the two may diverge later (slice 039, D102).
SELF_ACTION_TOKEN_BYTES = 32
# The key of the env's secret checksums (:mod:`.secret_checksums`), a credential to nothing.
CHECKSUM_KEY_BYTES = 32


def _mint_checksum_key() -> str:
    """A fresh checksum key in the form a Secret's ``data`` stores it, which is the only form the
    controller handles it in."""
    return base64.b64encode(secrets.token_bytes(CHECKSUM_KEY_BYTES)).decode("ascii")


# The title both ``ManifestInvalid`` catches below carry. It asserts nothing about WHOSE fault the
# refusal is, because it cannot: ``podcomposer.validate_catalog_names`` joins several checks into
# one message (D208), and one of them — a catalog key a selected service's own catalog ENTRY
# declares — is a miss in the catalog rather than in the operator's file. The ``detail`` is the
# refusal itself, which names what is wrong. The sibling ``.kubecoder/config.yaml is missing`` title
# stays as it is: an absent file is a fact about that file.
_CONFIG_REFUSED_TITLE = "the environment's configuration was refused"

# The two bring-up chown-failure warnings (slice 110 T3). A stored ``warning``, never an error: the
# pod comes up Ready, so by the D165 demarcation it is a warning — the prose, not the severity,
# carries the weight, naming the Start/Reset remedy that re-runs the chown (qa_log Q2/Q4). Held as
# (title, detail) constants so the store round-trips identical prose across bring-ups.
_STATE_CHOWN_WARNING = (
    "Worker state directory ownership was not applied",
    "The controller could not set ownership of the worker's private state directory to the "
    "environment user, so the worker may be unable to create sessions. Stop and Start the "
    "environment, or Reset it, to re-apply ownership.",
)
_WORK_CHOWN_WARNING = (
    "Work tree ownership was not applied",
    "The controller could not set ownership of the /work checkout to the environment user, so the "
    "environment may be unable to write under /work. Stop and Start the environment, or Reset it, "
    "to re-apply ownership.",
)

# What the two bare ``except Exception`` arms record beside their title. Curated prose, never the
# caught exception — an httpx/Kubernetes/git repr names nothing the operator can act on, and the
# ``logger.exception`` beside each arm is where it belongs (#268). Each names the state the
# environment is left in and the control that retries it.
_BRING_UP_FAILED_DETAIL = (
    "KubeCoder could not finish building this environment, so it is not in the state you asked "
    "for. Start it again to retry. What failed is internal to KubeCoder, and its own log holds "
    "the particulars."
)
_TEARDOWN_FAILED_DETAIL = (
    "KubeCoder could not finish deleting this environment, so some of what it created may still "
    "exist. Delete it again to retry. What failed is internal to KubeCoder, and its own log holds "
    "the particulars."
)


def _restart_refused_detail(cause: str) -> str:
    """The prose :meth:`EnvironmentService._record_start_refused` records — the plain-restart twin
    of ``upgrade_roll._start_refused_error``, down to its closing sentence pair, so the two read
    alike on the same card."""
    return (
        "the environment was being restarted to apply its configuration: its pod was removed, but "
        f"it could not be started again — {cause}. The environment is down and will not come back "
        "on its own; Start it once the cause is cleared."
    )


class EnvironmentService:
    def __init__(
        self,
        *,
        config: ControllerConfig,
        settings: Settings,
        k8s: K8sClient,
        metadata_store: MetadataStore,
        storage: StorageManager,
        composer: PodComposer,
        git: GitClient,
        capacity: CapacityService,
        store: EnvironmentStore,
        reconciler: ChangeReconciler,
        executor: Executor,
        reservations: TunnelReservationService,
        image_digests: ImageDigestResolver,
    ) -> None:
        self._config = config
        self._settings = settings
        self._k8s = k8s
        self._meta = metadata_store
        self._storage = storage
        self._composer = composer
        self._git = git
        self._capacity = capacity
        self._store = store
        self._reconciler = reconciler
        self._executor = executor
        self._reservations = reservations
        self._image_digests = image_digests
        # The per-env lifecycle gate (D127) — in-memory, owned + private (not injected). The
        # stuck-env pass is handed only the read-only in-flight query via :meth:`job_in_flight`.
        # ``on_settled`` is the ① wait's wake (slice 216): the reconciler carries it to the env's
        # state subscribers, so a wait anchored on the bring-up this service scheduled re-reads the
        # gate the moment that job ends, whether or not its last projection changed anything.
        self._gate = EnvGate(on_settled=reconciler.job_settled)

    @property
    def gate(self) -> EnvGate:
        """Read-only accessor for the lifecycle gate (the stuck-env wiring + the test seams)."""
        return self._gate

    # --- create ------------------------------------------------------------------------

    def create(
        self, repo: str, *, managed_by: str | None = None, name: str | None = None
    ) -> Environment:
        """Validate synchronously, then schedule async bring-up. Returns the provisioning
        ``Environment`` (the route answers ``202`` + ``Location``). ``managed_by`` is the client
        recorded as the env's manager, for good; None records none. ``name`` is the display name as
        the caller sent it, held to the rename's rules; None or blank records none."""
        require_repo_format(repo)
        display_name = None if name is None else normalize_display_name(name)
        self._require_whitelisted(repo)
        env_id = naming.new_env_id(repo)
        if display_name is not None:
            require_unique_label(self._meta, env_id, display_name)
        self._capacity.check_admission()

        self._meta.write(
            new_metadata(env_id, repo, EnvOp.create, managed_by=managed_by, name=display_name)
        )
        self._meta.record_recent(repo)
        self._reconciler.reconcile(env_id)  # best-effort: publish the env's new state
        env = self._require_env(env_id)  # snapshot before the async bring-up mutates state
        gen = self._gate.current(env_id)  # captured at submit — a later supersede still cancels it
        self._submit(self._bring_up, env_id, repo, gen)
        return env

    # --- stop --------------------------------------------------------------------------

    def stop(self, env_id: str) -> Environment:
        """Tear the pod down (keep folder/Service/IP). Idempotent. The route answers ``200``
        if it was already stopped, else ``202``."""
        meta = self._meta.read(env_id)
        if meta is None:
            raise self._not_found(env_id)
        if meta.op == EnvOp.delete:
            raise self._conflict(env_id, "environment is being deleted")
        # Supersede any in-flight bring-up (it aborts at its next safe point) BEFORE the op write.
        # stop takes only the gate's short lock — it never waits on the job slot (I4/D111).
        self._gate.supersede(env_id)
        stopping = self._meta.set_op(env_id, EnvOp.stop)
        self._clear_error_on_stop(stopping)
        self._k8s.delete_pod(naming.pod_name(env_id))
        self._reconciler.reconcile(env_id)
        return self._require_env(env_id)

    # --- kill --------------------------------------------------------------------------

    def kill(self, env_id: str) -> Environment:
        """Force-tear the pod down (immediate, zero-grace) — the recovery escape hatch for an env
        wedged in a transitional state (slice 051). Mirrors ``stop`` exactly except the pod is
        force-deleted: it sets ``op=stop`` so the env converges to ``stopped`` (no new op), touches
        only the pod (folder/Service/IP/Secret/ConfigMap untouched), and drops the recorded errors
        the same way (:meth:`_clear_error_on_stop`). Idempotent: pod-less → ``200``. The route
        answers ``200`` if it was already stopped, else ``202``."""
        meta = self._meta.read(env_id)
        if meta is None:
            raise self._not_found(env_id)
        if meta.op == EnvOp.delete:
            raise self._conflict(env_id, "environment is being deleted")
        # As stop: supersede an in-flight bring-up (short lock only, never the job slot — I4/D111).
        self._gate.supersede(env_id)
        stopping = self._meta.set_op(env_id, EnvOp.stop)
        self._clear_error_on_stop(stopping)
        self._k8s.force_delete_pod(naming.pod_name(env_id))
        self._reconciler.reconcile(env_id)
        return self._require_env(env_id)

    # --- start -------------------------------------------------------------------------

    def start(self, env_id: str, *, overflow_timer: str | None = None) -> Environment:
        """Re-check admission, then schedule a recompose + recreate reusing the env's existing
        control + self-action tokens (D128). Idempotent (``running`` → ``200``).

        ``overflow_timer`` is a scheduled timer run's start, naming its timer (slice 240): the gate
        admits it on an overflow slot above the node's cap, and the pod an overflow start composes
        carries the lease naming that timer. Every other caller starts with the ordinary gate."""
        env = self._store.get(env_id)
        if env is None:
            raise self._not_found(env_id)
        if env.status == EnvStatus.deleting:
            raise self._conflict(env_id, "environment is being deleted")
        if env.status == EnvStatus.running:
            return env  # idempotent no-op
        overflowing = self._capacity.check_admission(env=env, overflow=overflow_timer is not None)
        # Clear rule 1 — synchronously, at the entry point, so the operator sees the previous
        # attempt's entries drop the MOMENT they Start it, not when the build works
        # (manual/docs/behavior/lifecycle.md). Deliberately AFTER check_admission: a refused
        # admission must leave the recorded failure intact (upgrade_roll.py relies on it).
        self._meta.clear_issues(env_id)
        self._meta.set_op(env_id, EnvOp.start)
        # R4 (slice 105): make room for the env's tunnel at the cap — AFTER the op stamp, so the
        # starting env is never its own recycle candidate (only ``op == stop`` envs are). The §10b
        # degrade warning, when the cap is exhausted with nothing to recycle, is handed to the
        # bring-up to record: appended here it would not survive the attempt's own issue-list
        # clear (rule 2).
        tunnel_warning = self._reservations.recycle_for_start(env_id)
        self._reconciler.reconcile(env_id)
        starting = self._require_env(env_id)  # snapshot before the async recompose
        gen = self._gate.current(env_id)  # captured at submit — a later supersede still cancels it
        self._submit(
            self._bring_up,
            env_id,
            env.repo,
            gen,
            tunnel_warning=tunnel_warning,
            overflow_lease=overflow_timer if overflowing else None,
        )
        return starting

    # --- restart -----------------------------------------------------------------------

    def restart(self, env_id: str) -> Environment:
        """Apply the env's on-disk config by recreating its pod — **validate first, then**
        ``stop()`` → ``start()``. Running envs only (``409`` otherwise). Answers ``start``'s
        pre-bring-up snapshot, which still reads ``running``: the old pod is only *being* deleted,
        and a terminating pod is a present one to ``derive_status``. The transition is reported by
        the reconciler's own state frames, not by this body.

        The step order *is* the contract, and every refusal lands **before any mutation** so the old
        pod, its repos, its Services and its issue list survive one: the dev's whole recovery loop
        is edit → restart → read the composition error off a still-running pod → fix → restart.

        1. running, or ``409``;
        2. re-read ``.kubecoder/config.yaml`` fresh off disk and compose the candidate — ``422``
           with the full composition error for an invalid *or absent* file, ``503`` for an
           unreadable secret catalog. An absent file refuses rather than falling back to D060's
           default: that would silently strip a running env's repos, services and tools, and D060's
           default is the ONBOARDING manifest, for an env that has none yet;
        3. node admission, the check ``start`` runs — hoisted **ahead of** the stop, which is the
           whole of #428's fix (``start``'s own re-check used to be the first thing that could
           refuse, by which point the pod was already gone);
        4. ``stop()`` → ``start()``, the existing composite (D154: never a raw pod delete). The
           residual race is ``start``'s own re-check refusing after the pod is gone; that is
           recorded, never left as an ``op=stop`` strand deriving a silent ``stopped``.
        """
        env = self._store.get(env_id)
        if env is None:
            raise self._not_found(env_id)
        if env.status != EnvStatus.running:
            raise self._conflict(env_id, "environment is not running")
        self._compose_candidate(env_id, env.repo, self._restart_candidate_text(env_id, env.repo))
        self._capacity.check_admission(env=env)
        self.stop(env_id)
        try:
            return self.start(env_id)
        except Exception as exc:
            cause = cause_text(exc)
            logger.warning(
                "env %s: restart removed the pod but the start was refused (%s); recording the "
                "error — the env must read `error`, never a silent `stopped`",
                env_id,
                cause,
            )
            self._record_start_refused(env_id, cause)
            raise

    def check_manifest(self, env_id: str, repo: str, text: str) -> None:
        """Would restart refuse this manifest? ``text`` is a ``.kubecoder/config.yaml``'s content
        and ``repo`` the repository it is checked as the primary of. It goes through
        :meth:`_compose_candidate`, the seam restart hands its own on-disk text to, and returns
        when that composes. Nothing is read off the env's checkout and nothing is written; the env
        named is the one the candidate is composed as, in whatever state it is."""
        if self._meta.read(env_id) is None:
            raise self._not_found(env_id)
        require_repo_format(repo)
        self._compose_candidate(env_id, repo, text)

    def _restart_candidate_text(self, env_id: str, repo: str) -> str:
        """The running env's on-disk manifest text, re-read fresh for restart's validation."""
        primary = repo_checkout_dir(self._storage.work_dir(env_id), repo)
        try:
            return read_manifest_text(manifest_path(primary))
        except ManifestNotFound as exc:
            # No ``detail=str(exc)``, unlike the invalid arm: ManifestNotFound's message is the
            # controller's absolute on-disk path, which means nothing to the dev reading it from
            # inside their pod.
            raise ProblemException(
                422,
                ProblemType.validation_error,
                ".kubecoder/config.yaml is missing",
                detail=(
                    "the environment is running, but .kubecoder/config.yaml is no longer "
                    "present in the primary repo checkout; restore it and restart again"
                ),
            ) from exc

    def _compose_candidate(self, env_id: str, repo: str, text: str) -> None:
        """The validation seam restart and the manifest check share: parse a manifest's text and
        compose a candidate purely to find out whether it *can* be composed. The result is thrown
        away — bring-up composes the pod it actually applies — so the tokens and the checksum key
        handed in are throwaways rather than the env's real ones (a Secret read this seam has no
        other use for), and the display name is passed only to keep the candidate honest. For the
        same reason it resolves no image digests (D274): the candidate carries every reference as
        written, and no registry is contacted."""
        try:
            manifest = parse_manifest(text)
        except ManifestInvalid as exc:
            raise ProblemException(
                422,
                ProblemType.validation_error,
                _CONFIG_REFUSED_TITLE,
                detail=str(exc),
            ) from exc
        if manifest.cwd is None:
            manifest = manifest.model_copy(update={"cwd": repo_dir_name(repo)})
        meta = self._meta.read(env_id)
        try:
            self._composer.compose(
                env_id,
                repo,
                manifest,
                secrets.token_urlsafe(CONTROL_TOKEN_BYTES),
                secrets.token_urlsafe(SELF_ACTION_TOKEN_BYTES),
                _mint_checksum_key(),
                meta.name if meta else None,
                catalog_names=self._composer.catalog_names(),
            )
        except ManifestInvalid as exc:
            # compose()'s own refusals — a tool name shadowing a reserved container, a Service port
            # name colliding only after the tcp/udp split — are the half of the fault class the read
            # above cannot see.
            raise ProblemException(
                422,
                ProblemType.validation_error,
                _CONFIG_REFUSED_TITLE,
                detail=str(exc),
            ) from exc
        except CatalogUnavailable as exc:
            # 503, NOT 422: an unreadable catalog Secret (or one missing a controller-enumerated
            # key) is an UPSTREAM DEPENDENCY failure, not unprocessable input, and it hits every
            # env's next restart alike.
            raise ProblemException(
                503,
                ProblemType.secret_catalog_unavailable,
                CATALOG_UNAVAILABLE_TITLE,
                detail=str(exc),
            ) from exc

    def _record_start_refused(self, env_id: str, cause: str) -> None:
        """The env's pod is **gone** and it could not be started again — most plausibly the
        admission 409, raced in between this restart's own pre-check and ``start``'s.

        ``op=start`` is the honest marker *and* the load-bearing one: ``derive_status`` consults the
        recorded error only under a bring-up op (``status.py``), so an error left under ``op=stop``
        would be invisible and the env would read as a plain, silent ``stopped`` — a running env
        taken down and left down, indistinguishable from an operator ``/stop``. The pair is written
        under the store's per-env lock so no concurrent mutator can land between them and re-open
        that hole. It deliberately does **not** go through ``start()``, which clears the error.

        **Never raises.** This runs inside ``restart``'s ``except`` block, on a request path with
        no backstop above it: an exception escaping here would replace the refusal the caller is
        owed (the admission ``409`` — the only thing that says the restart did not happen) with a
        ``500``, and take the log line reporting the wreckage with it. A store that cannot be
        written cannot be worked around; it is REPORTED."""
        try:
            with self._meta.locked(env_id):
                self._meta.set_op(env_id, EnvOp.start)
                self._meta.append_issue(
                    env_id,
                    EnvIssue(
                        severity=IssueSeverity.error,
                        title="the environment could not be restarted",
                        detail=_restart_refused_detail(cause),
                        time=datetime.now(UTC),
                    ),
                )
        except KeyError:  # the folder raced away under a delete — nothing left to record on
            logger.warning(
                "env %s: the env folder is gone; the failed restart has nothing to record on",
                env_id,
            )
            return
        except Exception:  # noqa: BLE001 — a failing store cannot be worked around; it is REPORTED
            logger.exception(
                "env %s: the restart removed the pod AND the failure could not be recorded on it — "
                "the environment is down, nothing will bring it back on its own, and this failure "
                "is on no card and fires no notification. Once the metadata store is healthy, "
                "Start it",
                env_id,
            )
            return
        try:
            self._reconciler.reconcile(env_id)
        except Exception:  # noqa: BLE001 — the record landed, so the env already derives `error`
            logger.exception(
                "env %s: the failed restart was recorded but published no state change", env_id
            )

    # --- reset -------------------------------------------------------------------------

    def reset(self, env_id: str) -> Environment:
        """Clear the env's folder down to ``metadata.json`` and re-provision it under the same
        env-id by re-running the shared bring-up. Permitted ONLY on a ``stopped`` env — every other
        status (including ``error``, ``running``, ``deleting``, and the transients) is refused
        ``409`` (RD-2).

        Mirrors the start path: it reuses ``EnvOp.start`` (no new op), applies the same
        node-admission gate, clears any recorded error, and schedules the async bring-up — but
        with ``reset=True`` so the bring-up clears the env folder first. The route answers ``202``;
        the wiped checkout is re-cloned by ``_bring_up``'s clone-if-absent path and the home
        overlays + sidecar folders come back empty from ``ensure_env``."""
        env = self._store.get(env_id)
        if env is None:
            raise self._not_found(env_id)
        # Strict allowlist — ONLY a stopped env resets. This single guard is the whole gate: it
        # deliberately does NOT copy /start's idempotent early-returns (running → no-op,
        # deleting → special-case), which would weaken the strict refusal (RD-2).
        if env.status != EnvStatus.stopped:
            raise self._conflict(env_id, "environment must be stopped to reset")
        # Reset ends in a running pod, so it adds a node slot exactly as /start does — apply the
        # same admission gate (a stopped env does not count against the cap, so this genuinely
        # gates the new slot, not a backdoor around maxEnvironments; an exempt env holds none).
        self._capacity.check_admission(env=env)
        # Clear rule 1, as /start (above): synchronous, and after the admission check.
        self._meta.clear_issues(env_id)
        self._meta.set_op(env_id, EnvOp.start)
        self._reconciler.reconcile(env_id)
        starting = self._require_env(env_id)  # snapshot before the async wipe + recompose
        logger.info("env %s reset: clearing the env folder and re-driving bring-up", env_id)
        gen = self._gate.current(env_id)  # captured at submit — a later supersede still cancels it
        self._submit(self._bring_up, env_id, env.repo, gen, reset=True)
        return starting

    # --- delete ------------------------------------------------------------------------

    def delete(self, env_id: str) -> Environment:
        """Schedule full teardown. ``404`` if already gone (the bot treats that as success)."""
        meta = self._meta.read(env_id)
        if meta is None:
            raise self._not_found(env_id)
        # Supersede any in-flight bring-up (it aborts at its next safe point) BEFORE the op write;
        # the teardown below then waits out the bring-up on the job slot (I2) before reaping.
        self._gate.supersede(env_id)
        self._meta.set_op(env_id, EnvOp.delete)
        self._reconciler.reconcile(env_id)
        deleting = self._require_env(env_id)  # snapshot before the async teardown removes it
        self._submit(self._teardown, env_id)
        return deleting

    # --- async execution ---------------------------------------------------------------

    def _bring_up(
        self,
        env_id: str,
        repo: str,
        generation: int,
        reset: bool = False,
        tunnel_warning: EnvIssue | None = None,
        overflow_lease: str | None = None,
    ) -> None:
        """Clone → read/ensure manifest → compose → apply (create + start + reset share this).

        Runs holding the env's job slot (``gate.job``), so a bring-up and a teardown never mutate
        the env's objects concurrently (I2). ``generation`` is the value captured at *submit* time;
        the bring-up re-checks it against the gate at its safe points and aborts (applying /
        creating nothing further) if a stop/kill/delete has superseded it since (I3).

        When ``reset`` is True, clear the env folder down to ``metadata.json`` first (the reset
        path) — done inside this error-protected region so a wipe failure is recorded as ``error``
        like any other bring-up failure, not an uncaught worker-thread exception.

        Catches everything: a failure here has no pod to read a Failed phase from, so it is
        recorded on metadata.json (→ status ``error``) and published as the env's state.

        **The attempt owns the stored issue list.** It clears it as its first act (rule 2, below),
        appends to it as it runs, and on success drops the errors while keeping the warnings
        (:meth:`_clear_error_on_success`, rule 3). An abort at a safe point does
        **neither**: it leaves the warnings it appended since its own clear standing, deliberately —
        a supersede says the operator changed their mind, not that a warning this attempt recorded
        was wrong — and the next attempt begins by clearing. Its **failure** it does not record at
        all (:meth:`_record_attempt_error`), whether it aborts at a safe point or raises between
        them."""
        with self._gate.job(env_id, JobKind.bringup):
            try:
                # CLEAR RULE 2 — the attempt clears the list again as its FIRST act of execution,
                # inside the job slot. The entry-point clear (rule 1) fires before the attempt is
                # even queued, and the slot is taken on the worker thread: between the two there is
                # an UNBOUNDED queued window in which an out-of-band recorder can append (the
                # stuck-env detector explicitly can — ``job_in_flight`` reports nothing for a merely
                # queued bring-up; departure's epoch guard confines its write to this same window).
                # Without this, such an entry outlives the attempt that disproved it and latches a
                # permanent `error` on an env that came up healthy.
                try:
                    self._meta.clear_issues(env_id)
                except KeyError:
                    # The record raced away: a delete's teardown holds the same job slot, so it can
                    # have run to completion while this bring-up was queued behind it. There is no
                    # env left to bring up — abort here rather than re-provisioning its folders and
                    # aborting at the first safe point anyway.
                    logger.warning("env %s bring-up: the env is gone; aborting", env_id)
                    return
                # §10b (slice 105): the cap-exhausted tunnel degrade decided in start().
                self._record_tunnel_degrade(env_id, tunnel_warning)
                if reset:
                    # The folder carries the env's tunnel identity (code_tunnel.json) — the
                    # controller's own reservation ledger, not operator data — so it is
                    # unregistered BEFORE the wipe removes it, exactly as a delete does (B5).
                    self._reclaim_before_folder_wipe(env_id)
                    # Everything under the env folder but metadata.json — checkout, worker-private
                    # state, home overlays, sidecar data — goes BEFORE the ensure_env calls below
                    # re-provision what the freshly-read manifest asks for.
                    self._storage.reset_env(env_id)
                    # The identity did not survive that wipe, so the pod this bring-up starts
                    # registers a NEW tunnel: it takes the same cap check /start applies (R4),
                    # which reset could skip back when a reset preserved the identity.
                    self._record_tunnel_degrade(
                        env_id, self._reservations.recycle_for_start(env_id)
                    )
                self._storage.ensure_system_home()
                # Pre-clone: provision only work/ (the clone needs a landing dir); the manifest
                # isn't read yet, so home/ + sidecars/ are provisioned post-manifest below. The
                # state/ chown this also runs is reconciled again — and its outcome captured — at
                # that post-manifest ensure_env, the last one before the pod (slice 110 T3).
                self._storage.ensure_env(env_id, [], [])

                work_root = self._storage.work_dir(env_id)
                primary_dest = repo_checkout_dir(work_root, repo)
                cloned = self._git.clone_if_absent(
                    github_repo_url(repo, self._config.github.clone_host), primary_dest
                )

                # THE RECOVERY DECISION (slice 151, R2). Everything this region can refuse — an
                # unreadable secret catalog, an unparseable/invalid `.kubecoder/config.yaml`, and
                # the five pre-provision validators — lands the env in RECOVERY MODE: composed
                # from the constant floor (podcomposer.recovery_manifest) instead of leaving it in
                # `error` with no pod, and `refusal` carries the message onto the durable mode once
                # the pod exists. The operator's file is never rewritten (ensure_manifest writes
                # only when it is ABSENT): that file is the one they are about to fix from inside
                # the floor pod, which is the whole point.
                #
                # No guard is defeated by entering recovery. The floor declares no overlays, no
                # shared repos, no extra repos, no services, no tools and no ports, so a refused
                # declaration is IGNORED, never admitted — nothing refused is provisioned, cloned,
                # overmounted or composed.
                #
                # The catalog resolution runs FIRST inside it, ahead of the manifest read and of
                # ensure_env, so the key set is resolved before anything is provisioned from it.
                # It is NOT a manifest check: it raises CatalogUnavailable — not ManifestInvalid —
                # when the catalog Secret cannot be read at all or omits a key this deployment
                # declares for itself, because the operator's manifest is fine and must not be
                # titled as though it were at fault. The manifest's OWN catalog-backed names are a
                # separate question, decided by validate_catalog_names below. The key set is this
                # attempt's ONLY resolution: it decides the service subfolders below AND is handed
                # to compose(), which does not read the catalog itself — a second read could answer
                # differently across the slow region between them (the Secret can be rewritten
                # at any moment) and leave a composed sidecar whose data directory was never
                # provisioned.
                refusal: str | None = None
                catalog_names: frozenset[str] = frozenset()
                try:
                    catalog_names = self._composer.catalog_names()
                    manifest = ensure_manifest(
                        manifest_path(primary_dest), repo, self._config.default_manifest
                    )
                    # The default branch may carry only a redirection (`ref: <branch>`): on a
                    # *fresh* clone, switch to that branch and re-read the real manifest from it
                    # (D027). Only on a fresh clone — a re-bring-up leaves the operator's in-flight
                    # checkout alone (D045).
                    if cloned and manifest.ref:
                        self._git.checkout(primary_dest, manifest.ref)
                        manifest = ensure_manifest(
                            manifest_path(primary_dest), repo, self._config.default_manifest
                        )
                    # cwd is optional in the manifest (a redirection file omits it); default it to
                    # the repo's own directory name — where Claude launches in the common case
                    # (D041).
                    if manifest.cwd is None:
                        manifest = manifest.model_copy(update={"cwd": repo_dir_name(repo)})

                    # Validate the manifest BEFORE provisioning, so a rejected manifest enters
                    # recovery here without ever mkdir'ing a stray dir or cloning anything
                    # (D096/D115/D122). A dangling catalog-backed name is refused HERE for the same
                    # reason and not only inside compose(): compose() is not called until after
                    # ensure_env has mkdir'd a directory per selected service, so a refusal that
                    # landed only there would provision storage for an env going to the floor.
                    # All five validators are pure; compose() re-runs them, which is why the create
                    # path can afford to call them twice.
                    validate_catalog_names(manifest, self._config, catalog_names)
                    validate_home_overlays(manifest, self._config)
                    validate_shared_repos(manifest, self._config)
                    validate_primary_repo_path(manifest, repo)
                    validate_https_ports(manifest, self._config)
                except (CatalogUnavailable, ManifestInvalid) as exc:
                    refusal = str(exc)
                    logger.warning(
                        "env %s: bringing the environment up in recovery mode (%s)", env_id, exc
                    )
                    # The floor decides the provisioning below too — it declares nothing, so the
                    # region mkdir's only the controller's own system overlays and the default
                    # profile's, and clones nothing — and an empty key set goes with it: whatever
                    # the catalog holds (or fails to hold), a recovery pod is the same pod.
                    manifest = recovery_manifest(repo)
                    catalog_names = frozenset()

                # The authoritative state/ reconcile: the last ensure_env before the pod, so its
                # chown outcome is the one that decides whether the worker inherits a writable
                # state/ (slice 110 T3). A False here stores a warning below.
                state_chown_ok = self._storage.ensure_env(
                    env_id,
                    persistent_overlay_dirs(manifest, self._config),
                    self._service_subfolders(manifest),
                )

                for extra in manifest.repos:
                    if extra.shared:
                        # A shared repo clones ONCE into the project pool at
                        # <slug>/repos/<repo-slug> (NOT this env's work/), deduped by the
                        # url-derived slug (D122). Clone-if-absent is preserved, so a second env of
                        # the project (or a re-bring-up) is a no-op. A fresh clone gets a recursive
                        # chown to the env uid (it lives outside work/, so chown_env_work never
                        # reaches it).
                        slug = repo_slug(extra.url, self._config.github.clone_host)
                        dest = self._storage.shared_repo_dir(env_id, slug)
                        if self._git.clone_if_absent(extra.url, dest, ref=extra.ref):
                            self._storage.chown_shared_repo(env_id, slug)
                    else:
                        self._git.clone_if_absent(extra.url, work_root / extra.path, ref=extra.ref)

                # The controller (root) created /work + cloned as root; the env pod runs as the
                # home uid and must write under /work, so hand the work tree to it (D056/D061).
                work_chown_ok = self._storage.chown_env_work(env_id)
                # A bring-up whose state/ or work/ chown failed comes up Ready but broken — a
                # root-owned state/ makes the worker's session create 500 forever — so the chown
                # methods SIGNAL the failure back here instead of only logging, and each failed
                # tree stores a `warning` naming the Start/Reset remedy. A stored warning on the
                # existing issues list: cleared by the next attempt (rule 2) and kept through a
                # successful one (_clear_error_on_success drops only errors).
                if not state_chown_ok:
                    self._append_chown_warning(env_id, _STATE_CHOWN_WARNING)
                if not work_chown_ok:
                    self._append_chown_warning(env_id, _WORK_CHOWN_WARNING)

                # Safe point 1 (before the object-apply block): abort applying NOTHING if a
                # stop/kill/delete superseded us during the slow clone/manifest/chown region.
                if not self._gate.is_current(env_id, generation, SafePoint.before_apply):
                    logger.warning("env %s bring-up superseded before apply; aborting", env_id)
                    return

                control_token, self_action_token, checksum_key = self._resolve_control_secret(
                    env_id
                )
                # The durable display name (slice 052), read fresh on every bring-up
                # (create/start/reset share _bring_up): a name given at create or set by a rename
                # since reaches the pod here. The record exists by bring-up time (written before
                # any bring-up).
                meta = self._meta.read(env_id)
                name = meta.name if meta else None
                # The facility images this pod runs, each asked of its registry once (D274): the
                # dev container and the home-seed init share one answer. Composition itself does no
                # network I/O.
                images = self._image_digests.resolve(
                    env_id, self._composer.facility_images(manifest)
                )
                composed: ComposedEnv | None = None
                if refusal is None:
                    try:
                        composed = self._composer.compose(
                            env_id,
                            repo,
                            manifest,
                            control_token,
                            self_action_token,
                            checksum_key,
                            name,
                            catalog_names=catalog_names,
                            images=images,
                            overflow_lease=overflow_lease,
                        )
                    except ManifestInvalid as exc:
                        # compose()'s OWN refusals — a container name colliding with a reserved one,
                        # a Service port name that collides only after the tcp/udp split — are the
                        # half of the fault class that cannot be caught before provisioning: they
                        # are reachable only with the clones already on disk. The pod is the floor
                        # all the same; D090 keeps what the manifest region already put on disk,
                        # and the guarantee is about what the POD holds, not the folder.
                        refusal = str(exc)
                        logger.warning(
                            "env %s: composition refused .kubecoder/config.yaml (%s); bringing the "
                            "environment up in recovery mode",
                            env_id,
                            exc,
                        )
                        images = self._image_digests.resolve(
                            env_id,
                            self._composer.facility_images(recovery_manifest(repo)),
                            known=images,
                        )
                if composed is None:
                    composed = self._composer.compose_recovery(
                        env_id,
                        repo,
                        control_token,
                        self_action_token,
                        checksum_key,
                        name,
                        images=images,
                        overflow_lease=overflow_lease,
                    )
                address: str | None = None
                if composed.service is not None:  # port-less envs get no Service (PodComposer)
                    # Reconcile the Service in place: create when absent, else update its ports to
                    # the composed set while preserving the allocated LB IP / clusterIP (D8) — so a
                    # /start or restart applies ports/expose deltas without a delete.
                    self._k8s.create_service(composed.service)
                    if not self._config.exposure.dns_suffix:
                        # Without a name the env is reached at its address alone, and its own file
                        # states it — so the file is composed once the load balancer gave one. An
                        # env that gets none starts without.
                        def superseded() -> bool:
                            return not self._gate.is_current(
                                env_id, generation, SafePoint.awaiting_address
                            )

                        address = self._k8s.wait_for_service_address(
                            naming.service_name(env_id), cancelled=superseded
                        )
                        # Ahead of the ConfigMap, which is written only for a pod that is about to
                        # mount it (D260).
                        if superseded():
                            logger.warning(
                                "env %s bring-up superseded while it waited for its address; "
                                "aborting",
                                env_id,
                            )
                            return
                # Read ahead of the create, so a value that changes before the containers resolve it
                # leaves the pod with the older checksum: behind, never wrongly current.
                stamp_secret_checksums(self._k8s, env_id, composed.pod, checksum_key)
                self._k8s.apply_config_map(composed.config_map(address))
                self._k8s.apply_secret(composed.secret)

                # Safe point 2 (immediately before create_pod): narrows the window in which a
                # supersede can slip between the decision and the pod actually existing.
                if not self._gate.is_current(env_id, generation, SafePoint.before_pod):
                    logger.warning("env %s bring-up superseded before pod; aborting", env_id)
                    return
                self._k8s.create_pod(composed.pod)
                # Safe point 3 (immediately after create_pod): if superseded during the create,
                # delete the pod we just created (the I1 compensating delete) so no pod outlives a
                # stop/delete.
                if not self._gate.is_current(env_id, generation, SafePoint.after_pod):
                    logger.warning(
                        "env %s bring-up superseded after pod; issuing compensating delete", env_id
                    )
                    self._k8s.delete_pod(naming.pod_name(env_id))
                    return

                # THE MODE WRITE (R2), stamped only now that the pod it describes exists: this
                # attempt declares what it composed, and a successful one takes the env back out of
                # recovery by the same call. Deliberately not a stored issue — a stored error makes
                # `has_error` true and the env would derive `error` with a healthy pod under it,
                # which is the outcome recovery mode exists to end; the projection derives the
                # operator-facing `error` from the mode instead (store._assemble_issues).
                self._meta.set_mode(
                    env_id,
                    EnvMode.recovery if refusal is not None else EnvMode.normal,
                    refusal,
                )

                # Converge the per-port HTTPS-offload front Services to exactly the env's currently-
                # offloaded ports (slice 026, D086). UNCONDITIONAL — outside the service-not-None
                # block above — so a port-less env (composed.service is None, front_services == [])
                # that dropped its last offloaded port still runs straggler cleanup (desired=[]
                # deletes all). A no-op for envs that never offloaded a port.
                self._k8s.reconcile_front_services(env_id, composed.front_services)
                self._reconciler.reconcile(env_id)
                self._clear_error_on_success(env_id)
                logger.info("env %s composed and applied", env_id)
            except Exception:  # noqa: BLE001 — any bring-up failure → recorded error state
                logger.exception("env %s bring-up failed", env_id)
                # A curated detail, never what this arm caught: that is an httpx/k8s repr, which
                # the log above holds and the wire must not (#268).
                self._record_attempt_error(
                    env_id, generation, "environment bring-up failed", _BRING_UP_FAILED_DETAIL
                )

    def _resolve_control_secret(self, env_id: str) -> tuple[str, str, str]:
        """The env's (control token, self-action token, checksum key) for compose — **reused** from
        a present Secret, each minted fresh only when it is absent (first create, D128/C-1). Reading
        them back before compose means a re-drive re-applies the *same* values (idempotent), so a
        kept (AlreadyExists no-op) pod's ``secretKeyRef``s stay valid — no 401 desync (R-002) — and
        the checksums it carries stay comparable. One k8s *read*, outside any gate lock.

        **Absence is the only thing that mints.** A read that *failed* — the apiserver refused it,
        the RBAC grant is gone, the stored value will not decode — raises out of here and fails the
        attempt, rather than minting over a Secret this pass could not read: the pod that survives
        such a pass (AlreadyExists no-op) keeps the token it resolved at start, so an overwrite 401s
        every later controller→worker call until it restarts, silently. A failed bring-up is
        visible; that desync is not."""
        stored = read_control_secret_or_raise(self._k8s, env_id)
        control_token = stored.control_token
        if control_token is None:  # Secret/key absent → first create → mint
            control_token = secrets.token_urlsafe(CONTROL_TOKEN_BYTES)
        # A second, distinct per-env credential: the surface-① self-action token, prefixed with the
        # env-id so the guard can resolve which env's Secret to read (slice 039, D102).
        self_action_token = stored.self_action_token
        if self_action_token is None:
            self_action_token = make_self_action_token(
                env_id, secrets.token_urlsafe(SELF_ACTION_TOKEN_BYTES)
            )
        checksum_key = stored.checksum_key
        if checksum_key is None:
            checksum_key = _mint_checksum_key()
        return control_token, self_action_token, checksum_key

    def _clear_error_on_success(self, env_id: str) -> None:
        """CLEAR RULE 3 — on a successful bring-up, drop the ``error``-severity entries **and only
        those**, so a stuck-env-recorded error can't outlive a now-Ready pod (R-005 → status
        converges ``running``, not ``error``). Gated on the read so the happy path (no prior error)
        adds no metadata write — RE-A1 byte-for-byte.

        Clearing errors is safe *because* the attempt succeeded: a fatal problem fails the attempt,
        so any error still standing here is a stale out-of-band one — the class this has always
        cleared. It closes the window rule 2 cannot: the stuck-env detector decides and then
        writes with no lock and no re-check, so a bring-up picked up in that gap runs rule 2's clear
        and *then* takes that append.

        **The severity scoping is a decision, not an oversight — do not "tidy" it into an
        unconditional clear.** A warning is recorded by an attempt that goes on to SUCCEED (a failed
        state/ or work/ chown, a cap-exhausted tunnel slot), and it is precisely then that the
        operator must still be told. Clearing it here would leave a green environment with no record
        of what it is missing, which is the failure this list was created to prevent."""
        meta = self._meta.read(env_id)
        if meta is not None and meta.has_error:
            try:
                self._meta.clear_error_issues(env_id)
            except KeyError:  # folder raced away — nothing to clear
                return

    def _clear_error_on_stop(self, meta: EnvMetadata) -> None:
        """CLEAR RULE 4 — a commanded Stop/Kill drops the ``error``-severity entries, so the env the
        operator deliberately shut down reads clean instead of carrying the failure that preceded it
        (an eviction verdict, a failed bring-up) as its ``status_reason`` and a live ``error`` entry
        until the next ``/start`` (#210). Warnings survive, for the reason
        :meth:`_clear_error_on_success` gives; the why-it-died record survives in the log.

        Runs on the metadata ``set_op`` just returned, so the ``has_error`` gate reads the record as
        of the op write rather than the route's earlier snapshot, and a stop with nothing recorded
        adds no second metadata write.

        It cannot erase what the internal callers record: the upgrade roll's stop → kill escalation
        and :meth:`restart` both record their own failures **after** the op returns."""
        if not meta.has_error:
            return
        try:
            self._meta.clear_error_issues(meta.env_id)
        except KeyError:  # folder raced away — nothing to clear
            return

    def _submit(self, fn: Callable[..., None], env_id: str, *args: Any, **kwargs: Any) -> None:
        """Hand one async job to the pool, counted on the gate. Every ``executor.submit`` in this
        service goes through here: the count is what :meth:`job_pending` answers from, and a submit
        the pool refused must not leave a job outstanding forever — the ① wait anchored on it would
        never be answered by anything but its own expiry."""
        self._gate.submitted(env_id)
        try:
            self._executor.submit(fn, env_id, *args, **kwargs)
        except Exception:
            self._gate.submitted(env_id, -1)
            raise

    def job_pending(self, env_id: str) -> bool:
        """Is an async job for ``env_id`` still outstanding — queued or running (``EnvGate``'s
        outstanding count)? Read-only, and the anchor an ① wait on an op route holds out for
        (``env_wait.py``): the wait must never be satisfied by state that predates the bring-up its
        own call scheduled, and on ``restart`` that pre-bring-up state reads ``running`` with
        ``setupRunning`` false — both predicates, before the new pod exists."""
        return not self._gate.quiescent(env_id)

    def hold_tree(self, env_id: str) -> AbstractContextManager[None]:
        """Hold ``env_id``'s tree for one file write or delete (``EnvGate.file_op``): refused with
        ``TreeBusy`` while a bring-up or teardown is outstanding, and holding off any scheduled
        meanwhile until it exits. The env file surface's only handle on the gate."""
        return self._gate.file_op(env_id)

    def job_in_flight(self, env_id: str) -> JobKind | None:
        """The kind of the async job (bring-up | teardown) currently running for ``env_id``, or
        ``None``. The read-only in-flight query the stuck-env pass consults (skip a stuck-bring-up
        env whose bring-up is live; make delete-resume idempotent)."""
        return self._gate.in_flight(env_id)

    def job_epoch(self, env_id: str) -> int:
        """How many async jobs have **started** for ``env_id`` (``EnvGate.job_epoch``). Read-only.

        The companion to :meth:`job_in_flight` for a caller that decides across slow work: the
        departure detector captures it before its apiserver read and re-checks it before recording,
        so a bring-up that ran under that read — recreating the very pod the read saw missing —
        invalidates the verdict instead of being invisible to it (slice 082).

        Capture it **before** asking :meth:`job_in_flight`, never after: the bump lands on the
        worker thread as the slot is acquired, so a job starting between the two reads would fold
        its own bump into a later baseline and vanish. See ``EnvGate.job_epoch``."""
        return self._gate.job_epoch(env_id)

    def resume_delete(self, env_id: str) -> None:
        """Re-submit a teardown for an env found ``op=delete`` on disk (startup delete-resume,
        R-004 — wired into ``run_pass``). Idempotent: a no-op when the env is gone / not
        ``op=delete``, or when any job is already in flight for it (the job slot serialises any
        slip-through, and a second departure for one teardown finds nothing left to forget)."""
        meta = self._meta.read(env_id)
        if meta is None or meta.op != EnvOp.delete:
            return
        if self._gate.in_flight(env_id) is not None:
            return  # a teardown is already running — nothing to resume
        logger.info("env %s delete-resume: re-submitting teardown", env_id)
        self._submit(self._teardown, env_id)

    def _teardown(self, env_id: str) -> None:
        """Delete every per-env object + the ZFS folder, then forget the env on both streams.

        Runs holding the env's job slot (``gate.job``) for its whole run, so no bring-up can be
        re-applying the objects underneath it (I2). Waits for the pod to actually be gone before
        removing the folder (R-003), and ``remove_env`` removes ``metadata.json`` last, so a
        failure before the folder is gone is a recorded error with the env still resumable. On the
        success path the gate entry is pruned (``discard``).

        Like a bring-up, a teardown **owns the stored issue list for its run**: it clears the list
        as its first act (clear rule 2) and appends its own failure. That is what bounds the list on
        the one path that retries itself — a teardown that cannot finish (a pod wedged Terminating,
        R-003) is re-submitted by the stuck-env pass's delete-resume every tick, forever, and an
        `op=delete` env can reach **no other clear**: `/start` refuses it, `/reset` refuses anything
        not `stopped`, and stop/kill — whose own clear rule 4 would otherwise reach it — refuse it
        `409`. Without the clear each retry appended another identical entry to a durable record no
        operator action can prune."""
        with self._gate.job(env_id, JobKind.teardown):
            try:
                try:
                    self._meta.clear_issues(env_id)
                except KeyError:
                    # `remove_env` unlinks metadata.json LAST, so a re-submitted teardown whose
                    # predecessor got that far finds no record. There is nothing to clear; the
                    # object deletes below are idempotent and still worth running.
                    pass
                self._teardown_locked(env_id)
                self._gate.discard(env_id)  # success only — prune the now-deleted env's gate entry
            except Exception:  # noqa: BLE001 — a teardown failure is recorded, not raised
                logger.exception("env %s teardown failed", env_id)
                # A curated detail, as the bring-up arm: the raw text stays in the log (#268).
                self._record_error(env_id, "environment teardown failed", _TEARDOWN_FAILED_DETAIL)

    def _teardown_locked(self, env_id: str) -> None:
        """The ordered teardown body, run under the job slot (see :meth:`_teardown`)."""
        pod_name = naming.pod_name(env_id)
        self._k8s.delete_pod(pod_name)
        # Wait for the pod to be actually gone before removing the folder — the worker's SIGTERM
        # handler may still be writing into state/ during the termination grace (R-003). On a
        # timeout, raise so the folder is NOT removed and the env stays resumable (delete-resume).
        if not self._k8s.wait_for_pod_gone(pod_name):
            raise RuntimeError(f"pod {pod_name} still terminating; deferring teardown")
        self._k8s.delete_service(naming.service_name(env_id))  # releases LB IP + DNS
        # The per-port HTTPS-offload front Services have generated names, so delete them by
        # marker — delete_front_services enumerates exactly this env's set (slice 026, CT-06).
        self._k8s.delete_front_services(env_id)
        self._k8s.delete_secret(naming.control_secret_name(env_id))
        self._k8s.delete_config_map(naming.env_config_map_name(env_id))
        self._reclaim_before_folder_wipe(env_id)
        # remove_env removes metadata.json LAST (D131), so a crash before it is gone leaves the env
        # resumable; the shared home is untouched (D061).
        self._storage.remove_env(env_id)
        self._reconciler.forget(env_id)
        logger.info("env %s deleted", env_id)

    # --- helpers -----------------------------------------------------------------------

    def _reclaim_before_folder_wipe(self, env_id: str) -> None:
        """Unregister the env's tunnel reservation ahead of a wipe of its folder (B5, slice 105).

        Both paths that clear the folder — a delete's ``remove_env`` and a reset's ``reset_env`` —
        remove the persisted ``code_tunnel.json``, and once it is gone nothing can ever unregister
        that reservation: the reaper and the orphan sweep both act on a file that is present. A
        failed reclaim must not block the operation, but it is the one miss no later pass can
        repair, so it is logged LOUD. Only these two force-reclaim inline; stop/kill leave the
        reservation to the reaper's linger window."""
        if self._reservations.reclaim_before_wipe(env_id):
            return
        logger.error(
            "env %s: tunnel reservation could NOT be reclaimed before its folder is wiped, so "
            "the reservation stays registered on the account until removed by hand",
            env_id,
        )

    def _record_tunnel_degrade(self, env_id: str, warning: EnvIssue | None) -> None:
        """Store the §10b cap-exhausted tunnel degrade, when the funnel produced one.

        Recorded BY THE ATTEMPT — after the rule-2 clear — because an entry appended at the entry
        point would be erased by that clear; and as a warning it survives the on-success error
        clear, so a green env still shows it (degrade over refuse)."""
        if warning is None:
            return
        logger.warning("env %s starts without a code-tunnel slot: %s", env_id, warning.detail)
        self._meta.append_issue(env_id, warning)

    def _service_subfolders(self, manifest: Manifest) -> list[str]:
        """The data subfolder to provision per manifest-declared catalog service — the service's
        own catalog key, which is what the composer hostPath-mounts (``PodComposer._volumes``).

        What is only pinned by test is this walk's own re-implementation of the
        ``ServiceSelector`` unwrap: diverge there, and the env gets either an orphan
        ``sidecars/<service>`` for a sidecar that was never composed, or a composed sidecar with
        no data directory."""
        return [
            entry.use if isinstance(entry, ServiceSelector) else entry
            for entry in manifest.services
        ]

    def _append_chown_warning(self, env_id: str, warning: tuple[str, str]) -> None:
        """Append one stored bring-up chown ``warning`` (state/ or work/, slice 110 T3). Timed —
        a bring-up-time outcome, unlike the live producers' ``time=None`` — and appended onto the
        existing ``EnvMetadata.issues`` list (no metadata.json shape change), so it rides the
        attempt's clear lifecycle like every other warning an attempt files about itself."""
        title, detail = warning
        self._meta.append_issue(
            env_id,
            EnvIssue(
                severity=IssueSeverity.warning,
                title=title,
                detail=detail,
                time=datetime.now(UTC),
            ),
        )

    def _record_attempt_error(
        self, env_id: str, generation: int, title: str, detail: str | None
    ) -> None:
        """Record a failed bring-up's error — unless a stop/kill/delete superseded the attempt, in
        which case it records nothing.

        The safe points abort without recording; between them lies the slow
        clone/manifest/chown region, and a Kill during a hanging clone is precisely what the manual
        tells the operator to reach for there. Such an attempt raising afterwards would append its
        entry *behind* the clear that Kill just ran (rule 4), leaving a deliberately stopped env
        carrying an ``error`` entry nothing but the next ``/start`` or ``/reset`` can drop (#210).
        The generation compared is the one the safe points compare.

        **The compare and the append are ONE unit against the record**, under the store's per-env
        lock (:meth:`MetadataStore.locked`) — the seam that exists for exactly this. Without it the
        two halves are serialised but not ordered: a recorder descheduled between them, for the
        whole of a Kill's supersede *and* its clear, still appends behind that clear. Reading the
        gate's generation under the store lock is the leaf in-memory query the store admits
        (``metadata.py``; the departure detector's ``job_epoch`` re-check is the same shape), and
        §6.6's ban on the other direction — a store write under the gate's short lock — is
        untouched. The reconcile stays outside the hold, so the env lock is still held across the
        store's own file IO and nothing else.

        A recorder that wins the lock *before* the supersede lands does record, and the Kill's own
        ``_clear_error_on_stop`` — serialised behind this hold — then drops what it wrote."""
        with self._meta.locked(env_id):
            if self._gate.generation(env_id) != generation:
                logger.warning(
                    "env %s bring-up failed after a stop/kill/delete superseded it; "
                    "not recorded (%s)",
                    env_id,
                    title,
                )
                return
            if not self._append_error(env_id, title, detail):
                return
        self._reconciler.reconcile(env_id)

    def _record_error(self, env_id: str, title: str, detail: str | None) -> None:
        """Append an ``error``-severity entry for a failed bring-up/teardown step (→ status
        ``error``) and reconcile. The attempt is over by the time this runs, so it appends to
        whatever that attempt already recorded rather than replacing it.

        Ungated: the teardown failure path records whatever it hit, superseded or not."""
        if self._append_error(env_id, title, detail):
            self._reconciler.reconcile(env_id)

    def _append_error(self, env_id: str, title: str, detail: str | None) -> bool:
        """Write one ``error``-severity entry — the store half both recorders share. ``False`` when
        the metadata is already gone (teardown removed the folder), the one case with nothing to
        flag and nothing to reconcile.

        ``detail`` is **operator-facing prose or nothing**, curated per exception class (#268): the
        card renders it and the store promotes it to the env's ``status_reason``, so whatever is
        passed here reaches the operator's chat. A ``str(exc)`` is only ever right where the
        exception is one this codebase raises and words for the operator — ``CatalogUnavailable``,
        ``ManifestInvalid`` — and never from a catch-all arm, whose httpx/k8s repr belongs to the
        ``logger.exception`` beside it and nowhere else."""
        try:
            self._meta.append_issue(
                env_id,
                EnvIssue(
                    severity=IssueSeverity.error,
                    title=title,
                    detail=detail,
                    time=datetime.now(UTC),
                ),
            )
        except KeyError:
            return False
        return True

    def _require_whitelisted(self, repo: str) -> None:
        owner = repo.split("/", 1)[0]
        if self._config.whitelisted(owner) is None:
            raise ProblemException(
                403,
                ProblemType.namespace_not_whitelisted,
                f"namespace {owner!r} is not whitelisted",
            )

    def _require_env(self, env_id: str) -> Environment:
        env = self._store.get(env_id)
        if env is None:  # the metadata we just wrote should always be readable
            # The problem below names no env — a ``ProblemException`` is rendered without a log
            # line, so this is the only record of WHICH env raced away, and ``create`` mints its id
            # in-process where the request carries none.
            logger.error("env %s: the record could not be read back after writing it", env_id)
            raise ProblemException(
                500,
                ProblemType.internal,
                "the environment could not be read back",
                detail=(
                    "KubeCoder could not read this environment's record back after writing it; "
                    "check the environment list to see whether the command took effect, and run "
                    "it again if it did not"
                ),
            )
        return env

    @staticmethod
    def _not_found(env_id: str) -> ProblemException:
        return ProblemException(404, ProblemType.not_found, f"environment {env_id!r} not found")

    @staticmethod
    def _conflict(env_id: str, detail: str) -> ProblemException:
        return ProblemException(409, ProblemType.conflict, detail)
