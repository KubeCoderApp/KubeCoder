"""The admission gate + ``/capacity`` view (R12/D013/D051).

The **gate is a per-node environment *count* cap**, not a memory check (D066): the composer books
every env container's memory request at 0 (D124), so the scheduler does not bound env pods by memory
and this count is the only capacity governor — a deliberate overcommit. The cap lives in the
controller config as a ``nodes`` map (``{node-1: {maxEnvironments: 5}}``), beside an optional
``defaultMaxEnvironments`` for every node without an entry there; the controller resolves which node
an env lands on from the **zpool topology read off node metadata** (the node whose labels satisfy
the configured env placement), and an empty placement is the controller's own node. On create/start
the gate blocks when the target node already runs its cap (counted by
:meth:`CapacityService._slot_counts_on`), returning ``409 admission-blocked``. An env whose manifest
sets ``capabilities.capacityExempt`` stands outside that count (slice 246): it holds no slot, and
its start, restart and reset are admitted on any count. The at-cap refusal and the view report how
many exempt envs are on the node beside it.

The gate **fails closed** (D140): a target node with no cap — no ``nodes`` entry, by a node-key
typo, a node rename or a second labelled node, and no ``defaultMaxEnvironments`` — is refused with
that same ``409 admission-blocked``, naming the uncapped node and both keys that would cap it.
Admitting there would leave the only capacity governor silently disabled, which reads as protection
while providing none.

``/capacity`` reports **measured** memory beside the gate (D190): the node's allocatable and its
whole-node usage (``NodeMetrics``), each env pod's usage (``PodMetrics``), and the committed
figures — the sum of every container's memory limit in each env's live pod spec, dev container plus
native init/sidecar containers, falling back to the profile's limit for an env with no pod. Those
figures gate nothing — the count does, and the view carries that count and the node's cap beside
them (``runningEnvironments`` / ``maxEnvironments``), from the gate's own predicate rather than from
the row list, with how many of those environments sit on a timer overflow slot and the overflow
budget (``overflowEnvironments`` / ``overflowSlots``, slice 240), and how many capacity-exempt
environments are on the node outside that count (``exemptEnvironments``). The two metrics reads are
tolerant: unavailable, the usage fields degrade to ``null`` and the rest of the view still answers;
the core-apiserver reads (the node read, the pod list) keep their failing posture.
"""

from __future__ import annotations

from typing import Any, NamedTuple

from kubecoder_contracts import CapacityEnvironment, CapacityView, Environment, ProblemType

from .config import ControllerConfig, Settings
from .errors import ProblemException, unknown_node_problem
from .k8s import K8sClient
from .live import _get
from .naming import pod_name
from .quantity import format_quantity, parse_quantity
from .store import EnvironmentStore


def _on_the_node(env: Environment) -> bool:
    """Whether ``env`` is on its node — its status counts (D066) **or** it holds a pod object,
    whatever that pod's phase.

    The union is fail-closed (D140): a pod is what holds memory on the taint-dedicated node, and its
    lifecycle is independent of the derived status, so an ``error``/``stopping``/``deleting`` env
    whose pod is still scheduled — Running, Pending, Terminating or a Failed corpse — stays on the
    node until that pod is gone. The status term is what keeps a pod-less ``provisioning`` env
    counted against its target node, so two concurrent creates still serialise. ``Environment.pod``
    is non-null exactly when the live cache holds a pod object (``store.py``).
    """
    return env.status.counts_against_admission or env.pod is not None


class _NodeCounts(NamedTuple):
    """The envs on one node (:func:`_on_the_node`), as the gate and ``/capacity`` report them."""

    # The slot count: the envs on the node that are not capacity-exempt.
    running: int
    # How many of ``running`` sit on a timer overflow slot — their live pod carries the lease.
    overflow: int
    # The capacity-exempt envs on the node, which hold no slot.
    exempt: int


def _pod_committed_bytes(pod: Any) -> int:
    """The sum of every container's memory limit in ``pod``'s spec — ``spec.containers`` plus
    ``spec.initContainers``, because every sidecar is a native init container. A container with no
    limit contributes nothing, and so does one whose limit the controller cannot parse: a *value*
    the cluster reported but the controller cannot read must never turn the view into a 500."""
    containers = [
        *(_get(pod, "spec", "containers") or []),
        *(_get(pod, "spec", "initContainers") or _get(pod, "spec", "init_containers") or []),
    ]
    total = 0
    for container in containers:
        raw = _get(container, "resources", "limits", "memory")
        if raw is None:
            continue
        try:
            total += parse_quantity(raw)
        except (ValueError, TypeError):
            continue
    return total


class CapacityService:
    def __init__(
        self,
        config: ControllerConfig,
        settings: Settings,
        store: EnvironmentStore,
        k8s: K8sClient,
    ) -> None:
        self._config = config
        self._settings = settings
        self._store = store
        self._k8s = k8s

    # --- node topology (resolved from node metadata) -----------------------------------

    def _nodes_matching_placement(self) -> list[str]:
        """Node names whose labels satisfy every configured env-placement affinity (the
        zpool + performance labels) — i.e. the nodes env pods can land on."""
        wanted = {a.key: a.value for a in self._config.placement.node_affinity}
        names: list[str] = []
        for node in self._k8s.list_nodes():
            labels = getattr(node.metadata, "labels", None) or {}
            if all(labels.get(k) == v for k, v in wanted.items()):
                names.append(node.metadata.name)
        return names

    def target_node(self) -> str:
        """The node a new env would be placed on (MVP: a single placement node). An empty placement
        is the controller's own node, the one the composer then binds the pod to."""
        if not self._config.placement.node_affinity:
            return self.node_name
        names = self._nodes_matching_placement()
        if not names:
            raise ProblemException(
                500, ProblemType.internal, "no node matches the configured env placement"
            )
        return names[0]

    def _slot_counts_on(self, node_name: str, *, exclude_env_id: str | None = None) -> _NodeCounts:
        """The envs on ``node_name`` (:func:`_on_the_node`), split into the slot count — the envs
        that are not capacity-exempt — and the exempt ones, with how many of the slot count sit on
        a timer overflow slot. An exempt env's overflow lease is not counted: it holds no slot. An
        env with a pod is attributed by that pod's nodeName; one without (still provisioning) is
        attributed to the placement target node it is heading for."""
        running = 0
        overflow = 0
        exempt = 0
        for env in self._store.list().items:
            if env.env_id == exclude_env_id or not _on_the_node(env):
                continue
            effective = env.pod.node_name if env.pod and env.pod.node_name else node_name
            if effective != node_name:
                continue
            if env.capabilities.capacity_exempt.enabled:
                exempt += 1
                continue
            running += 1
            live = self._store.live_pod(env.env_id)
            if live is not None and live.overflow_lease is not None:
                overflow += 1
        return _NodeCounts(running, overflow, exempt)

    def _cap_on(self, node_name: str) -> int | None:
        """The environment cap of ``node_name``: its own ``nodes`` entry, else the deployment's
        ``defaultMaxEnvironments``. ``None`` is no cap at all, which the gate refuses (D140)."""
        limit = self._config.nodes.get(node_name)
        return self._config.default_max_environments if limit is None else limit.max_environments

    # --- admission gate (count cap) ----------------------------------------------------

    def check_admission(self, *, env: Environment | None = None, overflow: bool = False) -> bool:
        """Raise ``409 admission-blocked`` if the target node is already at its configured
        environment cap, or carries no cap at all (D140 — the gate fails closed).
        ``env`` is the environment being admitted, ``None`` for a create: its own slot is excluded
        (so ``/start`` of an already-counted env doesn't double-count), and a capacity-exempt one
        is held to the node's carrying a cap alone, never to the count.

        ``overflow`` is a scheduled timer run's allowance (slice 240): the cap it is held to is the
        node's own plus the deployment's ``timers.overflowSlots``. Answers whether the admission is
        an overflow start — the count already at or above the node's own cap — which only an
        allowance can admit, and which an exempt env's never is."""
        node = self.target_node()
        node_cap = self._cap_on(node)
        if node_cap is None:
            raise ProblemException(
                409,
                ProblemType.admission_blocked,
                f"node {node} has no environment limit configured",
                detail=(
                    f"The controller config's nodes map carries no maxEnvironments entry for "
                    f"{node} and no defaultMaxEnvironments is set, so the admission gate cannot "
                    f"bound it and refuses rather than admitting unbounded environments. Add "
                    f"controllerConfig.nodes.{node}.maxEnvironments to the chart values, or "
                    f"controllerConfig.defaultMaxEnvironments for every node without an entry, "
                    f"and redeploy."
                ),
                # No cap numbers to carry — the detail is what carries the meaning here, and the
                # bot's "Node X is at capacity (n/m)" line needs all three keys to render.
                extensions={"node": node},
            )
        if env is not None and env.capabilities.capacity_exempt.enabled:
            return False
        counts = self._slot_counts_on(node, exclude_env_id=None if env is None else env.env_id)
        overflow_slots = self._config.timers.overflow_slots
        cap = node_cap
        if overflow:
            cap += overflow_slots
        if counts.running >= cap:
            raise ProblemException(
                409,
                ProblemType.admission_blocked,
                f"node {node} is at its environment limit",
                extensions={
                    "node": node,
                    "runningEnvironments": counts.running,
                    "maxEnvironments": node_cap,
                    "overflowEnvironments": counts.overflow,
                    "overflowSlots": overflow_slots,
                    "exemptEnvironments": counts.exempt,
                },
            )
        return counts.running >= node_cap

    # --- /capacity (measured memory view — gates nothing, D190) ------------------------

    @property
    def node_name(self) -> str:
        node = self._settings.node_name
        if not node:
            raise unknown_node_problem()
        return node

    def _allocatable_bytes(self) -> int:
        node = self._k8s.read_node(self.node_name)
        allocatable = (getattr(node.status, "allocatable", None) or {}).get("memory")
        if allocatable is None:
            raise ProblemException(
                500, ProblemType.internal, f"node {self.node_name} reports no allocatable memory"
            )
        return parse_quantity(allocatable)

    def capacity(self) -> CapacityView:
        node = self.node_name
        allocatable = self._allocatable_bytes()
        # The two metrics tiers are the route's only tolerant reads: ``None`` is "the metrics API
        # did not answer" (absent, never zero) and each tier degrades independently. The pod list
        # is a core-apiserver read and keeps its failing posture, like ``read_node`` above.
        node_used = self._k8s.read_node_memory_usage(node)
        pod_used = self._k8s.list_pod_memory_usage()
        pods = {_get(pod, "metadata", "name"): pod for pod in self._k8s.list_pods()}

        committed_total = 0
        environments: list[CapacityEnvironment] = []
        for env in self._store.list().items:
            pod = pods.get(pod_name(env.env_id))
            if pod is None:
                # No pod → the profile limit is the env's prospective size, and it never counts
                # toward the header total (R5): committed reports what the cluster holds, not
                # what a start would ask for.
                committed = env.memory_limit
                used = None
            else:
                committed_bytes = _pod_committed_bytes(pod)
                committed = format_quantity(committed_bytes)
                used = (pod_used or {}).get(pod_name(env.env_id))
                if _on_the_node(env):
                    committed_total += committed_bytes
            environments.append(
                CapacityEnvironment(
                    env_id=env.env_id,
                    status=env.status,
                    committed_memory=committed,
                    used_memory=None if used is None else format_quantity(used),
                )
            )
        # The gate's own figures, on the view's node: its slot count (never ``len(environments)``,
        # which counts pod-less rows too) and the cap it is measured against, absent when the node
        # has none (D140).
        counts = self._slot_counts_on(node)
        return CapacityView(
            node=node,
            allocatable_memory=format_quantity(allocatable),
            used_memory=None if node_used is None else format_quantity(node_used),
            committed_memory=format_quantity(committed_total),
            running_environments=counts.running,
            max_environments=self._cap_on(node),
            overflow_environments=counts.overflow,
            overflow_slots=self._config.timers.overflow_slots,
            exempt_environments=counts.exempt,
            environments=environments,
        )
