# The https capability

Where the deployment has no HTTPS proxy, the worker ends the HTTPS of the env's ports that ask for it and
passes plain HTTP on to the program. `capability.Https` is two files: `internal/capability/https.go`, the
certificate and its end, and `httpsport.go` beside it, the listeners and what they answer. The contract is in
[worker-api.md](../../../docs/api/worker-api.md#capability-https), and who decides whether there is a proxy
is [the controller's](../../../controller/docs/kubernetes/https-offload.md).

**D327 — the worker ends it, and the program never answers such a port in plain from the network.** The
worker is in every pod already, so nothing is added to an env for it, and the pod that holds a certificate's
key is the one that the certificate is for. A port asks for HTTPS because its page needs it, and a page that
opens in plain lacks that without saying why. So a plain request is led on to HTTPS, and without a
certificate it gets a short notice in place of the page. Whoever wants the plain page back takes `sslOffload`
off the port.

The input contract's `httpsPorts` is the whole gate. With an empty list the capability is permanently
`disabled`, `Run` returns at once and the certificate's route answers `409 capability-unavailable`. It is **no
setup step and never gates `/readyz`**, and it doesn't hang on the `sshd` block.

## The certificate

The controller makes it and pushes it with its key
([https-certificates.md](../../../controller/docs/state/https-certificates.md)). One does for all of the env's
ports. Both stay in memory and are in no file, so a restarted worker starts at `awaiting-certificate`.

`SetCertificate` checks the push before it takes it, and a refused one leaves the certificate from before in
place. The key has to be the certificate's, each certificate of the chain signed by the next, and the chain at
least two long, since a browser knows the root alone. It has to be for exactly one host, which `/status`
reports, and not have ended.

**Its end is acted on and not only checked.** `watchEnd` drops a certificate when it ends, closes the HTTPS
connections that are open and pokes `status-changed`: a WebSocket or a streamed answer would otherwise go on
past it. Another certificate that comes in time closes none. TLS session tickets are off, since a resumed
session keeps the certificate it began with.

## One number for both

A port has one number, so HTTPS and plain HTTP come in on the same listener. `handOn` reads a connection's
first byte and hands the connection to one of two servers: `0x16` opens a TLS handshake, and no HTTP method
begins with it.

- **HTTPS** goes to the program, on `127.0.0.1` and then `::1`, since a program may listen on either alone.
- **Plain HTTP** is a `307` to the same host, path and query over `https`. It names the port's own number,
  which a caller on port 80 leaves out. No browser is to remember it, so it carries `Cache-Control: no-store`
  and no `Strict-Transport-Security`: the port is plain HTTP again once `sslOffload` is off it.

**A number that can't be listened on costs that port alone.** Linux can give one of them to an outgoing
connection for a while. The worker logs it and tries again on sshd's backoff, 1 s doubling to 30 s.

## What the program sees, and its answer

The program gets the request as the browser sent it, `Host` and cookies included, so the addresses it builds
are right. Two headers are the worker's: `X-Forwarded-Proto: https`, and `X-Forwarded-For` with the caller's
address, in the place of whatever the caller sent under those names. `Forwarded` and `X-Forwarded-Host` go
through as they came.

The rest is what keeps `httputil.ReverseProxy` and `net/http` out of the way:

- Each write of the program is flushed, and nothing is decompressed on the way.
- The request can go on while the answer has begun (full duplex).
- No `Content-Type` is added where the program sent none.
- A query that Go can't parse goes through as it came.
- Each request has a connection of its own to the program. One that is kept may be closed by the program just
  as the next request goes out on it, which would then fail.
- It speaks HTTP/1.1 alone. Nothing times out but the caller's first byte, the TLS handshake and a request's
  headers, 30 s each.

Where no program answers it is a `502 program-unreachable`, and without a certificate a
`503 certificate-missing` ([problem-json.md](../api/problem-json.md)).
