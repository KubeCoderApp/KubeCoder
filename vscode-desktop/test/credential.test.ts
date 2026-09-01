import { test } from 'node:test';
import * as assert from 'node:assert';
import type { SecretStorage } from 'vscode';
import { createContext, createHost } from './support/fake-vscode';
import type { FakeHost, FakeSecretStorage } from './support/fake-vscode';
import {
  CREDENTIAL_SECRET_KEY,
  credentialState,
  deleteCredential,
  readCredential,
  refusedByOutcome,
  trimCredential,
  writeCredential,
} from '../lib/credential';

// A fabricated credential, never a real one. It is a sentinel too: nothing outside secret
// storage is allowed to carry this string.
const CREDENTIAL = 'fixture-client-credential';

// The recorder's secret storage carries the three members this module uses and no `onDidChange`,
// so it can never be assignable to the platform type. The assertion is admitted here, at the call
// site, rather than by widening the module's own signature to something a host would not satisfy.
function asSecretStorage(fake: FakeSecretStorage): SecretStorage {
  return fake as unknown as SecretStorage;
}

function storageOver(seed?: Record<string, string>): { host: FakeHost; secrets: SecretStorage } {
  const host = createHost({ secrets: seed });
  return { host, secrets: asSecretStorage(createContext(host).secrets) };
}

test('a machine with nothing stored holds no credential', async () => {
  const { secrets } = storageOver();
  assert.strictEqual(await readCredential(secrets), undefined);
});

// The key is the whole of where the credential lives (R33): one entry in the window's secret
// storage, written and read under the same name.
test('the credential round-trips through secret storage under its own key', async () => {
  const { host, secrets } = storageOver();

  await writeCredential(secrets, CREDENTIAL);

  assert.deepStrictEqual([...host.secrets.keys()], [CREDENTIAL_SECRET_KEY]);
  assert.strictEqual(host.secrets.get(CREDENTIAL_SECRET_KEY), CREDENTIAL);
  assert.strictEqual(await readCredential(secrets), CREDENTIAL);
});

test('clearing removes the entry rather than blanking it', async () => {
  const { host, secrets } = storageOver({ [CREDENTIAL_SECRET_KEY]: CREDENTIAL });

  await deleteCredential(secrets);

  assert.deepStrictEqual([...host.secrets.keys()], []);
  assert.strictEqual(await readCredential(secrets), undefined);
});

// The paste path. A credential copied out of a terminal or a chat message arrives with
// surrounding whitespace, and a bearer header must not carry it.
test('an entered credential is taken as trimmed, and blank entries are nothing at all', () => {
  assert.strictEqual(trimCredential('  ' + CREDENTIAL + '\n'), CREDENTIAL);
  assert.strictEqual(trimCredential(CREDENTIAL), CREDENTIAL);
  assert.strictEqual(trimCredential(''), undefined);
  assert.strictEqual(trimCredential('   \n\t'), undefined);
  // What a dismissed input box answers.
  assert.strictEqual(trimCredential(undefined), undefined);
});

// The states the panel renders, and the one that cannot exist: `refused` says the controller
// turned a credential down, so it is meaningless without one held. A read that never answered
// outranks both, because it is what would have said which of them applies.
test('the panel state follows what is held and whether it was refused', () => {
  assert.strictEqual(credentialState(undefined, false, false), 'none');
  assert.strictEqual(credentialState(undefined, true, false), 'none');
  assert.strictEqual(credentialState(CREDENTIAL, false, false), 'ready');
  assert.strictEqual(credentialState(CREDENTIAL, true, false), 'refused');
  assert.strictEqual(credentialState(undefined, false, true), 'unreadable');
  assert.strictEqual(credentialState(CREDENTIAL, true, true), 'unreadable');
});

// Which answers judge the credential. The load-bearing case is the last pair: a controller that
// could not be reached judged nothing, so a credential it had already refused stays refused and
// one it had accepted stays accepted. Reading a transport failure as acceptance would clear the
// first-run state on every dropped connection.
test('only an answer that arrived judges the credential', () => {
  assert.strictEqual(refusedByOutcome(false, { outcome: 'unauthenticated' }), true);
  assert.strictEqual(refusedByOutcome(true, { outcome: 'ok', body: {} }), false);
  assert.strictEqual(
    refusedByOutcome(true, {
      outcome: 'problem',
      status: 409,
      type: 'conflict',
      problem: { type: 'conflict', title: 'Conflict', status: 409 },
    }),
    false
  );
  assert.strictEqual(refusedByOutcome(true, { outcome: 'failed', reason: 'request error' }), true);
  assert.strictEqual(refusedByOutcome(false, { outcome: 'failed', reason: 'request error' }), false);
});
