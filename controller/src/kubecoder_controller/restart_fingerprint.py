"""Restart-fingerprint extraction + delta detection (slice 006, D1/D2).

Detect which manifest edits need a pod restart by reducing **both** the freshly-composed
candidate and the running pod (+Service) to one small, fixed *restart fingerprint* and
comparing member-by-member. The deltas are the set of differing field classes.

One extractor (:func:`fingerprint`) runs identically over each side's ``(pod, service)`` pair,
yielding exactly six members (the only fields a manifest edit can change that require a pod
restart). Everything else — repo content, ``cwd``, ``ref``, ``setup``, ``preamble``, the
extra-repo list, ``packages`` — is **not** read, so a non-composition edit yields an empty
delta by construction (CT-05).

**Noise discipline (D1):** only the six explicit scalar/sorted members are compared — never a
deep pod-dict diff. k8s-applied defaults outside the six fields are ignored by construction;
within a field, scalars are compared (port *number*, parsed memory bytes, normalized cpu
millicores) and every list is sorted.

**Value-based resources (D2):** every resource quantity is normalized before compare — memory
via :func:`~kubecoder_controller.quantity.parse_quantity` (bytes), cpu via
:func:`~kubecoder_controller.quantity.parse_cpu` (millicores) — so a canonicalization-
equivalent quantity (``4Gi`` vs ``4096Mi``, ``1`` vs ``1000m``) yields **no** delta.

The k8s client hands the running pod/Service back as model objects in prod and as plain dicts
in the fake (``FakeCoreV1``); the extractor reads both via the tolerant ``live._get`` accessor
(or ``.to_dict()`` when present). The composed candidate is always plain dicts.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from kubecoder_contracts import RestartDeltaField

from .live import _get
from .podcomposer import CONTROL_PORT, ComposedEnv

CONTROL_PORT_NAME = "control"
CONTROL_TOKEN_ENV_VAR = "KUBECODER_CONTROL_TOKEN"
GH_TOKEN_ENV_VAR = "GH_TOKEN"
# The two fixed infra init containers PodComposer always appends; not catalog services.
_FIXED_INITS = {"home-seed", "worker-app"}


@dataclass(frozen=True)
class RestartFingerprint:
    """The six restart-needed members of a pod (+Service), value-normalized + sorted."""

    profile: tuple[str | None, tuple[tuple[str, tuple[tuple[str, int | str], ...]], ...]]
    memory: int | None
    services: tuple[tuple[str, tuple[int, ...]], ...]
    ports: tuple[tuple[str, int], ...]
    secrets: tuple[tuple[str, str], ...]
    github: str | None


def _as_dict(obj: Any) -> Any:
    """Normalize a k8s model object to a dict (the fake already hands back dicts)."""
    if obj is None or isinstance(obj, dict):
        return obj
    to_dict = getattr(obj, "to_dict", None)
    return to_dict() if callable(to_dict) else obj


def _dev_container(pod: Any, dev_container_name: str | None) -> Any:
    """The dev (main) container of a pod: matched by ``dev_container_name`` (the composed
    candidate's is ``containers[0]``), falling back to the container carrying the control port
    / named ``control``."""
    containers = _get(pod, "spec", "containers") or []
    if dev_container_name is not None:
        for c in containers:
            if _get(c, "name") == dev_container_name:
                return c
    for c in containers:
        for port in _get(c, "ports") or []:
            if (
                _get(port, "name") == CONTROL_PORT_NAME
                or _get(port, "containerPort") == CONTROL_PORT
                or _get(port, "container_port") == CONTROL_PORT
            ):
                return c
    return containers[0] if containers else None


def _normalized_resources(
    container: Any,
) -> tuple[tuple[str, tuple[tuple[str, int | str], ...]], ...]:
    """The dev container ``resources`` value-normalized + sorted, **excluding** memory (its
    own member). cpu → millicores, every other quantity → parsed bytes; an unknown/extended
    resource key that does not parse as a quantity is kept by its raw string value."""
    from .quantity import parse_cpu, parse_quantity

    resources = _get(container, "resources") or {}
    out: list[tuple[str, tuple[tuple[str, int | str], ...]]] = []
    for section in ("limits", "requests"):
        block = _get(resources, section) or {}
        normalized: list[tuple[str, int | str]] = []
        for key in sorted(block):
            if key == "memory":
                continue  # its own member
            raw = block[key]
            value: int | str
            if key == "cpu":
                value = parse_cpu(raw)
            else:
                try:
                    value = parse_quantity(raw)
                except (ValueError, TypeError):
                    value = raw  # unknown/extended resource: compare by raw value
            normalized.append((key, value))
        out.append((section, tuple(normalized)))
    return tuple(out)


def _memory(container: Any) -> int | None:
    from .quantity import parse_quantity

    raw = _get(container, "resources", "limits", "memory")
    return parse_quantity(raw) if raw is not None else None


def _ports(container: Any) -> tuple[tuple[str, int], ...]:
    """Sorted ``(name, port)`` of the dev container ports, minus the control port."""
    out: list[tuple[str, int]] = []
    for port in _get(container, "ports") or []:
        number = _get(port, "containerPort")
        if number is None:
            number = _get(port, "container_port")
        if number is None:
            continue  # a port with no number — nothing to compare
        name = _get(port, "name") or ""
        if name == CONTROL_PORT_NAME or number == CONTROL_PORT:
            continue
        out.append((name, int(number)))
    return tuple(sorted(out))


def _secrets(
    container: Any, catalog_secret_name: str
) -> tuple[tuple[str, str], ...]:
    """Sorted ``(env-var, catalog-key)`` for each dev-container env var projected from the
    catalog Secret, **excluding** the control token and ``GH_TOKEN`` (its own member)."""
    out: list[tuple[str, str]] = []
    for entry in _get(container, "env") or []:
        name = _get(entry, "name")
        if name in (CONTROL_TOKEN_ENV_VAR, GH_TOKEN_ENV_VAR):
            continue
        ref = _get(entry, "valueFrom", "secretKeyRef") or _get(
            entry, "value_from", "secret_key_ref"
        )
        if ref is None:
            continue
        secret_name = _get(ref, "name")
        if secret_name != catalog_secret_name:
            continue
        key = _get(ref, "key")
        out.append((name, key))
    return tuple(sorted(out))


def _github(container: Any, catalog_secret_name: str) -> str | None:
    """The ``GH_TOKEN`` projection's catalog key, or None (absent ↔ github level none)."""
    for entry in _get(container, "env") or []:
        if _get(entry, "name") != GH_TOKEN_ENV_VAR:
            continue
        ref = _get(entry, "valueFrom", "secretKeyRef") or _get(
            entry, "value_from", "secret_key_ref"
        )
        if ref is not None and _get(ref, "name") == catalog_secret_name:
            return _get(ref, "key")
    return None


def _service_expose_ports(service: Any) -> dict[str, list[int]]:
    """Group a Service's ``{name}-{port}`` ports back by catalog service name."""
    grouped: dict[str, list[int]] = {}
    for port in _get(service, "spec", "ports") or []:
        name = _get(port, "name") or ""
        svc_name, sep, suffix = name.rpartition("-")
        if not sep or not suffix.isdigit():
            continue  # an app port (manifest.ports), not a `{service}-{port}` expose port
        grouped.setdefault(svc_name, []).append(int(suffix))
    return grouped


def _services(pod: Any, service: Any) -> tuple[tuple[str, tuple[int, ...]], ...]:
    """Sorted ``(init_container_name, sorted(expose_ports))`` for each catalog-service init
    container, joining the Pod's init containers with the Service's ``{name}-{port}`` ports."""
    expose = _service_expose_ports(service)
    out: list[tuple[str, tuple[int, ...]]] = []
    for init in _get(pod, "spec", "initContainers") or _get(pod, "spec", "init_containers") or []:
        name = _get(init, "name")
        if name in _FIXED_INITS:
            continue
        out.append((name, tuple(sorted(expose.get(name, [])))))
    return tuple(sorted(out))


def fingerprint(
    pod: Any,
    service: Any,
    *,
    catalog_secret_name: str,
    dev_container_name: str | None = None,
) -> RestartFingerprint:
    """Reduce a ``(pod, service)`` pair to its six-member restart fingerprint."""
    pod = _as_dict(pod)
    service = _as_dict(service)
    container = _dev_container(pod, dev_container_name)
    image = _get(container, "image")
    return RestartFingerprint(
        profile=(image, _normalized_resources(container)),
        memory=_memory(container),
        services=_services(pod, service),
        ports=_ports(container),
        secrets=_secrets(container, catalog_secret_name),
        github=_github(container, catalog_secret_name),
    )


def fingerprint_from_composed(
    composed: ComposedEnv, *, catalog_secret_name: str
) -> RestartFingerprint:
    """Fingerprint the candidate. Its dev container is ``spec.containers[0]``."""
    return fingerprint(
        composed.pod, composed.service, catalog_secret_name=catalog_secret_name
    )


def compute_restart_deltas(
    running: RestartFingerprint, candidate: RestartFingerprint
) -> list[RestartDeltaField]:
    """The sorted set of differing fingerprint members (the restart-needed deltas)."""
    deltas: list[RestartDeltaField] = []
    if running.profile != candidate.profile:
        deltas.append(RestartDeltaField.profile)
    if running.services != candidate.services:
        deltas.append(RestartDeltaField.services)
    if running.ports != candidate.ports:
        deltas.append(RestartDeltaField.ports)
    if running.secrets != candidate.secrets:
        deltas.append(RestartDeltaField.secrets)
    if running.github != candidate.github:
        deltas.append(RestartDeltaField.github)
    if running.memory != candidate.memory:
        deltas.append(RestartDeltaField.memory)
    return sorted(deltas)
