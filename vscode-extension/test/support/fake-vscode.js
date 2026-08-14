'use strict';

// The fake VS Code host the extension.js wiring harness drives the real `activate()`
// against (slice 131, R4). It is a RECORDER, not a simulator: every host call the
// extension makes is captured as plain data, and every value handed back is scripted
// by the test.
//
// That is the whole boundary, and it is the ruled one — WIRING. What a real terminal,
// shell or tmux attach then does belongs to the host and stays live-verification only
// (docs/live-verification.md): nothing recorded here is evidence about it. An
// assertion over `host.terminals` says what the extension ASKED the host for, never
// what the host did with it.

class ThemeIcon {
  constructor(id) {
    this.id = id;
  }
}

class ThemeColor {
  constructor(id) {
    this.id = id;
  }
}

// The task values the `kc project` entries construct (slice 131, R1). Same recorder
// boundary as everything else here: `host.executedTasks` says what the extension ASKED
// the host to run, never that a task terminal outlived its command.
class ShellExecution {
  constructor(commandLine, options) {
    this.commandLine = commandLine;
    this.options = options;
  }
}

class Task {
  constructor(definition, scope, name, source, execution, problemMatchers) {
    this.definition = definition;
    this.scope = scope;
    this.name = name;
    this.source = source;
    this.execution = execution;
    this.problemMatchers = problemMatchers;
    this.presentationOptions = undefined;
  }
}

const StatusBarAlignment = Object.freeze({ Left: 1, Right: 2 });

// The real API's numeric values, so a test asserting `Dedicated` is asserting the enum
// member the host would receive rather than a token of this file's invention.
const TaskScope = Object.freeze({ Global: 1, Workspace: 2 });
const TaskPanelKind = Object.freeze({ Shared: 1, Dedicated: 2, New: 3 });
const TaskRevealKind = Object.freeze({ Always: 1, Silent: 2, Never: 3 });

// One scripted answer off a queue. An exhausted queue answers `undefined`, which every
// dialog surface reads as a dismissal; an entry of the form { reject } makes the
// returned thenable REJECT instead — the host failure mode `followNotification` owns
// and the one an un-awaited chain in extension.js would otherwise leak.
function answer(queue) {
  const scripted = queue.length > 0 ? queue.shift() : undefined;
  if (scripted && typeof scripted === 'object' && 'reject' in scripted) {
    return Promise.reject(scripted.reject);
  }
  return Promise.resolve(scripted);
}

// Record one event subscription and hand back its disposable, the same shape as a
// command registration: a disposed entry stays in the list and stops being called.
function subscribe(registrations, handler) {
  const registration = {
    handler,
    disposed: false,
    dispose() {
      registration.disposed = true;
    },
  };
  registrations.push(registration);
  return registration;
}

function createOutputChannel(name) {
  const channel = {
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

function createTerminal(options, pid, processId) {
  // `Terminal.processId` is a Thenable in the real API, and for a session panel it is the
  // pid of the panel's own process — its tmux client. The host hands out ONE per panel,
  // settling once, so a test that wants the "no process yet" or "never answers" case
  // scripts it through host.nextProcessId before the panel exists rather than reassigning
  // it afterwards.
  const answer = processId === undefined ? Promise.resolve(pid) : processId;
  const terminal = {
    creationOptions: options,
    pid,
    // How many times the extension has read it. A reaction attached to a thenable that
    // never settles cannot be detached, so "once per panel" and not "once per heartbeat"
    // is what keeps the host's retained reactions bounded by the open panels.
    processIdReads: 0,
    // The `preserveFocus` argument of each show() call, in order. extension.js calls
    // show(!takeFocus), so `false` here is a panel that took focus.
    shown: [],
    sentText: [],
    disposed: false,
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
  Object.defineProperty(terminal, 'processId', {
    enumerable: true,
    get() {
      terminal.processIdReads++;
      return answer;
    },
  });
  return terminal;
}

function createStatusBarItem(alignment, priority) {
  const item = {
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
    show() {
      item.shown += 1;
    },
    hide() {},
    dispose() {
      item.disposed = true;
    },
  };
  let text;
  Object.defineProperty(item, 'text', {
    enumerable: true,
    get: () => text,
    set: (value) => {
      text = value;
      item.textHistory.push(value);
    },
  });
  return item;
}

function createFakeVscode() {
  const host = {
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
  };

  Object.defineProperties(host, {
    logLines: {
      get: () => (host.outputChannels[0] ? host.outputChannels[0].lines : []),
    },
    item: {
      get: () => host.statusBarItems[0] || null,
    },
    liveTerminals: {
      get: () => host.terminals.filter((terminal) => !terminal.disposed),
    },
  });

  // Invoke a registered command the way F1 would. A disposed registration is gone:
  // that is what makes "the handler is unreachable after teardown" assertable.
  host.runCommand = (id, ...args) => {
    const registration = host.commandRegistrations.find(
      (candidate) => candidate.id === id && !candidate.disposed
    );
    if (!registration) {
      throw new Error('no live command registration for ' + id);
    }
    return registration.handler(...args);
  };

  host.logMatching = (fragment) =>
    host.logLines.filter((line) => line.includes(fragment));

  function fire(registrations, terminal) {
    for (const registration of registrations) {
      if (!registration.disposed) {
        registration.handler(terminal);
      }
    }
  }

  // A terminal this extension did not create — the operator's own shell. It carries no
  // injected identity, which is what makes "only our own panels are claimed" assertable.
  host.addForeignTerminal = () => {
    const terminal = createTerminal({}, host.nextTerminalPid++);
    host.terminals.push(terminal);
    return terminal;
  };

  // Fire the host's terminal events. A closed terminal is marked disposed FIRST, so a
  // handler reading vscode.window.terminals sees the set the host would show it — the
  // closed panel already gone.
  host.openTerminal = (terminal) => fire(host.terminalOpenHandlers, terminal);
  host.closeTerminal = (terminal) => {
    terminal.disposed = true;
    fire(host.terminalCloseHandlers, terminal);
  };

  const vscode = {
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
        const registration = {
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
        if (rest.length > 0 && rest[0] && rest[0].modal === true) {
          host.modals.push({ message, detail: rest[0].detail, buttons: rest.slice(1) });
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
// extension.js fails open on.
function createContext(options) {
  const collection = {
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

module.exports = {
  createFakeVscode,
  createContext,
  TaskScope,
  TaskPanelKind,
  TaskRevealKind,
};
