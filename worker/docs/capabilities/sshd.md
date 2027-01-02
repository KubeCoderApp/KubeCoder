# The sshd capability

The worker runs an unprivileged OpenSSH daemon inside the dev container, so the operator can reach
the env over `ssh`, `sftp` and VS Code Remote-SSH. `capability.Sshd`
(`internal/capability/sshd.go`) renders everything the daemon reads, spawns it, supervises it and
reports its state.

It is **deployment-wide and always on**: there is no start/stop pair on any surface and no
`autoStart` flag, because the controller composes the block on every env pod or on none. Enablement
is the one gate — "does the input carry an `sshd` block" — and with none the capability is
permanently `disabled`, `Run` returns at once and both sshd routes answer `409
capability-unavailable` ([../api/surface-3.md](../api/surface-3.md)).

sshd is **not a setup step and never gates `/readyz`**. An env's workload does not need it, and a
CA outage must not hold an env not-ready — the daemon is supervised from its own goroutine
([../startup-and-lifecycle.md](../startup-and-lifecycle.md)).

Every transition fires the `status-changed` poke from inside the single status writer, so the
controller re-reads `/status` on each of them ([../api/notifications.md](../api/notifications.md)).

## The state machine

| State | Meaning |
| --- | --- |
| `disabled` | the env config carries no `sshd` block |
| `awaiting-identity` | no host key on the volume yet — the controller has not pushed one |
| `starting` | the child is spawned, its listening banner not yet seen |
| `running` | sshd printed `Server listening on …` and is accepting connections |
| `failed` | the child is down — a spawn error or an exit, for the whole restart backoff |

`failed` is therefore **not a steady state**: a crashing daemon alternates `failed` and `starting`
for as long as the supervisor keeps restarting it, which is why every consumer of this state treats
the pair as one condition rather than keying on `failed`.

`opens` and `certificateNotAfter` are derived inside the setter rather than carried by its caller: the
path is published exactly while the state is `running`, and the expiry is re-read off the
volume each time, so it always reflects the certificate actually in place.

## The rendered files, and where they live

`sshd_config`, `authorized_keys`, the host key and its `-cert.pub` certificate are written into
`Config.SshdDir` — `/run/kubecoder-sshd`, a dev-container-only, memory-backed volume the controller
composes. Nothing SSH-related touches `~/.ssh` or the home tier, and nothing goes under
`/run/kubecoder`, which is node-backed and mounted read-only on every parity sidecar. Secret files
are written 0600 through a same-directory temp file and a rename, so neither a reader nor an sshd
re-reading on SIGHUP can observe a half-written key.

The config is generated whole on every render — there is no template file in the image. What it
fixes:

- **The listener** is the env config's `port` (the in-pod 44522; the env Service publishes 22 onto
  it), and `AllowUsers` admits `ubuntu` alone — the dev container's own non-root user, which the
  daemon runs as and could only spawn sessions as anyway.
- **Auth is public key and nothing else** — `PubkeyAuthentication yes`, `PasswordAuthentication no`,
  `KbdInteractiveAuthentication no`, `UsePAM no`, and `AuthorizedKeysFile` pointed at the rendered
  file, so `~/.ssh/authorized_keys` inside the env is never consulted. The keys are the deployment's
  `authorizedKeys`, passed through verbatim.
- **`AllowAgentForwarding no`.** Agent forwarding would let the env sign with the operator's
  workstation keys for the session's duration, and the in-pod agent runs as the same uid. KubeCoder
  needs none of it: git goes over `GH_TOKEN`, clusters over kubeconfigs. `AllowTcpForwarding` stays
  **yes** — `-L` port-forwarding is a reason to use the transport — and X11 forwarding is off.
- **`StrictModes no`**, because the volume is a kubelet-made emptyDir whose ownership sshd would
  otherwise reject; `PidFile none`, since nothing reads one; `UseDNS no`; `internal-sftp` as the
  SFTP subsystem; and a 30s × 3 client-alive probe.
- **The client-alive probe misses a client that vanishes mid-stream.** OpenSSH sends it only when
  its `ppoll()` loop times out with nothing ready, so activity on any channel within each 30s window
  postpones it — and a Remote-SSH connection's forwarded VS Code server stream is that activity —
  while `TCPKeepAlive` probes only idle connections, never one with unacknowledged data in flight.
  After an unclean disconnect the session, and the [open-session count](#open-sessions) with it,
  therefore lasts until the pod's kernel stops retransmitting: `net.ipv4.tcp_retries2 = 15`, about
  15–16 minutes. A clean disconnect is unaffected, and upstream OpenSSH has the same loop, so an
  upgrade does not change it.
- **`HostCertificate` appears with the file.** The line is emitted only when a certificate is on the
  volume, which is why the config is re-rendered before a running daemon is told to re-read it.

### The session environment rides one `SetEnv` line

An SSH login gets sshd's sanitised environment by default, which would leave `PATH`,
`KUBECODER_*` and `GH_TOKEN` out of a Remote-SSH server bootstrap, its extension host, its terminals
and `sftp` alike. The renderer therefore projects the worker's **own** environment onto a `SetEnv`
directive, minus the variables a session owns (`PWD`, `OLDPWD`, `SHLVL`, `_`, `TERM`) and everything
prefixed `SSH_`.

Everything rides **one** line: sshd honours only the *first* `SetEnv` directive in a config file, so
a second line would silently drop every variable on it. Values are double-quoted with `\` and `"`
escaped — sshd's own config-token quoting — and a value carrying a newline cannot be expressed on a
config line at all, so it is dropped with a warning rather than corrupting the file.

## Supervision

`Run` owns the daemon for the pod's life:

1. **Wait for an identity.** The state sits at `awaiting-identity` until a host key is on the
   volume. A container restart usually finds one already there and never waits — no new push is
   needed to bring sshd back. The wait is released by a buffered-1 channel the host-identity push
   pokes, not by polling.
2. **Render, spawn, watch.** `authorized_keys` and `sshd_config` are written, then
   `/usr/sbin/sshd -D -e -f <config>` is spawned by **absolute** path (sshd re-execs `argv[0]` on
   SIGHUP, so a relative one would break the host-identity re-read) and its stderr is drained into
   the worker log. `Server listening on ` flips the state to `running`, and every line opening
   `Accepted ` — the authentication sshd logs, which its forked session processes write to the same
   stderr — fires the login signal ([below](#open-sessions)).
3. **Restart with backoff.** Any exit — clean or not — is `failed`, then a sleep of 1s doubling to
   30s. A child that ever reached `running` resets the delay, so a long-lived daemon that crashes
   once comes straight back.

Two locks, and they are different jobs. An **op-lock** serializes the render → spawn → record
sequence against a concurrent host-identity push (write → render → SIGHUP), so a push can never
signal a process the supervisor is replacing and sshd never reads a half-rendered config. A short
field guard covers the status and the process handle, which the supervisor goroutine writes and an
HTTP handler reads. The order is always op-lock → field guard.

## Open sessions

`OpenSessions` counts the authenticated SSH and SFTP sessions the daemon holds right now, for the
environment's use ([../env-use.md](../env-use.md)). It reads `/proc/<pid>/stat` for every process's
executable name and parent, and counts each `sshd-session` whose parent is an `sshd-session` the
listener forked. That is OpenSSH 10.0's layout: the listener forks one `sshd-session` per connection,
which runs `sshd-auth` while the client authenticates and forks a second `sshd-session` only once it
has — for a shell, an `sftp` transfer and a forward-only `ssh -N` alike, so a connection still
authenticating is none. Older releases lay their processes out differently and are miscounted, which
makes OpenSSH 10.0 or later a requirement on the dev image
([image-requirements.md](../../../docs/platform/image-requirements.md)). With no daemon running the
count is zero, and a session a crashed listener left behind is reparented away from it and no longer
counted.

A count is a sample, and a session can open and close between two. So each `Accepted ` line also
fires the **login signal**, wired in `main.go` to the use monitor's `Login`, and a session too short
to be sampled is still seen once.

## The host identity is pushed, never generated here

Nothing CA-related lives in the pod: no `step`, no provisioner token, no CA url, no root
certificate. The controller owns the key and its certificate and PUTs the **whole** identity every
time ([the controller's host-identity service](../../../controller/docs/state/ssh-host-identity.md)).

`SetHostIdentity` parses both halves **before** anything on the volume moves — the private key with
`ssh.ParsePrivateKey`, the certificate as an OpenSSH certificate line — so a body that does not
parse is rejected over an untouched identity and the route answers 500 with the previous identity
still in place. An empty-string certificate is a rejection, not "no certificate": absence is `null`,
which removes the file and drops the `HostCertificate` line on the next render.

With the daemon already running the push re-renders the config and sends **SIGHUP**, which makes
sshd re-exec and re-read key and certificate **without touching the sessions its forked children
own** — a certificate that arrives late costs nobody their session. With no daemon
running it pokes the supervisor's wait instead. Either way `certificateNotAfter` is the worker's own
read of the certificate on the volume, so the two ends of the contract compare directly.

A bare host key is a **running** sshd, not a failure: the certificate is an upgrade that spares the
client an unknown-host prompt, and availability is the point of the transport.

## What a window opens

`opens` is the absolute path that a Remote-SSH window opens: the env's launch folder, or the one
`*.code-workspace` file at its top level — the web editor's own rule (`editorLaunch`, see
[editor.md](editor.md)) and the tunnel deep link's ([code-tunnel.md](code-tunnel.md)). It is the half
of the SSH deep link that takes a look inside the pod, and the worker reports that half alone. The
controller builds the link, on the host the env is reached at as the link is followed, which a pod may
have started without
([redirect-routes.md](../../../controller/docs/architecture/redirect-routes.md)).
