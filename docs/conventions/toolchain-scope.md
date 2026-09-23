# Toolchain scope: document the mechanism, not the toolchains

Every image an environment runs is **user configuration** — the toolchains it declares and the dev
image the agent itself runs in. KubeCoder owns neither. It states the **requirements** an image must
meet, and ships a template that meets them; what else goes in is the operator's to decide, and one
god-mode toolchain, the tools spread across several, or everything baked into the dev image are all
valid answers. Nothing here may assume which one an environment chose.

So what an image contains — the tools in it and their versions — is documented by the repo that
builds it, **DockerImages** for the images this homelab runs. What a catalog entry claims about it —
the `kc catalog` blurb, the home overlays it declares, the ref and tag it runs — belongs to
**KubeCoderDeploy**, whose chart carries the entry. KubeCoder runs whatever an entry names and
enforces only the requirements the manual's
[`toolchains` reference](../../manual/docs/reference/controller-yaml.md#toolchains) states; that
page is the boundary put to the operator, and
[cross-repo-tasks.md](cross-repo-tasks.md#dockerimages-build-it-then-read-what-a-build-cannot-show)
names it as the authority for a phase that builds a toolchain image. This doc is the same boundary
put to whoever writes text here.

## KubeCoder documents the mechanism only (D217)

The rule binds two surfaces:

- **This repo's own prose** — every scope's `docs/`, and `manual/`. Nothing here asserts what a named
  toolchain or the dev image contains, which caches or overlays it declares, or which registry ref
  and tag it runs.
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
ref and tag, a `description:` listing contents and versions, an overlay list — and goes. Sample
`instructions:` text beside such a key falls under the same exception: echoing its own sample key, it
asserts nothing the key did not.

## Where the rule stops

Prose describing **this repo's own environment** names its toolchains freely. `.kubecoder/config.yaml`
declares `python`, `go`, `frontend` and `iac`, so the `cexec iac …` recipes in `docs/operations/`
(the [access spine](../operations/live-verification.md#the-access-spine)), the `cexec` examples in
`CLAUDE.md` and in the subprojects' dev docs, and the pointer in `cross-repo-tasks.md` are true of
the environment they describe. That is what user configuration is for. What separates the two halves
is whether the words reach an environment whose configuration the writer cannot know — not which name
they happen to use.

The carve-out is by what the words are true **of**, not by their shape. A pointer that routes a
recipe — which container a command runs in, where a binary lives — is as true of this environment
as the recipe it serves, and stays whether it is a command line or the sentence standing next to it.

What is swept even here is a claim this repo **depends on** being true of an image it does not own.
That is a **requirement**, and it is written as one (below) — never as an assertion about the image
that happens to satisfy it today.

## Why the mechanism is the better text anyway

A fact restated here changes in the sibling repo, and whoever changes it there has no reason to look
here — the copy goes stale silently, from that moment. Copied twice, it becomes two answers: one
toolchain's overlay list was restated in both a controller design doc and the manual's `toolchains`
sample, and the two copies named different overlays.

Where such prose carried a real point, the point survives stated as mechanism, which is what the
reader needed in the first place. The model is
[shared-home.md](../platform/shared-home.md#what-sharing-one-home-means)'s "the toolchain that owns
a tool declares that tool's cache" — a rule the reader applies to any catalog entry, naming none. A
fact something here genuinely depends on is a **requirement on the image** — what must be present
in the home the suite runs in, and that a missing binary fails rather than skips — never an
assertion about an image this repo does not own.
