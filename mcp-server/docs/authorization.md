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
can reach the adapter's `/mcp` path with a credential the north gate admits wields it.

## North — MCP client → adapter

The client runs outside this pod — elsewhere in the cluster, off it entirely, or in an env pod
granted the `fleetAdmin` capability
([fleet-admin.md](../../docs/platform/fleet-admin.md)). The in-pod worker MCP server can rely on a
**loopback bind**, because its client is the Claude process in the *same* pod; nothing equivalent is
available here — every client of this adapter arrives over the network, an env pod's included — so
the adapter checks an inbound credential of its own.
Whichever shape it runs, **one** gate makes that decision — never two stacked
([transport](transport.md)).

Two principals are admitted, and neither is a phase of the other:

- **The static shared token** read from `KUBECODER_MCP_AUTH_TOKEN`
  ([configuration](configuration.md)) — a single string with no rotation, no per-client identity and
  no audit trail. It is permanent rather than interim: an unattended in-cluster consumer cannot drive
  an interactive browser flow, so no OAuth shape serves it. The deployed chart always provides it,
  from an ESO-backed Secret carrying its own leaf — so on a running KubeCoder the gate is always on,
  and there is no NetworkPolicy doing the job instead. It is also what a `fleetAdmin` environment is
  handed, by reference to that same Secret: the gate admits a **token**, not an environment, so such
  an environment's reach is fleet-wide and indistinguishable from any other holder's. The chart is in
  `/work/HelmCharts/charts/kubecoder/`; the general secret rule is
  [secrets.md](../../docs/conventions/secrets.md).
- **A JWT the configured authorization server issued** (D242), admitted only when its `sub` is listed
  in `KUBECODER_MCP_ALLOWED_SUBJECTS` — the adapter's mirror of the bot's chat-id allow-list (D040).
  An empty list admits no JWT at all. This principal carries what the static token lacks: an admitted
  request is logged with its subject and its client.

The code still tolerates the static token being **unset** with no authorization server configured, in
which case the gate is simply not installed. That path exists for running the adapter locally against
a throwaway controller. It is not a deployment posture: unset in a cluster means the adapter's south
credential is reachable by anything that can resolve the Service.

## The north leg takes an optional authorization server (D242)

Give the adapter an issuer, a key-set URL, an audience, its own public URL and one scope and it is
an **OAuth 2.1 resource server**: it validates the issuer's JWTs itself — signature, an asymmetric
algorithm, `iss`, `aud` and expiry — against that issuer's published signing keys. Give it none of
them and it runs the static-token shape alone, which is what a deployment without an authorization
server keeps doing. An external authorization server is therefore an **optional** dependency of
KubeCoder ([dependencies.md](../../docs/platform/dependencies.md)).

Nothing about it is tied to a product. The adapter reads those five values and does standard JWT
validation against them; registering a connector's client, and binding `aud` to the configured
audience on the tokens issued for it, are the deployment's business ([deployment](deployment.md)).
The audience is a **resource identifier — the adapter's own public URL — never a client id**,
because an ID token's `aud` *is* the client id and an adapter configured with one would accept ID
tokens as access tokens. The whole authorization contract is four facts: the audience matches, the
token carries the configured scope, the subject is allow-listed, and the token names the client it
was issued to — `client_id`, or the `azp` an issuer that predates RFC 9068 emits instead.

**The scope is not optional configuration** but the fifth member of the all-or-nothing set
(D255, [configuration](configuration.md)). A hosted connector requests the scopes the resource
advertises, alongside whatever it asks for on its own account — `offline_access` among them; told
none, it falls back to asking the authorization server for every scope that server lists, a request
most refuse before any login. An adapter advertising no scope would therefore turn
away the very client this dependency is taken for, so it always advertises the one configured and
the SDK's gate always requires it. The static bearer carries it by construction, since nobody issues
it one.

**One token is the only count that can work.** The gate tests the configured string for exact
membership in the token's `scope` claim split on whitespace, so a space-separated value is a required
scope no JWT can ever carry: the sign-in completes and every call comes back `403`
`insufficient_scope`, while the static bearer keeps answering `200` and points the diagnosis at the
authorization server. The adapter therefore refuses that shape at startup rather than at the first
call ([configuration](configuration.md)).

**The signing keys are fetched on demand and cached**, never prefetched at startup: the verifier
fetches the key set when a token names a `kid` it does not hold, caches it for five minutes, and
starts at most one fetch per minute. That throttle is what an internet-facing gate needs — a caller
holding no credential at all can present `kid=garbage` and would otherwise cost one outbound fetch
per request. It governs how often a fetch *starts*, never whether a miss may **wait** for one: a
miss arriving while a fetch is in flight joins it and reads its result, and only a miss inside the
interval with nothing running is refused without fetching. Every failure path refuses — an
unreachable issuer, a key set that will not parse and an unknown `kid` alike answer `None`, which
the gate turns into a refusal ([transport.md](transport.md)), never an exception and never an
admission.

The reason to take the dependency is a client that cannot be handed a bearer at all: a hosted MCP
connector offers an OAuth client id and secret and no header field. Serving one puts the north leg
**on the internet**, in front of the same listener the in-cluster consumer dials. Two risks follow,
and both are **accepted rather than mitigated**:

- **Every principal the gate admits wields the unrestricted south credential.** The allow-list is
  admission, not scoping: an allow-listed subject can do everything the adapter can do, which is
  everything ① can do. Narrowing that authority is the controller change described above, and
  per-client identity on the north leg does not stand in for it.
- **The static token is reachable from the internet too.** No `Host`-based split holds it to the
  intranet, because that split would have to happen where the SDK's `TokenVerifier` protocol cannot
  see the request. What holds the line instead is that the token is a high-entropy secret the
  operator seeds and can revoke on its own.
