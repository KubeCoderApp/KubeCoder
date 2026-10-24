// The fake VS Code host the extension.ts wiring harness drives the real `activate()` against.
// It is a RECORDER, not a simulator: every host call is captured as plain data and every value
// handed back is scripted here, so an assertion says what the extension ASKED the host for —
// never what a real host did with it. What a real Activity Bar container renders, what welcome
// contents a context key actually reveals, and whether a registered view ever paints, is host
// behaviour and is not reachable from here.
//
// The recorder is a small subset of the real host module and is NOT assignable to it, so its
// surface is declared here rather than borrowed from `vscode`. The shapes the extension hands it
// cross by type-only import, so a mistyped seam member is caught where it is built.

import type * as vscode from 'vscode';

// One `createTreeView` call, as the extension made it — and the handle it was given back. The one
// host move the extension listens for is driven from here: a view whose visibility changed (the
// container opened, the section collapsed). `title` and `description` are the ones the extension
// last set on the handle, undefined until it sets one, and `titles` and `descriptions` every value
// it set, in order — a value that moved and moved back within one render's reach is visible only
// there.
export interface RecordedTreeView {
  viewId: string;
  options: vscode.TreeViewOptions<unknown>;
  disposals: number;
  visible: boolean;
  title: string | undefined;
  titles: Array<string | undefined>;
  description: string | undefined;
  descriptions: Array<string | undefined>;
  onDidChangeVisibility(listener: (event: { visible: boolean }) => void): { dispose(): void };
  setVisible(visible: boolean): void;
  dispose(): void;
}

// One `registerCommand` call. The callback is kept so a test can invoke the command the way the
// palette does.
export interface RecordedCommand {
  id: string;
  callback: (...args: unknown[]) => unknown;
  disposals: number;
}

// One `setContext`, in the order it was published: the last one for a key is what the manifest's
// `when` clauses would be evaluating against.
export interface RecordedContext {
  key: string;
  value: unknown;
}

// The one status-bar item the extension creates, as it stands plus how its visibility moved. The
// history is what an assertion about "while connecting" reads: the item is hidden again the moment
// the fleet lands, so a test looking only at the current state would see a connection it missed.
export interface RecordedStatusBarItem {
  id: string;
  alignment: number;
  priority?: number;
  text: string;
  name?: string;
  tooltip?: string;
  visibility: boolean[];
  disposals: number;
  show(): void;
  hide(): void;
  dispose(): void;
}

// One `createQuickPick` call, as the extension configured and drove it. `busy` and `items` are
// recorded as a HISTORY of assignments as well as a current value: what the operator saw across a
// search is the SEQUENCE, and a test reading only the settled list would miss the recents the
// picker opened on and the spinner that ran between them.
export interface RecordedQuickPick {
  title?: string;
  placeholder?: string;
  ignoreFocusOut?: boolean;
  busy: boolean;
  busyStates: boolean[];
  items: readonly unknown[];
  lists: Array<readonly unknown[]>;
  selectedItems: readonly unknown[];
  visibility: boolean[];
  disposals: number;
  show(): void;
  hide(): void;
  dispose(): void;
  // What the operator does, driven by a test: typing into the box, and accepting the row given
  // (or accepting with nothing selected, which is what an empty list does).
  type(value: string): void;
  accept(item?: unknown): void;
}

// One `showQuickPick` call — the launch-folder picker, and both steps of the environment pick.
// Unlike the streaming `createQuickPick` above this one is a single question over a settled list,
// so what is recorded is the list it was asked over and the options it was framed with. `kind` is
// the host's QuickPickItemKind: a separator is -1.
export interface RecordedQuickPickPrompt {
  items: readonly { label: string; kind?: number; description?: string }[];
  options?: { title?: string; placeHolder?: string };
}

// One workbench command the extension executed, and what it passed. `setContext` and
// `vscode.openFolder` have recorders of their own; this is every call, in order — which is what a
// cross-extension invocation (R27) is read off, since nothing else records one.
export interface RecordedExecution {
  command: string;
  args: unknown[];
}

// One modal the extension raised, and the labels it offered. `modal` is recorded rather than
// assumed: a confirmation that is not modal is dismissible by looking away, and `detail` is the
// body copy under the headline — which is where a destructive verb says what it destroys.
export interface RecordedMessage {
  message: string;
  modal: boolean;
  detail?: string;
  items: string[];
}

// One `withProgress` call — the tunnel flow's cancellable notification. The messages are a
// HISTORY: what the operator watched it say is the sequence, and a test reading only the last
// line would miss the step it passed through. `cancel()` is the operator pressing the
// notification's own cancel.
export interface RecordedProgress {
  location: number;
  title?: string;
  cancellable: boolean;
  messages: string[];
  cancel(): void;
}

export interface FakeHost {
  treeViews: RecordedTreeView[];
  commands: RecordedCommand[];
  contexts: RecordedContext[];
  // Every `executeCommand`, in order — the cross-extension attach included, which reaches no other
  // recorder here.
  executions: RecordedExecution[];
  // Commands `executeCommand` rejects, by id, with the error it rejects with. A command the other
  // extension host does not carry is the one failure the attach can meet.
  executionErrors: Map<string, unknown>;
  statusBarItems: RecordedStatusBarItem[];
  quickPicks: RecordedQuickPick[];
  // Every `showQuickPick` call, and the scripted answers to them — one per call, by INDEX into the
  // list it was asked over. An unscripted call answers undefined, which is a dismissed picker. An
  // answer scripted as a promise holds its picker open until it settles, which is how a test lands
  // a change while a step is showing.
  quickPickPrompts: RecordedQuickPickPrompt[];
  quickPickAnswers: Array<number | undefined | Promise<number | undefined>>;
  inputBoxes: vscode.InputBoxOptions[];
  // Scripted answers to `showInputBox`, one per call in order. A call past the end answers
  // undefined — which is what a dismissed box does, so an unscripted test is a dismissed one.
  inputBoxAnswers: Array<string | undefined>;
  // `showInformationMessage` calls, and the scripted answers to them. A call past the end of the
  // answers resolves undefined, which is a dismissed dialog.
  messages: RecordedMessage[];
  messageAnswers: Array<string | undefined>;
  // `showWarningMessage` calls, and the scripted answers to them. This is the destructive verbs'
  // confirmation channel, so a call carries its `modal` flag, its body copy and its one
  // affirmative label; an unscripted call answers undefined, which is a dismissed dialog.
  warnings: RecordedMessage[];
  warningAnswers: Array<string | undefined>;
  errors: string[];
  // Every `withProgress` the extension raised, in order.
  progresses: RecordedProgress[];
  // Every `env.openExternal`, by the URI string it was handed, and what the desktop answered. An
  // unscripted call answers true — the desktop took it.
  openedExternally: string[];
  openExternalAnswers: boolean[];
  // Text the extension put on the system clipboard, in order — the copy-path button's whole
  // effect.
  clipboardWrites: string[];
  // Every `vscode.openFolder` the extension executed: the URI it composed and the flag that says
  // which window it asked for. What a real host then does with either is not reachable from here.
  openedFolders: Array<{ uri: string; forceNewWindow: boolean }>;
  // The file-decoration providers the extension registered. A row's badge is read by calling one
  // with the row's own `resourceUri`, which is what the workbench does.
  decorationProviders: RecordedDecorationProvider[];
  // The window's one workspace folder authority, as `workspace.workspaceFolders[0].uri.authority`
  // reports it. Undefined is a window with no folder open, which is not attached to anything.
  workspaceAuthority?: string;
  // Settings by their full id (`<section>.<key>`), the way the manifest declares them.
  settings: Map<string, unknown>;
  // Whoever subscribed to `onDidChangeConfiguration`. The extension is the only subscriber; the
  // list is what `changeSetting` fires.
  configurationListeners: ConfigurationListener[];
  // Writes a setting and fires `onDidChangeConfiguration` the way the host does when the operator
  // edits one.
  changeSetting(id: string, value: unknown): void;
  // The window's secret storage, as it stands. Asserting on this is asserting on what the
  // extension put in front of the host, which is the whole of what it stores.
  secrets: Map<string, string>;
  // The gate `secrets.get` answers behind, and the call that opens it. Seeded closed
  // (`holdSecretRead`) it holds activation's credential read in flight — the window both palette
  // commands are registered inside, and the one a locked keychain leaves open.
  secretRead: Promise<void>;
  releaseSecretRead(): void;
  // What secret storage REFUSES, by call, as the message it rejects with. A keychain that will
  // not unlock rejects rather than answers, and that is the one way activation's read fails.
  secretErrors: { get?: string; store?: string; delete?: string };
}

// The subset of SecretStorage the extension touches. The real one carries an `onDidChange` this
// extension does not subscribe to.
export interface FakeSecretStorage {
  get(key: string): Promise<string | undefined>;
  store(key: string, value: string): Promise<void>;
  delete(key: string): Promise<void>;
}

// The subset of ExtensionContext the entry point touches. `extension.packageJSON.version` is the
// version this window is RUNNING — what the self-update compares the published manifest against —
// and `globalStorageUri` is the directory it downloads a VSIX into.
export interface FakeExtensionContext {
  subscriptions: Array<{ dispose(): void }>;
  secrets: FakeSecretStorage;
  extension: { id: string; packageJSON: { version: string } };
  globalStorageUri: FakeUri;
}

// A subscriber to `onDidChangeConfiguration`. `affectsConfiguration` answers the real one's
// question — is the key that moved inside the section asked about — so an exact id and the
// section above it both answer true.
export type ConfigurationListener = (event: {
  affectsConfiguration(section: string): boolean;
}) => void;

// One `registerFileDecorationProvider` call. The provider is kept so a test can ask it for a
// row's decoration the way the workbench does, and the event it fires is subscribed to here so a
// test can count the re-decorations it asked for.
export interface RecordedDecorationProvider {
  provider: vscode.FileDecorationProvider;
  // Every `onDidChangeFileDecorations` fire, by the URI strings it named.
  refreshes: string[][];
  disposals: number;
}

export interface FakeHostSeed {
  secrets?: Record<string, string>;
  // The window's remote authority, as its first workspace folder carries it.
  workspaceAuthority?: string;
  // Leaves the `secrets.get` gate closed, so activation's read stays in flight until
  // `releaseSecretRead`.
  holdSecretRead?: boolean;
  // Rejects the named SecretStorage calls with this message, the way a keychain that will not
  // unlock does.
  secretErrors?: { get?: string; store?: string; delete?: string };
  settings?: Record<string, unknown>;
  inputBoxAnswers?: Array<string | undefined>;
  messageAnswers?: Array<string | undefined>;
  warningAnswers?: Array<string | undefined>;
  quickPickAnswers?: Array<number | undefined>;
  openExternalAnswers?: boolean[];
}

export function createHost(seed?: FakeHostSeed): FakeHost {
  // A Promise executor runs synchronously, so `open` is `resolve` from the next statement on;
  // the initializer is what the compiler needs to see an assignment it cannot follow.
  let open: () => void = () => undefined;
  const secretRead = new Promise<void>((resolve) => {
    open = resolve;
  });
  if (!(seed && seed.holdSecretRead)) {
    open();
  }

  return {
    treeViews: [],
    commands: [],
    contexts: [],
    executions: [],
    executionErrors: new Map<string, unknown>(),
    statusBarItems: [],
    quickPicks: [],
    quickPickPrompts: [],
    quickPickAnswers: seed && seed.quickPickAnswers ? seed.quickPickAnswers.slice() : [],
    inputBoxes: [],
    inputBoxAnswers: seed && seed.inputBoxAnswers ? seed.inputBoxAnswers.slice() : [],
    messages: [],
    messageAnswers: seed && seed.messageAnswers ? seed.messageAnswers.slice() : [],
    warnings: [],
    warningAnswers: seed && seed.warningAnswers ? seed.warningAnswers.slice() : [],
    errors: [],
    progresses: [],
    openedExternally: [],
    openExternalAnswers: seed && seed.openExternalAnswers ? seed.openExternalAnswers.slice() : [],
    clipboardWrites: [],
    openedFolders: [],
    decorationProviders: [],
    workspaceAuthority: seed && seed.workspaceAuthority,
    settings: new Map(Object.entries((seed && seed.settings) || {})),
    configurationListeners: [],
    changeSetting(id: string, value: unknown): void {
      this.settings.set(id, value);
      for (const listener of [...this.configurationListeners]) {
        listener({
          affectsConfiguration: (section: string): boolean =>
            id === section || id.startsWith(section + '.'),
        });
      }
    },
    secrets: new Map(Object.entries((seed && seed.secrets) || {})),
    secretRead,
    releaseSecretRead: open,
    secretErrors: (seed && seed.secretErrors) || {},
  };
}

export interface FakeContextSeed {
  // The version the window is running. The committed one, unless a test is driving an update.
  installedVersion?: string;
  // Where a downloaded VSIX lands. A real directory the harness owns, so the file the install
  // command is pointed at is one a test can read back.
  globalStorageDir?: string;
}

export function createContext(host: FakeHost, seed?: FakeContextSeed): FakeExtensionContext {
  return {
    subscriptions: [],
    extension: {
      id: 'kubecoder.kubecoder-desktop',
      packageJSON: { version: (seed && seed.installedVersion) || '0.0.1' },
    },
    globalStorageUri: FakeUri.file((seed && seed.globalStorageDir) || '/tmp/kubecoder-desktop'),
    secrets: {
      get(key: string): Promise<string | undefined> {
        // The value as it stands when the read is ISSUED, answered when the gate opens: a read
        // in flight carries what storage held when it was asked, not what a write that landed
        // meanwhile put there.
        const value = host.secrets.get(key);
        return host.secretRead.then(() => {
          if (host.secretErrors.get !== undefined) {
            throw new Error(host.secretErrors.get);
          }
          return value;
        });
      },
      store(key: string, value: string): Promise<void> {
        if (host.secretErrors.store !== undefined) {
          return Promise.reject(new Error(host.secretErrors.store));
        }
        host.secrets.set(key, value);
        return Promise.resolve();
      },
      delete(key: string): Promise<void> {
        if (host.secretErrors.delete !== undefined) {
          return Promise.reject(new Error(host.secretErrors.delete));
        }
        host.secrets.delete(key);
        return Promise.resolve();
      },
    },
  };
}

// The last value published on a context key, or undefined if the extension never published one.
export function publishedContext(host: FakeHost, key: string): unknown {
  for (let i = host.contexts.length - 1; i >= 0; i -= 1) {
    if (host.contexts[i].key === key) {
      return host.contexts[i].value;
    }
  }
  return undefined;
}

// The token `withProgress` hands its task. `onCancellationRequested` is the recorder's own event,
// so a cancel reaches a caller sitting in the flow's poll gap as well as one reading the flag.
interface FakeCancellationToken {
  readonly isCancellationRequested: boolean;
  onCancellationRequested(listener: () => void): { dispose(): void };
}

// The subset of `vscode.EventEmitter` a tree data provider needs: subscribe, fire, drop. The real
// one is a class the extension CONSTRUCTS, so the fake host has to carry a constructible stand-in
// rather than a recorded call.
class FakeEventEmitter<T> {
  private readonly listeners: Array<(value: T) => void> = [];

  readonly event = (listener: (value: T) => void): { dispose(): void } => {
    this.listeners.push(listener);
    return {
      dispose: (): void => {
        const index = this.listeners.indexOf(listener);
        if (index !== -1) {
          this.listeners.splice(index, 1);
        }
      },
    };
  };

  // Over a copy: a listener that unsubscribes as it fires must not shift the list underneath the
  // walk.
  fire(value: T): void {
    for (const listener of [...this.listeners]) {
      listener(value);
    }
  }

  dispose(): void {
    this.listeners.length = 0;
  }
}

// The QuickPick the create flow drives (extension.ts). Unlike the row types below it is not
// constructed by the extension but handed to it by `createQuickPick`, and unlike the tree view it
// carries state the extension WRITES — so `busy` and `items` are accessors that keep the history
// of what was written, and the three events are the ones the flow subscribes to.
class FakeQuickPick implements RecordedQuickPick {
  title?: string;
  placeholder?: string;
  ignoreFocusOut?: boolean;
  busyStates: boolean[] = [];
  lists: Array<readonly unknown[]> = [];
  selectedItems: readonly unknown[] = [];
  visibility: boolean[] = [];
  disposals = 0;

  private currentBusy = false;
  private currentItems: readonly unknown[] = [];
  private readonly changed = new FakeEventEmitter<string>();
  private readonly accepted = new FakeEventEmitter<void>();
  private readonly hidden = new FakeEventEmitter<void>();

  readonly onDidChangeValue = this.changed.event;
  readonly onDidAccept = this.accepted.event;
  readonly onDidHide = this.hidden.event;

  get busy(): boolean {
    return this.currentBusy;
  }

  set busy(value: boolean) {
    this.currentBusy = value;
    this.busyStates.push(value);
  }

  get items(): readonly unknown[] {
    return this.currentItems;
  }

  set items(value: readonly unknown[]) {
    this.currentItems = value;
    this.lists.push(value);
  }

  show(): void {
    this.visibility.push(true);
  }

  // Both ways out of a picker end here: the real host fires onDidHide for a dismissal and for the
  // extension's own hide() alike.
  hide(): void {
    this.visibility.push(false);
    this.hidden.fire(undefined);
  }

  dispose(): void {
    this.disposals += 1;
  }

  type(value: string): void {
    this.changed.fire(value);
  }

  accept(item?: unknown): void {
    this.selectedItems = item === undefined ? [] : [item];
    this.accepted.fire(undefined);
  }
}

// The three value types the extension CONSTRUCTS for a row. Like the emitter above they are
// classes rather than recorded calls, and each is the whole of what the real one carries for the
// members this extension sets.
export class FakeThemeColor {
  constructor(readonly id: string) {}
}

export class FakeThemeIcon {
  constructor(
    readonly id: string,
    readonly color?: FakeThemeColor
  ) {}
}

export class FakeMarkdownString {
  constructor(
    readonly value: string,
    readonly supportThemeIcons?: boolean
  ) {}
}

// A URI, decomposed the way the real one is: the extension both PARSES one (a row's
// `resourceUri`, a Samba share) and COMPOSES one out of parts (the remote folder an open button
// hands to `vscode.openFolder`), and the decoration provider then reads `scheme` and `path` back
// off it. Nothing here percent-encodes — what an assertion reads is the string the extension
// addressed, which is the whole of what a recorder can say.
export class FakeUri {
  constructor(
    readonly scheme: string,
    readonly authority: string,
    readonly path: string
  ) {}

  static parse(value: string): FakeUri {
    const parsed = /^([^:]+):(?:\/\/([^/]*))?(\/.*)?$/.exec(value);
    if (parsed === null) {
      throw new Error('not a URI: ' + value);
    }
    return new FakeUri(parsed[1], parsed[2] || '', parsed[3] || '');
  }

  static from(components: { scheme: string; authority?: string; path?: string }): FakeUri {
    return new FakeUri(components.scheme, components.authority || '', components.path || '');
  }

  // A path on this machine, which is what the self-update hands the install command.
  static file(fsPath: string): FakeUri {
    return new FakeUri('file', '', fsPath);
  }

  // The real one's platform-dependent rendering of a `file:` URI. The suite runs on Linux, where
  // it is the path verbatim.
  get fsPath(): string {
    return this.path;
  }

  toString(): string {
    return this.scheme + ':' + (this.authority === '' ? '' : '//' + this.authority) + this.path;
  }
}

// The subset of `vscode.TreeItem` the extension builds. Everything past the label is assigned
// after construction, so the fields start out undefined the way the real one's do — which is what
// makes "the row carries no description" (R13) an assertion rather than an absence of code.
export class FakeTreeItem {
  id?: string;
  description?: string;
  iconPath?: FakeThemeIcon;
  resourceUri?: FakeUri;
  // A hover built out of wire text is a MarkdownString; a hover the extension authors whole is a
  // plain string, which markdown cannot be read out of.
  tooltip?: FakeMarkdownString | string;
  collapsibleState?: number;
  // What the host matches a row's menu `when` clauses against — the kind marker and, on an
  // environment row, one token per verb the row offers.
  contextValue?: string;

  constructor(readonly label: string) {}
}

// A row's decoration, as the workbench reads one: the registered provider, called with the row's
// own `resourceUri`. The real signature carries a cancellation token this provider never reads, and
// the recorder has none to hand it.
export function decorationFor(
  host: FakeHost,
  resourceUri: string
): vscode.FileDecoration | undefined {
  const registered = host.decorationProviders[0];
  if (registered === undefined) {
    return undefined;
  }
  // Two casts, and the seam is what they cost: the recorder's URI is a subset of the real one, and
  // this provider reads neither the cancellation token nor a member FakeUri does not carry.
  const uri = FakeUri.parse(resourceUri) as unknown as vscode.Uri;
  const token = undefined as unknown as vscode.CancellationToken;
  return registered.provider.provideFileDecoration(uri, token) as
    | vscode.FileDecoration
    | undefined;
}

// A row's hover read as Markdown. A row builds one of two hovers — a MarkdownString over wire
// text, or a plain string the extension authored whole (the capacity view) — so a test asking for
// the markdown of a row that carries neither gets undefined and asserts on that.
export function markdownTooltip(item: FakeTreeItem): FakeMarkdownString | undefined {
  return item.tooltip instanceof FakeMarkdownString ? item.tooltip : undefined;
}

export function createFakeVscode(host: FakeHost): unknown {
  return {
    window: {
      createTreeView(viewId: string, options: vscode.TreeViewOptions<unknown>): RecordedTreeView {
        const visibility = new FakeEventEmitter<{ visible: boolean }>();
        const recorded: RecordedTreeView = {
          viewId,
          options,
          disposals: 0,
          // A view comes up invisible: the Activity Bar container is not open until the operator
          // opens it, and the host says so by firing the event.
          visible: false,
          titles: [],
          get title(): string | undefined {
            return recorded.titles[recorded.titles.length - 1];
          },
          set title(value: string | undefined) {
            recorded.titles.push(value);
          },
          descriptions: [],
          get description(): string | undefined {
            return recorded.descriptions[recorded.descriptions.length - 1];
          },
          set description(value: string | undefined) {
            recorded.descriptions.push(value);
          },
          onDidChangeVisibility: visibility.event,
          setVisible(visible: boolean): void {
            recorded.visible = visible;
            visibility.fire({ visible });
          },
          dispose(): void {
            recorded.disposals += 1;
          },
        };
        host.treeViews.push(recorded);
        return recorded;
      },
      showInputBox(options: vscode.InputBoxOptions): Promise<string | undefined> {
        host.inputBoxes.push(options);
        return Promise.resolve(host.inputBoxAnswers.shift());
      },
      createQuickPick(): RecordedQuickPick {
        const picker = new FakeQuickPick();
        host.quickPicks.push(picker);
        return picker;
      },
      // One settled question. The answer is scripted by INDEX into the list the extension
      // composed, so a test names the row the operator tapped rather than restating it.
      showQuickPick<T extends { label: string }>(
        items: readonly T[],
        options?: { title?: string; placeHolder?: string }
      ): Promise<T | undefined> {
        host.quickPickPrompts.push({ items, options });
        return Promise.resolve(host.quickPickAnswers.shift()).then((at) =>
          at === undefined ? undefined : items[at]
        );
      },
      showInformationMessage(
        message: string,
        options: vscode.MessageOptions,
        ...items: string[]
      ): Promise<string | undefined> {
        host.messages.push({ message, modal: options.modal === true, items });
        return Promise.resolve(host.messageAnswers.shift());
      },
      showWarningMessage(
        message: string,
        options?: vscode.MessageOptions,
        ...items: string[]
      ): Promise<string | undefined> {
        host.warnings.push({
          message,
          modal: options !== undefined && options.modal === true,
          detail: options === undefined ? undefined : options.detail,
          items,
        });
        return Promise.resolve(host.warningAnswers.shift());
      },
      showErrorMessage(message: string): Promise<undefined> {
        host.errors.push(message);
        return Promise.resolve(undefined);
      },
      // The tunnel flow's progress notification. The task is run at once, exactly as the real
      // host runs it, and its promise is handed straight back — so a test drives the flow by
      // awaiting the command it invoked, and cancels it through the recording.
      withProgress<T>(
        options: {
          location: number;
          title?: string;
          cancellable?: boolean;
        },
        task: (
          progress: { report(value: { message?: string }): void },
          token: FakeCancellationToken
        ) => Promise<T>
      ): Promise<T> {
        const cancellation = new FakeEventEmitter<void>();
        let cancelled = false;
        const token: FakeCancellationToken = {
          get isCancellationRequested(): boolean {
            return cancelled;
          },
          onCancellationRequested: cancellation.event,
        };
        const recorded: RecordedProgress = {
          location: options.location,
          title: options.title,
          cancellable: options.cancellable === true,
          messages: [],
          cancel(): void {
            cancelled = true;
            cancellation.fire();
          },
        };
        host.progresses.push(recorded);
        return task(
          {
            report(value: { message?: string }): void {
              if (value.message !== undefined) {
                recorded.messages.push(value.message);
              }
            },
          },
          token
        );
      },
      // R15's marker. The workbench calls a provider for every resource it renders; the recorder
      // keeps the provider so a test can ask it about one row, and subscribes to its change event
      // so a re-decoration the extension asked for is a recorded fact.
      registerFileDecorationProvider(provider: vscode.FileDecorationProvider): { dispose(): void } {
        const recorded: RecordedDecorationProvider = { provider, refreshes: [], disposals: 0 };
        if (provider.onDidChangeFileDecorations !== undefined) {
          provider.onDidChangeFileDecorations((changed) => {
            const uris = changed === undefined ? [] : Array.isArray(changed) ? changed : [changed];
            recorded.refreshes.push(uris.map((uri) => uri.toString()));
          });
        }
        host.decorationProviders.push(recorded);
        return {
          dispose(): void {
            recorded.disposals += 1;
          },
        };
      },
      createStatusBarItem(
        id: string,
        alignment: number,
        priority?: number
      ): RecordedStatusBarItem {
        const item: RecordedStatusBarItem = {
          id,
          alignment,
          priority,
          text: '',
          visibility: [],
          disposals: 0,
          show(): void {
            item.visibility.push(true);
          },
          hide(): void {
            item.visibility.push(false);
          },
          dispose(): void {
            item.disposals += 1;
          },
        };
        host.statusBarItems.push(item);
        return item;
      },
    },
    EventEmitter: FakeEventEmitter,
    TreeItem: FakeTreeItem,
    ThemeIcon: FakeThemeIcon,
    ThemeColor: FakeThemeColor,
    MarkdownString: FakeMarkdownString,
    Uri: FakeUri,
    // The real enum's own values, so an item recorded as `1` is one the host would put on the
    // left.
    StatusBarAlignment: { Left: 1, Right: 2 },
    // The real enum's own values, so a notification recorded as `15` is one the host would raise
    // as a notification rather than in the window's title bar.
    ProgressLocation: { SourceControl: 1, Window: 10, Notification: 15 },
    TreeItemCollapsibleState: { None: 0, Collapsed: 1, Expanded: 2 },
    QuickPickItemKind: { Separator: -1, Default: 0 },
    env: {
      clipboard: {
        writeText(text: string): Promise<void> {
          host.clipboardWrites.push(text);
          return Promise.resolve();
        },
      },
      // The desktop's own URL handler. What a real one does with a `file:` or `smb:` URI is the
      // operating system's, and is not reachable from here — the recording is the URI the
      // extension asked for.
      openExternal(target: FakeUri): Promise<boolean> {
        host.openedExternally.push(target.toString());
        const answer = host.openExternalAnswers.shift();
        return Promise.resolve(answer === undefined ? true : answer);
      },
    },
    commands: {
      registerCommand(
        id: string,
        callback: (...args: unknown[]) => unknown
      ): { dispose(): void } {
        const recorded: RecordedCommand = { id, callback, disposals: 0 };
        host.commands.push(recorded);
        return {
          dispose(): void {
            recorded.disposals += 1;
          },
        };
      },
      // Every command this extension executes is recorded in order, and two of them on channels of
      // their own besides: `setContext` publishes the key the manifest's `when` clauses read, and
      // `vscode.openFolder` is the open verbs' whole mechanism. The cross-extension attach (R27)
      // is neither — it is read off the ordered recording. A command this extension registered
      // runs its own callback, as the host's one registry runs it, and the call settles with it.
      executeCommand(command: string, ...args: unknown[]): Promise<unknown> {
        host.executions.push({ command, args });
        if (command === 'setContext') {
          host.contexts.push({ key: args[0] as string, value: args[1] });
        }
        if (command === 'vscode.openFolder') {
          const options = args[1] as { forceNewWindow?: boolean } | undefined;
          host.openedFolders.push({
            uri: (args[0] as FakeUri).toString(),
            forceNewWindow: options !== undefined && options.forceNewWindow === true,
          });
        }
        // A command no extension host in this window carries rejects, which is the whole of what
        // the cross-extension attach can meet on the way out (R27).
        if (host.executionErrors.has(command)) {
          return Promise.reject(host.executionErrors.get(command));
        }
        const registered = host.commands.find(
          (entry) => entry.id === command && entry.disposals === 0
        );
        if (registered !== undefined) {
          return Promise.resolve(registered.callback(...args));
        }
        return Promise.resolve(undefined);
      },
    },
    workspace: {
      getConfiguration(section: string): { get(key: string): unknown } {
        return {
          get(key: string): unknown {
            return host.settings.get(section + '.' + key);
          },
        };
      },
      // The window's folders. A UI extension reads the authority off the first one, which is what
      // says which environment this window is attached to; `undefined` is a window with none open.
      get workspaceFolders(): Array<{ uri: FakeUri }> | undefined {
        return host.workspaceAuthority === undefined
          ? undefined
          : [{ uri: new FakeUri('vscode-remote', host.workspaceAuthority, '/work/project') }];
      },
      onDidChangeConfiguration(listener: ConfigurationListener): { dispose(): void } {
        host.configurationListeners.push(listener);
        return {
          dispose(): void {
            const index = host.configurationListeners.indexOf(listener);
            if (index !== -1) {
              host.configurationListeners.splice(index, 1);
            }
          },
        };
      },
    },
  };
}
