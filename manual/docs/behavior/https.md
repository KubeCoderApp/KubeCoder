# HTTPS on a port

Some things a browser gives a page over HTTPS alone: Web Serial and service workers are two of them. A
port asks for HTTPS with [`sslOffload: true`](../reference/config-yaml.md#ports), and its link is then
`https`. Your code goes on speaking plain HTTP and needs no certificate.

Who does the HTTPS depends on your KubeCoder, and the port's link on the environment's card shows which
it is:

- **The link has the port's number in it.** KubeCoder does it, with a certificate that it makes itself.
  Install [KubeCoder's root certificate](#installing-the-root-certificate) on each machine that opens
  such a port. The rest of this page is about this one.
- **The link has no number, and starts with the port's name.** The HTTPS proxy of whoever runs your
  KubeCoder does it, with a certificate of its own. KubeCoder has no root certificate then, and there is
  nothing to install from here.

## Installing the root certificate

Download it from your KubeCoder: <https://kubecoder.example.com/ca.crt>. The file is
`KubeCoder-root.crt`. Without it a browser warns about the page, and a page that you open past that
warning still lacks some of what HTTPS is for: Chrome, for one, refuses it service workers.

**You install it once per machine.** It does for every port that asks for HTTPS, in every environment
that you have now or make later. It lasts ten years.

**What you trust with it is small.** The root is good for private IP addresses (`10.0.0.0/8`,
`172.16.0.0/12` and `192.168.0.0/16`) and for the names under your KubeCoder's DNS suffix, where it has one.
Nobody can use it to pass for any other site. Among a machine's certificates its name begins with
`KubeCoder root CA`.

### Windows

Open the file and choose to install it for the **current user**. Put it in the store **Trusted Root
Certification Authorities** yourself: the store that Windows picks is another one. In PowerShell it is one
command:

```powershell
Import-Certificate -FilePath .\KubeCoder-root.crt -CertStoreLocation Cert:\CurrentUser\Root
```

Chrome, Edge and Firefox go by it.

### macOS

1. Open **Keychain Access**, select the **login** keychain, and drag the file onto it.
2. Double-click the certificate there, open **Trust**, and set it to **Always Trust**.

Chrome, Safari and Firefox go by it.

### iPhone and iPad

Two steps, and the second one is easily missed:

1. Download the file in Safari. Then open **Settings**, tap **Profile Downloaded**, and tap **Install**.
   Do it within eight minutes, or the download is gone again. If Safari doesn't take the file, save it and
   open it from Files.
2. Under **Settings → General → About → Certificate Trust Settings**, turn on full trust for it.

### Android

Download the file. Then, under **Settings → Security & privacy → More security settings → Encryption &
credentials → Install a certificate**, choose **CA certificate** and pick the file. The names differ by
maker. Chrome goes by it.

### Linux

Chrome and Chromium have a store of their own, which `certutil` writes. It is in the package
`libnss3-tools` on Debian and Ubuntu:

```sh
certutil -d sql:$HOME/.local/share/pki/nssdb -A -t "C,," -n KubeCoder -i KubeCoder-root.crt
```

If you have a folder `~/.pki/nssdb`, the browser uses that one, so name it in the command instead.

Firefox has a store of its own as well: import the file in its settings, among the certificate
authorities, and trust it for websites. `curl` and most other programs go by the system's store, on Debian
and Ubuntu:

```sh
sudo cp KubeCoder-root.crt /usr/local/share/ca-certificates/
sudo update-ca-certificates
```

### A script, without installing anything

Give the program the file. `curl` takes it like this:

```sh
curl --cacert KubeCoder-root.crt https://<env-id>.envs.example.com:<port>/
```

## When you need another root

**When your KubeCoder's DNS suffix is set or changed.** Each suffix has a root of its own, since the names
that it is good for are part of it, and so has a KubeCoder without a suffix. Download the new one and
install it on each machine. A suffix that is set back has its old root again. A change of address needs no
other root.

Take a root that you no longer need off your machines, by the name above.

## What the address answers

- **Over HTTPS**, your program. WebSockets go through, and an answer arrives as your program writes it.
- **Over plain HTTP**, it leads on to the same page over HTTPS. So both addresses open the page, and a
  program that can't check KubeCoder's certificate can't use the port. Give such a program a second port,
  without `sslOffload`.

Inside the environment nothing changes: your program answers in plain at `http://localhost:<port>`.

## What your program sees

The request as the browser sent it, in plain HTTP/1.1, with its own `Host`. Two headers are KubeCoder's:
`X-Forwarded-Proto: https`, and `X-Forwarded-For` with the caller's address. A program that builds links to
itself goes by the first one. It can listen on `127.0.0.1`, on `::1` or on every address.

An environment can have at most **40** such ports. A file with more is refused.

## When it doesn't open

The port never falls back to plain HTTP by itself: a page that needs HTTPS would open and lack it without
saying why. To have the port in plain again, take `sslOffload` off it in `.kubecoder/config.yaml` and
[restart](restart.md).

- **The browser warns about the certificate.** The root isn't installed on this machine, or it is the one
  of another suffix.
- ***There is no HTTPS certificate for port …***, over the plain address, while the `https` link fails.
  The environment has no certificate yet. It gets one by itself a moment after it starts, and
  another one within a minute or so when its address changes. If that lasts, the environment's card says
  what is wrong, as [a warning](lifecycle.md#errors-and-warnings).
- **The environment's address isn't a private one.** KubeCoder can't make a certificate for it, and the card
  says so. Whoever runs KubeCoder can give its load balancer a private range, or KubeCoder a DNS suffix.
- ***No program answers on port … in this environment.*** HTTPS works, and your program isn't running or
  listens on another port.
