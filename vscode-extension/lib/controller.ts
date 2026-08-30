// vscode-free client for the controller's REST surface ① — the only surface this
// extension dials besides the worker's loopback port. Two calls and one stream, all
// scoped to this pod's OWN environment, which is the only env a per-env self-action
// token authorises (D102):
//
//   POST {KUBECODER_CONTROLLER_URL}/environments/{envId}/restart  -> 202 + Environment
//   POST {KUBECODER_CONTROLLER_URL}/environments/{envId}/stop     -> 200/202 + Environment
//   GET  {KUBECODER_CONTROLLER_URL}/environments/{envId}/state    -> the pushed state (SSE)
//
// The stream is opened here and READ elsewhere: openEnvStateRequest builds its request
// and hands it to lib/events.ts, which owns the response, the reconnect and the
// teardown. Nothing in this extension reads the env's state any other way (slice 164).
//
// Node's built-in http/https modules only — no global fetch assumption, no runtime
// dependency. The token rides as a bearer header and its value is never logged,
// echoed or returned in a report.
//
// Every call RESOLVES (it never rejects) to one of three shapes, so a caller can tell
// a decoded body, a controller answer and a transport failure apart:
//
//   { outcome: 'ok',      body }                    2xx, JSON-decoded, verbatim
//   { outcome: 'problem', status, type, problem }   an RFC 9457 problem+json answer
//   { outcome: 'failed',  reason }                  a named transport/decode cause
//
// The problem shape hands back the stable `type` slug and the whole document with its
// extension members, and decides nothing about what they mean: the caller
// discriminates on the slug, never on the status code, since several of the
// controller's slugs are 409s.
//
// This is NOT one of the quiet-failure layers (docs/code-style.md): nothing here
// logs, and every failure is returned as a named cause for the caller to surface.

import * as http from 'node:http';
import * as https from 'node:https';

import type { Environment, Problem } from '../contracts/contracts';

// The three values a call needs, all injected onto this pod's dev container by one
// controller-side composition step and inherited by the extension host — so a pod
// missing any of them is broken or outdated rather than in a state to retry.
const ENV_ID_ENV_VAR = 'KUBECODER_ENVIRONMENT_ID';
const CONTROLLER_URL_ENV_VAR = 'KUBECODER_CONTROLLER_URL';
const ENV_TOKEN_ENV_VAR = 'KUBECODER_ENV_TOKEN';

// `kc`'s controller client applies one 10s timeout to every verb, the lifecycle ones
// included.
const DEFAULT_TIMEOUT_MS = 10000;

// What a call needs to reach surface ① as this pod: an origin, this env's id, and the
// per-env self-action token. Not a wire shape — it is the pod's environment, projected.
export interface ControllerConfig {
  envId: string;
  baseUrl: string;
  token: string;
}

export interface ControllerConfigured {
  outcome: 'ok';
  config: ControllerConfig;
}

export interface ControllerUnconfigured {
  outcome: 'unconfigured';
  missing: string[];
  reason: string;
}

export type ControllerConfigRead = ControllerConfigured | ControllerUnconfigured;

// The three call shapes. `body` and `problem` are REQUIRED members, which is what
// keeps this union and ControllerConfigRead — which share the `ok` member name and
// nothing else — from being assignable to one another.
export interface ControllerOk {
  outcome: 'ok';
  body: Environment;
}

// A problem+json body as the decoder leaves it, not as the controller promises it:
// decodeResponse verifies only that `type` is a string, so `type` is the one member a
// consumer may read unguarded — title, status and detail are whatever the wire carried.
export type DecodedProblem = Pick<Problem, 'type'> &
  Partial<Pick<Problem, 'title' | 'status' | 'detail'>>;

export interface ControllerProblem {
  outcome: 'problem';
  status: number;
  type: string;
  problem: DecodedProblem;
}

export interface ControllerFailed {
  outcome: 'failed';
  reason: string;
}

export type ControllerOutcome = ControllerOk | ControllerProblem | ControllerFailed;

// The non-ok outcomes, which is what a caller rendering a failure cause is handed.
export type ControllerRefusal = ControllerProblem | ControllerFailed;

export interface ControllerCallOptions {
  timeoutMs?: number;
}

function isPresent(value: string | undefined): value is string {
  return typeof value === 'string' && value.trim() !== '';
}

// readControllerConfig projects a process environment (pass process.env) into the
// three values a call needs, or reports which of them this pod is missing. A missing
// or blank variable is not a request failure — it is a state in which no request can
// be made. The report names each absent variable and never its value, following the
// precondition check `kc`'s controller-facing verbs share.
export function readControllerConfig(env: NodeJS.ProcessEnv): ControllerConfigRead {
  const envId = env[ENV_ID_ENV_VAR];
  const baseUrl = env[CONTROLLER_URL_ENV_VAR];
  const token = env[ENV_TOKEN_ENV_VAR];

  if (!isPresent(envId) || !isPresent(baseUrl) || !isPresent(token)) {
    const missing: string[] = [];
    if (!isPresent(envId)) {
      missing.push(ENV_ID_ENV_VAR);
    }
    if (!isPresent(baseUrl)) {
      missing.push(CONTROLLER_URL_ENV_VAR);
    }
    if (!isPresent(token)) {
      missing.push(ENV_TOKEN_ENV_VAR);
    }
    return {
      outcome: 'unconfigured',
      missing,
      reason:
        'the controller is not configured for this pod: ' +
        missing.join(', ') +
        ' unset (broken or outdated pod)',
    };
  }
  return { outcome: 'ok', config: { envId, baseUrl, token } };
}

// Turn a status + raw body into one of the three outcomes. A non-2xx is a problem
// only when it decodes to a document carrying a `type` slug — that slug is what the
// caller branches on, so a non-2xx without one is a failure, not a problem the caller
// could discriminate.
//
// The two shape checks are the parse boundary: a decoded body is whatever the socket
// delivered, so the declared wire types below are reached only past them.
function decodeResponse(status: number, text: string): ControllerOutcome {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return { outcome: 'failed', reason: 'HTTP ' + status + ' with an undecodable body' };
  }
  if (status >= 200 && status < 300) {
    if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
      return { outcome: 'failed', reason: 'HTTP ' + status + ' with a non-object body' };
    }
    return { outcome: 'ok', body: parsed as Environment };
  }
  const type =
    typeof parsed === 'object' && parsed !== null ? (parsed as DecodedProblem).type : undefined;
  if (typeof type !== 'string') {
    return { outcome: 'failed', reason: 'HTTP ' + status + ' with no problem type' };
  }
  return { outcome: 'problem', status, type, problem: parsed as DecodedProblem };
}

function failureReason(err: unknown): string {
  return 'request error: ' + String(err instanceof Error && err.message ? err.message : err);
}

// Build the ClientRequest. Node parses the origin, checks the scheme against the
// module dialling it and validates every header value here, and THROWS on any of
// them — so this is the one part of a call that can fail synchronously.
function openRequest(
  config: ControllerConfig,
  method: string,
  path: string,
  bodyText: string | null,
  accept = 'application/json'
): http.ClientRequest {
  // The base URL is used VERBATIM — no trailing-slash normalisation, no scheme
  // inference, no rewriting: it is a full origin carrying its scheme, validated at
  // controller startup and never mutated, and `kc` concatenates it to a path raw.
  // The scheme picks the transport.
  const target = new URL(config.baseUrl + path);

  const headers: http.OutgoingHttpHeaders = {
    accept,
    // The per-env self-action token, presented as a bearer exactly as `kc` does.
    authorization: 'Bearer ' + config.token,
  };
  if (bodyText !== null) {
    headers['content-type'] = 'application/json';
    headers['content-length'] = Buffer.byteLength(bodyText);
  }
  return target.protocol === 'https:'
    ? https.request(target, { method, headers })
    : http.request(target, { method, headers });
}

// One request against surface ①. The promise settles exactly once: a single-settle
// guard makes any second event (e.g. the late 'error' emitted by the timeout-driven
// socket destroy) a harmless no-op, and on every terminal path the listeners are
// removed and the socket destroyed so no late callback runs and `node --test` exits
// cleanly.
function sendRequest(
  config: ControllerConfig,
  method: string,
  path: string,
  payload: unknown,
  options?: ControllerCallOptions
): Promise<ControllerOutcome> {
  const timeoutMs =
    options && typeof options.timeoutMs === 'number' ? options.timeoutMs : DEFAULT_TIMEOUT_MS;
  const bodyText = payload === null ? null : JSON.stringify(payload);

  // Catching the construction throw is what makes the never-rejects contract above
  // hold: past this point the executor registers listeners, writes the body and ends
  // the request, and it binds no `reject`.
  let req: http.ClientRequest;
  try {
    req = openRequest(config, method, path, bodyText);
  } catch (err) {
    return Promise.resolve({ outcome: 'failed', reason: failureReason(err) });
  }

  return new Promise((resolve) => {
    let settled = false;

    // The 'error' listener stays attached deliberately: destroying the request can
    // emit a late 'error', and an http.ClientRequest with no 'error' listener throws
    // it as an unhandled exception. The single-settle guard makes it a no-op.
    function cleanup(): void {
      req.removeListener('response', onResponse);
      req.removeListener('timeout', onTimeout);
      req.destroy();
    }

    function settle(value: ControllerOutcome): void {
      if (settled) {
        return;
      }
      settled = true;
      cleanup();
      resolve(value);
    }

    function onResponse(res: http.IncomingMessage): void {
      // `statusCode` is optional on IncomingMessage because the same class carries
      // server-side requests; Node has always set it by the time a client request
      // emits 'response'.
      const status = res.statusCode as number;
      res.setEncoding('utf8');
      let text = '';
      res.on('data', (chunk: string) => {
        text += chunk;
      });
      res.on('end', () => {
        settle(decodeResponse(status, text));
      });
      res.on('error', () => {
        settle({ outcome: 'failed', reason: 'response stream error' });
      });
    }

    function onError(err: unknown): void {
      settle({ outcome: 'failed', reason: failureReason(err) });
    }

    function onTimeout(): void {
      settle({ outcome: 'failed', reason: 'timeout after ' + timeoutMs + 'ms' });
    }

    req.on('response', onResponse);
    req.on('error', onError);
    req.setTimeout(timeoutMs, onTimeout);

    if (bodyText !== null) {
      req.write(bodyText);
    }
    req.end();
  });
}

// The two lifecycle verbs, both REQUEST-LESS POSTs: the verb is the whole request, so
// neither carries a body and there is no parameter to get wrong. A restart answers 202
// + the Environment; a stop answers 202, or 200 when the env was already stopped —
// both are `ok` here, and neither body is read by this extension.
//
// A restart validates before it mutates, so its refusals reach the caller with the pod
// still running: `validation-error` (422) carries the composition error in the
// problem's `title` and `detail`, `secret-catalog-unavailable` (503) and the two 409s
// (`conflict`, `admission-blocked`) their own.
export function requestRestart(
  config: ControllerConfig,
  options?: ControllerCallOptions
): Promise<ControllerOutcome> {
  return sendRequest(config, 'POST', '/environments/' + config.envId + '/restart', null, options);
}

export function requestStop(
  config: ControllerConfig,
  options?: ControllerCallOptions
): Promise<ControllerOutcome> {
  return sendRequest(config, 'POST', '/environments/' + config.envId + '/stop', null, options);
}

// The pushed-state stream's request, OPENED rather than sent: what belongs here is what
// makes it a surface-① call — the origin used verbatim, the scheme picking the
// transport, and the bearer whose value is never logged — while the response, the
// reconnect and the teardown belong to the SSE reader that is handed this.
//
// No timeout is set, because an idle stream is a healthy one: the controller's
// `: keepalive` comment lines are what keep it inside the ingress read timeout. Unlike
// the calls above this THROWS whatever openRequest throws, and its caller retries.
export function openEnvStateRequest(config: ControllerConfig): http.ClientRequest {
  return openRequest(
    config,
    'GET',
    '/environments/' + config.envId + '/state',
    null,
    'text/event-stream'
  );
}
