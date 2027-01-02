# The environments' HTTPS certificates

Where KubeCoder is its own CA ([certificate-authority.md](certificate-authority.md)), each env with a port
that asks for HTTPS has one certificate for all of them. The controller makes it, pushes it to the worker,
which [ends the HTTPS with it](../../../worker/docs/capabilities/https.md), and keeps it right.
`https_certificates.py` is the whole path. It has the shape of the SSH host identity's
([ssh-host-identity.md](ssh-host-identity.md)), and differs in what it keeps: nothing.

## One host, seven days, no copy

- **It is for the one host the env is reached at** (`env_shape.reached_at`,
  [env-exposure.md](../kubernetes/env-exposure.md)), a DNS name or an IPv4 address, and for no other.
- **It runs for seven days**, and another one is due inside the last two: the SSH host certificate's two
  numbers. A load balancer gives a deleted env's address to a later one, so a certificate that somebody kept
  has to end soon.
- **Its key is made with it and goes out with it.** The controller keeps no copy, and the worker holds it in
  memory alone. So a worker that restarts waits for a new certificate, and a controller that restarts sends
  none to a worker that holds a right one.
- **The push carries the env's certificate and then the second one**, since a browser knows the root alone.

An env that is reached at nothing gets none, and neither does one that is reached at an address outside the
root's limit (`may_sign_for`).

## Two triggers, one path

**A worker that waits** says `awaiting-certificate` in its `/status`. The notification subscriber's re-pull
calls `ensure_pushed` ([notifications.md](../surfaces/notifications.md)), which acts on nothing else.

**The tick** is `HttpsCertificateLoop`, every 60 seconds over `run_pass`. It walks the worker-status cache,
which holds the running-and-reachable envs, and skips a worker that reports `disabled`. It goes by the
worker's own report of what it holds, and sends another certificate where that is

- for another host than the env is reached at now,
- from another root than the deployment's, told by the root's key id, or
- within two days of its end.

So an address that comes late or changes, and a suffix that is set, need no trigger of their own. A right
certificate costs a pass one read of the CA on the share.

## What a failure costs

Each env's failure is contained and logged, and the next tick tries again. It costs the env its HTTPS
ports for as long as it lasts, and nothing else: the worker answers nothing of the program on them without a
certificate. No readiness, status or lifecycle hangs on it. What the operator sees is one of three warnings
on the env's card ([issues-channel.md](issues-channel.md)).

The loop is an `asyncio` task beside the SSH host identity's, for its reason: a pass ends in a call on the
shared async worker client ([startup-and-daemons.md](../architecture/startup-and-daemons.md)). The CA on the
share, the control Secret and the new key are read and made off the loop.
