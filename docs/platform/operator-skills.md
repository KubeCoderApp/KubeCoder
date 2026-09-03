# Operator Agent Skills (D162)

Agent Skills reach an environment as **operator content in the shared `~/.claude` tier**
([shared-home.md](shared-home.md)), seeded exactly as `~/.claude.json` and the claude.ai credential
are: either hand-written at `~/.claude/skills/<name>/SKILL.md`, or installed from a Claude Code
**plugin marketplace** the operator keeps in a repo of their own. Claude Code's plugin state —
`~/.claude/plugins/`, holding the known marketplaces, the installed set and the cloned repos — is
shared-home content too, so a marketplace installed once is present in every env pod, at the same
posture as the credential beside it.

## KubeCoder ships no delivery seam

There is no controller config field, no chart value and no mount for skills, and none is needed. The
shared home already reaches every env pod; no overlay covers `~/.claude`; and what the worker writes
there is confined to its own hook scripts under `~/.claude/kubecoder/` and one flag merged into
`settings.json` — its hook registrations go to the container-local managed scope instead (D235,
[../../worker/docs/setup/claude-launch.md](../../worker/docs/setup/claude-launch.md)), so operator
content in that file is never displaced. The absence of a seam here is the design, not a gap.

This is the same test D137 applies to the Claude preamble, run the other way. The preamble is
**per-env** — it renders that env's GitHub level and the kubeconfig files granted to it — and a
shared file cannot be per-env, so it leaves the shared home. Skills are **deployment-wide** content
that should be byte-identical in every env, so the same test puts them in it.

## Why not a ConfigMap mount

The alternative is a controller config field naming an operator ConfigMap, mounted into every env
pod. It is rejected as **redundant** rather than wrong: it would project the same byte-identical
content to every env that the shared home already delivers — a second delivery path for content the
existing one carries. (It would not work as drawn either, since ConfigMap keys cannot contain `/`, so
a flat projection cannot produce the `skills/<name>/SKILL.md` directory the loader requires. That is
a fault in the mechanism, not the reason to reject the idea.)

What the ConfigMap would genuinely buy is knowingly forfeited: declarative Argo/Helm delivery, and
read-only protection against an in-pod Claude editing its own skills. Both lose for the same reason
they lose for `~/.claude.json` and the claude.ai credential — that is those files' posture too, by
deliberate operator choice. Version-controlled delivery, where it is wanted, is operator-side and
outside the product: a marketplace repo buys the review trail the ConfigMap promised without asking
KubeCoder for a seam. Hand-seeding keeps the other half of the trade — edit a description and the
next session sees it, with no `helm upgrade` and no pod restart. That matters because a skill's
description is what decides whether it is invoked at all.

## The skills are not KubeCoder's

They are what a *user* of KubeCoder writes for their own deployment, about their own environments,
and **no repo in this project holds them**. This deployment's happen to live in a marketplace repo
checked out next to this one; that repo is the operator's configuration, not a KubeCoder component.
If it were in scope the marketplace would be in this repo — which is exactly what it must not be.
