// The SSE wire format, parsed and nothing else: chunks in, complete frames out. No I/O, no
// reconnect policy and no reading of what a frame MEANS — those are lib/controller.ts's and
// lib/stream.ts's.
//
// The controller's fleet stream names each frame's kind in its `event:` field and carries one
// line of compact JSON in `data:` (api/controller-api.md, `GET /stream`), so both fields cross
// this boundary — unlike the in-pod extension's reader (vscode-extension/lib/events.ts), which
// consumes single-kind channels and drops the field.
//
// A `:`-prefixed line is the controller's 20s keepalive: ignored, and a stream carrying nothing
// else is healthy rather than dropped. `id:` is ignored — the state channel sets none, and the
// notification channel's cursor is the controller's, keyed by client principal, never the
// client's own.
//
// A frame the connection cut in half is never dispatched: dispatch is the blank line's, so an
// event whose terminator never arrived is dropped with the connection. Nothing resends it — the
// reconnect opens with no snapshot and the client's own fetch is what recovers the state.

export interface SseFrame {
  event: string;
  data: string;
}

// createSseReader returns the `push` half of a per-connection parser: feed it decoded chunks in
// arrival order and it calls `onFrame` once per complete frame. The line buffer is the reader's
// own, so a frame split across TCP chunks is reassembled and a new connection takes a new reader.
export function createSseReader(onFrame: (frame: SseFrame) => void): (chunk: string) => void {
  let buffer = '';
  let event = '';
  let data: string[] = [];

  // A frame needs both halves: the controller sets `event:` on every frame it writes, so an
  // event-less or data-less block is a garbled stream and carries nothing to act on.
  function dispatch(): void {
    if (event !== '' && data.length > 0) {
      onFrame({ event, data: data.join('\n') });
    }
    event = '';
    data = [];
  }

  function handleLine(rawLine: string): void {
    // Strip a trailing CR so a CRLF-framed stream parses identically to an LF one.
    const line = rawLine.endsWith('\r') ? rawLine.slice(0, -1) : rawLine;
    if (line.length === 0) {
      dispatch();
      return;
    }
    if (line.startsWith(':')) {
      return;
    }
    const colon = line.indexOf(':');
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? '' : line.slice(colon + 1);
    if (value.startsWith(' ')) {
      value = value.slice(1);
    }
    if (field === 'event') {
      event = value;
    } else if (field === 'data') {
      data.push(value);
    }
  }

  return function push(chunk: string): void {
    buffer += chunk;
    let index = buffer.indexOf('\n');
    while (index !== -1) {
      const line = buffer.slice(0, index);
      buffer = buffer.slice(index + 1);
      handleLine(line);
      index = buffer.indexOf('\n');
    }
  };
}
