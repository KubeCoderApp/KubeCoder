# OAuth sign-in for the MCP adapter

[The MCP adapter](automation.md#the-mcp-adapter) takes two kinds of credential: a bearer token, or
an OAuth sign-in by a person. This page is the whole setup for the second — what an authorization
server has to hold, which chart values the adapter needs beside it, the same setup written out for
Keycloak, and the settings the connector at the other end needs.

It is done once, by whoever deployed KubeCoder, in three places: the authorization server's admin
console, the chart's values, and the client that will connect. The adapter needs a public hostname
before any of it applies — without one it is reachable inside the cluster only.

## What the two ends have to agree on

Four values are written twice, once on each side, and they have to match exactly:

| | On the authorization server | In the chart |
| --- | --- | --- |
| The issuer | its own issuer identifier | `mcp.oidc.issuerUrl` |
| The signing keys | where it publishes them | `mcp.oidc.jwksUrl` |
| The audience | bound onto every access token issued to the client | `mcp.oidc.audience` |
| The scope | a scope of that name, assigned to the client | `mcp.oidc.scope` |

Two more are KubeCoder's alone: `mcp.oidc.publicUrl`, the URL a client dials, and
`mcp.oidc.allowedSubjects`, the accounts admitted once they have signed in.

### What the authorization server has to hold

- **A confidential client** for the connector: the authorization-code flow, a client secret you can
  read, and the connector's callback address among its valid redirect URIs.
- **An audience binding**, so every access token issued to that client carries the adapter's own
  public URL in `aud`. That URL, never the client id — an ID token's `aud` *is* the client id, so a
  client id configured as the audience would admit ID tokens as access tokens.
- **A scope** named the same as `mcp.oidc.scope`, assigned to the client, and echoed in the access
  token's `scope` claim.
- **The subject id** of everyone who will sign in — the `sub` claim's value.

The issuer's OpenID discovery document, at `<issuer>/.well-known/openid-configuration`, carries the
issuer identifier and the signing-key URL to copy into the chart.

### What the chart needs

```yaml
mcp:
  oidc:
    issuerUrl: <the issuer identifier>
    jwksUrl: <where the issuer publishes its signing keys>
    audience: https://<the adapter's hostname>/mcp
    publicUrl: https://<the adapter's hostname>/mcp
    scope: <the scope name>
    allowedSubjects: ["<a sub claim value>"]
```

**The five `mcp.oidc` values above `allowedSubjects` are one set.** Set all five and the adapter
admits IdP-issued tokens beside its bearer token; leave the whole block unset and it keeps the
bearer token alone. Anything in between — four of the five, or one of them present but empty —
and the adapter refuses to start, naming the variables that were missing or blank.

**`scope` is one scope name, not a list.** Write `kubecoder-mcp`, never `openid kubecoder-mcp`: the
adapter requires whatever you put there as a *single* scope on every token, and no token can carry a
two-word one. A value with whitespace in it is refused at startup the same way a missing one is,
naming the setting and quoting what it was given — so you find out on the deploy rather than from a
sign-in that completes and then `403`s every call.

`allowedSubjects` is separate, and it starts empty. Empty is a valid setting that refuses every
JWT: the bearer token carries on working, and a sign-in that succeeded at the authorization server
still comes back `401` until the account's `sub` is in the list.

### Checking the adapter's end

With the values in place the adapter publishes its protected-resource metadata on its public host —
`<adapter-host>` below, with `<issuer>` standing for the issuer identifier:

```
$ curl -s https://<adapter-host>/.well-known/oauth-protected-resource/mcp
{"resource":"https://<adapter-host>/mcp","authorization_servers":["<issuer>"],"scopes_supported":["kubecoder-mcp"],"bearer_methods_supported":["header"]}
```

`resource` is `publicUrl`, `authorization_servers` is `issuerUrl` and `scopes_supported` is
`scope` — a client reads all three from that one document. A request carrying no credential gets a
`401` pointing at it:

```
www-authenticate: Bearer error="invalid_token", error_description="Authentication required", resource_metadata="https://<adapter-host>/.well-known/oauth-protected-resource/mcp"
```

That header is how a connector discovers where to sign in.

The same host answers `/`, `/favicon.png` and `/favicon.ico` without a credential — a one-line page
and KubeCoder's logo — so a client that hunts for an icon on the server's own host finds one there
rather than walking up to whatever the parent domain serves.

## Setting it up in Keycloak

What follows is a Keycloak setup that has produced a working connection, written against
placeholders you substitute: the Keycloak server at `https://<keycloak-host>`, the realm `<realm>`
on it that holds the client, and the adapter's public host `<adapter-host>`.

### 1. Create the client

**Clients → Create client.** Type **OpenID Connect**, Client ID `kubecoder-mcp` — the same string
you paste into the connector later.

**Capability config:** *Client authentication* **on**, *Authorization* **off**, and of the
authentication flows leave **Standard flow** the only one enabled — *Direct access grants*,
*Implicit*, *Service accounts roles* and *OAuth 2.0 Device Authorization Grant* all off.

**Login settings → Valid redirect URIs**, both of the connector's callbacks:

```
https://claude.ai/api/mcp/auth_callback
https://claude.com/api/mcp/auth_callback
```

**Web origins:** leave empty. The connector calls from Anthropic's servers, not from a browser.

Leave the access token signature algorithm at the realm default, **RS256**, and *Lightweight access
tokens* off. The adapter accepts RSA and ECDSA signatures only, so an HS\* or EdDSA algorithm here
makes it refuse every token.

There is nothing to set for PKCE. Keycloak applies it whenever the client sends a `code_challenge`,
and the connector sends one on every authorization request; the client's *Proof Key for Code
Exchange Code Challenge Method* setting only makes it mandatory, and this setup works without it.

Finally, open the **Credentials** tab and copy the client secret. It goes into the connector
together with the client id.

### 2. Bind the audience

Every access token has to carry `https://<adapter-host>/mcp` — the `audience` value — in
its `aud` claim. Keycloak does not read the authorization request's `resource` parameter, so an
**Audience** mapper is what puts it there: mapper type **Audience**, *Included Custom Audience* the
adapter's URL, *Add to access token* **on**, *Add to ID token* off. Other audiences beside it, such
as the realm's own `account`, do no harm.

Put it on the client's own dedicated scope: on client `kubecoder-mcp`, **Client scopes** tab →
`kubecoder-mcp-dedicated` → **Add mapper → By configuration → Audience**. It can equally hang off
the shared client scope from the next step; what matters is the outcome, a token issued to the
client coming out with the adapter's URL in `aud`. Without that, the sign-in completes at Keycloak
and the adapter still answers `401`.

### 3. Create the client scope and assign it

In the realm's left menu, **Client scopes → Create client scope**, named **exactly**
`kubecoder-mcp` — protocol **OpenID Connect**, **Type: None**, **"Include in token scope" on**.
Then, on client `kubecoder-mcp`, open its own **Client scopes → Add client scope**, pick
`kubecoder-mcp`, and add it as **Default**.

The name is the same string as `mcp.oidc.scope`. The adapter advertises it and requires it on every
token; the client scope with *Include in token scope* on is what puts it in the token. Skip this
step and Keycloak refuses the authorization request before it shows a login page, with
[`error=invalid_scope` naming your own scope](#errorinvalid_scope-naming-your-own-scope).

`offline_access` needs nothing: the connector appends it, and it is an Optional scope on every
Keycloak client already.

### 4. Allow-list yourself

**Users → your user → Details → the ID field** is a UUID, and that is the `sub` the adapter checks.
Put it in the chart, with the rest of the block:

```yaml
mcp:
  oidc:
    issuerUrl: https://<keycloak-host>/realms/<realm>
    jwksUrl: https://<keycloak-host>/realms/<realm>/protocol/openid-connect/certs
    audience: https://<adapter-host>/mcp
    publicUrl: https://<adapter-host>/mcp
    scope: kubecoder-mcp
    allowedSubjects: ["<your user's ID>"]
```

Everyone who signs in needs their own id in that list.

## Adding the connector

On claude.ai: **Settings → Connectors → Add custom connector**.

- **Remote MCP server URL:** `https://<adapter-host>/mcp` — the `publicUrl` value, with
  its `/mcp` path.
- Open **Advanced settings** and paste the **OAuth Client ID** (`kubecoder-mcp`) and the
  **Client Secret** from the Keycloak client's Credentials tab.

Then **Connect**, sign in at Keycloak, and you land back in the connector with KubeCoder's tools
available to it.

Hand the connector the credentials of the client you registered rather than leaving those fields
blank. A connector given none registers itself at the realm's registration endpoint instead, and
Keycloak's anonymous registration policy accepts that only from hosts on its Trusted Hosts list.

**The connector's own screens are Anthropic's**, and the field names above are the ones this setup
used; what has to reach them is the URL, the client id and the secret. Keycloak's **SSO Session
Idle** — 30 minutes by default — bounds how long the connector's refresh token stays good, so an
idle gap sends you through the sign-in again.

## When it does not work

### `Invalid scopes: openid offline_access …`, before any login page

Keycloak's authorization endpoint is refusing the request, and nothing has reached the adapter. The
scope list in the message is every scope the realm advertises, which is what a connector asks for
when the resource it is connecting to advertises none of its own. Check that the adapter's metadata
document carries `scopes_supported` — [checking the adapter's end](#checking-the-adapters-end) —
and that `mcp.oidc.scope` is the name of a single scope the realm holds. Writing the connector's
whole scope list there is not the fix: the adapter would refuse to start.

Assigning every scope in that message to the client would also make Keycloak accept the request,
and it is the wrong fix: it stamps other APIs' audiences onto the connector's tokens, making them
valid against those APIs too.

### `error=invalid_scope` naming your own scope

The scope the adapter advertises does not exist in the realm, or is not assigned to the client —
[step 3](#3-create-the-client-scope-and-assign-it). One request isolates it:

```
curl -o /dev/null -w '%{http_code} %{redirect_url}\n' \
  "https://<keycloak-host>/realms/<realm>/protocol/openid-connect/auth?client_id=kubecoder-mcp&response_type=code&redirect_uri=https%3A%2F%2Fclaude.ai%2Fapi%2Fmcp%2Fauth_callback&scope=kubecoder-mcp%20offline_access&state=probe&code_challenge=E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM&code_challenge_method=S256"
```

`200` is Keycloak's login page: the client, the redirect URI and the scope all check out. A `302`
back to the callback carrying `error=invalid_scope` means only the scope is missing.

### The sign-in completes and the adapter still answers `401`

The adapter refused the token it was handed, and its log says why — in KubeCoder's own namespace,
`kubecoder-prd` in this homelab:

```
kubectl -n kubecoder-prd logs deploy/kubecoder-mcp | grep "north leg"
```

| The log line | What to change |
| --- | --- |
| `refused a JWT — subject '…' is not allow-listed` | that `sub` belongs in `allowedSubjects` — [step 4](#4-allow-list-yourself) |
| `refused a JWT — <what the token failed on>` | the token's issuer, audience or expiry; an audience complaint points at [step 2](#2-bind-the-audience) |
| `refused a JWT — algorithm '…' is not accepted` | the client is signing with something other than RSA or ECDSA |
| `refused a JWT for subject '…' — it carries neither client_id nor azp` | the token names no client it was issued to |
| `refused a bearer that is neither the static token nor a JWT` | what arrived was not a token this adapter knows |

The adapter's startup line names the gate it came up with and the scope it requires:

```
mcp adapter config loaded: controller=…, client-token=set, north-gate=oidc, oidc-scope=kubecoder-mcp, static-bearer=set, bind=0.0.0.0:8080
```

`north-gate=oidc` means all five values were present and the scope among them was a single name. A
partial set never reaches this line, and neither does a scope with whitespace in it — the adapter
exits at startup instead, naming what was missing, blank or multi-valued.
