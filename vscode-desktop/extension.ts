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
import { failureCause, listEnvironments, readControllerConfig } from './lib/controller';
import type {
  ControllerConfig,
  ControllerConfigRead,
  ControllerOutcome,
} from './lib/controller';

// A tree with no rows. Both contributed views are registered from activation: a view the
// manifest contributes and no provider ever registers against renders a loading spinner
// that never resolves.
class EmptyTree implements vscode.TreeDataProvider<never> {
  getChildren(): never[] {
    return [];
  }

  getTreeItem(element: never): vscode.TreeItem {
    return element;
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

  constructor(private readonly secrets: vscode.SecretStorage) {
    this.loaded = this.load();
  }

  // Reads the stored credential and publishes the state it implies.
  private async load(): Promise<void> {
    this.credential = await readCredential(this.secrets);
    await this.publish();
  }

  // Every controller call this extension makes goes through here, so the one answer that changes
  // what the panel shows — a 401 — is acted on in one place instead of at each call site. The
  // outcome is handed back untouched; what to say about it is the caller's.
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
    // is not the notification delivery v1 leaves out (R31). A refusal is not reported here: it is
    // the state the panel has just been put into.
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

  private async publish(): Promise<void> {
    await vscode.commands.executeCommand(
      'setContext',
      CREDENTIAL_STATE_CONTEXT_KEY,
      credentialState(this.credential, this.refused)
    );
  }
}

export function activate(context: vscode.ExtensionContext): void {
  for (const viewId of [ENVIRONMENTS_VIEW_ID, CAPACITY_VIEW_ID]) {
    context.subscriptions.push(
      vscode.window.createTreeView(viewId, { treeDataProvider: new EmptyTree() })
    );
  }

  // Constructing this starts the SecretStorage read: activation must neither block the host nor
  // throw, so the panel renders whatever the key says once the read lands, and the commands
  // registered below wait on it rather than racing it.
  const access = new ControllerAccess(context.secrets);
  context.subscriptions.push(
    vscode.commands.registerCommand(ENTER_CREDENTIAL_COMMAND_ID, () => access.enterCredential()),
    vscode.commands.registerCommand(CLEAR_CREDENTIAL_COMMAND_ID, () => access.clearCredential())
  );
}
