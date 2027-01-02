"""Env-id generation + the derived per-env object names.

The env-id is ``<slug>-<6 hex>`` where ``slug = lower(namespace-project)`` (D027) —
DNS-label-safe so it can name the pod/Service/Secret/ConfigMap and form the
``<env-id>.<exposure.dnsSuffix>`` DNS name. The 6-hex suffix lets multiple envs target the same
repo.
"""

from __future__ import annotations

import hashlib
import re
import secrets

_NON_LABEL = re.compile(r"[^a-z0-9]+")
MAX_SLUG_LEN = 50  # leave room for the "-<6hex>" suffix under the 63-char label cap

# The hex width of the front-Service object-name hash suffix (F2, slice 026). 16 hex digits =
# 64 bits, so two *different* envs' front-Service names are astronomically unlikely to collide
# — load-bearing because reconcile_front_services is create-if-absent-else-REPLACE keyed on the
# object name, and a cross-env name collision would silently replace a peer env's Service in the
# replace branch (D086).
_FRONT_HASH_HEX = 16
# Keep ``<prefix>-<16hex>`` a valid DNS label ≤63: 63 - 16 - 1(separator) = 46.
_FRONT_PREFIX_MAX = 63 - _FRONT_HASH_HEX - 1


def slugify(repo: str) -> str:
    """``owner/Name`` → ``owner-name`` (lowercased, DNS-label-safe)."""
    slug = _NON_LABEL.sub("-", repo.lower()).strip("-")
    return slug[:MAX_SLUG_LEN].strip("-")


def new_env_id(repo: str) -> str:
    return f"{slugify(repo)}-{secrets.token_hex(3)}"


def is_valid_env_id(env_id: str) -> bool:
    """Whether ``env_id`` is a well-formed ``<slug>-<hash>`` (a ``-`` with non-empty halves).

    A lookup for a malformed id — one that can never name a real env (every ``new_env_id`` carries a
    ``-<6hex>`` suffix) — is treated as *not-found* rather than a 500 at the on-disk layout
    derivation: :meth:`MetadataStore.read` short-circuits to ``None`` so ``GET`` of a bogus env-id
    stays a clean 404."""
    slug, sep, hash_ = env_id.rpartition("-")
    return bool(sep and slug and hash_)


def split_env_id(env_id: str) -> tuple[str, str]:
    """Split an env-id ``<slug>-<6hex>`` into its ``(slug, hash)`` at the LAST ``-``.

    The single identity split the on-disk layout derivation (``layout.py``) consumes: the slug
    scopes the per-project ``<slug>/`` dir (shared ``repos/`` + env-unique ``envs/<hash>/``) and
    the hash is the env's leaf. An env-id is always ``<slug>-<6hex>`` (``new_env_id``), so the
    ``rsplit`` always yields two parts; a malformed id with no ``-`` is a programming error and
    raises ``ValueError`` on the unpack rather than silently mis-nesting."""
    slug, _, hash_ = env_id.rpartition("-")
    if not slug or not hash_:
        raise ValueError(f"env-id {env_id!r} is not of the form <slug>-<hash>")
    return slug, hash_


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


def dns_name(env_id: str, *, dns_suffix: str) -> str | None:
    """The env's DNS name: ``<env-id>.<dns-suffix>``, or ``None`` where the suffix is empty. The
    suffix is the deployment's ``exposure.dnsSuffix``, which carries no dot of its own — the join
    supplies the one."""
    return f"{env_id}.{dns_suffix}" if dns_suffix else None


def editor_base_path(env_id: str) -> str:
    """The path the env's web editor serves under, ``/code/<env-id>`` — the id, never the display
    name, so a rename moves nothing. The worker passes the same path to the editor at its start."""
    return f"/code/{env_id}"


# HTTP->HTTPS edge offload (D086, slice 026). The offloaded host is the single source of truth
# shared by BOTH the front-Service ``server-name`` annotation and the read-model ``Port.url`` —
# derived once here so the cert/routing host and the URL can never drift (C2).
def offload_host(env_id: str, port_name: str, *, dns_suffix: str) -> str | None:
    """The offloaded port's edge host: ``<port-name>.<env-id>.<dns-suffix>`` (the dotted DNS name
    the edge terminates TLS for), or ``None`` where the suffix is empty. Not length-bound — it's a
    dotted name, not a single label."""
    return f"{port_name}.{env_id}.{dns_suffix}" if dns_suffix else None


def front_service_name(env_id: str, port_name: str) -> str:
    """The k8s object name for an offloaded port's front Service: a valid RFC 1123 DNS label
    ≤63 chars, deterministic, and cross-env-collision-safe.

    Requires an already-DNS-safe ``env_id`` (the single internal caller, ``new_env_id``, always
    produces one); the prefix is sliced from it rather than re-slugified, so a non-DNS char would
    pass through.

    A naive ``<env-id>-<port-name>`` can overflow 63 (env-id up to ~57 + port-name up to 63),
    so the name is a readable env-id-derived prefix (truncated to fit) plus a ``-<16 hex>``
    suffix hashing the **domain-separated full identity** ``f"{env_id}/{port_name}"``. The whole
    globally-unique env-id participates (not a truncated prefix), and the ``/`` separator is
    domain separation so ``(a, b/c)`` cannot alias ``(a/b, c)`` — two *different* envs' names
    differ. The 64-bit suffix closes the create-if-absent-else-replace cross-env collision hole
    (D086, slice 026 F2)."""
    digest = hashlib.sha256(f"{env_id}/{port_name}".encode()).hexdigest()[:_FRONT_HASH_HEX]
    prefix = env_id[:_FRONT_PREFIX_MAX].strip("-") or "env"
    return f"{prefix}-{digest}"
