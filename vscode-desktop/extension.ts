import * as vscode from 'vscode';
import {
  CAPACITY_VIEW_ID,
  CLEAR_CREDENTIAL_COMMAND_ID,
  CONFIG_SECTION,
  CONTROLLER_URL_SETTING,
  CREDENTIAL_STATE_CONTEXT_KEY,
  ENTER_CREDENTIAL_COMMAND_ID,
  ENVIRONMENTS_VIEW_ID,
} from './lib/views';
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
  failureCause,
  listEnvironments,
  listSessions,
  readCapacity,
  readControllerConfig,
} from './lib/controller';
import type {
  ControllerConfig,
  ControllerConfigRead,
  ControllerOutcome,
} from './lib/controller';
import { FleetStore, applyFrame, displayName } from './lib/fleet';
import type { FleetChange } from './lib/fleet';
import { environmentResourceUri, environmentTooltip, statusIcon } from './lib/env-row';
import { capacityRows } from './lib/capacity';
import type { CapacityRow } from './lib/capacity';
import {
  SessionStore,
  displayCwd,
  sessionIcon,
  sessionRowId,
  sessionTooltip,
} from './lib/sessions';
import type { EnvChild, SessionLoad } from './lib/sessions';
import type { RowIcon } from './lib/rows';
import { FleetSession } from './lib/stream';
import type { ConnectionState } from './lib/stream';
import type { CapacityView, Environment } from './contracts/contracts';

// The status-bar item's id — stable, so the operator can hide it from the status bar's own
// context menu, where `name` is what labels it.
const CONNECTION_ITEM_ID = 'kubecoderDesktop.connection';

// A row's icon, as lib/ describes it and the host takes it.
function themeIcon(icon: RowIcon): vscode.ThemeIcon {
  return new vscode.ThemeIcon(icon.icon, new vscode.ThemeColor(icon.color));
}

// The environment view's two levels: an environment, or one of the rows an expanded environment
// carries. The wire's `Environment` has no discriminator of its own, so the children carry one.
type FleetNode = Environment | EnvChild;

function isEnvironment(node: FleetNode): node is Environment {
  return !('kind' in node);
}

// The environment view: the fleet the window holds, rendered from state. Every mutation of the
// store fires the whole view's change event — a `state` frame is a whole replacement and there is
// no edit tracking (R6) — and the rows are rebuilt from what the store holds at that moment.
//
// An environment row carries the bare display name and no description (R13): what the row says
// beyond its label is its icon, and what it says beyond that is in the hover. Its children are
// its sessions, which are not on the stream and are read per environment — the cache in
// SessionStore is what keeps a whole-tree re-render from re-asking the controller for every one
// of them.
class FleetTree implements vscode.TreeDataProvider<FleetNode> {
  private readonly changed = new vscode.EventEmitter<void>();
  readonly onDidChangeTreeData = this.changed.event;
  readonly fleet: FleetStore;
  private readonly sessions: SessionStore;

  constructor(
    load: SessionLoad,
    private readonly observe: (change: FleetChange) => void
  ) {
    this.sessions = new SessionStore(load, { changed: () => this.changed.fire() });
    this.fleet = new FleetStore((change) => this.fold(change));
  }

  getChildren(element?: FleetNode): FleetNode[] | Promise<FleetNode[]> {
    if (element === undefined) {
      return this.fleet.list();
    }
    if (!isEnvironment(element)) {
      return [];
    }
    return this.sessions.children(element.envId);
  }

  getTreeItem(node: FleetNode): vscode.TreeItem {
    return isEnvironment(node) ? this.environmentItem(node) : childItem(node);
  }

  // The host's own collapse. A cached list lives exactly as long as the row is open, so opening
  // one is the read and closing one is what ends the re-reads behind it (sessions.ts).
  collapsed(node: FleetNode): void {
    if (isEnvironment(node)) {
      this.sessions.forget(node.envId);
    }
  }

  // Whether the operator can see this panel. Nothing an open row holds is revalidated while it is
  // hidden, and coming back is a read.
  setVisible(visible: boolean): void {
    this.sessions.setVisible(visible);
  }

  dispose(): void {
    this.sessions.dispose();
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
    // Synthetic, and addressed by nothing: it is what P9's decoration provider keys the
    // attached-environment marker on (R15).
    item.resourceUri = vscode.Uri.parse(environmentResourceUri(environment));
    // Plain markdown: the card carries no `command:` link, so the string stays untrusted, and it
    // is not flagged `supportThemeIcons` — that flag would iconify the `$(…)` sequences wire
    // text carries into the hover (env-row.ts), which no code span can escape.
    item.tooltip = new vscode.MarkdownString(environmentTooltip(environment));
    // Sessions are reachable only while the env is running: every route in the worker-proxied
    // family runs one gate, and it answers `409 conflict` for an env at any other status
    // (api/controller-api.md, "Worker-proxied families"). A twistie on a stopped env could only
    // ever open on that refusal.
    item.collapsibleState =
      environment.status === 'running'
        ? vscode.TreeItemCollapsibleState.Collapsed
        : vscode.TreeItemCollapsibleState.None;
    return item;
  }

  // Folds one change into the view. The tree re-renders whole either way; what the change's own
  // identity decides is which session lists survive it, and whether capacity is worth re-reading.
  // Dropping the changed env's list is the narrow half of the session policy — the projection
  // carries the boot session's liveness and a status that may have left `running`, and nothing
  // else of the session set, so the interval in sessions.ts is what covers the rest.
  private fold(change: FleetChange): void {
    if (change.kind === 'state' || change.kind === 'gone') {
      this.sessions.forget(change.envId);
    } else {
      this.sessions.clear();
    }
    this.changed.fire();
    this.observe(change);
  }
}

// One session under its environment, or the notice an expanded environment shows in place of a
// list it has none of or could not read.
function childItem(child: EnvChild): vscode.TreeItem {
  if (child.kind === 'notice') {
    const item = new vscode.TreeItem(child.label);
    item.id = child.id;
    item.description = child.description;
    item.iconPath = themeIcon(child.icon);
    return item;
  }
  const session = child.session;
  const item = new vscode.TreeItem(session.title);
  item.id = sessionRowId(child.envId, session.name);
  // The folder in the TUI's display form (D087): relative under `/work`, absolute outside it.
  item.description = displayCwd(session.cwd);
  item.iconPath = themeIcon(sessionIcon(session));
  // Not flagged `supportThemeIcons`, for the reason the environment hover is not: the title is
  // free text off a Claude transcript, and a `$(…)` in it must reach the operator as text.
  item.tooltip = new vscode.MarkdownString(sessionTooltip(session, Date.now()));
  return item;
}

// The capacity view: the second panel in the container, pinned to the bottom (R9). Capacity is
// not on the state stream, so it is read — and the read is bounded by two facts rather than by a
// button the operator presses (R11):
//
//   * it is read only while the view is VISIBLE. A view collapsed to its header, or one whose
//     container is not open, costs the controller nothing — which is also what makes remembering
//     the collapsed state worth something;
//   * while it is visible, every move of the fleet re-reads it, since the figures are a function
//     of which environments hold a pod.
//
// A burst of frames collapses into one further read: a change arriving under a read in flight
// marks the figures stale and the loop goes round once more when that read lands.
class CapacityTree implements vscode.TreeDataProvider<CapacityRow> {
  private readonly changed = new vscode.EventEmitter<void>();
  readonly onDidChangeTreeData = this.changed.event;
  private rows: CapacityRow[] = [];
  private visible = false;
  private ready = false;
  private reading = false;
  private stale = false;
  // Bumped by every drop of the figures. A read that started before one is answering a question
  // that no longer stands — the credential it was made with is gone — so its rows are discarded.
  private generation = 0;
  private disposed = false;

  constructor(
    private readonly load: () => Promise<ControllerOutcome<CapacityView>>,
    private readonly labelFor: (envId: string) => string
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
    this.refresh();
  }

  // The window holds a credential the controller has not refused. Until it does there is nothing
  // to ask with, and the figures are not the panel's first-run surface (R12) — so they go.
  setReady(ready: boolean): void {
    this.ready = ready;
    if (ready) {
      this.refresh();
      return;
    }
    this.clear();
  }

  refresh(): void {
    if (!this.visible || !this.ready) {
      return;
    }
    this.stale = true;
    if (this.reading) {
      return;
    }
    void this.read();
  }

  dispose(): void {
    this.disposed = true;
    this.changed.dispose();
  }

  private clear(): void {
    this.generation += 1;
    this.stale = false;
    if (this.rows.length === 0) {
      return;
    }
    this.rows = [];
    this.changed.fire();
  }

  private async read(): Promise<void> {
    this.reading = true;
    try {
      while (this.stale) {
        this.stale = false;
        const generation = this.generation;
        const outcome = await this.load();
        if (this.disposed || generation !== this.generation) {
          return;
        }
        this.rows = capacityRows(outcome, this.labelFor);
        this.changed.fire();
      }
    } finally {
      this.reading = false;
    }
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

// The credential this window holds, and everything that reaches the controller with it.
//
// Two facts decide what the panel shows: whether SecretStorage holds a credential at all, and
// whether the controller has since refused it. Both are published on one context key, which the
// manifest's welcome contents are gated on — so a machine with no credential, and a machine whose
// credential was refused, each land on a first-run surface that says which (R12) rather than on an
// empty tree or an error.
class ControllerAccess {
  private credential: string | undefined;
  private refused = false;
  // Activation's SecretStorage read, in flight. Everything that touches the credential waits on
  // it first: both palette commands are registered before it lands, and a keychain that is
  // locked rather than merely slow holds it open on an unlock prompt. A command that ran inside
  // that window without waiting would be undone by the read it raced — an entered credential the
  // panel then reports as absent, a cleared one the window goes on presenting.
  private readonly loaded: Promise<void>;

  constructor(
    private readonly secrets: vscode.SecretStorage,
    private readonly onCredentialState: (state: CredentialState) => void
  ) {
    this.loaded = this.load();
  }

  // Reads the stored credential and publishes the state it implies.
  private async load(): Promise<void> {
    this.credential = await readCredential(this.secrets);
    await this.publish();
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
    await this.loaded;
    await writeCredential(this.secrets, credential);
    this.credential = credential;
    this.refused = false;
    await this.publish();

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

  // F1 → "KubeCoder: Clear Credential". Drops the credential and returns the panel to its
  // first-run state. A minted credential is displayable once, so what is dropped here is gone:
  // the way back is a new one.
  async clearCredential(): Promise<void> {
    await this.loaded;
    await deleteCredential(this.secrets);
    this.credential = undefined;
    this.refused = false;
    await this.publish();
  }

  // The two values a call needs, read at invocation: an edited setting takes effect on the next
  // call rather than on the next window.
  private read(): ControllerConfigRead {
    const url = vscode.workspace
      .getConfiguration(CONFIG_SECTION)
      .get<string>(CONTROLLER_URL_SETTING);
    return readControllerConfig(url, this.credential);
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
    const state = credentialState(this.credential, this.refused);
    await vscode.commands.executeCommand('setContext', CREDENTIAL_STATE_CONTEXT_KEY, state);
    this.onCredentialState(state);
  }
}

export function activate(context: vscode.ExtensionContext): void {
  const indicator = new ConnectionIndicator();

  // `tree` is initialized just below and this lookup only ever runs from a render: a
  // `CapacityEnvironment` carries no name, so the label is the one the fleet tree draws for the
  // same env, and an env the window does not hold falls back to its id.
  const capacity = new CapacityTree(
    () => access.call(readCapacity),
    (envId) => {
      const environment = tree.fleet.environment(envId);
      return environment === undefined ? envId : displayName(environment);
    }
  );

  const tree = new FleetTree(
    (envId) => access.call((config) => listSessions(config, envId)),
    // Capacity is a function of which environments hold a pod, so a fleet that moved is figures
    // that moved. A change that dropped the fleet reads nothing: `setReady` has already cleared
    // the panel by the time one arrives.
    () => capacity.refresh()
  );

  // `session` is initialized further down and this hook only ever runs later: the SecretStorage
  // read that publishes the first state is started by the constructor below and cannot land
  // before this function returns, and every other call site is a command press.
  function applyCredentialState(state: CredentialState): void {
    capacity.setReady(state === 'ready');
    if (state === 'ready') {
      // Stopped first: `ready` is published afresh by every credential entry, and a connection
      // opened with the credential that was just replaced would go on holding the fleet with it.
      session.stop();
      session.start();
      return;
    }
    // No credential, or one the controller refused. VS Code renders a view's welcome contents
    // only while it has NO children, so the fleet goes with the session: a tree still holding the
    // last fleet it saw would hide the surface that says the credential is gone.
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
      tree.fleet.seed(outcome.body.items || []);
      return true;
    },
    onFrame: (frame) => applyFrame(tree.fleet, frame),
    onConnection: (state) => indicator.update(state),
  });

  const environments = vscode.window.createTreeView(ENVIRONMENTS_VIEW_ID, {
    treeDataProvider: tree,
  });
  const capacityView = vscode.window.createTreeView(CAPACITY_VIEW_ID, {
    treeDataProvider: capacity,
  });

  context.subscriptions.push(
    environments,
    capacityView,
    environments.onDidCollapseElement((event) => tree.collapsed(event.element)),
    environments.onDidChangeVisibility((event) => tree.setVisible(event.visible)),
    capacityView.onDidChangeVisibility((event) => capacity.setVisible(event.visible)),
    vscode.commands.registerCommand(ENTER_CREDENTIAL_COMMAND_ID, () => access.enterCredential()),
    vscode.commands.registerCommand(CLEAR_CREDENTIAL_COMMAND_ID, () => access.clearCredential()),
    tree,
    capacity,
    indicator,
    // The subscription holds the window's one connection open, so disposal is what ends it: an
    // unloaded extension leaves no socket and no reconnect timer behind.
    { dispose: () => session.stop() }
  );

  // The views' visibility as it stands: a container the operator already had open does not fire
  // the event again for this window.
  tree.setVisible(environments.visible);
  capacity.setVisible(capacityView.visible);
}
