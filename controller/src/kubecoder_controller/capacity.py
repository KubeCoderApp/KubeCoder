"""The admission gate + ``/capacity`` view (R12/D013/D051).

Both read the node's *live* allocatable memory (the cluster-scoped node read the widened
RBAC grants) and the running set's summed memory limits. The running set is every env in
``provisioning|starting|running`` (``EnvStatus.counts_against_admission``). On create/start
the gate blocks when ``Σ(running limits) + requested > allocatable``, returning
``409 admission-blocked`` with the three quantities.
"""

from __future__ import annotations

from kubecoder_contracts import CapacityEnvironment, CapacityView, ProblemType

from .config import ControllerConfig, Settings
from .errors import ProblemException
from .k8s import K8sClient
from .quantity import format_quantity, parse_quantity
from .store import EnvironmentStore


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

    def _running_total_bytes(self, *, exclude_env_id: str | None = None) -> int:
        total = 0
        for env in self._store.list():
            if env.env_id == exclude_env_id:
                continue
            if env.status.counts_against_admission:
                total += parse_quantity(env.memory_limit)
        return total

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

    def check_admission(self, requested_memory: str, *, exclude_env_id: str | None = None) -> None:
        """Raise ``409 admission-blocked`` if admitting ``requested_memory`` would exceed
        allocatable. ``exclude_env_id`` excludes an env's own current reservation (so a
        ``/start`` doesn't count itself twice)."""
        allocatable = self._allocatable_bytes()
        running_total = self._running_total_bytes(exclude_env_id=exclude_env_id)
        requested = parse_quantity(requested_memory)
        if running_total + requested > allocatable:
            raise ProblemException(
                409,
                ProblemType.admission_blocked,
                "not enough allocatable memory for this environment",
                extensions={
                    "requestedMemory": format_quantity(requested),
                    "runningTotalMemory": format_quantity(running_total),
                    "allocatableMemory": format_quantity(allocatable),
                },
            )
