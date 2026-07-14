"""The admission gate + ``/capacity`` view (R12/D013/D051).

The **gate is a per-node environment *count* cap**, not a memory check (D066): the composer books
every env container's memory request at 0 (D124), so the scheduler does not bound env pods by memory
and this count is the only capacity governor — a deliberate overcommit. The cap lives in the
controller config as a ``nodes`` map (``{srvk8s4: {maxEnvironments: 5}}``); the controller resolves
which node an env lands on from the **zpool topology read off node metadata** (the node whose labels
satisfy the configured env placement). On create/start the gate blocks when the target node already
runs ``maxEnvironments`` (counting ``provisioning|starting|running`` —
``EnvStatus.counts_against_admission``), returning ``409 admission-blocked``.

``/capacity`` still reports the node's allocatable memory for visibility, but that figure is
**informational only** — it does not gate, and it UNDER-reports: the running total sums each env's
dev-container limit alone (``Environment.memory_limit`` ← ``config.profile_memory_limit``), so the
service/tool/samba sidecars an env also runs are invisible to it. Honest capacity accounting is
deferred work.
"""

from __future__ import annotations

import logging

from kubecoder_contracts import CapacityEnvironment, CapacityView, ProblemType

from .config import ControllerConfig, Settings
from .errors import ProblemException
from .k8s import K8sClient
from .quantity import format_quantity, parse_quantity
from .store import EnvironmentStore

logger = logging.getLogger(__name__)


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
            if wanted and all(labels.get(k) == v for k, v in wanted.items()):
                names.append(node.metadata.name)
        return names

    def target_node(self) -> str:
        """The node a new env would be placed on (MVP: a single placement node)."""
        names = self._nodes_matching_placement()
        if not names:
            raise ProblemException(
                500, ProblemType.internal, "no node matches the configured env placement"
            )
        return names[0]

    def _running_count_on(self, node_name: str, *, exclude_env_id: str | None = None) -> int:
        """How many admission-counting envs are on ``node_name``. A running/started env is
        attributed by its pod's nodeName; one still provisioning (no pod yet) is attributed
        to the placement target node it is heading for."""
        count = 0
        for env in self._store.list():
            if env.env_id == exclude_env_id or not env.status.counts_against_admission:
                continue
            effective = env.pod.node_name if env.pod and env.pod.node_name else node_name
            if effective == node_name:
                count += 1
        return count

    # --- admission gate (count cap) ----------------------------------------------------

    def check_admission(self, *, exclude_env_id: str | None = None) -> None:
        """Raise ``409 admission-blocked`` if the target node is already at its configured
        environment cap. ``exclude_env_id`` excludes an env's own slot (so ``/start`` of an
        already-counted env doesn't double-count)."""
        node = self.target_node()
        limit = self._config.nodes.get(node)
        if limit is None:
            logger.warning("no maxEnvironments configured for node %s; admitting", node)
            return
        running = self._running_count_on(node, exclude_env_id=exclude_env_id)
        if running >= limit.max_environments:
            raise ProblemException(
                409,
                ProblemType.admission_blocked,
                f"node {node} is at its environment limit",
                extensions={
                    "node": node,
                    "runningEnvironments": running,
                    "maxEnvironments": limit.max_environments,
                },
            )

    # --- /capacity (memory view — informational only) ----------------------------------

    @property
    def node_name(self) -> str:
        node = self._settings.node_name
        if not node:
            raise ProblemException(
                500, ProblemType.internal, "controller node name is not configured"
            )
        return node

    def _allocatable_bytes(self) -> int:
        node = self._k8s.read_node(self.node_name)
        allocatable = (getattr(node.status, "allocatable", None) or {}).get("memory")
        if allocatable is None:
            raise ProblemException(
                500, ProblemType.internal, f"node {self.node_name} reports no allocatable memory"
            )
        return parse_quantity(allocatable)

    def _running_total_bytes(self) -> int:
        return sum(
            parse_quantity(env.memory_limit)
            for env in self._store.list()
            if env.status.counts_against_admission
        )

    def capacity(self) -> CapacityView:
        allocatable = self._allocatable_bytes()
        running_total = self._running_total_bytes()
        available = max(allocatable - running_total, 0)
        environments = [
            CapacityEnvironment(env_id=env.env_id, status=env.status, memory_limit=env.memory_limit)
            for env in self._store.list()
        ]
        return CapacityView(
            node=self.node_name,
            allocatable_memory=format_quantity(allocatable),
            running_total_memory=format_quantity(running_total),
            available_memory=format_quantity(available),
            environments=environments,
        )
