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

// The settings section and the keys in it. The controller this window talks to: one controller,
// one fleet (R4) — no per-window override, which is what the manifest's `application` scope on the
// key states.
export const CONFIG_SECTION = 'kubecoderDesktop';
export const CONTROLLER_URL_SETTING = 'controllerUrl';

// R19's two visibility gates, both defaulting on. They gate VISIBILITY only, and intersect with
// the deployment-wide capability flag — a pair shows iff the deployment composes that transport
// and its setting is on, so an untouched install shows exactly what is configured. Neither reaches
// transport liveness, which is what the buttons act on rather than what hides them.
export const SHOW_SSH_ACTIONS_SETTING = 'showSshActions';
export const SHOW_TUNNEL_ACTIONS_SETTING = 'showTunnelActions';

// The context key the environment view's welcome contents are gated on. Its values are
// lib/credential.ts's CredentialState, published with `setContext` on every change; a view
// whose key was never published renders no welcome contents at all, so activation publishes
// one before anything else.
export const CREDENTIAL_STATE_CONTEXT_KEY = 'kubecoderDesktop.credentialState';

// The row verbs (R16). Each is an inline button or an overflow entry on an environment row, and
// none is reachable from the palette: a verb that needs a row to act on has nothing to act on
// there, which the manifest states as a `when: false` palette entry per command.
//
// Start and Retry are two commands over ONE route: the controller has no retry, the bot's Retry
// posts `start`, and the label is the only thing that differs (lib/env-actions.ts).

// The open pairs (R16/R17), one per transport: an arrow that opens the environment in THIS window
// and a window-with-plus that opens it in a new one. Both pairs wear the same two icons, SSH
// first, and are told apart by their titles — which is what the row's tooltips read (R23).
export const OPEN_ENVIRONMENT_SSH_COMMAND_ID = COMMAND_PREFIX + 'openEnvironmentOverSsh';
export const OPEN_ENVIRONMENT_SSH_NEW_WINDOW_COMMAND_ID =
  COMMAND_PREFIX + 'openEnvironmentOverSshInNewWindow';
export const OPEN_ENVIRONMENT_TUNNEL_COMMAND_ID = COMMAND_PREFIX + 'openEnvironmentOverTunnel';
export const OPEN_ENVIRONMENT_TUNNEL_NEW_WINDOW_COMMAND_ID =
  COMMAND_PREFIX + 'openEnvironmentOverTunnelInNewWindow';

export const START_ENVIRONMENT_COMMAND_ID = COMMAND_PREFIX + 'startEnvironment';
export const RETRY_ENVIRONMENT_COMMAND_ID = COMMAND_PREFIX + 'retryEnvironment';
export const STOP_ENVIRONMENT_COMMAND_ID = COMMAND_PREFIX + 'stopEnvironment';
export const KILL_ENVIRONMENT_COMMAND_ID = COMMAND_PREFIX + 'killEnvironment';
export const OPEN_ENVIRONMENT_FILES_COMMAND_ID = COMMAND_PREFIX + 'openEnvironmentFiles';
export const RESTART_ENVIRONMENT_COMMAND_ID = COMMAND_PREFIX + 'restartEnvironment';
export const RESET_ENVIRONMENT_COMMAND_ID = COMMAND_PREFIX + 'resetEnvironment';
export const DELETE_ENVIRONMENT_COMMAND_ID = COMMAND_PREFIX + 'deleteEnvironment';
export const RENAME_ENVIRONMENT_COMMAND_ID = COMMAND_PREFIX + 'renameEnvironment';

// The environment view holds TWO kinds of row — an environment, and the session or notice rows an
// expanded environment carries — and a menu entry that named the view alone would put an
// environment's buttons on its children too. The kind marker leading a row's `contextValue` is
// what tells them apart; the tokens after it on an environment row say which verbs that row
// offers (lib/env-actions.ts).
export const ENVIRONMENT_ROW_CONTEXT = 'kubecoderEnvironment';
export const SESSION_ROW_CONTEXT = 'kubecoderSession';
export const NOTICE_ROW_CONTEXT = 'kubecoderNotice';

// The `when` clause an environment-row menu entry carries: this view, this row kind, and — for a
// verb the row offers conditionally — that verb's token. Tokens are word characters, so the `\b`
// boundaries match a whole token and never a prefix of a longer one (`start` never matches inside
// `restart`). Built here so the manifest's clauses and the tokens env-actions.ts emits cannot
// drift apart; test/manifest.test.ts compares the two.
export function environmentRowWhen(token?: string): string {
  const verb = token === undefined ? '' : '.*\\b' + token + '\\b';
  return (
    'view == ' +
    ENVIRONMENTS_VIEW_ID +
    ' && viewItem =~ /^' +
    ENVIRONMENT_ROW_CONTEXT +
    '\\b' +
    verb +
    '/'
  );
}
