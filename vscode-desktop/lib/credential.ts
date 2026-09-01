// The one credential this extension holds, and where it lives: VS Code's SecretStorage and
// nowhere else (R33) — not a setting, not a file, not a module-scope cache that outlives the
// window. Every read and write of it goes through here.
//
// The credential is OPAQUE (D224): nothing here parses it, splits it or reads a client name out
// of it. The controller resolves a presented credential to its own record and the name lives in
// that record, so this side holds a string it can only present.
//
// `vscode`-free, like everything else under lib/: SecretStorage crosses as a type-only import,
// which erases from the emit, and the value is the caller's — so these run under `node --test`
// against a plain object.

import type { SecretStorage } from 'vscode';
import type { ControllerOutcome } from './controller';

// The SecretStorage key. Storage is per-extension, so the prefix buys no isolation — it makes
// the key legible in a secrets dump beside another extension's.
export const CREDENTIAL_SECRET_KEY = 'kubecoderDesktop.controllerCredential';

// What the panel says about the credential, published on the context key the welcome contents
// are gated on (lib/views.ts):
//
//   none        no credential is held — the first-run state (R12)
//   refused     a credential is held and the controller answered 401 to it
//   ready       a credential is held and nothing has refused it
//   unreadable  secret storage refused the read, so what this machine holds is unknown
//
// `refused` is a state rather than a toast: a credential the controller turns down returns
// the view to its first-run surface, which says so and offers the same way back in. `unreadable`
// is that same shape at the other end — a keychain that rejects activation's read leaves a window
// which can say so, rather than one that says nothing for as long as it is open.
export type CredentialState = 'none' | 'refused' | 'ready' | 'unreadable';

// A read that never answered outranks what is held, because that read is what would have said:
// a window in `unreadable` knows of no credential to be ready or refused with.
export function credentialState(
  credential: string | undefined,
  refused: boolean,
  unreadable: boolean
): CredentialState {
  if (unreadable) {
    return 'unreadable';
  }
  if (credential === undefined) {
    return 'none';
  }
  return refused ? 'refused' : 'ready';
}

// What a controller answer says about the credential that was presented with it.
//
// A transport failure says nothing: the request never reached a controller, so nothing judged the
// credential and the state it was in stands. Every answer that DID arrive judged it — a 401
// refused it, and any other status means the bearer was resolved to a client before the route
// answered.
export function refusedByOutcome(refused: boolean, outcome: ControllerOutcome<unknown>): boolean {
  if (outcome.outcome === 'failed') {
    return refused;
  }
  return outcome.outcome === 'unauthenticated';
}

// The credential this machine holds, or undefined when it holds none.
export async function readCredential(secrets: SecretStorage): Promise<string | undefined> {
  return await secrets.get(CREDENTIAL_SECRET_KEY);
}

export async function writeCredential(secrets: SecretStorage, credential: string): Promise<void> {
  await secrets.store(CREDENTIAL_SECRET_KEY, credential);
}

export async function deleteCredential(secrets: SecretStorage): Promise<void> {
  await secrets.delete(CREDENTIAL_SECRET_KEY);
}

// What a typed or pasted answer amounts to: the credential, or nothing at all. A dismissed
// input box answers undefined and an empty one answers '', and both mean the same thing here.
// The trim is the paste path — a credential copied out of a terminal or a chat message carries
// surrounding whitespace, and a bearer header must not.
export function trimCredential(entered: string | undefined): string | undefined {
  if (entered === undefined) {
    return undefined;
  }
  const trimmed = entered.trim();
  return trimmed === '' ? undefined : trimmed;
}
