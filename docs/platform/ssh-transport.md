# The SSH transport

Every env pod can run its own **unprivileged OpenSSH daemon**, so the operator reaches the
environment the way they reach any other machine: `ssh`, `sftp`/WinSCP, `-L` port forwarding, and VS
Code **Remote-SSH**. It is one of the two ways in —
[the VS Code tunnel](../../worker/docs/capabilities/code-tunnel.md) is the other — and the one that
depends on nothing outside the LAN.

The pieces live where they belong: the daemon and everything it reads are
[the worker's sshd capability](../../worker/docs/capabilities/sshd.md); the host key and its step-ca
certificate are [the controller's](../../controller/docs/state/ssh-host-identity.md); the config
block is [config-model.md](../../controller/docs/config/config-model.md); the operator-facing
`ssh/open` redirect is [redirect-routes.md](../../controller/docs/architecture/redirect-routes.md).
This page is what only the whole makes true.

## Deployment-wide, like the samba share and the tunnel

One switch, `controllerConfig.sshd.enabled`: on, and **every** env pod composes the transport; off,
and pod composition is byte-for-byte what it was. A repo can neither opt in nor out, there is no
per-manifest knob, and there is no start/stop on any surface — the worker supervises the daemon for
the pod's life. `authorizedKeys` is likewise the deployment's, read once at env start, so an edited
list reaches an environment on its next roll.

The switch is surfaced on the wire as `capabilities.sshd.enabled` for [samba's
reason](samba-work-share.md), but the block does not stop there: `state` and `url` ride beside it,
worker-derived and gated on worker-status-cache presence, so a consumer can tell "composed" from
"up" without its own reachability gate. `url` is present exactly while the transport is running and
both the environment and KubeCoder itself have an address to put in a link, which is what the bot's
**Open** button keys on ([button-rows.md](../../bot/docs/ux/button-rows.md)).

## Port 22 on the env's own Service

The env's existing LoadBalancer Service publishes **22/TCP**, named `ssh`, onto the in-pod listener
at **44522** — the one Service port whose `targetPort` differs from its `port`. Nothing in the pod
binds a privileged port, so the pod-level `runAsUser` is untouched. The address is the one host the
env is reached at for everything else too: its DNS name, or its Service's IP address where the
deployment configures no DNS suffix
([env-exposure.md](../../controller/docs/kubernetes/env-exposure.md)).

The consequence [the samba share](samba-work-share.md) already has, now with a second producer:
**an env that declares no ports of its own still gets a Service** when the transport is on, carrying
just the ssh port, because the daemon has to be reachable. With the transport enabled
deployment-wide there is no port-less env left at all.

A manifest app port named `ssh` collides with it, and the composer refuses the manifest rather than
emitting two ports of one name.

## What a login is, and what bounds it

**A login is the environment's own user.** sshd runs unprivileged as the dev container's own uid
and accepts only `ubuntu`, so an SSH session is the same principal the in-pod agent runs as, with the same
environment: `/work`, the home tier, `GH_TOKEN`, the kubeconfigs, the `KUBECODER_*` block. It is
full access to the environment, and it is the first way into the highest-trust container of an env
pod that does not start inside the pod ([pod-internal-trust.md](pod-internal-trust.md)).

Three things bound it, and nothing else does:

- **The network.** Port 22 is reachable to anything that can reach the env's LAN address. Nothing
  publishes it further, and nothing should.
- **`authorizedKeys`.** Public key or nothing — no PAM, no passwords, no keyboard-interactive — and
  `~/.ssh/authorized_keys` *inside* the environment is never consulted, so the agent cannot widen
  its own door. The listed keys open **every** environment the deployment runs.
- **Agent forwarding is refused.** `ssh -A` gets no agent, because the agent inside the environment
  runs as the same uid and would then sign with the operator's workstation keys. KubeCoder needs
  none of it: git goes over `GH_TOKEN`, clusters over kubeconfigs. TCP forwarding stays on — `-L` is
  a reason to use the transport at all.

Host authenticity runs the other way and is the controller's, in one of two modes
([ssh-host-identity.md](../../controller/docs/state/ssh-host-identity.md)):

- **With a `stepCa`**, each env's own host key is signed into a host certificate by the deployment's
  step-ca, so one `@cert-authority` line on the operator's workstation trusts every environment there
  will ever be, and a pod recreate prompts nobody. The block is all-or-nothing: the controller refuses
  to start unless the deployment also hands it both inputs to the signing call — the provisioner
  password and a readable CA root certificate
  ([settings.md](../../controller/docs/config/settings.md)) — and a DNS suffix, since a certificate
  holds the env's name. Where nothing on the signing path can produce a certificate, an env runs on its
  own bare key, and the operator answers one unknown-host prompt for it — a prompt, not a failure.
- **Without one**, every env shows the same bare key (D324), so a client trusts an address once. It
  stays trusted through a Reset, and when a later env gets the address of a deleted one.

The one state that *is* a failure is a certificate that lapses while the env still holds it: a
client carrying the `@cert-authority` line refuses an expired host certificate outright rather than
falling back to the key underneath it, so the transport closes for exactly the workstations the
certificate was for. That is why the controller warns on the env card a day before the expiry rather
than only while no certificate is in play
([issues-channel.md](../../controller/docs/state/issues-channel.md)), and why the card's **Open**
control is left standing through it — a client with no `@cert-authority` line ignores the
certificate, TOFUs the host key underneath it, and gets in.
