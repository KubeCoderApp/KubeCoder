# HTTPS edge offload

A manifest port can opt into HTTPS edge offload (`sslOffload: true`, valid only on an `http` port): the
home nginx terminates TLS for `<port-name>.<env-id>.home` and forwards plain HTTP to the env, so the
app absorbs no certificate (D086). The controller realises this with a per-port **front Service**,
separate from the env's main LoadBalancer Service.

## Front Services

For each offloaded port, `PodComposer` emits a ClusterIP "front" Service that selects the env pod and
carries exactly three nginx annotations — `server-name: <port-name>.<env-id>.home`, `enable-ssl: yes`,
and `target-port: <port>` (no `is-public`, so it's intranet-only step-ca; no explicit DNS hostname,
which nginx derives from `server-name`). The offload host is derived once in `naming.offload_host` and
reused both for the `server-name` annotation and for the port's read-model `url`, so the cert/routing
host and the surfaced URL cannot drift.

A front Service carries a third **marker label** (`kubecoder.local/front-service`, value = the port
name) in addition to the two managed labels. The marker is load-bearing: the [watch](../state/watch.md)
filters marked Services out of the env's main-Service cache slot (they have no LB IP/DNS), and the
controller enumerates/deletes an env's front Services by the env-id + marker selector.

## Reconciled as a set, never restart-worthy

`reconcile_front_services` converges an env's front Services to exactly the currently-offloaded ports,
keyed by object name: create when absent, else read-modify-write the annotations + ports in place
(preserving the allocated `clusterIP`), and delete every existing front Service not in the desired set
(`desired=[]` removes them all when offload is turned fully off). Front Service object names include a
64-bit hash of the domain-separated `env-id/port-name` so two different envs' names can never collide
(the reconcile is create-or-**replace** by name). Front Services are a Service-layer concern only — they
are **never** a [restart-fingerprint](../lifecycle/sync.md) member, so an offload change never forces a
pod restart; a non-restarting sync converges them directly.
