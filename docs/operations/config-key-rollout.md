# Landing a `controllerConfig` key change across the two repos

A `controllerConfig` key and the controller field that consumes it live in different repos, and they
reach KubeCoderDeploy's `main` as separate commits — so a coupled change is a **sequence**, not a
deploy. This page is that sequence, per direction, and exactly which window each ordering closes. Why
the coupling is strict and how it fails is [deploy-hazards.md](deploy-hazards.md); whether a new key
has to default at all is [config-model.md](../../controller/docs/config/config-model.md) (D191).

## The facts every ordering turns on

- **dev takes the two halves as two commits.** The field reaches KubeCoderDeploy's `main` as
  Build-Main's pin commit for the image that carries it, the value as a commit of its own, and Argo
  syncs dev to each as it lands, in whatever order the two are pushed
  ([deploy-operations.md](deploy-operations.md)). The order on dev is the one the pushes make.
- **prd takes them in one promotion.** The app moves on prd only when `KubeCoder/Promote-PRD`
  fast-forwards `prd` to a commit on `main`, and that sync carries everything up to the commit — pins, chart and
  stage config together. A promotion of a commit at or after both halves lands them at once; one of a
  commit between them lands the intermediate state dev ran.
- **A sync that changes `controllerConfig` restarts the controller.** Its checksum is the controller
  pod template's `deployment` annotation, so the new pod **re-parses its config** against the image it
  runs. Every Build-Main's pin commit changes it, since the worker and vsix pins live inside it.
- **A half-landed pair takes the stage's controller down, and neither the build nor the sync goes
  red.** Build-Main ends at its pin commit, an Argo sync applies objects without waiting on the pod,
  and the Deployment rolls under `Recreate`, so the old pod is already gone when the new one fails to
  boot. The Application turns *Degraded*, with a silent Telegram warning, only about ten minutes later
  ([deploy-hazards.md](deploy-hazards.md)). Every step below is verified by looking, never by the
  build going green.
- **Which file the value goes in decides which stages one commit reaches.** `controllerConfig` is
  declared in KubeCoderDeploy's shared chart default, `chart/values.yaml`, and in the two stage files
  `config/{dev,prd}/values.yaml` ([stages.md](stages.md)), and it renders verbatim from the merged
  values. A key declared in the **shared default** is in both stages' ConfigMaps once each stage has
  taken the commit — dev when it lands, prd at the promotion that carries it. `max_tunnels:` is the
  live instance — no stage file sets it, so both stages take it from that one declaration — and
  `headlampLogsUrl:` is declared there too, rendering as an explicit null wherever a stage file does
  not set it. "Put it in the chart" is not precise enough to act on.

## A key that defaults: the ordering that keeps each stage booting (D191)

**Adding a key.**

1. **KubeCoder push** — the new field on the model, optional-with-default. Build-Main's pin commit
   rolls dev onto an image that knows the key, and dev boots on its default.
2. **KubeCoderDeploy commit** — the value, in the shared default or in the stage files, pushed once
   step 1's pin commit is on `main` (pull first). dev syncs it against the image that knows the key.
3. **`Promote-PRD`** — a commit at or after step 2. prd takes the image and the value in one sync.

**Removing a key** is the reverse.

1. **KubeCoderDeploy commit** — drop the key from the stage files, and from the shared default if it
   is declared there. dev then runs its still-current image against a ConfigMap missing a field its
   model defaults, so it boots.
2. **KubeCoder push** — retire the field; Build-Main's pin commit rolls dev onto an image that no
   longer declares it.
3. **`Promote-PRD`** — a commit at or after step 2.

Both orderings are legal **only because the key defaults**. The reverse of either lands an unknown
key on a model that does not define it, and `extra="forbid"` rejects that before any default is
consulted. A promotion between steps 1 and 2 of either is legal for the same reason: it moves prd to
the intermediate state dev already booted on.

`digestRegistries` is a key of this shape: its model default, an empty list, resolves nothing, so a
controller that knows the key runs on a stage whose chart does not yet name a registry and composes
every image as written.

### What the ordering closes, and what it does not

It closes the **refuse-to-start** window: no crashlooping new ReplicaSet, no pod that never goes
Ready, no stage left without a controller while it waits for the other repo.

It does **not** make the pair atomic on dev. On add, dev runs the new image on the key's *model
default* between steps 1 and 2; on remove, dev runs without whatever the key fed between steps 1
and 2. prd runs that interval too when a promotion lands between the steps. Both are behaviour
intervals, so the default has to be a **safe resting value**, not a placeholder written to satisfy
the model.

And it vouches for the key's **presence**, never its value. The models validate what they accept —
`exposure.dnsSuffix` against RFC 1123, each annotation map's keys and value templates, each
`kubeconfigs` entry ([config-model.md](../../controller/docs/config/config-model.md#startup-guards))
— so a key that defaults still refuses startup on a value they reject, in every stage whose ConfigMap
it reaches. Ordering closes nothing there; the render-load check before the push does
([cross-repo-tasks.md](../conventions/cross-repo-tasks.md)).

### When the default is already the value

A key whose model default *is* what a stage should run needs only step 1. From the moment an image
knows the key, that stage boots on the default and behaves exactly as it did before the key existed
— so step 2 adds an explicit declaration rather than a behaviour change, and leaving it outstanding
leaves nothing half-landed. This is the shape a key extracted from a hard-coded literal takes: the
extracted value becomes the default, and the chart only has to catch up before that default is
dropped or changed, at which point the ordering above applies in full.

## A required, no-default key: the residual window is dev's

For a key that cannot default, no ordering closes the window on dev: the two halves are two commits,
and one of the two intermediate states is always a controller that refuses to start. **Least bad is
the code first and the value straight after**: push KubeCoder, and push the KubeCoderDeploy commit
the moment Build-Main's pin commit lands. The window then lasts as long as that push takes to sync,
where the reverse order holds dev down for a whole Build-Main.

prd has no such window: promote a commit at or after both, and prd's one sync takes the image and
the value together. Promoting the pin commit alone puts prd in the window, so promote only once dev
is healthy on both halves.

Expect a transient crashlooping new ReplicaSet and a dev with no controller as the normal shape of
the window, and **verify the heal explicitly** afterwards — the new controller ReplicaSet pod
Running with every container ready and the live ConfigMap carrying the change
([deploy-hazards.md](deploy-hazards.md)).
`externalBaseUrl` and `internalBaseUrl` are this case as it stands: required, no default, and
chart-delivered.
