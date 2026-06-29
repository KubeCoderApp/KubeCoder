"""RenameService — the optional, durable display-name set/clear path (slice 052, controller-api.md).

``POST /environments/{envId}/rename`` gives an env an optional display name: trim → classify a
clear → validate → guard (404 unknown / 409 deleting) → enforce cross-env uniqueness (a distinct
controller-LOCAL ``name-conflict`` slug — NOT a ``ProblemType`` member, so it stays off the worker
Go-codegen closure, A1/D112) → persist on the durable ``metadata.json`` → best-effort push the new
name to a *running* env's worker so the live pod's runtime file updates without a restart.

The persist is the source of truth; the live push is a best-effort cache refresh. The push is
attempted ONLY when the env is running and EVERY push failure is logged and swallowed — the rename
still returns 200 (CT-07). It therefore does NOT reuse ``sessions._resolve`` (which raises on
not-running); it resolves leniently and try/excepts the whole push.

The validate + persist are blocking (disk + k8s), so the route runs them off the loop via
``anyio.to_thread``; the worker push is async ``httpx``. The push authenticates with the per-env
CONTROL token (A2b) — the standard surface-③ bearer, read back from the ``{env_id}-control`` Secret
at call time (no DB), distinct from the self-action token (the per-hop-token invariant).
"""

from __future__ import annotations

import base64
import logging

from kubecoder_contracts import Environment, EnvStatus, ProblemType

from . import naming
from .errors import ProblemException
from .k8s import K8sClient
from .live import LiveCache
from .metadata import MetadataStore
from .sessions import CONTROL_TOKEN_KEY
from .store import EnvironmentStore
from .worker_client import WorkerClient

logger = logging.getLogger(__name__)

# The CT-08 uniqueness 409 carries this exact wire ``type`` slug. It is a controller-LOCAL constant,
# NOT a ``ProblemType`` enum member: ``ProblemType`` is merged into the worker Go-codegen closure,
# so adding a member would break the no-Go-regen criteria (A1/CN-01). The deleting-state 409 keeps
# the existing ``conflict`` slug, so the bot can distinguish the two 409s.
NAME_CONFLICT = "name-conflict"

# The display-name length cap (A4). A trimmed name longer than this is rejected 422.
MAX_NAME_LENGTH = 64


class RenameService:
    def __init__(
        self,
        metadata_store: MetadataStore,
        store: EnvironmentStore,
        cache: LiveCache,
        k8s: K8sClient,
        worker_client: WorkerClient,
    ) -> None:
        self._meta = metadata_store
        self._store = store
        self._cache = cache
        self._k8s = k8s
        self._worker = worker_client

    def validate_and_persist(self, env_id: str, raw_name: str) -> Environment:
        """Trim → classify clear → validate → guard → uniqueness → persist (the blocking phase).

        Returns the post-persist ``Environment`` snapshot. The best-effort live push is a separate
        async step (:meth:`push`), driven by the route after this off-thread phase completes."""
        trimmed = raw_name.strip()
        clear = trimmed == ""

        if not clear:
            if len(trimmed) > MAX_NAME_LENGTH:
                raise ProblemException(
                    422,
                    ProblemType.validation_error,
                    f"display name must be at most {MAX_NAME_LENGTH} characters",
                )
            # ``str.isprintable()`` rejects a newline / tab / control char while allowing interior
            # ASCII spaces (A4) — exactly the single-line, prompt-safe rule we want.
            if not trimmed.isprintable():
                raise ProblemException(
                    422,
                    ProblemType.validation_error,
                    "display name must not contain control characters",
                )

        meta = self._meta.read(env_id)
        if meta is None:
            raise ProblemException(
                404, ProblemType.not_found, f"environment {env_id!r} not found"
            )

        env = self._store.get(env_id)
        if env is not None and env.status == EnvStatus.deleting:
            raise ProblemException(
                409, ProblemType.conflict, "environment is deleting"
            )

        if not clear:
            self._reject_collision(env_id, trimmed)

        # Persist (set or clear). A persist to the env's own current value is harmless — a
        # self-rename to the same name (or a clear when already unset) is a no-op but still
        # persist-idempotent, with no distinct status (A3). ``set_name`` raises ``KeyError`` if the
        # record vanished mid-rename (teardown race) → 404, since the env is gone.
        try:
            self._meta.set_name(env_id, None if clear else trimmed)
        except KeyError as exc:
            raise ProblemException(
                404, ProblemType.not_found, f"environment {env_id!r} not found"
            ) from exc

        logger.info("env %s renamed to %r", env_id, None if clear else trimmed)

        renamed = self._store.get(env_id)
        if renamed is None:  # vanished after the persist — treat as gone
            raise ProblemException(
                404, ProblemType.not_found, f"environment {env_id!r} not found"
            )
        return renamed

    async def push(self, env_id: str, name: str | None) -> None:
        """Best-effort live push to a RUNNING env's worker (CT-07). Skipped when not running / no
        pod IP / no control token, and ANY failure (unreachable, non-2xx, timeout, any exception)
        is logged and swallowed — the rename already persisted. ``name`` is the trimmed value, or
        ``None`` for a clear (sent to the worker as ``""``)."""
        resolved = self._resolve_running(env_id)
        if resolved is None:
            return  # not running / no IP / no token — the name lands on the next bring-up
        pod_ip, control_token = resolved
        try:
            await self._worker.set_env_name(pod_ip, control_token, "" if name is None else name)
        except Exception as exc:  # noqa: BLE001 — best-effort: ANY push failure is non-fatal (CT-07)
            logger.warning("env %s live name push failed: %s", env_id, exc)

    # --- helpers -----------------------------------------------------------------------

    def _reject_collision(self, env_id: str, trimmed: str) -> None:
        """Refuse 409 ``name-conflict`` when ``trimmed`` casefold-matches another env's display
        label (its name if set, else its env_id). Excludes the env being renamed so a self-rename to
        the own current name never self-conflicts; a clear never reaches here (always allowed)."""
        target = trimmed.casefold()
        for other_id in self._meta.list_env_ids():
            if other_id == env_id:
                continue
            other = self._meta.read(other_id)
            if other is None:
                continue
            label = other.name or other_id
            if target == label.casefold():
                raise ProblemException(
                    409,
                    NAME_CONFLICT,
                    "display name is already in use by another environment",
                )

    def _resolve_running(self, env_id: str) -> tuple[str, str] | None:
        """(pod IP, control token) for a RUNNING env, or ``None`` when the push must be skipped.

        Unlike ``sessions._resolve`` this NEVER raises — a not-running / IP-less / token-less env is
        simply ``None`` (skip the push, CT-07)."""
        env = self._store.get(env_id)
        if env is None or env.status != EnvStatus.running:
            return None
        pod = self._cache.get_pod(env_id)
        if pod is None or not pod.pod_ip:
            return None
        token = self._control_token(env_id)
        if token is None:
            return None
        return pod.pod_ip, token

    def _control_token(self, env_id: str) -> str | None:
        secret = self._k8s.get_secret(naming.control_secret_name(env_id))
        raw = (getattr(secret, "data", None) or {}).get(CONTROL_TOKEN_KEY) if secret else None
        if not raw:
            return None
        return base64.b64decode(raw).decode("utf-8")
