# `kc --output` and its accepted set (D194)

Six commands carry the flag — `kc session list`, `kc session status`, `kc env describe`,
`kc catalog`, `kc project list`, `kc timer list`. Each registers the same help string (`output format: human
(default) or json`) and routes the value through one shared validator, so the accepted set cannot
drift per verb.

That set is exactly **`human`**, **`json`**, and **the flag absent** — an explicitly empty
`--output=` included. `json` is the only value that changes anything: `human` and the absent flag are
the same human render ([cli-output.md](cli-output.md), [cli-text-fold.md](cli-text-fold.md)). The
validator switches on the **value** alone and no carrier consults `Flags().Changed("output")` — which
is what makes an explicitly empty value accepted where `yaml` is rejected. That asymmetry is
deliberate: an empty string is not a plausible typo.

Any other value is the command's **own** usage rejection: `kc session list --output=yaml` prints
`invalid --output "yaml": want one of human|json` on stderr and exits **2**, with no usage block
([cli-exit-codes.md](cli-exit-codes.md)). It is raised first thing in the `RunE`, before the verb's
`Deps` are built, so nothing is dialled and no manifest is read on the way to the rejection. The
flag's help text names the two values verbatim for the same reason the validator exists: help that
offered a value the validator rejects would be worse than no help.

The same argument puts the two values on the **completion** path: every carrier registers a candidate
function built from those same constants, so what TAB offers cannot drift from what the validator
takes ([cli-tree.md](cli-tree.md#shell-completion-d195)).

A new carrier joins the convention or fails the build. A test walks the built tree and flags every
**runnable** command whose **effective** flag set carries `--output` — local, own-persistent, and
parent-persistent registrations alike — then fails if one of them is missing from the table that
pins the accepted set and the rejection. A second sweep over that same set fails a carrier that
registers the flag but no completion for it. A non-runnable category parent is not a carrier: it has
no `RunE` to thread a value through, so an inherited `--output` is its children's business. A
runnable one is a carrier even when its `RunE` only renders help, because it still accepts the
value.
