# Stopping, resetting, deleting

Five verbs move an environment around. Three of them are safe, one destroys the work in the pod, and
one destroys the environment. They are easy to mix up, so start here:

| Verb | What it destroys | What survives |
| --- | --- | --- |
| **Stop** | the pod | everything on disk: your checkouts, your uncommitted work, the environment's address, its identity |
| **Start** | nothing | everything |
| **Kill** | the pod — **ungracefully** | everything on disk (Kill is Stop without the manners) |
| **Reset** | **everything the environment has stored** — every checkout under `/work` and every uncommitted change in it, its home caches, its services' data | the environment itself: same id, same name, same address; the shared repositories |
| **Delete** | **the whole environment** — pod, working tree, address, secrets, identity | nothing *of the environment* |

Only **Reset** and **Delete** take work away from you, and neither is reversible. Everything else can
be undone by doing the opposite.

A sixth verb, **Restart**, is the Stop and the Start in one step, and it is how an edit to
`.kubecoder/config.yaml` reaches a running environment: [restarting an environment](restart.md).
KubeCoder also restarts running environments itself, for a new version of KubeCoder or a secret that
has changed ([when KubeCoder restarts it for you](restart.md#when-kubecoder-restarts-it-for-you)).

None of them touches the **shared home** — the one home every KubeCoder environment mounts, where
your Claude login, its conversation transcripts and your git identity live. It is not part of any
environment, so no environment operation can take it from you. The full map of what each verb keeps
and takes is [what survives, and what does not](persistence.md).

## Stop

A graceful pod teardown. The pod is asked to shut down, gets its usual grace period, and goes away.

Kept: the working tree (**all** of it — checkouts, uncommitted changes, build output), the
environment's Service and load-balancer IP, its secrets, its identity and display name. A stopped
environment costs a slot on the disk but not on the node — it holds no CPU and no memory, and it
does not count against the environment cap. The slot frees when the pod is actually gone rather than
the moment you press Stop, so a graceful shutdown holds it for as long as the pod takes to go away.

Your Claude sessions die with the pod, because they are processes in it — but the *record* of the
interactive ones is durable, and they come back on the next Start (see [sessions](sessions.md)).

## Start

Rebuilds the pod for a stopped environment. It is the same build path a brand-new environment goes
through, minus the parts that are already done:

- it re-reads `.kubecoder/config.yaml` **from the checkout on disk** and composes the pod from it,
  so a configuration edit you made while it was stopped takes effect now;
- it clones any repository your configuration declares that is not on disk yet — and, as always,
  never pulls and never deletes one that is;
- it installs the packages, runs each checkout's
  [`project.yaml`](../reference/project-yaml.md#setup-build-test-lint) setup and runs the setup hooks
  again;
- it restores the interactive sessions from the registry;
- it keeps the environment's existing credentials, so anything holding the environment's tokens
  keeps working.

There has to be room on the node for it: a Start is refused if the environment cap is full, exactly
as a create is. Only a scheduled [timer](timers.md#at-a-full-node-overflow-slots-and-the-wait) run
may start one past a full cap, on an overflow slot the deployment sets aside for that. An
environment whose project sets
[`capabilities.capacityExempt`](../reference/config-yaml.md#capabilitiescapacityexempt) needs no
room: it holds no slot, and its Start is never refused for one. Starting an environment that is
already running does nothing.

## Reset

**Reset empties the environment's storage.** It deletes everything the environment holds on disk
bar its identity — every checkout under `/work`, and with it every uncommitted change, every
untracked file, every build artifact; its
[per-environment home directories](persistence.md#per-environment-the-persistent-overlays) (the
package and editor-server caches KubeCoder keeps across restarts); each catalog service's data
folder; and the worker's private state — and then rebuilds the environment from scratch under the
same identity: fresh clones from GitHub, setup hooks, the lot. A reset is a clean re-provision:
what comes back is what your configuration asks for *now*, empty.

Three consequences follow from that, and none is obvious:

- the environment comes back with **no sessions** — the interactive registry is part of the private
  state that is wiped;
- where it has a tunnel, it comes back on a **new** one. The identity that lets a restart return on
  the same tunnel is one of those per-environment directories, so a Reset takes it, and the
  environment registers a fresh reservation on the way back up — which means it is subject to the
  reservation limit exactly as a Start is
  ([the tunnel](tunnel.md#stopping-restarting-and-the-reservation-limit));
- its [web editor](web-editor.md) comes back with a **new token**, so the old one opens nothing,
  and the next open downloads VS Code's server again.

What Reset keeps: the environment's id and display name, its address, its secrets, and the shared
repository clones — those belong to the project rather than to this environment, and live outside
its storage. The shared home is untouched, so your Claude login and its conversation transcripts
survive a Reset as they survive everything else.

**Reset is only permitted on a stopped environment.** A running one is refused — as is an
`error`ed one, and one in any transitional state. That is deliberate: the one destructive operation
in the set requires you to have deliberately stopped the environment first, so it cannot be reached
in one tap from a pod that is doing work. Stop it, then Reset it. An `error`ed environment has no
Stop — [Kill](#kill) it instead: that lands it on `stopped` too, and Reset opens up there.

Reach for Reset when the checkout is beyond saving — a wrecked tree, a corrupted dependency
directory, a repository you would rather re-clone than repair. **Commit or push anything you care
about first.** Nothing in KubeCoder does that for you.

## Kill

The force escape hatch. Kill deletes the pod **immediately, with zero grace** — no shutdown, no
cleanup, no chance for anything in the pod to write anything out.

It exists for two situations. The first is an environment **wedged in a transitional state** — stuck
`stopping`, stuck `starting`, stuck `provisioning` — that a graceful Stop cannot clear, because the
graceful path is exactly what is failing. Kill removes the pod anyway and the environment converges
to `stopped`, from where you can Start it, Reset it, or Delete it.

The second is an environment in **`error`**. It has no Stop, and [Reset](#reset) — the repair for the
wrecked checkout that usually put it there — is offered only on a `stopped` environment. Kill is the
road between the two: Kill it, then Reset it.

Kill destroys nothing on disk: the working tree, the Service, the IP, the secrets and the identity
are all left alone. It is Stop with the grace period set to nothing.

It also **records the same intent as a Stop**, and that intent wins over whatever the environment
was doing: once the pod is gone, a killed environment reads **`stopped`** — including one that was
in `error` when you killed it. You get the stopped controls (Start, Reset, Delete), not Retry.

**Stopping an environment clears its failure.** Whether you Stop it or Kill it, the errors KubeCoder
wrote down about it — a start that failed, a pod it saw go away without being asked — are dropped as
it goes down, so an environment you deliberately shut down reads clean rather than sitting there
still showing you what went wrong before it. Its **warnings** are untouched: whatever was merely
short of what you asked for is still on the card to read. [Errors and warnings](#errors-and-warnings)
draws that line.

**[Recovery mode](recovery-mode.md) is not cleared by a Stop.** A stopped environment that was in
recovery still reads as one, and still carries the error saying why — only a build that succeeds
takes it back to normal.

A Start or a Reset goes further and clears **everything** written down, errors and warnings alike —
the moment you press it, not held back until the build works. So a Start that fails does not leave
the old explanation sitting there: you get whatever *that* attempt recorded instead, and a Start
that works leaves no failure behind. It does not necessarily leave the card empty, though — what
KubeCoder works out afresh every time it reads the environment comes straight back, and that is its
own matter, covered below.

Because the pod gets no shutdown, the environment has no chance to shut anything down cleanly on the
way out. A VS Code **tunnel reservation** it holds is not a casualty of that, though: KubeCoder
reclaims it from the controller side on the same ten-minute schedule whether you Stop or Kill (see
[the tunnel](tunnel.md#stopping-restarting-and-the-reservation-limit)), so a Kill orphans nothing
there. A zero-grace removal is still abrupt — reason enough to prefer a plain Stop when the graceful
path is working.

## Delete

Full teardown. The pod, the working tree, the Service, the load-balancer IP, the secrets and the
environment's identity all go. There is nothing left to Start, and nothing to recover: **an
environment you delete is gone.**

Deleting an environment that is already gone is treated as success, not as an error.

## Errors and warnings

Alongside its status, an environment reports the problems it knows about — a list you read on its
card in Telegram, and on the [status-bar indicator](tunnel.md#once-you-are-attached) in an attached
VS Code window. Every entry is one of two kinds, and the line between them is exactly this:

- an **error** means the environment **cannot run what you asked for** — a build that failed, a pod
  that terminated for good, a pod that never got off the ground at all, a pod whose container keeps
  crashing instead of staying up, or an environment in [recovery mode](recovery-mode.md) because
  KubeCoder would not build from its `.kubecoder/config.yaml`. Whenever an environment reads `error`,
  there is an error on that list accounting for it; the status never turns up with nothing behind it.
  It does not run the other way: a recovery environment reads `running` and carries an error, because
  nothing you wrote is in effect.
- a **warning** is everything else. The environment is *running*, but something about it is not
  right: leftover repository copies sitting on disk (when an environment *comes up* with
  copies left behind, the bot also sends an alert about them, carrying a
  [Clean up button](../using/telegram.md#messages-the-bot-sends-on-its-own)), a `config.yaml` that
  has gone bad since the pod was built, ownership that could not be applied, an outdated worker, a
  setup command that failed, a tool container that restarted, a web editor that is not answering, a
  port whose HTTPS is missing, an image builder or fleet reach the deployment does not have, no IP
  address from the load balancer.
  Warnings show on a running environment, which is the point of having them: the status alone would
  not.

  "Running" is not the same as "doing what you asked for", and the warning is the only thing that
  says so.

Twelve warnings ask something specific of you:

- **the environment's manifest is invalid** — the environment was built from a `config.yaml`
  KubeCoder accepted, and the copy on disk has gone bad since, so it is reported with **no services
  and no ports** until it can be read again. The file is read afresh on every read of the
  environment, so fixing it clears this warning with no restart — but what the card then lists is
  what the file says now, not what the running pod was built from ([when an edit takes
  effect](../reference/config-yaml.md#when-an-edit-takes-effect)).
  (A *missing* manifest is not this: it is the supported default, and says nothing.)
- **ownership was not applied at start-up** — KubeCoder could not hand the environment's own user
  ownership of the worker's private state directory, or of the `/work` checkout. The pod comes up
  and reads `running`, but the environment may be unable to create sessions or to write under
  `/work`. **Stop and Start it, or Reset it** — either re-applies the ownership.
- **the environment runs an outdated worker** — its pod was built by an earlier KubeCoder
  deployment and never replaced. **Stop it and then Start it again**: a Start on its own does
  nothing to a running environment ([above](#start)), so the old pod has to go before a current one
  can take its place.
- **this deployment has no image builder** — the environment's `.kubecoder/config.yaml` asks for one
  with [`imageBuilder: true`](../reference/config-yaml.md#imagebuilder), but the KubeCoder deployment
  it runs on carries no image builder at all, so the environment gets none and `kaniko` cannot build
  in it. The environment's own file is right, and editing it changes nothing here: **this one is for
  whoever runs KubeCoder**. Everything else about the environment works as usual.
- **this deployment cannot provide fleet reach** — the environment's `.kubecoder/config.yaml` asks
  for it with [`fleetAdmin: true`](../reference/config-yaml.md#capabilitiesfleetadmin), but this
  KubeCoder deployment was given no MCP adapter to hand out, so the environment gets none and the
  agent in it can act only on this environment. As with the image builder, the environment's own
  file is right and editing it changes nothing: **this one is for whoever runs KubeCoder**.
  Everything else about the environment works as usual.
- **the environment has no IP address** — the load balancer gave it none, and your KubeCoder has no DNS
  for its environments, so nothing outside the cluster can reach its ports, SSH or file share, and its
  card has no links to them. Everything inside it runs as usual. The usual cause is an address range
  that is full, since every environment holds its address until you delete it, also while it is
  stopped. **Delete an environment you no longer need, or have whoever runs KubeCoder look at the load
  balancer.** The links appear and the warning goes by itself once the address is there.
- **the environment's address can't have HTTPS** — one of its ports asks for
  [HTTPS that KubeCoder does itself](https.md), and KubeCoder makes certificates for private addresses
  alone. The port doesn't open, in plain HTTP neither. **Have whoever runs KubeCoder give the load
  balancer a range in `10.0.0.0/8`, `172.16.0.0/12` or `192.168.0.0/16`, or set a DNS suffix.** To open the
  port in plain HTTP instead, take `sslOffload` off it in `.kubecoder/config.yaml` and restart the
  environment.
- **the environment has no HTTPS certificate** — it started more than two minutes ago, or its address has
  just changed, and it has none yet. Its ports that ask for HTTPS don't open until it has, and KubeCoder
  goes on trying. The warning goes by itself. **If it stays, it is one for whoever runs
  KubeCoder**, whose log says what is wrong. Taking `sslOffload` off brings the port back in plain HTTP here
  too.
- **the environment's HTTPS certificate is about to end** — within a day, and KubeCoder replaces one two days
  before its end, so it has been failing to. Everything works until then. **This one is for whoever runs
  KubeCoder** too.
- **a tool container restarted** — one of the environment's
  [tool containers](../reference/config-yaml.md#tools) went down and came back on its own. It comes
  back from its **image**, so anything a checkout's
  [`project.yaml` setup](../reference/project-yaml.md#a-system-package-a-tool-container-lacks) or a
  [`setup:`](../reference/config-yaml.md#setup) command installed *into that container* went with
  the old one — while everything else about the
  environment keeps running and reporting itself healthy. Nothing puts it back on its own: setup runs
  once per pod. The warning names each container that restarted and why it stopped, as Kubernetes
  recorded it: *ran out of memory* with the container's memory limit, Kubernetes' own reason and
  exit code (*Error, exit code 1*), or *the pod reports no cause*. **Restart the environment**, which
  is what runs setup again. After an out-of-memory kill a restart alone brings back the same limit,
  so the warning says what to do first: raise `resources.limits.memory` on that tool's entry under
  [`tools:`](../reference/config-yaml.md#tools) in `.kubecoder/config.yaml`, then restart. The
  warning stays until the environment gets a new pod.
- **the environment's setup failed** — one of the commands the environment runs at pod start failed:
  the apt installs behind [`packages:`](../reference/config-yaml.md#packages), a checkout's own
  [`project.yaml`](../reference/project-yaml.md#setup-build-test-lint) setup, or a
  [`setup:`](../reference/config-yaml.md#setup) entry. The environment comes up and runs anyway, so
  the warning is how you find out that whatever those commands install or configure is missing. It
  names the commands that failed, a checkout's own setup as `cd /work/<checkout> && kc project setup`;
  the tail of their output is on the environment's card in Telegram,
  and all of it is in the pod's log. **Fix the file the failing command lives in — `config.yaml` or
  that checkout's `project.yaml` — then restart**, which is what runs setup again.
- **the environment's web editor is down** — VS Code's server for the browser, which every
  environment runs ([the web editor](web-editor.md)), has not answered for the environment's first
  two minutes, or has stopped answering since. Everything else about the environment is unaffected,
  and the environment restarts the editor on its own while this shows. **Check the environment's
  logs, then restart the environment.** The warning goes by itself the moment the editor answers.

**One error asks something of you on an environment that is running.** *The environment is in
recovery mode* means KubeCoder would not build from your `.kubecoder/config.yaml` at all, so it
brought the environment up on a minimal stand-in pod instead — your repository checked out, and none
of your services, ports, tools, extra repositories or `setup`. The entry quotes what was refused,
and your file is untouched on disk. Fix that, then [**restart**](restart.md) the environment, or
Stop and Start it — the fix is in `.kubecoder/config.yaml` unless the entry names a catalog key your
deployment does not hold, which is one to take to whoever runs it. Nothing takes this entry off the
card until a new pod is built. [Recovery mode](recovery-mode.md) is the whole of it.

Errors are listed ahead of warnings, so the thing stopping the environment is never buried under
the things that are not.

**How much an entry tells you varies.** Where KubeCoder knows something you can act on, the entry
says it — the problem with the `.kubecoder/config.yaml` it could not read, the catalog it could not
reach. Where the failure is internal to KubeCoder, the entry names the step that failed —
*environment bring-up failed*, *environment teardown failed* — and then tells you the state that
leaves the environment in and which control retries it: Start after a bring-up, Delete after a
teardown. A bring-up that did not finish means the environment is not in the state you asked for; a
teardown that did not finish means some of what KubeCoder created may still exist. The particulars
of such a failure are in KubeCoder's own logs rather than on your card, because they would tell you
nothing you could do anything about.

**The dev container restarting is neither an error nor a warning.** When the dev container
restarts without being asked to — an out-of-memory kill, say — and comes back up with a reason
Kubernetes recorded, the bot sends an alert to its Telegram alerts chats naming that reason
([messages the bot sends on its own](../using/telegram.md#messages-the-bot-sends-on-its-own)).
It is a moment rather than a standing problem: it comes back with the environment's setup re-run, so
nothing is left outstanding. It is reported once, when the bot sees it happen, and nothing about it
is left on the card afterwards. A restart with no recorded reason, and one that happened while the
bot was away, both pass without a message.

A **tool container** restarting is the case that *does* leave something outstanding, which is why it
gets a warning of its own ([above](#errors-and-warnings)) rather than a message that scrolls away.
That message is the dev container's alone: a tool container's restart sends no message, and the
reason it stopped goes on the warning instead, beside the container's name.

Those two words are about **severity**. How long an entry lasts is a separate question, and it
turns on where the entry came from rather than on how serious it is.

Most are **written down when they happen** — a start that failed and why, a pod that went away
without KubeCoder asking, the ownership that did not take — and those carry the time they happened.
They stay until you act on the environment: a Start or a Reset clears all of them, and a Stop or a
Kill clears the errors among them, as [above](#kill).

The rest are **read from the environment as it stands right now** — the leftover copies, the
unreadable manifest, the outdated worker, the failed setup, the missing HTTPS, the
default-configuration error — and are worked out afresh on every read, so they stop being reported the
moment they stop being true.
Clean the copies up and that warning is gone from the next read; the manifest warning goes when the
file parses again; the outdated-worker warning and the default-configuration error go when the pod
is replaced, on the next Stop and Start, or a Reset — and the second of those comes straight back if
the file is still one KubeCoder will not build from. The setup warning is read from the same setup
status the card shows, so it goes when the pod is replaced and setup gets through — and a **stopped**
environment reports neither the status nor the warning, there being no pod under it to have run
setup.

Those carry no time, and that is the tell: an entry with no time on it is one KubeCoder works out at
the moment the list is read, whatever its severity — errors included.

**Both surfaces follow the environment on their own.** The Telegram card re-reads as the
environment's detail moves and drops the entry itself rather than waiting for you to look again, and
VS Code's status-bar indicator does the same from an open connection to the environment — so an
entry appearing or clearing reaches an attached window with nothing reopened
([once you are attached](tunnel.md#once-you-are-attached)).

## The statuses, and where the controls live

Only **Stop** among these five is also a `kc` command
([`kc env stop`](../reference/cli/kc-env-stop.md), from inside the pod). The rest act *on* the
environment from outside it: you drive them from Telegram, or against the controller's API directly.
Which buttons the bot offers depends on the status:

| Status | What it means | Controls |
| --- | --- | --- |
| `running` | pod up and ready | Sessions, tunnel (where the deployment has one), Open ([over SSH](ssh.md), while the environment is reachable that way), **Restart**, **Stop**, **Delete**, Rename |
| `stopped` | no pod, everything on disk | **Start**, **Reset**, **Delete**, Rename |
| `provisioning` / `starting` | a pod is being built | **Kill**, **Delete**, Rename |
| `stopping` | the pod is going away | **Kill**, Rename |
| `deleting` | teardown under way | **Delete** (re-trigger) |
| `error` | the last build failed, the pod was lost, or the pod cannot start or stay up | **Retry**, **Kill**, **Delete**, Rename |

**`running` does not wait for setup.** The commands an environment runs at pod start — the installs
behind [`packages:`](../reference/config-yaml.md#packages), each checkout's
[`project.yaml`](../reference/project-yaml.md#setup-build-test-lint) setup, the
[`setup:`](../reference/config-yaml.md#setup) entries — run with the environment already up and
usable, and it reads `running` while they run and after they end, whether they succeed or fail (a
failure is [a warning](#errors-and-warnings) of its own). From inside the environment,
[`kc status`](../reference/cli/kc-status.md) and
[`kc env describe`](../reference/cli/kc-env-describe.md) say where setup stands, beside the status:

```text
environment:    my-env (running, setting up: project-setup-my-repo)
```

It reads *running, setting up* until the last step has ended, naming the step while one runs, even
after an earlier step failed; then *running*, or *running, setup failed* when a step failed; and
*running, setup not reported yet* in the moments after a start before the environment has reported
any. `kc env describe --output=json`
keeps `status` at `running` and carries the same fact as `setup`: `running`, `done`, `failed` or
`not-reported`.

**Retry is a Start.** An environment lands in `error` when a build fails (a repository that would
not clone, for instance) or when its pod goes away unasked-for and unexplained, with KubeCoder there
to see it go — a `kubectl delete pod`, or a pod the node itself evicted under pressure. A pod
KubeCoder **watched** go away like that is deliberately never recreated for you: it tells you, and
waits — and a pod lost that way is not a silent `error`, the card says what happened to it. Fix what
broke, then Retry — the recorded error is dropped as the Retry starts, and the environment converges
to `running` if the build works, or back to `error` — carrying *that* attempt's explanation — if it
does not.

**An environment whose pod went away in a node drain, or while KubeCoder was down, comes back on its
own.** That is the other half of the same rule, and it is what happens when the node is drained and
rebooted for an OS update ([what a reboot does to your environments](node-reboot.md)): everything on
it goes at once, KubeCoder included. Kubernetes marks a pod it removes to empty a node as removed on
purpose, so such an environment is left alone rather than pushed into `error`, whether KubeCoder was
still up to watch it go or already down itself. When KubeCoder comes back it finds environments that
were up with no pod left under them, and **starts them again** — no Retry, nothing for you to
press.

Only environments that **had a pod** come back. A **stopped** environment stays stopped, one already
in `error` stays in `error`, and nothing here is specific to a reboot — any environment whose pod
goes missing in a drain, or while KubeCoder is not running, is treated this way.

**It tries once.** Those starts are ordinary Starts, held to the environment cap exactly as a Start
you press yourself is ([above](#start)). An environment the cap refuses reads
`error` saying so — *the environment could not be brought back up* — and KubeCoder does not try a
second time: Start it once there is room. An environment whose start *is* accepted and then fails to
build ends up in `error` the way any failed build does, carrying that build's own explanation. And
if the pod comes up and then goes away again, that one KubeCoder is watching for — it is an
`error`, with Retry, as above, unless it went the same planned way, in which case it is simply
started again.

A bad `.kubecoder/config.yaml` is **not** one of the things that lands an environment here, and
neither is a secret catalog the deployment cannot use. A file KubeCoder
[refuses](../reference/config-yaml.md#validation-and-where-the-errors-show-up) — a
[name the catalog does not have](../reference/config-yaml.md#a-name-the-catalog-does-not-have)
included — builds in [recovery mode](recovery-mode.md), and so does an unusable catalog. The
environment comes up `running` either way — so there is nothing to Retry, and a restart is what
applies the correction once you have made it.

**Four ways a pod can fail before it ever runs land here too.** An environment whose pod is blocked
by one of them reads `error` rather than `provisioning`/`starting`, and the card says which it is —
a secret or configuration value the pod needs is missing, so its container cannot be created;
Kubernetes could not create the container; the container image name is invalid, so the image can
never be pulled; or the pod cannot be scheduled, because no node satisfies its resource or placement
requirements. KubeCoder treats those four as dead ends rather than slow starts, which is why the
environment is failed instead of left looking like it is still coming up. A pod stuck coming up for
some other reason still reads `provisioning`/`starting`, however long it sits there — that is what
[Kill](#kill) is for — the one exception being the crashing pod below. Fix what the card names, then
**Kill it and Start it**: a Start on its own leaves a pod that is still standing exactly where it is,
so a fix that changes how the pod itself is built only takes effect once the old one is gone.

**A stuck image pull is deliberately not one of them.** An image that is downloading, or failing to
download, keeps the environment on `provisioning`/`starting` and puts the reason on its status
header — *Image pull failed: …* — rather than failing it. A pull can come good on its own — a
registry that was briefly unreachable — and an environment failed for that would only have to be
un-failed again.

**A pod whose container keeps crashing lands here too.** An environment whose container fails and is
restarted over and over instead of coming ready reads `error` rather than sitting on
`provisioning`/`starting`, and the card says its container keeps crashing. A single stumble is not
that: an environment that restarts once or twice and then comes ready is never failed for it. The
card names no cause — the environment's own logs are where that is. Read them, fix what they name,
then **Kill it and Start it**, as above.

**It does not matter whether the environment ever worked.** One that never came ready and one that
was up and serving and then started crashing down are both failed this way, on the same count of
restarts with no ready in between — the card's wording is what tells them apart, the second saying
the environment *was* up. Nothing about it is written down: come ready again and the failure clears
itself on the next read, and a pod that restarts and does come back reports that restart as it
happens ([above](#errors-and-warnings)) instead of failing anything.

**One kind of failure is not about the pod at all.** Every environment has a small record on
KubeCoder's storage holding its identity — the repository it was created from, its display name, the
automation client that manages it where one does, and what you last asked it to do. If that record
is ever damaged — a hand edit that got it wrong, or damage on the storage under it — KubeCoder
neither falls over nor quietly drops the environment. It keeps the damaged file alongside the
environment's own files under the name `metadata.json.corrupt`, puts a minimal stand-in record in
its place, and the environment reads `error` with an explanation naming the file it kept. Your other
environments are unaffected and the environment list carries on as normal.

Retry may not be enough here. The stand-in carries only what could be rescued from the damaged file,
and where nothing could be, there is no repository to build from — the card shows the environment's
repository as `unknown/unknown`. The two fixes that always work are **repairing the record on the
storage** and then Starting the environment, or **Delete** and create it again. Until you do one of
them KubeCoder deliberately leaves that environment's pod alone, also when it [restarts running
environments itself](restart.md#when-kubecoder-restarts-it-for-you): it will not tear a pod down to
rebuild an environment from a record that does not describe it.

**An `error`ed environment keeps its slot for as long as its pod is there.** The environment cap
counts every environment that is coming up or running, and every environment that still has a pod on
the node whatever state it reads, a capacity-exempt one aside — the pod is what holds the node's
memory, so that is what the cap follows. An environment in `error` with a stuck or dead pod still
standing therefore goes on costing a slot, while one whose pod is gone costs nothing. Either way it
is worth clearing out rather than leaving it sitting: fix it and Retry, or Delete it.

**When a Retry cannot fix it.** If the build keeps failing because the *checkout itself* is wrecked —
a clone that failed halfway and left the directory behind, say, which the next build will not clone
over — the operation you want is [Reset](#reset), and Reset is offered only on a `stopped`
environment. **Kill** is how you get there from `error`: it
lands the environment on `stopped`, keeping everything on disk, and Reset takes it from there.

