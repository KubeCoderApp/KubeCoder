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

// The two palette commands the credential is held behind (R33): one enters a credential by
// hand, one clears it. Both are composed off the prefix, so a contributed id and the host
// registration that answers it cannot disagree.
export const ENTER_CREDENTIAL_COMMAND_ID = COMMAND_PREFIX + 'enterCredential';
export const CLEAR_CREDENTIAL_COMMAND_ID = COMMAND_PREFIX + 'clearCredential';

// The create verb (R30). It is the `+` in the environment view's title — one of the two actions
// that title carries (R10), the other being the collapse-all the host draws for a tree view that
// asked for it — and a palette entry beside it.
export const CREATE_ENVIRONMENT_COMMAND_ID = COMMAND_PREFIX + 'createEnvironment';

// The settings section and the one key in it: the controller this window talks to. One
// controller, one fleet (R4) — no per-window override, which is what the manifest's
// `application` scope on the key states.
export const CONFIG_SECTION = 'kubecoderDesktop';
export const CONTROLLER_URL_SETTING = 'controllerUrl';

// The context key the environment view's welcome contents are gated on. Its values are
// lib/credential.ts's CredentialState, published with `setContext` on every change; a view
// whose key was never published renders no welcome contents at all, so activation publishes
// one before anything else.
export const CREDENTIAL_STATE_CONTEXT_KEY = 'kubecoderDesktop.credentialState';
