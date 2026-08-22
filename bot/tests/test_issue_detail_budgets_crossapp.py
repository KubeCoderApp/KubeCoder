"""Every ``EnvIssue.detail`` the controller can write, measured against the budget the bot
renders it under.

Hosted in the bot for the same reason CN-08's surface-① drift test is: the controller cannot read
the bot's budgets (``controller/pyproject.toml`` declares no dependency on the bot), while the
bot's dev group declares ``kubecoder-controller`` — so this is the only place the REAL producer
prose and the REAL renderer meet. A controller-side test could restate the numbers and nothing
more, which is what leaves a producer's prose free to outgrow them.

What the two budgets guarantee is different, so each gets its own measurement:

* :data:`render._ISSUE_DETAIL_BUDGET` (400) — every producer's worst case renders **whole**, with
  no elision at all. For a producer whose variable part is unbounded (a joined command list, a
  refusal, a list of repo names) "worst case" is its fixed prose, and what is pinned is the
  headroom that prose leaves the variable part.
* :data:`render._STATUS_REASON_BUDGET` (200) — a stored ``error``'s detail is promoted onto the
  header rider (``store._curated_status_reason``), where nothing keeps a 400-char detail whole.
  What must survive there is the **closing sentence**: the control the operator reaches for.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kubecoder_bot import render
from kubecoder_bot.render import esc
from kubecoder_controller import (
    departure,
    environment_service,
    metadata,
    store,
    stuck_env,
    tunnel_reservations,
    upgrade_roll,
)
from kubecoder_controller.errors import CAUSE_CAP

# The widest text ``errors.cause_text`` can hand a producer: it cuts at CAUSE_CAP and appends an
# ellipsis to the cut, so a capped cause costs CAUSE_CAP + 1 rendered chars, not CAUSE_CAP.
CAPPED_CAUSE = "c" * CAUSE_CAP + "…"

# The deployment default for the one warning that interpolates a count (``config.max_tunnels``).
MAX_TUNNELS = 10

# Every recorded producer takes a timestamp; none of them renders it into the detail.
_T = datetime(2026, 8, 22, 12, 0, tzinfo=UTC)

# How many ``EnvIssue(...)`` each controller module builds. A producer added without a case below
# would leave its prose unmeasured and this file still green, so the sites are counted, per module,
# against what this list covers. Several sites carry more than one detail (one per branch), which
# is why the counts are declared rather than derived from ``DETAIL_CASES``.
_CONSTRUCTION_SITES = {
    "departure.py": 4,
    "environment_service.py": 3,
    "metadata.py": 1,
    "store.py": 9,
    "stuck_env.py": 2,
    "tunnel_reservations.py": 1,
    "upgrade_roll.py": 2,
}


@dataclass(frozen=True)
class DetailCase:
    """One ``EnvIssue.detail`` construction site, at its worst case.

    ``headroom`` is the rendered chars the site's fixed prose must leave inside
    ``_ISSUE_DETAIL_BUDGET`` for a variable part this codebase caps nowhere — the only three such
    producers. Every other site's ``detail`` is the whole worst case, so its headroom is 0.
    """

    site: str
    detail: str
    headroom: int = 0
    promoted: bool = False  # a stored `error`, so `_curated_status_reason` puts it on the rider


DETAIL_CASES: list[DetailCase] = [
    # --- store.py: the nine live producers of `_assemble_issues` ------------------------
    *(
        DetailCase(f"store._WEDGED_POD_DETAILS[{reason}]", detail)
        for reason, detail in store._WEDGED_POD_DETAILS.items()
    ),
    DetailCase("store._CRASH_LOOP_DETAIL", store._CRASH_LOOP_DETAIL),
    DetailCase("store._FAILED_POD_DETAIL", store._FAILED_POD_DETAIL),
    DetailCase("store._FAILED_POD_DETAIL_NAMED", store._FAILED_POD_DETAIL_NAMED),
    DetailCase("store._recovery_mode_detail", store._recovery_mode_detail(""), headroom=93),
    DetailCase("store._BROKEN_MANIFEST_DETAIL", store._BROKEN_MANIFEST_DETAIL),
    DetailCase("store._IMAGE_BUILDER_UNAVAILABLE_DETAIL", store._IMAGE_BUILDER_UNAVAILABLE_DETAIL),
    DetailCase("store._STALE_WORKER_DETAIL", store._STALE_WORKER_DETAIL),
    DetailCase("store._setup_failed_detail", store._setup_failed_detail([]), headroom=225),
    DetailCase("store._dead_weight_detail", store._dead_weight_detail(""), headroom=326),
    # --- departure.py: the four recorded pod-departure errors ---------------------------
    DetailCase("departure.departure_error", departure.departure_error(_T).detail, promoted=True),
    DetailCase(
        "departure.failed_pod_error(evicted)",
        departure.failed_pod_error(departure._EVICTED, None, _T).detail,
        promoted=True,
    ),
    DetailCase(
        "departure.failed_pod_error(named cause)",
        departure.failed_pod_error(None, "OOMKilled", _T).detail,
        promoted=True,
    ),
    DetailCase(
        "departure.failed_pod_error(no cause)",
        departure.failed_pod_error(None, None, _T).detail,
        promoted=True,
    ),
    # --- environment_service.py: the three recorder sites, at the prose their callers pass
    DetailCase(
        "environment_service._restart_refused_detail",
        environment_service._restart_refused_detail(CAPPED_CAUSE),
        promoted=True,
    ),
    DetailCase(
        "environment_service._STATE_CHOWN_WARNING", environment_service._STATE_CHOWN_WARNING[1]
    ),
    DetailCase(
        "environment_service._WORK_CHOWN_WARNING", environment_service._WORK_CHOWN_WARNING[1]
    ),
    DetailCase(
        "environment_service._BRING_UP_FAILED_DETAIL",
        environment_service._BRING_UP_FAILED_DETAIL,
        promoted=True,
    ),
    DetailCase(
        "environment_service._TEARDOWN_FAILED_DETAIL",
        environment_service._TEARDOWN_FAILED_DETAIL,
        promoted=True,
    ),
    # --- the remaining three modules ----------------------------------------------------
    DetailCase(
        "tunnel_reservations._no_tunnel_slot_detail",
        tunnel_reservations._no_tunnel_slot_detail(MAX_TUNNELS),
    ),
    DetailCase("metadata._QUARANTINE_DETAIL", metadata._QUARANTINE_DETAIL, promoted=True),
    DetailCase("stuck_env._no_pod_error", stuck_env._no_pod_error(_T).detail, promoted=True),
    DetailCase(
        "stuck_env._bring_back_failed_error",
        stuck_env._bring_back_failed_error(CAPPED_CAUSE, _T).detail,
        promoted=True,
    ),
    DetailCase(
        "upgrade_roll._start_refused_error",
        upgrade_roll._start_refused_error(CAPPED_CAUSE, _T).detail,
        promoted=True,
    ),
    DetailCase(
        "upgrade_roll._undeletable_pod_error",
        upgrade_roll._undeletable_pod_error(CAPPED_CAUSE, _T).detail,
        promoted=True,
    ),
]


@pytest.mark.parametrize("case", DETAIL_CASES, ids=lambda c: c.site)
def test_every_issue_detail_renders_whole_on_the_env_card(case: DetailCase) -> None:
    # The real renderer at the real budget: `_clamp_escaped` returns the escaped value UNCHANGED
    # exactly when it fits, so equality here is "nothing was elided" — a producer whose prose grows
    # past 400 fails on its own id, naming itself. The headroom check is what keeps a case with an
    # unbounded variable part from passing vacuously: the fixed prose alone must leave the room the
    # producer's docstring promises the refusal / the commands / the repo names.
    rendered = render._clamp_escaped(case.detail, render._ISSUE_DETAIL_BUDGET, keep="both")
    assert rendered == esc(case.detail)
    assert render._ISSUE_DETAIL_BUDGET - len(rendered) >= case.headroom


@pytest.mark.parametrize("case", [c for c in DETAIL_CASES if c.promoted], ids=lambda c: c.site)
def test_every_promoted_detail_keeps_its_closing_sentence_on_the_rider(case: DetailCase) -> None:
    # A stored `error`'s detail is the env's `status_reason` too, and that rider's budget is 200 —
    # half what the card's entry gets, and less than several of these details run to. The two-ended
    # cut is what keeps the closing sentence there; this pins that the sentence each producer
    # actually closes on fits the share that cut gives the tail.
    closing = case.detail.rstrip().rsplit(". ", 1)[-1]
    rendered = render._clamp_escaped(case.detail, render._STATUS_REASON_BUDGET, keep="both")
    assert rendered.endswith(esc(closing))


def test_the_recovery_refusals_the_controller_really_writes_render_whole() -> None:
    # The headroom above is a number; these are the values it exists for — a reserved-name refusal
    # whose quotes each expand 6x, a pydantic per-field message and a catalog-key miss, the shapes
    # `meta.recovery_refusal` carries in practice. All render whole, which is what the 93 buy.
    for refusal in (
        "manifest failed validation: tools[0].name: 'dev' is reserved",
        "1 validation error for Manifest\nservices.0: Input should be a valid string",
        "profile 'ml' is not in the catalog",
    ):
        detail = store._recovery_mode_detail(refusal)
        assert render._clamp_escaped(detail, render._ISSUE_DETAIL_BUDGET, keep="both") == esc(
            detail
        )


def test_every_env_issue_construction_site_is_measured() -> None:
    # The guard against the drift this whole module exists to stop: a producer added to the
    # controller with no case above would leave its prose unmeasured and this file still green.
    # Counted off the syntax tree, so a construction inside a comment or a docstring cannot pad it.
    package = Path(store.__file__).parent
    found: dict[str, int] = {}
    for path in sorted(package.glob("*.py")):
        count = sum(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "EnvIssue"
            for node in ast.walk(ast.parse(path.read_text()))
        )
        if count:
            found[path.name] = count
    assert found == _CONSTRUCTION_SITES
