"""RenameService — the optional, durable display-name set/clear path (slice 052, controller-api.md).

``POST /environments/{envId}/rename`` gives an env an optional display name: trim → classify a
clear → validate → guard (404 unknown / 409 deleting) → enforce cross-env uniqueness (the canonical
``ProblemType.name_conflict`` slug, distinct from the deleting-state ``conflict`` so the bot tells
the two 409s apart) → persist on the durable ``metadata.json`` → reconcile → best-effort push the
new name to a *running* env's worker so the live pod's runtime file updates without a restart.
The trim, the format check and the uniqueness check are module functions
(:func:`normalize_display_name`, :func:`require_unique_label`) because a create that names its env
is held to the same rules (``EnvironmentService.create``).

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

import logging
from collections.abc import Callable

from kubecoder_contracts import Environment, EnvStatus, ProblemType

from .auth import read_control_token
from .errors import ProblemException
from .k8s import K8sClient
from .live import LiveCache
from .metadata import MetadataStore
from .store import EnvironmentStore
from .worker_client import WorkerClient

logger = logging.getLogger(__name__)

# The display-name length cap (A4). A trimmed name longer than this is rejected 422.
MAX_NAME_LENGTH = 64


def require_display_name(trimmed: str, what: str) -> None:
    """The display-name rule (A4) over an already-trimmed, non-empty value: refuse
    ``422 validation-error`` past :data:`MAX_NAME_LENGTH` characters or on a control character.
    ``what`` names the field in the refusal."""
    if len(trimmed) > MAX_NAME_LENGTH:
        raise ProblemException(
            422,
            ProblemType.validation_error,
            f"{what} must be at most {MAX_NAME_LENGTH} characters",
        )
    # ``str.isprintable()`` rejects a newline / tab / control char while allowing interior ASCII
    # spaces (A4) — exactly the single-line, prompt-safe rule we want.
    if not trimmed.isprintable():
        raise ProblemException(
            422, ProblemType.validation_error, f"{what} must not contain control characters"
        )


def normalize_display_name(raw: str) -> str | None:
    """An env's display name as stored, from what a caller sent: trimmed, and ``None`` when that
    leaves nothing — a blank name is no name. A non-blank one is held to
    :func:`require_display_name`."""
    trimmed = raw.strip()
    if not trimmed:
        return None
    require_display_name(trimmed, "display name")
    return trimmed


def require_unique_label(meta: MetadataStore, env_id: str, name: str) -> None:
    """Refuse ``409 name-conflict`` when ``name`` casefold-matches the display label (its name if
    set, else its env_id) of any env but ``env_id``, the one being named: no two envs render the
    same label."""
    target = name.casefold()
    for other_id in meta.list_env_ids():
        if other_id == env_id:
            continue
        other = meta.read(other_id)
        if other is None:
            continue
        if target == (other.name or other_id).casefold():
            raise ProblemException(
                409,
                ProblemType.name_conflict,
                "display name is already in use by another environment",
            )


class RenameService:
    def __init__(
        self,
        metadata_store: MetadataStore,
        store: EnvironmentStore,
        cache: LiveCache,
        k8s: K8sClient,
        worker_client: WorkerClient,
        *,
        reconcile: Callable[[str], None],
    ) -> None:
        self._meta = metadata_store
        self._store = store
        self._cache = cache
        self._k8s = k8s
        self._worker = worker_client
        self._reconcile = reconcile

    def validate_and_persist(self, env_id: str, raw_name: str) -> Environment:
        """Trim → classify clear → validate → guard → uniqueness → persist → reconcile (the
        blocking phase).

        Returns the post-persist ``Environment`` snapshot. The best-effort live push is a separate
        async step (:meth:`push`), driven by the route after this off-thread phase completes."""
        name = normalize_display_name(raw_name)

        meta = self._meta.read(env_id)
        if meta is None:
            raise ProblemException(404, ProblemType.not_found, f"environment {env_id!r} not found")

        env = self._store.get(env_id)
        if env is not None and env.status == EnvStatus.deleting:
            raise ProblemException(409, ProblemType.conflict, "environment is deleting")

        if name is not None:
            require_unique_label(self._meta, env_id, name)

        # Persist (set or clear). A persist to the env's own current value is harmless — a
        # self-rename to the same name (or a clear when already unset) is a no-op but still
        # persist-idempotent, with no distinct status (A3). ``set_name`` raises ``KeyError`` if the
        # record vanished mid-rename (teardown race) → 404, since the env is gone.
        try:
            self._meta.set_name(env_id, name)
        except KeyError as exc:
            raise ProblemException(
                404, ProblemType.not_found, f"environment {env_id!r} not found"
            ) from exc

        logger.info("env %s renamed to %r", env_id, name)

        renamed = self._store.get(env_id)
        if renamed is None:  # vanished after the persist — treat as gone
            raise ProblemException(404, ProblemType.not_found, f"environment {env_id!r} not found")

        # The persisted name is what a subscriber must be shown, so the reconcile runs HERE and not
        # after :meth:`push`: that push is best-effort and swallows every failure (CT-07), which is
        # precisely the case where the pod's runtime file is stale and the pushed record is the
        # correct copy. Takes no metadata env lock here (the ordering invariant in
        # ``change_reconciler.py``); the persist above released its own.
        self._reconcile(env_id)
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

    def _resolve_running(self, env_id: str) -> tuple[str, str] | None:
        """(pod IP, control token) for a RUNNING env, or ``None`` when the push must be skipped.

        Unlike ``sessions._resolve`` this NEVER raises — a not-running / IP-less / token-less env is
        simply ``None`` (skip the push, CT-07). An UNREADABLE token is token-less too:
        ``read_control_token`` is fail-closed, so a Secret-read failure skips the push rather than
        failing the rename route, which resolves outside :meth:`push`'s swallow-everything try."""
        env = self._store.get(env_id)
        if env is None or env.status != EnvStatus.running:
            return None
        pod = self._cache.get_pod(env_id)
        if pod is None or not pod.pod_ip:
            return None
        token = read_control_token(self._k8s, env_id)
        if token is None:
            return None
        return pod.pod_ip, token
