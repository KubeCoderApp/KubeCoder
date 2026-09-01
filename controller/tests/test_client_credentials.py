"""The durable store of minted client credentials on the share (slice 187) —
:class:`ClientCredentialStore`.

What the guard does with a record it resolves is in ``test_auth.py``; what the share holds, what a
write and a revoke do to it, and what an unusable file degrades to, is here.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from kubecoder_controller.auth import ClientPrincipal
from kubecoder_controller.client_credentials import (
    CLIENT_NAME_MAX_LENGTH,
    ClientCredentialStore,
    ClientCredentialStoreUnreadable,
    ClientNameRefused,
    validate_client_name,
)

STATIC = ("bot", "mcp")


def _store(root: Path, static: tuple[str, ...] = STATIC) -> ClientCredentialStore:
    return ClientCredentialStore(root, static)


def test_a_share_holding_nothing_resolves_nothing(tmp_path: Path) -> None:
    # The first-ever start of a controller that has minted nothing: no file at all, and no bearer
    # resolves through the minted half.
    store = _store(tmp_path)
    assert store.names == ()
    assert store.resolve("anything") is None
    # Beside the notification cursors, under `system/` — the share's durable-small-state idiom.
    assert store.path == tmp_path / "system" / "client-credentials.json"


def test_an_issued_credential_resolves_to_its_client(tmp_path: Path) -> None:
    store = _store(tmp_path)
    issued = store.issue("laptop")
    assert issued.name == "laptop"
    assert issued.replaced is False
    assert store.resolve(issued.credential) == ClientPrincipal("laptop")
    assert store.names == ("laptop",)


def test_an_issued_credential_survives_a_new_store_over_the_same_share(tmp_path: Path) -> None:
    # Durable, which is the whole reason it is not held in memory: the controller process that
    # minted it is gone by the time the credential is presented.
    issued = _store(tmp_path).issue("laptop")
    assert _store(tmp_path).resolve(issued.credential) == ClientPrincipal("laptop")


def test_a_record_added_after_startup_resolves_with_no_restart(tmp_path: Path) -> None:
    # V05: the store is live, not a build-once snapshot. This is the same instance the guard holds
    # for the process's whole life — minting through it makes the credential resolve at once.
    store = _store(tmp_path)
    assert store.resolve("not-yet-minted") is None
    issued = store.issue("laptop")
    assert store.resolve(issued.credential) == ClientPrincipal("laptop")


def test_a_revoked_record_stops_resolving_at_once_and_stays_gone(tmp_path: Path) -> None:
    # V05/V26: revocation is immediate on the live store AND durable on the share.
    store = _store(tmp_path)
    issued = store.issue("laptop")
    assert store.revoke("laptop") is True
    assert store.resolve(issued.credential) is None
    assert store.names == ()
    assert _store(tmp_path).resolve(issued.credential) is None


def test_revoking_a_name_the_store_never_held_reports_nothing_removed(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert store.revoke("desktop") is False


def test_issuing_for_an_existing_name_replaces_the_record(tmp_path: Path) -> None:
    # V18: a name holds at most ONE record. The displaced credential stops working immediately, and
    # the caller is told that is what happened.
    store = _store(tmp_path)
    first = store.issue("laptop")
    second = store.issue("laptop")
    assert second.replaced is True
    assert store.resolve(first.credential) is None
    assert store.resolve(second.credential) == ClientPrincipal("laptop")
    assert store.names == ("laptop",)
    entries = json.loads(store.path.read_text(encoding="utf-8"))["clients"]
    assert [entry["name"] for entry in entries] == ["laptop"]


def test_a_name_is_spelled_the_way_the_static_registry_spells_it(tmp_path: Path) -> None:
    # The registry registers a static client under the lowercased env-var suffix, so `Bot` and
    # `bot` are one client. The store agrees: issuing `Laptop` and revoking ` laptop ` are the
    # same record, and two spellings of one name never become two records.
    store = _store(tmp_path)
    issued = store.issue("Laptop")
    assert issued.name == "laptop"
    assert store.issue(" LAPTOP ").replaced is True
    assert store.names == ("laptop",)
    assert store.revoke("laptop") is True


def test_a_static_clients_name_is_refused_by_issue_and_by_revoke(tmp_path: Path) -> None:
    # V19: those names key durable per-client state and are chart-provisioned — minting under one
    # is a collision the resolver should never have to arbitrate, and revoking one here would read
    # as a revocation that took when the only revocation is dropping the chart entry. The
    # comparison is the registry's normalization, not `==`.
    store = _store(tmp_path)
    for name in ("bot", "Bot", " MCP "):
        with pytest.raises(ClientNameRefused):
            store.issue(name)
        with pytest.raises(ClientNameRefused):
            store.revoke(name)
    assert store.names == ()
    assert store.is_static("Bot") is True
    assert store.is_static("laptop") is False


def test_a_blank_name_is_refused(tmp_path: Path) -> None:
    # A nameless record would resolve to a principal with no name to key per-client state by.
    store = _store(tmp_path)
    with pytest.raises(ClientNameRefused):
        store.issue("   ")


def test_a_record_a_chart_value_later_shadows_is_dropped_at_startup(tmp_path: Path) -> None:
    # V27: a chart value adding KUBECODER_CLIENT_TOKEN_LAPTOP for a name the store already holds
    # reintroduces the collision the request-time refusal exists to prevent. The static client wins
    # — it is chart-provisioned — and the shadowed record is dropped from the share rather than
    # left for the resolver to arbitrate.
    issued = _store(tmp_path).issue("laptop")
    shadowed = _store(tmp_path, ("bot", "mcp", "Laptop"))
    assert shadowed.names == ()
    assert shadowed.resolve(issued.credential) is None
    # Dropped on the share too, so a later deploy that removes the chart value does not resurrect
    # a credential the operator watched stop working.
    assert _store(tmp_path).names == ()


def test_the_share_holds_names_and_digests_and_never_a_readable_credential(tmp_path: Path) -> None:
    # V02: hashed, not encrypted — there is no key to provision, lose or rotate, and a credential
    # is not recoverable from the file. Only the client's name is.
    store = _store(tmp_path)
    issued = store.issue("laptop")
    on_disk = store.path.read_text(encoding="utf-8")
    assert issued.credential not in on_disk
    assert "laptop" in on_disk
    entry = json.loads(on_disk)["clients"][0]
    assert set(entry) == {"name", "digest"}
    # V03: nothing the store exposes hands the credential back — not the records, not `names`.
    assert issued.credential not in repr(vars(store))


def test_a_write_leaves_no_partial_file_behind(tmp_path: Path) -> None:
    # tmp + rename, like every other write on the share.
    store = _store(tmp_path)
    store.issue("laptop")
    assert [p.name for p in (tmp_path / "system").iterdir()] == ["client-credentials.json"]


def test_a_file_that_read_into_no_set_resolves_nothing_and_takes_no_write(tmp_path: Path) -> None:
    # V06/V04: every read degrades to "nothing", and degrading here CLOSES the surface — a corrupt
    # store must never open it, and must never crash the controller either. Each shape below is a
    # file that yielded NO record set at all, so the write path is closed with the read one: the
    # empty set in memory is not what the file holds, and persisting it would erase the difference.
    path = tmp_path / "system" / "client-credentials.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    for content in ("not json at all", "[]", '{"clients": {}}'):
        path.write_text(content, encoding="utf-8")
        store = _store(tmp_path)
        assert store.names == ()
        assert store.resolve("anything") is None
        with pytest.raises(ClientCredentialStoreUnreadable):
            store.issue("laptop")
        with pytest.raises(ClientCredentialStoreUnreadable):
            store.revoke("laptop")
        assert path.read_text(encoding="utf-8") == content


def test_a_file_whose_every_entry_is_unusable_is_an_empty_set_and_still_mints(
    tmp_path: Path,
) -> None:
    # The OTHER degrade shape, and deliberately not the refusal above: the `clients` list was read,
    # and `_record_of` dropped every entry in it, so the store holds a set that happens to be empty
    # and the next write replaces the file. A record no presented credential could ever match is
    # not a fault the store refuses to write over.
    path = tmp_path / "system" / "client-credentials.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    unusable = (
        '{"clients": ["laptop"]}',
        '{"clients": [{"name": "laptop"}]}',
        '{"clients": [{"name": "laptop", "digest": 7}]}',
        '{"clients": [{"name": "laptop", "digest": "zz"}]}',  # not hex
        '{"clients": [{"name": "laptop", "digest": "abcd"}]}',  # not a sha-256 width
        '{"clients": [{"name": "  ", "digest": "' + "ab" * 32 + '"}]}',  # nameless
    )
    for content in unusable:
        path.write_text(content, encoding="utf-8")
        store = _store(tmp_path)
        assert store.names == ()
        assert store.resolve("anything") is None

    store = _store(tmp_path)
    issued = store.issue("laptop")
    assert _store(tmp_path).resolve(issued.credential) == ClientPrincipal("laptop")


def test_an_unreadable_file_keeps_its_records_and_resolves_again_after_a_restart(
    tmp_path: Path,
) -> None:
    # V04, the card's reproduction verbatim (#742): a store holding `laptop` and `desktop`, the
    # file chmod 000, a fresh store, then one issue('newbox'). That write used to leave the share
    # holding `newbox` alone, de-enrolling both machines with nothing on disk to recover from.
    minted = _store(tmp_path)
    laptop = minted.issue("laptop")
    minted.issue("desktop")
    path, before = minted.path, minted.path.read_bytes()

    path.chmod(0o000)
    degraded = _store(tmp_path)
    assert degraded.names == ()
    assert degraded.resolve(laptop.credential) is None
    with pytest.raises(ClientCredentialStoreUnreadable):
        degraded.issue("newbox")

    path.chmod(0o644)
    assert path.read_bytes() == before
    # The remedy is the permissions fix AND a restart, in that order: the file is read once, at
    # construction, so this store resolves nothing for the rest of its process's life.
    assert degraded.resolve(laptop.credential) is None
    restarted = _store(tmp_path)
    assert restarted.names == ("desktop", "laptop")
    assert restarted.resolve(laptop.credential) == ClientPrincipal("laptop")


def test_a_present_unreadable_file_is_logged_and_an_absent_one_is_not(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # V05: the degrade is announced, naming the file and what it costs — a fault that explains
    # nothing is what made this Major. An ABSENT file is a legitimately empty store and stays
    # silent: that is what every fresh share is hit with.
    caplog.set_level(logging.ERROR)
    _store(tmp_path)
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []

    path = tmp_path / "system" / "client-credentials.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    for content in ("not json at all", '{"clients": {}}'):
        caplog.clear()
        path.write_text(content, encoding="utf-8")
        _store(tmp_path)
        logged = "\n".join(
            r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR
        )
        assert "client-credentials.json" in logged
        assert "no minted client credential resolves" in logged


def test_one_malformed_entry_does_not_take_the_usable_ones_with_it(tmp_path: Path) -> None:
    store = _store(tmp_path)
    issued = store.issue("laptop")
    payload = json.loads(store.path.read_text(encoding="utf-8"))
    payload["clients"].append({"name": "desktop", "digest": "not-hex"})
    store.path.write_text(json.dumps(payload), encoding="utf-8")
    reopened = _store(tmp_path)
    assert reopened.names == ("laptop",)
    assert reopened.resolve(issued.credential) == ClientPrincipal("laptop")


def test_resolve_scans_every_record_with_compare_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # V06: the match is decided by secrets.compare_digest over a SCAN — not by a mapping keyed by
    # the digest, whose __eq__ would be the plain `==` the constant-time property forbids. Every
    # record is compared on a hit too, so the time taken never narrows down which client matched.
    from kubecoder_controller import client_credentials

    store = _store(tmp_path)
    issued = store.issue("laptop")
    store.issue("desktop")
    calls: list[tuple[bytes, bytes]] = []
    real = client_credentials.secrets.compare_digest

    def _spy(a: bytes, b: bytes) -> bool:
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(client_credentials.secrets, "compare_digest", _spy)
    assert store.resolve(issued.credential) == ClientPrincipal("laptop")
    assert len(calls) == 2  # both records compared, no early break
    calls.clear()
    assert store.resolve("nothing") is None
    assert len(calls) == 2


def test_a_minted_credential_is_opaque_and_unguessable(tmp_path: Path) -> None:
    # D224: fully opaque random strings with no parseable structure — nothing in a credential
    # names the client it belongs to, and two credentials for one name are unrelated.
    store = _store(tmp_path)
    first = store.issue("laptop")
    second = store.issue("laptop")
    assert first.credential != second.credential
    assert "laptop" not in first.credential
    assert len(first.credential) >= 32


@pytest.mark.parametrize(
    "requested,stored",
    [
        ("laptop", "laptop"),
        ("MacBook", "macbook"),  # judged in the spelling it would be stored under, not refused
        ("  desktop  ", "desktop"),
        ("pvginkel.laptop-2", "pvginkel.laptop-2"),
        ("l" * CLIENT_NAME_MAX_LENGTH, "l" * CLIENT_NAME_MAX_LENGTH),
    ],
)
def test_validate_client_name_returns_the_canonical_spelling(requested: str, stored: str) -> None:
    assert validate_client_name(requested) == stored


@pytest.mark.parametrize(
    "requested",
    [
        "",
        "   ",
        "-laptop",  # must start with a letter or a digit
        ".laptop",
        "my laptop",
        "lap/top",  # a name rides a URL path segment on the revoke route
        "lap\ntop",  # interior whitespace; surrounding whitespace is normalised away
        "<b>laptop</b>",  # names reach Telegram prompts
        "l" * (CLIENT_NAME_MAX_LENGTH + 1),
    ],
)
def test_validate_client_name_refuses_what_the_wire_must_not_carry(requested: str) -> None:
    with pytest.raises(ClientNameRefused):
        validate_client_name(requested)


def test_validate_client_name_does_not_judge_a_static_name(tmp_path: Path) -> None:
    # The two checks are separate on purpose: this one is about the name's FORM, and the store owns
    # the static-name refusal (which the enrollment route asks for by `is_static` before parking a
    # request, and the mint route learns from `issue`).
    assert validate_client_name("Bot") == "bot"
    with pytest.raises(ClientNameRefused):
        _store(tmp_path).issue("Bot")
