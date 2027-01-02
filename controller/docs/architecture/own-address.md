# KubeCoder's own address (D325)

What KubeCoder is reached at from outside the cluster, and so what every link that it gives out to
itself starts with: the three [open redirects](redirect-routes.md) and the operator manual's address.
`OwnAddress` (`own_address.py`) holds that address and builds all four links. `build_context` makes
the one instance that the projection, the pod composer and the routes read ([wiring.md](wiring.md)),
so no two of them can disagree about where KubeCoder is.

## Where the address comes from

- **`externalBaseUrl`, where the deployment sets one.** It is the deployment's own word, and nobody
  looks at the Service then.
- **The load balancer, where it sets none.** An installer learns KubeCoder's address only once the
  chart is installed, so nothing asks them for it. The links then start with `http://` and the first
  IPv4 address that the load balancer gave KubeCoder's own Service. `KUBECODER_EXTERNAL_SERVICE`
  ([settings.md](../config/settings.md)) names that Service. It is a variable and no config key,
  because the chart that makes the Service knows its name and an installer has nothing to say about
  it. The link carries no port, so the Service has to answer on port 80.
- **Nothing, while there is neither.** Every link is then `None`, never one that leads nowhere, and
  KubeCoder runs as it otherwise does. A deployment that names no Service and sets no
  `externalBaseUrl` stays in this state: that is neither refused nor logged.

An IPv6 address counts as none, as [an environment's](../kubernetes/env-exposure.md) does.

## It is followed, not read once

The [watch](../state/watch.md) hands each state of that Service to `OwnAddress.observe`. An event that
changes the address drives the change hook for every environment, since each one's links to KubeCoder
start with it; one that leaves it alone drives nothing. A link is built when it is asked for, so an
address that comes late or changes is in the next projection and the next composed pod with no
restart. What a pod holds is as old as the pod
([`KUBECODER_MANUAL_URL`](../kubernetes/pod-env.md#the-dev-containers-platform-block)).

## `GET /address` tells it

Two programs outside this process need the address, and neither reads the cluster: the `manual`
container beside the controller, which writes it into what it serves
([operator-manual.md](../../../docs/conventions/operator-manual.md)), and the bot, whose welcome
links the manual ([navigation.md](../../../bot/docs/ux/navigation.md)). Each asks only where the
deployment handed it no address. The route carries no guard ([auth.md](auth.md)).
