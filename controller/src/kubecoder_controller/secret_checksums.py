"""The checksums of the Secret values an environment's pod reads only at its start.

A variable — by ``secretKeyRef`` or ``envFrom`` — and a file mounted by ``subPath`` hold the value
the Secret had when the container started, whatever it holds by now. So every env pod carries, in
:data:`~.constants.SECRET_CHECKSUMS_ANNOTATION`, one checksum per such value, keyed by the Secret's
name and the key in it, taken from what the composed pod **references** rather than from the
manifest: a reference a container of the deployment's catalogs brings along counts too
(:func:`~.live.start_secret_references`). Two things are left out: a Secret volume mounted whole
(``secretFiles``), which the kubelet refreshes in place, and the env's own control Secret, whose
values the controller keeps as they are.

The boot roll reads them back (:func:`changed_secrets`) and restarts each running env that started
with another value than the cluster holds by then.

**This is the one place the controller reads a Secret's value that is not its own**, and it keeps
nothing but the checksum: no value is stored, and neither a value nor the key nor a checksum
reaches a log line.

**Every environment can read every pod's annotations**, so a checksum must not let its reader test a
guess. Each is an HMAC under a random key of the env's own, which stands in the control Secret alone
(:data:`~.auth.SECRET_CHECKSUM_KEY`) and reaches no container. The Secret's name and the key are
part of what is signed, so two references holding one value do not show it either.
"""

from __future__ import annotations

import hmac
import json
import logging
from collections.abc import Iterator, Set
from typing import Any

from . import naming
from .auth import ControlSecretUnreadable, read_control_secret_or_raise
from .constants import SECRET_CHECKSUMS_ANNOTATION
from .k8s import K8sClient
from .live import LivePod, start_secret_references

logger = logging.getLogger(__name__)


def secret_checksums(
    k8s: K8sClient, env_id: str, references: Set[tuple[str, str | None]], checksum_key: str
) -> dict[str, dict[str, str]]:
    """The checksum of what each of ``references`` holds in the cluster now, by Secret name and key.
    What cannot be read has no entry."""
    checksums: dict[str, dict[str, str]] = {}
    for name, key, value in _values(k8s, env_id, references, unread="it goes without a checksum"):
        checksums.setdefault(name, {})[key] = _checksum(checksum_key, name, key, value)
    return checksums


def stamp_secret_checksums(
    k8s: K8sClient, env_id: str, pod: dict[str, Any], checksum_key: str
) -> None:
    """Annotate the composed ``pod`` with the checksum of each value it reads only at its start."""
    checksums = secret_checksums(k8s, env_id, start_secret_references(pod), checksum_key)
    pod["metadata"]["annotations"][SECRET_CHECKSUMS_ANNOTATION] = json.dumps(
        checksums, sort_keys=True
    )


def changed_secrets(k8s: K8sClient, env_id: str, pod: LivePod) -> list[str]:
    """Each value the running ``pod`` read at its start that is not the one the cluster holds now,
    as ``<Secret>/<key>`` for the log. A value the pod carries no checksum of is among them, and
    says so: the pod is older than the checksums, or the value could not be read for it then.

    **What cannot be compared counts as unchanged**, with a warning that names it: a Secret or a key
    that cannot be read now, and every value of the env where its checksum key cannot be."""
    if not pod.start_secrets:
        return []
    started: dict[str, dict[str, str]] = json.loads(pod.secret_checksums or "{}")
    try:
        checksum_key = read_control_secret_or_raise(k8s, env_id).checksum_key
    except ControlSecretUnreadable as exc:
        logger.warning(
            "env %s: %s, so its secrets cannot be compared; they count as unchanged", env_id, exc
        )
        return []
    if checksum_key is None and started:
        logger.warning(
            "env %s: Secret %s holds no checksum key, so its secrets cannot be compared; they "
            "count as unchanged",
            env_id,
            naming.control_secret_name(env_id),
        )
        return []
    # An ``envFrom`` names no key, so one that was there at the start and is gone now is asked for
    # by name, or its absence would go unsaid.
    references = pod.start_secrets | {
        (name, key)
        for name, whole in pod.start_secrets
        if whole is None
        for key in started.get(name, {})
    }
    changed = []
    for name, key, value in _values(k8s, env_id, references, unread="it counts as unchanged"):
        before = started.get(name, {}).get(key)
        if before is None:
            changed.append(f"{name}/{key} (no checksum on the pod)")
        elif before != _checksum(checksum_key, name, key, value):
            changed.append(f"{name}/{key}")
    return changed


def _values(
    k8s: K8sClient, env_id: str, references: Set[tuple[str, str | None]], *, unread: str
) -> Iterator[tuple[str, str, str]]:
    """``(Secret name, key, value)`` for each of ``references`` but the env's own control Secret's,
    as the cluster holds it now, the value in the base64 the API returns.

    **Never raises.** A Secret that cannot be read, or a key it does not hold, is a warning, which
    ends on what that means to the caller (``unread``)."""
    for name in sorted({secret for secret, _ in references} - {naming.control_secret_name(env_id)}):
        try:
            secret = k8s.get_secret(name)
        except Exception as exc:  # noqa: BLE001 — an unreadable Secret costs its values, no more
            # The status or the type alone: an exception's own text can quote what it failed on.
            reason = getattr(exc, "status", None) or type(exc).__name__
            logger.warning(
                "env %s: Secret %s could not be read (%s); %s", env_id, name, reason, unread
            )
            continue
        if secret is None:
            logger.warning("env %s: Secret %s does not exist; %s", env_id, name, unread)
            continue
        data = secret.data or {}
        keys = {key for secret_name, key in references if secret_name == name and key is not None}
        if (name, None) in references:
            keys |= data.keys()
        for key in sorted(keys):
            value = data.get(key)
            if value is None:
                logger.warning("env %s: Secret %s holds no key %s; %s", env_id, name, key, unread)
                continue
            yield name, key, value


def _checksum(checksum_key: str, name: str, key: str, value: str) -> str:
    """``value`` is the base64 text the API returns, which it writes one way for one value. Neither
    a Secret's name nor a key can hold a ``/`` or a ``=``, so no two messages are the same."""
    return hmac.digest(checksum_key.encode(), f"{name}/{key}={value}".encode(), "sha256").hex()
