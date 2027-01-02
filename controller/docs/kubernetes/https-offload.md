# HTTPS edge offload

A manifest port opts into HTTPS edge offload with `sslOffload: true`, valid only on an `http` port
(`https` already means the app serves its own TLS): where the deployment has an HTTPS proxy, that edge
terminates TLS for the port's own host, `<port-name>.<env-id>.<dnsSuffix>`, and forwards plain HTTP to
the env, so the app absorbs no certificate (D086). The controller realises this with a per-port **front
Service**, separate from the env's main LoadBalancer Service.

## The link is https, with an edge and without one

A port asks for offload because its page needs what a browser gives over HTTPS alone, such as Web
Serial, so its link is never downgraded to plain HTTP. `env_shape._offloaded_port_url` gives it one
of two forms:

- **`https://<port-name>.<env-id>.<dnsSuffix>`, with no port, where an edge serves it.** Two settings
  together say that one does: a DNS suffix to name the host under, and an
  `exposure.frontServiceAnnotations` that holds anything, since that map is what such an edge reads.
- **`https://<host>:<port>` everywhere else**, on what the environment is reached at
  ([env-exposure.md](env-exposure.md)) and with the port's own number, or no link while there is no
  host. KubeCoder terminates no TLS itself and the program there speaks plain HTTP, so this link does
  not open.

The front Service below is composed for an offloaded port in both cases.

## Front Services and their marker label

For each offloaded port, `PodComposer` emits a ClusterIP front Service that selects the env pod,
exposes that port as a plain-HTTP upstream, and carries the deployment's `frontServiceAnnotations`
with the port's own host and number substituted — the edge vocabulary, its defaults and the rule that
they are merged rather than replaced are [env-exposure.md](env-exposure.md). The host itself is
derived once in `naming.offload_host` and reused for both that annotation and the port's read-model
`url`, so the cert/routing host and the surfaced URL cannot drift.

Beyond the two managed labels every per-env object carries, a front Service carries a third **marker
label**, `kubecoder.local/front-service`, whose value is the port name. The marker is load-bearing in
three places: the [watch](../state/watch.md) skips marked Services in both resync and event handling,
so a front Service never lands in — and wipes — the env's main-Service cache slot (it shares the
`homelab.local/env-id` label but is ClusterIP, so it carries none of the LB IP that slot holds) and
never fires a spurious reconcile; the set-reconcile below enumerates an env's front Services by an
env-id-plus-marker selector; and teardown deletes them by the same selector, which it must, because
their object names are
generated. That selector is doubly scoped, so it can match neither the main Service (no marker)
nor a peer env.

Front Service object names are `<env-id prefix>-<16 hex>`, the hex a hash of the domain-separated
`env-id/port-name`. A plain `<env-id>-<port-name>` can overflow the 63-character limit, and the
reconcile below is create-if-absent-else-**replace** by name, so the hash is what keeps two different
envs' names from colliding on one object.

## Reconciled as a set, on every bring-up

`reconcile_front_services` converges an env's front Services to exactly the currently-offloaded ports,
keyed by object name: create when absent, else replace its `spec.ports` and merge its annotations
onto the live object in place (preserving the allocated `clusterIP`), then delete every existing
front Service not in the desired set. It is a set operation rather than a per-port apply because
turning offload off leaves nothing behind to key on — the straggler is only discoverable by
enumerating what the marker selects, and `desired=[]` removes them all. **Bring-up is its only
caller**, and it calls it unconditionally, so a [restart](../lifecycle/restart.md) converges the
front Services through its own bring-up like everything else it applies — there is no Service-layer
path that converges them without one.
