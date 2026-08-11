"""Bearer-token auth for the controller REST API (surface ①) — principal model + self-action guard.

Surface ① resolves a presented bearer to a **principal** and authorizes per route (D102):

- **Operator principal** — the bearer equals the global operator token (``settings.api_token``, the
  ESO-materialised ``KUBECODER_API_TOKEN`` the bot presents). Constant-time compared; a controller
  with **no** token configured rejects everything (no "open when unset" fallback). Unrestricted: it
  authorizes every route exactly as the old single-token check did.
- **Env-scoped principal** — a per-env **self-action token** ``"<env-id>.<secret>"`` minted at
  bring-up and stored under the ``{env_id}-control`` Secret's ``selfActionToken`` key (distinct from
  the control token — the per-hop-token invariant). The guard parses the env-id prefix (split once
  on ``.``), reads **that** env's Secret, and constant-time-compares the **full** presented token
  against the stored value. The prefix is only a lookup key (the env-id is already in the URL/pod);
  authorization rests on the full-token match.

A **default-deny self-action guard** then authorizes an env-scoped principal **only** on a
whitelisted self-action route (``restart``, ``stop``, ``rename`` and ``read``) and **only** when the
route's ``{env_id}`` is the principal's own env. Everything else → ``403 forbidden``;
absent/garbage/unknown → ``401 unauthenticated``. The whitelist is data so each new self-action is
one added entry, never a guard rewrite.
"""

from __future__ import annotations

import base64
import re
import secrets
from collections.abc import Callable
from typing import TYPE_CHECKING

from fastapi import Header, Request

from kubecoder_contracts import ProblemType

from . import naming
from .errors import ProblemException

if TYPE_CHECKING:
    from .context import ControllerContext
    from .k8s import K8sClient

# The Secret key holding the per-env self-action bearer (locked contract name — the worker half
# reads it verbatim). Distinct from the control token's ``controlToken`` key.
SELF_ACTION_TOKEN_KEY = "selfActionToken"

# The Secret key holding the per-env control token (locked contract name). Every per-env
# control-token read in the controller goes through ``read_control_token`` below.
CONTROL_TOKEN_KEY = "controlToken"

# The self-actions surface ① ships — the in-pod verb set, ruled once (slice 152). Express the
# whitelist as data so each new self-action is a single added entry: the route declares its
# self-action and the guard authorizes an env principal only on a member of this set for its own env
# (default-deny). ``restart`` is the pod-recreating verb an in-pod dev needs to apply a config fix
# from inside their own environment; ``stop`` joins it so a dev can shut their env down without
# leaving it. ``reset`` is deliberately NOT a member — it refuses any env that is not ``stopped``,
# and a stopped env has no pod to call from.
SELF_ACTION_RESTART = "restart"
SELF_ACTION_STOP = "stop"
SELF_ACTION_RENAME = "rename"
SELF_ACTION_READ = "read"
WHITELIST_SELF_ACTIONS = frozenset(
    {SELF_ACTION_RESTART, SELF_ACTION_STOP, SELF_ACTION_RENAME, SELF_ACTION_READ}
)

# The documented env-id charset: ``<slug>-<6hex>`` is lowercase-alnum + ``-`` only (naming.py — the
# slug is built from ``_NON_LABEL = [^a-z0-9]+``). The guard validates a parsed token prefix against
# this BEFORE any k8s read, so an attacker-controlled, syntactically-invalid prefix can never reach
# ``control_secret_name()`` → ``read_namespaced_secret()`` and re-raise a non-404 as a 500. Matched
# with ``fullmatch`` (NOT ``$``, which matches before a trailing ``\n`` — a ``"envabc\n"`` prefix
# would otherwise slip past this primary guard and reach the read; the fail-closed read-back catch
# still turns that into a clean 401, but the primary guard must not be bypassable).
_ENV_ID_SHAPE = re.compile(r"[a-z0-9-]+")


def _bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    return token


def make_self_action_token(env_id: str, secret: str) -> str:
    """The minted self-action token: ``"<env-id>.<secret>"``. The single source of truth for the
    ``.`` separator the guard splits on. ``secret`` is a ``secrets.token_urlsafe`` body
    (``[A-Za-z0-9_-]``, never a ``.``) and the env-id is lowercase-alnum + ``-`` (never a ``.``),
    so split-once on the first ``.`` recovers the env-id unambiguously."""
    return f"{env_id}.{secret}"


def parse_self_action_env_id(token: str) -> str | None:
    """The env-id prefix of a self-action token — the substring before the first ``.`` — or
    ``None`` when the token has no ``.`` (so an operator/control token, which is ``.``-free, never
    parses to an env principal)."""
    prefix, sep, _ = token.partition(".")
    return prefix if sep else None


def is_env_id_shaped(prefix: str) -> bool:
    """Whether ``prefix`` fully matches the documented env-id charset ``[a-z0-9-]+`` (DNS-safe).
    The guard rejects a non-matching prefix to 401 **without** a k8s read — the fail-closed fix so a
    forged prefix like ``"Bad/Name"`` never reaches ``control_secret_name()``. Uses ``fullmatch``,
    not a ``$`` anchor, so a trailing newline cannot slip past (``$`` matches before a ``\\n``)."""
    return bool(_ENV_ID_SHAPE.fullmatch(prefix))


def read_self_action_token(k8s: K8sClient, env_id: str) -> str | None:
    """The env's stored self-action token from its ``{env_id}-control`` Secret, or ``None`` when the
    Secret/key is absent **or any read-back fails** (fail-closed: a couldn't-resolve is an
    unrecognized principal → 401, never a surfaced 500)."""
    try:
        secret = k8s.get_secret(naming.control_secret_name(env_id))
    except Exception:  # noqa: BLE001 — any read-back failure fails closed (unrecognized → 401)
        return None
    raw = (getattr(secret, "data", None) or {}).get(SELF_ACTION_TOKEN_KEY) if secret else None
    if not raw:
        return None
    try:
        return base64.b64decode(raw).decode("utf-8")
    except Exception:  # noqa: BLE001 — an undecodable stored value is treated as unresolvable
        return None


def read_control_token(k8s: K8sClient, env_id: str) -> str | None:
    """The env's stored control token from its ``{env_id}-control`` Secret, or ``None`` when the
    Secret/key is absent **or any read-back fails** (fail-closed, mirroring
    :func:`read_self_action_token`). The single reader behind every per-env control-token read:
    bring-up's token-stable re-drive, the tunnel/session/project proxies (where ``None`` is their
    ``502 worker-unreachable`` — an unreadable token is a worker the controller cannot reach) and
    the best-effort rename/notification pushes (where ``None`` skips the push)."""
    try:
        secret = k8s.get_secret(naming.control_secret_name(env_id))
    except Exception:  # noqa: BLE001 — any read-back failure fails closed (unresolvable → None)
        return None
    raw = (getattr(secret, "data", None) or {}).get(CONTROL_TOKEN_KEY) if secret else None
    if not raw:
        return None
    try:
        return base64.b64decode(raw).decode("utf-8")
    except Exception:  # noqa: BLE001 — an undecodable stored value is treated as unresolvable
        return None


def make_self_action_guard(
    context: ControllerContext,
) -> Callable[[str | None], Callable[..., None]]:
    """Build the per-route guard factory closed over ``context``. Call it with a route's self-action
    (``"restart"``) or ``None`` (operator-only) to get that route's FastAPI dependency."""

    def guard(self_action: str | None) -> Callable[..., None]:
        def dependency(
            request: Request, authorization: str | None = Header(default=None)
        ) -> None:
            token = _bearer(authorization)
            if token is None:
                raise ProblemException(
                    401, ProblemType.unauthenticated, "Missing or invalid API token"
                )

            api_token = context.settings.api_token
            # Operator principal — byte-for-byte the old check (incl. "no token configured → deny"
            # via the ``api_token and …`` short-circuit). Unrestricted: authorizes every route.
            if api_token and secrets.compare_digest(token, api_token):
                return

            # Env-scoped principal: parse the env-id prefix, validate its charset BEFORE any read,
            # read that env's stored token, then constant-time-compare the FULL token.
            env_from_token = parse_self_action_env_id(token)
            if env_from_token is None:
                raise ProblemException(
                    401, ProblemType.unauthenticated, "Missing or invalid API token"
                )
            if not is_env_id_shaped(env_from_token):
                raise ProblemException(
                    401, ProblemType.unauthenticated, "Missing or invalid API token"
                )
            stored = read_self_action_token(context.k8s, env_from_token)
            if stored is None or not secrets.compare_digest(token, stored):
                raise ProblemException(
                    401, ProblemType.unauthenticated, "Missing or invalid API token"
                )

            # A recognized env principal. Authorize: default-deny except its own whitelisted
            # self-action on its own env.
            route_env_id = request.path_params.get("env_id")
            if (
                self_action is None
                or self_action not in WHITELIST_SELF_ACTIONS
                or route_env_id != env_from_token
            ):
                raise ProblemException(
                    403, ProblemType.forbidden, "self-action not permitted for this principal"
                )

        return dependency

    return guard
