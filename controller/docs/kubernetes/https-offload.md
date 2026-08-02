# HTTPS edge offload

A manifest port opts into HTTPS edge offload with `sslOffload: true`, valid only on an `http` port
(`https` already means the app serves its own TLS): the home nginx terminates TLS for
`<port-name>.<env-id>.home` and forwards plain HTTP to the env, so the app absorbs no certificate
(D086). The controller realises this with a per-port **front Service**, separate from the env's main
LoadBalancer Service.

## Front Services and their marker label

For each offloaded port, `PodComposer` emits a ClusterIP front Service that selects the env pod and
carries exactly three nginx annotations — `server-name: <port-name>.<env-id>.home`, `enable-ssl: yes`
and `target-port: <port>`. There is deliberately no `is-public` (absent means intranet-only step-ca)
and no explicit DNS hostname (nginx derives it from `server-name`). The host itself is derived once in
`naming.offload_host` and reused for both the `server-name` annotation and the port's read-model
`url`, so the cert/routing host and the surfaced URL cannot drift.

Beyond the two managed labels every per-env object carries, a front Service carries a third **marker
label**, `kubecoder.local/front-service`, whose value is the port name. The marker is load-bearing in
three places: the [watch](../state/watch.md) skips marked Services in both resync and event handling,
so a front Service never lands in — and wipes — the env's main-Service cache slot (it shares the
`homelab.local/env-id` label but has no LB IP or DNS) and never fires a spurious reconcile; the
set-reconcile below enumerates an env's front Services by an env-id-plus-marker selector; and
teardown deletes them by the same selector, which it must, because their object names are
generated. That selector is doubly scoped, so it can match neither the main Service (no marker)
nor a peer env.

Front Service object names are `<env-id prefix>-<16 hex>`, the hex a hash of the domain-separated
`env-id/port-name`. A plain `<env-id>-<port-name>` can overflow the 63-character limit, and the
reconcile below is create-if-absent-else-**replace** by name, so the hash is what keeps two different
envs' names from colliding on one object.

## Reconciled as a set, never restart-worthy

`reconcile_front_services` converges an env's front Services to exactly the currently-offloaded ports,
keyed by object name: create when absent, else read-modify-write the annotations and ports in place
(preserving the allocated `clusterIP`), then delete every existing front Service not in the desired
set. It is a set operation rather than a per-port apply because turning offload off leaves nothing
behind to key on — the straggler is only discoverable by enumerating what the marker selects, and
`desired=[]` removes them all. Bring-up and every non-restarting sync call it; a full sync converges
them through the restart's own bring-up instead, so nothing double-reconciles.

Front Services are a Service-layer concern only. They are **never** a
[restart-fingerprint](../lifecycle/sync.md) member, so an offload change converges directly and never
forces a pod restart.
