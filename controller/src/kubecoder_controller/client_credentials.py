"""The durable store of **minted** client credentials on the ZFS share (slice 187).

Surface ①'s named clients come in two halves. The **static** half is chart-provisioned — the bot
and the MCP adapter, each an OpenBao leaf arriving as ``KUBECODER_CLIENT_TOKEN_<NAME>`` and held in
:class:`~kubecoder_controller.auth.ClientRegistry` — and is revoked by dropping its chart entry and
redeploying. The **minted** half is this store: a credential the controller generated itself, for a
machine that enrolled or that an operator minted for. Both halves resolve; neither subsumes the
other (R1).

It is one small file beside the notification cursors and the repo MRU, the share's idiom for
durable state too small for a database (D046/D061)::

    <zfs>/system/client-credentials.json
    # {"clients": [{"name": "<client-name>", "digest": "<hex sha-256 of the credential>"}]}

**Nothing readable is ever written.** A record is a name and a one-way digest, so the file discloses
which machines hold a credential and nothing that would let anyone present one. A minted credential
exists in the controller for exactly the length of the :meth:`ClientCredentialStore.issue` call that
returned it; there is no read path that could return it a second time (D224).

**A name holds at most one record.** :meth:`ClientCredentialStore.issue` replaces rather than
accumulates, so revoke-by-name has exactly one record to remove and :meth:`resolve`'s no-early-break
scan never has two matches to arbitrate. Names are compared through
:func:`~kubecoder_controller.auth.normalize_client_name`, the spelling the static half already uses.

**A static client's name is never store-backed.** :meth:`issue` and :meth:`revoke` refuse one, and
a chart value added *later* for a name the store already holds is resolved the same way at
construction: the static client wins, being chart-provisioned, and the shadowed record is dropped
from the share rather than left for the resolver to arbitrate.

**Every read degrades to "nothing"** — absent file, unreadable file, garbage bytes, a malformed
entry. Degrading here means the credential does not resolve: a corrupt store closes the surface
rather than opening it, and never crashes the controller.

**A file that read into no record set at all closes the WRITE path with it.** An absent file is a
legitimately empty store and mints as normal. A file that is *there* and yielded no set — it could
not be opened or decoded, or it holds no ``clients`` list — is a fault, and this process has no set
to write from: :meth:`issue` and :meth:`revoke` raise
:class:`ClientCredentialStoreUnreadable` rather than persisting what they never read over records
still on disk. The file is read **once, at construction** (``context.py``), so the refusal lasts the
process: the operator makes the file readable and restarts the controller, and every record it holds
resolves again.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .auth import (
    CREDENTIAL_DIGEST_BYTES,
    ClientPrincipal,
    credential_digest,
    normalize_client_name,
)
from .config import SYSTEM_SUBDIR

logger = logging.getLogger(__name__)

CREDENTIALS_FILENAME = "client-credentials.json"

# The entropy behind a minted credential, in bytes fed to ``secrets.token_urlsafe`` (which renders
# them as ~43 url-safe characters). A credential is fully opaque — nothing parses one, and nothing
# derives anything from one — so its only security property is that it cannot be guessed (D224).
CREDENTIAL_ENTROPY_BYTES = 32

# What an unreadable file costs, said the same way in the log and on the wire. Both halves are
# operator-facing copy: the second sentence is the remedy, and a restart is part of it because the
# file is read once per process.
UNREADABLE_STORE_CONSEQUENCE = (
    "no minted client credential resolves, and no mint or revoke is taken, until the file is "
    "readable and the controller has been restarted"
)


# What a client name may be on the wire. A name is per-machine and proposed by whoever is asking
# for the credential (an enrolling client, or an operator calling the mint route), so it is checked
# rather than trusted: it is rendered into Telegram prompts, log lines and the share's JSON, and it
# keys the fleet stream's notification cursor. The form is the one the static half already has —
# the lowercased `KUBECODER_CLIENT_TOKEN_<NAME>` suffix — so both halves of the set read alike.
CLIENT_NAME_MAX_LENGTH = 40
CLIENT_NAME_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]*")
CLIENT_NAME_RULE = (
    f"a client name is 1-{CLIENT_NAME_MAX_LENGTH} characters of lowercase letters, digits, "
    "'.', '_' or '-', starting with a letter or a digit"
)


class ClientNameRefused(ValueError):
    """A name no record will be held under: blank, a static client's, or one the wire-level check
    refuses."""


class ClientCredentialStoreUnreadable(RuntimeError):
    """A write refused because the store never read the file it would overwrite. Nothing about the
    request is wrong: the share's file is there and could not be read into a record set, so the set
    in memory is not the set on disk and writing it would destroy records."""


def validate_client_name(name: str) -> str:
    """``name`` in the store's canonical spelling, or :class:`ClientNameRefused`.

    The **wire-level** check the store itself does not make — the store refuses only a blank name
    and a static client's, because those are the two a caller cannot fix by asking differently.
    Normalisation runs first, so a name is judged in the spelling it would be stored under and
    ``MacBook`` is accepted as ``macbook`` rather than refused for its case."""
    client = normalize_client_name(name)
    if not client:
        raise ClientNameRefused("a client name must not be blank")
    if len(client) > CLIENT_NAME_MAX_LENGTH or not CLIENT_NAME_PATTERN.fullmatch(client):
        raise ClientNameRefused(CLIENT_NAME_RULE)
    return client


@dataclass(frozen=True)
class IssuedCredential:
    """The one and only sighting of a minted credential. ``replaced`` is true when issuing dropped
    an existing record under the same name — the displaced credential stopped working at that
    moment, and the caller says so rather than letting its holder discover it."""

    name: str
    credential: str
    replaced: bool


class ClientCredentialStore:
    """The minted client credentials on the mounted share, resolvable without a restart.

    The records are held in memory as an immutable ``(name, digest)`` tuple and swapped whole under
    the writer lock, so :meth:`resolve` — which runs on every guarded request — takes no lock and
    never sees a half-applied write. This process is the file's only writer, so memory is the
    authority a write reads and modifies: reading the share back inside the write would let a file
    the controller could not parse silently diverge from the set it is resolving against.
    """

    def __init__(self, zfs_root: Path, static_names: Iterable[str]) -> None:
        self._root = zfs_root
        self._static = frozenset(normalize_client_name(name) for name in static_names)
        self._lock = threading.Lock()
        read = self._read_share()
        # A file that is there and produced no set is NOT an empty store: it closes `issue` and
        # `revoke` for this process's life, so the records on disk outlive the fault.
        self._unread = read is None
        stored = read or {}
        shadowed = sorted(name for name in stored if name in self._static)
        records = {name: digest for name, digest in stored.items() if name not in self._static}
        self._records = self._snapshot(records)
        if shadowed:
            logger.warning(
                "dropping minted credential(s) shadowed by a chart-provisioned client: %s",
                ", ".join(shadowed),
            )
            self._persist(records)
        if self.names:
            logger.info("surface ① minted clients: %s", ", ".join(self.names))

    @property
    def path(self) -> Path:
        return self._root / SYSTEM_SUBDIR / CREDENTIALS_FILENAME

    @property
    def names(self) -> tuple[str, ...]:
        """The store-backed client names, sorted. This is the loggable half of a record — the other
        half is a digest, and neither is a credential."""
        return tuple(name for name, _ in self._records)

    def is_static(self, name: str) -> bool:
        """Whether ``name`` belongs to a chart-provisioned client, under the registry's own
        normalization. The one comparison behind every refusal in the credential lifecycle."""
        return normalize_client_name(name) in self._static

    def resolve(self, credential: str) -> ClientPrincipal | None:
        """The client principal whose credential is ``credential``, or ``None``. A scan, not a
        mapping keyed by the digest — that mapping's ``__eq__`` would be the plain ``==`` the
        constant-time compare exists to avoid — and every record is compared with no early break,
        so the time taken does not narrow down which client matched."""
        presented = credential_digest(credential)
        matched: str | None = None
        for name, stored in self._records:
            if secrets.compare_digest(presented, stored):
                matched = name
        return ClientPrincipal(matched) if matched is not None else None

    def issue(self, name: str) -> IssuedCredential:
        """Mint a credential for ``name``, store its digest, and return the credential — the only
        time anything sees it. Replaces any record the name already held. Raises
        :class:`ClientNameRefused` for a blank name or a static client's, and
        :class:`ClientCredentialStoreUnreadable` when the store never read its file."""
        client = self._accept(name)
        self._refuse_unread_write()
        credential = secrets.token_urlsafe(CREDENTIAL_ENTROPY_BYTES)
        with self._lock:
            records = dict(self._records)
            replaced = records.pop(client, None) is not None
            records[client] = credential_digest(credential)
            self._persist(records)
        return IssuedCredential(name=client, credential=credential, replaced=replaced)

    def revoke(self, name: str) -> bool:
        """Drop ``name``'s record — effective on the next resolve, with no restart. ``False`` when
        the store held no record for it. Raises :class:`ClientNameRefused` for a blank name or a
        static client's: those are revoked by dropping the chart entry and redeploying, so silently
        doing nothing here would read as a revocation that took. Raises
        :class:`ClientCredentialStoreUnreadable` when the store never read its file — ahead of the
        "no such record" answer, which would be a lie about a set this process never saw."""
        client = self._accept(name)
        self._refuse_unread_write()
        with self._lock:
            records = dict(self._records)
            if records.pop(client, None) is None:
                return False
            self._persist(records)
        return True

    def _accept(self, name: str) -> str:
        client = normalize_client_name(name)
        if not client:
            raise ClientNameRefused("a client name must not be blank")
        if client in self._static:
            raise ClientNameRefused(
                f"{client!r} is a chart-provisioned client: its credential is revoked by dropping "
                "its chart entry and redeploying, and it is never minted here"
            )
        return client

    def _refuse_unread_write(self) -> None:
        if self._unread:
            raise ClientCredentialStoreUnreadable(
                f"{SYSTEM_SUBDIR}/{CREDENTIALS_FILENAME} on the share is present and could not be "
                f"read, so the controller holds no record set to write over it: "
                f"{UNREADABLE_STORE_CONSEQUENCE}"
            )

    def _persist(self, records: dict[str, bytes]) -> None:
        """Write ``records`` to the share and publish them, in that order — a set that resolves is
        a set the next controller process reads back."""
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "clients": [
                {"name": name, "digest": digest.hex()} for name, digest in sorted(records.items())
            ]
        }
        # tmp + rename, like every other write on the share: a concurrent reader sees the old file
        # or the new one, never a partial one.
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
        self._records = self._snapshot(records)

    @staticmethod
    def _snapshot(records: dict[str, bytes]) -> tuple[tuple[str, bytes], ...]:
        return tuple(sorted(records.items()))

    def _read_share(self) -> dict[str, bytes] | None:
        """The stored records, or ``None`` when the file is there and no record set could be read
        from it. An **absent** file is ``{}`` and stays silent — that is a fresh share, not a
        fault. An entry `_record_of` refuses is not this: the set was read, and is smaller."""
        path = self.path
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, UnicodeDecodeError):
            logger.error(
                "%s is present and could not be read: %s",
                path,
                UNREADABLE_STORE_CONSEQUENCE,
                exc_info=True,
            )
            return None
        entries = data.get("clients") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            logger.error(
                "%s holds no list of client records: %s", path, UNREADABLE_STORE_CONSEQUENCE
            )
            return None
        records: dict[str, bytes] = {}
        for entry in entries:
            record = _record_of(entry)
            if record is not None:
                records[record[0]] = record[1]
        return records


def _record_of(entry: object) -> tuple[str, bytes] | None:
    """One stored entry as ``(name, digest)``, or ``None`` when it is not one. A record that will
    not read back is skipped rather than kept: a truncated or non-hex digest is a record no
    presented credential could ever match, and a nameless one would resolve to a principal with no
    name to key per-client state by."""
    if not isinstance(entry, dict):
        return None
    name, digest = entry.get("name"), entry.get("digest")
    if not isinstance(name, str) or not isinstance(digest, str):
        return None
    client = normalize_client_name(name)
    if not client:
        return None
    try:
        raw = bytes.fromhex(digest)
    except ValueError:
        return None
    return (client, raw) if len(raw) == CREDENTIAL_DIGEST_BYTES else None
