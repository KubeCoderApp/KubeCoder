# A rule two layers must agree on is exported, not copied

Most validation in this package is a `@model_validator` on the model it guards and stays private. A
rule that a **consuming app must also apply, to its own surface**, is different: it is exported as a
public name from `__init__.py` like any model, so the system holds one definition instead of a copy
per consumer. A second hardcoded list in a consumer is a drift bug that has not fired yet.

Five names are exported under this rule today. The controller imports all five, the bot imports
`visible_name_key`, and nothing in the mcp-server or the worker needs any of them.

## `is_platform_env_name` — which env-var names an author may not declare

`manifest.py`, with `PLATFORM_ENV_NAMES` and `PLATFORM_ENV_PREFIX`. The manifest's `env` validator
applies it here; the controller imports the **predicate** (never the set) wherever it needs the same
rule — guarding the profile-level `env` and the deployment-wide `env` and `secrets` names it reads
from its own config.

Two properties make it durable, and both are deliberate:

- The `KUBECODER_` half is a **prefix predicate, not an enumeration** of today's members. D106 makes
  the prefix itself the rule, so a variable minted later is reserved with no edit here.
- The unprefixed half **must** be an explicit set, because those names are third-party — named by the
  tool that reads them, per D106's exemption — and cannot be derived. Its authority is the
  controller's `PodComposer._dev_env`. Contracts is the lower layer and cannot import the controller,
  so that tie cannot hold by construction; a **controller-side test** enforces it instead
  (`controller/tests/test_podcomposer.py`, CT-10), asserting that every name `_dev_env` emits
  satisfies this predicate. That test is required, not optional — it is the only thing standing
  between the set and silent drift.

## `is_valid_env_var_name` — the POSIX name shape

Same module, same reason. Two authoring levels are validated in two projects: the manifest level by
`Manifest._validate_env` and `Manifest._validate_secrets` here, the profile level by the controller's
startup guard. One pattern, three call sites, no copies.

## `is_valid_home_overlay` — a home overlay names one direct child of the home

Same module, same reason. A home overlay is authored at two levels: the manifest's `homeOverlays`,
checked by `Manifest._validate_home_overlays` here, and a profile's, checked by the controller's
startup guard. The predicate accepts any single component — leading-dot names included, nothing
trimmed — and refuses a blank name, one containing `/`, and `.` or `..`
([manifest-validation.md](manifest-validation.md#the-landing-path-rule-is-multi-segment-homeoverlays-is-single-component)).
A toolchain's overlays are the third level and take no such check at load: the controller's
composer holds every level to its derived-volume-name rules.

## `port_type_l4_protocols` — the `PortType` → L4 expansion

`environment.py`. One `PortType` can occupy more than one L4 protocol, so the mapping is a function,
not a dict lookup: `http`/`https`/`tcp` → `("TCP",)`, `udp` → `("UDP",)`, `tcp/udp` → `("TCP", "UDP")`.
The manifest's port number/protocol-collision validator and the controller's Service composer share
it (D134).

**The order is load-bearing.** `tcp/udp` yields TCP before UDP because the composer emits the
`<base>-tcp` servicePort before `<base>-udp`; a consumer relying on positional order would break if
this were a set.

## `visible_name_key` — the order environments are listed and picked in

`environment.py`. A sort key over an environment's **visible label**, which is the display name where
one is set and the env id otherwise. It compares the way an operator reads: case-insensitively, with
runs of digits compared as numbers (`env2` before `env10`, `aRepo` before `Zed`), and with ties
broken on the raw label, so the order is total and never depends on the order its input arrived in.
The bot sorts its env list and its Capacity view's rows by it
([button-rows.md](../../../bot/docs/ux/button-rows.md)). The controller's timer scheduler picks a
project's environments in that same order
([runs.md](../../../controller/docs/timers/runs.md)), so an environment sits in the same place
wherever it is listed or picked.

It takes the label rather than an `Environment` because its callers hold different things: the
env list holds an env, while the capacity view holds a capacity row joined to a label map.
