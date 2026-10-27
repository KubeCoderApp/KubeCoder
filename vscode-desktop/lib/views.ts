// The identity this extension contributes into a VS Code window, in one place. Both halves of
// each id — the manifest's entry and the host call that registers against it — read from here,
// and test/manifest.test.ts compares the two, so a rename on one side reddens rather than
// leaving a view that never gets a provider.

// The Activity Bar container (R1), and the three views inside it (R9): the environments, the
// timers, and capacity last. Container membership and order are the manifest's; the ids are
// shared.
export const VIEW_CONTAINER_ID = 'kubecoderDesktop';
export const ENVIRONMENTS_VIEW_ID = 'kubecoderDesktop.environments';
export const TIMERS_VIEW_ID = 'kubecoderDesktop.timers';
export const CAPACITY_VIEW_ID = 'kubecoderDesktop.capacity';

// Both extensions run in the same window and a window has ONE command registry across its two
// extension hosts, so every command this extension contributes carries this prefix — distinct
// from the in-pod extension's `kubecoder.` ids (vscode-extension/package.json).
export const COMMAND_PREFIX = 'kubecoderDesktop.';

// The three palette commands the credential is held behind (R33): one enrolls this machine and
// takes the credential the operator approves (R35), one enters a credential by hand as the
// fallback behind it, one clears whatever is held. All three are composed off the prefix, so a
// contributed id and the host registration that answers it cannot disagree.
//
// Enrolling is the only one of the three that is offered in every credential state: the two
// routes behind it are unauthenticated, so it works whether this machine holds nothing, holds a
// credential the controller refused, or holds a working one it is replacing.
export const ENROLL_MACHINE_COMMAND_ID = COMMAND_PREFIX + 'enrollMachine';
export const ENTER_CREDENTIAL_COMMAND_ID = COMMAND_PREFIX + 'enterCredential';
export const CLEAR_CREDENTIAL_COMMAND_ID = COMMAND_PREFIX + 'clearCredential';

// Two of the verbs the environment view's title contributes (R10, R30): the `+` that creates, and
// the help icon that opens the manual. Each carries an explicit `@` ordinal on the `navigation`
// group, which is what puts help to the right of create — the host sorts on that ordinal and
// falls back to comparing titles where one carries none. The collapse-all that title also shows
// is the host's, drawn for a tree view that asked for it and contributed nowhere.
//
// Creating is a palette entry the credential gates; help is one nothing gates, because it needs
// no credential and no fleet and the operator who cannot enroll is exactly who reaches for it.
export const CREATE_ENVIRONMENT_COMMAND_ID = COMMAND_PREFIX + 'createEnvironment';
export const OPEN_HELP_COMMAND_ID = COMMAND_PREFIX + 'openHelp';

// The title's swap between the environment view's two lists (lib/env-list.ts): the eye that shows
// the hidden list, and the Back arrow that returns to the default one. The two entries carry
// inverse `when` clauses on HIDDEN_LIST_CONTEXT_KEY, so the title shows one of them at a time.
// Neither is reachable from the palette: each acts on what the view shows, and the view's title is
// where it is drawn. The eye is also the button the empty default list's welcome contents offer.
export const SHOW_HIDDEN_LIST_COMMAND_ID = COMMAND_PREFIX + 'showHiddenEnvironments';
export const SHOW_DEFAULT_LIST_COMMAND_ID = COMMAND_PREFIX + 'showDefaultEnvironments';

// "Open environment…" (lib/env-pick.ts): a palette command, gated on a ready credential as create
// is, that reaches every environment the window holds — the ones the default list hides included.
export const OPEN_ENVIRONMENT_COMMAND_ID = COMMAND_PREFIX + 'openEnvironment';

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

// R37's self-update: the version manifest the extension checks itself against, as a whole URL. Its
// default is the manifest CI publishes (package.json), which is served from the same origin the
// controller URL above names — one nginx sidecar behind the pod's ingress carries both (P13).
// Emptying it is what turns the check off; there is no second flag for that.
export const UPDATE_MANIFEST_URL_SETTING = 'updateManifestUrl';

// The Windows share check's off switch (#829). Unlike the four settings above it carries no
// `contributes.configuration` entry (package.json), which is what keeps it out of the Settings UI
// and out of its completions while VS Code still reads it from settings.json. An undeclared key
// has no manifest default, so the default-on lives at the read site (extension.ts).
export const PROBE_SHARE_BEFORE_OPEN_SETTING = 'probeShareBeforeOpen';

// The context key the environment view's welcome contents are gated on. Its values are
// lib/credential.ts's CredentialState, published with `setContext` on every change; a view
// whose key was never published renders no welcome contents at all, so activation publishes
// `none` before it registers anything and before anything waits on the keychain.
export const CREDENTIAL_STATE_CONTEXT_KEY = 'kubecoderDesktop.credentialState';

// The two context keys the environment view's lists turn on, both published from the view's
// render. The first is `true` while the view shows the hidden list; a window that never published
// it reads it as false, which is the default list every window opens on. The second carries
// lib/env-list.ts's HiddenEnvironments and gates the empty default list's welcome contents.
export const HIDDEN_LIST_CONTEXT_KEY = 'kubecoderDesktop.hiddenListShown';
export const HIDDEN_ENVIRONMENTS_CONTEXT_KEY = 'kubecoderDesktop.hiddenEnvironments';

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

// The session verbs (R24/R26). The sparkle on an ENVIRONMENT row starts a session; the two on a
// SESSION row end it and attach it. The attach is the one verb whose work happens outside this
// extension — see IN_POD_OPEN_SESSION_PANEL_COMMAND_ID below.
export const CREATE_SESSION_COMMAND_ID = COMMAND_PREFIX + 'createSession';
export const STOP_SESSION_COMMAND_ID = COMMAND_PREFIX + 'stopSession';
export const ATTACH_SESSION_COMMAND_ID = COMMAND_PREFIX + 'attachSession';

// The IN-POD extension's command, invoked across the window's two extension hosts (R27). It is
// the one id here that this manifest does not contribute and this extension does not register:
// `kubecoder.` is the other project's prefix, and the registration is in
// vscode-extension/extension.ts. test/manifest.test.ts asserts it against that project's own
// manifest, which is the join between the two.
//
// The mechanism R26 originally named — the worker's `POST /local/sessions/{name}/open` — is
// bound to 127.0.0.1 inside the pod and is unreachable from a desktop
// (worker/internal/server/localserver.go).
export const IN_POD_OPEN_SESSION_PANEL_COMMAND_ID = 'kubecoder.openSessionPanel';

export const START_ENVIRONMENT_COMMAND_ID = COMMAND_PREFIX + 'startEnvironment';
// The spinner that takes Start's place while a start the operator pressed waits on the controller.
// Pressing it does nothing.
export const START_PENDING_COMMAND_ID = COMMAND_PREFIX + 'startPending';
export const RETRY_ENVIRONMENT_COMMAND_ID = COMMAND_PREFIX + 'retryEnvironment';
export const STOP_ENVIRONMENT_COMMAND_ID = COMMAND_PREFIX + 'stopEnvironment';
export const KILL_ENVIRONMENT_COMMAND_ID = COMMAND_PREFIX + 'killEnvironment';
export const OPEN_ENVIRONMENT_FILES_COMMAND_ID = COMMAND_PREFIX + 'openEnvironmentFiles';
export const RESTART_ENVIRONMENT_COMMAND_ID = COMMAND_PREFIX + 'restartEnvironment';
export const RESET_ENVIRONMENT_COMMAND_ID = COMMAND_PREFIX + 'resetEnvironment';
export const DELETE_ENVIRONMENT_COMMAND_ID = COMMAND_PREFIX + 'deleteEnvironment';
export const RENAME_ENVIRONMENT_COMMAND_ID = COMMAND_PREFIX + 'renameEnvironment';

// The timer row's two verbs: Run now inline, Delete in the row's context menu (lib/timers.ts).
// Neither is reachable from the palette, for the reason the environment verbs are not.
export const RUN_TIMER_COMMAND_ID = COMMAND_PREFIX + 'runTimer';
export const DELETE_TIMER_COMMAND_ID = COMMAND_PREFIX + 'deleteTimer';

// The environment view holds TWO kinds of row — an environment, and the session rows an expanded
// environment carries — and a menu entry that named the view alone would put an environment's
// buttons on its children too. The kind marker leading a row's `contextValue` is what tells them
// apart; the tokens after it on an environment row say which verbs that row offers
// (lib/env-actions.ts).
export const ENVIRONMENT_ROW_CONTEXT = 'kubecoderEnvironment';
export const SESSION_ROW_CONTEXT = 'kubecoderSession';
// The timers view's one row kind.
export const TIMER_ROW_CONTEXT = 'kubecoderTimer';

// The `when` clause a row menu entry carries: this view, this row KIND, and — for a verb the row
// offers conditionally — that verb's token. Tokens are word characters, so the `\b` boundaries
// match a whole token and never a prefix of a longer one (`start` never matches inside `restart`).
// Built here so the manifest's clauses and the tokens lib/ emits cannot drift apart;
// test/manifest.test.ts runs the host's own match between the two.
function rowWhen(view: string, kind: string, token?: string): string {
  const verb = token === undefined ? '' : '.*\\b' + token + '\\b';
  return 'view == ' + view + ' && viewItem =~ /^' + kind + '\\b' + verb + '/';
}

export function environmentRowWhen(token?: string): string {
  return rowWhen(ENVIRONMENTS_VIEW_ID, ENVIRONMENT_ROW_CONTEXT, token);
}

// The same, for the session rows an expanded environment carries. Their kind marker is what keeps
// an environment's buttons off them and theirs off it.
export function sessionRowWhen(token?: string): string {
  return rowWhen(ENVIRONMENTS_VIEW_ID, SESSION_ROW_CONTEXT, token);
}

export function timerRowWhen(token?: string): string {
  return rowWhen(TIMERS_VIEW_ID, TIMER_ROW_CONTEXT, token);
}
