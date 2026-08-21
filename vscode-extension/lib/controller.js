'use strict';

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
// and hands it to lib/events.js, which owns the response, the reconnect and the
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

const http = require('node:http');
const https = require('node:https');

// The three values a call needs, all injected onto this pod's dev container by one
// controller-side composition step and inherited by the extension host — so a pod
// missing any of them is broken or outdated rather than in a state to retry.
const ENV_ID_ENV_VAR = 'KUBECODER_ENVIRONMENT_ID';
const CONTROLLER_URL_ENV_VAR = 'KUBECODER_CONTROLLER_URL';
const ENV_TOKEN_ENV_VAR = 'KUBECODER_ENV_TOKEN';

// `kc`'s controller client applies one 10s timeout to every verb, the lifecycle ones
// included.
const DEFAULT_TIMEOUT_MS = 10000;

function isBlank(value) {
  return typeof value !== 'string' || value.trim() === '';
}

// readControllerConfig projects a process environment (pass process.env) into the
// three values a call needs, or reports which of them this pod is missing. A missing
// or blank variable is not a request failure — it is a state in which no request can
// be made. The report names each absent variable and never its value, following the
// precondition check `kc`'s controller-facing verbs share.
function readControllerConfig(env) {
  const missing = [];
  if (isBlank(env[ENV_ID_ENV_VAR])) {
    missing.push(ENV_ID_ENV_VAR);
  }
  if (isBlank(env[CONTROLLER_URL_ENV_VAR])) {
    missing.push(CONTROLLER_URL_ENV_VAR);
  }
  if (isBlank(env[ENV_TOKEN_ENV_VAR])) {
    missing.push(ENV_TOKEN_ENV_VAR);
  }
  if (missing.length > 0) {
    return {
      outcome: 'unconfigured',
      missing,
      reason:
        'the controller is not configured for this pod: ' +
        missing.join(', ') +
        ' unset (broken or outdated pod)',
    };
  }
  return {
    outcome: 'ok',
    config: {
      envId: env[ENV_ID_ENV_VAR],
      baseUrl: env[CONTROLLER_URL_ENV_VAR],
      token: env[ENV_TOKEN_ENV_VAR],
    },
  };
}

// Turn a status + raw body into one of the three outcomes. A non-2xx is a problem
// only when it decodes to a document carrying a `type` slug — that slug is what the
// caller branches on, so a non-2xx without one is a failure, not a problem the caller
// could discriminate.
function decodeResponse(status, text) {
  let parsed;
  try {
    parsed = JSON.parse(text);
  } catch (err) {
    return { outcome: 'failed', reason: 'HTTP ' + status + ' with an undecodable body' };
  }
  if (status >= 200 && status < 300) {
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return { outcome: 'failed', reason: 'HTTP ' + status + ' with a non-object body' };
    }
    return { outcome: 'ok', body: parsed };
  }
  if (!parsed || typeof parsed.type !== 'string') {
    return { outcome: 'failed', reason: 'HTTP ' + status + ' with no problem type' };
  }
  return { outcome: 'problem', status, type: parsed.type, problem: parsed };
}

function failureReason(err) {
  return 'request error: ' + (err && err.message ? err.message : err);
}

// Build the ClientRequest. Node parses the origin, checks the scheme against the
// module dialling it and validates every header value here, and THROWS on any of
// them — so this is the one part of a call that can fail synchronously.
function openRequest(config, method, path, bodyText, accept = 'application/json') {
  // The base URL is used VERBATIM — no trailing-slash normalisation, no scheme
  // inference, no rewriting: it is a full origin carrying its scheme, validated at
  // controller startup and never mutated, and `kc` concatenates it to a path raw.
  // The scheme picks the transport.
  const target = new URL(config.baseUrl + path);
  const transport = target.protocol === 'https:' ? https : http;

  const headers = {
    accept,
    // The per-env self-action token, presented as a bearer exactly as `kc` does.
    authorization: 'Bearer ' + config.token,
  };
  if (bodyText !== null) {
    headers['content-type'] = 'application/json';
    headers['content-length'] = Buffer.byteLength(bodyText);
  }
  return transport.request(target, { method, headers });
}

// One request against surface ①. The promise settles exactly once: a single-settle
// guard makes any second event (e.g. the late 'error' emitted by the timeout-driven
// socket destroy) a harmless no-op, and on every terminal path the listeners are
// removed and the socket destroyed so no late callback runs and `node --test` exits
// cleanly.
function sendRequest(config, method, path, payload, options) {
  const timeoutMs =
    options && typeof options.timeoutMs === 'number' ? options.timeoutMs : DEFAULT_TIMEOUT_MS;
  const bodyText = payload === null ? null : JSON.stringify(payload);

  // Catching the construction throw is what makes the never-rejects contract above
  // hold: past this point the executor registers listeners, writes the body and ends
  // the request, and it binds no `reject`.
  let req;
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
    function cleanup() {
      req.removeListener('response', onResponse);
      req.removeListener('timeout', onTimeout);
      req.destroy();
    }

    function settle(value) {
      if (settled) {
        return;
      }
      settled = true;
      cleanup();
      resolve(value);
    }

    function onResponse(res) {
      res.setEncoding('utf8');
      let text = '';
      res.on('data', (chunk) => {
        text += chunk;
      });
      res.on('end', () => {
        settle(decodeResponse(res.statusCode, text));
      });
      res.on('error', () => {
        settle({ outcome: 'failed', reason: 'response stream error' });
      });
    }

    function onError(err) {
      settle({ outcome: 'failed', reason: failureReason(err) });
    }

    function onTimeout() {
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
function requestRestart(config, options) {
  return sendRequest(config, 'POST', '/environments/' + config.envId + '/restart', null, options);
}

function requestStop(config, options) {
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
function openEnvStateRequest(config) {
  return openRequest(
    config,
    'GET',
    '/environments/' + config.envId + '/state',
    null,
    'text/event-stream'
  );
}

module.exports = {
  readControllerConfig,
  openEnvStateRequest,
  requestRestart,
  requestStop,
};
