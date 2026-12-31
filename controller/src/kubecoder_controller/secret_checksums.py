"""The checksums of the Secret values an environment's pod reads only at its start.

A variable — by ``secretKeyRef`` or ``envFrom`` — and a file mounted by ``subPath`` hold the value
the Secret had when the container started, whatever it holds by now. So every env pod carries, in
:data:`~.constants.SECRET_CHECKSUMS_ANNOTATION`, one checksum per such value, keyed by the Secret's
name and the key in it, taken from what the composed pod **references** rather than from the
manifest: a reference a container of the deployment's catalogs brings along counts too. Two things
are left out: a Secret volume mounted whole (``secretFiles``), which the kubelet refreshes in place,
and the env's own control Secret, whose values the controller keeps as they are.

**This is the one place the controller reads a Secret's value that is not its own**, and it keeps
nothing but the checksum: no value is stored, and neither a value nor the key reaches a log line.

**Every environment can read every pod's annotations**, so a checksum must not let its reader test a
guess. Each is an HMAC under a random key of the env's own, which stands in the control Secret alone
(:data:`~.auth.SECRET_CHECKSUM_KEY`) and reaches no container. The Secret's name and the key are
part of what is signed, so two references holding one value do not show it either.
"""

from __future__ import annotations

import hmac
import json
import logging
from typing import Any

from . import naming
from .constants import SECRET_CHECKSUMS_ANNOTATION
from .k8s import K8sClient

logger = logging.getLogger(__name__)


def start_references(env_id: str, pod: dict[str, Any]) -> set[tuple[str, str | None]]:
    """Each ``(Secret name, key)`` whose value a container of the composed ``pod`` reads only at its
    start. The key is ``None`` for an ``envFrom``, which reads every key the Secret holds."""
    spec = pod["spec"]
    secret_volumes = {v["name"]: v["secret"] for v in spec["volumes"] if "secret" in v}
    found: set[tuple[str, str | None]] = set()
    for container in (*spec["initContainers"], *spec["containers"]):
        for entry in container.get("env") or []:
            ref = (entry.get("valueFrom") or {}).get("secretKeyRef")
            if ref:
                found.add((ref["name"], ref["key"]))
        for source in container.get("envFrom") or []:
            ref = source.get("secretRef")
            if ref:
                found.add((ref["name"], None))
        for mount in container.get("volumeMounts") or []:
            volume = secret_volumes.get(mount["name"])
            if volume and mount.get("subPath"):
                found.update(
                    (volume["secretName"], item["key"])
                    for item in volume["items"]
                    if item["path"] == mount["subPath"]
                )
    control_secret = naming.control_secret_name(env_id)
    return {reference for reference in found if reference[0] != control_secret}


def secret_checksums(
    k8s: K8sClient, env_id: str, references: set[tuple[str, str | None]], checksum_key: str
) -> dict[str, dict[str, str]]:
    """The checksum of what each of ``references`` holds in the cluster now, by Secret name and key.

    **Never raises.** A Secret that cannot be read, or a key it does not hold, is a warning and has
    no entry."""
    checksums: dict[str, dict[str, str]] = {}
    for name in sorted({secret for secret, _ in references}):
        try:
            secret = k8s.get_secret(name)
        except Exception as exc:  # noqa: BLE001 — an unreadable Secret costs the checksums, no more
            # The status or the type alone: an exception's own text can quote what it failed on.
            reason = getattr(exc, "status", None) or type(exc).__name__
            logger.warning(
                "env %s: Secret %s could not be read (%s); its values have no checksum",
                env_id,
                name,
                reason,
            )
            continue
        if secret is None:
            logger.warning(
                "env %s: Secret %s does not exist; its values have no checksum", env_id, name
            )
            continue
        data = secret.data or {}
        keys = {key for secret_name, key in references if secret_name == name and key is not None}
        if (name, None) in references:
            keys |= data.keys()
        checksums[name] = {}
        for key in sorted(keys):
            value = data.get(key)
            if value is None:
                logger.warning(
                    "env %s: Secret %s holds no key %s; it has no checksum", env_id, name, key
                )
                continue
            checksums[name][key] = _checksum(checksum_key, name, key, value)
    return checksums


def stamp_secret_checksums(
    k8s: K8sClient, env_id: str, pod: dict[str, Any], checksum_key: str
) -> None:
    """Annotate the composed ``pod`` with the checksum of each value it reads only at its start."""
    checksums = secret_checksums(k8s, env_id, start_references(env_id, pod), checksum_key)
    pod["metadata"]["annotations"][SECRET_CHECKSUMS_ANNOTATION] = json.dumps(
        checksums, sort_keys=True
    )


def _checksum(checksum_key: str, name: str, key: str, value: str) -> str:
    """``value`` is the base64 text the API returns, which it writes one way for one value. Neither
    a Secret's name nor a key can hold a ``/`` or a ``=``, so no two messages are the same."""
    return hmac.digest(checksum_key.encode(), f"{name}/{key}={value}".encode(), "sha256").hex()
