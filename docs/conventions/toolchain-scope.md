# Toolchain scope: document the mechanism, not the toolchains

A toolchain is **user configuration**. What an image contains — the tools in it and their versions —
belongs to **DockerImages**, which builds it. What a catalog entry claims about it — the `kc catalog`
blurb, the home overlays it declares, the ref and tag it runs — belongs to **HelmCharts**, which
carries the entry. KubeCoder runs whatever an entry names and enforces only the requirements the
manual's [`toolchains` reference](../../manual/docs/reference/controller-yaml.md#toolchains) states;
that page is the boundary put to the operator, and
[cross-repo-tasks.md](cross-repo-tasks.md#dockerimages-build-it-then-read-what-a-build-cannot-show)
names it as the authority for a phase that edits either sibling repo. This doc is the same boundary
put to whoever writes text here.

## KubeCoder documents the mechanism only (D217)

The rule binds two surfaces:

- **This repo's own prose** — every scope's `docs/`, and `manual/`. Nothing here asserts what a named
  toolchain image contains, which caches or overlays it declares, or which registry ref and tag it
  runs.
- **Shipped product surface** — text KubeCoder renders or prints into an environment whose
  configuration it cannot know: the eager per-env preamble the worker renders into *every*
  environment ([claude-md-template.md](../../worker/docs/setup/claude-md-template.md)) and the `kc`
  binary's own help, from which the manual's CLI reference is generated
  ([binary-modes.md](../../worker/docs/binary-modes.md#the-generated-cli-reference)). Here a claim
  about a toolchain is not merely stale: it is false in every environment that does not declare it.

It reaches **command examples**, not only claims about contents. `cexec <name> <command>` asserts
both that a toolchain called `<name>` exists and that it carries that command — the same assertion in
a shorter form. Text that ships uses a placeholder, the form the preamble's own lead already uses
(`cexec <tool> <cmd…>`).

One exception, in a YAML reference: a toolchain name kept as a **sample key**. A reference needs a
concrete key, and a key asserts nothing a reader could find false. What hangs off it does — a real
ref and tag, a `description:` listing contents and versions, an overlay list — and goes.

## Where the rule stops

Prose describing **this repo's own environment** names its toolchains freely. `.kubecoder/config.yaml`
declares `python`, `go`, `frontend` and `iac`, so the `cexec iac …` recipes in `docs/operations/`
(the [access spine](../operations/live-verification.md#the-access-spine)), the `cexec` examples in
`CLAUDE.md` and in the subprojects' dev docs, and the pointer in `cross-repo-tasks.md` are true of
the environment they describe. That is what user configuration is for. What separates the two halves
is whether the words reach an environment whose configuration the writer cannot know — not which name
they happen to use.

The carve-out is by **shape**, and covers command examples only. An assertion about what an image
contains or which overlays it declares is swept in a dev doc exactly as it is in the manual.

## Why the mechanism is the better text anyway

A fact restated here changes in the sibling repo, and whoever changes it there has no reason to look
here — the copy goes stale silently, from that moment. Copied twice, it becomes two answers: one
toolchain's overlay list was restated in both a controller design doc and the manual's `toolchains`
sample, and the two copies named different overlays.

Where such prose carried a real point, the point survives stated as mechanism, which is what the
reader needed in the first place. The model is
[shared-home.md](../platform/shared-home.md#what-sharing-one-home-means)'s "the toolchain that owns
a tool declares that tool's cache" — a rule the reader applies to any catalog entry, naming none. A
fact something here genuinely depends on is a **requirement on the toolchain** — what must be
present in the home the suite runs in, and that a missing binary fails rather than skips — never an
assertion about an image this repo does not own.
