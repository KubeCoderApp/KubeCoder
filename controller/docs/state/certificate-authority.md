# KubeCoder's own certificate authority

A deployment without an HTTPS proxy is its own CA. It gives out one root certificate, which people
install once per machine, and signs the certificates that the environments' ports are served with
([https-certificates.md](https-certificates.md)). `certificate_authority.py` is the whole of it. What the
route answers is in [controller-api.md](../../../docs/api/controller-api.md#kubecoders-root-certificate),
and how somebody installs the root is the manual's.

**D326 — KubeCoder makes the root itself, and it can sign for nothing but the deployment's own addresses
and names.** A program in an environment needs HTTPS for what a browser gives a secure page alone, and a
deployment without DNS can't have a public certificate. So the root is made here, and whoever installs one
has to be able to trust that it opens nothing else on their machine. The limit below is what lets them.

`ExposureConfig.has_https_proxy` decides whether there is a CA at all, the same condition an offloaded
port's link goes by ([https-offload.md](../kubernetes/https-offload.md)). With a proxy
`build_certificate_authority` answers `None`, no root is made and `GET /ca.crt` is a bare `404`. There is no
setting for it.

## Two certificates, and the root's key is gone

| | Key | Signs | Path length |
| --- | --- | --- | --- |
| the root | RSA 3072, never written down | the second certificate, once | 1 |
| the second | EC P-256, kept | the environments' certificates | 0 |

Both carry the **same limit**, as critical X.509 name constraints: the addresses in `10.0.0.0/8`,
`172.16.0.0/12` and `192.168.0.0/16`, and the DNS suffix with every name under it. The limit stands in the
second certificate too because a device can pass over the one in a root that a person installed, as Chrome
on Android does, and holds every certificate below a root to its own. That is worth something only while
nobody can sign another second certificate without the limit, so the root's key leaves with the call that
made it (`_make`).

- **Without a suffix the one name allowed is `invalid`**, which nobody can have. A limit counts only for the
  kind of name it lists, so one of addresses alone would leave every name free.
- **The root has an RSA key**, since Apple's guide for devices lists root certificates with no other.
- **The second one is for web servers alone**, by its extended key usage. A root in Windows' store is
  otherwise good for signing programs as well.
- **Both last ten years and end together.** Nothing makes another root when they do.
- **The name tells roots apart.** A list of certificates shows `KubeCoder root CA`, the first eight
  characters of the root's key id, and the suffix.

`may_sign_for` is the one answer to whether the limit takes in a host, for the certificate that isn't made
and for the card that says why. Nothing here knows of environments: what is kept can sign for any private
address and any name under the suffix.

## One root for each suffix, all kept

The limit is inside what people have installed, so another suffix can't be added to it and takes another
root. Each is one file, `<zfs>/system/ca/<suffix>.pem`, and `<zfs>/system/ca/invalid.pem` for having no suffix
([storage-and-metadata.md](storage-and-metadata.md)). None is ever removed, so a suffix that is set back
brings its own root back, and with it every machine that has that one installed.

The file holds both certificates and the second one's key, mode 0600. It is written aside, synced and moved
in, so there is all of a CA or nothing. No env pod mounts the directory, and no Secret holds any of it.

**It is made when it is first asked for**, by the route or by the first environment's certificate, and only
where the file is absent. A read that fails for any other reason raises `CertificateAuthorityError`: a new
root in the place of one that people have installed would have every one of their machines refuse
KubeCoder's HTTPS. The SSH host key has the same rule ([ssh-host-identity.md](ssh-host-identity.md)).

`ensure` blocks, on the share and on making keys, so its callers hop off the event loop. One lock covers the
read and the making, and the context builds one `CertificateAuthority` for both of its users, so the route
and the certificates can't make two roots.
