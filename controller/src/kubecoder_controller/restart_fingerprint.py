"""Restart-fingerprint extraction + delta detection (slice 006, D1/D2).

Detect which manifest edits need a pod restart by reducing **both** the freshly-composed
candidate and the running pod (+Service) to one small, fixed *restart fingerprint* and
comparing member-by-member. The differing members are named to the operator as prose — one phrase
per member over the closed :data:`RESTART_REASON_PHRASES` vocabulary — and the members themselves
never leave this module.

One extractor (:func:`fingerprint`) runs identically over each side's ``(pod, service)`` pair,
yielding exactly twelve members (the only fields a manifest edit can change that require a pod
restart) — the original six, a ``tools`` member for manifest tool sidecars (slice 023, D6), a
``shared_repos`` member for the shared-repo mount set (slice 058, D122), an ``env`` member for
the merged profile+manifest plain env set (slice 102, D167), — slice 064 — a ``home_overlays``
member for the home overlay stack and a ``kube_access`` member for the projected kubeconfig set,
and an ``image_builder`` member for the builder sidecar's chart-supplied content (slice 140).
Everything else — repo content, ``cwd``, ``ref``, ``setup``, ``preamble``, the *ordinary*
extra-repo list, ``packages`` — is **not** read, so a non-composition edit (incl. an ordinary
extra add/remove) yields an empty delta by construction (CT-05/RE-01).

**The image builder (slice 140):** the builder is a controller-emitted, unannotated sidecar, so its
*presence* already lands in ``services`` — which compares name and ports only, and the builder has
no ports. That is enough for the manifest opt-in (an add/remove is a membership change) but not for
what the chart supplies: the builder's image, its resource limits, and the executor flag list that
rides as trailing argv on its container command. All three are chart-tunable precisely so changing
one never ships a worker release, and all three are read once at container start — without a member
of their own, an edited flag (or a raised memory limit) would reach only the environments that
happened to restart for some other reason. So the builder's ``(image, command, resources)`` is its
own member.

**Noise discipline (D1):** only the twelve explicit scalar/sorted members are compared — never a
deep pod-dict diff. k8s-applied defaults outside those fields are ignored by construction;
within a field, scalars are compared (port *number*, parsed memory bytes, normalized cpu
millicores) and every list is sorted.

**Tool vs catalog-service classification (slice 023, D6):** tool sidecars and catalog-service
sidecars are both non-fixed init containers, so the composer stamps a controller-internal pod
annotation (``kubecoder.local/tool-sidecars``) listing the tool names. The fingerprint reads
that set from both sides (order-independently) so tools land in the ``tools`` member and never
in ``services``.

**Shared-repo mount set (slice 058, D122):** a shared repo changes the pod's mount set (it adds a
hostPath overmount at ``/work/<path>``), so an add/remove/toggle must restart. The composer stamps
the sorted ``"<path>=<repo-slug>"`` pairs on a second controller-internal pod annotation
(``kubecoder.local/shared-repos``), read here from both sides (order-independently) as the
``shared_repos`` member. An ordinary (non-shared) extra never touches the annotation → no delta
(RE-01); empty==empty for a pre-slice pod (no spurious first-sync restart).

**Merged plain env (slice 102, D167):** a dev-container env var is baked into the pod spec, so a
running pod cannot absorb an ``env`` change in place — the merged profile+manifest set is the
``env`` member and a change to it restarts (deliberately unlike D147's ``instructions``, which
rides ``env.json`` on the ConfigMap and is therefore invisible here *by construction*, not by an
exclusion rule). No composer annotation is needed: unlike ``tools``/``shared_repos``, the values
are literally present on the running dev container, so one extractor reads both sides. The user's
entries are told apart from the platform block around them by :func:`_env` — see its rationale.

**Home overlays + kube access (slice 064, R5/R6):** a manifest/toolchain ``home_overlays`` entry
and an effective ``kubeDevWrite``/``kubePrdWrite`` grant both reach the pod as *mounts* — a
hostPath overlay at ``$HOME/<dir>`` and a read-only per-file kubeconfig subPath under
``$HOME/.kube`` — so neither is visible in any member above. They are read here from the dev
container's mount set, which **narrows** the module's older blanket ("volumes/volumeMounts never
participate") to exactly two named, closed slices of it: the *direct children* of the home root
(located via the ``home`` base mount, so the configured home path is never re-spelled here) and
the three fixed kubeconfig projection volume names. Everything else the composer mounts —
the unconditional emptyDirs, the ImageVolumes, ``/work``, the shared-repo overmounts (read
through their annotation instead) — still participates in nothing. A composer-stamped annotation
(the ``shared_repos`` seam) would have needed the OPPOSITE migration argument: the overlay stack
is never empty, so a pod predating the annotation would report a spurious delta on its first sync,
where reading the mounts a running pod genuinely carries reports none.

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

from kubecoder_contracts import is_platform_env_name

from .live import _get
from .podcomposer import (
    CONTROL_PORT,
    HOME_VOLUME_NAME,
    IMAGE_BUILDER_CONTAINER_NAME,
    KUBECONFIG_BASE_KEY,
    KUBECONFIG_DEV_WRITE_KEY,
    KUBECONFIG_PRD_WRITE_KEY,
    SHARED_REPOS_ANNOTATION,
    TOOL_SIDECARS_ANNOTATION,
    ComposedEnv,
)

CONTROL_PORT_NAME = "control"
CONTROL_TOKEN_ENV_VAR = "KUBECODER_CONTROL_TOKEN"
GH_TOKEN_ENV_VAR = "GH_TOKEN"
# The controller injects an authoritative parity ``HOME`` onto every tool sidecar (D117); it is
# ALWAYS the same constant (a user-set tool HOME never wins), so it carries no restart signal.
# Excluding it from ``_tool_content``'s tool-env tuple keeps a tool differing ONLY by the parity
# HOME from tripping a spurious ``tools`` delta on the next sync of an otherwise-unchanged env,
# while author-supplied ``tool.env`` (and any other env) still fingerprints (A1).
HOME_ENV_VAR = "HOME"
# The three kubeconfig projection volumes (D085) — the base ``config`` every env gets plus the two
# write files gated on the effective grants. A CLOSED set of composer-owned names, not a name
# prefix: classifying by prefix is what the ``sharedrepo-`` naming exists to avoid.
_KUBECONFIG_VOLUMES = frozenset(
    {KUBECONFIG_BASE_KEY, KUBECONFIG_DEV_WRITE_KEY, KUBECONFIG_PRD_WRITE_KEY}
)
# The fixed infra init container PodComposer always appends; not a catalog service. (The worker is
# now a read-only ImageVolume, not a staging init container — D121; a legacy pre-slice pod still
# carrying that retired staging init therefore leaks it into ``services`` on its first sync, a
# one-time intended migration onto the ImageVolume model.)
_FIXED_INITS = {"home-seed"}

# A tool sidecar's value-normalized content tuple type (image/workingDir/env/resources), paired with
# its name in the sorted ``tools`` member.
_ToolContent = tuple[
    tuple[str, str | None],  # ("image", image)
    tuple[str, str | None],  # ("workingDir", working_dir)
    tuple[str, tuple[tuple[str, str], ...]],  # ("env", sorted (name, value))
    tuple[str, tuple[tuple[str, tuple[tuple[str, int | str], ...]], ...]],  # ("resources", …)
]

# The image-builder sidecar's chart-supplied content (slice 140): its image, its command (whose
# tail is the executor flag list) and its value-normalized resource limits.
_BuilderContent = tuple[
    str | None,
    tuple[str, ...],
    tuple[tuple[str, tuple[tuple[str, int | str], ...]], ...],
]


@dataclass(frozen=True)
class RestartFingerprint:
    """The twelve restart-needed members of a pod (+Service), value-normalized + sorted: the
    original six, ``tools`` for manifest tool sidecars (slice 023, D6), ``shared_repos`` for
    the shared-repo mount set (slice 058, D122), ``env`` for the merged profile+manifest
    plain env set (slice 102, D167), ``home_overlays`` / ``kube_access`` for the two
    mount-carried classes (slice 064, R5/R6), and ``image_builder`` for the builder sidecar's
    chart-supplied image + executor flags + resource limits (slice 140)."""

    profile: tuple[str | None, tuple[tuple[str, tuple[tuple[str, int | str], ...]], ...]]
    memory: int | None
    services: tuple[tuple[str, tuple[int, ...]], ...]
    ports: tuple[tuple[str, int], ...]
    secrets: tuple[tuple[str, str], ...]
    github: str | None
    tools: tuple[tuple[str, _ToolContent], ...]
    shared_repos: frozenset[str]
    env: tuple[tuple[str, str], ...]
    home_overlays: frozenset[str]
    kube_access: frozenset[str]
    image_builder: _BuilderContent | None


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


def _env(container: Any) -> tuple[tuple[str, str], ...]:
    """Sorted ``(name, value)`` of the dev container's **user** env vars: the merged setup-wide
    profile + per-project manifest plain ``env`` (D167). R5's member — these values are baked into
    the pod spec, so a change to them only takes effect by recreating the pod.

    The complement of :func:`_secrets`/:func:`_github`, which read the same env list for their
    ``secretKeyRef`` entries. Two filters isolate the user's set from the platform block
    ``PodComposer._dev_env`` composes around it:

    * **no** ``valueFrom`` — which drops every ``secretKeyRef`` (the control + env-self tokens,
      ``GH_TOKEN``, the manifest's own named secrets), each of which fingerprints through its own
      member or is deliberately excluded there;
    * a name that is not platform-owned by ``is_platform_env_name`` — the SAME rule both
      authoring levels validate against (``Manifest._validate_env`` and
      ``config.assert_profile_env_names``), so this third consumer cannot drift from them. It is
      what removes ``HOME``/``TZ``/``PATH``/the ``VSCODE_CLI_*`` trio and every ``KUBECODER_*``.

    **Why the test is on ``valueFrom`` and an absent ``value`` reads as ``""`` (D2 normalization).**
    "Has a plain ``value``" and "has no ``valueFrom``" are equivalent on the *composed candidate*
    but not on the *running pod*: ``core/v1.EnvVar.Value`` carries the struct tag
    ``json:"value,omitempty"`` (and is documented as defaulting to the empty string), while
    ``ValueFrom`` is a pointer.
    An empty-string ``value`` — which ``ManifestEnv`` declares legal — is therefore composed onto
    the pod and read back off the API server with the key **absent**, whereas an absent
    ``valueFrom`` is genuinely absent. Selecting on ``value is not None`` would classify such an
    entry as a user var on the candidate side and as a ``valueFrom`` entry on the running side —
    a permanent ``env`` delta for that environment: safe-sync ``409``s and never clones,
    full-sync restarts and the recreated pod reproduces the asymmetry. Normalizing the running
    and candidate representations of one configured value to one member value is the same
    discipline ``parse_quantity``/``parse_cpu`` apply to the resource members.

    A sorted tuple of pairs rather than a frozenset of names (the ``shared_repos`` shape) because
    R5 is about the *values*: an edited value must restart, not only an add/remove. Sorting
    normalizes the composer's emission order (the profile's entries, then the manifest's), so a
    manifest that merely reorders its ``env`` block is not a delta.
    """
    out: list[tuple[str, str]] = []
    for entry in _get(container, "env") or []:
        if _get(entry, "valueFrom") is not None or _get(entry, "value_from") is not None:
            continue  # a fieldRef / secretKeyRef entry, never a user plain-value var
        name = _get(entry, "name")
        if is_platform_env_name(name):
            continue
        value = _get(entry, "value")
        out.append((name, value if value is not None else ""))
    return tuple(sorted(out))


def _volume_mounts(container: Any) -> list[Any]:
    return _get(container, "volumeMounts") or _get(container, "volume_mounts") or []


def _mount_path(mount: Any) -> str | None:
    path = _get(mount, "mountPath")
    return path if path is not None else _get(mount, "mount_path")


def _home_overlays(container: Any) -> frozenset[str]:
    """The dirs the pod overlays onto the shared home (R5): every dev-container mount landing at a
    DIRECT child of the home root — the ``.local`` ImageVolume, the per-pod ``.kube`` emptyDir
    (``podcomposer.HOME_OVERLAY_DIRS``), the controller's system persistent dirs, and each
    ``home_overlays`` entry a manifest or a selected toolchain contributes
    (``podcomposer.persistent_overlay_dirs``). Whatever its volume kind, an overlay is mounted over
    the shared home, so a running pod cannot absorb an add/remove in place — the pod must be
    recreated.

    The home root is located through the ``home`` base mount rather than read from config, so one
    configured value (``storage.home_path``) reduces to one member value on both sides: the running
    pod and the freshly-composed candidate carry the same paths whatever the configured home is,
    and the member is the *dirnames*, not the absolute paths.

    Direct children only, which is what separates the overlays from the per-file kubeconfig
    projections one level down at ``$HOME/.kube/…`` (:func:`_kube_access`'s member). Never empty
    in practice — the system list and ``.local`` are unconditional — and identical on a pod
    composed before this member existed, since it reads mounts the composer already emitted rather
    than an annotation only new pods carry. A pod predating an overlay-tier change does report a
    one-time delta (slice 127's ``.kube``), cleared by the boot roll that recreates every running
    env on deploy (D156)."""
    mounts = _volume_mounts(container)
    root = None
    for mount in mounts:
        if _get(mount, "name") == HOME_VOLUME_NAME:
            root = _mount_path(mount)
            break
    if root is None:
        return frozenset()
    prefix = f"{root}/"
    out: set[str] = set()
    for mount in mounts:
        path = _mount_path(mount)
        if path is None or not path.startswith(prefix):
            continue
        relative = path[len(prefix) :]
        if "/" in relative:
            continue  # a per-file projection under a subdir, not an overlay dir
        out.add(relative)
    return frozenset(out)


def _kube_access(container: Any) -> frozenset[str]:
    """The kubeconfig files the pod projects (R6): the names of the dev-container mounts drawn from
    :data:`_KUBECONFIG_VOLUMES`. The base ``config`` is unconditional; each write file is mounted
    only while its grant is effective, so the member is how a ``kubeDevWrite``/``kubePrdWrite``
    toggle becomes visible — the grant's other carrier, the worker present-flags inside the env.json
    ConfigMap, rides a configMap volume referenced by stable name and is applied by the very same
    restart, so it needs no member of its own.

    Read by volume NAME against a closed three-name set (one authored constant per projection),
    which is stable across both pod shapes and unaffected by the subPath/readOnly keys Kubernetes
    round-trips differently."""
    return frozenset(
        name
        for mount in _volume_mounts(container)
        if (name := _get(mount, "name")) in _KUBECONFIG_VOLUMES
    )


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


def _tool_names(pod: Any) -> frozenset[str]:
    """The set of tool-sidecar names this pod self-identifies via the
    ``kubecoder.local/tool-sidecars`` annotation (slice 023, D6). Read order-independently from
    both shapes (model object ``annotations`` / dict); empty for a pod with no tools (or one
    composed before the annotation existed — accepted caveat)."""
    annotations = _get(pod, "metadata", "annotations") or {}
    raw = annotations.get(TOOL_SIDECARS_ANNOTATION) if isinstance(annotations, dict) else None
    if not raw:
        return frozenset()
    return frozenset(name for name in raw.split(",") if name)


def _shared_repos(pod: Any) -> frozenset[str]:
    """The set of shared-repo mount pairs (``"<path>=<repo-slug>"``) this pod carries via the
    ``kubecoder.local/shared-repos`` annotation (slice 058, D122). Read order-independently from
    both shapes (model object ``annotations`` / dict); empty for a pod with no shared repos (or one
    composed before the annotation existed — empty==empty, so no spurious first-sync restart)."""
    annotations = _get(pod, "metadata", "annotations") or {}
    raw = annotations.get(SHARED_REPOS_ANNOTATION) if isinstance(annotations, dict) else None
    if not raw:
        return frozenset()
    return frozenset(pair for pair in raw.split(",") if pair)


def _init_containers(pod: Any) -> list[Any]:
    return _get(pod, "spec", "initContainers") or _get(pod, "spec", "init_containers") or []


def _services(
    pod: Any, service: Any, tool_names: frozenset[str]
) -> tuple[tuple[str, tuple[int, ...]], ...]:
    """Sorted ``(init_container_name, sorted(expose_ports))`` for each catalog-service init
    container, joining the Pod's init containers with the Service's ``{name}-{port}`` ports.
    Tool-named init containers are excluded (in addition to ``_FIXED_INITS``) so a tool never
    contributes to the catalog-service classification (slice 023, D6)."""
    expose = _service_expose_ports(service)
    out: list[tuple[str, tuple[int, ...]]] = []
    for init in _init_containers(pod):
        name = _get(init, "name")
        if name in _FIXED_INITS or name in tool_names:
            continue
        out.append((name, tuple(sorted(expose.get(name, [])))))
    return tuple(sorted(out))


def _image_builder(pod: Any, tool_names: frozenset[str]) -> _BuilderContent | None:
    """The image-builder sidecar's ``(image, command, resources)`` (slice 140), or ``None`` for a
    pod that composes no builder — the block's three chart-supplied keys, each read once at
    container start. The command is the load-bearing one: its tail is the executor flag list, which
    exists in the chart precisely so a flag change never ships a worker release.

    Tool-named init containers are excluded for the same reason :func:`_services` excludes them —
    ``kaniko`` is a reserved container name ONLY in an environment that composes the builder, so an
    env that did not opt in may legitimately carry a tool of that name, and reading its image here
    would report an image-builder delta for an environment that has none."""
    if IMAGE_BUILDER_CONTAINER_NAME in tool_names:
        return None
    for init in _init_containers(pod):
        if _get(init, "name") == IMAGE_BUILDER_CONTAINER_NAME:
            return (
                _get(init, "image"),
                tuple(_get(init, "command") or ()),
                _normalized_limits(init),
            )
    return None


def _normalize_resource_value(key: str, raw: Any) -> int | str:
    """Value-normalize one resource quantity: cpu → millicores, every other quantity → parsed
    bytes, an unparseable extended key kept by raw value."""
    from .quantity import parse_cpu, parse_quantity

    if key == "cpu":
        return parse_cpu(raw)
    try:
        return parse_quantity(raw)
    except (ValueError, TypeError):
        return raw


def _normalized_limits(
    container: Any,
) -> tuple[tuple[str, tuple[tuple[str, int | str], ...]], ...]:
    """A sidecar's ``resources`` value-normalized + sorted — **limits only**, including ``memory``
    (neither the ``tools`` member nor ``image_builder`` has a separate memory member; ``memory``
    reads the dev container alone): cpu → millicores, every other quantity → parsed bytes, an
    unparseable extended key kept by raw value.

    Requests do not participate in either member at all: capacity is governed by the env count cap,
    so the composer books every composed container's memory request at 0 (D124,
    ``podcomposer._zero_memory_request``) and a sidecar's *request* carries no meaning to compare.
    Comparing limits only also means a running pod predating that zeroing — one carrying
    ``requests == limits``, the Kubernetes-defaulted shape — produces no delta against a
    freshly composed candidate, while a genuinely different *limit* still does (#88/#209)."""
    resources = _get(container, "resources") or {}
    limits = _get(resources, "limits") or {}
    normalized = [(key, _normalize_resource_value(key, limits[key])) for key in sorted(limits)]
    return (("limits", tuple(normalized)),)


def _tool_content(container: Any) -> _ToolContent:
    """One tool sidecar's value-normalized content tuple (slice 023, D6): image, workingDir, env
    (sorted ``(name, value)``), resources. Read via ``_get`` so both the model-object (camel/snake)
    and dict (composed) shapes work; ``working_dir``/``workingDir`` duality handled like the rest of
    the module.

    ``command``/``args``/``tty`` are NOT members (slice 125): they left the tool schema with the
    keep-alive, and the command that replaced them is the composer's own exec-daemon argv, derived
    from the container name — nothing an author or operator can change. A pre-125 pod and its
    candidate can therefore compare equal on every member; that is expected, because D156's upgrade
    roll is what restarts running environments, not the fingerprint."""
    image = _get(container, "image")
    working_dir = _get(container, "workingDir")
    if working_dir is None:
        working_dir = _get(container, "working_dir")
    tool_env: list[tuple[str, str]] = []
    for e in _get(container, "env") or []:
        name = _get(e, "name")
        if name == HOME_ENV_VAR:  # A1: parity HOME is fingerprint-neutral (D117)
            continue
        # `core/v1.EnvVar.Value` is `json:"value,omitempty"`, so an empty-valued tool env reads
        # back off the API server with the key absent; normalize None -> "" (as `_env` does) so the
        # candidate's `("FOO", "")` and the running pod's `("FOO", None)` reduce to one member value
        # instead of a permanent `tools` delta (#286).
        value = _get(e, "value")
        tool_env.append((name, value if value is not None else ""))
    env = tuple(sorted(tool_env))
    return (
        ("image", image),
        ("workingDir", working_dir),
        ("env", env),
        ("resources", _normalized_limits(container)),
    )


def _tools(
    pod: Any, tool_names: frozenset[str]
) -> tuple[tuple[str, _ToolContent], ...]:
    """Sorted ``(tool_name, value-normalized content)`` for each tool-named init container
    (slice 023, D6). An init container named as a tool by the annotation but absent from the
    pod is simply not represented (add/remove shows up as a membership difference)."""
    out: list[tuple[str, _ToolContent]] = []
    for init in _init_containers(pod):
        name = _get(init, "name")
        if name in tool_names:
            out.append((name, _tool_content(init)))
    return tuple(sorted(out))


def fingerprint(
    pod: Any,
    service: Any,
    *,
    catalog_secret_name: str,
    dev_container_name: str | None = None,
) -> RestartFingerprint:
    """Reduce a ``(pod, service)`` pair to its twelve-member restart fingerprint."""
    pod = _as_dict(pod)
    service = _as_dict(service)
    container = _dev_container(pod, dev_container_name)
    image = _get(container, "image")
    # The pod self-identifies its tool sidecars (D6), so tools land in the `tools` member and
    # are excluded from the catalog-service classification — intrinsic to this `(pod, service)`.
    tool_names = _tool_names(pod)
    return RestartFingerprint(
        profile=(image, _normalized_resources(container)),
        memory=_memory(container),
        services=_services(pod, service, tool_names),
        ports=_ports(container),
        secrets=_secrets(container, catalog_secret_name),
        github=_github(container, catalog_secret_name),
        tools=_tools(pod, tool_names),
        shared_repos=_shared_repos(pod),
        env=_env(container),
        home_overlays=_home_overlays(container),
        kube_access=_kube_access(container),
        image_builder=_image_builder(pod, tool_names),
    )


def fingerprint_from_composed(
    composed: ComposedEnv, *, catalog_secret_name: str
) -> RestartFingerprint:
    """Fingerprint the candidate. Its dev container is ``spec.containers[0]``."""
    return fingerprint(
        composed.pod, composed.service, catalog_secret_name=catalog_secret_name
    )


# One phrase per fingerprint member — the CLOSED vocabulary the wire's restart reason is built
# from, in :class:`RestartFingerprint`'s own declaration order (a test pins the two equal, so a
# member added without a phrase here cannot silently become unreportable).
#
# Class-level prose: a phrase names the *class* of thing that changed and never interpolates a
# manifest value (a port number, an overlay path, a service or secret name). That is what keeps the
# rendered reason length-bounded, which the bot's Telegram 4096-char budget is measured against —
# see :func:`longest_restart_reason`.
RESTART_REASON_PHRASES: dict[str, str] = {
    "profile": "the profile",
    "memory": "the memory limit",
    "services": "the service sidecars",
    "ports": "the exposed ports",
    "secrets": "the secret mappings",
    "github": "the GitHub access",
    "tools": "the tool sidecars",
    "shared_repos": "the shared repositories",
    "env": "the environment variables",
    "home_overlays": "the home overlays",
    "kube_access": "the Kubernetes access",
    "image_builder": "the image builder",
}


def _reason_sentence(phrases: list[str]) -> str:
    if len(phrases) == 1:
        return f"{phrases[0]} changed"
    return f"{', '.join(phrases[:-1])} and {phrases[-1]} changed"


def compute_restart_reason(
    running: RestartFingerprint, candidate: RestartFingerprint
) -> str | None:
    """Why a restart is needed, as prose over :data:`RESTART_REASON_PHRASES` — ``None`` when the
    two fingerprints agree. The differing members themselves stay controller-internal: what
    crosses the wire is what an operator reads."""
    changed = [
        phrase
        for member, phrase in RESTART_REASON_PHRASES.items()
        if getattr(running, member) != getattr(candidate, member)
    ]
    return _reason_sentence(changed) if changed else None


def longest_restart_reason() -> str:
    """The longest reason the closed vocabulary can produce (every member changed). It is the
    bound a consumer with a size-limited surface measures itself against — the bot renders the
    reason into a Telegram message capped at ~4096 chars and guards that budget with it."""
    return _reason_sentence(list(RESTART_REASON_PHRASES.values()))
