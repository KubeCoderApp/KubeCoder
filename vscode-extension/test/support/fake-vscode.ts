// The fake VS Code host the extension.ts wiring harness drives the real `activate()`
// against (slice 131, R4). It is a RECORDER, not a simulator: every host call the
// extension makes is captured as plain data, and every value handed back is scripted
// by the test. A test can also make it ACT where a real window would — put a terminal
// into the live set the extension never created, or react to a create — which drives
// the extension rather than answering it, and is still the test's own script.
//
// That is the whole boundary, and it is the ruled one — WIRING. What a real terminal,
// shell or tmux attach then does belongs to the host and stays live-verification only
// (docs/live-verification.md): nothing recorded here is evidence about it. An
// assertion over `host.terminals` says what the extension ASKED the host for, never
// what the host did with it.
//
// The recorder is a small subset of the real host module and is NOT assignable to it,
// so its surface is declared here rather than borrowed from `vscode`: the interfaces
// below are what the suite asserts against. The shapes the extension hands the
// recorder — terminal options, a task definition, a task's presentation — are the real
// API's, by type-only import, so a mistyped seam member is caught where it is built. The
// one exception is the modal surface's options argument: `ModalOptions` below is a local
// two-member narrowing of `MessageOptions`, wide enough for everything the extension
// writes and what tells the two showWarningMessage surfaces apart in one rest
// parameter.

import type * as vscode from 'vscode';
import { SESSION_NAME_ENV_VAR } from '../../lib/terminal';

export class ThemeIcon {
  id: string;

  constructor(id: string) {
    this.id = id;
  }
}

export class ThemeColor {
  id: string;

  constructor(id: string) {
    this.id = id;
  }
}

// The task values the `kc project` entries construct (slice 131, R1). Same recorder
// boundary as everything else here: `host.executedTasks` says what the extension ASKED
// the host to run, never that a task terminal outlived its command.
export class ShellExecution {
  commandLine: string;
  options: vscode.ShellExecutionOptions;

  constructor(commandLine: string, options: vscode.ShellExecutionOptions) {
    this.commandLine = commandLine;
    this.options = options;
  }
}

export class Task {
  definition: vscode.TaskDefinition;
  scope: number;
  name: string;
  source: string;
  execution: ShellExecution;
  problemMatchers: string[];
  presentationOptions: vscode.TaskPresentationOptions | undefined;

  constructor(
    definition: vscode.TaskDefinition,
    scope: number,
    name: string,
    source: string,
    execution: ShellExecution,
    problemMatchers: string[]
  ) {
    this.definition = definition;
    this.scope = scope;
    this.name = name;
    this.source = source;
    this.execution = execution;
    this.problemMatchers = problemMatchers;
    this.presentationOptions = undefined;
  }
}

export const StatusBarAlignment = Object.freeze({ Left: 1, Right: 2 });

// The real API's numeric values, so a test asserting `Dedicated` is asserting the enum
// member the host would receive rather than a token of this file's invention.
export const TaskScope = Object.freeze({ Global: 1, Workspace: 2 });
export const TaskPanelKind = Object.freeze({ Shared: 1, Dedicated: 2, New: 3 });
export const TaskRevealKind = Object.freeze({ Always: 1, Silent: 2, Never: 3 });

// A scripted host failure: the entry of this shape makes the returned thenable REJECT.
export interface RejectedAnswer {
  reject: unknown;
}

// One entry on a dialog queue: the button the operator pressed, a dismissal, or a
// rejection.
export type ScriptedAnswer = string | undefined | RejectedAnswer;

// The `MessageOptions` the modal surface is called with — the real API's second
// argument, and what tells the two showWarningMessage surfaces apart.
export interface ModalOptions {
  modal: boolean;
  detail?: string;
}

export interface FakeDisposable {
  dispose(): void;
}

export interface CommandRegistration extends FakeDisposable {
  id: string;
  handler: (...args: unknown[]) => unknown;
  disposed: boolean;
}

export interface TerminalRegistration extends FakeDisposable {
  handler: (terminal: FakeTerminal) => void;
  disposed: boolean;
}

export interface FakeOutputChannel {
  name: string;
  lines: string[];
  disposed: boolean;
  appendLine(line: string): void;
  dispose(): void;
}

export interface FakeTerminal {
  creationOptions: vscode.TerminalOptions;
  pid: number;
  processIdReads: number;
  readonly processId: Promise<number | undefined>;
  shown: Array<boolean | undefined>;
  sentText: string[];
  disposed: boolean;
  show(preserveFocus?: boolean): void;
  sendText(text: string): void;
  dispose(): void;
}

export interface FakeStatusBarItem {
  alignment: number;
  priority: number;
  name: string | undefined;
  command: string | undefined;
  tooltip: string | undefined;
  backgroundColor: ThemeColor | undefined;
  text: string | undefined;
  textHistory: Array<string | undefined>;
  shown: number;
  disposed: boolean;
  show(): void;
  hide(): void;
  dispose(): void;
}

export interface RecordedCommand {
  command: string;
  args: unknown[];
}

export interface RecordedNotification {
  message: string;
  buttons: unknown[];
}

export interface RecordedModal {
  message: string;
  detail: string | undefined;
  buttons: unknown[];
}

export interface RecordedErrorMessage {
  message: string;
  buttons: string[];
}

// A document as the recorder hands it back from openTextDocument.
export interface FakeTextDocument {
  path: string;
}

export interface FakeTaskExecution {
  task: Task;
  terminate(): void;
}

// The two workspace values the entry point reduces into its window-title inputs, each
// cut down to the members it reads.
export interface FakeWorkspaceFolder {
  name: string;
  uri: { fsPath: string };
}

export interface FakeWorkspaceFile {
  scheme: string;
  path: string;
}

// Everything the suite asserts over: what the extension asked the host for, the answers
// the test scripted for it, and the few members a test drives the extension through.
export interface FakeHost {
  outputChannels: FakeOutputChannel[];
  commandRegistrations: CommandRegistration[];
  executedCommands: RecordedCommand[];
  terminals: FakeTerminal[];
  executedTasks: Task[];
  statusBarItems: FakeStatusBarItem[];
  notifications: RecordedNotification[];
  modals: RecordedModal[];
  errorMessages: RecordedErrorMessage[];
  openedDocuments: string[];
  shownDocuments: FakeTextDocument[];
  workspaceFolders: readonly FakeWorkspaceFolder[] | undefined;
  workspaceFile: FakeWorkspaceFile | undefined;
  terminalOpenHandlers: TerminalRegistration[];
  terminalCloseHandlers: TerminalRegistration[];
  nextTerminalPid: number;
  nextProcessId: Promise<number | undefined> | undefined;
  notificationResponses: ScriptedAnswer[];
  modalResponses: ScriptedAnswer[];
  errorResponses: ScriptedAnswer[];
  executeCommandErrors: Map<string, unknown>;
  executeCommandAnswer:
    | ((command: string, args: unknown[]) => Promise<void> | undefined)
    | undefined;
  onCreateTerminal: (() => void) | undefined;
  readonly logLines: string[];
  readonly item: FakeStatusBarItem | null;
  readonly liveTerminals: FakeTerminal[];
  runCommand(id: string, ...args: unknown[]): unknown;
  logMatching(fragment: string): string[];
  addForeignTerminal(): FakeTerminal;
  addSessionTerminal(name: string): FakeTerminal;
  openTerminal(terminal: FakeTerminal): void;
  closeTerminal(terminal: FakeTerminal): void;
}

export interface FakeTasks {
  executeTask(task: Task): Promise<FakeTaskExecution>;
}

export interface FakeCommands {
  registerCommand(id: string, handler: (...args: unknown[]) => unknown): CommandRegistration;
  executeCommand(command: string, ...args: unknown[]): Promise<void>;
}

export interface FakeWindow {
  readonly terminals: FakeTerminal[];
  createOutputChannel(name: string): FakeOutputChannel;
  createTerminal(options: vscode.TerminalOptions): FakeTerminal;
  onDidOpenTerminal(handler: (terminal: FakeTerminal) => void): TerminalRegistration;
  onDidCloseTerminal(handler: (terminal: FakeTerminal) => void): TerminalRegistration;
  createStatusBarItem(alignment: number, priority: number): FakeStatusBarItem;
  showWarningMessage(message: string, ...rest: Array<string | ModalOptions>): Promise<unknown>;
  showErrorMessage(message: string, ...items: string[]): Promise<unknown>;
  showTextDocument(document: FakeTextDocument): Promise<void>;
}

export interface FakeWorkspace {
  readonly workspaceFolders: readonly FakeWorkspaceFolder[] | undefined;
  readonly workspaceFile: FakeWorkspaceFile | undefined;
  openTextDocument(target: string): Promise<FakeTextDocument>;
}

// The module the harness hands the entry point in place of `vscode`.
export interface FakeVscode {
  ThemeIcon: typeof ThemeIcon;
  ThemeColor: typeof ThemeColor;
  StatusBarAlignment: typeof StatusBarAlignment;
  Task: typeof Task;
  ShellExecution: typeof ShellExecution;
  TaskScope: typeof TaskScope;
  TaskPanelKind: typeof TaskPanelKind;
  TaskRevealKind: typeof TaskRevealKind;
  tasks: FakeTasks;
  commands: FakeCommands;
  window: FakeWindow;
  workspace: FakeWorkspace;
}

export interface EnvironmentVariableRecord {
  name: string;
  value: string;
}

export interface FakeEnvironmentVariableCollection {
  persistent: boolean;
  replaced: EnvironmentVariableRecord[];
  replace(name: string, value: string): void;
}

export interface FakeExtensionContext {
  subscriptions: FakeDisposable[];
  environmentVariableCollection: FakeEnvironmentVariableCollection;
}

export interface FakeContextOptions {
  injectionError?: unknown;
}

// One scripted answer off a queue. An exhausted queue answers `undefined`, which every
// dialog surface reads as a dismissal; an entry of the form { reject } makes the
// returned thenable REJECT instead — the host failure mode `followNotification` owns
// and the one an un-awaited chain in extension.ts would otherwise leak.
function answer(queue: ScriptedAnswer[]): Promise<unknown> {
  const scripted = queue.length > 0 ? queue.shift() : undefined;
  if (scripted && typeof scripted === 'object' && 'reject' in scripted) {
    return Promise.reject(scripted.reject);
  }
  return Promise.resolve(scripted);
}

// Record one event subscription and hand back its disposable, the same shape as a
// command registration: a disposed entry stays in the list and stops being called.
function subscribe(
  registrations: TerminalRegistration[],
  handler: (terminal: FakeTerminal) => void
): TerminalRegistration {
  const registration: TerminalRegistration = {
    handler,
    disposed: false,
    dispose() {
      registration.disposed = true;
    },
  };
  registrations.push(registration);
  return registration;
}

function createOutputChannel(name: string): FakeOutputChannel {
  const channel: FakeOutputChannel = {
    name,
    lines: [],
    disposed: false,
    appendLine(line) {
      channel.lines.push(line);
    },
    dispose() {
      channel.disposed = true;
    },
  };
  return channel;
}

function createTerminal(
  options: vscode.TerminalOptions,
  pid: number,
  processId?: Promise<number | undefined>
): FakeTerminal {
  // `Terminal.processId` is a Thenable in the real API, and for a session panel it is the
  // pid of the panel's own process — its tmux client. The host hands out ONE per panel,
  // settling once, so a test that wants the "no process yet" or "never answers" case
  // scripts it through host.nextProcessId before the panel exists rather than reassigning
  // it afterwards.
  const answer = processId === undefined ? Promise.resolve(pid) : processId;
  const terminal: FakeTerminal = {
    creationOptions: options,
    pid,
    // How many times the extension has read it. A reaction attached to a thenable that
    // never settles cannot be detached, so "once per panel" and not "once per heartbeat"
    // is what keeps the host's retained reactions bounded by the open panels.
    processIdReads: 0,
    // The `preserveFocus` argument of each show() call, in order. extension.ts calls
    // show(!takeFocus), so `false` here is a panel that took focus.
    shown: [],
    sentText: [],
    disposed: false,
    // An accessor, so the read is counted. Declared on the literal rather than installed
    // afterwards: a defineProperty leaves nothing for the interface above to be checked
    // against.
    get processId() {
      terminal.processIdReads++;
      return answer;
    },
    show(preserveFocus) {
      terminal.shown.push(preserveFocus);
    },
    sendText(text) {
      terminal.sentText.push(text);
    },
    dispose() {
      terminal.disposed = true;
    },
  };
  return terminal;
}

function createStatusBarItem(alignment: number, priority: number): FakeStatusBarItem {
  let text: string | undefined;
  const item: FakeStatusBarItem = {
    alignment,
    priority,
    name: undefined,
    command: undefined,
    tooltip: undefined,
    backgroundColor: undefined,
    // Every value assigned to `text`, in order. The spinner guarantee is a statement
    // about this sequence — that no terminating branch leaves the restarting text last —
    // which a single final read cannot express.
    textHistory: [],
    shown: 0,
    disposed: false,
    get text() {
      return text;
    },
    set text(value) {
      text = value;
      item.textHistory.push(value);
    },
    show() {
      item.shown += 1;
    },
    hide() {},
    dispose() {
      item.disposed = true;
    },
  };
  return item;
}

export function createFakeVscode(): { vscode: FakeVscode; host: FakeHost } {
  function fire(registrations: TerminalRegistration[], terminal: FakeTerminal): void {
    for (const registration of registrations) {
      if (!registration.disposed) {
        registration.handler(terminal);
      }
    }
  }

  const host: FakeHost = {
    outputChannels: [],
    commandRegistrations: [],
    executedCommands: [],
    terminals: [],
    executedTasks: [],
    statusBarItems: [],
    // showWarningMessage serves two surfaces; they are recorded apart by the `modal`
    // option, because "the notification fires exactly once" is a claim about one of
    // them and the restart flow's dialogs go through the other.
    notifications: [],
    modals: [],
    errorMessages: [],
    openedDocuments: [],
    shownDocuments: [],
    workspaceFolders: undefined,
    workspaceFile: undefined,
    // The onDidOpenTerminal / onDidCloseTerminal subscriptions, recorded like the command
    // registrations so a disposed one is observably unreachable.
    terminalOpenHandlers: [],
    terminalCloseHandlers: [],
    // Every terminal the fake hands out gets a distinct pid off this counter.
    nextTerminalPid: 4100,
    // The `Terminal.processId` the NEXT created terminal is born with, consumed by that
    // create. Unset means the resolved pid above.
    nextProcessId: undefined,
    // Scripted answers, consumed in order.
    notificationResponses: [],
    modalResponses: [],
    errorResponses: [],
    // executeCommand rejects for the commands named here. The title-variable
    // registration is the one call activation is deliberately allowed to fail on.
    executeCommandErrors: new Map(),
    // A test's own answer to an executed command, consulted first: a promise it returns is
    // the answer, undefined falls through to executeCommandErrors. It is what holds one
    // call — the viewer reporter's window probe — unanswered while the same command
    // answers every other caller.
    executeCommandAnswer: undefined,
    // A test's reaction to a create, run once that terminal is recorded. It is what puts a
    // terminal into the live set BETWEEN a planner's snapshot and a later create — the
    // window in which openPanel's own re-read is the only guard left
    // (docs/panel-lifecycle.md), and one no scripted response reaches.
    onCreateTerminal: undefined,

    get logLines() {
      return host.outputChannels[0] ? host.outputChannels[0].lines : [];
    },

    get item() {
      return host.statusBarItems[0] || null;
    },

    get liveTerminals() {
      return host.terminals.filter((terminal) => !terminal.disposed);
    },

    // Invoke a registered command the way F1 would. A disposed registration is gone:
    // that is what makes "the handler is unreachable after teardown" assertable.
    runCommand(id, ...args) {
      const registration = host.commandRegistrations.find(
        (candidate) => candidate.id === id && !candidate.disposed
      );
      if (!registration) {
        throw new Error('no live command registration for ' + id);
      }
      return registration.handler(...args);
    },

    logMatching(fragment) {
      return host.logLines.filter((line) => line.includes(fragment));
    },

    // A terminal this extension did not create — the operator's own shell. It carries no
    // injected identity, which is what makes "only our own panels are claimed" assertable.
    addForeignTerminal() {
      const terminal = createTerminal({}, host.nextTerminalPid++);
      host.terminals.push(terminal);
      return terminal;
    },

    // A panel the flow under test did not open, carrying the injected identity the guards
    // key on — the terminal the window already has when a create is decided. The env var
    // is imported rather than written out, so a renamed identity reddens this too.
    addSessionTerminal(name) {
      const terminal = createTerminal(
        { env: { [SESSION_NAME_ENV_VAR]: name } },
        host.nextTerminalPid++
      );
      host.terminals.push(terminal);
      return terminal;
    },

    // Fire the host's terminal events. A closed terminal is marked disposed FIRST, so a
    // handler reading vscode.window.terminals sees the set the host would show it — the
    // closed panel already gone.
    openTerminal(terminal) {
      fire(host.terminalOpenHandlers, terminal);
    },

    closeTerminal(terminal) {
      terminal.disposed = true;
      fire(host.terminalCloseHandlers, terminal);
    },
  };

  const vscode: FakeVscode = {
    ThemeIcon,
    ThemeColor,
    StatusBarAlignment,
    Task,
    ShellExecution,
    TaskScope,
    TaskPanelKind,
    TaskRevealKind,
    tasks: {
      executeTask(task) {
        host.executedTasks.push(task);
        return Promise.resolve({ task, terminate() {} });
      },
    },
    commands: {
      registerCommand(id, handler) {
        const registration: CommandRegistration = {
          id,
          handler,
          disposed: false,
          dispose() {
            registration.disposed = true;
          },
        };
        host.commandRegistrations.push(registration);
        return registration;
      },
      executeCommand(command, ...args) {
        host.executedCommands.push({ command, args });
        const answer = host.executeCommandAnswer && host.executeCommandAnswer(command, args);
        if (answer) {
          return answer;
        }
        const scripted = host.executeCommandErrors.get(command);
        return scripted ? Promise.reject(scripted) : Promise.resolve();
      },
    },
    window: {
      get terminals() {
        return host.liveTerminals;
      },
      createOutputChannel(name) {
        const channel = createOutputChannel(name);
        host.outputChannels.push(channel);
        return channel;
      },
      createTerminal(options) {
        const scripted = host.nextProcessId;
        host.nextProcessId = undefined;
        const terminal = createTerminal(options, host.nextTerminalPid++, scripted);
        host.terminals.push(terminal);
        // The host announces every terminal, "either through the createTerminal API or
        // commands" (@types/vscode onDidOpenTerminal), so a panel this extension opens
        // reaches the open handlers exactly as the operator's own shell does.
        host.openTerminal(terminal);
        if (host.onCreateTerminal) {
          host.onCreateTerminal();
        }
        return terminal;
      },
      onDidOpenTerminal(handler) {
        return subscribe(host.terminalOpenHandlers, handler);
      },
      onDidCloseTerminal(handler) {
        return subscribe(host.terminalCloseHandlers, handler);
      },
      createStatusBarItem(alignment, priority) {
        const item = createStatusBarItem(alignment, priority);
        host.statusBarItems.push(item);
        return item;
      },
      showWarningMessage(message, ...rest) {
        const options = rest[0];
        if (typeof options === 'object' && options.modal === true) {
          host.modals.push({ message, detail: options.detail, buttons: rest.slice(1) });
          return answer(host.modalResponses);
        }
        host.notifications.push({ message, buttons: rest.slice() });
        return answer(host.notificationResponses);
      },
      showErrorMessage(message, ...items) {
        host.errorMessages.push({ message, buttons: items });
        return answer(host.errorResponses);
      },
      showTextDocument(document) {
        host.shownDocuments.push(document);
        return Promise.resolve();
      },
    },
    workspace: {
      get workspaceFolders() {
        return host.workspaceFolders;
      },
      get workspaceFile() {
        return host.workspaceFile;
      },
      openTextDocument(target) {
        host.openedDocuments.push(target);
        return Promise.resolve({ path: target });
      },
    },
  };

  return { vscode, host };
}

// The ExtensionContext activate() is handed. `injectionError` makes
// environmentVariableCollection.replace throw, which is the window-id failure mode
// extension.ts fails open on.
export function createContext(options?: FakeContextOptions): FakeExtensionContext {
  const collection: FakeEnvironmentVariableCollection = {
    persistent: true,
    replaced: [],
    replace(name, value) {
      if (options && options.injectionError) {
        throw options.injectionError;
      }
      collection.replaced.push({ name, value });
    },
  };
  return { subscriptions: [], environmentVariableCollection: collection };
}
