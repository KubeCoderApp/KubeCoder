"""Status derivation — a *pure* function of the recorded desired op (metadata.json) and
the live pod (D046). Because it is pure, a controller restart or a missed/duplicate watch
event always re-derives the same ``status``; there is no stored status to drift.

Truth table (op × pod)::

    op=delete                          → deleting
    op=stop   , pod present            → stopping
    op=stop   , pod gone               → stopped
    op=create , errored                → error   (async bring-up failed; no pod to read)
    op=create , pod gone               → provisioning
    op=create , pod present, Failed    → error
    op=create , pod present, Ready     → running
    op=create , pod present, wedged    → error   (Pending, blocked on a terminal reason — live.py)
    op=create , pod present, not-ready → provisioning
    op=start  , … (as create, but the pending label is `starting`)

The ``provisioning``/``starting`` split mirrors the two creation paths in the API state
machine: the first build vs. a resume (D012). Sticky-running across an involuntary pod
restart is intentionally *not* modelled here (it would need stored history); a briefly
not-ready pod reads as provisioning/starting, which is accurate enough for the MVP.
"""

from __future__ import annotations

from kubecoder_contracts import EnvStatus

from .live import FAILED_PHASES, LivePod, wedged_reason
from .metadata import EnvOp


def derive_status(op: EnvOp, pod: LivePod | None, errored: bool = False) -> EnvStatus:
    if op == EnvOp.delete:
        return EnvStatus.deleting
    if op == EnvOp.stop:
        return EnvStatus.stopping if pod is not None else EnvStatus.stopped
    # A recorded bring-up failure wins over the (absent) pod — the pod was never created, so
    # there is no Failed phase to read; the env is held in `error` for inspection.
    if errored:
        return EnvStatus.error

    pending = EnvStatus.provisioning if op == EnvOp.create else EnvStatus.starting
    if pod is None:
        return pending
    # The failed-phase set lives in live.py (``FAILED_PHASES``), next to the pod extraction and the
    # one alive/terminating/failed predicate every other consumer resolves through — one source of
    # truth, so this table and that predicate cannot drift (slice 082).
    if pod.phase in FAILED_PHASES:
        return EnvStatus.error
    if pod.ready:
        return EnvStatus.running
    # A wedged-Pending pod — blocked on a reason that does not self-resolve without an operator fix
    # (the terminal-waiting set in live.py, next to ``FAILED_PHASES`` for the same no-drift reason)
    # — genuinely can't start, which is the D165 demarcation for `error`. ONE detection drives both
    # surfaces (slice 110): the store's fourth producer files the explaining entry from the same
    # predicate; this function still never reads the projected issues channel (circular — see
    # docs/state/status-derivation.md).
    if wedged_reason(pod) is not None:
        return EnvStatus.error
    return pending
