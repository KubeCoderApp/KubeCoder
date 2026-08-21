"""Adversarial guard suite for surface ①'s principal model + self-action guard (slice 039, D102).

Drives the guard through the real FastAPI app (``TestClient`` + ``FakeCoreV1``) — no cluster, no
network. The operator path must stay byte-for-byte unchanged (CT-04); an env-scoped principal is
authorized ONLY on its own env's whitelisted self-actions — ``restart``, ``stop``, ``rename`` and
``read``, the in-pod verb set ruled once in slice 152 (CT-05). Every other outcome is a 403
(recognized env principal, non-whitelisted/cross-env — CT-06/CT-07) or a 401 (absent / garbage /
charset-invalid / unknown-env / wrong-body — CT-08).
"""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

import pytest

from kubecoder_controller.app import create_app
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
OPERATOR = {"Authorization": "Bearer test-token"}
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
    composer = PodComposer(
        config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID
    )
    composed = composer.compose(
        ENV_ID,
        "pvginkel/DesignAssistant",
        _manifest(on_disk),
        "tok",
        _env_token(ENV_ID),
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


# --- CT-04: the operator token is unrestricted (no regression to the bot path) ----------


def test_operator_token_unrestricted_on_env_and_non_env_routes(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-01 (CT-04): the operator token authorizes a non-env route (GET /environments) AND an
    # own-env lifecycle route (POST .../stop) exactly as today — unrestricted principal.
    write_env(metadata_store, ENV_ID, "pvginkel/DesignAssistant", manifest=SAMPLE_MANIFEST)
    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())
    context.cache.set_pod(ENV_ID, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    assert client.get("/environments", headers=OPERATOR).status_code == 200
    # stop is a self-action now; the operator token still drives it unchanged (2xx).
    assert client.post(f"/environments/{ENV_ID}/stop", headers=OPERATOR).status_code in (200, 202)


def test_missing_and_bad_operator_bearer_401(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-02 (CT-08): no Authorization header and a wrong bearer both → 401 (operator-path
    # failure semantics preserved).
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
    resp = client.post(
        f"/environments/{ENV_ID}/restart", headers=_bearer(_env_token(OTHER_ENV_ID))
    )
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
    # TS-01-07 (CT-08): a bearer with no '.' (garbage, or a control-token-shaped value) never parses
    # to an env principal → 401 (a control token can never authorize surface ①).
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
    # Absence is a legible answer (a 404) and stays a None on the raising entry points too — it is
    # what tells the mint gate this is a first create.
    from types import SimpleNamespace

    from kubecoder_controller.auth import (
        read_control_token_or_raise,
        read_self_action_token_or_raise,
    )

    core = FakeCoreV1()
    assert read_control_token_or_raise(_k8s(core), ENV_ID) is None  # no Secret at all
    core.secrets[f"{ENV_ID}-control"] = SimpleNamespace(data={"other": "x"})
    assert read_control_token_or_raise(_k8s(core), ENV_ID) is None  # Secret without the key
    assert read_self_action_token_or_raise(_k8s(core), ENV_ID) is None
    _seed_control_secret(core, ENV_ID, "the-control-token")
    assert read_control_token_or_raise(_k8s(core), ENV_ID) == "the-control-token"


def test_read_or_raise_propagates_a_failed_read() -> None:
    # R1: a NON-404 is a FAILED read, not an absence, and the mint gate must see the difference —
    # it mints on absence, and minting over a Secret it could not read desyncs the kept pod (R-002).
    from kubecoder_controller.auth import (
        ControlSecretUnreadable,
        read_control_token_or_raise,
        read_self_action_token_or_raise,
    )

    core = _RaisingSecretCoreV1()
    with pytest.raises(ControlSecretUnreadable):
        read_control_token_or_raise(_k8s(core), ENV_ID)
    with pytest.raises(ControlSecretUnreadable):
        read_self_action_token_or_raise(_k8s(core), ENV_ID)
    assert core.secret_reads == [f"{ENV_ID}-control"] * 2  # both reads were attempted


def test_read_or_raise_treats_an_undecodable_stored_value_as_a_failed_read() -> None:
    # A value that is PRESENT but will not decode is on the failure side of the line: minting over
    # it overwrites a token the controller could not read, which is the defect R1 closes.
    from types import SimpleNamespace

    from kubecoder_controller.auth import (
        ControlSecretUnreadable,
        read_control_token,
        read_control_token_or_raise,
    )

    core = FakeCoreV1()
    core.secrets[f"{ENV_ID}-control"] = SimpleNamespace(
        data={"controlToken": base64.b64encode(b"\xff\xfe").decode()}  # not UTF-8
    )
    with pytest.raises(ControlSecretUnreadable):
        read_control_token_or_raise(_k8s(core), ENV_ID)
    assert read_control_token(_k8s(core), ENV_ID) is None  # the six consumers still fail closed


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


def test_operator_token_rename_unrestricted(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-08-03 (CT-10): the operator (global-token) principal is unrestricted on the rename route.
    core = FakeCoreV1()
    context = _rename_setup(config, settings, metadata_store, core)
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    resp = client.post(
        f"/environments/{ENV_ID}/rename", headers=OPERATOR, json={"name": "by-operator"}
    )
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


def test_operator_self_read_unrestricted_and_unknown_env_404(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The operator token stays unrestricted on the self-read (200 for a real env); an unknown env
    # under the operator token still 404s — the response shape/behaviour is otherwise unchanged.
    core = FakeCoreV1()
    context = _self_read_setup(config, settings, metadata_store, core)
    from fastapi.testclient import TestClient

    client = TestClient(create_app(context))
    assert client.get(f"/environments/{ENV_ID}", headers=OPERATOR).status_code == 200
    assert client.get("/environments/ghost-000000", headers=OPERATOR).status_code == 404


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
    resp = client.get(
        f"/environments/{ENV_ID}/state", headers=_bearer(_env_token(OTHER_ENV_ID))
    )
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
