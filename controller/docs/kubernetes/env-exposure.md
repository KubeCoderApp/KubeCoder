# Naming and exposing an environment

An environment is reached at a DNS name where the deployment has DNS for it, and at the IP address
of its LoadBalancer Service where it has none. The name is the controller's to derive, and the
annotations it stamps on the Services it creates are what publish it: the env-tier LoadBalancer
Service carries what the deployment's DNS provider reads, and each offloaded port's front Service
carries what its HTTPS proxy reads. All the deployment supplies is the `exposure` block of the config
file ([config-model.md](../config/config-model.md)) — a DNS suffix and two annotation maps, each of
them optional (D245); everything else derives from the env-id. The front Services' own shape, their
marker label and their set reconcile are [https-offload.md](https-offload.md), and the client that
applies both kinds is [imperative-client.md](imperative-client.md).

## One host, and one place that works it out (D323)

`env_shape.reached_at` alone decides what an environment is reached at: its DNS name where
`exposure.dnsSuffix` is set, else the IPv4 address that its Service's load balancer gave it, else
nothing. Everything that shows a link, or the share, takes that answer:

- `endpoints.host` on the read model, which the bot and the desktop extension go by for the share, and
  the `url` of each port there ([reconcile-from-cluster.md](../state/reconcile-from-cluster.md));
- the deep link `ssh/open` redirects to
  ([redirect-routes.md](../architecture/redirect-routes.md#sshopen--the-same-shape-over-the-ssh-transport-d089));
- `host` and the ports in the pod's own file ([env-configmap.md](env-configmap.md));
- the env's HTTPS certificate, which is for that one host
  ([https-certificates.md](../state/https-certificates.md)).

So a client never builds a link on `dnsName` or `loadBalancerIP`, which are on the wire beside it as
facts of their own.

**While there is no host there is no link**, and never a broken one: the URLs are `null`, and a
running environment says on its card that it has no address
([issues-channel.md](../state/issues-channel.md)). The address is read off the watch's snapshot at each
projection, so one that comes late or changes is in the next frame, with no restart.

**An IPv6 address counts as none.** By another project's measurement, Telegram refuses a whole
message for one button that links to one, so `LiveService.ipv4` is the first IPv4 address whatever
order they come in, where `load_balancer_ip` is the first of either family.

## The suffix is configured, the names are derived

`exposure.dnsSuffix` is optional, and a missing one and an empty one mean the same: no environment has
a name. It is authored **without** the joining dot — `naming` supplies it. Two derivations join it,
each answering `None` without one, and both take it as a keyword-only argument, so no site can mint a
host without saying where the suffix came from:

- `naming.dns_name` → `<env-id>.<dnsSuffix>`, the environment's own host;
- `naming.offload_host` → `<port-name>.<env-id>.<dnsSuffix>`, an offloaded port's edge host.

Between them they are the whole of the environment's name on the network: the host above, the
`{host}` substituted into both annotation maps below, the `dnsName` on the read model, the link of an
offloaded port that a proxy serves ([https-offload.md](https-offload.md)), and the key id and dotted
principal of the env's SSH host certificate
([ssh-host-identity.md](../state/ssh-host-identity.md)).

The suffix itself is also what KubeCoder's own root certificate is limited to, beside the private
addresses. So another suffix takes another root, which people install again
([certificate-authority.md](../state/certificate-authority.md#one-root-for-each-suffix-all-kept)).

**What needs a name refuses the controller's start without a suffix**: an `sshd.stepCa` block, whose
certificates hold the name, and a template of either annotation map that names `{host}`, in whatever
form `str.format` fills in. No address stands in for the name there, because what reads such an
annotation publishes or routes a name. A template without `{host}` needs no suffix and is stamped as
ever.

A suffix that is set is what every one of those joins is built on, so it is **validated at load**
rather than passed through verbatim like `timezone`: lowercase RFC 1123 labels, dotted, with no leading or
trailing dot of its own, and within RFC 1123's length bounds — no label over 63 characters, nothing
over 253 whole. Those bounds are on **what the deployment authors**; the `<env-id>.<suffix>` a
naming site joins is longer than the suffix and is bounded nowhere (`naming.offload_host`). The
suffix reaches SSH certificate principals and edge hostnames, where a bad value — one carrying the
joining dot, no DNS name at all, or a label longer than a resolver accepts — would surface as a
failed TLS or SSH handshake on a live cluster rather than as a refused deploy.

## Two annotation maps, one per Service kind

Both are `annotation-key: value-template` maps, and each is stamped on exactly one kind of Service:

| Key | Stamped on | Placeholders |
| --- | --- | --- |
| `exposure.serviceAnnotations` | the environment's LoadBalancer Service | `{host}` |
| `exposure.frontServiceAnnotations` | each offloaded port's front Service | `{host}`, `{port}` |

`{host}` is that Service's own DNS name from above; `{port}` is the offloaded port number and exists
only on a front Service, which is the one Service whose annotations name a port at all.

**Both default to empty**, and a map that is absent or empty stamps nothing of the controller's own
on that kind. Nothing then publishes the environment's name, unless the deployment sees to it some
other way, and no proxy serves an offloaded port: no default could do either, since every key belongs
to the provider that reads it. With a DNS controller that reads `dns.example.com/hostname`, the env
Service's map holds `dns.example.com/hostname: "{host}"`, and a proxy that reads annotations gets
its server name and its `{port}` from the front Service's map the same way. A front map that holds
anything, beside a suffix, is also what tells the controller that there is such a proxy. Without one
KubeCoder makes the certificates itself and the env's worker ends the HTTPS
([https-offload.md](https-offload.md#two-ways-and-one-condition-between-them)).

**Which provider publishes an environment is the deployment's choice, not the controller's.**
Pointing an install at external-dns, at a different proxy, or at neither is a config change and never
a code change — which is the whole reason the vocabulary is a template map rather than three literal
keys in the composer.

Each map is **validated at load by trial-rendering it**: every key must be a Kubernetes qualified
name — an optional DNS-subdomain prefix and a `/`, then a 1..63-character name of alphanumerics,
`-`, `_` and `.`, starting and ending alphanumeric — and every template must `format` against the
placeholders its own map owns, each bound to a sentinel. A template that does not render refuses
startup, `{port}` on the env Service map included, since that Service publishes every port the
environment exposes and has no single one to substitute. Rendering rather than parsing the
placeholders out is what catches the shapes a parse reads as well-formed:
`Formatter().parse` reports a replacement field nested in a format spec as part of the spec, so it
sees `{host:{port}}` as naming `host` alone. A mis-authored template or key therefore costs one
deploy rather than every composition from then on.

## Stamped by merge, on every reconcile

Both kinds go through one helper, `_merge_service_annotations`. A Service that does not exist yet is
created carrying the rendered map; one that already exists has the rendered map **merged into** the
annotations the live object carries.

Merge rather than replace (D246), because the controller does not own the whole annotation map: a
load balancer adds its own, as MetalLB stamps `metallb.io/ip-allocated-from-pool` on every env
LoadBalancer Service, beside the controller's own keys, and a replace would strip it on the next
reconcile. The cost of that choice is stated rather than worked around — **a key the deployment
stops configuring is not removed from Services that already carry it**, so retiring one is an edit
on the live objects.

Re-stamping on every reconcile is what lets a changed suffix or template reach an environment
that already exists. Its next bring-up — a [restart](../lifecycle/restart.md), a Stop then a Start, or
the deployment's [upgrade roll](../lifecycle/upgrade-roll.md) — pushes the freshly rendered
annotations onto the Service it already has, alongside the freshly composed `spec.ports`.

## The DNS name is derived, never read back

The `dnsName` on the read model is `naming.dns_name` of the env-id and the configured suffix, `null`
without one, and it is computed whatever the cluster holds — including for an environment whose live
Service sits in the watch cache. That snapshot carries the load balancer's addresses and nothing else;
no code path reads a hostname back off an annotation ([watch.md](../state/watch.md)).

The one-way direction is the point. The annotation is an *output* of this derivation, so reading it
back would make the read model depend on the controller being able to parse whichever vocabulary the
deployment configured — exactly what the two maps make none of its business. It also removes a
difference an operator could see for no reason: an environment whose Service has not been created
yet and a running one answer with the same name.
