"""Bearer-token auth for the controller REST API (surface ①) — principal model + self-action guard.

Surface ① resolves a presented bearer to a **principal** and authorizes per route (D102):

- **Client principal** — the bearer is the opaque credential of one of the **named clients**, held
  in two halves that both resolve: the **static** :class:`ClientRegistry`, built from the
  ``KUBECODER_CLIENT_TOKEN_<NAME>`` vars the chart provisions, and the durable
  :class:`~kubecoder_controller.client_credentials.ClientCredentialStore` of credentials the
  controller minted itself. Nothing parses a credential: either half holds a digest and the
  client's stable **name**, and resolution digests the presented bearer once and
  constant-time-compares it against each stored digest. A controller with **no** client registered
  and an empty store rejects every client bearer (no "open when unset" fallback). Every named
  client is unrestricted — the authorization model is flat, exactly as the single shared token
  was.
- **Env-scoped principal** — a per-env **self-action token** ``"<env-id>.<secret>"`` minted on first
  create, reused across later bring-ups rather than rotated (D128), and stored under the
  ``{env_id}-control`` Secret's ``selfActionToken`` key (distinct from the control token — the
  per-hop-token invariant). The guard parses the env-id prefix (split once on ``.``), reads
  **that** env's Secret, and constant-time-compares the **full** presented token
  against the stored value. The prefix is only a lookup key (the env-id is already in the URL/pod);
  authorization rests on the full-token match.

A **default-deny self-action guard** then authorizes an env-scoped principal **only** on a
whitelisted self-action route (``restart``, ``stop``, ``rename``, ``read`` and ``timers``) and
**only** when the route's ``{env_id}`` is the principal's own env. Everything else →
``403 forbidden``; absent/garbage/unknown → ``401 unauthenticated``. The whitelist is data so each
new self-action is one added entry, never a guard rewrite.

The resolved principal is put on ``request.state.principal`` and read back by
:func:`current_principal`, so a handler can key per-caller state by the client name that let the
request in.
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass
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
# control-token read in the controller goes through ``_decode_token`` below — one implementation
# under two entry points that differ only in what a *failed* read does. Every consumer but one
# collapses it to ``None`` (an unreadable Secret must never surface as a 500); the token mint gate
# needs it raised, because minting over a Secret it could not read desyncs a kept pod's resolved
# ``secretKeyRef`` values and 401s every later controller→worker call (R-002).
CONTROL_TOKEN_KEY = "controlToken"

# The Secret key holding the random key of the env's secret checksums (:mod:`.secret_checksums`).
# The controller's own: no container of the env receives it, so no session can test a guess of a
# value against a checksum on a pod it can read.
SECRET_CHECKSUM_KEY = "checksumKey"

# The self-actions surface ① ships — the in-pod verb set, ruled once (slice 152). Express the
# whitelist as data so each new self-action is a single added entry: the route declares its
# self-action and the guard authorizes an env principal only on a member of this set for its own env
# (default-deny). ``restart`` is the pod-recreating verb an in-pod dev needs to apply a config fix
# from inside their own environment; ``stop`` joins it so a dev can shut their env down without
# leaving it. ``reset`` is deliberately NOT a member — it refuses any env that is not ``stopped``,
# and a stopped env has no pod to call from. ``timers`` (slice 227) covers the timers of the env's
# own project, which the routes resolve from the env's record. ``check`` (slice 253) is the manifest
# check: restart's composition check on a manifest the caller sends, which changes nothing.
SELF_ACTION_RESTART = "restart"
SELF_ACTION_STOP = "stop"
SELF_ACTION_RENAME = "rename"
SELF_ACTION_READ = "read"
SELF_ACTION_TIMERS = "timers"
SELF_ACTION_CHECK = "check"
WHITELIST_SELF_ACTIONS = frozenset(
    {
        SELF_ACTION_RESTART,
        SELF_ACTION_STOP,
        SELF_ACTION_RENAME,
        SELF_ACTION_READ,
        SELF_ACTION_TIMERS,
        SELF_ACTION_CHECK,
    }
)

# The documented env-id charset: ``<slug>-<6hex>`` is lowercase-alnum + ``-`` only (naming.py — the
# slug is built from ``_NON_LABEL = [^a-z0-9]+``). The guard validates a parsed token prefix against
# this BEFORE any k8s read, so an attacker-controlled, syntactically-invalid prefix can never reach
# ``control_secret_name()`` → ``read_namespaced_secret()`` and re-raise a non-404 as a 500. Matched
# with ``fullmatch`` (NOT ``$``, which matches before a trailing ``\n`` — a ``"envabc\n"`` prefix
# would otherwise slip past this primary guard and reach the read; the fail-closed read-back catch
# still turns that into a clean 401, but the primary guard must not be bypassable).
_ENV_ID_SHAPE = re.compile(r"[a-z0-9-]+")


@dataclass(frozen=True)
class ClientPrincipal:
    """A named client of surface ① — the bot, the MCP adapter — resolved from its own opaque
    credential. ``name`` is the client's stable identity: it lives in the registry record and not in
    the credential, so replacing a client's credential swaps the secret and leaves the name, which
    is what makes the name fit to key durable per-client state by."""

    name: str


@dataclass(frozen=True)
class EnvPrincipal:
    """A per-env self-action principal: the env whose stored ``selfActionToken`` the full presented
    bearer matched."""

    env_id: str


Principal = ClientPrincipal | EnvPrincipal


# The width of a stored digest. The durable credential store reads records back off the share and
# a truncated digest there is a record nothing can ever match, so it checks the width against this.
CREDENTIAL_DIGEST_BYTES = hashlib.sha256().digest_size


def credential_digest(credential: str) -> bytes:
    """The stored form of a credential: its SHA-256 digest. One-way — the only operation the
    controller ever performs on a stored credential is a constant-time compare against the digest
    of a presented one, so nothing anywhere reads a credential back out."""
    return hashlib.sha256(credential.encode("utf-8")).digest()


def normalize_client_name(name: str) -> str:
    """A client name in its one canonical spelling — the spelling the static half has always been
    registered under, the lowercased ``KUBECODER_CLIENT_TOKEN_<NAME>`` suffix
    (:func:`~kubecoder_controller.config._load_client_registry`). ``Bot`` and ``bot`` are therefore
    one client, and every collision, replace and revoke comparison in the credential lifecycle
    spells a name through here rather than comparing raw strings. Surrounding whitespace cannot
    reach the static half — an env-var suffix carries none — so it is stripped here too, leaving a
    wire-supplied name no padding trick for dodging a collision."""
    return name.strip().lower()


class ClientRegistry:
    """The **chart-provisioned** named clients, each held as ``(name, digest)`` — the static half of
    the set the guard resolves against, beside the durable
    :class:`~kubecoder_controller.client_credentials.ClientCredentialStore` of minted ones.

    A credential is **opaque** — nothing parses one — and the registry never keeps it in a form
    anything can read back: a record holds the credential's SHA-256 digest beside the client's
    stable name. :meth:`resolve` digests the presented bearer once and ``secrets.compare_digest``s
    that digest against each stored one. It is a **scan**, deliberately not a mapping keyed by the
    digest, whose ``__eq__`` would be the plain ``==`` the constant-time compare exists to avoid;
    the registered set is a handful of static clients, so the scan costs nothing. Every record is
    compared on every resolve — no early break, so the time taken does not narrow down which client
    matched.
    """

    def __init__(self, credentials: Mapping[str, str]) -> None:
        self._records = tuple(
            (name, credential_digest(credential))
            for name, credential in sorted(credentials.items())
            if credential
        )

    @property
    def names(self) -> tuple[str, ...]:
        """The registered client names, sorted. This is the loggable half of a record — the other
        half is a digest, and neither is a credential."""
        return tuple(name for name, _ in self._records)

    def resolve(self, token: str) -> ClientPrincipal | None:
        """The client principal whose credential is ``token``, or ``None``. An empty registry
        resolves nothing, which is what makes a controller with no client configured deny every
        client bearer rather than open surface ①."""
        presented = credential_digest(token)
        matched: str | None = None
        for name, stored in self._records:
            if secrets.compare_digest(presented, stored):
                matched = name
        return ClientPrincipal(matched) if matched is not None else None


def current_principal(request: Request) -> Principal:
    """The principal the guard resolved for this request — usable from a handler that takes a
    ``Request``, or declared as ``Depends(current_principal)``. A route's guard is a route-level
    dependency, which FastAPI solves before the endpoint's own parameter dependencies, so the
    attribute is set by the time a handler reads it."""
    return request.state.principal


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
    ``None`` when the token has no ``.`` (so the per-env control token, which is ``.``-free, never
    parses to an env principal). A client credential never reaches this: the guard resolves the
    registry first."""
    prefix, sep, _ = token.partition(".")
    return prefix if sep else None


def is_env_id_shaped(prefix: str) -> bool:
    """Whether ``prefix`` fully matches the documented env-id charset ``[a-z0-9-]+`` (DNS-safe).
    The guard rejects a non-matching prefix to 401 **without** a k8s read — the fail-closed fix so a
    forged prefix like ``"Bad/Name"`` never reaches ``control_secret_name()``. Uses ``fullmatch``,
    not a ``$`` anchor, so a trailing newline cannot slip past (``$`` matches before a ``\\n``)."""
    return bool(_ENV_ID_SHAPE.fullmatch(prefix))


class ControlSecretUnreadable(RuntimeError):
    """An env's ``{env_id}-control`` Secret could not be read, or a token stored in it would not
    decode — as distinct from the Secret (or the key) being **absent**, which is a 404 and a legible
    answer. Only the mint gate acts on the distinction; every other consumer catches this back
    to ``None``."""


@dataclass(frozen=True)
class ControlSecret:
    """What one read of an env's ``{env_id}-control`` Secret found, each value ``None`` where the
    Secret or the key is absent. ``checksum_key`` is the **stored form**, base64 and never decoded:
    it is random bytes only the controller uses, so there is no stored value of it that can fail."""

    control_token: str | None
    self_action_token: str | None
    checksum_key: str | None


def _read_control_data(k8s: K8sClient, env_id: str) -> Mapping[str, str]:
    """The ``data`` of the env's ``{env_id}-control`` Secret — empty when the Secret is absent —
    and :class:`ControlSecretUnreadable` when the read failed. ``get_secret`` already draws that
    line at the apiserver: ``None`` on a 404, re-raise otherwise."""
    name = naming.control_secret_name(env_id)
    try:
        secret = k8s.get_secret(name)
    except Exception as exc:
        raise ControlSecretUnreadable(f"could not read Secret {name}") from exc
    return (getattr(secret, "data", None) or {}) if secret else {}


def _decode_token(data: Mapping[str, str], env_id: str, key: str) -> str | None:
    """The token stored under ``key``, ``None`` when it is absent. A stored value that will not
    decode is :class:`ControlSecretUnreadable`: a caller that overwrote it would be overwriting a
    value it could not read."""
    raw = data.get(key)
    if not raw:
        return None
    try:
        return base64.b64decode(raw).decode("utf-8")
    except Exception as exc:
        raise ControlSecretUnreadable(
            f"the {key} stored in Secret {naming.control_secret_name(env_id)} does not decode"
        ) from exc


def read_control_secret_or_raise(k8s: K8sClient, env_id: str) -> ControlSecret:
    """The env's stored control Secret, raising :class:`ControlSecretUnreadable` when the read
    itself failed. The mint gate's entry point, and the only one that shows the failure: the gate
    mints each value on ``None`` (first create), so collapsing a failed read into ``None`` would
    mint over a stored value the controller could not read (R-002)."""
    data = _read_control_data(k8s, env_id)
    return ControlSecret(
        control_token=_decode_token(data, env_id, CONTROL_TOKEN_KEY),
        self_action_token=_decode_token(data, env_id, SELF_ACTION_TOKEN_KEY),
        checksum_key=data.get(SECRET_CHECKSUM_KEY) or None,
    )


def read_self_action_token(k8s: K8sClient, env_id: str) -> str | None:
    """The env's stored self-action token from its ``{env_id}-control`` Secret, or ``None`` when the
    Secret/key is absent **or any read-back fails** (fail-closed: a couldn't-resolve is an
    unrecognized principal → 401, never a surfaced 500)."""
    try:
        return _decode_token(_read_control_data(k8s, env_id), env_id, SELF_ACTION_TOKEN_KEY)
    except ControlSecretUnreadable:
        return None


def read_control_token(k8s: K8sClient, env_id: str) -> str | None:
    """The env's stored control token from its ``{env_id}-control`` Secret, or ``None`` when the
    Secret/key is absent **or any read-back fails** (fail-closed, mirroring
    :func:`read_self_action_token`). The reader behind every per-env control-token read but the mint
    gate's: the tunnel/session/project proxies (where ``None`` is their ``502 worker-unreachable`` —
    an unreadable token is a worker the controller cannot reach) and the best-effort
    rename/notification pushes (where ``None`` skips the push)."""
    try:
        return _decode_token(_read_control_data(k8s, env_id), env_id, CONTROL_TOKEN_KEY)
    except ControlSecretUnreadable:
        return None


def make_self_action_guard(
    context: ControllerContext,
) -> Callable[[str | None], Callable[..., None]]:
    """Build the per-route guard factory closed over ``context``. Call it with a route's self-action
    (``"restart"``) or ``None`` (operator-only) to get that route's FastAPI dependency."""

    def guard(self_action: str | None) -> Callable[..., None]:
        def dependency(request: Request, authorization: str | None = Header(default=None)) -> None:
            token = _bearer(authorization)
            if token is None:
                raise ProblemException(
                    401, ProblemType.unauthenticated, "Missing or invalid API token"
                )

            # Client principal — a named client, resolved by constant-time digest compare against
            # BOTH halves of the named-client set: the chart-provisioned static registry and the
            # durable store of minted credentials. Unrestricted: authorizes every route, exactly as
            # the single shared token did. An empty registry over an empty store resolves nothing,
            # so "none configured" denies. Both halves are scanned on EVERY resolve — no early
            # return between them, so the time taken never narrows down which half matched. A name
            # is never in both: startup drops a store record a static client shadows.
            static = context.settings.clients.resolve(token)
            minted = context.client_credentials.resolve(token)
            client = static or minted
            if client is not None:
                request.state.principal = client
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
            request.state.principal = EnvPrincipal(env_from_token)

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
