# A rule two layers must agree on is exported, not copied

Most validation in this package is a `@model_validator` on the model it guards and stays private. A
rule that a **consuming app must also apply, to its own surface**, is different: it is exported as a
public name from `__init__.py` like any model, so the system holds one definition instead of a copy
per consumer. A second hardcoded list in a consumer is a drift bug that has not fired yet.

Three names are exported under this rule today. All three are imported by the controller; nothing in
the bot, the mcp-server, or the worker needs them.

## `is_platform_env_name` — which env-var names an author may not declare

`manifest.py`, with `PLATFORM_ENV_NAMES` and `PLATFORM_ENV_PREFIX`. The manifest's `env` validator
applies it here; the controller imports the **predicate** (never the set) wherever it needs the same
rule — guarding the profile-level `env` it reads from its own config, and telling a merged user env
apart from the platform env when it computes the restart fingerprint.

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

## `port_type_l4_protocols` — the `PortType` → L4 expansion

`environment.py`. One `PortType` can occupy more than one L4 protocol, so the mapping is a function,
not a dict lookup: `http`/`https`/`tcp` → `("TCP",)`, `udp` → `("UDP",)`, `tcp/udp` → `("TCP", "UDP")`.
The manifest's port number/protocol-collision validator and the controller's Service composer share
it (D134).

**The order is load-bearing.** `tcp/udp` yields TCP before UDP because the composer emits the
`<base>-tcp` servicePort before `<base>-udp`; a consumer relying on positional order would break if
this were a set.
