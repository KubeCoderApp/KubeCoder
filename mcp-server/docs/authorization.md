# The two authorization legs

The adapter sits between an autonomous MCP client and the controller REST boundary, so it
authenticates in two directions and the two are asymmetric. It **holds** a very powerful credential
southbound, and it **checks** a much narrower one northbound.

## South — adapter → controller

The adapter authenticates to the controller with a credential of its **own**, which ① resolves to the
named `mcp` client. Naming the clients buys identity, not scoping: the adapter's credential is as
unrestricted as the bot's, and what it gains over a shared one is that it can be revoked on its own
([controller auth.md](../../controller/docs/architecture/auth.md)).

Behind that credential the adapter can create and delete **any** environment, and through sessions it
can run arbitrary commands in an env pod — including pushing to origin, which rolls a deploy. That is
a wide blast radius for an unattended consumer, and it is a deliberate homelab trade-off rather than
an oversight: the alternative is per-client scoping in the controller, which is a much larger change
than the adapter itself.

Because the south credential is not narrowed, **the north leg is the whole boundary.** Anything that
can reach the adapter's `/mcp` path with the right bearer wields it.

## North — MCP client → adapter

The client is a *different pod*. The in-pod worker MCP server can rely on a **loopback bind**,
because its client is the Claude process in the same pod; nothing equivalent is available here, so
the adapter enforces an inbound bearer of its own.

It is a static shared token read from `KUBECODER_MCP_AUTH_TOKEN`
([configuration](configuration.md)), compared on every request by the gate described in
[transport](transport.md). The deployed chart always provides it, from an ESO-backed Secret carrying
its own leaf — so on a running KubeCoder the gate is always on, and there is no NetworkPolicy doing
the job instead. The chart is in `/work/HelmCharts/charts/kubecoder/`; the general secret rule is
[secrets.md](../../docs/conventions/secrets.md).

The code still tolerates the token being **unset**, in which case the gate is simply not installed.
That path exists for running the adapter locally against a throwaway controller. It is not a
deployment posture: unset in a cluster means the adapter's south credential is reachable by anything
that can resolve the Service.

The north token is a single static string with no rotation, no per-client identity and no audit
trail. Do not grow one inside the adapter — a principal model belongs behind ①, in the controller,
where the credential's authority is actually defined.
