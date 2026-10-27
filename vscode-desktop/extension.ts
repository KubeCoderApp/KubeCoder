import * as vscode from 'vscode';
import * as childProcess from 'node:child_process';
import * as os from 'node:os';
import {
  ATTACH_SESSION_COMMAND_ID,
  CAPACITY_VIEW_ID,
  CLEAR_CREDENTIAL_COMMAND_ID,
  CONFIG_SECTION,
  CONTROLLER_URL_SETTING,
  CREATE_ENVIRONMENT_COMMAND_ID,
  CREATE_SESSION_COMMAND_ID,
  CREDENTIAL_STATE_CONTEXT_KEY,
  DELETE_ENVIRONMENT_COMMAND_ID,
  DELETE_TIMER_COMMAND_ID,
  ENROLL_MACHINE_COMMAND_ID,
  ENTER_CREDENTIAL_COMMAND_ID,
  ENVIRONMENTS_VIEW_ID,
  HIDDEN_ENVIRONMENTS_CONTEXT_KEY,
  HIDDEN_LIST_CONTEXT_KEY,
  IN_POD_OPEN_SESSION_PANEL_COMMAND_ID,
  KILL_ENVIRONMENT_COMMAND_ID,
  OPEN_ENVIRONMENT_COMMAND_ID,
  OPEN_ENVIRONMENT_FILES_COMMAND_ID,
  OPEN_ENVIRONMENT_SSH_COMMAND_ID,
  OPEN_ENVIRONMENT_SSH_NEW_WINDOW_COMMAND_ID,
  OPEN_ENVIRONMENT_TUNNEL_COMMAND_ID,
  OPEN_ENVIRONMENT_TUNNEL_NEW_WINDOW_COMMAND_ID,
  OPEN_HELP_COMMAND_ID,
  PROBE_SHARE_BEFORE_OPEN_SETTING,
  RENAME_ENVIRONMENT_COMMAND_ID,
  RESET_ENVIRONMENT_COMMAND_ID,
  RESTART_ENVIRONMENT_COMMAND_ID,
  RETRY_ENVIRONMENT_COMMAND_ID,
  RUN_TIMER_COMMAND_ID,
  SHOW_DEFAULT_LIST_COMMAND_ID,
  SHOW_HIDDEN_LIST_COMMAND_ID,
  SHOW_SSH_ACTIONS_SETTING,
  SHOW_TUNNEL_ACTIONS_SETTING,
  START_ENVIRONMENT_COMMAND_ID,
  START_PENDING_COMMAND_ID,
  STOP_ENVIRONMENT_COMMAND_ID,
  STOP_SESSION_COMMAND_ID,
  TIMERS_VIEW_ID,
  UPDATE_MANIFEST_URL_SETTING,
} from './lib/views';
import { RELOAD_ACTION, SelfUpdate, updateInstalledMessage } from './lib/update';
import {
  credentialState,
  deleteCredential,
  readCredential,
  refusedByOutcome,
  trimCredential,
  writeCredential,
} from './lib/credential';
import type { CredentialState } from './lib/credential';
import {
  connectFleetStream,
  createEnvironment,
  deleteEnvironment,
  deleteTimer,
  enrollClient,
  failureCause,
  HELP_PATH,
  killEnvironment,
  listEnvironments,
  listRecentRepos,
  listSessionCwds,
  readCapacity,
  readControllerConfig,
  readControllerOrigin,
  readEnrollment,
  readSshOpenLink,
  readTunnelOpenLink,
  readTunnelStatus,
  renameEnvironment,
  resetEnvironment,
  restartEnvironment,
  runTimer,
  searchRepos,
  startEnvironment,
  startSession,
  startTunnel,
  stopEnvironment,
  stopSession,
} from './lib/controller';
import type {
  ControllerConfig,
  ControllerConfigRead,
  ControllerOutcome,
} from './lib/controller';
import { FleetStore, applyFrame, displayName } from './lib/fleet';
import type { FleetChange } from './lib/fleet';
import { environmentList, managingClient, startLeavesHiddenList } from './lib/env-list';
import type { EnvironmentList } from './lib/env-list';
import { environmentPicks, rowVerbs } from './lib/env-pick';
import {
  ENV_ROW_SCHEME,
  environmentResourceUri,
  environmentTooltip,
  statusIcon,
} from './lib/env-row';
import {
  confirmation,
  COPY_SHARE_PATH,
  environmentContextValue,
  lifecycleSlot,
  sambaTarget,
  shareAccess,
  SHARE_PROBE_CEILING_MS,
  SHARE_PROBE_NOTICE_MS,
} from './lib/env-actions';
import type {
  Confirmation,
  ConfirmedVerb,
  LifecycleVerb,
  OpenActions,
  ShareProbe,
} from './lib/env-actions';
import {
  REMOTE_URI_SCHEME,
  remoteTarget,
  sshAttachment,
  tunnelCandidates,
  windowAuthority,
} from './lib/open';
import type { OpenTransport } from './lib/open';
import { deviceLoginMessage, startTunnelFlow } from './lib/tunnel';
import type { DeviceLogin, TunnelFlowResult } from './lib/tunnel';
import { runEnrollment, suggestedClientName } from './lib/enrollment';
import type { EnrollmentResult } from './lib/enrollment';
import { CAPACITY_MIN_READ_GAP_MS, CAPACITY_TICK_MS, capacityRows } from './lib/capacity';
import type { CapacityRow } from './lib/capacity';
import { systemClock } from './lib/clock';
import type { Clock, ClockTimer } from './lib/clock';
import { RepoSearch } from './lib/create';
import type { RepoCatalog, RepoPick } from './lib/create';
import {
  SESSION_ROW_SCHEME,
  displayCwd,
  launchFolderPicks,
  sessionContextValue,
  sessionIcon,
  sessionRowId,
  sessionRowResourceUri,
  sessionRows,
  sessionTooltip,
  stopSessionConfirmation,
} from './lib/sessions';
import type { LaunchFolderPick, SessionRow } from './lib/sessions';
import type { RowIcon } from './lib/rows';
import {
  TIMERS_DAY_CHECK_MS,
  deleteTimerConfirmation,
  timerContextValue,
  timerDescription,
  timerIcon,
  timerTooltip,
  timersDayChange,
} from './lib/timers';
import { FleetSession } from './lib/stream';
import type { ConnectionState } from './lib/stream';
import type { CapacityView, Environment, Timer } from './contracts/contracts';

// The status-bar item's id — stable, so the operator can hide it from the status bar's own
// context menu, where `name` is what labels it.
const CONNECTION_ITEM_ID = 'kubecoderDesktop.connection';

// A row's icon, as lib/ describes it and the host takes it.
function themeIcon(icon: RowIcon): vscode.ThemeIcon {
  return new vscode.ThemeIcon(icon.icon, new vscode.ThemeColor(icon.color));
}

// The environment view's two levels: an environment, or one of the session rows an expanded
// environment carries. The wire's `Environment` has no discriminator of its own, so the children
// carry one.
type FleetNode = Environment | SessionRow;

function isEnvironment(node: FleetNode): node is Environment {
  return !('kind' in node);
}

// The environment view: the fleet the window holds, rendered from state. Every mutation of the
// store fires the whole view's change event — a `state` frame is a whole replacement and there is
// no edit tracking (R6) — and the rows are rebuilt from what the store holds at that moment.
//
// The root rows are one of the view's two lists, the default or the hidden (lib/env-list.ts), and
// every render hands the list it drew from to `present`, which carries the view's description and
// the context keys the title's actions and the welcome contents read.
//
// An environment row carries the bare display name and no description (R13): what the row says
// beyond its label is its icon, and what it says beyond that is in the hover. Its children are its
// sessions, which the store holds off the stream's own `sessions` frames — so a row's children are
// a synchronous read of what the window already has, and nothing is fetched to open one.
class FleetTree implements vscode.TreeDataProvider<FleetNode> {
  private readonly changed = new vscode.EventEmitter<void>();
  readonly onDidChangeTreeData = this.changed.event;
  readonly fleet: FleetStore;
  // Which of the two lists the view shows. Held here and nowhere else, so every window opens on
  // the default list.
  private hiddenShown = false;
  // Whether the store holds a fleet the window has read: set by the seed, dropped by the clear.
  private loaded = false;
  // The environments a start this window sent is still unanswered for. Each one's row shows a
  // spinner where its Start was (lib/env-actions.ts).
  private readonly startsPending = new Set<string>();

  constructor(
    private readonly observe: (change: FleetChange) => void,
    // Which open buttons a row may carry, as the settings and this window's attachment stand at
    // the moment it is rendered (R17-R19, R22). Neither is on the snapshot, so neither can be
    // computed from the element the host hands back.
    private readonly openActions: (env: Environment) => OpenActions,
    // Whether THIS window is attached to an environment (R15/R22's one resolution). It is what
    // decides whether that environment's session rows offer the attach arrow (R26), and it is not
    // on the snapshot either — it settles once, and the resolution re-renders the tree when it
    // does.
    private readonly attachedTo: (envId: string) => boolean,
    private readonly present: (list: EnvironmentList, hiddenShown: boolean) => void
  ) {
    this.fleet = new FleetStore((change) => this.fold(change));
  }

  // Re-render from what the store already holds. The rows are a function of more than the fleet —
  // a setting the operator edited and the attachment resolving both change which buttons a row
  // offers without any environment moving, and the attachment also moves its environment into the
  // default list.
  refresh(): void {
    this.changed.fire();
    this.present(this.list(), this.hiddenShown);
  }

  // The title's eye and Back arrow: swaps the view between its two lists.
  showHidden(hiddenShown: boolean): void {
    this.hiddenShown = hiddenShown;
    this.refresh();
  }

  // A start press went to the controller: the row's Start gives way to a spinner until it answers.
  startPressed(env: Environment): void {
    this.startsPending.add(env.envId);
    this.refresh();
  }

  // The controller answered a start press. An environment of the operator's own leaves the hidden
  // list as it starts, so a view showing that list follows an accepted start back to the default
  // one.
  startAnswered(env: Environment, accepted: boolean): void {
    this.startsPending.delete(env.envId);
    if (accepted && this.hiddenShown && startLeavesHiddenList(env)) {
      this.hiddenShown = false;
    }
    this.refresh();
  }

  startPending(envId: string): boolean {
    return this.startsPending.has(envId);
  }

  getChildren(element?: FleetNode): FleetNode[] {
    if (element === undefined) {
      return this.list().rows;
    }
    if (!isEnvironment(element)) {
      return [];
    }
    return sessionRows(
      element.envId,
      this.fleet.sessions(element.envId),
      element.status !== 'running'
    );
  }

  getTreeItem(node: FleetNode): vscode.TreeItem {
    if (isEnvironment(node)) {
      return this.environmentItem(node);
    }
    return sessionItem(node, this.attachedTo(node.envId));
  }

  dispose(): void {
    this.changed.dispose();
  }

  private environmentItem(environment: Environment): vscode.TreeItem {
    const item = new vscode.TreeItem(displayName(environment));
    // The row's identity across a re-render. Every fold rebuilds the whole tree from the store,
    // and a `state` frame replaces the element object outright, so without an explicit id the
    // host has nothing to recognize the row it was already showing by — selection and expansion
    // would reset under a fleet that is merely moving.
    item.id = environment.envId;
    item.iconPath = themeIcon(statusIcon(environment));
    // Which buttons the host draws on this row, and which of its verbs the row's right-click
    // menu carries (R16). An environment and the sessions under it are rows in the same view, so
    // the kind marker leading this value is what keeps an environment's buttons off its children
    // (lib/env-actions.ts, lib/views.ts).
    item.contextValue = environmentContextValue(
      environment,
      this.openActions(environment),
      this.startPending(environment.envId)
    );
    // Synthetic, and addressed by nothing: it is what the decoration provider keys the
    // attached-environment marker on (R15).
    item.resourceUri = vscode.Uri.parse(environmentResourceUri(environment.envId));
    // Plain markdown: the card carries no `command:` link, so the string stays untrusted, and it
    // is not flagged `supportThemeIcons` — that flag would iconify the `$(…)` sequences wire
    // text carries into the hover (env-row.ts), which no code span can escape.
    item.tooltip = new vscode.MarkdownString(environmentTooltip(environment));
    // The twistie says there is something under this row, so it is drawn only where there is
    // (R4): a row that is a KubeCoder environment already says sessions are the thing it could
    // hold, and the missing expander is what says it holds none right now. The set is what it is
    // drawn on and the status is no part of the question — an environment that is not running
    // still reports the sessions it last had, and those rows open under it carrying no verbs
    // (lib/sessions.ts).
    item.collapsibleState =
      this.fleet.sessions(environment.envId).length > 0
        ? vscode.TreeItemCollapsibleState.Collapsed
        : vscode.TreeItemCollapsibleState.None;
    return item;
  }

  private list(): EnvironmentList {
    return environmentList({
      fleet: this.fleet.list(),
      loaded: this.loaded,
      hiddenShown: this.hiddenShown,
      attached: this.attachedTo,
    });
  }

  // Folds one change into the view: the store has already taken it, so the rows are rebuilt from
  // what it now holds and the change itself is passed on to what else reads the fleet. A timer
  // moving moves no environment row.
  private fold(change: FleetChange): void {
    if (change.kind === 'seeded') {
      this.loaded = true;
    }
    if (change.kind === 'cleared') {
      this.loaded = false;
    }
    if (change.kind !== 'timer' && change.kind !== 'timer-gone') {
      this.refresh();
    }
    this.observe(change);
  }
}

// What the environment view shows beside its rows, set from the list a render drew: the
// description on the view's handle, and the two context keys the title's swap and the empty
// default list's welcome contents are gated on (lib/views.ts). The view re-renders on every frame,
// so each is set only when its value moves.
class EnvironmentsPresentation {
  private readonly published = new Map<string, unknown>();

  constructor(private readonly view: () => vscode.TreeView<FleetNode>) {}

  apply(list: EnvironmentList, hiddenShown: boolean): void {
    const view = this.view();
    if (view.description !== list.description) {
      view.description = list.description;
    }
    this.publish(HIDDEN_LIST_CONTEXT_KEY, hiddenShown);
    this.publish(HIDDEN_ENVIRONMENTS_CONTEXT_KEY, list.hiddenEnvironments);
  }

  private publish(key: string, value: unknown): void {
    if (this.published.get(key) === value) {
      return;
    }
    this.published.set(key, value);
    void vscode.commands.executeCommand('setContext', key, value);
  }
}

// The fleet's label for an env-id — the one the environment view draws — and the env-id itself for
// an environment this window does not hold.
function labelIn(fleet: FleetStore, envId: string): string {
  const environment = fleet.environment(envId);
  return environment === undefined ? envId : displayName(environment);
}

// The timers view (R7): every timer of every project, as the store holds them off the stream's
// timer channel — seeded on connect and pushed on every change, so nothing here fetches or polls.
// Every change the owner hands it re-renders the rows whole, as the environment view does; the
// row's id is what keeps the one a frame replaced where it was. The one re-render nothing on the
// stream announces is the day changing in a timer's zone: a row shows a time on its own day
// without its date.
class TimersTree implements vscode.TreeDataProvider<Timer> {
  private readonly changed = new vscode.EventEmitter<void>();
  readonly onDidChangeTreeData = this.changed.event;
  // The one timer this view holds: the next look at the wall clock for the day change.
  private timer: ClockTimer | null = null;
  private disposed = false;

  constructor(
    private readonly fleet: FleetStore,
    private readonly clock: Clock
  ) {}

  refresh(): void {
    this.changed.fire();
    this.cancelTimer();
    if (this.disposed) {
      return;
    }
    const dayChange = timersDayChange(this.fleet.timers(), this.clock.now());
    if (dayChange !== undefined) {
      this.watch(dayChange);
    }
  }

  getChildren(element?: Timer): Timer[] {
    return element === undefined ? this.fleet.timers() : [];
  }

  getTreeItem(timer: Timer): vscode.TreeItem {
    const now = this.clock.now();
    const item = new vscode.TreeItem(timer.title);
    item.id = timer.timerId;
    item.description = timerDescription(timer, now);
    item.iconPath = themeIcon(timerIcon(timer));
    // Run now inline and Delete in the context menu (lib/timers.ts, lib/views.ts).
    item.contextValue = timerContextValue(timer);
    // Not flagged `supportThemeIcons`: the hover is built out of wire text (lib/timers.ts).
    item.tooltip = new vscode.MarkdownString(
      timerTooltip(timer, (envId) => labelIn(this.fleet, envId), now)
    );
    return item;
  }

  dispose(): void {
    this.disposed = true;
    this.cancelTimer();
    this.changed.dispose();
  }

  // Re-renders once the wall clock reads `dayChange` or later, looking at most every
  // TIMERS_DAY_CHECK_MS: a machine that slept through the change redraws on waking.
  private watch(dayChange: number): void {
    const left = dayChange - this.clock.now();
    if (left <= 0) {
      this.refresh();
      return;
    }
    this.timer = this.clock.after(Math.min(left, TIMERS_DAY_CHECK_MS), () => {
      this.timer = null;
      this.watch(dayChange);
    });
  }

  private cancelTimer(): void {
    if (this.timer !== null) {
      this.timer.cancel();
      this.timer = null;
    }
  }
}

// One session under its environment. `attachable` says whether this window is attached to the
// environment the row belongs to, which is the only one whose sessions can be attached (R26).
function sessionItem(child: SessionRow, attachable: boolean): vscode.TreeItem {
  const session = child.session;
  const item = new vscode.TreeItem(session.title);
  item.id = sessionRowId(child.envId, session.name);
  // The row's own two buttons (R24), and the kind marker that keeps its environment's off it. A
  // lingering row carries the marker alone, which is what leaves it with none.
  item.contextValue = sessionContextValue(child, attachable);
  // The folder in the TUI's display form (D087): relative under `/work`, absolute outside it.
  item.description = displayCwd(session.cwd);
  item.iconPath = themeIcon(sessionIcon(child));
  // Synthetic, and addressed by nothing: it is the resource the decoration provider mutes this
  // row's label through, and a row that is not muted carries none.
  const muted = sessionRowResourceUri(child);
  if (muted !== undefined) {
    item.resourceUri = vscode.Uri.parse(muted);
  }
  // Not flagged `supportThemeIcons`, for the reason the environment hover is not: the title is
  // free text off a Claude transcript, and a `$(…)` in it must reach the operator as text.
  item.tooltip = new vscode.MarkdownString(sessionTooltip(child, Date.now()));
  return item;
}

// The capacity view: the second panel in the container, pinned to the bottom (R9). Capacity is
// not on the state stream, so it is read — and there is no refresh button (R11), so the reads are
// paced rather than pressed:
//
//   * nothing is read while the view is not VISIBLE. A view collapsed to its header, or one whose
//     container is not open, costs the controller nothing — which is also what makes remembering
//     the collapsed state worth something;
//   * a panel that becomes visible reads at once, and so does a credential that lands: what the
//     operator just opened shows the fleet as it stands rather than a gap-delayed answer;
//   * while it is visible the figures are re-read every CAPACITY_TICK_MS, because the node-wide
//     memory sample moves with nothing on the stream to announce it;
//   * a fleet that moved is figures that moved and reads at once too — but no fleet-change read
//     starts within CAPACITY_MIN_READ_GAP_MS of the last one, which is what bounds a provisioning
//     burst. That floor is under fleet-change reads alone: the two moves above are the operator's
//     own and read at once whatever the gap says.
//
// A burst of frames arriving under a read in flight collapses into one further read: the figures
// are marked stale and one more read goes when that gap has passed, rather than the instant the
// read in flight lands.
class CapacityTree implements vscode.TreeDataProvider<CapacityRow> {
  private readonly changed = new vscode.EventEmitter<void>();
  readonly onDidChangeTreeData = this.changed.event;
  private rows: CapacityRow[] = [];
  private visible = false;
  private ready = false;
  private reading = false;
  // A read is wanted beyond the tick — and `unpaced`, one the gap does not hold back.
  private stale = false;
  private unpaced = false;
  // When the last read STARTED. Both cadences are measured from it, so a slow answer does not
  // push the next read out by its own duration.
  private startedAt: number | undefined;
  // The one timer this view holds: the next read, whichever cadence asked for it.
  private timer: ClockTimer | null = null;
  // Bumped by every drop of the figures. A read that started before one is answering a question
  // that no longer stands — the credential it was made with is gone — so its rows are discarded.
  private generation = 0;
  private disposed = false;

  constructor(
    private readonly load: () => Promise<ControllerOutcome<CapacityView>>,
    private readonly labelFor: (envId: string) => string,
    private readonly clock: Clock
  ) {}

  getChildren(element?: CapacityRow): CapacityRow[] {
    return element === undefined ? this.rows : element.children || [];
  }

  getTreeItem(row: CapacityRow): vscode.TreeItem {
    const item = new vscode.TreeItem(row.label);
    item.id = row.id;
    item.description = row.description;
    item.tooltip = row.tooltip;
    item.iconPath = themeIcon(row.icon);
    // The per-env breakdown folds into the row that states the count. Its expansion is the
    // host's to remember, which is what the stable id above is for.
    item.collapsibleState =
      row.children && row.children.length > 0
        ? vscode.TreeItemCollapsibleState.Collapsed
        : vscode.TreeItemCollapsibleState.None;
    return item;
  }

  setVisible(visible: boolean): void {
    this.visible = visible;
    this.request(true);
  }

  // The window holds a credential the controller has not refused. Until it does there is nothing
  // to ask with, and the figures are not the panel's first-run surface (R12) — so they go.
  setReady(ready: boolean): void {
    this.ready = ready;
    if (ready) {
      this.request(true);
      return;
    }
    this.clear();
  }

  // The fleet moved. Paced: this read waits out whatever is left of the gap since the last one
  // started.
  refresh(): void {
    this.request(false);
  }

  dispose(): void {
    this.disposed = true;
    this.cancelTimer();
    this.changed.dispose();
  }

  private request(unpaced: boolean): void {
    if (this.visible && this.ready) {
      this.stale = true;
      this.unpaced = this.unpaced || unpaced;
    }
    this.schedule();
  }

  // The one place that decides whether a read goes now, later, or not at all. Every move of the
  // state it reads ends here, so the single timer it holds is always the one the state as it
  // stands asks for — and a view that is hidden or has no credential holds none.
  private schedule(): void {
    this.cancelTimer();
    if (this.disposed || this.reading || !this.visible || !this.ready) {
      return;
    }
    const delay = this.delayUntilRead();
    if (delay <= 0) {
      void this.read();
      return;
    }
    this.timer = this.clock.after(delay, () => {
      this.timer = null;
      this.schedule();
    });
  }

  private delayUntilRead(): number {
    // Nothing read yet, or a read the gap does not govern: the panel opening, and the credential
    // landing.
    if (this.startedAt === undefined || (this.stale && this.unpaced)) {
      return 0;
    }
    const gap = this.stale ? CAPACITY_MIN_READ_GAP_MS : CAPACITY_TICK_MS;
    return gap - (this.clock.now() - this.startedAt);
  }

  private clear(): void {
    this.generation += 1;
    this.stale = false;
    this.unpaced = false;
    this.cancelTimer();
    if (this.rows.length === 0) {
      return;
    }
    this.rows = [];
    this.changed.fire();
  }

  private cancelTimer(): void {
    if (this.timer !== null) {
      this.timer.cancel();
      this.timer = null;
    }
  }

  // One read, start to finish. It ends by scheduling again: the tick and a change that arrived
  // while this read was in flight are the same question, asked of the state as it now stands.
  private async read(): Promise<void> {
    this.reading = true;
    this.stale = false;
    this.unpaced = false;
    this.startedAt = this.clock.now();
    const generation = this.generation;
    try {
      const outcome = await this.load();
      if (!this.disposed && generation === this.generation) {
        this.rows = capacityRows(outcome, this.labelFor);
        this.changed.fire();
      }
    } finally {
      this.reading = false;
    }
    this.schedule();
  }
}

// R19's two visibility settings, read at render rather than at activation: an edited setting takes
// effect on the next re-render, the way the controller URL takes effect on the next call. An unset
// one is ON, which is what the manifest's `default: true` says — so an untouched install shows
// exactly what the deployment composes.
function openSettings(): { ssh: boolean; tunnel: boolean } {
  const config = vscode.workspace.getConfiguration(CONFIG_SECTION);
  return {
    ssh: config.get<boolean>(SHOW_SSH_ACTIONS_SETTING) !== false,
    tunnel: config.get<boolean>(SHOW_TUNNEL_ACTIONS_SETTING) !== false,
  };
}

// This window's own remote authority. A UI extension can read it because the workspace is shared
// across the window's two extension hosts; a window with no folder open carries none and is not
// attached to anything (lib/open.ts).
function workspaceAuthority(): string | undefined {
  const folders = vscode.workspace.workspaceFolders;
  return folders === undefined || folders.length === 0 ? undefined : folders[0].uri.authority;
}

// Which environment THIS window is attached to (R15/R22), resolved once and shared: the row's
// decoration and the open pair the attached row drops both read this one answer.
//
// SSH matches straight off the snapshot — `ssh-remote+ubuntu@<dnsName>` against
// `endpoints.dnsName`. The tunnel authority has no surface-① counterpart, so each environment
// whose tunnel is ACTIVE is probed through the same `307`-`Location` read the open buttons perform
// (vscode-desktop/docs/open-transports.md).
//
// A probe that got an ANSWER is never repeated: the tunnel name is minted per pod and this
// window's authority does not move, so the whole resolution costs at most one request per
// environment. A probe that FAILED is not recorded, which is what lets a window that came up
// before the controller was reachable settle later.
class AttachedWindow {
  private readonly resolved = new vscode.EventEmitter<string>();
  readonly onDidResolve = this.resolved.event;
  private readonly probed = new Set<string>();
  private attached: { envId: string; transport: OpenTransport } | undefined;
  private probing = false;

  constructor(
    private readonly readTunnelLink: (envId: string) => Promise<ControllerOutcome<string>>
  ) {}

  // The transport this window is attached to `envId` over, and undefined for every other row.
  transportFor(envId: string): OpenTransport | undefined {
    return this.attached !== undefined && this.attached.envId === envId
      ? this.attached.transport
      : undefined;
  }

  // Re-run against the fleet as it stands. Once it has settled there is nothing left to look for:
  // the environment behind an authority does not change while the window is open.
  refresh(environments: Environment[]): void {
    if (this.attached !== undefined) {
      return;
    }
    const authority = windowAuthority(workspaceAuthority());
    if (authority === undefined) {
      return;
    }
    if (authority.transport === 'ssh') {
      const envId = sshAttachment(authority.authority, environments);
      if (envId !== undefined) {
        this.settle(envId, 'ssh');
      }
      return;
    }
    void this.probe(authority.authority, tunnelCandidates(environments));
  }

  dispose(): void {
    this.resolved.dispose();
  }

  // One sweep at a time: a burst of frames must not put the same environment on the wire twice.
  // Whatever a sweep misses, the next fleet change brings round again.
  private async probe(authority: string, candidates: string[]): Promise<void> {
    if (this.probing) {
      return;
    }
    this.probing = true;
    try {
      for (const envId of candidates) {
        if (this.attached !== undefined || this.probed.has(envId)) {
          continue;
        }
        const outcome = await this.readTunnelLink(envId);
        if (outcome.outcome !== 'ok') {
          continue;
        }
        const target = remoteTarget(outcome.body);
        if (target === undefined) {
          continue;
        }
        this.probed.add(envId);
        if (target.authority === authority) {
          this.settle(envId, 'tunnel');
        }
      }
    } finally {
      this.probing = false;
    }
  }

  private settle(envId: string, transport: OpenTransport): void {
    this.attached = { envId, transport };
    this.resolved.fire(envId);
  }
}

// R15's marker: the row of the environment this window is attached to carries a badge and a
// colour, put there by a FileDecorationProvider over the row's synthetic `resourceUri` — the
// mechanism git tints Explorer rows with, so it reads as native rather than as a second label.
const ATTACHED_DECORATION_BADGE = '●';
const ATTACHED_DECORATION_TOOLTIP = 'This window is attached to this environment';

// The managed environment's mark: a badge beside the attached marker, through the same provider.
// Which client manages an environment is fixed when it is created, so the decoration the host
// caches for the row's URI never goes stale on that account. A badge is at most two characters,
// which an attached managed row's pair of marks is.
const MANAGED_DECORATION_BADGE = 'M';

// The muted session row (R3, and the lingering rows under an environment that is not running): a
// decoration is the one mechanism that reaches a row's LABEL, which is what makes such a row read
// as secondary beside a live interactive one at a glance. The tint is the theme's own disabled
// colour, the same one the icons take for a session that is not running.
const MUTED_SESSION_COLOR = 'disabledForeground';

// The decorations this extension's two kinds of row carry. Both hang off a synthetic
// `resourceUri` the row sets and nothing opens, and the scheme is what tells them apart.
class RowDecorations implements vscode.FileDecorationProvider {
  private readonly changed = new vscode.EventEmitter<vscode.Uri[]>();
  readonly onDidChangeFileDecorations = this.changed.event;

  constructor(
    private readonly attached: AttachedWindow,
    // The environment the fleet holds under an env-id, which a row the host asks about is drawn
    // from.
    private readonly environment: (envId: string) => Environment | undefined
  ) {}

  // The host calls this for every resource it renders, this extension's rows and every file in the
  // window alike, so the scheme is the first gate — it is what tells one from the other.
  provideFileDecoration(uri: vscode.Uri): vscode.FileDecoration | undefined {
    // A session row carries its URI only while it is muted (lib/sessions.ts), so the scheme alone
    // answers for it — which is why no session row is ever re-decorated: the host caches a
    // decoration per URI, and this one never moves.
    if (uri.scheme === SESSION_ROW_SCHEME) {
      return { color: new vscode.ThemeColor(MUTED_SESSION_COLOR) };
    }
    if (uri.scheme !== ENV_ROW_SCHEME) {
      return undefined;
    }
    const envId = uri.path.slice(1);
    const attached = this.attached.transportFor(envId) !== undefined;
    const environment = this.environment(envId);
    const manager = environment === undefined ? undefined : managingClient(environment);
    if (!attached && manager === undefined) {
      return undefined;
    }
    const badges: string[] = [];
    const tooltips: string[] = [];
    if (attached) {
      badges.push(ATTACHED_DECORATION_BADGE);
      tooltips.push(ATTACHED_DECORATION_TOOLTIP);
    }
    if (manager !== undefined) {
      badges.push(MANAGED_DECORATION_BADGE);
      tooltips.push('Managed by ' + manager);
    }
    // The colour is the attached marker's alone: a managed row reads as one by its badge.
    return {
      badge: badges.join(''),
      tooltip: tooltips.join(' · '),
      color: attached ? new vscode.ThemeColor('charts.blue') : undefined,
    };
  }

  // The attachment resolves after the first rows are already drawn — the SSH match needs the
  // fleet and the tunnel probe is a request — so the row is re-decorated when it does.
  refresh(envId: string): void {
    this.changed.fire([vscode.Uri.parse(environmentResourceUri(envId))]);
  }

  dispose(): void {
    this.changed.dispose();
  }
}

// The connection indicator (R8): a status-bar item carrying a spinner and a word while the window
// is connecting or reconnecting, and nothing at all the rest of the time. It reports the
// connection and only the connection — capacity has its own view and never returns to the status
// bar (R9).
class ConnectionIndicator {
  private readonly item: vscode.StatusBarItem;

  constructor() {
    this.item = vscode.window.createStatusBarItem(
      CONNECTION_ITEM_ID,
      vscode.StatusBarAlignment.Left,
      0
    );
    // `$(sync~spin)` is the spinning codicon — the spinner is the whole point of the item, since
    // it is what draws the eye to a window that has lost the fleet.
    this.item.text = '$(sync~spin) Connecting to KubeCoder…';
    this.item.name = 'KubeCoder connection';
    this.item.tooltip = 'KubeCoder: connecting to the controller';
  }

  update(state: ConnectionState): void {
    if (state === 'connecting') {
      this.item.show();
      return;
    }
    this.item.hide();
  }

  dispose(): void {
    this.item.dispose();
  }
}

// What a rejection is called when it is reported. Anything can be thrown; a message is what the
// operator can act on.
function causeOf(err: unknown): string {
  return String(err instanceof Error && err.message ? err.message : err);
}

// The one place the context key the manifest's welcome contents are gated on is written. A view
// whose key was never published renders no welcome contents at all (lib/views.ts), so activation
// writes a state ahead of everything and `ControllerAccess` writes every state after it.
async function publishCredentialState(state: CredentialState): Promise<void> {
  await vscode.commands.executeCommand('setContext', CREDENTIAL_STATE_CONTEXT_KEY, state);
}

// What the operator watches while a credential verb waits on activation's read. A keychain that
// is locked rather than merely slow holds that read open for as long as its unlock prompt sits.
const KEYCHAIN_WAIT_TITLE = 'KubeCoder: waiting for the keychain';

// The credential this window holds, and everything that reaches the controller with it.
//
// Three facts decide what the panel shows: whether SecretStorage answered the read at all,
// whether it holds a credential, and whether the controller has since refused it. All three are
// published on one context key, which the manifest's welcome contents are gated on — so a machine
// with no credential, one whose credential was refused, and one whose storage would not say, each
// land on a surface that says which (R12) rather than on an empty tree or an error.
class ControllerAccess {
  private credential: string | undefined;
  private refused = false;
  // Set where activation's read rejected. Nothing re-reads storage, so what this machine holds
  // stays unknown for the window — until a write, which is known whatever the read would not say.
  private unreadable = false;
  // Whether activation's read has answered. Read to decide whether a credential verb has to show
  // the operator that it is waiting: a wait that is already over is nothing to report.
  private answered = false;
  // Activation's SecretStorage read, in flight. Everything that touches the credential waits on
  // it first: both palette commands are registered before it lands, and a keychain that is
  // locked rather than merely slow holds it open on an unlock prompt — which is the wait the two
  // credential verbs show progress over. A command that ran inside that window without waiting
  // would be undone by the read it raced — an entered credential the panel then reports as
  // absent, a cleared one the window goes on presenting. It never rejects (`load`), so no awaiter
  // of it becomes an unhandled rejection of its own.
  private readonly loaded: Promise<void>;

  constructor(
    private readonly secrets: vscode.SecretStorage,
    private readonly onCredentialState: (state: CredentialState) => void
  ) {
    this.loaded = this.load();
  }

  // Reads the stored credential and publishes the state it implies. A keychain that refuses the
  // read is a state rather than an exception: nothing here is behind a press, so the welcome
  // contents `unreadable` gates are the whole of the report.
  private async load(): Promise<void> {
    try {
      this.credential = await readCredential(this.secrets);
    } catch {
      this.unreadable = true;
    }
    this.answered = true;
    await this.publish();
  }

  // Activation's read, waited on where the operator can see it. Both callers were pressed, and a
  // press answered by nothing at all for the length of an unlock prompt is the one this replaces;
  // progress for an action the operator took is not the notification delivery v1 leaves out (R31).
  private async waitForKeychain(): Promise<void> {
    if (this.answered) {
      await this.loaded;
      return;
    }
    await vscode.window.withProgress(
      { location: vscode.ProgressLocation.Notification, title: KEYCHAIN_WAIT_TITLE },
      () => this.loaded
    );
  }

  // Every controller call this extension makes goes through here — the fleet stream's dial
  // included — so the one answer that changes what the panel shows, a 401, is acted on in one
  // place instead of at each call site. The outcome is handed back untouched; what to say about
  // it is the caller's.
  async call<T>(
    send: (config: ControllerConfig) => Promise<ControllerOutcome<T>>
  ): Promise<ControllerOutcome<T>> {
    await this.loaded;
    const read = this.read();
    if (read.outcome !== 'ok') {
      return { outcome: 'failed', reason: read.reason };
    }
    const outcome = await send(read.config);
    await this.observe(outcome);
    return outcome;
  }

  // F1 → "KubeCoder: Enter Credential". The manual way in, and the fallback behind every other
  // one: paste the credential the controller issued for this machine.
  async enterCredential(): Promise<void> {
    const entered = await vscode.window.showInputBox({
      title: 'KubeCoder credential',
      prompt:
        "Paste the credential the controller issued for this machine. It is held in VS Code's" +
        ' secret storage.',
      password: true,
      ignoreFocusOut: true,
    });
    const credential = trimCredential(entered);
    if (credential === undefined) {
      return;
    }

    // Waited on here rather than before the box, so a locked keychain delays the write and not
    // the prompt: what the operator just entered is the newer fact and lands on top of the read.
    // A write the keychain refused has already been reported by `store`, and the paste reached
    // nothing — so there is no fleet to read with it.
    if (!(await this.store(credential))) {
      return;
    }

    // The entry is an action the operator took, so its outcome is reported back to them — which
    // is not the notification delivery v1 leaves out (R31). This read is that report and nothing
    // else: the session publishing `ready` started raises no message on any answer, so a
    // controller that cannot be reached would otherwise leave the press with no reply at all. A
    // refusal is not reported here either: it is the state the panel has just been put into.
    const outcome = await this.call(listEnvironments);
    if (outcome.outcome === 'problem' || outcome.outcome === 'failed') {
      vscode.window.showWarningMessage(
        'KubeCoder: the credential was stored, but the fleet could not be read — ' +
          failureCause(outcome)
      );
    }
  }

  // F1 → "KubeCoder: Enroll This Machine", and the first-run panel's own button (R35). The way in
  // that needs nothing pasted: this machine asks the controller to enroll it under a name, shows
  // the verification code, and the operator approves it in Telegram after comparing that code.
  // The credential the approval mints is collected by the poll and stored here, so the panel is
  // live in the same window — nothing is restarted and nothing is pasted.
  //
  // Both routes behind it are unauthenticated, so this runs in every credential state — including
  // one the controller refused, where re-enrolling under the same name replaces the record.
  async enrollMachine(): Promise<void> {
    const origin = readControllerOrigin(this.controllerUrl());
    if (origin.outcome !== 'ok') {
      vscode.window.showErrorMessage(
        'KubeCoder: could not enroll this machine — ' + origin.reason + '.'
      );
      return;
    }

    // The name this machine is enrolled under. The controller normalises and validates it — and
    // its refusal is relayed like any other — so what is offered here is a seed off the hostname
    // and nothing is refused locally.
    const typed = await vscode.window.showInputBox({
      title: 'Enroll this machine with KubeCoder',
      prompt:
        'Name this machine. You approve the request in Telegram, and the controller issues the' +
        ' credential to the name you approve.',
      value: suggestedClientName(os.hostname()),
      ignoreFocusOut: true,
    });
    const name = typed === undefined ? '' : typed.trim();
    if (name === '') {
      return;
    }

    // A cancellable progress notification rather than a modal: the operator has to leave the
    // window for Telegram, and the notification is what carries the verification code while they
    // are away.
    const result = await vscode.window.withProgress<EnrollmentResult>(
      {
        location: vscode.ProgressLocation.Notification,
        title: 'KubeCoder: enrolling this machine',
        cancellable: true,
      },
      (progress, token) =>
        runEnrollment({
          park: () => enrollClient(origin.baseUrl, name),
          poll: (requestId) => readEnrollment(origin.baseUrl, requestId),
          report: (message) => progress.report({ message }),
          cancelled: () => token.isCancellationRequested,
          sleep: (delayMs) => cancellableSleep(delayMs, token),
        })
    );
    await this.applyEnrollment(result);
  }

  // What the operator is told once the flow has ended. A cancelled flow says nothing — the
  // operator ended the wait. `gone` is start over and is deliberately not worded as a refusal: it
  // is also what an approval collected too late answers, and what a controller restart leaves
  // behind.
  private async applyEnrollment(result: EnrollmentResult): Promise<void> {
    if (result.outcome === 'approved') {
      // The panel is live from here: publishing `ready` is what starts the stream and the fetch,
      // so nothing probes the controller again to report this one. A credential the keychain
      // refused to take is not an enrollment to announce; `store` reported that already.
      if (!(await this.store(result.credential))) {
        return;
      }
      void vscode.window.showInformationMessage(
        'KubeCoder: this machine is enrolled as ' + result.name + '.',
        { modal: false }
      );
      return;
    }
    if (result.outcome === 'denied') {
      vscode.window.showWarningMessage(
        'KubeCoder: the request to enroll this machine as ' + result.name + ' was denied.'
      );
      return;
    }
    if (result.outcome === 'gone') {
      vscode.window.showWarningMessage(
        'KubeCoder: the enrollment request is no longer available — it may have expired. Enroll' +
          ' this machine again.'
      );
      return;
    }
    if (result.outcome === 'failed') {
      vscode.window.showErrorMessage(
        'KubeCoder: could not enroll this machine — ' + result.reason + '.'
      );
    }
  }

  // F1 → "KubeCoder: Clear Credential". Drops the credential and returns the panel to its
  // first-run state. A minted credential is displayable once, so what is dropped here is gone:
  // the way back is a new one.
  //
  // It is offered wherever a credential MAY be held, the window whose read failed included — that
  // failure can be transient, and clearing is the only way out of a bad stored credential short
  // of a reload. There the move to first-run reports nothing, because nothing ever said what was
  // held, so the press is answered in words instead.
  async clearCredential(): Promise<void> {
    await this.waitForKeychain();
    const unknown = this.unreadable;
    try {
      await deleteCredential(this.secrets);
    } catch (err) {
      vscode.window.showErrorMessage(
        'KubeCoder: the credential could not be cleared — ' + causeOf(err) + '.'
      );
      return;
    }
    this.credential = undefined;
    this.refused = false;
    this.unreadable = false;
    await this.publish();
    if (unknown) {
      void vscode.window.showInformationMessage(
        'KubeCoder: the stored credential was cleared.',
        { modal: false }
      );
    }
  }

  // The one place a credential is written: SecretStorage first, then the window's own copy, then
  // the state the panel renders off it. Both ways in — the enrollment poll's answer and a pasted
  // one — land here, so neither can leave the panel saying something storage does not. Both are
  // behind a press, so a keychain that refuses the write is reported; answering `false` is what
  // keeps the caller from going on to announce a credential that reached nothing.
  private async store(credential: string): Promise<boolean> {
    await this.waitForKeychain();
    try {
      await writeCredential(this.secrets, credential);
    } catch (err) {
      vscode.window.showErrorMessage(
        'KubeCoder: the credential could not be stored — ' + causeOf(err) + '.'
      );
      return false;
    }
    this.credential = credential;
    this.refused = false;
    // What was just written is known, whatever activation's read would not say.
    this.unreadable = false;
    await this.publish();
    return true;
  }

  // The two values a call needs, read at invocation: an edited setting takes effect on the next
  // call rather than on the next window.
  private read(): ControllerConfigRead {
    return readControllerConfig(this.controllerUrl(), this.credential);
  }

  private controllerUrl(): string | undefined {
    return vscode.workspace.getConfiguration(CONFIG_SECTION).get<string>(CONTROLLER_URL_SETTING);
  }

  private async observe(outcome: ControllerOutcome<unknown>): Promise<void> {
    const refused = refusedByOutcome(this.refused, outcome);
    if (refused === this.refused) {
      return;
    }
    this.refused = refused;
    await this.publish();
  }

  // The context key first, so the welcome contents a cleared or refused credential falls back to
  // are already gated on the new state when the tree that hides them empties.
  private async publish(): Promise<void> {
    const state = credentialState(this.credential, this.refused, this.unreadable);
    await publishCredentialState(state);
    this.onCredentialState(state);
  }
}

// The modal's own affirmative. A modal dialog draws its Cancel button itself, so this is the only
// label the extension authors, and it is what the answer is compared against — a dismissed dialog
// answers undefined and creates nothing.
const CREATE_CONFIRM = 'Create';

// The repo picker (R30): the controller's MRU, refining into its fuzzy search as the operator
// types. Resolves to the `owner/Name` that was accepted, or undefined for a picker that was
// dismissed. Everything the list holds and every read behind it is lib/create.ts's; this is the
// host half — the QuickPick, its events, and the disposal that ends both.
function pickRepo(catalog: RepoCatalog): Promise<string | undefined> {
  const picker = vscode.window.createQuickPick<RepoPick>();
  picker.title = 'Create an environment';
  picker.placeholder = 'Pick a recent repository, or type to search';
  // Checking how a repo is spelled is the one thing a repo picker invites, so a switch to
  // another window must not dismiss it — the same setting the credential and rename boxes carry.
  picker.ignoreFocusOut = true;

  // The list the host is currently showing. A busy render hands back the SAME array — the answer
  // that is still on screen under the spinner — so comparing the reference is what keeps a
  // keystroke from re-assigning `items` and resetting the operator's place in the list.
  let shown: RepoPick[] | undefined;
  const search = new RepoSearch(catalog, (listing) => {
    picker.busy = listing.busy;
    if (shown !== listing.picks) {
      shown = listing.picks;
      picker.items = listing.picks;
    }
  });

  return new Promise<string | undefined>((resolve) => {
    let picked: string | undefined;

    picker.onDidChangeValue((value) => search.query(value));
    picker.onDidAccept(() => {
      const selected = picker.selectedItems[0];
      // A notice row — an empty answer, or a refusal — carries no repo, so accepting one leaves
      // the picker open on the row that says why.
      if (selected === undefined || selected.repo === undefined) {
        return;
      }
      picked = selected.repo;
      picker.hide();
    });
    // Both ways out land here: the accept above hides the picker, and so does dismissing it.
    picker.onDidHide(() => {
      search.dispose();
      picker.dispose();
      resolve(picked);
    });

    picker.show();
    search.start();
  });
}

// The create verb, whole (R30): pick a repo off the controller's own lists, confirm it in a modal,
// post it. Nothing is inserted locally — the new environment reaches the tree on the stream, the
// way every other move does (R6).
async function runCreateEnvironment(access: ControllerAccess): Promise<void> {
  const repo = await pickRepo({
    recents: () => access.call(listRecentRepos),
    search: (query) => access.call((config) => searchRepos(config, query)),
  });
  if (repo === undefined) {
    return;
  }

  const confirmed = await vscode.window.showInformationMessage(
    'Create an environment for ' + repo + '?',
    { modal: true },
    CREATE_CONFIRM
  );
  if (confirmed !== CREATE_CONFIRM) {
    return;
  }

  const outcome = await access.call((config) => createEnvironment(config, repo));
  if (outcome.outcome !== 'ok') {
    // The refusal rules are the controller's — the reference's own shape, a namespace off the
    // whitelist, the admission gate (D023, D140) — and this reports the document it answered
    // with rather than pre-empting any of them. Reporting it at all is the reply to an action the
    // operator took, which is not the notification delivery v1 leaves out (R31).
    vscode.window.showErrorMessage(
      'KubeCoder: the environment was not created — ' + failureCause(outcome)
    );
  }
}

// The "Open environment…" pick's two steps, as the host takes them (lib/env-pick.ts). A separator
// carries no environment and the host never answers with one.
type EnvironmentPickItem = vscode.QuickPickItem & { environment?: Environment };
type RowVerbItem = vscode.QuickPickItem & { command: string };

// "Open environment…" (R6): pick any environment the window holds, then one of the verbs its row
// offers. The first step lists the fleet as it stood when the pick opened; the second is read off
// the environment as the fleet holds it once one is picked. The chosen verb runs the very command
// the row's button runs, handed the environment as a press hands it the row, so it re-reads it,
// re-checks its slot and confirms exactly as the button does.
async function runOpenEnvironment(
  fleet: FleetStore,
  openActions: (env: Environment) => OpenActions,
  startPending: (envId: string) => boolean
): Promise<void> {
  const picked = await vscode.window.showQuickPick<EnvironmentPickItem>(
    environmentPicks(fleet.list()).map((pick) =>
      pick.kind === 'separator'
        ? { label: pick.label, kind: vscode.QuickPickItemKind.Separator }
        : { label: pick.label, description: pick.description, environment: pick.environment }
    ),
    { title: 'Open an environment', placeHolder: 'Pick an environment, or type to filter' }
  );
  if (picked === undefined || picked.environment === undefined) {
    return;
  }
  const env = resolveEnvironment(fleet, picked.environment);
  if (env === undefined) {
    return;
  }
  const verb = await vscode.window.showQuickPick<RowVerbItem>(
    rowVerbs(env, openActions(env), startPending(env.envId)).map((entry) => ({
      label: entry.label,
      command: entry.command,
    })),
    { title: displayName(env), placeHolder: 'Pick what to do with ' + displayName(env) }
  );
  if (verb === undefined) {
    return;
  }
  await vscode.commands.executeCommand(verb.command, env);
}

// The button label each lifecycle verb wears, which is what a press that arrived too late names
// back to the operator.
const LIFECYCLE_LABELS: Record<LifecycleVerb, string> = {
  start: 'Start',
  stop: 'Stop',
  kill: 'Kill',
  retry: 'Retry',
};

// The route behind each lifecycle verb. Retry and Start share one: the controller has no retry
// route, an errored env is recovered with `/start`, and the label is the only thing that differs
// (lib/env-actions.ts).
const LIFECYCLE_ROUTES: Record<
  LifecycleVerb,
  (config: ControllerConfig, envId: string) => Promise<ControllerOutcome<Environment>>
> = {
  start: startEnvironment,
  retry: startEnvironment,
  stop: stopEnvironment,
  kill: killEnvironment,
};

// The help verb (R10). The manual is served on the controller's own origin, so the URL is composed
// off the controller setting rather than configured beside it — a window pointed at another
// controller gets that controller's manual. Nothing here needs a credential or a fleet.
async function runOpenHelp(): Promise<void> {
  const origin = readControllerOrigin(
    vscode.workspace.getConfiguration(CONFIG_SECTION).get<string>(CONTROLLER_URL_SETTING)
  );
  if (origin.outcome !== 'ok') {
    vscode.window.showErrorMessage(
      'KubeCoder: could not open the manual — ' + origin.reason + '.'
    );
    return;
  }

  const manual = origin.baseUrl + HELP_PATH;
  if (!(await vscode.env.openExternal(vscode.Uri.parse(manual)))) {
    vscode.window.showErrorMessage('KubeCoder: this desktop could not open ' + manual + '.');
  }
}

// The two open routes, by transport. Both are unauthenticated redirects this client READS rather
// than follows (lib/controller.ts).
const OPEN_LINK_ROUTES: Record<
  OpenTransport,
  (config: ControllerConfig, envId: string) => Promise<ControllerOutcome<string>>
> = {
  ssh: readSshOpenLink,
  tunnel: readTunnelOpenLink,
};

// How a failed open names the transport it was over. The row shows nothing of the asymmetry
// between the two (R20), but a refusal has to say which button was pressed.
const TRANSPORT_WORDS: Record<OpenTransport, string> = {
  ssh: 'over SSH',
  tunnel: 'over the tunnel',
};

// The three verbs the row's context menu carries besides Rename.
type ManagementVerb = 'restart' | 'reset' | 'delete';

const MANAGEMENT_ROUTES: Record<
  ManagementVerb,
  (config: ControllerConfig, envId: string) => Promise<ControllerOutcome<Environment>>
> = {
  restart: restartEnvironment,
  reset: resetEnvironment,
  delete: deleteEnvironment,
};

// The tunnel flow's gap between polls, ended early by the notification's cancel — so a cancelled
// wait goes away now rather than at the end of an interval it was sitting out. The Promise
// executor runs synchronously, so both handles below are set by the time the cleanup can run.
function cancellableSleep(delayMs: number, token: vscode.CancellationToken): Promise<void> {
  let end: () => void = () => undefined;
  const waited = new Promise<void>((resolve) => {
    end = resolve;
  });
  const timer = setTimeout(end, delayMs);
  const subscription = token.onCancellationRequested(end);
  return waited.then(() => {
    clearTimeout(timer);
    subscription.dispose();
  });
}

// A clock timer as a promise, with the handle to drop it. The loser of a race is cancelled by
// its winner: a probe that answered in a second must not leave the ceiling's timer behind. The
// Promise executor runs synchronously, so the handle is set by the time anyone can cancel it.
function afterDelay<T>(delayMs: number, value: T): { elapsed: Promise<T>; cancel(): void } {
  let timer: ClockTimer | undefined;
  const elapsed = new Promise<T>((resolve) => {
    timer = systemClock.after(delayMs, () => resolve(value));
  });
  return {
    elapsed,
    cancel: (): void => {
      if (timer !== undefined) {
        timer.cancel();
      }
    },
  };
}

// The Windows share check's off switch (#829). The key is undeclared — it has no
// `contributes.configuration` entry, so the manifest supplies no default and unset is ON here.
function shareCheckEnabled(): boolean {
  return (
    vscode.workspace
      .getConfiguration(CONFIG_SECTION)
      .get<boolean>(PROBE_SHARE_BEFORE_OPEN_SETTING) !== false
  );
}

// Windows' own `dir` of the UNC path, run through `cmd` (#829). VS Code's UNC gate refuses an
// in-process read of that path before it reaches the network, so the check has to leave the
// extension host — and a spawned command is also what the ceiling and the operator's cancel can
// kill.
//
// The exit code is the whole classification: the command's output is locale-dependent, and no
// stream is piped, so a long listing has no pipe to fill and cannot stall the check. `windowsHide`
// is what keeps a press from flashing a console window.
function runShareCheck(uncPath: string): { answered: Promise<ShareProbe>; kill(): void } {
  const child = childProcess.spawn('cmd.exe', ['/c', 'dir', uncPath], {
    windowsHide: true,
    stdio: 'ignore',
  });
  const answered = new Promise<ShareProbe>((resolve) => {
    // A command that could not be started at all fails the check the way a non-zero exit does.
    child.on('error', () => resolve({ outcome: 'failed' }));
    child.on('close', (code) =>
      resolve(code === 0 ? { outcome: 'reachable' } : { outcome: 'failed' })
    );
  });
  return {
    answered,
    kill: (): void => {
      child.kill();
    },
  };
}

// The Windows share probe (#808): the check above, which answers before anything is opened. The
// desktop's opener reports nothing of a share it failed to bind — `openExternal` resolves true
// either way and the failure is drawn by VS Code's own main process — so a share the machine has
// not authenticated to is only legible here.
async function probeShare(uncPath: string): Promise<ShareProbe> {
  const check = runShareCheck(uncPath);
  const notice = afterDelay<ShareProbe | undefined>(SHARE_PROBE_NOTICE_MS, undefined);
  const prompt = await Promise.race([check.answered, notice.elapsed]);
  notice.cancel();
  if (prompt !== undefined) {
    return prompt;
  }
  // Past the notice: the wait becomes visible and interruptible, the way the tunnel's does. A
  // check the ceiling or the operator ended is KILLED rather than left to settle, and its answer
  // is dropped either way.
  return vscode.window.withProgress<ShareProbe>(
    {
      location: vscode.ProgressLocation.Notification,
      title: 'KubeCoder: connecting to ' + uncPath,
      cancellable: true,
    },
    (_progress, token) => {
      const ceiling = afterDelay<ShareProbe>(SHARE_PROBE_CEILING_MS - SHARE_PROBE_NOTICE_MS, {
        outcome: 'timed-out',
      });
      const cancelled = new Promise<ShareProbe>((resolve) => {
        token.onCancellationRequested(() => resolve({ outcome: 'cancelled' }));
      });
      return Promise.race([check.answered, ceiling.elapsed, cancelled]).then((outcome) => {
        ceiling.cancel();
        if (outcome.outcome === 'timed-out' || outcome.outcome === 'cancelled') {
          check.kill();
        }
        return outcome;
      });
    }
  );
}

// A modal gate, over copy that says what the verb costs. The dialog draws its own Cancel, so the
// copy's affirmative is the one label the extension authors and the one answer that means yes — a
// dismissed dialog answers undefined and does nothing.
async function confirm(copy: Confirmation): Promise<boolean> {
  const answer = await vscode.window.showWarningMessage(
    copy.message,
    { modal: true, detail: copy.detail },
    copy.affirmative
  );
  return answer === copy.affirmative;
}

function confirmVerb(verb: ConfirmedVerb, label: string): Promise<boolean> {
  return confirm(confirmation(verb, label));
}

// The environment as the fleet holds it now, or nothing — with the operator told which, since a
// row they pressed that is gone is an answer, not a silence. Every row verb re-reads its
// environment through here: the element the host hands a command is the row as it was RENDERED,
// and a `state` frame replaces that object outright.
function resolveEnvironment(fleet: FleetStore, node: Environment): Environment | undefined {
  const env = fleet.environment(node.envId);
  if (env === undefined) {
    vscode.window.showErrorMessage(
      'KubeCoder: ' + displayName(node) + ' is no longer in the fleet.'
    );
  }
  return env;
}

// What the environment view is told of a Start press (FleetTree): that it went out, and whether the
// controller accepted it.
interface StartWatch {
  startPressed(env: Environment): void;
  startAnswered(env: Environment, accepted: boolean): void;
}

// The environment row's verbs (R16), each one press: resolve the row against the fleet as it
// stands, gate on what that state still offers, confirm where the verb is destructive, call, and
// report a refusal to the operator who pressed it — which is the reply to an action they took,
// not the notification delivery v1 leaves out (R31).
//
// The element the host hands a row command is the row as it was RENDERED: every fold rebuilds the
// tree and a `state` frame replaces the element object outright, so what the operator read can
// have moved under the cursor between the render and the press. Re-reading the environment from
// the store and re-checking its slot is what makes a Stop that lands after the environment already
// stopped say so, rather than fail obscurely on the controller's `409`.
class EnvironmentVerbs {
  constructor(
    private readonly access: ControllerAccess,
    private readonly fleet: FleetStore,
    // Told of every start press as it goes out and as the controller answers it, with the
    // environment as the press read it.
    private readonly starts: StartWatch
  ) {}

  async lifecycle(verb: LifecycleVerb, node: Environment): Promise<void> {
    const env = this.resolve(node);
    if (env === undefined) {
      return;
    }
    if (!lifecycleSlot(env.status).includes(verb)) {
      vscode.window.showErrorMessage(
        'KubeCoder: ' +
          displayName(env) +
          ' is ' +
          env.status +
          ' now — ' +
          LIFECYCLE_LABELS[verb] +
          ' is no longer offered on it.'
      );
      return;
    }
    // Kill force-removes the pod at zero grace, from any state, so it is gated like the overflow's
    // three rather than like Stop (bot/docs/ux/confirmations.md).
    if (verb === 'kill' && !(await confirmVerb('kill', displayName(env)))) {
      return;
    }
    if (verb === 'start') {
      this.starts.startPressed(env);
    }
    const outcome = await this.access.call((config) =>
      LIFECYCLE_ROUTES[verb](config, env.envId)
    );
    if (verb === 'start') {
      this.starts.startAnswered(env, outcome.outcome === 'ok');
    }
    this.report(env, verb, outcome);
  }

  async manage(verb: ManagementVerb, node: Environment): Promise<void> {
    const env = this.resolve(node);
    if (env === undefined) {
      return;
    }
    if (!(await confirmVerb(verb, displayName(env)))) {
      return;
    }
    const outcome = await this.access.call((config) => MANAGEMENT_ROUTES[verb](config, env.envId));
    // A delete answered `not-found` did what was asked: the environment was already gone. The
    // fleet reads it that way throughout (api/controller-api.md, `DELETE /environments/{envId}`).
    if (verb === 'delete' && outcome.outcome === 'problem' && outcome.type === 'not-found') {
      return;
    }
    this.report(env, verb, outcome);
  }

  async rename(node: Environment): Promise<void> {
    const env = this.resolve(node);
    if (env === undefined) {
      return;
    }
    const entered = await vscode.window.showInputBox({
      title: 'Rename ' + displayName(env),
      prompt:
        'The name this environment is shown under. Leave it empty to clear the name and fall back' +
        ' to the env-id.',
      value: env.name || '',
      ignoreFocusOut: true,
    });
    // A dismissed box answers undefined and renames nothing; an EMPTY box is the contract's own
    // way to clear the name, so it is sent.
    if (entered === undefined) {
      return;
    }
    // The value crosses as typed. The trim, the 64-character ceiling, the printability rule and
    // the uniqueness check are all the controller's (D112) and none is reimplemented here — a
    // refusal comes back as a problem document and is relayed.
    this.report(
      env,
      'rename',
      await this.access.call((config) => renameEnvironment(config, env.envId, entered))
    );
  }

  // R16/R17: one open pair per transport, and both halves of both pairs are THIS path. The deep
  // link the controller redirects to is the same either way and `forceNewWindow` is the whole of
  // the difference — built with no window-reuse or de-duplication check (R21).
  //
  // The link is read off the `307` rather than composed: the authority carries a worker constant
  // and a controller-minted tunnel name that is on no surface-① field, and the path names the
  // single `.code-workspace` file in the project root where there is one, which is an in-pod scan
  // no client can reproduce (vscode-desktop/docs/open-transports.md).
  async open(transport: OpenTransport, node: Environment, newWindow: boolean): Promise<void> {
    const env = this.resolve(node);
    if (env === undefined) {
      return;
    }
    // The tunnel pair carries the flow and the row shows nothing of it (R20): the redirect below
    // answers its bare 404 for anything but an ACTIVE tunnel, so bringing one up comes first.
    if (transport === 'tunnel' && !(await this.ensureTunnel(env))) {
      return;
    }
    const outcome = await this.access.call((config) =>
      OPEN_LINK_ROUTES[transport](config, env.envId)
    );
    if (outcome.outcome !== 'ok') {
      // Transport liveness is not a visibility gate, so this is where a down transport is
      // reported: both routes answer a bare 404 for one that is not up.
      vscode.window.showErrorMessage(
        'KubeCoder: could not open ' +
          displayName(env) +
          ' ' +
          TRANSPORT_WORDS[transport] +
          ' — ' +
          failureCause(outcome)
      );
      return;
    }
    const target = remoteTarget(outcome.body);
    if (target === undefined) {
      vscode.window.showErrorMessage(
        'KubeCoder: the controller answered for ' +
          displayName(env) +
          ' with a link this window cannot open.'
      );
      return;
    }
    await vscode.commands.executeCommand(
      'vscode.openFolder',
      vscode.Uri.from({
        scheme: REMOTE_URI_SCHEME,
        authority: target.authority,
        path: target.path,
      }),
      { forceNewWindow: newWindow }
    );
  }

  // The tunnel, brought up behind the press (R20). Answers whether the open may go on.
  //
  // A tunnel already `active` is opened with no notification at all: transport liveness is what
  // these buttons ACT on rather than a gate on which of them are drawn (R18), so the state the
  // fleet holds is what decides whether there is anything to wait for. Anything else — inactive,
  // starting, or a login the operator has never done — is started here.
  //
  // The wait is a cancellable progress notification rather than a modal, so the operator can keep
  // working while it runs; cancelling it abandons the wait and never the tunnel, since there is no
  // stop-tunnel control (R20).
  private async ensureTunnel(env: Environment): Promise<boolean> {
    if (env.capabilities.codeTunnel.state === 'active') {
      return true;
    }
    const result = await vscode.window.withProgress<TunnelFlowResult>(
      {
        location: vscode.ProgressLocation.Notification,
        title: 'KubeCoder: opening ' + displayName(env) + ' over the tunnel',
        cancellable: true,
      },
      (progress, token) =>
        startTunnelFlow({
          start: () => this.access.call((config) => startTunnel(config, env.envId)),
          poll: () => this.access.call((config) => readTunnelStatus(config, env.envId)),
          report: (message) => progress.report({ message }),
          signIn: (login) => this.signIn(login),
          cancelled: () => token.isCancellationRequested,
          sleep: (delayMs) => cancellableSleep(delayMs, token),
        })
    );
    if (result.outcome === 'failed') {
      vscode.window.showErrorMessage(
        'KubeCoder: could not open ' +
          displayName(env) +
          ' ' +
          TRANSPORT_WORDS.tunnel +
          ' — ' +
          result.reason
      );
    }
    // A cancelled wait says nothing: the operator ended it and knows what they did.
    return result.outcome === 'active';
  }

  // The device login (D042), surfaced once per code. The message carries the code and the page,
  // and the page is opened for the operator on top of it — so a desktop that could not open a
  // browser still leaves them everything they need on screen. The message self-dismisses; the
  // progress line the flow reports underneath repeats both for as long as the wait runs.
  //
  // Neither the message nor the notification is awaited: the flow goes on polling underneath, and
  // the sign-in the operator does in the browser is what ends it.
  private signIn(login: DeviceLogin): void {
    void vscode.window.showInformationMessage(deviceLoginMessage(login, Date.now()), {
      modal: false,
    });
    void vscode.env.openExternal(vscode.Uri.parse(login.verificationUri));
  }

  async openFiles(node: Environment): Promise<void> {
    const env = this.resolve(node);
    if (env === undefined) {
      return;
    }
    const target = sambaTarget(env, os.platform());
    if (target === undefined) {
      vscode.window.showErrorMessage(
        'KubeCoder: ' + displayName(env) + ' is ' + env.status + ' now — its file share is no' +
          ' longer offered.'
      );
      return;
    }
    // Windows probes the share first (#808), and a probe that did not reach it opens nothing:
    // what the operator gets instead is the path and the one route that reaches the share by
    // hand. Off Windows there is no UNC path, and the off switch skips the probe outright — both
    // hand the share straight to the opener below.
    if (target.uncPath !== undefined && shareCheckEnabled()) {
      const access = shareAccess(target.uncPath, await probeShare(target.uncPath));
      if (access.action === 'instruct') {
        const answer = await vscode.window.showWarningMessage(
          access.message,
          { modal: false },
          COPY_SHARE_PATH
        );
        if (answer === COPY_SHARE_PATH) {
          await vscode.env.clipboard.writeText(target.uncPath);
        }
        return;
      }
    }
    // Handed to the desktop's own URL handler: gvfs and KIO take the `smb:` share, and Windows
    // takes the `file:` URL of a share the probe has just reached (lib/env-actions.ts). Not
    // exercised on a desktop (R44).
    const opened = await vscode.env.openExternal(vscode.Uri.parse(target.url));
    if (!opened) {
      vscode.window.showErrorMessage('KubeCoder: this desktop could not open ' + target.url + '.');
    }
  }

  private resolve(node: Environment): Environment | undefined {
    return resolveEnvironment(this.fleet, node);
  }

  private report(env: Environment, verb: string, outcome: ControllerOutcome<Environment>): void {
    if (outcome.outcome === 'ok') {
      return;
    }
    vscode.window.showErrorMessage(
      'KubeCoder: could not ' + verb + ' ' + displayName(env) + ' — ' + failureCause(outcome)
    );
  }
}

// The launch-folder picker (R25/D104). A plain QuickPick over the folders the one cwds read
// answered with — the candidates in the order the controller listed them, and the environment's
// configured launch folder first where that list does not already hold it. Every label is a path
// verbatim: the route answers the `/work`-relative display form the session rows already render,
// so nothing here prefixes or re-renders one.
//
// A dismissed picker resolves undefined and starts nothing.
function pickLaunchFolder(
  env: Environment,
  cwds: string[],
  configuredCwd: string
): Thenable<LaunchFolderPick | undefined> {
  return vscode.window.showQuickPick(launchFolderPicks(cwds, configuredCwd), {
    title: 'Start a session in ' + displayName(env),
    placeHolder: 'Pick the folder to launch in',
  });
}

// The session verbs (R24-R27). Two are controller calls in the environment verbs' own shape —
// gate, confirm where the verb costs something, call, report a refusal to the operator who
// pressed it (R31 leaves that feedback in place) — and the third leaves this extension entirely.
//
// None of them touches the rows. The worker's own set is what the rows render and it reaches this
// window on the stream (lib/sessions.ts), so a start or a stop shows up when its `sessions` frame
// lands — the same moment every other subscriber sees it.
class SessionVerbs {
  constructor(
    private readonly access: ControllerAccess,
    private readonly tree: FleetTree
  ) {}

  // The sparkle on an environment row: choose the launch folder, then start.
  async create(node: Environment): Promise<void> {
    const env = resolveEnvironment(this.tree.fleet, node);
    if (env === undefined) {
      return;
    }
    // The row carries this button only while the environment is running, and the two routes below
    // are both in the worker-proxied family — so a press the state has outrun is refused here
    // rather than twice by the controller.
    if (env.status !== 'running') {
      vscode.window.showErrorMessage(
        'KubeCoder: ' + displayName(env) + ' is ' + env.status + ' now — sessions are no longer' +
          ' offered on it.'
      );
      return;
    }

    const candidates = await this.access.call((config) => listSessionCwds(config, env.envId));
    if (candidates.outcome !== 'ok') {
      // The candidate read and the start sit behind the same gate, so a refusal here is one the
      // start would meet too: reporting it and stopping says more than launching in a folder the
      // operator was never offered.
      vscode.window.showErrorMessage(
        'KubeCoder: could not start a session in ' +
          displayName(env) +
          ' — ' +
          failureCause(candidates)
      );
      return;
    }

    // With no candidates there is nothing to choose between, so the start goes straight through in
    // the environment's configured folder — the bot's own rule, and what keeps an empty picker
    // from being a dead end.
    let cwd: string | undefined;
    const cwds = candidates.body.cwds || [];
    if (cwds.length > 0) {
      const picked = await pickLaunchFolder(env, cwds, candidates.body.configuredCwd);
      if (picked === undefined) {
        return;
      }
      cwd = picked.cwd;
    }

    const outcome = await this.access.call((config) => startSession(config, env.envId, cwd));
    if (outcome.outcome !== 'ok') {
      vscode.window.showErrorMessage(
        'KubeCoder: could not start a session in ' +
          displayName(env) +
          ' — ' +
          failureCause(outcome)
      );
    }
  }

  // The session row's stop. It is offered whatever the session's liveness: the route removes the
  // session and its slot either way, which is what clears a stopped row too.
  async stop(node: SessionRow): Promise<void> {
    const session = node.session;
    if (!(await confirm(stopSessionConfirmation(session)))) {
      return;
    }
    const outcome = await this.access.call((config) =>
      stopSession(config, node.envId, session.name)
    );
    // A stop answered `not-found` did what was asked: the session was already gone. Every other
    // refusal is the controller's own and is relayed — including the `409 conflict` an environment
    // that has left `running` answers with, which is what stands in for a re-check here.
    if (outcome.outcome === 'problem' && outcome.type === 'not-found') {
      return;
    }
    if (outcome.outcome !== 'ok') {
      vscode.window.showErrorMessage(
        'KubeCoder: could not stop session ' + session.name + ' — ' + failureCause(outcome)
      );
    }
  }

  // The attach (R26/R27): a command the IN-POD extension contributes, which VS Code routes across
  // the window's two extension hosts. Nothing about the tmux session is decided here — this names
  // the session and the pod resolves the folder off the worker's own list.
  //
  // The arrow is on the row only where this window is attached to that environment, and that
  // resolution never moves once it has settled, so there is no second gate. What can fail is the
  // routing itself: a window whose pod runs a build of the in-pod extension without this command
  // rejects, and that belongs to the operator who pressed it rather than to an unhandled
  // rejection.
  async attach(node: SessionRow): Promise<void> {
    try {
      await vscode.commands.executeCommand(
        IN_POD_OPEN_SESSION_PANEL_COMMAND_ID,
        node.session.name
      );
    } catch (err) {
      vscode.window.showErrorMessage(
        'KubeCoder: could not attach session ' + node.session.name + ' — ' + causeOf(err)
      );
    }
  }
}

// The timer row's two verbs (R7), each one press in the environment verbs' shape: re-read the
// timer from the store — the element the host hands a command is the row as it was RENDERED — gate
// on what it still offers, confirm Delete, call, and report a refusal to the operator who pressed
// it. Neither touches the rows: the timer's own frame moves them, as it does in every other
// window.
class TimerVerbs {
  constructor(
    private readonly access: ControllerAccess,
    private readonly fleet: FleetStore
  ) {}

  async run(node: Timer): Promise<void> {
    const timer = this.resolve(node);
    if (timer === undefined) {
      return;
    }
    // The row drops Run now while a run is in flight, and a row rendered before the run began can
    // still be pressed — so the press says so rather than failing on the controller's `409`.
    if (timer.running !== null && timer.running !== undefined) {
      vscode.window.showErrorMessage('KubeCoder: timer ' + timer.title + ' is already running.');
      return;
    }
    const outcome = await this.access.call((config) => runTimer(config, timer.timerId));
    if (outcome.outcome !== 'ok') {
      vscode.window.showErrorMessage(
        'KubeCoder: could not run timer ' + timer.title + ' — ' + failureCause(outcome)
      );
    }
  }

  async delete(node: Timer): Promise<void> {
    const timer = this.resolve(node);
    if (timer === undefined) {
      return;
    }
    if (!(await confirm(deleteTimerConfirmation(timer)))) {
      return;
    }
    const outcome = await this.access.call((config) => deleteTimer(config, timer.timerId));
    // A delete answered `not-found` did what was asked: the timer was already gone.
    if (outcome.outcome === 'problem' && outcome.type === 'not-found') {
      return;
    }
    if (outcome.outcome !== 'ok') {
      vscode.window.showErrorMessage(
        'KubeCoder: could not delete timer ' + timer.title + ' — ' + failureCause(outcome)
      );
    }
  }

  // The timer as the store holds it now, or nothing — with the operator told which.
  private resolve(node: Timer): Timer | undefined {
    const timer = this.fleet.timer(node.timerId);
    if (timer === undefined) {
      vscode.window.showErrorMessage('KubeCoder: timer ' + node.title + ' no longer exists.');
    }
    return timer;
  }
}

// The two built-in commands the self-update runs. `workbench.extensions.installExtension` takes
// the VSIX's file URI and is what the palette's "Install from VSIX…" runs; neither command is this
// extension's to contribute, and neither was exercised against a real host (R44).
const INSTALL_EXTENSION_COMMAND = 'workbench.extensions.installExtension';
const RELOAD_WINDOW_COMMAND = 'workbench.action.reloadWindow';

// The self-update, wired to the window. It is independent of the credential and of the panel: the
// manifest and the VSIX are static files served beside `/help/` and carry no authentication, so a
// machine whose credential the controller refused still keeps its extension current.
//
// Nothing is asked and nothing is reported (lib/update.ts): every window installs what it finds,
// on its own clock. The reload offer below is the one thing this raises, and every open window
// raises its own — the install is installation-wide, the reload is not — so the offers arrive
// staggered and nothing here synchronises them.
function startSelfUpdate(context: vscode.ExtensionContext): SelfUpdate {
  const update = new SelfUpdate({
    manifestUrl: () =>
      vscode.workspace.getConfiguration(CONFIG_SECTION).get<string>(UPDATE_MANIFEST_URL_SETTING),
    installedVersion: installedVersion(context.extension),
    // The extension's own global storage: a directory VS Code gives this extension and no other.
    // It is per-INSTALLATION, not per-window, so every window of this installation downloads into
    // it at once; keeping that safe is lib/update.ts's job.
    storageDir: context.globalStorageUri.fsPath,
    install: async (filePath) => {
      await vscode.commands.executeCommand(INSTALL_EXTENSION_COMMAND, vscode.Uri.file(filePath));
    },
    // A declined reload leaves this window running the version it came up on, with the new one
    // installed and waiting for the next start.
    offerReload: async (published) => {
      const answer = await vscode.window.showInformationMessage(
        updateInstalledMessage(published),
        { modal: false },
        RELOAD_ACTION
      );
      if (answer === RELOAD_ACTION) {
        await vscode.commands.executeCommand(RELOAD_WINDOW_COMMAND);
      }
    },
  });
  update.start();
  return update;
}

// The version this window is RUNNING, off the extension's own manifest. `packageJSON` is `any` on
// the platform type, so the one member read crosses into a string here; a manifest carrying no
// version is a window nothing compares newer than, which updates to nothing.
function installedVersion(extension: vscode.Extension<unknown>): string {
  const version: unknown = extension.packageJSON.version;
  return typeof version === 'string' ? version : '';
}

export function activate(context: vscode.ExtensionContext): void {
  // Before anything is registered and before anything waits on the keychain. The environment
  // view's welcome contents are gated on this key and a view whose key was never published
  // renders none of them, so a window still waiting on a slow keychain would otherwise show a
  // blank panel with no way in. `none` is what a window that has not read storage yet knows; the
  // read started below publishes what it finds. Deliberately not routed through
  // `applyCredentialState`: that callback stops the fleet session, which does not exist yet.
  void publishCredentialState('none');

  const indicator = new ConnectionIndicator();

  // `access` is initialized further down and this closure only ever runs from a fleet change,
  // which cannot precede it.
  const attached = new AttachedWindow((envId) =>
    access.call((config) => readTunnelOpenLink(config, envId))
  );
  // `tree` is initialized further down and this lookup only ever runs from a render of its rows.
  const decorations = new RowDecorations(attached, (envId) => tree.fleet.environment(envId));

  // `tree` is initialized just below and this lookup only ever runs from a render: a
  // `CapacityEnvironment` carries no name, so the label is the one the fleet tree draws for the
  // same env, and an env the window does not hold falls back to its id.
  const capacity = new CapacityTree(
    () => access.call(readCapacity),
    (envId) => labelIn(tree.fleet, envId),
    systemClock
  );

  // Which open buttons a row may carry, as the settings and this window's attachment stand at the
  // moment it is read (R17-R19, R22): what the tree renders a row with, and what the "Open
  // environment…" pick reads the picked environment's verbs off.
  const openActions = (environment: Environment): OpenActions => ({
    ...openSettings(),
    attachedOver: attached.transportFor(environment.envId),
  });

  const tree = new FleetTree(
    // `timers` is initialized further down and this closure only ever runs from a fleet change,
    // which cannot precede it.
    //
    // The timer rows name environments by the label the environment view draws, so they re-render
    // on every change but a session set's. Capacity is a function of which environments hold a pod, so a fleet
    // that moved is figures that moved. A change that dropped the fleet reads nothing: `setReady`
    // has already cleared the panel by the time one arrives. The attachment is re-run off the same
    // change: the SSH match needs a snapshot to match against, and an environment whose tunnel has
    // just come up is a new candidate to probe. A session set or a timer moving is neither — it
    // moves no pod and no transport — so it asks nothing further.
    (change) => {
      if (change.kind === 'sessions') {
        return;
      }
      timers.refresh();
      if (change.kind === 'timer' || change.kind === 'timer-gone') {
        return;
      }
      capacity.refresh();
      attached.refresh(tree.fleet.list());
    },
    openActions,
    (envId) => attached.transportFor(envId) !== undefined,
    // `environments` is created further down, and this closure only ever runs from a fleet change
    // or a press, neither of which can precede it.
    (list, hiddenShown) => presentation.apply(list, hiddenShown)
  );
  const presentation = new EnvironmentsPresentation(() => environments);
  const timers = new TimersTree(tree.fleet, systemClock);

  // `session` is initialized further down and this hook only ever runs later: activation's own
  // first publication above does not route through here, the SecretStorage read that publishes
  // the next state is started by the constructor below and cannot land before this function
  // returns, and every other call site is a command press.
  function applyCredentialState(state: CredentialState): void {
    capacity.setReady(state === 'ready');
    if (state === 'ready') {
      // Stopped first: `ready` is published afresh by every credential entry, and a connection
      // opened with the credential that was just replaced would go on holding the fleet with it.
      session.stop();
      session.start();
      return;
    }
    // Every state but `ready`: no credential, one the controller refused, or one the keychain
    // would not read. VS Code renders a view's welcome contents only while it has NO children, so
    // the fleet goes with the session: a tree still holding the last fleet it saw would hide the
    // surface that says the credential is gone.
    session.stop();
    tree.fleet.clear();
  }

  const access = new ControllerAccess(context.secrets, applyCredentialState);

  // Subscribe first, then fetch (R6). Both halves go through `access.call`, which is what turns a
  // 401 on either of them into the panel's first-run state.
  const session = new FleetSession({
    connect: (onFrame) => access.call((config) => connectFleetStream(config, onFrame)),
    seed: async () => {
      const outcome = await access.call(listEnvironments);
      if (outcome.outcome !== 'ok') {
        return false;
      }
      tree.fleet.seed(outcome.body.items || [], outcome.body.unprojectable || []);
      return true;
    },
    onFrame: (frame) => applyFrame(tree.fleet, frame),
    onConnection: (state) => indicator.update(state),
  });

  const environments = vscode.window.createTreeView(ENVIRONMENTS_VIEW_ID, {
    treeDataProvider: tree,
    // One of the environment view's title actions (R10). The host draws and runs this one itself;
    // the others — the `+`, the help icon, and the eye or the Back arrow that swaps the view's two
    // lists — are commands registered below and contributed into `view/title`. Nothing else is
    // contributed there — no refresh button (R11).
    showCollapseAll: true,
  });
  const timersView = vscode.window.createTreeView(TIMERS_VIEW_ID, {
    treeDataProvider: timers,
  });
  const capacityView = vscode.window.createTreeView(CAPACITY_VIEW_ID, {
    treeDataProvider: capacity,
  });

  // The rows' own verbs. They act on the row that addresses them, so none of them is reachable
  // from the palette — the manifest hides each with a `when: false` entry.
  const verbs = new EnvironmentVerbs(access, tree.fleet, tree);
  const sessionVerbs = new SessionVerbs(access, tree);
  const timerVerbs = new TimerVerbs(access, tree.fleet);

  context.subscriptions.push(
    environments,
    timersView,
    capacityView,
    vscode.window.registerFileDecorationProvider(decorations),
    // The attachment settles after the first rows are drawn, and it changes both what a row is
    // decorated with and which open pairs it carries — so it re-decorates and re-renders.
    attached.onDidResolve((envId) => {
      decorations.refresh(envId);
      tree.refresh();
    }),
    // R19's two settings are not on the snapshot, so nothing on the stream announces an edit to
    // one: the rows are what carry them, and they are rebuilt when one moves.
    vscode.workspace.onDidChangeConfiguration((event) => {
      if (
        event.affectsConfiguration(CONFIG_SECTION + '.' + SHOW_SSH_ACTIONS_SETTING) ||
        event.affectsConfiguration(CONFIG_SECTION + '.' + SHOW_TUNNEL_ACTIONS_SETTING)
      ) {
        tree.refresh();
      }
    }),
    capacityView.onDidChangeVisibility((event) => capacity.setVisible(event.visible)),
    vscode.commands.registerCommand(CREATE_ENVIRONMENT_COMMAND_ID, () =>
      runCreateEnvironment(access)
    ),
    vscode.commands.registerCommand(OPEN_HELP_COMMAND_ID, () => runOpenHelp()),
    vscode.commands.registerCommand(SHOW_HIDDEN_LIST_COMMAND_ID, () => tree.showHidden(true)),
    vscode.commands.registerCommand(SHOW_DEFAULT_LIST_COMMAND_ID, () => tree.showHidden(false)),
    vscode.commands.registerCommand(OPEN_ENVIRONMENT_COMMAND_ID, () =>
      runOpenEnvironment(tree.fleet, openActions, (envId) => tree.startPending(envId))
    ),
    vscode.commands.registerCommand(ENROLL_MACHINE_COMMAND_ID, () => access.enrollMachine()),
    vscode.commands.registerCommand(ENTER_CREDENTIAL_COMMAND_ID, () => access.enterCredential()),
    vscode.commands.registerCommand(CLEAR_CREDENTIAL_COMMAND_ID, () => access.clearCredential()),
    vscode.commands.registerCommand(OPEN_ENVIRONMENT_SSH_COMMAND_ID, (node: Environment) =>
      verbs.open('ssh', node, false)
    ),
    vscode.commands.registerCommand(
      OPEN_ENVIRONMENT_SSH_NEW_WINDOW_COMMAND_ID,
      (node: Environment) => verbs.open('ssh', node, true)
    ),
    vscode.commands.registerCommand(OPEN_ENVIRONMENT_TUNNEL_COMMAND_ID, (node: Environment) =>
      verbs.open('tunnel', node, false)
    ),
    vscode.commands.registerCommand(
      OPEN_ENVIRONMENT_TUNNEL_NEW_WINDOW_COMMAND_ID,
      (node: Environment) => verbs.open('tunnel', node, true)
    ),
    vscode.commands.registerCommand(START_ENVIRONMENT_COMMAND_ID, (node: Environment) =>
      verbs.lifecycle('start', node)
    ),
    // The spinner a pending start shows in Start's place: the start is already with the
    // controller, so there is nothing for a press to do.
    vscode.commands.registerCommand(START_PENDING_COMMAND_ID, () => undefined),
    vscode.commands.registerCommand(RETRY_ENVIRONMENT_COMMAND_ID, (node: Environment) =>
      verbs.lifecycle('retry', node)
    ),
    vscode.commands.registerCommand(STOP_ENVIRONMENT_COMMAND_ID, (node: Environment) =>
      verbs.lifecycle('stop', node)
    ),
    vscode.commands.registerCommand(KILL_ENVIRONMENT_COMMAND_ID, (node: Environment) =>
      verbs.lifecycle('kill', node)
    ),
    vscode.commands.registerCommand(OPEN_ENVIRONMENT_FILES_COMMAND_ID, (node: Environment) =>
      verbs.openFiles(node)
    ),
    vscode.commands.registerCommand(RESTART_ENVIRONMENT_COMMAND_ID, (node: Environment) =>
      verbs.manage('restart', node)
    ),
    vscode.commands.registerCommand(RESET_ENVIRONMENT_COMMAND_ID, (node: Environment) =>
      verbs.manage('reset', node)
    ),
    vscode.commands.registerCommand(DELETE_ENVIRONMENT_COMMAND_ID, (node: Environment) =>
      verbs.manage('delete', node)
    ),
    vscode.commands.registerCommand(RENAME_ENVIRONMENT_COMMAND_ID, (node: Environment) =>
      verbs.rename(node)
    ),
    vscode.commands.registerCommand(CREATE_SESSION_COMMAND_ID, (node: Environment) =>
      sessionVerbs.create(node)
    ),
    vscode.commands.registerCommand(ATTACH_SESSION_COMMAND_ID, (node: SessionRow) =>
      sessionVerbs.attach(node)
    ),
    vscode.commands.registerCommand(STOP_SESSION_COMMAND_ID, (node: SessionRow) =>
      sessionVerbs.stop(node)
    ),
    vscode.commands.registerCommand(RUN_TIMER_COMMAND_ID, (node: Timer) => timerVerbs.run(node)),
    vscode.commands.registerCommand(DELETE_TIMER_COMMAND_ID, (node: Timer) =>
      timerVerbs.delete(node)
    ),
    tree,
    timers,
    capacity,
    indicator,
    decorations,
    attached,
    startSelfUpdate(context),
    // The subscription holds the window's one connection open, so disposal is what ends it: an
    // unloaded extension leaves no socket and no reconnect timer behind.
    { dispose: () => session.stop() }
  );

  // The capacity view's visibility as it stands: a container the operator already had open does
  // not fire the event again for this window.
  capacity.setVisible(capacityView.visible);
}
