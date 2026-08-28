// The identity this extension contributes into a VS Code window, in one place. Both halves of
// each id — the manifest's entry and the host call that registers against it — read from here,
// and test/manifest.test.ts compares the two, so a rename on one side reddens rather than
// leaving a view that never gets a provider.

// The Activity Bar container (R1), and the two views inside it (R9). Container membership and
// order are the manifest's; the ids are shared.
export const VIEW_CONTAINER_ID = 'kubecoderDesktop';
export const ENVIRONMENTS_VIEW_ID = 'kubecoderDesktop.environments';
export const CAPACITY_VIEW_ID = 'kubecoderDesktop.capacity';

// Both extensions run in the same window and a window has ONE command registry across its two
// extension hosts, so every command this extension contributes carries this prefix — distinct
// from the in-pod extension's `kubecoder.` ids (vscode-extension/package.json).
export const COMMAND_PREFIX = 'kubecoderDesktop.';
