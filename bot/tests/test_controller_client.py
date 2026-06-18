from __future__ import annotations

import asyncio

import httpx

from kubecoder_bot.controller_client import ControllerClient, ControllerError
from kubecoder_contracts import EnvStatus


def _client(handler) -> ControllerClient:
    transport = httpx.MockTransport(handler)
    return ControllerClient(
        httpx.AsyncClient(transport=transport), "http://controller:8080", "api-token"
    )


def _env_json(env_id: str = "e-1", status: str = "provisioning") -> dict:
    return {
        "envId": env_id,
        "repo": "pvginkel/DesignAssistant",
        "profile": "claude-dev",
        "status": status,
        "capabilities": {
            "claudeCode": {"enabled": True},
            "codeTunnel": {"enabled": True, "state": "inactive"},
            "github": {"level": "rw"},
        },
        "endpoints": {"dnsName": f"{env_id}.home"},
        "memoryLimit": "8Gi",
        "storage": {"envFolder": f"/zfs/{env_id}"},
        "createdAt": "2026-06-16T18:24:55Z",
        "updatedAt": "2026-06-16T18:25:40Z",
    }


def test_create_sends_bearer_and_repo_returns_environment() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = request.content
        return httpx.Response(202, json=_env_json())

    env = asyncio.run(_client(handler).create_environment("pvginkel/DesignAssistant"))

    assert seen["method"] == "POST"
    assert seen["url"] == "http://controller:8080/environments"
    assert seen["auth"] == "Bearer api-token"
    assert b'"repo":"pvginkel/DesignAssistant"' in seen["body"]
    assert env.env_id == "e-1"
    assert env.status == EnvStatus.provisioning


def test_problem_json_maps_to_controller_error() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={
                "type": "admission-blocked",
                "title": "Node at capacity",
                "status": 409,
                "node": "srvk8s4",
                "runningEnvironments": 5,
                "maxEnvironments": 5,
            },
            headers={"content-type": "application/problem+json"},
        )

    try:
        asyncio.run(_client(handler).create_environment("pvginkel/x"))
        raise AssertionError("expected ControllerError")
    except ControllerError as exc:
        assert exc.status == 409
        assert exc.problem.type == "admission-blocked"
        assert (exc.problem.model_extra or {})["maxEnvironments"] == 5


def test_non_problem_error_body_synthesises_problem() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    try:
        asyncio.run(_client(handler).capacity())
        raise AssertionError("expected ControllerError")
    except ControllerError as exc:
        assert exc.status == 502
        assert exc.problem.type == "internal"


def test_delete_404_is_success_returns_none() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"type": "not-found", "title": "gone", "status": 404})

    assert asyncio.run(_client(handler).delete_environment("e-1")) is None


def test_delete_other_error_raises() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"type": "conflict", "title": "busy", "status": 409})

    try:
        asyncio.run(_client(handler).delete_environment("e-1"))
        raise AssertionError("expected ControllerError")
    except ControllerError as exc:
        assert exc.status == 409


def test_list_environments_passes_filters_and_parses_items() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"items": [_env_json("e-1", "running")]})

    envs = asyncio.run(_client(handler).list_environments(status=EnvStatus.running))
    assert seen["url"].endswith("/environments?status=running")
    assert envs[0].status == EnvStatus.running


def test_search_repos_query_and_scored_items() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "repo": "pvginkel/DesignAssistant",
                        "namespace": "pvginkel",
                        "name": "DesignAssistant",
                        "distance": 2,
                    }
                ]
            },
        )

    items = asyncio.run(_client(handler).search_repos("desinassist"))
    assert "q=desinassist" in seen["url"]
    assert items[0].distance == 2


def test_stop_tunnel_issues_delete() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        return httpx.Response(204)

    asyncio.run(_client(handler).stop_tunnel("e-1"))
    assert seen["method"] == "DELETE"
    assert seen["url"].endswith("/environments/e-1/tunnel")
