"""DeadWeightDetector — detect + report the dead-weight repo copies the shared-repo model can
leave on disk (slice 058, D122).

Two kinds (contracts ``DeadWeightKind``):

- **shadowed** (per-env): a per-env checkout still at ``<slug>/envs/<hash>/work/<path>`` for a repo
  the env now marks ``shared`` (hidden under the ``/work/<path>`` overmount in the running pod).
  Never reported for an env in ``recovery`` mode — see :meth:`DeadWeightDetector._detect`.
- **orphaned** (project-wide): a shared clone still at ``<slug>/repos/<repo-slug>`` that **no** env
  of the project marks ``shared``.

Neither is auto-deleted — the report drives the bot's Delete offer + the EP-01 cleanup action, and
EP-01 is the only deletion path (CT-13).

**Fail-safe shared-union (M1).** :meth:`build_index` computes the project's shared-repo union ONCE
per request. A sibling env's manifest can be transiently unreadable — most acutely a sibling
mid-``reset``, whose ``work/`` (incl. its ``.kubecoder/config.yaml``) is wiped over a multi-second
window. If that narrowed the union, a clone the sibling STILL shares would be reported orphaned and
become EP-01-deletable → data loss. So any unreadable/invalid/absent sibling manifest sets that
project's ``complete = False``, which SUPPRESSES all orphaned detection (and, via EP-01's re-detect,
all orphaned deletion) for the project — a read failure can only ever KEEP a clone, never delete
one. ``complete`` starts True and only ever flips False. Shadowed (per-env) is unaffected.

**Per-env fault isolation (Q5).** :meth:`detect` is wrapped so any failure degrades THIS reporting
env's list to ``[]`` (never blanks/crashes the whole snapshot/list) — separate from and additional
to the union-completeness flag above.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from kubecoder_contracts import DeadWeightCopy, DeadWeightKind, EnvMode

from . import naming
from .gitclient import parse_github_repo, repo_slug
from .manifest_reader import is_primary_checkout_dir, load_manifest_or_none
from .metadata import EnvMetadata, MetadataStore
from .storage import StorageManager

logger = logging.getLogger(__name__)


@dataclass
class ProjectShare:
    """One project's shared-repo union (M1): the shared clones every env of the project declares,
    plus a completeness flag. ``shared`` maps ``repo_slug -> url``; ``complete`` is False iff ANY
    env of the project has an unreadable/invalid/absent (or unparseable-url) manifest, or is in
    ``recovery`` mode — which suppresses orphaned detection for the whole project."""

    shared: dict[str, str] = field(default_factory=dict)
    complete: bool = True


class DeadWeightDetector:
    def __init__(
        self, metadata_store: MetadataStore, storage: StorageManager, clone_host: str
    ) -> None:
        self._meta = metadata_store
        self._storage = storage
        # The deployment's ``github.cloneHost``: the detector reads shared urls straight off disk,
        # so it derives their slug and ``owner/Name`` against the same host the composer and the
        # clone path do — otherwise a deployment's own shared clone reads as an unparseable url.
        self._clone_host = clone_host

    def build_index(self, env_ids: list[str]) -> dict[str, ProjectShare]:
        """The per-project shared-union over ``env_ids`` (computed ONCE per request, Q5). Groups by
        slug; for each env reads its manifest and unions each ``shared`` extra's
        ``repo_slug -> url`` into that slug's set. Anything that leaves an env's shared set unknown
        — missing meta, an unreadable/invalid/absent manifest, an unparseable shared url, or a
        sibling in ``recovery`` mode whose file is void as evidence — sets that slug's
        ``complete = False`` (M1 fail-safe) and NEVER narrows ``shared``."""
        index: dict[str, ProjectShare] = {}
        for env_id in env_ids:
            slug, _hash = naming.split_env_id(env_id)
            share = index.setdefault(slug, ProjectShare())
            meta = self._meta.read(env_id)
            # A RECOVERY env's config.yaml is void as evidence (D205): its pod was composed from
            # the constant floor, so the file describes nothing that is mounted and cannot say
            # which repos this env still shares. Reading it anyway would put a shared clone's fate
            # on a declaration nothing applied — so it is treated exactly like an unreadable
            # sibling and widens the uncertainty instead.
            manifest = (
                load_manifest_or_none(self._storage.work_dir(env_id), meta.repo)
                if meta is not None and meta.mode is EnvMode.normal
                else None
            )
            if manifest is None:
                share.complete = False  # unreadable/invalid/absent sibling → widen uncertainty
                continue
            for extra in manifest.repos:
                if not extra.shared:
                    continue
                try:
                    share.shared[repo_slug(extra.url, self._clone_host)] = extra.url
                except ValueError:
                    # An unparseable shared url on disk: mark the union incomplete rather than
                    # silently drop a repo that may still be shared (fail safe).
                    share.complete = False
        return index

    def detect(
        self,
        env_id: str,
        meta: EnvMetadata,
        index: dict[str, ProjectShare],
    ) -> list[DeadWeightCopy]:
        """This env's dead-weight copies, fault-isolated (Q5): any failure degrades to ``[]``.

        ``meta`` supplies the env's create reference — which locates both the on-disk manifest this
        reads and the primary checkout's directory, the one location that is never dead weight —
        and its declared mode (see :meth:`_detect` for both). The detection is otherwise off disk
        (the env's ``work/`` + the project ``repos/``)."""
        try:
            return self._detect(env_id, meta, index)
        except Exception:  # noqa: BLE001 — Q5: one env's failure degrades only its own list
            logger.warning("dead-weight detection failed for env %s; reporting none", env_id)
            return []

    def _detect(
        self,
        env_id: str,
        meta: EnvMetadata,
        index: dict[str, ProjectShare],
    ) -> list[DeadWeightCopy]:
        copies: list[DeadWeightCopy] = []
        slug, _hash = naming.split_env_id(env_id)
        # A slug absent from the index (should not happen — the index is built over this env's
        # project) is treated as incomplete: no orphaned reported (fail safe).
        share = index.get(slug) or ProjectShare(complete=False)

        # shadowed (per-env): a leftover work/<path>/.git for a repo THIS env marks shared.
        #
        # Skipped entirely for an env in RECOVERY mode (D205), whose configuration was refused: its
        # pod is the constant floor, which declares no `repos`, so it carries no `/work/<path>`
        # overmount and nothing there is shadowing anything. The copy the refused file would name is
        # the live tree the agent is working in — reporting it offers that tree to the bot's Clean
        # up button, and EP-01 re-detects through here and deletes it. Keyed on the DURABLE mode, so
        # a merely stopped recovery env is skipped too rather than becoming deletable the moment its
        # pod goes away. The manifest is read HERE rather than handed in so that this gate is the
        # ONE place both callers — the projection and EP-01 — decide it.
        #
        # The primary repo's own checkout is NEVER dead weight, whatever the on-disk manifest says
        # (slice 130): it holds `.kubecoder/config.yaml`, so reporting it offers the env's defining
        # manifest to the bot's Delete / EP-01. The controller refuses a manifest whose extra path
        # collides with it, but this detector reads the manifest straight off disk — an operator who
        # edits `.kubecoder/config.yaml` in the pod and lists WITHOUT restarting (and every env
        # created before that guard shipped) reaches here past no admission seam at all.
        work_root = self._storage.work_dir(env_id)
        manifest = (
            load_manifest_or_none(work_root, meta.repo) if meta.mode is EnvMode.normal else None
        )
        if manifest is not None:
            for extra in manifest.repos:
                if is_primary_checkout_dir(extra.path, meta.repo):
                    continue
                if extra.shared and (work_root / extra.path / ".git").is_dir():
                    copies.append(
                        DeadWeightCopy(
                            kind=DeadWeightKind.shadowed,
                            repo=parse_github_repo(extra.url, self._clone_host),
                            location=extra.path,
                        )
                    )

        # orphaned (project-wide, gated on the M1 completeness flag): a repos/<repo-slug> clone no
        # env of the project marks shared. When the union is incomplete, NONE is reported.
        if share.complete:
            repos_root = self._storage.shared_repos_root(env_id)
            if repos_root.is_dir():
                for clone in sorted(repos_root.iterdir()):
                    if clone.is_dir() and clone.name not in share.shared:
                        copies.append(
                            DeadWeightCopy(
                                kind=DeadWeightKind.orphaned,
                                repo=clone.name,
                                location=clone.name,
                            )
                        )
        return copies
