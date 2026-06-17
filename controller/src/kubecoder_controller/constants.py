"""Shared labels + naming the controller stamps on every per-env object so it can find
and reconstruct them later (there is no database — state is the labelled objects plus the
per-env ``metadata.json`` on ZFS, D046).
"""

from __future__ import annotations

MANAGED_BY = "kubecoder"

# Every controller-created object carries exactly these two labels (D046): managed-by (so
# the watch + reconstruction can select them all) and the env-id (so they correlate to an
# environment). Everything else about an env is derived from metadata.json + the on-disk
# manifest + live object state.
LABEL_MANAGED_BY = "app.kubernetes.io/managed-by"
LABEL_ENV_ID = "homelab.local/env-id"

# Selector for "all objects this controller manages".
MANAGED_SELECTOR = f"{LABEL_MANAGED_BY}={MANAGED_BY}"


def env_labels(env_id: str) -> dict[str, str]:
    return {LABEL_MANAGED_BY: MANAGED_BY, LABEL_ENV_ID: env_id}
