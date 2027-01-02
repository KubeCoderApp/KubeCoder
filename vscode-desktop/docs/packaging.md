# Publishing the VSIX, and keeping a window current (D230)

There is no gallery behind any of this. VS Code's private marketplace is
GitHub-Enterprise-only and stock VS Code honours no user-configured gallery, so distribution is
**two static files and a built-in install command**: each KubeCoder serves the VSIX and a version
manifest beside the manual, on its own origin, the first install is a manual one, and the extension
keeps itself current from the KubeCoder it came from.

## What CI publishes, and where

`vscode-desktop/scripts/package-extension.sh` is the single source both CI and the component's
`build:` verb call. It installs the subproject's dependencies (which is what puts the compiler in
place — `vsce` fires the manifest's `vscode:prepublish` hook, so packaging compiles), rebuilds
`vscode-desktop/build/` from empty because a CI workspace persists between builds, and writes two
files into it:

| File | |
| --- | --- |
| `kubecoder-desktop.vsix` | the packaged extension |
| `latest.json` | `{"version": "<the version packaged>", "url": "kubecoder-desktop.vsix"}` and nothing else |

The version is resolved **before** `vsce` runs — from the argument, else from `package.json` — so
the manifest can state the version that was actually packaged. CI passes `0.0.<build number>`;
`package.json` is never bumped and no git tag is written, so a build stamps a distinct,
upgrade-triggering version while leaving the tree clean.

`url` is relative and is resolved against the **manifest's own URL**, so the served directory holds
no copy of its public prefix and the whole thing relocates by changing one ingress `location`.

## How it is published

The **manual sidecar serves them**, next to the site, on a path of its own:

- `manual/Dockerfile` copies `vscode-desktop/build/` into that image, outside its nginx root, since
  both addresses in the package are still the example's;
- `manual/docker-entrypoint.d/50-publish-desktop-extension.sh` writes the package that is served, and
  its manifest, below `/desktop/`: at container start, and again with each address that the container
  learns from the controller
  ([below](#the-extension-starts-out-at-the-kubecoder-it-was-downloaded-from));
- the controller pod's ingress routes `/desktop/` to the **same** sidecar `/help/` goes to, prefix
  unstripped ([controller-ingress.md](../../docs/platform/controller-ingress.md));
- so the published URLs are the serving instance's own origin plus `/desktop/latest.json` and
  `/desktop/kubecoder-desktop.vsix`, each stage publishing the build its own `-manual` tag carries.

This takes no image and no chart object of its own: the manual image and the ingress's carry it, and
this repo's CI and a promotion move both already. **CI must package before it builds the manual
image** — that image fails at the `COPY` with no staged directory, and a persistent workspace would
otherwise publish the previous build's artifacts rather than failing.

`test/publish.test.ts` holds all of these files to one layout, deriving every name from the
packaging script's own constants block rather than writing them out twice: the ingress upstream from
`/help/`'s, the served directory from the site copy, and the update setting's default from the
controller URL's default plus that prefix. It also runs the publishing script over a package of its
own. The same file holds `HELP_PATH` — the prefix the help verb composes onto the controller origin
([row-actions.md](row-actions.md)) — against the ingress, so moving the manual off that prefix reds
here rather than shipping a button onto a 404.

## The extension starts out at the KubeCoder it was downloaded from

`kubecoderDesktop.controllerUrl` and `kubecoderDesktop.updateManifestUrl` both default to
`https://kubecoder.example.com` in the source. `publish_desktop_extension.py`, which that script
runs, writes the serving instance's address into the two defaults of the package's own
`package.json`; every other byte stays what the build made. The address is
`KUBECODER_EXTERNAL_BASE_URL` where the deployment sets one, else the one that the controller found,
as [in the manual's
pages](../../docs/conventions/operator-manual.md#an-instances-own-names-are-written-into-what-it-serves-d261).
So a package downloaded from one instance drives that one and takes its updates there (D316), and a
window pointed at another instance needs both settings moved together. Moving the controller URL
alone leaves the window updating from the old instance. Moving the update URL alone moves both with
the next update, since the package it installs has the new instance's address in both defaults.

**An installed extension doesn't follow an address that changes.** It goes on asking at the one it came
with, so a KubeCoder that got another address from its load balancer is installed from again, or both
settings are moved by hand.

**An instance offers nothing while it has no address**, and neither does one that fails to write it:
`/desktop/` is then empty. An installed extension takes any newer version it is offered, and one
that then asks the example address for its updates would never find its way back, whereas a check
that finds nothing tries again later. The script never fails the container's start over this,
because without the `manual` container the controller's pod takes no traffic.

## Self-update

First install is a one-time manual *Install from VSIX…*. From then on `lib/update.ts` keeps the
window current: on activation and every 4 h after, read the manifest, compare, and where the
published version is newer, download the VSIX, install it with
`workbench.extensions.installExtension`, and offer a reload.

The manifest URL is the `kubecoderDesktop.updateManifestUrl` setting. **Emptying it is what turns
the check off**; there is no second flag.

**Nothing asks and nothing reports (D239).** What the workbench does once per installation runs in
here instead, once per extension host, and it does what the workbench would: it installs what it
finds. A check, a download or an install that fails is quiet and the next check has another go —
nobody pressed anything to be owed an answer, and a laptop off the home network would otherwise
meet a popup every few hours. The reload offer is the one thing a window raises unbidden.

**Every window updates itself, and each offers its own reload.** The install is
installation-wide, the reload is local to the window that runs it, and a window goes on reporting
and running the version it came up on until it reloads. Each window reaches that point through its
own check, so the offers arrive staggered — nothing coordinates them, and there is no lock, no
`globalState` marker and no cross-window signal of any kind.

- **One field, `acted`, is the whole memory**: the newest version this window has installed.
  Installing a VSIX does not change the version the *running* extension reports, so without it the
  next check would download and install the same file again. It is per window and in memory.
- **Version ordering is component-wise numeric** over the dotted form the packaging script stamps.
  A pair this cannot order is not an update — a check that cannot tell does nothing. That gate is
  also what keeps a published manifest from steering a write out of the storage directory, since a
  version reaches the file name only past it.
- **A `3xx` is a named failure, not a hop.** Both files are static files under one nginx location,
  so something else answering is not something to follow blind.
- **A reload offer that cannot be raised is as quiet as the rest**, and `acted` is already set when
  it goes up: the version is installed either way and the next window start runs it.

### The directory every window downloads into

The VSIX lands in the extension's own global storage, which VS Code gives per **installation**
rather than per window. With nothing asked and nothing coordinated, several windows downloading
into it at once is the steady state rather than a race, so three things hold there:

- **one file per version** — `kubecoder-desktop-<version>.vsix` — so two windows on different
  versions do not write one path;
- **the bytes land under a temporary name and are renamed into place.** That name is unique per
  call as well as per process, and `rename(2)` is atomic, so the path the install command is given
  is at every moment either absent or a whole VSIX. A download that failed leaves nothing behind;
- **a landed download prunes the directory**, sweeping every other `kubecoder-desktop*.vsix` in
  it — whatever wrote it, under whatever name — so it holds one file rather than one per version.
  Per entry and best effort: another window may be installing the file it holds open, and a removal
  that fails costs a stale file.

**No certificate handling of any kind is shipped.** The extension host trusts the OS certificate
store, which already holds the root the machine's browsers trust. That assumption is carried, not
verified — nothing in this project has been run against the deployed HTTPS origin.
