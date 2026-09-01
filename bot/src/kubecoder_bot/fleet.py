"""The fleet the bot holds, and what it decides an observed change means.

The controller pushes *state*, never words: it says what an environment is, and working out
whether that is a lifecycle moment the operator should hear about — and which word heads the
card — is the client's job, because only the client knows how many seats it is speaking to
(the ruling behind slice 182: user-facing decisions belong to the user-facing part of the system).
This module is that decision, kept apart from the rendering that acts on it.

One entry per env, seeded from ``GET /environments`` on every connect to the fleet stream and
advanced by every change the bot observes. It is all in memory and the bot stays diskless: an env
present at the seed is adopted **silently**, and a change the bot did not observe — one that landed
while it was restarting, or a status that flipped and reversed between two observations — is never
announced. That is the accepted consequence of deciding this at the client, not a defect.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass

from kubecoder_contracts import Environment, EnvStatus

# The word that heads the card when the bot watches an env ARRIVE at a status. The transient
# statuses (stopping/starting/deleting) are deliberately absent: an env passing through one is no
# lifecycle moment of its own, so the card heads with the env's own synthesized status word
# (``render._STATUS_WORD``) — as does any change carrying no delta the bot has a word for.
_ARRIVAL_WORD = {
    EnvStatus.provisioning: "Creating…",
    EnvStatus.running: "Ready",
    EnvStatus.stopped: "Stopped",
    EnvStatus.error: "Failed",
}

# The word an observed involuntary restart heads the card with. It takes precedence over the
# arrival word, so the one status flip that can coincide with a restart — running arrived at with
# the restart facts moving — still says what happened to the pod rather than that it is up.
RESTARTED_WORD = "Restarted"

# The arrival that broadcasts LOUD (BT-07): every other card render is silent.
FAILED_WORD = _ARRIVAL_WORD[EnvStatus.error]

# ``restart_count``, ``restart_reason``, ``restart_exit_code`` — the pod facts an involuntary
# restart moves, projected onto every ``Environment`` the controller pushes.
_RestartFacts = tuple[int, str | None, int | None]


def _restart_facts(env: Environment) -> _RestartFacts:
    pod = env.pod
    if pod is None:
        return (0, None, None)
    return (pod.restart_count, pod.restart_reason, pod.restart_exit_code)


@dataclass(frozen=True)
class Observation:
    """What one observed change means to the operator: the header word the card takes (``None``
    ⇒ the env's own synthesized status word), and the two standalone messages it fires."""

    header_word: str | None
    restarted: bool  # an involuntary restart the operator has not been told about yet
    cleanup_notice: bool  # arrived at running with a repo cleanup pending (D165)


class FleetView:
    """The state the bot last rendered per env, and what it decides a change to it means."""

    def __init__(self) -> None:
        self._envs: dict[str, Environment] = {}
        # Advanced ONLY when a restart is announced. That is what keeps a reason that flaps
        # without a further restart — the same count and reason arriving again after a clean
        # snapshot in between — from announcing twice.
        self._restarts: dict[str, _RestartFacts] = {}

    def seed(self, envs: Iterable[Environment], retain: Collection[str] = ()) -> None:
        """Adopt the fleet as it stands, REPLACING what was held. Silent by construction: nothing
        here is observed, so an env already failed, or already restarted, at startup announces
        nothing.

        Replacing rather than merging is what the reconnect needs: an env deleted while the bot was
        away rides no departure frame it can see, so a seed that only added would leave it standing
        in the list a chat is showing forever.

        ``retain`` is the fetch's ``unprojectable`` set — envs that are present but did not
        project, so the fetch carries no state for them. Each one the bot already holds survives the
        replacement exactly as it stands, restart facts included, so the read fault costs it neither
        its row nor an arrival word on its next frame; one the bot does not hold is nothing to
        retain, and is skipped rather than adopted."""
        held = {env_id: self._envs[env_id] for env_id in retain if env_id in self._envs}
        self._envs = {env.env_id: env for env in envs} | held
        self._restarts = {
            env_id: self._restarts[env_id] if env_id in held else _restart_facts(env)
            for env_id, env in self._envs.items()
        }

    def observe(self, env: Environment) -> Observation:
        """Fold one pushed projection into what the bot holds and say what it means.

        A first sighting is an env that showed up after the seed: its arrival announces like any
        other, while its restart facts are a baseline — the env's first observation can carry a
        count and a reason from before the bot ever saw it.
        """
        env_id = env.env_id
        previous = self._envs.get(env_id)
        self._envs[env_id] = env
        facts = _restart_facts(env)
        if previous is None:
            self._restarts[env_id] = facts
            restarted = False
        else:
            # A restart is running-only and reason-only: a stopped env carrying no pod, and a
            # re-created pod whose count is back at zero with nothing to report, are baselines.
            restarted = (
                env.status == EnvStatus.running
                and env.pod is not None
                and env.pod.restart_reason is not None
                and facts != self._restarts[env_id]
            )
            if restarted:
                self._restarts[env_id] = facts
        arrived = previous is None or previous.status != env.status
        word = _ARRIVAL_WORD.get(env.status) if arrived else None
        return Observation(
            header_word=RESTARTED_WORD if restarted else word,
            restarted=restarted,
            cleanup_notice=arrived and env.status == EnvStatus.running and env.cleanup_pending,
        )

    def forget(self, env_id: str) -> None:
        """Drop a deleted env: it is gone from the fleet the bot holds, so the list a chat is
        showing loses it too."""
        self._envs.pop(env_id, None)
        self._restarts.pop(env_id, None)

    def environment(self, env_id: str) -> Environment | None:
        """The env as the bot last held it, or ``None`` for one it never held. It is where the
        display name a frame does not carry comes from — the departure line's label and repo, and a
        notification's label."""
        return self._envs.get(env_id)

    def environments(self) -> list[Environment]:
        """The fleet as the bot holds it, for the env-list render. Unordered — ``render.env_list``
        orders rows by the label each row shows, never by the order it was handed them."""
        return list(self._envs.values())
