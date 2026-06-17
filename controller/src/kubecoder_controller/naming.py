"""Env-id generation + the derived per-env object names.

The env-id is ``<slug>-<6 hex>`` where ``slug = lower(namespace-project)`` (D027) —
DNS-label-safe so it can name the pod/Service/Secret/ConfigMap and form the ``<env-id>.home``
DNS name. The 6-hex suffix lets multiple envs target the same repo.
"""

from __future__ import annotations

import re
import secrets

_NON_LABEL = re.compile(r"[^a-z0-9]+")
MAX_SLUG_LEN = 50  # leave room for the "-<6hex>" suffix under the 63-char label cap


def slugify(repo: str) -> str:
    """``owner/Name`` → ``owner-name`` (lowercased, DNS-label-safe)."""
    slug = _NON_LABEL.sub("-", repo.lower()).strip("-")
    return slug[:MAX_SLUG_LEN].strip("-")


def new_env_id(repo: str) -> str:
    return f"{slugify(repo)}-{secrets.token_hex(3)}"


# Per-env object names — all derived from the env-id so they correlate (the env-id label is
# the join key, but predictable names keep get/delete simple).
def pod_name(env_id: str) -> str:
    return env_id


def service_name(env_id: str) -> str:
    return env_id


def control_secret_name(env_id: str) -> str:
    return f"{env_id}-control"


def env_config_map_name(env_id: str) -> str:
    return f"{env_id}-env"


def dns_name(env_id: str) -> str:
    return f"{env_id}.home"
