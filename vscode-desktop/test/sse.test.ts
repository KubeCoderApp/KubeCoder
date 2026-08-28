import { test } from 'node:test';
import * as assert from 'node:assert';
import { createSseReader } from '../lib/sse';
import type { SseFrame } from '../lib/sse';

// Feeds the reader one chunk per element and hands back everything it dispatched.
function read(chunks: string[]): SseFrame[] {
  const frames: SseFrame[] = [];
  const push = createSseReader((frame) => frames.push(frame));
  for (const chunk of chunks) {
    push(chunk);
  }
  return frames;
}

// The controller's own shape: the kind in `event:`, one line of compact JSON in `data:`, and the
// blank line that ends the frame. Both fields cross the boundary — the kind is what the fleet
// then branches on.
test('a frame carries its kind and its payload', () => {
  assert.deepStrictEqual(read(['event: state\ndata: {"envId":"env-a"}\n\n']), [
    { event: 'state', data: '{"envId":"env-a"}' },
  ]);
});

// TCP chunking is not frame boundaries: a frame split anywhere reassembles, and one chunk
// carrying several frames dispatches all of them in order.
test('frames reassemble across chunks and split within one', () => {
  assert.deepStrictEqual(
    read(['event: sta', 'te\ndata: {"envId":"a"}\n\nevent: gone\ndata: {"envId":"b"}\n\n']),
    [
      { event: 'state', data: '{"envId":"a"}' },
      { event: 'gone', data: '{"envId":"b"}' },
    ]
  );
});

// The 20s keepalive: a comment line is not a frame, and a stream carrying nothing else is a
// healthy idle one rather than a drop.
test('comment lines are not frames', () => {
  assert.deepStrictEqual(read([': keepalive\n\n: keepalive\n\n']), []);
});

// A CRLF-framed stream parses identically — the trailing CR is not part of the payload.
test('CRLF framing parses as LF framing does', () => {
  assert.deepStrictEqual(read(['event: state\r\ndata: {"envId":"a"}\r\n\r\n']), [
    { event: 'state', data: '{"envId":"a"}' },
  ]);
});

// Exactly one leading space is stripped from a field's value, per the SSE format, so a payload's
// own leading whitespace survives.
test('one leading space is stripped from a value, and no more', () => {
  assert.deepStrictEqual(read(['event: state\ndata:  {"envId":"a"}\n\n']), [
    { event: 'state', data: ' {"envId":"a"}' },
  ]);
});

// Several `data:` lines are one payload, joined with newlines — the format's rule, though the
// controller writes one line per frame.
test('multiple data lines are one payload', () => {
  assert.deepStrictEqual(read(['event: state\ndata: {\ndata: "envId":"a"}\n\n']), [
    { event: 'state', data: '{\n"envId":"a"}' },
  ]);
});

// Dispatch belongs to the blank line: a frame the connection cut in half is never delivered, and
// nothing resends it — the reconnect's own fetch is what recovers the state it carried.
test('a frame with no terminating blank line is never dispatched', () => {
  assert.deepStrictEqual(read(['event: state\ndata: {"envId":"a"}\n']), []);
});

// A block missing either half carries nothing to act on, and the reader recovers on the next one
// rather than folding it into the frame that follows.
test('a block with no kind, or no payload, is dropped', () => {
  assert.deepStrictEqual(
    read(['data: {"envId":"a"}\n\nevent: gone\n\nevent: state\ndata: {"envId":"b"}\n\n']),
    [{ event: 'state', data: '{"envId":"b"}' }]
  );
});

// `id:` is ignored: the state channel sets none and the notification channel's cursor is the
// controller's, so a client keeps no position. Any other field is ignored the same way.
test('id and unknown fields are ignored', () => {
  assert.deepStrictEqual(read(['id: 7\nretry: 1000\nevent: state\ndata: {"envId":"a"}\n\n']), [
    { event: 'state', data: '{"envId":"a"}' },
  ]);
});
