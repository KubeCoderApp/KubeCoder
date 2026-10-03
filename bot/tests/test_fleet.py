"""``FleetView`` — the state the bot holds and what it decides a change to it means.

The decision the controller used to make for the bot, taken here against the fleet the bot holds:
which alerts an observed change fires — an arrival at error, an involuntary restart worth telling,
and an arrival at running that owes the operator the pending-cleanup notice. Nothing else is
worth an alert: an env being created, coming up, starting, stopping or stopped fires none.
"""

from __future__ import annotations

import pytest

from kubecoder_bot.fleet import FleetView, Observation
from kubecoder_contracts import EnvStatus, PodInfo

from .conftest import make_env


def _env(
    env_id: str = "e-1",
    *,
    status: EnvStatus = EnvStatus.running,
    count: int = 0,
    reason: str | None = None,
    exit_code: int | None = None,
    cleanup_pending: bool = False,
    pod: bool = True,
):
    """An env carrying the pod facts the restart gate reads. ``pod=False`` builds the shape a
    stopped env has on the wire — no pod at all."""
    env = make_env(env_id, status=status, cleanup_pending=cleanup_pending)
    if not pod:
        return env
    return env.model_copy(
        update={
            "pod": PodInfo(
                phase="Running",
                ready=True,
                restart_count=count,
                restart_reason=reason,
                restart_exit_code=exit_code,
            )
        }
    )


# --- the env-failed alert, and the lifecycle that alerts nothing ------------------------

_NOTHING = Observation(failed=False, restarted=False, cleanup_notice=False)

_LIFECYCLE = [
    (EnvStatus.stopped, EnvStatus.provisioning),  # creating
    (EnvStatus.starting, EnvStatus.running),  # ready
    (EnvStatus.stopped, EnvStatus.starting),  # started
    (EnvStatus.running, EnvStatus.stopping),  # stopping
    (EnvStatus.stopping, EnvStatus.stopped),  # stopped
    (EnvStatus.running, EnvStatus.deleting),
]


@pytest.mark.parametrize(("held", "arrived_at"), _LIFECYCLE)
def test_a_lifecycle_change_alerts_nothing(held, arrived_at) -> None:
    fleet = FleetView()
    fleet.seed([_env(status=held)])
    assert fleet.observe(_env(status=arrived_at)) == _NOTHING


@pytest.mark.parametrize("held", [EnvStatus.running, EnvStatus.provisioning, EnvStatus.starting])
def test_an_observed_arrival_at_error_alerts_the_failure(held) -> None:
    fleet = FleetView()
    fleet.seed([_env(status=held)])
    assert fleet.observe(_env(status=EnvStatus.error)) == Observation(
        failed=True, restarted=False, cleanup_notice=False
    )


def test_a_change_with_no_status_delta_alerts_no_failure() -> None:
    fleet = FleetView()
    fleet.seed([_env(status=EnvStatus.error)])
    assert fleet.observe(_env(status=EnvStatus.error, cleanup_pending=True)) == _NOTHING


def test_an_env_that_shows_up_after_the_seed_at_error_alerts_the_failure() -> None:
    fleet = FleetView()
    fleet.seed([])
    assert fleet.observe(_env("e-1", status=EnvStatus.provisioning)) == _NOTHING
    assert fleet.observe(_env("e-2", status=EnvStatus.error)).failed is True


def test_seeding_announces_nothing_and_is_the_baseline() -> None:
    # An env already failed, and already restarted, at seed time is adopted silently: the first
    # thing the bot can alert on about it is a change it observed AGAINST that baseline.
    fleet = FleetView()
    fleet.seed([_env("e-1", status=EnvStatus.error), _env("e-2", count=2, reason="OOMKilled")])
    assert {e.env_id for e in fleet.environments()} == {"e-1", "e-2"}
    assert fleet.observe(_env("e-1", status=EnvStatus.error)) == _NOTHING
    assert fleet.observe(_env("e-2", count=2, reason="OOMKilled")) == _NOTHING


# --- the involuntary-restart gate (V20) --------------------------------------------------


def test_a_restart_reporting_a_reason_is_announced_once() -> None:
    fleet = FleetView()
    fleet.seed([_env()])
    observed = fleet.observe(_env(count=1, reason="OOMKilled", exit_code=137))
    assert observed == Observation(failed=False, restarted=True, cleanup_notice=False)
    # the same facts again are the state the bot already announced
    assert fleet.observe(_env(count=1, reason="OOMKilled", exit_code=137)).restarted is False


def test_a_clean_restart_reporting_no_reason_announces_nothing() -> None:
    fleet = FleetView()
    fleet.seed([_env()])
    assert fleet.observe(_env(count=1)).restarted is False


def test_a_reason_that_flaps_without_a_further_restart_does_not_re_announce() -> None:
    # The gate advances what it holds ONLY on an announcement, so a snapshot that loses the reason
    # and one that gets it back — with no further restart — is not a second restart.
    fleet = FleetView()
    fleet.seed([_env()])
    assert fleet.observe(_env(count=1, reason="OOMKilled", exit_code=137)).restarted is True
    assert fleet.observe(_env(count=1)).restarted is False
    assert fleet.observe(_env(count=1, reason="OOMKilled", exit_code=137)).restarted is False


def test_a_first_sighting_carrying_restart_facts_is_a_baseline() -> None:
    # An env that shows up after the seed can carry a count and a reason from before the bot ever
    # saw it: its first observation is the baseline, not a restart.
    fleet = FleetView()
    observed = fleet.observe(_env(count=4, reason="OOMKilled", exit_code=137))
    assert observed.restarted is False
    assert fleet.observe(_env(count=5, reason="OOMKilled", exit_code=137)).restarted is True


def test_a_re_created_pod_back_at_zero_is_a_baseline_not_a_restart() -> None:
    fleet = FleetView()
    fleet.seed([_env(count=3, reason="OOMKilled", exit_code=137)])
    assert fleet.observe(_env(count=0)).restarted is False  # the pod was replaced, cleanly
    assert fleet.observe(_env(count=1, reason="Error", exit_code=1)).restarted is True


def test_a_stopped_env_carrying_no_pod_is_not_a_restart() -> None:
    fleet = FleetView()
    fleet.seed([_env(count=2, reason="OOMKilled", exit_code=137)])
    assert fleet.observe(_env(status=EnvStatus.stopped, pod=False)).restarted is False


def test_a_failed_env_back_up_with_a_restart_alerts_the_restart_alone() -> None:
    # The one status flip that can coincide with a restart is an arrival at running, which is no
    # failure: the restart is the one alert it fires.
    fleet = FleetView()
    fleet.seed([_env(status=EnvStatus.error)])
    observed = fleet.observe(_env(count=1, reason="OOMKilled", exit_code=137))
    assert observed == Observation(failed=False, restarted=True, cleanup_notice=False)


# --- the pending-cleanup notice (D165) ---------------------------------------------------


def test_the_cleanup_notice_fires_on_an_observed_arrival_at_running() -> None:
    fleet = FleetView()
    fleet.seed([_env(status=EnvStatus.starting)])
    assert fleet.observe(_env(cleanup_pending=True)).cleanup_notice is True


def test_the_cleanup_notice_does_not_fire_twice_for_one_arrival() -> None:
    fleet = FleetView()
    fleet.seed([_env(status=EnvStatus.starting)])
    assert fleet.observe(_env(cleanup_pending=True)).cleanup_notice is True
    assert fleet.observe(_env(cleanup_pending=True)).cleanup_notice is False


def test_the_cleanup_notice_needs_the_flag() -> None:
    fleet = FleetView()
    fleet.seed([_env(status=EnvStatus.starting)])
    assert fleet.observe(_env()).cleanup_notice is False


def test_an_env_seeded_with_a_cleanup_pending_gets_no_notice() -> None:
    fleet = FleetView()
    fleet.seed([_env(cleanup_pending=True)])
    assert fleet.observe(_env(cleanup_pending=True)).cleanup_notice is False


# --- membership --------------------------------------------------------------------------


def test_forget_drops_the_env_from_the_fleet() -> None:
    fleet = FleetView()
    fleet.seed([_env("e-1"), _env("e-2")])
    fleet.forget("e-1")
    assert [e.env_id for e in fleet.environments()] == ["e-2"]
    # and what it held about it is gone with it: the env id is never reused, so a later sighting
    # of that id is a first sighting
    assert fleet.observe(_env("e-1", count=9, reason="OOMKilled")).restarted is False


def test_a_second_seed_replaces_the_held_fleet() -> None:
    # Every connect to the fleet stream seeds. An env deleted while the bot was away rode a
    # departure frame no subscriber was there to read, so the re-seed is the only thing that can
    # drop it: a seed that merged would keep it in the list a chat is showing for the life of the
    # process.
    fleet = FleetView()
    fleet.seed([_env("e-1"), _env("e-2")])
    fleet.seed([_env("e-1")])
    assert [e.env_id for e in fleet.environments()] == ["e-1"]
    assert fleet.environment("e-2") is None
    # and what it held about it went too: a later sighting of that id is a first sighting
    assert fleet.observe(_env("e-2", count=9, reason="OOMKilled")).restarted is False


def test_a_seed_retains_an_env_the_fetch_could_not_project() -> None:
    # An unprojectable env is present with its projection faulted, so the fetch carries no state
    # for it: it survives the replacement exactly as the bot holds it. Dropping it would take its
    # row out of every chat's list and make its next frame read as an arrival.
    fleet = FleetView()
    fleet.seed([_env("e-1"), _env("e-2", status=EnvStatus.error)])
    fleet.seed([_env("e-1")], retain={"e-2"})
    assert fleet.environment("e-2").status == EnvStatus.error
    assert {e.env_id for e in fleet.environments()} == {"e-1", "e-2"}
    # held, not first-sighted: the next frame at that status alerts nothing
    assert fleet.observe(_env("e-2", status=EnvStatus.error)) == _NOTHING


def test_a_retained_env_keeps_the_restart_it_already_announced() -> None:
    # The restart baseline rides with the env: it advances only when a restart is announced, so a
    # seed that recomputed it from the held env would re-announce a restart the operator was told
    # about before the fault.
    fleet = FleetView()
    fleet.seed([_env(count=2, reason="OOMKilled", exit_code=137)])
    assert fleet.observe(_env(count=3, reason="OOMKilled", exit_code=137)).restarted is True
    fleet.observe(_env(status=EnvStatus.stopped, pod=False))  # the pod facts leave the held env
    fleet.seed([], retain={"e-1"})
    assert fleet.observe(_env(count=3, reason="OOMKilled", exit_code=137)).restarted is False


def test_a_seed_does_not_adopt_a_retained_env_it_was_not_holding() -> None:
    # There is nothing to retain: an unprojectable env the bot never held is skipped, not conjured
    # into the fleet from its id alone.
    fleet = FleetView()
    fleet.seed([_env("e-1")], retain={"e-9"})
    assert [e.env_id for e in fleet.environments()] == ["e-1"]
    assert fleet.environment("e-9") is None


def test_the_held_fleet_is_the_latest_state_of_every_env() -> None:
    fleet = FleetView()
    fleet.seed([_env("e-1", status=EnvStatus.running)])
    fleet.observe(_env("e-1", status=EnvStatus.stopped, pod=False))
    fleet.observe(_env("e-2", status=EnvStatus.provisioning))
    held = {e.env_id: e.status for e in fleet.environments()}
    assert held == {"e-1": EnvStatus.stopped, "e-2": EnvStatus.provisioning}
