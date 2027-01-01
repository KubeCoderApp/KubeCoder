# The Samba server behind an environment's /work share (D139). The controller composes it into every
# env pod as the `samba` sidecar, and the deployment's ConfigMap supplies its smb.conf and the init
# script that adds the share's login.
#
# That ConfigMap leans on three things in here: /etc/samba/defaults.conf, which its smb.conf
# includes; the account `smb`, uid and gid 1000, which its smb.conf has every write land as; and the
# entrypoint, which runs each script in /docker-entrypoint-init.d before smbd.
#
# Build context is the workspace ROOT, so the COPY paths are relative to the repo root.
FROM alpine

RUN apk --no-cache upgrade && \
    apk --no-cache add bash samba shadow tini tzdata && \
    \
    addgroup -S -g 1000 smb && \
    adduser -S -D -H -h /tmp -s /sbin/nologin -G smb -g 'Samba User' --uid 1000 smb

EXPOSE 137/udp 138/udp 139 445

COPY samba/src/docker-entrypoint.sh /
COPY samba/src/defaults.conf /etc/samba/defaults.conf

ENTRYPOINT ["tini", "--", "/docker-entrypoint.sh"]
