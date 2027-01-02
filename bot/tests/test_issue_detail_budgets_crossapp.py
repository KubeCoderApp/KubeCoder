"""Every ``EnvIssue.detail`` the controller can write, measured against the budget the bot
renders it under.

Hosted in the bot for the same reason CN-08's surface-① drift test is: the controller cannot read
the bot's budgets (``controller/pyproject.toml`` declares no dependency on the bot), while the
bot's dev group declares ``kubecoder-controller`` — so this is the only place the REAL producer
prose and the REAL renderer meet. A controller-side test could restate the numbers and nothing
more, which is what leaves a producer's prose free to outgrow them.

What the two budgets guarantee is different, so each gets its own measurement:

* :data:`render._ISSUE_DETAIL_BUDGET` (400) — every producer renders **whole**, with no elision at
  all, at the worst case modelled here: a variable part at its cap, and a capped cause of PLAIN
  text (:data:`CAPPED_CAUSE`). That is not the true worst case for the four producers that
  interpolate a cause — ``errors.cause_text`` cuts at ``CAUSE_CAP`` in RAW characters where this
  budget counts RENDERED ones, so a quote-dense cause escapes past the cap and pushes two of them
  over 400 (measured in ``upgrade_roll._start_refused_error``'s docstring). What reaches the
  operator then is what the overrun measurement pins below. For a producer whose variable part is
  unbounded (a joined command list, a refusal, a list of repo names, a list of tool names) "worst
  case" is its fixed prose, and what is pinned is the headroom that prose leaves the variable part
  — plus, past that headroom, that the two-ended cut still puts the **lead and the remedy** on the
  card and takes the middle.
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
from kubecoder_controller.live import ContainerTermination

# A capped cause of PLAIN text: ``errors.cause_text`` cuts at CAUSE_CAP and appends an ellipsis to
# the cut, so this costs CAUSE_CAP + 1 rendered chars, not CAUSE_CAP. It cuts in RAW characters
# though, where the budgets below count rendered ones — a cause dense in ``<``/``&``/quotes renders
# wider than anything here models, and the details carrying one take the two-ended cut instead.
CAPPED_CAUSE = "c" * CAUSE_CAP + "…"

# What the pod reports for a container the kernel killed at its memory limit.
_OUT_OF_MEMORY = ContainerTermination("OOMKilled", 137, None)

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
    "store.py": 20,
    "stuck_env.py": 2,
    "tunnel_reservations.py": 1,
    "upgrade_roll.py": 2,
}


@dataclass(frozen=True)
class DetailCase:
    """One ``EnvIssue.detail`` construction site, at its worst case.

    ``headroom`` is the rendered chars the site's fixed prose must leave inside
    ``_ISSUE_DETAIL_BUDGET`` for a variable part this codebase caps nowhere — the only four such
    producers. Every other site's ``detail`` is the whole worst case, so its headroom is 0.

    ``closing`` is the sentence a promoted detail must still end on after the rider's cut, spelled
    out here for the reason :class:`OverrunCase` spells its remedy out: derived off ``detail``, the
    expectation would follow a producer that reworded its instruction out of the last sentence and
    pass while the rider elided the instruction.
    """

    site: str
    detail: str
    headroom: int = 0
    promoted: bool = False  # a stored `error`, so `_curated_status_reason` puts it on the rider
    closing: str = ""  # required of a promoted site: the sentence the 200-char rider must keep


DETAIL_CASES: list[DetailCase] = [
    # --- store.py: the live producers of `_assemble_issues` ----------------------------
    *(
        DetailCase(f"store._WEDGED_POD_DETAILS[{reason}]", detail)
        for reason, detail in store._WEDGED_POD_DETAILS.items()
    ),
    *(
        DetailCase(f"store._CRASH_LOOP_DETAILS[{kind}]", detail)
        for kind, detail in store._CRASH_LOOP_DETAILS.items()
    ),
    DetailCase("store._FAILED_POD_DETAIL", store._FAILED_POD_DETAIL),
    DetailCase("store._FAILED_POD_DETAIL_NAMED", store._FAILED_POD_DETAIL_NAMED),
    DetailCase("store._recovery_mode_detail", store._recovery_mode_detail(""), headroom=93),
    DetailCase("store._BROKEN_MANIFEST_DETAIL", store._BROKEN_MANIFEST_DETAIL),
    DetailCase("store._IMAGE_BUILDER_UNAVAILABLE_DETAIL", store._IMAGE_BUILDER_UNAVAILABLE_DETAIL),
    DetailCase("store._FLEET_ADMIN_UNAVAILABLE_DETAIL", store._FLEET_ADMIN_UNAVAILABLE_DETAIL),
    DetailCase("store._STALE_WORKER_DETAIL", store._STALE_WORKER_DETAIL),
    DetailCase("store._NO_ADDRESS_DETAIL", store._NO_ADDRESS_DETAIL),
    DetailCase("store._setup_failed_detail", store._setup_failed_detail([]), headroom=135),
    DetailCase("store._tool_restarted_detail", store._tool_restarted_detail([]), headroom=230),
    # The out-of-memory regime closes on a longer instruction, and only a restarted tool selects
    # it: one tool is its smallest detail, and the headroom is what that leaves a second one.
    DetailCase(
        "store._tool_restarted_detail[out of memory]",
        store._tool_restarted_detail(
            [store._RestartedTool("playwright", False, _OUT_OF_MEMORY, "16Gi")]
        ),
        headroom=80,
    ),
    DetailCase("store._SSHD_DOWN_DETAIL", store._SSHD_DOWN_DETAIL),
    DetailCase("store._SSHD_NO_IDENTITY_DETAIL", store._SSHD_NO_IDENTITY_DETAIL),
    DetailCase("store._SSHD_NO_CERT_DETAIL", store._SSHD_NO_CERT_DETAIL),
    DetailCase("store._SSHD_STALE_CERT_DETAIL", store._SSHD_STALE_CERT_DETAIL),
    DetailCase("store._EDITOR_DOWN_DETAIL", store._EDITOR_DOWN_DETAIL),
    DetailCase("store._HTTPS_PUBLIC_ADDRESS_DETAIL", store._HTTPS_PUBLIC_ADDRESS_DETAIL),
    DetailCase("store._HTTPS_NO_CERT_DETAIL", store._HTTPS_NO_CERT_DETAIL),
    DetailCase("store._HTTPS_STALE_CERT_DETAIL", store._HTTPS_STALE_CERT_DETAIL),
    DetailCase("store._dead_weight_detail", store._dead_weight_detail(""), headroom=326),
    # --- departure.py: the four recorded pod-departure errors ---------------------------
    DetailCase(
        "departure.departure_error",
        departure.departure_error(_T).detail,
        promoted=True,
        closing=(
            "The environment is down and will not come back on its own; Start it to bring it "
            "back up."
        ),
    ),
    DetailCase(
        "departure.failed_pod_error(evicted)",
        departure.failed_pod_error(departure._EVICTED, None, _T).detail,
        promoted=True,
        closing=(
            "The pod is dead and nothing will restart it; Start the environment to bring it "
            "back up."
        ),
    ),
    DetailCase(
        "departure.failed_pod_error(named cause)",
        departure.failed_pod_error(None, "OOMKilled", _T).detail,
        promoted=True,
        closing=(
            "The environment is down and will not come back on its own; Start it to bring it "
            "back up."
        ),
    ),
    DetailCase(
        "departure.failed_pod_error(no cause)",
        departure.failed_pod_error(None, None, _T).detail,
        promoted=True,
        closing=(
            "The environment is down and will not come back on its own; Start it to bring it "
            "back up."
        ),
    ),
    # --- environment_service.py: the three recorder sites, at the prose their callers pass
    DetailCase(
        "environment_service._restart_refused_detail",
        environment_service._restart_refused_detail(CAPPED_CAUSE),
        promoted=True,
        closing=(
            "The environment is down and will not come back on its own; Start it once the cause "
            "is cleared."
        ),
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
        closing="What failed is internal to KubeCoder, and its own log holds the particulars.",
    ),
    DetailCase(
        "environment_service._TEARDOWN_FAILED_DETAIL",
        environment_service._TEARDOWN_FAILED_DETAIL,
        promoted=True,
        closing="What failed is internal to KubeCoder, and its own log holds the particulars.",
    ),
    # --- the remaining three modules ----------------------------------------------------
    DetailCase(
        "tunnel_reservations._no_tunnel_slot_detail",
        tunnel_reservations._no_tunnel_slot_detail(MAX_TUNNELS),
    ),
    DetailCase(
        "metadata._QUARANTINE_DETAIL",
        metadata._QUARANTINE_DETAIL,
        promoted=True,
        closing="Repair it on the share, or delete the environment.",
    ),
    DetailCase(
        "stuck_env._no_pod_error",
        stuck_env._no_pod_error(_T).detail,
        promoted=True,
        closing="Retry to bring the environment back up.",
    ),
    DetailCase(
        "stuck_env._bring_back_failed_error",
        stuck_env._bring_back_failed_error(CAPPED_CAUSE, _T).detail,
        promoted=True,
        closing="Start the environment once the cause is cleared.",
    ),
    # Each at both reasons the roll has, since the reason is part of the sentence.
    *(
        DetailCase(
            f"upgrade_roll._start_refused_error[{reason.title}]",
            upgrade_roll._start_refused_error(reason, CAPPED_CAUSE, _T).detail,
            promoted=True,
            closing=(
                "The environment is down and will not come back on its own; Start it once the "
                "cause is cleared."
            ),
        )
        for reason in (upgrade_roll.NEW_VERSION, upgrade_roll.CHANGED_SECRET)
    ),
    *(
        DetailCase(
            f"upgrade_roll._undeletable_pod_error[{reason.title}]",
            upgrade_roll._undeletable_pod_error(reason, CAPPED_CAUSE, _T).detail,
            promoted=True,
            closing=(
                "Kill the environment and then Start it: a plain Start cannot replace a pod that "
                "is still there."
            ),
        )
        for reason in (upgrade_roll.NEW_VERSION, upgrade_roll.CHANGED_SECRET)
    ),
]


@dataclass(frozen=True)
class OverrunCase:
    """One of the unbounded producers, entered with a variable part that overruns the budget.

    ``lead`` and ``remedy`` are spelled out here rather than sliced off ``detail``: the failure this
    guards against is a producer moving its instruction out of the closing sentence, and an
    expectation derived from the value under test moves with it.
    """

    site: str
    detail: str
    lead: str
    remedy: str


# Variable parts at the size their own callers really reach: a D208 multi-fault catalog refusal
# (`podcomposer.validate_catalog_names` joins every miss into one message), a config's expanded
# `packages:` + `setup:` steps, the repo set an env dropped from its config, and the whole `tools:`
# block of a fat env — node pressure OOM-kills sidecars together, so the restarted set is the
# declared set.
_MULTI_FAULT_REFUSAL = (
    "profile 'ml' is not in the catalog; service 'postgres' is not in the catalog; "
    "service 'redis' needs the catalog key 'redis/password', which the catalog does not hold; "
    "toolchain 'cuda' is not in the catalog; secret DATABASE_URL names the catalog key "
    "'postgres/url', which the catalog does not hold"
)
_FAILED_SETUP_COMMANDS = [
    "apt-get install -y build-essential libpq-dev libssl-dev pkg-config",
    "curl -fsSL https://deb.nodesource.com/setup_22.x | bash -",
    "npm ci --prefix vscode-extension",
    "uv sync --all-packages --frozen",
    "go build ./... && go test ./worker/...",
]
_DEAD_WEIGHT_REPOS = ", ".join(
    f"pvginkel/{name}"
    for name in (
        "KubeCoder",
        "HelmCharts",
        "DockerImages",
        "Ansible",
        "AIWorkflow",
        "KubeCoderSpecs",
        "KubeCoderTestRepo",
        "ElectronicsInventory",
        "ZigbeeControl",
        "DHCPApp",
        "HomeAssistantConfig",
        "SmartMeter",
        "NetworkTools",
        "PhotoIndex",
        "ZWaveGateway",
        "GrafanaDashboards",
        "MediaLibrary",
    )
)

_RESTARTED_TOOL_NAMES = (
    "python",
    "go",
    "node",
    "iac",
    "dotnet",
    "rust-nightly",
    "java-graalvm",
    "playwright",
    "esp-idf",
    "cuda-toolkit",
    "android-sdk",
    "flutter",
    "postgres-client",
    "playwright-firefox",
    "matlab-runtime",
    "verilator",
)
# The same fat env twice: every tool crashed, and every tool killed at its memory limit — catalog
# selectors and inline tools alternating, which selects the instruction that covers both.
_CRASHED_TOOLS = [
    store._RestartedTool(name, True, ContainerTermination("Error", 1, None), "2Gi")
    for name in _RESTARTED_TOOL_NAMES
]
_OUT_OF_MEMORY_TOOLS = [
    store._RestartedTool(name, index % 2 == 0, _OUT_OF_MEMORY, "2Gi")
    for index, name in enumerate(_RESTARTED_TOOL_NAMES)
]

OVERRUN_CASES: list[OverrunCase] = [
    OverrunCase(
        "store._recovery_mode_detail",
        store._recovery_mode_detail(_MULTI_FAULT_REFUSAL),
        lead="KubeCoder refused this environment's configuration, so it is in recovery mode",
        remedy=(
            "Fix that in .kubecoder/config.yaml or in the catalog, then restart the environment "
            "(or stop and start it again) to leave recovery mode."
        ),
    ),
    OverrunCase(
        "store._setup_failed_detail",
        store._setup_failed_detail(_FAILED_SETUP_COMMANDS),
        lead="These setup commands failed:",
        remedy=(
            "Fix the file the failing command lives in — .kubecoder/config.yaml, or that "
            "checkout's .kubecoder/project.yaml — then restart the environment to run setup again."
        ),
    ),
    OverrunCase(
        "store._dead_weight_detail",
        store._dead_weight_detail(_DEAD_WEIGHT_REPOS),
        lead="Left over and no longer used:",
        remedy="Cleaning up this environment removes them.",
    ),
    OverrunCase(
        "store._tool_restarted_detail",
        store._tool_restarted_detail(_CRASHED_TOOLS),
        lead="Restarted since the pod started:",
        remedy="Restart the environment to run setup again.",
    ),
    OverrunCase(
        "store._tool_restarted_detail[out of memory]",
        store._tool_restarted_detail(_OUT_OF_MEMORY_TOOLS),
        lead="Restarted since the pod started:",
        remedy=(
            "For each tool that ran out of memory, raise resources.limits.memory on its entry "
            "under tools: in .kubecoder/config.yaml, then restart the environment, which also "
            "runs setup again."
        ),
    ),
]


@pytest.mark.parametrize("case", DETAIL_CASES, ids=lambda c: c.site)
def test_every_issue_detail_renders_whole_on_the_env_card(case: DetailCase) -> None:
    # The real renderer at the real budget: `_clamp_escaped` returns the escaped value UNCHANGED
    # exactly when it fits, so equality here is "nothing was elided" — a producer whose prose grows
    # past 400 fails on its own id, naming itself. The headroom check is what keeps a case with an
    # unbounded variable part from passing vacuously: the fixed prose alone must leave room for the
    # refusal / the commands / the repo names, in the amount its `DetailCase.headroom` names.
    rendered = render._clamp_escaped(case.detail, render._ISSUE_DETAIL_BUDGET, keep="both")
    assert rendered == esc(case.detail)
    assert render._ISSUE_DETAIL_BUDGET - len(rendered) >= case.headroom


@pytest.mark.parametrize("case", [c for c in DETAIL_CASES if c.promoted], ids=lambda c: c.site)
def test_every_promoted_detail_keeps_its_closing_sentence_on_the_rider(case: DetailCase) -> None:
    # A stored `error`'s detail is the env's `status_reason` too, and that rider's budget is 200 —
    # half what the card's entry gets, and less than several of these details run to. The two-ended
    # cut is what keeps the closing sentence there; this pins that the sentence each producer
    # actually closes on fits the share that cut gives the tail.
    assert case.detail.rstrip().endswith(case.closing)  # the producer still closes on it
    rendered = render._clamp_escaped(case.detail, render._STATUS_REASON_BUDGET, keep="both")
    assert rendered.endswith(esc(case.closing))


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


@pytest.mark.parametrize("case", OVERRUN_CASES, ids=lambda c: c.site)
def test_an_overrunning_detail_still_delivers_its_lead_and_its_remedy(case: OverrunCase) -> None:
    # The other three tests all measure a detail that FITS. This is the regime the slice exists for:
    # a variable part past the headroom above, where something has to give. What must reach the
    # operator is the lead (which fault) and the remedy (what to do); what may go is the middle.
    assert len(esc(case.detail)) > render._ISSUE_DETAIL_BUDGET, "the case no longer overruns"
    rendered = render._clamp_escaped(case.detail, render._ISSUE_DETAIL_BUDGET, keep="both")
    assert len(rendered) <= render._ISSUE_DETAIL_BUDGET
    assert rendered.startswith(esc(case.lead))
    assert rendered.endswith(esc(case.remedy))
    middle = rendered[len(esc(case.lead)) : len(rendered) - len(esc(case.remedy))]
    assert "…" in middle


def test_every_unbounded_producer_is_measured_past_its_headroom() -> None:
    # The two lists name the same producers and nothing above says so. A non-zero `headroom`
    # is this file's marker for a variable part nothing caps, and that is exactly the producer whose
    # clamped regime `OVERRUN_CASES` pins — a fifth one added with a headroom and no overrun case
    # would leave that regime unmeasured for it while this file stayed green.
    assert {c.site for c in DETAIL_CASES if c.headroom} == {c.site for c in OVERRUN_CASES}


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
