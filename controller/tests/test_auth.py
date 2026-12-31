"""Adversarial guard suite for surface ①'s principal model + self-action guard (slice 039, D102).

Drives the guard through the real FastAPI app (``TestClient`` + ``FakeCoreV1``) — no cluster, no
network. Every **named client** is unrestricted and resolves to its own principal (CT-04); an
env-scoped principal is authorized ONLY on its own env's whitelisted self-actions — ``restart``,
``stop``, ``rename`` and ``read``, the in-pod verb set ruled once in slice 152 (CT-05), and
``timers`` (slice 227). Every other outcome is a 403 (recognized env principal,
non-whitelisted/cross-env — CT-06/CT-07) or a 401 (absent / garbage / charset-invalid / unknown-env
/ wrong-body — CT-08).
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
from typing import Annotated, Any

import pytest
from fastapi import Depends

from kubecoder_controller.app import create_app
from kubecoder_controller.auth import (
    ClientPrincipal,
    Principal,
    current_principal,
    make_self_action_guard,
)
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.live import LivePod
from kubecoder_controller.metadata import MetadataStore

from .conftest import (
    SAMPLE_DEPLOYMENT_ID,
    SAMPLE_MANIFEST,
    FakeCoreV1,
    drive_sse,
    fake_secret_catalog,
    make_context,
    write_env,
)

ENV_ID = "pvginkel-da-abc"
OTHER_ENV_ID = "netide-thing-def"
BOT = {"Authorization": "Bearer test-token"}  # sample_settings' `bot` client
MCP = {"Authorization": "Bearer mcp-test-token"}  # sample_settings' `mcp` client
SELF_ACTION_BODY = "self-action-body"


def _env_token(env_id: str, body: str = SELF_ACTION_BODY) -> str:
    return f"{env_id}.{body}"


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _seed_self_action_secret(core: FakeCoreV1, env_id: str, token: str) -> None:
    """Seed the env's ``{env_id}-control`` Secret with a ``selfActionToken`` the way the real apply
    path stores it: a ``.data`` mapping of base64-encoded values (FakeCoreV1's round-trip shape)."""
    from types import SimpleNamespace

    existing = getattr(core.secrets.get(f"{env_id}-control"), "data", None) or {}
    data = dict(existing)
    data["selfActionToken"] = base64.b64encode(token.encode()).decode()
    core.secrets[f"{env_id}-control"] = SimpleNamespace(data=data)


def _running_pod_service(on_disk: dict[str, Any]) -> tuple[Any, Any]:
    from kubecoder_controller.podcomposer import PodComposer

    config = ControllerConfig.model_validate(_sample_config())
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
    composed = composer.compose(
        ENV_ID,
        "pvginkel/DesignAssistant",
        _manifest(on_disk),
        "tok",
        _env_token(ENV_ID),
        "checksum-key",
        None,
        catalog_names=composer.catalog_names(),
    )
    return composed.pod, composed.service


def _sample_config() -> dict[str, Any]:
    from .conftest import SAMPLE_CONFIG

    return SAMPLE_CONFIG


def _manifest(on_disk: dict[str, Any]) -> Any:
    from kubecoder_contracts import Manifest

    return Manifest.model_validate(on_disk)


def _running_env_setup(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    core: FakeCoreV1,
) -> Any:
    """A running env whose pod+Service are present in ``core`` so a lifecycle POST gets past the
    guard to the handler."""
    write_env(metadata_store, ENV_ID, "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST)
    pod, service = _running_pod_service(SAMPLE_MANIFEST)
    core.pods_named[ENV_ID] = pod
    if service is not None:
        core.services_named[ENV_ID] = service
    context = make_context(config, settings, metadata_store, core_v1=core)
    context.cache.set_pod(ENV_ID, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    return context


# --- CT-04: every named client is unrestricted (no regression to the shared-token path) -


def test_client_token_unrestricted_on_env_and_non_env_routes(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-01 (CT-04): a named client's credential authorizes a non-env route (GET /environments)
    # AND an own-env lifecycle route (POST .../stop) exactly as the shared token did — the
    # authorization model is flat, so BOTH named clients drive both routes.
    write_env(metadata_store, ENV_ID, "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST)
    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())
    context.cache.set_pod(ENV_ID, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    assert client.get("/environments", headers=BOT).status_code == 200
    assert client.get("/environments", headers=MCP).status_code == 200
    # stop is a self-action now; a client credential still drives it unchanged (2xx).
    assert client.post(f"/environments/{ENV_ID}/stop", headers=BOT).status_code in (200, 202)
    assert client.post(f"/environments/{ENV_ID}/stop", headers=MCP).status_code in (200, 202)


def test_missing_and_bad_client_bearer_401(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-02 (CT-08): no Authorization header and a wrong bearer both → 401 (the client path's
    # failure semantics are the shared token's, unchanged).
    write_env(metadata_store, ENV_ID, "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST)
    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    assert client.get("/environments").status_code == 401
    assert client.get("/environments", headers=_bearer("wrong")).status_code == 401


# --- CT-05: the in-pod verb set via the env token is allowed on its own env --------------


def test_env_token_own_restart_allowed(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-03 (CT-05): the env's own self-action token on its own restart route → 202, the restart
    # runs identically to the operator path. This is the verb an in-pod dev needs to apply a config
    # fix without leaving the environment.
    core = FakeCoreV1()
    context = _running_env_setup(config, settings, metadata_store, core)
    _seed_self_action_secret(core, ENV_ID, _env_token(ENV_ID))
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    resp = client.post(f"/environments/{ENV_ID}/restart", headers=_bearer(_env_token(ENV_ID)))
    assert resp.status_code == 202
    assert resp.json()["envId"] == ENV_ID


def test_env_token_own_stop_allowed(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 152 / #553: `stop` joined the whitelist, so a dev can shut their own env down from
    # inside it. It was operator-only until this slice — the widening is deliberate and ruled.
    core = FakeCoreV1()
    context = _running_env_setup(config, settings, metadata_store, core)
    _seed_self_action_secret(core, ENV_ID, _env_token(ENV_ID))
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    resp = client.post(f"/environments/{ENV_ID}/stop", headers=_bearer(_env_token(ENV_ID)))
    assert resp.status_code in (200, 202)


# --- CT-06: cross-env env token on a self-action is refused (403) ------------------------


def test_env_token_cross_env_restart_403(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-04 (CT-06): env A's token on env B's restart route → 403 (token parses to A + matches
    # A's Secret, but the route's {env_id} is B). No restart.
    core = FakeCoreV1()
    context = _running_env_setup(config, settings, metadata_store, core)
    _seed_self_action_secret(core, OTHER_ENV_ID, _env_token(OTHER_ENV_ID))
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    resp = client.post(f"/environments/{ENV_ID}/restart", headers=_bearer(_env_token(OTHER_ENV_ID)))
    assert resp.status_code == 403
    assert resp.json()["type"] == "forbidden"


# --- CT-07: env token on non-whitelisted routes is refused (403) ------------------------


def test_env_token_own_reset_403(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-05 (CT-07): the env's own token on its own reset route → 403 — reset is NOT whitelisted.
    core = FakeCoreV1()
    write_env(metadata_store, ENV_ID, "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST)
    _seed_self_action_secret(core, ENV_ID, _env_token(ENV_ID))
    context = make_context(config, settings, metadata_store, core_v1=core)
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    resp = client.post(f"/environments/{ENV_ID}/reset", headers=_bearer(_env_token(ENV_ID)))
    assert resp.status_code == 403
    assert resp.json()["type"] == "forbidden"


def test_env_token_non_whitelisted_routes_403(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-06 (CT-07): the env's own token on an own-env lifecycle route that is NOT on the
    # whitelist (POST .../kill) AND a non-env route (GET /repos) → 403 on both (default-deny).
    core = FakeCoreV1()
    write_env(metadata_store, ENV_ID, "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST)
    _seed_self_action_secret(core, ENV_ID, _env_token(ENV_ID))
    context = make_context(config, settings, metadata_store, core_v1=core)
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    kill = client.post(f"/environments/{ENV_ID}/kill", headers=_bearer(_env_token(ENV_ID)))
    assert kill.status_code == 403 and kill.json()["type"] == "forbidden"
    repos = client.get("/repos", headers=_bearer(_env_token(ENV_ID)))
    assert repos.status_code == 403 and repos.json()["type"] == "forbidden"


# --- CT-08: absent / unparseable / unknown / wrong-body bearers → 401 -------------------


def test_garbage_no_dot_bearer_401(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-07 (CT-08): a bearer with no '.' that no client registered (garbage, or a
    # control-token-shaped value) never parses to an env principal → 401 (a control token can never
    # authorize surface ①).
    core = FakeCoreV1()
    context = _running_env_setup(config, settings, metadata_store, core)
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    resp = client.post(f"/environments/{ENV_ID}/restart", headers=_bearer("no-dot-here"))
    assert resp.status_code == 401
    assert resp.json()["type"] == "unauthenticated"


def test_unknown_env_prefix_401(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-08 (CT-08): a syntactically-valid but unknown env prefix (no Secret) → get_secret None →
    # 401.
    core = FakeCoreV1()
    context = _running_env_setup(config, settings, metadata_store, core)
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    resp = client.post(
        "/environments/doesnotexist-aaaaaa/restart",
        headers=_bearer("doesnotexist-aaaaaa.body"),
    )
    assert resp.status_code == 401
    assert resp.json()["type"] == "unauthenticated"


def test_real_env_wrong_body_401(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-09 (CT-08): a real env's prefix but the WRONG token body → the full-token compare fails
    # → 401 (the prefix alone never authorizes).
    core = FakeCoreV1()
    context = _running_env_setup(config, settings, metadata_store, core)
    _seed_self_action_secret(core, ENV_ID, _env_token(ENV_ID))
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    resp = client.post(
        f"/environments/{ENV_ID}/restart", headers=_bearer(_env_token(ENV_ID, "WRONG-body"))
    )
    assert resp.status_code == 401
    assert resp.json()["type"] == "unauthenticated"


# --- CT-08 (MAJOR fail-closed fix): a charset-invalid prefix → 401 with NO get_secret ---


class _RaisingSecretCoreV1(FakeCoreV1):
    """A FakeCoreV1 whose ``read_namespaced_secret`` raises a NON-404 ApiException (the way a real
    cluster would reject a syntactically-invalid Secret name). It proves the guard never reaches the
    read for a charset-invalid prefix — and that even if it did, the fail-closed read-back would not
    surface a 500."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.secret_reads: list[str] = []

    def read_namespaced_secret(self, name: str, _ns: str, **_kw: Any) -> Any:
        from .conftest import _api_exception

        self.secret_reads.append(name)
        raise _api_exception(422, body=f'Secret "{name}" is invalid')


@pytest.mark.parametrize("prefix", ["Bad/Name", "a b", "", "envabc\n"])
def test_charset_invalid_prefix_401_no_secret_read(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, prefix: str
) -> None:
    # TS-01-10 (CT-08, MAJOR fix): a token whose '.'-prefix is charset-invalid as a k8s name is
    # rejected 401 by is_env_id_shaped BEFORE any get_secret — so it can never re-raise a non-404 as
    # a 500. The raising fake would surface a non-404 if the guard ever called it; assert it never
    # did (secret_reads stays empty) and the response is a clean 401. The "envabc\n" case (M-1) pins
    # the fullmatch fix: a `$`-anchored regex matches before a trailing newline, so a "envabc\n"
    # prefix would otherwise slip past the PRIMARY guard and reach the read — fullmatch rejects it.
    core = _RaisingSecretCoreV1()
    context = _running_env_setup(config, settings, metadata_store, core)
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    resp = client.post(f"/environments/{ENV_ID}/restart", headers=_bearer(f"{prefix}.body"))
    assert resp.status_code == 401
    assert resp.json()["type"] == "unauthenticated"
    assert core.secret_reads == []  # the read-back was never reached


def test_valid_prefix_read_back_failure_fails_closed_401(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-08 (belt-and-suspenders): a charset-VALID env prefix whose Secret read raises a NON-404 is
    # treated as fail-closed → 401, never a surfaced 500. Proves read_self_action_token swallows ANY
    # read failure (so even if the charset guard were ever loosened, the guard cannot leak a 500).
    core = _RaisingSecretCoreV1()
    context = _running_env_setup(config, settings, metadata_store, core)
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    resp = client.post(f"/environments/{ENV_ID}/restart", headers=_bearer(_env_token(ENV_ID)))
    assert resp.status_code == 401
    assert resp.json()["type"] == "unauthenticated"
    assert core.secret_reads == [f"{ENV_ID}-control"]  # the read WAS attempted and failed closed


@pytest.mark.parametrize("good", ["envabc", "pvginkel-da-abc", "a", "0-9-z"])
def test_is_env_id_shaped_accepts_valid_env_ids(good: str) -> None:
    from kubecoder_controller.auth import is_env_id_shaped

    assert is_env_id_shaped(good)


@pytest.mark.parametrize("bad", ["Bad/Name", "a b", "", "envabc\n", "\nenvabc", "env.abc", "ENV"])
def test_is_env_id_shaped_rejects_invalid_prefixes(bad: str) -> None:
    # M-1: the predicate must FULLY match — a trailing/leading newline is rejected. A `$`-anchored
    # regex would accept "envabc\n" (`$` matches before a trailing \n); fullmatch won't.
    from kubecoder_controller.auth import is_env_id_shaped

    assert not is_env_id_shaped(bad)


# --- slice 062: the shared control-token reader (CT-A14 existence + fail-closed shape) ---


def _seed_control_secret(core: FakeCoreV1, env_id: str, token: str) -> None:
    """Seed the env's ``{env_id}-control`` Secret with a base64-encoded ``controlToken`` — the
    round-trip shape FakeCoreV1 stores (stringData → base64 data)."""
    from types import SimpleNamespace

    existing = getattr(core.secrets.get(f"{env_id}-control"), "data", None) or {}
    data = dict(existing)
    data["controlToken"] = base64.b64encode(token.encode()).decode()
    core.secrets[f"{env_id}-control"] = SimpleNamespace(data=data)


def _k8s(core: FakeCoreV1) -> Any:
    from kubecoder_controller.k8s import K8sClient

    return K8sClient("kubecoder-prd", core, None)


def test_read_control_token_present_returns_decoded() -> None:
    # TS-03-03: a present control Secret → the decoded controlToken (base64 round-trip).
    from kubecoder_controller.auth import read_control_token

    core = FakeCoreV1()
    _seed_control_secret(core, ENV_ID, "the-control-token")
    assert read_control_token(_k8s(core), ENV_ID) == "the-control-token"


def test_read_control_token_absent_returns_none() -> None:
    # TS-03-03: no Secret (and a Secret missing the key) → None.
    from types import SimpleNamespace

    from kubecoder_controller.auth import read_control_token

    core = FakeCoreV1()
    assert read_control_token(_k8s(core), ENV_ID) is None
    core.secrets[f"{ENV_ID}-control"] = SimpleNamespace(data={"selfActionToken": "x"})
    assert read_control_token(_k8s(core), ENV_ID) is None  # key absent → None


def test_read_control_token_read_failure_fails_closed() -> None:
    # TS-03-03: a Secret read that raises a NON-404 fails closed to None (never a surfaced 500) —
    # mirrors read_self_action_token.
    from kubecoder_controller.auth import read_control_token

    core = _RaisingSecretCoreV1()
    assert read_control_token(_k8s(core), ENV_ID) is None
    assert core.secret_reads == [f"{ENV_ID}-control"]  # the read WAS attempted, then failed closed


# --- slice 144 (R1): the mint gate's entry point, which sees a failed read ---------------


def test_read_or_raise_returns_none_for_an_absent_secret_or_key() -> None:
    # Absence is a legible answer (a 404) and stays a None on the raising entry point too — it is
    # what tells the mint gate this is a first create. Each value is absent on its own: a Secret
    # written before the checksum key existed holds both tokens and no key.
    from types import SimpleNamespace

    from kubecoder_controller.auth import ControlSecret, read_control_secret_or_raise

    core = FakeCoreV1()
    nothing = ControlSecret(control_token=None, self_action_token=None, checksum_key=None)
    assert read_control_secret_or_raise(_k8s(core), ENV_ID) == nothing  # no Secret at all
    core.secrets[f"{ENV_ID}-control"] = SimpleNamespace(data={"other": "x"})
    assert read_control_secret_or_raise(_k8s(core), ENV_ID) == nothing  # Secret without the keys
    _seed_control_secret(core, ENV_ID, "the-control-token")
    assert read_control_secret_or_raise(_k8s(core), ENV_ID) == ControlSecret(
        control_token="the-control-token", self_action_token=None, checksum_key=None
    )


def test_read_or_raise_propagates_a_failed_read() -> None:
    # R1: a NON-404 is a FAILED read, not an absence, and the mint gate must see the difference —
    # it mints on absence, and minting over a Secret it could not read desyncs the kept pod (R-002).
    # One read answers for every value, so no value can fail where another succeeded.
    from kubecoder_controller.auth import ControlSecretUnreadable, read_control_secret_or_raise

    core = _RaisingSecretCoreV1()
    with pytest.raises(ControlSecretUnreadable):
        read_control_secret_or_raise(_k8s(core), ENV_ID)
    assert core.secret_reads == [f"{ENV_ID}-control"]


@pytest.mark.parametrize("key", ["controlToken", "selfActionToken"])
def test_read_or_raise_treats_an_undecodable_stored_token_as_a_failed_read(key: str) -> None:
    # A value that is PRESENT but will not decode is on the failure side of the line: minting over
    # it overwrites a token the controller could not read, which is the defect R1 closes.
    from types import SimpleNamespace

    from kubecoder_controller.auth import (
        ControlSecretUnreadable,
        read_control_secret_or_raise,
        read_control_token,
        read_self_action_token,
    )

    core = FakeCoreV1()
    core.secrets[f"{ENV_ID}-control"] = SimpleNamespace(
        data={key: base64.b64encode(b"\xff\xfe").decode()}  # not UTF-8
    )
    with pytest.raises(ControlSecretUnreadable):
        read_control_secret_or_raise(_k8s(core), ENV_ID)
    # the fail-closed consumers still fail closed
    assert read_control_token(_k8s(core), ENV_ID) is None
    assert read_self_action_token(_k8s(core), ENV_ID) is None


def test_the_checksum_key_is_read_in_its_stored_form() -> None:
    # Random bytes that are no text: handed over exactly as stored, so no stored value of the key
    # can fail a bring-up, and what is applied again is what was read.
    from types import SimpleNamespace

    from kubecoder_controller.auth import read_control_secret_or_raise

    stored = base64.b64encode(b"\xff\xfe\x00").decode()
    core = FakeCoreV1()
    core.secrets[f"{ENV_ID}-control"] = SimpleNamespace(data={"checksumKey": stored})
    assert read_control_secret_or_raise(_k8s(core), ENV_ID).checksum_key == stored


# --- CT-10: rename joins the self-action whitelist (own-env allowed, cross-env refused) --


def _rename_setup(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    core: FakeCoreV1,
) -> Any:
    """Both ENV_ID and OTHER_ENV_ID materialised (non-deleting), so a rename can reach the service
    on its own route and a cross-env attempt has a real target B whose state we can re-read."""
    write_env(metadata_store, ENV_ID, "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST)
    write_env(metadata_store, OTHER_ENV_ID, "netide/Thing", manifest=SAMPLE_MANIFEST)
    return make_context(config, settings, metadata_store, core_v1=core)


def test_env_token_own_rename_allowed(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-08-01 (CT-10): env A's own self-action token on its OWN rename route → 200, AND A's
    # metadata name actually changed (the own-env rename really ran via the whitelist). The env is
    # not running, so the best-effort push is simply skipped — the durable rename still returns 200.
    core = FakeCoreV1()
    context = _rename_setup(config, settings, metadata_store, core)
    _seed_self_action_secret(core, ENV_ID, _env_token(ENV_ID))
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    resp = client.post(
        f"/environments/{ENV_ID}/rename",
        headers=_bearer(_env_token(ENV_ID)),
        json={"name": "renamed-by-self"},
    )
    assert resp.status_code == 200
    assert resp.json()["name"] == "renamed-by-self"
    assert metadata_store.read(ENV_ID).name == "renamed-by-self"  # own-env rename really happened


def test_env_token_cross_env_rename_403_no_rename(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-08-02 (CT-10): env A's token on env B's rename route → 403 forbidden AND B is NOT renamed
    # (the guard refuses before the service runs). A bare 403 is insufficient — the no-rename
    # assertion is the security boundary the slice exists to extend.
    core = FakeCoreV1()
    context = _rename_setup(config, settings, metadata_store, core)
    _seed_self_action_secret(core, ENV_ID, _env_token(ENV_ID))
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    resp = client.post(
        f"/environments/{OTHER_ENV_ID}/rename",
        headers=_bearer(_env_token(ENV_ID)),
        json={"name": "hijacked"},
    )
    assert resp.status_code == 403
    assert resp.json()["type"] == "forbidden"
    assert metadata_store.read(OTHER_ENV_ID).name is None  # B was never renamed


def test_client_token_rename_unrestricted(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-08-03 (CT-10): a named client principal is unrestricted on the rename route.
    core = FakeCoreV1()
    context = _rename_setup(config, settings, metadata_store, core)
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    resp = client.post(f"/environments/{ENV_ID}/rename", headers=BOT, json={"name": "by-operator"})
    assert resp.status_code == 200
    assert metadata_store.read(ENV_ID).name == "by-operator"


# --- slice 089: the env self-read joins the whitelist (GET /environments/{envId}) -------


def _self_read_setup(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    core: FakeCoreV1,
) -> Any:
    """A running ENV_ID whose GET /environments/{envId} returns 200 for an authorized principal."""
    write_env(metadata_store, ENV_ID, "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST)
    context = make_context(config, settings, metadata_store, core_v1=core)
    context.cache.set_pod(ENV_ID, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    return context


def test_env_token_own_self_read_allowed(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The env's own self-action token self-reads its OWN env (D184, `read` on the whitelist) → 200,
    # and it is really this env's snapshot.
    core = FakeCoreV1()
    context = _self_read_setup(config, settings, metadata_store, core)
    _seed_self_action_secret(core, ENV_ID, _env_token(ENV_ID))
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    resp = client.get(f"/environments/{ENV_ID}", headers=_bearer(_env_token(ENV_ID)))
    assert resp.status_code == 200
    assert resp.json()["envId"] == ENV_ID


def test_env_token_cross_env_self_read_403(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Env B's token on env A's self-read route → 403 (parses to B + matches B's Secret, but the
    # route's {env_id} is A). The default-deny cross-env boundary holds for `read` too.
    core = FakeCoreV1()
    context = _self_read_setup(config, settings, metadata_store, core)
    _seed_self_action_secret(core, OTHER_ENV_ID, _env_token(OTHER_ENV_ID))
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    resp = client.get(f"/environments/{ENV_ID}", headers=_bearer(_env_token(OTHER_ENV_ID)))
    assert resp.status_code == 403
    assert resp.json()["type"] == "forbidden"


def test_self_read_absent_or_garbage_bearer_401(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # No bearer and a garbage bearer both → 401 on the self-read route (it still authenticates — it
    # is NOT the unauthenticated /catalog).
    core = FakeCoreV1()
    context = _self_read_setup(config, settings, metadata_store, core)
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    assert client.get(f"/environments/{ENV_ID}").status_code == 401
    assert client.get(f"/environments/{ENV_ID}", headers=_bearer("no-dot-here")).status_code == 401


def test_client_self_read_unrestricted_and_unknown_env_404(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A named client stays unrestricted on the self-read (200 for a real env); an unknown env
    # under a client credential still 404s — the response shape/behaviour is otherwise unchanged.
    core = FakeCoreV1()
    context = _self_read_setup(config, settings, metadata_store, core)
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    assert client.get(f"/environments/{ENV_ID}", headers=BOT).status_code == 200
    assert client.get("/environments/ghost-000000", headers=BOT).status_code == 404


# --- the image-drift read rides the same `read` self-action ------------------------------


def test_env_token_own_image_drift_allowed(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # `kc env describe` reads its own env's image drift with the pod's self-action token: the same
    # `read` whitelist entry as the self-read, so no new self-action.
    core = FakeCoreV1()
    context = _self_read_setup(config, settings, metadata_store, core)
    _seed_self_action_secret(core, ENV_ID, _env_token(ENV_ID))
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    resp = client.get(f"/environments/{ENV_ID}/image-drift", headers=_bearer(_env_token(ENV_ID)))
    assert resp.status_code == 200
    assert resp.json() == {"stale": [], "unchecked": []}


def test_env_token_cross_env_image_drift_403(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    core = FakeCoreV1()
    context = _self_read_setup(config, settings, metadata_store, core)
    _seed_self_action_secret(core, OTHER_ENV_ID, _env_token(OTHER_ENV_ID))
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    resp = client.get(
        f"/environments/{ENV_ID}/image-drift", headers=_bearer(_env_token(OTHER_ENV_ID))
    )
    assert resp.status_code == 403
    assert resp.json()["type"] == "forbidden"


# --- slice 253: the manifest check is a self-action of its own, `check` -------------------

_CHECK_BODY = {"repo": "pvginkel/DesignAssistant", "manifest": "cwd: DesignAssistant\n"}


def test_env_token_own_manifest_check_allowed(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # `kc env check` sends the pod's self-action token to the route under its own env.
    core = FakeCoreV1()
    context = _self_read_setup(config, settings, metadata_store, core)
    _seed_self_action_secret(core, ENV_ID, _env_token(ENV_ID))
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    resp = client.post(
        f"/environments/{ENV_ID}/manifest-check",
        headers=_bearer(_env_token(ENV_ID)),
        json=_CHECK_BODY,
    )
    assert resp.status_code == 204


def test_env_token_cross_env_manifest_check_403(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    core = FakeCoreV1()
    context = _self_read_setup(config, settings, metadata_store, core)
    _seed_self_action_secret(core, OTHER_ENV_ID, _env_token(OTHER_ENV_ID))
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    resp = client.post(
        f"/environments/{ENV_ID}/manifest-check",
        headers=_bearer(_env_token(OTHER_ENV_ID)),
        json=_CHECK_BODY,
    )
    assert resp.status_code == 403
    assert resp.json()["type"] == "forbidden"


@pytest.mark.parametrize(
    "headers", [{}, _bearer("garbage"), _bearer(_env_token(ENV_ID, "not-the-stored-secret"))]
)
def test_manifest_check_without_a_known_bearer_401(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    headers: dict[str, str],
) -> None:
    core = FakeCoreV1()
    context = _self_read_setup(config, settings, metadata_store, core)
    _seed_self_action_secret(core, ENV_ID, _env_token(ENV_ID))
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    resp = client.post(f"/environments/{ENV_ID}/manifest-check", headers=headers, json=_CHECK_BODY)
    assert resp.status_code == 401
    assert resp.json()["type"] == "unauthenticated"


def test_the_manifest_check_self_action_is_on_the_whitelist() -> None:
    from kubecoder_controller.auth import SELF_ACTION_CHECK, WHITELIST_SELF_ACTIONS

    assert SELF_ACTION_CHECK == "check"
    assert WHITELIST_SELF_ACTIONS == {"restart", "stop", "rename", "read", "timers", "check"}


# --- slice 164: the pushed state stream rides the same `read` self-action ----------------


def test_env_token_own_state_stream_allowed(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The pod's own self-action token opens its own env's pushed-state stream — the same `read`
    # whitelist entry as the self-read, since it is the same resource by another delivery.
    core = FakeCoreV1()
    context = _self_read_setup(config, settings, metadata_store, core)
    _seed_self_action_secret(core, ENV_ID, _env_token(ENV_ID))
    status, headers, frames = asyncio.run(
        drive_sse(
            create_app(context),
            f"/environments/{ENV_ID}/state",
            headers=_bearer(_env_token(ENV_ID)),
        )
    )
    assert status == 200
    assert headers["content-type"].startswith("text/event-stream")
    assert json.loads(frames[0].removeprefix(b"data: "))["envId"] == ENV_ID


def test_env_token_cross_env_state_stream_403(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Env B's token on env A's stream → 403, and nothing is streamed.
    core = FakeCoreV1()
    context = _self_read_setup(config, settings, metadata_store, core)
    _seed_self_action_secret(core, OTHER_ENV_ID, _env_token(OTHER_ENV_ID))
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    resp = client.get(f"/environments/{ENV_ID}/state", headers=_bearer(_env_token(OTHER_ENV_ID)))
    assert resp.status_code == 403
    assert resp.json()["type"] == "forbidden"


def test_state_stream_absent_or_garbage_bearer_401(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    core = FakeCoreV1()
    context = _self_read_setup(config, settings, metadata_store, core)
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    assert client.get(f"/environments/{ENV_ID}/state").status_code == 401
    garbage = client.get(f"/environments/{ENV_ID}/state", headers=_bearer("no-dot-here"))
    assert garbage.status_code == 401


def test_client_opens_the_fleet_stream_and_an_env_principal_cannot(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 182: the fleet stream is a fleet-wide read, so it is the client principal's — an
    # env-scoped principal has no business reading every env and is refused before a byte is
    # written. Not a whitelist entry: `read` covers an env's own state, not the fleet's.
    core = FakeCoreV1()
    context = _self_read_setup(config, settings, metadata_store, core)
    _seed_self_action_secret(core, ENV_ID, _env_token(ENV_ID))
    from fastapi.testclient import TestClient

    app = create_app(context)
    client = TestClient(app)
    refused = client.get("/stream", headers=_bearer(_env_token(ENV_ID)))
    assert refused.status_code == 403 and refused.json()["type"] == "forbidden"
    assert client.get("/stream").status_code == 401
    assert client.get("/stream", headers=_bearer("no-dot-here")).status_code == 401

    def depart() -> None:
        context.fleet_stream_hub.forget(ENV_ID)

    context.fleet_stream_hub.publish(ENV_ID, context.store.get(ENV_ID))
    status, headers, frames = asyncio.run(
        drive_sse(app, "/stream", headers=BOT, want=2, on_open=depart)
    )
    assert status == 200
    assert headers["content-type"].startswith("text/event-stream")
    # The first frame is the usage channel's connect seed (slice 251).
    assert frames[0].startswith(b"event: usage\ndata: ")
    assert frames[1] == b'event: gone\ndata: {"envId":"%s"}\n\n' % ENV_ID.encode()


def test_any_client_reads_the_usage_and_an_env_principal_cannot(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 251 V02: the usage is the fleet stream's kind of read — every named client may, an
    # env-scoped principal is refused, its own env's `read` notwithstanding.
    core = FakeCoreV1()
    context = _self_read_setup(config, settings, metadata_store, core)
    _seed_self_action_secret(core, ENV_ID, _env_token(ENV_ID))
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    refused = client.get("/usage", headers=_bearer(_env_token(ENV_ID)))
    assert refused.status_code == 403 and refused.json()["type"] == "forbidden"
    assert client.get("/usage", headers=_bearer("no-dot-here")).status_code == 401
    assert client.get("/usage", headers=BOT).status_code == 200
    assert client.get("/usage", headers=MCP).status_code == 200


# --- slice 182b: named client principals (registry, identity, empty-registry deny) -------


def _app_with_whoami(context: Any) -> Any:
    """The real app plus a probe route carrying the production guard dependency, whose handler
    declares the principal accessor exactly as a real handler would. It is how a test reads the
    name the guard resolved without inventing a production route to carry it."""
    app = create_app(context)

    @app.get("/probe/whoami", dependencies=[Depends(make_self_action_guard(context)(None))])
    def whoami(principal: Annotated[Principal, Depends(current_principal)]) -> dict[str, str]:
        assert isinstance(principal, ClientPrincipal)
        return {"name": principal.name}

    return app


def _with_clients(settings: Settings, credentials: dict[str, str]) -> Settings:
    from dataclasses import replace

    from kubecoder_controller.auth import ClientRegistry

    return replace(settings, clients=ClientRegistry(credentials))


def test_client_principal_name_reaches_a_handler(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V05: the guard resolves a bearer to a NAMED principal a handler can read — the identity a
    # later slice keys durable per-client state by. Driven through the real guard on the real app,
    # so this fails if the guard stops publishing the principal.
    from fastapi.testclient import TestClient

    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())
    client = TestClient(_app_with_whoami(context))
    assert client.get("/probe/whoami", headers=BOT).json() == {"name": "bot"}
    assert client.get("/probe/whoami", headers=MCP).json() == {"name": "mcp"}


def test_production_routes_publish_the_resolved_principal(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V05: not just the probe route — the guard as app.py attaches it publishes the principal on
    # every guarded route. A middleware reads request.state after the real handler ran (Starlette
    # backs request.state with the shared scope), so this pins the production wiring, not a
    # test-local route. Both principals appear: the client by name, the env by env-id.
    from fastapi.testclient import TestClient

    from kubecoder_controller.auth import EnvPrincipal

    core = FakeCoreV1()
    context = _self_read_setup(config, settings, metadata_store, core)
    _seed_self_action_secret(core, ENV_ID, _env_token(ENV_ID))
    app = create_app(context)
    seen: list[Any] = []

    @app.middleware("http")
    async def _capture(request: Any, call_next: Any) -> Any:
        response = await call_next(request)
        seen.append(getattr(request.state, "principal", None))
        return response

    client = TestClient(app)
    assert client.get("/environments", headers=MCP).status_code == 200
    own = client.get(f"/environments/{ENV_ID}", headers=_bearer(_env_token(ENV_ID)))
    assert own.status_code == 200
    assert seen == [ClientPrincipal("mcp"), EnvPrincipal(ENV_ID)]


def test_empty_registry_denies_every_client_bearer_and_still_boots(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V08: "no token configured means deny" survives the move to a registry — a controller with no
    # client registered starts and serves, rejects every client bearer with 401, and still resolves
    # the env-scoped principal. That is what keeps a half-landed deploy a 401 window, not a
    # crashloop.
    from fastapi.testclient import TestClient

    core = FakeCoreV1()
    context = _running_env_setup(config, _with_clients(settings, {}), metadata_store, core)
    _seed_self_action_secret(core, ENV_ID, _env_token(ENV_ID))

    client = TestClient(create_app(context))
    assert client.get("/healthz").status_code == 200  # the controller booted
    assert client.get("/environments", headers=BOT).status_code == 401
    assert client.get("/environments", headers=MCP).status_code == 401
    own = client.post(f"/environments/{ENV_ID}/restart", headers=_bearer(_env_token(ENV_ID)))
    assert own.status_code == 202  # the env-scoped principal is untouched by an empty registry


def test_dropping_one_client_leaves_the_other_authorizing(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V01/V11: revocation is dropping that client's declaration and redeploying — the controller
    # then no longer holds the credential (401) while the surviving client authorizes unchanged.
    from fastapi.testclient import TestClient

    context = make_context(
        config,
        _with_clients(settings, {"mcp": "mcp-test-token"}),
        metadata_store,
        core_v1=FakeCoreV1(),
    )
    client = TestClient(create_app(context))
    assert client.get("/environments", headers=BOT).status_code == 401
    assert client.get("/environments", headers=MCP).status_code == 200


def test_rotating_a_credential_keeps_the_client_name(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V06: identity lives in the record, not in the credential. Replacing the `bot` client's
    # credential denies the old value and resolves the new one to the SAME name — so per-client
    # state keyed by that name survives a rotation.
    from fastapi.testclient import TestClient

    rotated = _with_clients(settings, {"bot": "rotated-credential"})
    context = make_context(config, rotated, metadata_store, core_v1=FakeCoreV1())
    client = TestClient(_app_with_whoami(context))
    assert client.get("/probe/whoami", headers=BOT).status_code == 401  # the old value is dead
    rotated_resp = client.get("/probe/whoami", headers=_bearer("rotated-credential"))
    assert rotated_resp.json() == {"name": "bot"}


def test_a_credential_is_never_parsed_and_client_resolution_comes_first(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V07: credentials are opaque — a credential that happens to be shaped like a self-action token
    # is still resolved by lookup, as its own client, and never split into an env-id. Client
    # resolution is tried first, where the shared-token check sat.
    from fastapi.testclient import TestClient

    core = FakeCoreV1()
    shaped = f"{ENV_ID}.looks-like-a-self-action-token"
    context = _running_env_setup(
        config, _with_clients(settings, {"bot": shaped}), metadata_store, core
    )
    _seed_self_action_secret(core, ENV_ID, _env_token(ENV_ID))

    client = TestClient(create_app(context))
    # Unrestricted (a client), not confined to ENV_ID's whitelisted self-actions (an env principal).
    assert client.get("/repos", headers=_bearer(shaped)).status_code == 200


def test_registry_scans_every_record_with_compare_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # V07: the match is decided by secrets.compare_digest over a SCAN of the records — not by a
    # mapping keyed by the digest, whose __eq__ would be the plain `==` the constant-time property
    # forbids. Every record is compared on a hit too, so the time taken never narrows down which
    # client matched.
    from kubecoder_controller import auth
    from kubecoder_controller.auth import ClientRegistry

    registry = ClientRegistry({"bot": "bot-credential", "mcp": "mcp-credential"})
    calls: list[tuple[bytes, bytes]] = []
    real = auth.secrets.compare_digest

    def _spy(a: bytes, b: bytes) -> bool:
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(auth.secrets, "compare_digest", _spy)
    assert registry.resolve("bot-credential") == ClientPrincipal("bot")
    assert len(calls) == 2  # both records compared, no early break
    calls.clear()
    assert registry.resolve("nothing") is None
    assert len(calls) == 2


def test_registry_holds_digests_and_names_never_a_readable_credential() -> None:
    # V07 (ruling — hashed, not encrypted): a registered credential is not recoverable from the
    # registry; only the client's name is. `names` is the loggable half.
    from kubecoder_controller.auth import ClientRegistry

    registry = ClientRegistry({"bot": "bot-credential", "mcp": "mcp-credential"})
    assert registry.names == ("bot", "mcp")
    held = repr(registry) + repr(vars(registry))
    assert "bot-credential" not in held
    assert "mcp-credential" not in held


def test_registry_skips_a_client_whose_credential_is_empty() -> None:
    # An ESO key that materialised empty must not register a client whose credential is the empty
    # string — that would admit an empty bearer as a named principal.
    from kubecoder_controller.auth import ClientRegistry

    registry = ClientRegistry({"bot": "", "mcp": "mcp-credential"})
    assert registry.names == ("mcp",)
    assert registry.resolve("") is None


# --- slice 187: the minted half of the named-client set, live and revocable ---------------


def test_a_minted_credential_is_unrestricted_and_resolves_to_its_own_name(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V04: authorization is flat, and it is flat across BOTH halves — a credential the controller
    # minted for a laptop authorizes every operator-guarded route exactly as a chart-provisioned
    # client's does, and reaches a handler under its own stable name.
    from fastapi.testclient import TestClient

    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())
    issued = context.client_credentials.issue("laptop")
    client = TestClient(_app_with_whoami(context))
    assert client.get("/probe/whoami", headers=_bearer(issued.credential)).json() == {
        "name": "laptop"
    }
    assert client.get("/environments", headers=_bearer(issued.credential)).status_code == 200


def test_minting_and_revoking_take_effect_on_the_next_request_with_no_restart(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V05: the registry was a build-once-at-startup snapshot; the minted half is not. One app, one
    # process — a record added resolves on the next request and a record removed stops resolving,
    # with no controller restart and no rebuilt app.
    from fastapi.testclient import TestClient

    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())
    client = TestClient(create_app(context))
    issued = context.client_credentials.issue("laptop")
    assert client.get("/environments", headers=_bearer(issued.credential)).status_code == 200
    assert context.client_credentials.revoke("laptop") is True
    assert client.get("/environments", headers=_bearer(issued.credential)).status_code == 401
    # The static clients are untouched by a revocation in the other half.
    assert client.get("/environments", headers=BOT).status_code == 200


def test_both_halves_resolve_and_neither_depends_on_the_other(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V01: the store layers over the env-var seeding rather than subsuming it. A controller with no
    # static client registered still resolves a minted credential, and a controller with an empty
    # store still resolves its static ones (the 182b tests above).
    from fastapi.testclient import TestClient

    context = make_context(
        config, _with_clients(settings, {}), metadata_store, core_v1=FakeCoreV1()
    )
    issued = context.client_credentials.issue("laptop")
    client = TestClient(create_app(context))
    assert client.get("/environments", headers=BOT).status_code == 401
    assert client.get("/environments", headers=_bearer(issued.credential)).status_code == 200


def test_the_guard_scans_both_halves_even_when_the_static_one_matched(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V06: the no-early-break property holds BETWEEN the halves too — returning as soon as the
    # static registry matched would let the time taken narrow a bearer down to a chart-provisioned
    # client. Both halves are consulted on every resolve.
    from fastapi.testclient import TestClient

    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())
    store = context.client_credentials
    scanned: list[str] = []
    real = store.resolve

    def _spy(credential: str) -> Any:
        scanned.append(credential)
        return real(credential)

    store.resolve = _spy  # type: ignore[method-assign]
    client = TestClient(create_app(context))
    assert client.get("/environments", headers=BOT).status_code == 200
    assert scanned == ["test-token"]


# --- slice 227: `timers` joins the whitelist (the env's own project's timers) ------------

TIMER_BODY = {"title": "Nightly triage", "prompt": "Triage.", "cron": "0 3 * * *"}


def _timers_setup(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    core: FakeCoreV1,
) -> Any:
    """ENV_ID and OTHER_ENV_ID recorded, each its own project, with ENV_ID's token seeded."""
    write_env(metadata_store, ENV_ID, "pvginkel/DesignAssistant")
    write_env(metadata_store, OTHER_ENV_ID, "netide/Thing")
    _seed_self_action_secret(core, ENV_ID, _env_token(ENV_ID))
    return make_context(config, settings, metadata_store, core_v1=core)


def test_env_token_manages_its_own_projects_timers(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V01: the env's own token creates, lists and deletes timers of its own project, which the
    # route resolves from the env's record — the body names no repo.
    from fastapi.testclient import TestClient

    context = _timers_setup(config, settings, metadata_store, FakeCoreV1())
    client = TestClient(create_app(context))
    own = _bearer(_env_token(ENV_ID))

    created = client.post(f"/environments/{ENV_ID}/timers", headers=own, json=TIMER_BODY)
    assert created.status_code == 200, created.text
    assert created.json()["repo"] == "pvginkel/DesignAssistant"
    listed = client.get(f"/environments/{ENV_ID}/timers", headers=own)
    assert listed.status_code == 200
    assert listed.json()["items"] == [created.json()]
    timer_id = created.json()["timerId"]
    assert client.delete(f"/environments/{ENV_ID}/timers/{timer_id}", headers=own).status_code == (
        204
    )
    assert context.timers.list() == []


def test_env_token_is_refused_on_another_envs_timers_and_on_the_fleet_family(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V01: `timers` is an own-env self-action like the rest — another env's timer routes are a 403
    # before anything runs, and the fleet family, which names any project, is operator-only.
    from fastapi.testclient import TestClient

    context = _timers_setup(config, settings, metadata_store, FakeCoreV1())
    client = TestClient(create_app(context))
    theirs = context.timers.create("netide/Thing", _timer_request())
    own = _bearer(_env_token(ENV_ID))

    for response in (
        client.get(f"/environments/{OTHER_ENV_ID}/timers", headers=own),
        client.post(f"/environments/{OTHER_ENV_ID}/timers", headers=own, json=TIMER_BODY),
        client.delete(f"/environments/{OTHER_ENV_ID}/timers/{theirs.timer_id}", headers=own),
        client.get("/timers", headers=own),
        client.post("/timers", headers=own, json={**TIMER_BODY, "repo": "netide/Thing"}),
        client.get(f"/timers/{theirs.timer_id}", headers=own),
        client.get(f"/timers/{theirs.timer_id}/log", headers=own),
        client.delete(f"/timers/{theirs.timer_id}", headers=own),
        client.post(f"/timers/{theirs.timer_id}/run", headers=own),
        client.post("/prompt-runs", headers=own, json={"repo": "netide/Thing", "prompt": "Go."}),
    ):
        assert response.status_code == 403, response.request.url
        assert response.json()["type"] == "forbidden"
    assert context.timers.list() == [theirs]  # the refused run set no `running`


def _timer_request() -> Any:
    from kubecoder_contracts import CreateEnvironmentTimerRequest

    return CreateEnvironmentTimerRequest.model_validate(TIMER_BODY)


# --- slice 245: the env file routes are operator-only ------------------------------------------

_FILE_ROUTES = (
    "/file?path=/work/DesignAssistant/.kubecoder/config.yaml",
    "/files?path=/work",
    "/files/find?pattern=/work/**",
)


@pytest.mark.parametrize("route", _FILE_ROUTES)
def test_file_routes_admit_every_named_client(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, route: str
) -> None:
    # The bot and the MCP adapter's own `mcp` client alike: the fleet MCP file tools need no
    # credential of their own.
    from fastapi.testclient import TestClient

    client = TestClient(
        create_app(_self_read_setup(config, settings, metadata_store, FakeCoreV1()))
    )
    for named in (BOT, MCP):
        assert client.get(f"/environments/{ENV_ID}{route}", headers=named).status_code == 200


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
def test_file_writes_and_deletes_admit_every_named_client_and_refuse_the_self_action_token(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: None)  # the home uid needs root
    core = FakeCoreV1()
    context = _self_read_setup(config, settings, metadata_store, core)
    _seed_self_action_secret(core, ENV_ID, _env_token(ENV_ID))
    client = TestClient(create_app(context))
    url = f"/environments/{ENV_ID}/file?path=/work/DesignAssistant/notes.md"
    for principal, status in ((_bearer(_env_token(ENV_ID)), 403), ({}, 401)):
        if method == "DELETE":
            client.put(url, content=b"x", headers=BOT)
        resp = client.request(method, url, content=b"x", headers=principal)
        assert resp.status_code == status
    for named in (BOT, MCP):
        if method == "DELETE":
            client.put(url, content=b"x", headers=BOT)
        assert client.request(method, url, content=b"x", headers=named).status_code == 204


@pytest.mark.parametrize("route", _FILE_ROUTES)
def test_file_routes_refuse_the_envs_own_self_action_token(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, route: str
) -> None:
    # No self-action covers them: an env principal is refused on its OWN env, not only another's.
    core = FakeCoreV1()
    context = _self_read_setup(config, settings, metadata_store, core)
    _seed_self_action_secret(core, ENV_ID, _env_token(ENV_ID))
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    resp = client.get(f"/environments/{ENV_ID}{route}", headers=_bearer(_env_token(ENV_ID)))
    assert resp.status_code == 403
    assert resp.json()["type"] == "forbidden"
    assert client.get(f"/environments/{ENV_ID}{route}").status_code == 401
