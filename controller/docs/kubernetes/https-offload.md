# HTTPS for a port that asks for it

A manifest port asks for HTTPS with `sslOffload: true`, valid only on an `http` port (`https` already
means the app serves its own TLS). The program behind it speaks plain HTTP and absorbs no certificate
(D086). Who ends the TLS depends on the deployment: its HTTPS proxy where it has one, and the env's worker
where it has none. For the proxy the controller composes a per-port **front Service**, separate from the
env's main LoadBalancer Service.

## Two ways, and one condition between them

`ExposureConfig.has_https_proxy` decides, for the whole deployment. Two settings together say that there is
a proxy: a DNS suffix to name the port's host under, and an `exposure.frontServiceAnnotations` that holds
anything, since that map is what a proxy reads.

| | with an HTTPS proxy | without one |
| --- | --- | --- |
| the link (`env_shape._offloaded_port_url`) | `https://<port-name>.<env-id>.<dnsSuffix>`, with no port | `https://<host>:<port>`, on what the env is reached at ([env-exposure.md](env-exposure.md)) |
| the TLS ends at | the proxy, which forwards to the front Service | the worker ([its https capability](../../../worker/docs/capabilities/https.md)) |
| the env Service leads the port to | the program's own number | a number of the worker's |
| the certificate | the proxy's | KubeCoder's own ([https-certificates.md](../state/https-certificates.md)) |
| plain `http` on the port | the program answers | it is led on to `https`, and never reaches the program |
| ports that can ask, per env | any number | 40 |

**The link is always `https`.** A port asks for HTTPS because its page needs what a browser gives over HTTPS
alone, such as Web Serial, so its link is never downgraded to plain HTTP. Without a host there is no link.
With one it is there also while the worker has no certificate, and the env's card says what is wrong
([issues-channel.md](../state/issues-channel.md)).

## The worker's numbers

Without a proxy `https_ports` in `podcomposer.py` gives each port that asks a number in the pod, out of
`HTTPS_PORTS`, 44560 to 44599, in the manifest's order. Three places go by that one list: `httpsPorts` in
[the env file](env-configmap.md), the dev container's ports, and the `targetPort` of the env Service.

- **The program keeps its own number**, so inside the pod, at the pod's own address and through the front
  Service it goes on answering in plain. The env Service leads to the worker for a caller inside the cluster
  as well.
- **Only the port that asks leads there.** A `udp` port may have the same number, and leads to its program.
- **More than 40 is a refused manifest** (`validate_https_ports`,
  [manifest-guards.md](../lifecycle/manifest-guards.md)). It is the controller's check and not the manifest
  model's, since with a proxy there is no limit.
- No manifest can declare one of these numbers itself: they are in the range that KubeCoder keeps
  ([manifest-validation.md](../../../packages/kubecoder-contracts/docs/manifest-validation.md#kubecoders-own-ports)).

The front Service below is composed for a port that asks in both cases.

## Front Services and their marker label

For each offloaded port, `PodComposer` emits a ClusterIP front Service that selects the env pod,
exposes that port as a plain-HTTP upstream, and carries the deployment's `frontServiceAnnotations`
with the port's own host and number substituted — the edge vocabulary, its defaults and the rule that
they are merged rather than replaced are [env-exposure.md](env-exposure.md). The host itself is
derived once in `naming.offload_host` and reused for both that annotation and the port's read-model
`url` where a proxy serves it, so the cert/routing host and the surfaced URL cannot drift.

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
