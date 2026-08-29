# Publishing the VSIX, and keeping a window current (D230)

There is no gallery behind any of this. VS Code's private marketplace is
GitHub-Enterprise-only and stock VS Code honours no user-configured gallery, so distribution is
**two static files and a built-in install command**: the deployment's own origin serves the VSIX
and a version manifest beside the manual, the first install is a manual one, and the extension
keeps itself current from there.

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

## How it reaches `kubecoder.home`

The **manual sidecar serves them**, next to the site, on a path of its own:

- `manual/Dockerfile` copies `vscode-desktop/build/` into that image's nginx root as `desktop/`;
- the controller pod's ingress routes `/desktop/` to the **same** sidecar `/help/` goes to, prefix
  unstripped ([controller-ingress.md](../../docs/platform/controller-ingress.md));
- so the published URLs are `https://kubecoder.home/desktop/latest.json` and
  `https://kubecoder.home/desktop/kubecoder-desktop.vsix`.

No new image and no chart change: both images are already built by this repo's CI and already
retagged for prd. **CI must package before it builds the manual image** — that image fails at the
`COPY` with no staged directory, and a persistent workspace would otherwise publish the previous
build's artifacts rather than failing.

`test/publish.test.ts` holds the four files to one layout, deriving every name from the packaging
script's own constants block rather than writing them out twice: the ingress upstream from
`/help/`'s, the nginx root from the site copy, and the update setting's default from the controller
URL's default plus that prefix.

## Self-update

First install is a one-time manual *Install from VSIX…*. From then on `lib/update.ts` keeps the
window current: on activation and every 4 h after, read the manifest, compare, and — with the
operator's consent — download, install with `workbench.extensions.installExtension`, and offer a
reload.

The manifest URL is the `kubecoderDesktop.updateManifestUrl` setting, defaulting to the published
one. **Emptying it is what turns the check off**; there is no second flag.

- **A failed check reaches nobody** — not a message, not a log. A laptop off the home network
  cannot reach `kubecoder.home`, and that is not something to interrupt the operator about; the
  next check tries again.
- **Past the consent, every failure says so.** The operator pressed a button and is owed the
  answer, and a failed install is retried by the next check.
- **One field, `acted`, is the whole memory**: the newest version this window has installed **or**
  declined. Installing a VSIX does not change the version the *running* extension reports, so
  without it the next check would re-download the same file; and a decline is not re-asked every
  gap. It is per window and in memory, so a restart re-offers a decline.
- **Version ordering is component-wise numeric** over the dotted form the packaging script stamps.
  A pair this cannot order is not an update — a check that cannot tell does nothing.
- **A `3xx` is a named failure, not a hop.** Both files are static files under one nginx location,
  so something else answering is not something to follow blind.
- The VSIX lands in the extension's own global storage under one name, so a window that updates
  twice leaves one file behind rather than one per version.

Failure reporting is split three ways deliberately: a consent prompt that itself fails is a
**quiet** check — nobody was asked, so nobody is owed an answer, and the next check re-offers. A
failed **install** says it could not install. A failed **reload prompt** says the opposite of that:
the install landed, `acted` is already set, and the new version runs at the next window start.

**No certificate handling of any kind is shipped.** The extension host trusts the OS certificate
store, which already holds the root the machine's browsers trust. That assumption is carried, not
verified — nothing in this project has been run against the deployed HTTPS origin.

## The prd/dev split

The update manifest URL is an ordinary setting, and its default names the production origin. A
window pointed at the dev instance needs both this setting and the controller URL moved together.
