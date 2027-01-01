"""Timers on surface ① (slice 227): the fleet family ``/timers`` and the env family
``/environments/{envId}/timers``, driven through the real app.

What the share holds is ``test_timer_store.py``; which principal reaches the env family is
``test_auth.py``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from kubecoder_contracts import (
    Timer,
    TimerFailure,
    TimerFailureOutcome,
    TimerFailureReason,
    TimerLogRecord,
    TimerRunning,
    TimerSuccess,
)
from kubecoder_controller.app import create_app
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.context import ControllerContext
from kubecoder_controller.metadata import MetadataStore
from kubecoder_controller.timer_store import StoredTimer, TimerStore
from kubecoder_controller.timers import (
    MAX_PROMPT_LENGTH,
    ONE_OFF_RETENTION,
    RETRY_DELAY,
    due_occurrence,
    next_occurrence,
)

from .conftest import make_context, parked_watch, write_env

BOT = {"Authorization": "Bearer test-token"}  # sample_settings' `bot` client

# 10:00 in Amsterdam (CEST, +02:00), the sample deployment's zone.
NOW = datetime(2026, 9, 18, 8, 0, tzinfo=UTC)

ENV_ID = "kubecoderapp-kubecoder-a3efb1"
ENV_REPO = "KubeCoderApp/KubeCoder"
OTHER_ENV_ID = "netide-thing-def"
OTHER_REPO = "netide/Thing"

CRON_BODY = {"repo": ENV_REPO, "title": "Nightly triage", "prompt": "Triage.", "cron": "0 3 * * *"}


def _context(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> ControllerContext:
    return make_context(config, settings, metadata_store, timer_clock=lambda: NOW)


def _client(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> TestClient:
    return TestClient(create_app(_context(config, settings, metadata_store)))


def _create(client: TestClient, **fields: Any) -> dict[str, Any]:
    response = client.post("/timers", headers=BOT, json={**CRON_BODY, **fields})
    assert response.status_code == 200, response.text
    return response.json()


def _seed(metadata_store: MetadataStore, **fields: Any) -> StoredTimer:
    values: dict[str, Any] = {
        "timer_id": "0a1b2c3d",
        "repo": ENV_REPO,
        "title": "Seeded",
        "prompt": "Go.",
        "cron": "0 3 * * *",
        "created_at": NOW,
    }
    values.update(fields)
    timer = StoredTimer.model_validate(values)
    TimerStore(metadata_store.root).add(timer)
    return timer


# --- the resource ----------------------------------------------------------------------


def test_a_cron_timer_reads_its_next_run_in_the_deployment_zone(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V02 / V10: the whole resource on create, `nextRunAt` computed, the zone echoed. 03:00 in
    # Amsterdam the next morning is 01:00 UTC.
    timer = _create(_client(config, settings, metadata_store), title="  Nightly triage ")
    assert len(timer.pop("timerId")) == 8
    assert timer == {
        "repo": ENV_REPO,
        "title": "Nightly triage",
        "prompt": "Triage.",
        "at": None,
        "cron": "0 3 * * *",
        "timezone": "Europe/Amsterdam",
        "model": None,
        "reasoningEffort": None,
        "createdAt": "2026-09-18T08:00:00Z",
        "nextRunAt": "2026-09-19T01:00:00Z",
        "lastScheduledFor": None,
        "running": None,
        "lastSuccess": None,
        "lastFailure": None,
        "lastForcedStop": None,
        "failedRuns": None,
        "retryAt": None,
        "inError": False,
    }


def test_a_one_off_reads_its_at_in_utc_as_its_next_run(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    timer = _create(
        _client(config, settings, metadata_store), cron=None, at="2026-09-20T09:00:00+02:00"
    )
    assert timer["at"] == "2026-09-20T07:00:00Z"
    assert timer["nextRunAt"] == "2026-09-20T07:00:00Z"
    assert timer["cron"] is None


def test_the_cron_is_stored_normalised_and_empty_engine_parameters_are_the_defaults(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client = _client(config, settings, metadata_store)
    defaults = _create(client, cron="  */15   9-17 * *  1-5 ", model="", reasoningEffort="  ")
    assert defaults["cron"] == "*/15 9-17 * * 1-5"
    assert (defaults["model"], defaults["reasoningEffort"]) == (None, None)
    chosen = _create(client, model=" opus ", reasoningEffort="high")
    assert (chosen["model"], chosen["reasoningEffort"]) == ("opus", "high")


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"at": "2026-09-20T09:00:00Z"}, id="at-and-cron"),
        pytest.param({"cron": None}, id="neither"),
        pytest.param({"cron": "0 0 3 * * *"}, id="seconds-field"),
        pytest.param({"cron": "@daily"}, id="alias"),
        pytest.param({"cron": "61 * * * *"}, id="out-of-range"),
        pytest.param({"cron": "0 0 31 2 *"}, id="never-fires"),
        pytest.param({"cron": "R 3 * * *"}, id="random-field"),
        pytest.param({"cron": "0 r(1-5) * * *"}, id="random-range-field"),
        pytest.param({"cron": "R/15 * * * *"}, id="random-step-field"),
        pytest.param({"cron": "H 3 * * *"}, id="hashed-field"),
        pytest.param({"cron": None, "at": "2026-09-20T09:00:00"}, id="at-without-offset"),
        pytest.param({"cron": None, "at": 1789894800}, id="at-as-unix-number"),
        pytest.param({"cron": None, "at": "1789894800"}, id="at-as-unix-string"),
        pytest.param({"title": ""}, id="title-empty"),
        pytest.param({"title": "   "}, id="title-blank"),
        pytest.param({"title": "x" * 65}, id="title-too-long"),
        pytest.param({"title": "two\nlines"}, id="title-control-char"),
        pytest.param({"prompt": ""}, id="prompt-empty"),
        pytest.param({"prompt": " \n "}, id="prompt-blank"),
        pytest.param({"prompt": "x" * (MAX_PROMPT_LENGTH + 1)}, id="prompt-too-long"),
        pytest.param({"repo": "KubeCoder"}, id="repo-no-owner"),
        pytest.param({"repo": "KubeCoderApp/Kube/Coder"}, id="repo-two-slashes"),
        pytest.param({"enabled": True}, id="unknown-field"),
    ],
)
def test_a_create_that_breaks_a_rule_is_refused_and_stores_nothing(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    fields: dict[str, Any],
) -> None:
    # V02: every refusal is `422 validation-error`, whether the request model or the timer rules
    # refuse it.
    client = _client(config, settings, metadata_store)
    response = client.post("/timers", headers=BOT, json={**CRON_BODY, **fields})
    assert response.status_code == 422, response.text
    assert response.json()["type"] == "validation-error"
    assert client.get("/timers", headers=BOT).json() == {"items": []}


def test_a_title_at_the_display_name_cap_is_taken(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    timer = _create(_client(config, settings, metadata_store), title="x" * 64)
    assert timer["title"] == "x" * 64


def test_no_environment_of_the_project_needs_to_exist(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Design § 2: runs of such a timer are skipped, the timer itself is not refused.
    assert metadata_store.list_env_ids() == []
    assert _create(_client(config, settings, metadata_store), repo="someone/Else")["repo"] == (
        "someone/Else"
    )


# --- nextRunAt -------------------------------------------------------------------------


def test_next_run_follows_the_last_consumed_occurrence_across_a_dst_change(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # 03:00 CEST on 24 October is 01:00 UTC; the clocks go back that night, so the next 03:00 is
    # CET, 02:00 UTC — the zone is read, not a fixed offset.
    _seed(metadata_store, last_scheduled_for=datetime(2026, 10, 24, 1, 0, tzinfo=UTC))
    timer = _client(config, settings, metadata_store).get("/timers/0a1b2c3d", headers=BOT).json()
    assert timer["lastScheduledFor"] == "2026-10-24T01:00:00Z"
    assert timer["nextRunAt"] == "2026-10-25T02:00:00Z"


def test_next_run_skips_the_repeated_pass_of_a_fixed_time_timer(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V01: 02:30 CEST on 25 October is consumed; the clocks go back at 03:00 CEST, and the 02:30
    # CET that follows is suppressed, so the next run is 26 October's.
    _seed(
        metadata_store,
        cron="30 2 * * *",
        last_scheduled_for=datetime(2026, 10, 25, 0, 30, tzinfo=UTC),
    )
    timer = _client(config, settings, metadata_store).get("/timers/0a1b2c3d", headers=BOT).json()
    assert timer["nextRunAt"] == "2026-10-26T01:30:00Z"


def test_a_consumed_one_off_has_no_next_run(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    at = datetime(2026, 9, 18, 7, 0, tzinfo=UTC)
    _seed(metadata_store, cron=None, at=at, last_scheduled_for=at)
    timer = _client(config, settings, metadata_store).get("/timers/0a1b2c3d", headers=BOT).json()
    assert (timer["at"], timer["nextRunAt"]) == ("2026-09-18T07:00:00Z", None)


def test_an_unresolvable_timezone_reads_cron_in_utc_and_says_so(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The key is an unvalidated pass-through: an error log, never a startup refusal.
    bogus = config.model_copy(update={"timezone": "Not/AZone"})
    with caplog.at_level(logging.ERROR, logger="kubecoder_controller.timers"):
        client = _client(bogus, settings, metadata_store)
    assert any("Not/AZone" in r.getMessage() for r in caplog.records)
    timer = _create(client)
    assert (timer["timezone"], timer["nextRunAt"]) == ("UTC", "2026-09-19T03:00:00Z")


# --- the fleet family ------------------------------------------------------------------


def test_the_fleet_list_holds_every_project_and_filters_by_the_project_slug(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V08: one list across all projects, in creation order. The filter matches the project, so a
    # case-different reference to the same repository finds its timers.
    client = _client(config, settings, metadata_store)
    first = _create(client, title="first")
    other = _create(client, repo=OTHER_REPO, title="other")
    cased = _create(client, repo="KUBECODERAPP/kubecoder", title="cased")

    listed = client.get("/timers", headers=BOT).json()["items"]
    assert [t["timerId"] for t in listed] == [first["timerId"], other["timerId"], cased["timerId"]]
    filtered = client.get("/timers", headers=BOT, params={"repo": "KubeCoderApp/KUBECODER"}).json()
    assert [t["timerId"] for t in filtered["items"]] == [first["timerId"], cased["timerId"]]


def test_get_and_delete_one_timer(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client = _client(config, settings, metadata_store)
    kept = _create(client, title="kept")
    gone = _create(client, title="gone")

    assert client.get(f"/timers/{gone['timerId']}", headers=BOT).json() == gone
    response = client.delete(f"/timers/{gone['timerId']}", headers=BOT)
    assert (response.status_code, response.content) == (204, b"")

    missing = client.get(f"/timers/{gone['timerId']}", headers=BOT)
    assert (missing.status_code, missing.json()["type"]) == (404, "not-found")
    again = client.delete(f"/timers/{gone['timerId']}", headers=BOT)
    assert (again.status_code, again.json()["type"]) == (404, "not-found")
    assert client.get("/timers", headers=BOT).json()["items"] == [kept]


def test_timers_survive_a_controller_restart(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V19: a new controller process over the same share reads the same timers back.
    created = _create(_client(config, settings, metadata_store))
    restarted = _client(config, settings, metadata_store)
    assert restarted.get("/timers", headers=BOT).json()["items"] == [created]


def test_a_stored_cron_that_does_not_evaluate_costs_that_timer_not_the_controller(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V19: the store's degrade rules hold through the composition, where the stream is seeded
    # with every timer projected.
    good = _seed(metadata_store)
    path = Path(metadata_store.root) / "system" / "timers.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["timers"].append({**data["timers"][0], "timerId": "1f2e3d4c", "cron": "0 0 31 2 *"})
    path.write_text(json.dumps(data), encoding="utf-8")

    client = _client(config, settings, metadata_store)
    assert [t["timerId"] for t in client.get("/timers", headers=BOT).json()["items"]] == [
        good.timer_id
    ]


def test_an_unreadable_store_refuses_writes_ahead_of_not_found(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    write_env(metadata_store, ENV_ID, ENV_REPO)
    path = Path(metadata_store.root) / "system" / "timers.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    client = _client(config, settings, metadata_store)

    assert client.get("/timers", headers=BOT).json() == {"items": []}
    for response in (
        client.post("/timers", headers=BOT, json=CRON_BODY),
        client.delete("/timers/0a1b2c3d", headers=BOT),
        client.post(f"/environments/{ENV_ID}/timers", headers=BOT, json=_env_body()),
        client.delete(f"/environments/{ENV_ID}/timers/0a1b2c3d", headers=BOT),
        client.post("/timers/0a1b2c3d/run", headers=BOT),
    ):
        assert response.status_code == 409, response.text
        assert response.json()["type"] == "conflict"
        assert response.json()["title"] == "the timer store is unreadable"
    assert path.read_text(encoding="utf-8") == "{not json"


# --- run now ---------------------------------------------------------------------------


def test_run_now_answers_202_with_the_run_set_and_409_while_it_is_in_flight(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V17: the run is scheduled for the moment it was asked for, and the schedule does not move.
    # Without the lifespan no boot pass runs, so the run stays in flight.
    client = _client(config, settings, metadata_store)
    created = _create(client)

    response = client.post(f"/timers/{created['timerId']}/run", headers=BOT)

    assert response.status_code == 202, response.text
    running = TimerRunning(scheduled_for=NOW, started_at=NOW, started_environment=False)
    assert response.json() == {**created, "running": running.model_dump(mode="json", by_alias=True)}
    again = client.post(f"/timers/{created['timerId']}/run", headers=BOT)
    assert (again.status_code, again.json()["type"]) == (409, "conflict")
    assert client.get(f"/timers/{created['timerId']}", headers=BOT).json() == response.json()

    missing = client.post("/timers/ffffffff/run", headers=BOT)
    assert (missing.status_code, missing.json()["type"]) == (404, "not-found")


def _until_run_ends(client: TestClient, timer_id: str) -> dict[str, Any]:
    deadline = time.monotonic() + 5
    while True:
        read = client.get(f"/timers/{timer_id}", headers=BOT).json()
        if read["running"] is None:
            return read
        assert time.monotonic() < deadline, read
        time.sleep(0.01)


def test_run_now_runs_through_the_scheduler_and_records_its_outcome(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V17: under the lifespan the run goes through the scheduler's pick — here a project with no
    # environment — and its outcome lands in `lastFailure` like any run's.
    context = _context(config, settings, metadata_store)
    with parked_watch(context.watch), TestClient(create_app(context)) as client:
        created = _create(client)
        assert client.post(f"/timers/{created['timerId']}/run", headers=BOT).status_code == 202
        read = _until_run_ends(client, created["timerId"])

    failure = read["lastFailure"]
    assert (failure["outcome"], failure["reason"]) == ("skipped", "no-environment")
    assert failure["scheduledFor"] == "2026-09-18T08:00:00Z"
    assert read == {**created, "lastFailure": failure}


# --- a run's log ------------------------------------------------------------------------


def test_the_log_route_reads_the_latest_run_or_the_record_named(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V06 / V08: without an argument the later record's run; `record` names either. A record whose
    # run left no log reads `lines: null`, never the previous run's.
    _seed(metadata_store)
    context = _context(config, settings, metadata_store)
    client = TestClient(create_app(context))
    later = NOW + timedelta(hours=1)
    context.timers.finish("0a1b2c3d", _success(NOW), ["line one", "line two"])
    context.timers.finish("0a1b2c3d", _failure(later), None)

    latest = client.get("/timers/0a1b2c3d/log", headers=BOT)
    assert latest.status_code == 200, latest.text
    assert latest.json() == {
        "record": "failure",
        "startedAt": "2026-09-18T09:00:00Z",
        "endedAt": "2026-09-18T09:00:00Z",
        "lines": None,
    }
    success = client.get("/timers/0a1b2c3d/log", headers=BOT, params={"record": "success"})
    assert success.json() == {
        "record": "success",
        "startedAt": "2026-09-18T08:00:00Z",
        "endedAt": "2026-09-18T08:00:00Z",
        "lines": ["line one", "line two"],
    }
    failure = client.get("/timers/0a1b2c3d/log", headers=BOT, params={"record": "failure"})
    assert failure.json() == latest.json()


def test_the_log_route_answers_not_found_for_no_timer_or_no_such_run(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    _seed(metadata_store)
    context = _context(config, settings, metadata_store)
    client = TestClient(create_app(context))

    for params, title in (
        ({}, "timer '0a1b2c3d' has never run"),
        ({"record": "failure"}, "timer '0a1b2c3d' has no last failure"),
    ):
        response = client.get("/timers/0a1b2c3d/log", headers=BOT, params=params)
        assert (response.status_code, response.json()["type"]) == (404, "not-found")
        assert response.json()["title"] == title
    context.timers.finish("0a1b2c3d", _failure(NOW), ["failed"])
    response = client.get("/timers/0a1b2c3d/log", headers=BOT, params={"record": "success"})
    assert response.json()["title"] == "timer '0a1b2c3d' has no last success"

    missing = client.get("/timers/ffffffff/log", headers=BOT)
    assert (missing.status_code, missing.json()["title"]) == (404, "timer 'ffffffff' not found")
    refused = client.get("/timers/0a1b2c3d/log", headers=BOT, params={"record": "latest"})
    assert (refused.status_code, refused.json()["type"]) == (422, "validation-error")


@pytest.mark.parametrize("family", ["fleet", "env"])
def test_deleting_a_timer_through_either_family_deletes_its_logs(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, family: str
) -> None:
    # V09.
    write_env(metadata_store, ENV_ID, ENV_REPO)
    _seed(metadata_store)
    _seed(metadata_store, timer_id="1f2e3d4c")
    context = _context(config, settings, metadata_store)
    client = TestClient(create_app(context))
    for timer_id in ("0a1b2c3d", "1f2e3d4c"):
        context.timers.finish(timer_id, _success(NOW), ["ok"])
        context.timers.finish(timer_id, _failure(NOW), ["failed"])

    path = "/timers/0a1b2c3d" if family == "fleet" else f"/environments/{ENV_ID}/timers/0a1b2c3d"
    assert client.delete(path, headers=BOT).status_code == 204

    assert sorted(p.name for p in _logs_dir(metadata_store).iterdir()) == [
        "1f2e3d4c-failure.json",
        "1f2e3d4c-success.json",
    ]
    assert client.get("/timers/0a1b2c3d/log", headers=BOT).status_code == 404


# --- the env family --------------------------------------------------------------------


def _env_body(**fields: Any) -> dict[str, Any]:
    body = {k: v for k, v in CRON_BODY.items() if k != "repo"}
    return {**body, **fields}


def _two_projects(metadata_store: MetadataStore) -> None:
    write_env(metadata_store, ENV_ID, ENV_REPO)
    write_env(metadata_store, OTHER_ENV_ID, OTHER_REPO)


def test_the_env_family_lists_only_the_envs_project(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V01: the project comes from the env's record and matches by slug.
    _two_projects(metadata_store)
    client = _client(config, settings, metadata_store)
    own = _create(client, title="own")
    _create(client, repo=OTHER_REPO, title="other")
    cased = _create(client, repo="KUBECODERAPP/kubecoder", title="cased")

    listed = client.get(f"/environments/{ENV_ID}/timers", headers=BOT).json()["items"]
    assert [t["timerId"] for t in listed] == [own["timerId"], cased["timerId"]]


def test_the_env_family_creates_for_the_envs_own_repo_and_names_none(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    _two_projects(metadata_store)
    client = _client(config, settings, metadata_store)
    response = client.post(f"/environments/{ENV_ID}/timers", headers=BOT, json=_env_body())
    assert response.status_code == 200, response.text
    assert response.json()["repo"] == ENV_REPO
    assert response.json()["nextRunAt"] == "2026-09-19T01:00:00Z"

    named = client.post(
        f"/environments/{ENV_ID}/timers", headers=BOT, json=_env_body(repo=OTHER_REPO)
    )
    assert (named.status_code, named.json()["type"]) == (422, "validation-error")
    blank = client.post(f"/environments/{ENV_ID}/timers", headers=BOT, json=_env_body(title=" "))
    assert (blank.status_code, blank.json()["type"]) == (422, "validation-error")


def test_the_env_family_cannot_see_or_delete_another_projects_timer(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V01: a timer of another project is not found here — 404, never 403 — and survives the try.
    _two_projects(metadata_store)
    client = _client(config, settings, metadata_store)
    own = _create(client)
    other = _create(client, repo=OTHER_REPO)

    refused = client.delete(f"/environments/{ENV_ID}/timers/{other['timerId']}", headers=BOT)
    assert (refused.status_code, refused.json()["type"]) == (404, "not-found")
    assert client.get(f"/timers/{other['timerId']}", headers=BOT).status_code == 200

    deleted = client.delete(f"/environments/{ENV_ID}/timers/{own['timerId']}", headers=BOT)
    assert deleted.status_code == 204
    assert [t["timerId"] for t in client.get("/timers", headers=BOT).json()["items"]] == [
        other["timerId"]
    ]


def test_the_env_family_answers_not_found_for_an_env_with_no_record(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    client = _client(config, settings, metadata_store)
    _create(client)
    for response in (
        client.get(f"/environments/{ENV_ID}/timers", headers=BOT),
        client.post(f"/environments/{ENV_ID}/timers", headers=BOT, json=_env_body()),
        client.delete(f"/environments/{ENV_ID}/timers/0a1b2c3d", headers=BOT),
    ):
        assert response.status_code == 404, response.text
        assert response.json()["type"] == "not-found"


# --- the fleet stream's timer channel --------------------------------------------------


def _frame(raw: bytes) -> tuple[str, dict[str, Any]]:
    fields = dict(line.split(": ", 1) for line in raw.decode().strip().splitlines())
    return fields["event"], json.loads(fields["data"])


async def _quiet(stream: Any) -> bool:
    """Whether ``stream`` writes nothing for a moment; it ends the stream."""
    try:
        await asyncio.wait_for(anext(stream), 0.05)
    except TimeoutError:
        return True
    return False


def test_every_timer_write_rides_the_fleet_stream_as_a_read_answers_it(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V08 / V09: both families' creates and deletes each push one frame, a `timer` carrying the
    # resource exactly as `GET /timers/{timerId}` answers it; a refused write pushes nothing.
    write_env(metadata_store, ENV_ID, ENV_REPO)
    context = _context(config, settings, metadata_store)
    client = TestClient(create_app(context))

    async def scenario() -> None:
        stream = await context.fleet_stream_hub.open("bot")
        assert _frame(await anext(stream))[0] == "usage"  # the connect seed (slice 251)
        fleet = _create(client)
        assert _frame(await anext(stream)) == (
            "timer",
            client.get(f"/timers/{fleet['timerId']}", headers=BOT).json(),
        )
        own = client.post(f"/environments/{ENV_ID}/timers", headers=BOT, json=_env_body()).json()
        assert _frame(await anext(stream)) == ("timer", own)

        assert client.delete(f"/timers/{fleet['timerId']}", headers=BOT).status_code == 204
        assert _frame(await anext(stream)) == ("timer-gone", {"timerId": fleet["timerId"]})
        deleted = client.delete(f"/environments/{ENV_ID}/timers/{own['timerId']}", headers=BOT)
        assert deleted.status_code == 204
        assert _frame(await anext(stream)) == ("timer-gone", {"timerId": own["timerId"]})

        refused = client.post("/timers", headers=BOT, json={**CRON_BODY, "title": " "})
        assert refused.status_code == 422
        assert await _quiet(stream)

    asyncio.run(scenario())


def test_the_timers_on_the_share_seed_a_subscriber_on_connect(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V09: what the controller read off the share at startup is on the stream before any write.
    seeded = _seed(metadata_store)
    context = _context(config, settings, metadata_store)

    async def scenario() -> None:
        stream = await context.fleet_stream_hub.open("bot")
        assert _frame(await anext(stream))[0] == "usage"  # the connect seed (slice 251)
        assert _frame(await anext(stream)) == (
            "timer",
            context.timers.project(seeded).model_dump(mode="json", by_alias=True),
        )
        assert await _quiet(stream)

    asyncio.run(scenario())


# --- the scheduler's writes ---------------------------------------------------------------

AMSTERDAM = ZoneInfo("Europe/Amsterdam")


def _stored(**fields: Any) -> StoredTimer:
    values: dict[str, Any] = {
        "timer_id": "0a1b2c3d",
        "repo": ENV_REPO,
        "title": "Seeded",
        "prompt": "Go.",
        "cron": "0 3 * * *",
        "created_at": NOW,
    }
    values.update(fields)
    return StoredTimer.model_validate(values)


def test_a_cron_occurrence_is_due_from_its_own_minute_on() -> None:
    # 03:00 in Amsterdam on 19 September is 01:00 UTC.
    occurrence = datetime(2026, 9, 19, 1, 0, tzinfo=UTC)
    timer = _stored()
    assert due_occurrence(timer, AMSTERDAM, occurrence - timedelta(microseconds=1)) is None
    assert due_occurrence(timer, AMSTERDAM, occurrence) == occurrence
    assert due_occurrence(timer, AMSTERDAM, occurrence + timedelta(seconds=59)) == occurrence


def test_after_downtime_the_latest_missed_occurrence_is_the_one_consumed() -> None:
    # V12: three days down, one run — scheduled for the latest occurrence, not the first missed.
    now = datetime(2026, 9, 22, 6, 0, tzinfo=UTC)
    assert due_occurrence(_stored(), AMSTERDAM, now) == datetime(2026, 9, 22, 1, 0, tzinfo=UTC)


def test_a_one_off_is_due_at_its_at_until_consumed() -> None:
    at = datetime(2026, 9, 18, 9, 0, tzinfo=UTC)
    timer = _stored(cron=None, at=at)
    assert due_occurrence(timer, AMSTERDAM, at - timedelta(seconds=1)) is None
    assert due_occurrence(timer, AMSTERDAM, at + timedelta(days=2)) == at
    consumed = _stored(cron=None, at=at, last_scheduled_for=at)
    assert due_occurrence(consumed, AMSTERDAM, at + timedelta(days=2)) is None


def test_a_consumed_one_offs_pending_retry_is_its_next_occurrence() -> None:
    # Slice 255: the retry is due from its own instant on, however late the pass.
    at = datetime(2026, 9, 18, 9, 0, tzinfo=UTC)
    retry = at + timedelta(minutes=80)
    timer = _stored(cron=None, at=at, last_scheduled_for=at, failed_runs=1, retry_at=retry)
    assert next_occurrence(timer, AMSTERDAM) == retry
    assert due_occurrence(timer, AMSTERDAM, retry - timedelta(seconds=1)) is None
    assert due_occurrence(timer, AMSTERDAM, retry + timedelta(days=2)) == retry


# --- across a DST change ------------------------------------------------------------------
# Vixie cron's rule: a fixed-time cron runs a match the clock skips once, at the first minute after
# the skipped interval, and a match the clock repeats in its first pass alone; a cron with a
# wildcard (`*`, `*/N`) in its minute or hour field follows the wall clock.

# Local midnight before each night; Europe/Amsterdam skips 02:00-03:00 on 29 March 2026 and
# repeats it on 25 October, America/New_York skips 02:00-03:00 on 8 March and repeats 01:00-02:00
# on 1 November, Australia/Lord_Howe repeats 01:30-02:00 on 5 April and skips 02:00-02:30 on 4
# October.
AMS_SPRING = datetime(2026, 3, 28, 23, 0, tzinfo=UTC)
AMS_FALL = datetime(2026, 10, 24, 22, 0, tzinfo=UTC)
NYC_SPRING = datetime(2026, 3, 8, 5, 0, tzinfo=UTC)
NYC_FALL = datetime(2026, 11, 1, 4, 0, tzinfo=UTC)
LHI_FALL = datetime(2026, 4, 4, 13, 0, tzinfo=UTC)
LHI_SPRING = datetime(2026, 10, 3, 13, 30, tzinfo=UTC)
NIGHT = timedelta(hours=5)


def _read(instant: datetime, zone: ZoneInfo) -> str:
    return instant.astimezone(zone).isoformat(timespec="minutes")[11:]


def _chained(cron: str, zone: ZoneInfo, midnight: datetime) -> list[str]:
    """Every ``nextRunAt`` through the night, each consumed in turn."""
    timer, read = _stored(cron=cron, last_scheduled_for=midnight), []
    while (
        occurrence := next_occurrence(timer, zone)
    ) is not None and occurrence <= midnight + NIGHT:
        read.append(_read(occurrence, zone))
        timer = timer.model_copy(update={"last_scheduled_for": occurrence})
    return read


def _ticked(cron: str, zone: ZoneInfo, midnight: datetime) -> list[str]:
    """What a pass every minute through the night consumes."""
    timer, read = _stored(cron=cron, last_scheduled_for=midnight), []
    for minute in range(1, int(NIGHT / timedelta(minutes=1)) + 1):
        occurrence = due_occurrence(timer, zone, midnight + timedelta(minutes=minute))
        if occurrence is not None:
            read.append(_read(occurrence, zone))
            timer = timer.model_copy(update={"last_scheduled_for": occurrence})
    return read


def _passes(minutes: range, hour: int, *offsets: str) -> list[str]:
    return [f"{hour:02}:{m:02}{offset}" for offset in offsets for m in minutes]


@pytest.mark.parametrize(
    ("zone", "midnight", "cron", "expected"),
    [
        # Europe/Amsterdam, spring: fixed-time matches in 02:xx run once, at 03:00.
        ("Europe/Amsterdam", AMS_SPRING, "30 2 * * *", ["03:00+02:00"]),
        ("Europe/Amsterdam", AMS_SPRING, "0 2 * * *", ["03:00+02:00"]),
        (
            "Europe/Amsterdam",
            AMS_SPRING,
            "30 1-3 * * *",
            ["01:30+01:00", "03:00+02:00", "03:30+02:00"],
        ),
        ("Europe/Amsterdam", AMS_SPRING, "59 1 * * *", ["01:59+01:00"]),
        ("Europe/Amsterdam", AMS_SPRING, "0 3 * * *", ["03:00+02:00"]),
        # ... wildcard ones skip 02:xx: `*/10 2` gets no 03:00 run.
        ("Europe/Amsterdam", AMS_SPRING, "*/10 2 * * *", []),
        (
            "Europe/Amsterdam",
            AMS_SPRING,
            "30 * * * *",
            ["00:30+01:00", "01:30+01:00", "03:30+02:00", "04:30+02:00", "05:30+02:00"],
        ),
        # Europe/Amsterdam, autumn: fixed-time matches in 02:xx run in the first pass alone ...
        ("Europe/Amsterdam", AMS_FALL, "30 2 * * *", ["02:30+02:00"]),
        ("Europe/Amsterdam", AMS_FALL, "0 2 * * *", ["02:00+02:00"]),
        (
            "Europe/Amsterdam",
            AMS_FALL,
            "30 1-3 * * *",
            ["01:30+02:00", "02:30+02:00", "03:30+01:00"],
        ),
        ("Europe/Amsterdam", AMS_FALL, "0 3 * * *", ["03:00+01:00"]),
        # ... wildcard ones in both.
        (
            "Europe/Amsterdam",
            AMS_FALL,
            "*/10 2 * * *",
            _passes(range(0, 60, 10), 2, "+02:00", "+01:00"),
        ),
        (
            "Europe/Amsterdam",
            AMS_FALL,
            "*/15 * * * *",
            [
                *_passes(range(15, 60, 15), 0, "+02:00"),
                *_passes(range(0, 60, 15), 1, "+02:00"),
                *_passes(range(0, 60, 15), 2, "+02:00", "+01:00"),
                *_passes(range(0, 60, 15), 3, "+01:00"),
                "04:00+01:00",
            ],
        ),
        # Other zones' own intervals: 02:00-03:00 skipped and 01:00-02:00 repeated in New York ...
        ("America/New_York", NYC_SPRING, "30 2 * * *", ["03:00-04:00"]),
        ("America/New_York", NYC_SPRING, "*/30 2 * * *", []),
        ("America/New_York", NYC_FALL, "30 1 * * *", ["01:30-04:00"]),
        ("America/New_York", NYC_FALL, "30 2 * * *", ["02:30-05:00"]),
        (
            "America/New_York",
            NYC_FALL,
            "30 * * * *",
            ["00:30-04:00", "01:30-04:00", "01:30-05:00", "02:30-05:00", "03:30-05:00"],
        ),
        # ... and half-hour shifts on Lord Howe Island.
        ("Australia/Lord_Howe", LHI_SPRING, "15 2 * * *", ["02:30+11:00"]),
        ("Australia/Lord_Howe", LHI_SPRING, "*/15 2 * * *", ["02:30+11:00", "02:45+11:00"]),
        ("Australia/Lord_Howe", LHI_FALL, "45 1 * * *", ["01:45+11:00"]),
        (
            "Australia/Lord_Howe",
            LHI_FALL,
            "*/15 1 * * *",
            [*_passes(range(0, 60, 15), 1, "+11:00"), *_passes(range(30, 60, 15), 1, "+10:30")],
        ),
    ],
)
def test_a_cron_timer_crosses_a_dst_night_as_vixie_cron_does(
    zone: str, midnight: datetime, cron: str, expected: list[str]
) -> None:
    # V01-V04: `nextRunAt` and due-ness count the same occurrences.
    assert _chained(cron, ZoneInfo(zone), midnight) == expected
    assert _ticked(cron, ZoneInfo(zone), midnight) == expected


@pytest.mark.parametrize(
    ("cron", "last", "now", "consumed"),
    [
        # Down across the repeated hour: a fixed-time timer consumes its missed first pass
        # wherever the pass lands, its suppressed second pass included ...
        ("30 2 * * *", "2026-10-24T00:30", "2026-10-25T01:10", "2026-10-25T00:30"),
        ("30 2 * * *", "2026-10-24T00:30", "2026-10-25T01:30", "2026-10-25T00:30"),
        ("30 2 * * *", "2026-10-24T00:30", "2026-10-25T01:45", "2026-10-25T00:30"),
        ("30 2 * * *", "2026-10-24T00:30", "2026-10-25T06:00", "2026-10-25T00:30"),
        # ... a wildcard one the latest pass.
        ("*/30 2 * * *", "2026-10-24T00:30", "2026-10-25T00:45", "2026-10-25T00:30"),
        ("*/30 2 * * *", "2026-10-24T00:30", "2026-10-25T01:45", "2026-10-25T01:30"),
        ("*/30 2 * * *", "2026-10-24T00:30", "2026-10-25T06:00", "2026-10-25T01:30"),
        # Down across the skipped hour: 03:00 CEST for a fixed-time timer, nothing that night
        # for a wildcard one.
        ("30 2 * * *", "2026-03-28T01:30", "2026-03-29T06:00", "2026-03-29T01:00"),
        ("*/10 2 * * *", "2026-03-28T01:30", "2026-03-29T06:00", "2026-03-28T01:50"),
    ],
)
def test_a_catch_up_across_a_dst_night_consumes_the_latest_occurrence(
    cron: str, last: str, now: str, consumed: str
) -> None:
    # V04: at most one missed occurrence, and never one the rule suppresses.
    timer = _stored(cron=cron, last_scheduled_for=datetime.fromisoformat(f"{last}Z"))
    assert due_occurrence(timer, AMSTERDAM, datetime.fromisoformat(f"{now}Z")) == (
        datetime.fromisoformat(f"{consumed}Z")
    )


def test_a_consumed_first_pass_leaves_the_second_undue() -> None:
    first_pass = datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    timer = _stored(cron="30 2 * * *", last_scheduled_for=first_pass)
    assert due_occurrence(timer, AMSTERDAM, first_pass + timedelta(hours=1, minutes=30)) is None


def test_a_wildcard_cron_matching_only_where_the_clock_skips_never_runs() -> None:
    # `L0` is a month's last Sunday: the night Europe/Amsterdam skips 02:00-03:00 every March.
    timer = _stored(cron="* 2 * 3 L0")
    assert next_occurrence(timer, AMSTERDAM) is None
    assert due_occurrence(timer, AMSTERDAM, NOW + timedelta(days=800)) is None
    fixed = _stored(cron="0 2 * 3 L0")
    assert next_occurrence(fixed, AMSTERDAM) == datetime(2027, 3, 28, 1, 0, tzinfo=UTC)


def test_run_pass_starts_a_due_run_and_only_consumes_one_due_during_a_run(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V12 / ruling B2: the second pass finds the run still in flight, moves the marker and records
    # nothing.
    _seed(metadata_store, cron="*/5 * * * *")
    service = _context(config, settings, metadata_store).timers
    first, second = NOW + timedelta(minutes=5), NOW + timedelta(minutes=10)

    assert service.run_pass(NOW) == []
    [started] = service.run_pass(first)
    assert started.last_scheduled_for == first
    assert started.running is not None
    assert (started.running.scheduled_for, started.running.started_at) == (first, first)
    assert started.running.started_environment is False

    assert service.run_pass(second) == []
    read = service.get("0a1b2c3d")
    assert read.last_scheduled_for == second
    assert read.running == started.running
    assert (read.last_success, read.last_failure) == (None, None)


def test_finish_records_the_outcome_and_clears_running(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    _seed(metadata_store, cron="*/5 * * * *")
    service = _context(config, settings, metadata_store).timers
    at = NOW + timedelta(minutes=5)
    service.run_pass(at)
    service.update_running("0a1b2c3d", env_id=ENV_ID, session_name="claude-2")
    running = service.get("0a1b2c3d").running
    assert running is not None
    assert (running.env_id, running.session_name) == (ENV_ID, "claude-2")

    success = TimerSuccess(
        scheduled_for=at,
        started_at=at,
        ended_at=at,
        env_id=ENV_ID,
        session_name="claude-2",
        result="Done.",
    )
    service.finish("0a1b2c3d", success, ["the success"])
    read = service.get("0a1b2c3d")
    assert (read.running, read.last_success, read.last_failure) == (None, success, None)
    assert service.log("0a1b2c3d").lines == ["the success"]

    service.run_pass(at + timedelta(minutes=5))
    failure = TimerFailure(
        scheduled_for=at,
        started_at=at,
        ended_at=at,
        outcome=TimerFailureOutcome.skipped,
        reason=TimerFailureReason.no_environment,
    )
    service.finish("0a1b2c3d", failure, None)
    read = service.get("0a1b2c3d")
    assert (read.running, read.last_success, read.last_failure) == (None, success, failure)
    assert service.log("0a1b2c3d", TimerLogRecord.failure).lines is None


def _success(ended_at: datetime) -> TimerSuccess:
    return TimerSuccess(
        scheduled_for=NOW,
        started_at=NOW,
        ended_at=ended_at,
        env_id=ENV_ID,
        session_name="claude-1",
        result="Done.",
    )


def _failure(started_at: datetime) -> TimerFailure:
    return TimerFailure(
        scheduled_for=started_at,
        started_at=started_at,
        ended_at=started_at,
        outcome=TimerFailureOutcome.skipped,
        reason=TimerFailureReason.no_environment,
    )


def _logs_dir(metadata_store: MetadataStore) -> Path:
    return Path(metadata_store.root) / "system" / "timer-logs"


def test_a_fired_one_off_is_retired_a_week_after_its_last_run_and_publishes_its_going(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V11: readable, outcome included, for seven days from its last run; then deleted off the
    # share, and `timer-gone` pushed.
    ended = NOW + timedelta(hours=1)
    _seed(metadata_store, cron=None, at=NOW, last_scheduled_for=NOW, last_success=_success(ended))
    context = _context(config, settings, metadata_store)
    service = context.timers

    async def scenario() -> None:
        stream = await context.fleet_stream_hub.open("bot")
        assert _frame(await anext(stream))[0] == "usage"  # the connect seed (slice 251)
        assert _frame(await anext(stream))[0] == "timer"  # the seed
        assert service.retire(ended + ONE_OFF_RETENTION - timedelta(seconds=1)) == []
        assert service.get("0a1b2c3d").last_success == _success(ended)
        assert service.retire(ended + ONE_OFF_RETENTION) == ["0a1b2c3d"]
        assert _frame(await anext(stream)) == ("timer-gone", {"timerId": "0a1b2c3d"})

    asyncio.run(scenario())

    assert service.list() == []
    assert TimerStore(metadata_store.root).list() == ()


def test_the_retired_one_off_takes_its_logs_with_it(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V09: the one-off retention is a deletion like any other.
    _seed(metadata_store, cron=None, at=NOW, last_scheduled_for=NOW)
    service = _context(config, settings, metadata_store).timers
    service.finish("0a1b2c3d", _success(NOW), ["ok"])
    service.finish("0a1b2c3d", _failure(NOW), ["failed"])

    assert service.retire(NOW + ONE_OFF_RETENTION) == ["0a1b2c3d"]

    assert list(_logs_dir(metadata_store).iterdir()) == []


def test_retention_counts_from_the_last_run_and_spares_what_can_still_run(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V11: the later of the two records starts the week, else the consumed occurrence; a cron
    # timer, a one-off whose `at` is still ahead and one whose run is in flight are never retired.
    failed = TimerFailure(
        scheduled_for=NOW,
        started_at=NOW,
        ended_at=NOW + timedelta(days=3),
        outcome=TimerFailureOutcome.failed,
        reason=TimerFailureReason.turn_error,
    )
    in_flight = TimerRunning(scheduled_for=NOW, started_at=NOW, started_environment=False)
    fired = {"cron": None, "at": NOW, "last_scheduled_for": NOW, "last_success": _success(NOW)}
    _seed(metadata_store, timer_id="0a1b2c3d", **fired, last_failure=failed)
    _seed(metadata_store, timer_id="1b2c3d4e", last_scheduled_for=NOW, last_success=_success(NOW))
    ahead = NOW + timedelta(days=30)
    _seed(metadata_store, timer_id="2c3d4e5f", cron=None, at=ahead, last_success=_success(NOW))
    _seed(metadata_store, timer_id="3d4e5f6a", **fired, running=in_flight)
    later = NOW + timedelta(days=1)
    _seed(metadata_store, timer_id="4e5f6a7b", cron=None, at=later, last_scheduled_for=later)
    service = _context(config, settings, metadata_store).timers

    assert service.retire(NOW + ONE_OFF_RETENTION) == []
    assert service.retire(later + ONE_OFF_RETENTION) == ["4e5f6a7b"]
    assert service.retire(NOW + timedelta(days=3) + ONE_OFF_RETENTION) == ["0a1b2c3d"]
    assert service.retire(NOW + timedelta(days=60)) == []
    assert [t.timer_id for t in service.list()] == ["1b2c3d4e", "2c3d4e5f", "3d4e5f6a"]


# --- a one-off's retries (slice 255) ---------------------------------------------------------


def _ended(
    ended_at: datetime,
    outcome: TimerFailureOutcome = TimerFailureOutcome.failed,
    reason: TimerFailureReason = TimerFailureReason.turn_error,
) -> TimerFailure:
    return TimerFailure(
        scheduled_for=ended_at,
        started_at=ended_at,
        ended_at=ended_at,
        outcome=outcome,
        reason=reason,
    )


def _retries(timer: Timer) -> tuple[int | None, datetime | None, bool, datetime | None]:
    return timer.failed_runs, timer.retry_at, timer.in_error, timer.next_run_at


NO_RETRIES = (None, None, False, None)


def test_a_one_offs_failed_or_skipped_scheduled_run_is_retried_hourly_then_held_in_error(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V01 / V02 / V07: four scheduled runs, a skip counting as a failure does and whatever the
    # reason; each retry is due an hour after the run before it ended and is consumed as its own
    # run starts; the fourth failure is the error state, and no fifth run follows.
    _seed(metadata_store, cron=None, at=NOW)
    service = _context(config, settings, metadata_store).timers
    endings = [
        (TimerFailureOutcome.skipped, TimerFailureReason.no_environment),
        (TimerFailureOutcome.failed, TimerFailureReason.timeout),
        (TimerFailureOutcome.skipped, TimerFailureReason.in_use),
        (TimerFailureOutcome.failed, TimerFailureReason.controller_restarted),
    ]
    due = NOW
    for failed, (outcome, reason) in enumerate(endings, start=1):
        assert service.run_pass(due - timedelta(seconds=1)) == []
        [started] = service.run_pass(due + timedelta(seconds=30))
        assert started.running is not None
        assert (started.running.scheduled_for, started.last_scheduled_for) == (due, due)
        assert _retries(service.get("0a1b2c3d")) == (failed - 1 or None, None, False, None)

        ended = due + timedelta(minutes=20)
        service.finish("0a1b2c3d", _ended(ended, outcome, reason), None)
        if failed < len(endings):
            due = ended + RETRY_DELAY
            assert _retries(service.get("0a1b2c3d")) == (failed, due, False, due)

    assert RETRY_DELAY == timedelta(hours=1)
    assert _retries(service.get("0a1b2c3d")) == (4, None, True, None)
    assert service.run_pass(ended + timedelta(days=30)) == []


def test_a_failure_and_the_retry_it_leads_to_ride_one_frame(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One write: no frame shows a one-off's failure without whether a retry follows it.
    _seed(metadata_store, cron=None, at=NOW)
    context = _context(config, settings, metadata_store)
    service = context.timers
    hub = context.fleet_stream_hub
    publish = hub.publish_timers
    sets: list[Sequence[Timer]] = []

    def record(timers: Sequence[Timer]) -> None:
        sets.append(timers)
        publish(timers)

    monkeypatch.setattr(hub, "publish_timers", record)

    def fail(ended: datetime) -> None:
        # The stream coalesces per timer id, so two writes read there as one frame: only the sets
        # the hub is handed tell one write from two.
        sets.clear()
        service.finish("0a1b2c3d", _ended(ended), None)
        assert len(sets) == 1

    async def scenario() -> None:
        stream = await context.fleet_stream_hub.open("bot")
        assert _frame(await anext(stream))[0] == "usage"  # the connect seed (slice 251)
        assert _frame(await anext(stream))[0] == "timer"  # the seed
        service.run_pass(NOW)
        assert _frame(await anext(stream))[1]["running"] is not None
        for failed in (1, 2, 3):
            ended = NOW + (failed - 1) * RETRY_DELAY
            fail(ended)
            frame = _frame(await anext(stream))[1]
            retry = (ended + RETRY_DELAY).isoformat().replace("+00:00", "Z")
            assert frame["lastFailure"]["endedAt"] == ended.isoformat().replace("+00:00", "Z")
            assert (frame["failedRuns"], frame["retryAt"], frame["inError"]) == (
                failed,
                retry,
                False,
            )
            assert frame["nextRunAt"] == retry
            service.run_pass(ended + RETRY_DELAY)
            assert _frame(await anext(stream))[1]["retryAt"] is None
        fail(NOW + 3 * RETRY_DELAY)
        frame = _frame(await anext(stream))[1]
        assert frame["lastFailure"] is not None
        assert (frame["failedRuns"], frame["retryAt"], frame["inError"]) == (4, None, True)
        assert await _quiet(stream)

    asyncio.run(scenario())


def test_a_retry_that_succeeds_ends_the_retries_and_the_week_counts_from_it(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    _seed(metadata_store, cron=None, at=NOW)
    service = _context(config, settings, metadata_store).timers
    service.run_pass(NOW)
    service.finish("0a1b2c3d", _ended(NOW), None)
    retry = NOW + RETRY_DELAY
    service.run_pass(retry)

    service.finish("0a1b2c3d", _success(retry), ["ok"])

    read = service.get("0a1b2c3d")
    assert read.running is None
    assert _retries(read) == NO_RETRIES
    assert service.retire(retry + ONE_OFF_RETENTION - timedelta(seconds=1)) == []
    assert service.retire(retry + ONE_OFF_RETENTION) == ["0a1b2c3d"]


def test_a_run_now_neither_begins_nor_advances_the_retries_and_a_success_cancels_them(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V06: a failed run now begins no retries and leaves a pending one as it was; one that
    # succeeds cancels it.
    at = NOW + timedelta(minutes=5)
    _seed(metadata_store, cron=None, at=at)
    service = _context(config, settings, metadata_store).timers

    service.run_now("0a1b2c3d")
    service.finish("0a1b2c3d", _ended(NOW), None)
    assert _retries(service.get("0a1b2c3d")) == (None, None, False, at)

    service.run_pass(at)
    service.finish("0a1b2c3d", _ended(at), None)
    retry = at + RETRY_DELAY
    assert _retries(service.get("0a1b2c3d")) == (1, retry, False, retry)

    answered = service.run_now("0a1b2c3d")
    assert (answered.failed_runs, answered.retry_at, answered.last_scheduled_for) == (1, retry, at)
    service.finish("0a1b2c3d", _ended(at + timedelta(minutes=10)), None)
    read = service.get("0a1b2c3d")
    assert read.last_failure == _ended(at + timedelta(minutes=10))
    assert _retries(read) == (1, retry, False, retry)

    service.run_now("0a1b2c3d")
    service.finish("0a1b2c3d", _success(at + timedelta(minutes=20)), None)
    assert _retries(service.get("0a1b2c3d")) == NO_RETRIES
    assert service.run_pass(retry) == []


def test_a_one_off_in_error_stays_past_the_week_until_a_run_now_succeeds(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V01 / V04 / V06: the error state is not retired; a run now still runs it, one that fails
    # leaves it in error, and one that succeeds leaves the state and starts the week.
    _seed(
        metadata_store,
        cron=None,
        at=NOW,
        last_scheduled_for=NOW,
        last_failure=_ended(NOW),
        failed_runs=4,
    )
    service = _context(config, settings, metadata_store).timers
    assert _retries(service.get("0a1b2c3d")) == (4, None, True, None)
    assert service.retire(NOW + timedelta(days=60)) == []

    assert service.run_now("0a1b2c3d").running is not None
    service.finish("0a1b2c3d", _ended(NOW + timedelta(days=61)), None)
    assert _retries(service.get("0a1b2c3d")) == (4, None, True, None)
    assert service.retire(NOW + timedelta(days=120)) == []

    service.run_now("0a1b2c3d")
    ended = NOW + timedelta(days=121)
    service.finish("0a1b2c3d", _success(ended), None)
    assert _retries(service.get("0a1b2c3d")) == NO_RETRIES
    assert service.retire(ended + ONE_OFF_RETENTION - timedelta(seconds=1)) == []
    assert service.retire(ended + ONE_OFF_RETENTION) == ["0a1b2c3d"]


def test_a_one_off_with_a_retry_pending_is_never_retired(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V04
    _seed(
        metadata_store,
        cron=None,
        at=NOW,
        last_scheduled_for=NOW,
        last_failure=_ended(NOW),
        failed_runs=2,
        retry_at=NOW + RETRY_DELAY,
    )
    service = _context(config, settings, metadata_store).timers
    assert service.retire(NOW + timedelta(days=60)) == []
    assert [timer.timer_id for timer in service.list()] == ["0a1b2c3d"]


@pytest.mark.parametrize("succeeds", [False, True])
def test_a_retry_due_during_a_run_now_stays_pending_until_that_run_ends(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, succeeds: bool
) -> None:
    # V07: the overlap rule does not take a retry. It stays the timer's next run past its time,
    # and the first pass after the run now ends starts it, unless that run ended the retries.
    retry = NOW + RETRY_DELAY
    _seed(
        metadata_store,
        cron=None,
        at=NOW,
        last_scheduled_for=NOW,
        last_failure=_ended(NOW),
        failed_runs=1,
        retry_at=retry,
    )
    service = _context(config, settings, metadata_store).timers
    service.run_now("0a1b2c3d")
    in_flight = service.get("0a1b2c3d")

    assert service.run_pass(retry + timedelta(minutes=1)) == []
    assert service.get("0a1b2c3d") == in_flight
    assert (in_flight.last_scheduled_for, *_retries(in_flight)) == (NOW, 1, retry, False, retry)

    ended = retry + timedelta(minutes=2)
    if succeeds:
        service.finish("0a1b2c3d", _success(ended), None)
        assert _retries(service.get("0a1b2c3d")) == NO_RETRIES
        assert service.run_pass(ended + timedelta(minutes=1)) == []
        return
    service.finish("0a1b2c3d", _ended(ended), None)
    assert _retries(service.get("0a1b2c3d")) == (1, retry, False, retry)
    [started] = service.run_pass(ended + timedelta(minutes=1))
    assert started.running is not None
    assert (started.running.scheduled_for, started.last_scheduled_for) == (retry, retry)
    assert _retries(service.get("0a1b2c3d")) == (1, None, False, None)


def test_a_cron_timers_failed_or_skipped_run_is_never_retried(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V03: a recurring timer's next occurrence stays its next chance; it never shows a retry or
    # the error state, however many of its runs fail in a row.
    _seed(metadata_store, cron="*/5 * * * *")
    service = _context(config, settings, metadata_store).timers
    endings = [
        (TimerFailureOutcome.skipped, TimerFailureReason.in_use),
        (TimerFailureOutcome.failed, TimerFailureReason.timeout),
        (TimerFailureOutcome.skipped, TimerFailureReason.no_capacity),
        (TimerFailureOutcome.failed, TimerFailureReason.turn_error),
        (TimerFailureOutcome.failed, TimerFailureReason.controller_restarted),
    ]
    for run, (outcome, reason) in enumerate(endings, start=1):
        occurrence = NOW + timedelta(minutes=5 * run)
        [started] = service.run_pass(occurrence)
        assert started.running is not None
        assert started.running.scheduled_for == occurrence
        service.finish("0a1b2c3d", _ended(occurrence, outcome, reason), None)
        read = service.get("0a1b2c3d")
        assert read.last_failure == _ended(occurrence, outcome, reason)
        assert _retries(read) == (None, None, False, occurrence + timedelta(minutes=5))
        assert service.run_pass(occurrence + timedelta(minutes=1)) == []
