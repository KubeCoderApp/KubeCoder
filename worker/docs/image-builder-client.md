# `kaniko`: the image builder's client

The dev container's build command, reached by the `kaniko` argv[0] basename the way `cexec` is
reached by its own (D125). It is the same binary as [`kanikod`](image-builder-daemon.md), off the
same ImageVolume in the same pod, which is why there is nothing to version-negotiate between them
([exec-socket.md](exec-socket.md)). What the capability is for and how it is switched on is
[image-builder.md](../../docs/platform/image-builder.md).

## The flag split

`kaniko` interprets three flags and passes everything else through byte-identical, in order:

| | |
| --- | --- |
| Owned | `--context`/`-c` (which directory to tar), `--dockerfile`/`-f` (normalised to context-relative), `--timeout` (the queue wait, in seconds; `0` waits forever) |
| Refused | the executor's whole output-file family, deprecated aliases included: `--tar-path`, `--tarPath`, `--digest-file`, `--image-name-with-digest-file`, `--image-name-tag-with-digest-file`, `--oci-layout-path` |
| Its own | `-h`/`--help` — printing the executor's help would cost a queue slot and a whole streamed context |

Each is read in every form pflag accepts (`--x v`, `--x=v`, `-s v`, `-s=v`, `-sv`), because the
daemon reads them all and a form the client missed would tar a directory the build does not read.
`--context` does not ride along at all: the only context is the stream.

**Dockerfile resolution is kaniko's own order**, applied here while the tree still exists: the
literal path against the process working directory first, then against the context root, and the
result must be *inside* the context. Its existence is the **client's** check, before the dial — the
daemon cannot stat one, because the executor unpacks the context itself after the daemon has already
spawned it.

## Queue wait, then stream

Three orderings in the client are load-bearing:

- **The queue slot is taken before any context work.** The started reply is a queue wait, so tarring
  after it means a build that never got a slot did no work and its timeout error arrives before any
  transfer noise. The transfer report's clock starts there too — a build that waited two minutes must
  not report a two-minute send.
- **The client's copy of the pipe's read end is closed the moment the build is running.** Otherwise
  the pipe never widows when a build dies early and the packer blocks forever on a full buffer
  instead of getting `EPIPE`.
- **`EPIPE` is not an error of the client's.** It means the build ended before the context finished
  crossing, so the build's own exit status is the answer and the closing transfer line — a *success*
  line — is not printed.

Everything the client itself writes goes to **stderr**, as does the daemon's one line about
[what a build left running](image-builder-daemon.md#ending-what-a-build-left-running-d313), so a
caller redirecting stdout gets only what the executor wrote. The client's own part includes the two-line transfer report, whose closing line lands whenever the
stream finishes — after the executor has started, so it may interleave with its logging. That is
inherent to descriptor pass-through (the kernel moves those bytes; nothing relays them) and is
deliberately not papered over with buffering.

## The three designed failures

Three start failures have designed messages, because each is a thing an agent has to act on without
reading any code:

- **No socket variable in the environment** ⇒ this environment's pod was composed with no image
  builder. Presence is never inferred from a stat. The message states **no cause**: the variable is
  projected at compose time, so its absence says nothing about whether the manifest asked — a pod
  composed before the key was turned on lacks it too. What it names instead is the one action
  correct under every cause — check `.kubecoder/config.yaml` for `imageBuilder: true`, then
  `kc env restart` — and, for the case a restart cannot fix, `kc status`, which prints the
  controller's warning that this deployment has no image builder
  ([issues-channel.md](../../controller/docs/state/issues-channel.md)).
- **`ECONNREFUSED` or a missing socket file** ⇒ the builder is starting or restarting; retry. The
  socket file lives in an `emptyDir` that outlives the container, so a restart leaves it behind.
- **The queue deadline expiring** ⇒ another build is in progress, and the wait extends with
  `--timeout <seconds>`. That message is the entire mechanism by which an agent understands it must
  change tack.

Exit codes are `cexec`'s taxonomy ([cli-exit-codes.md](cli-exit-codes.md)): 1 when the builder could
not start the executor, 125 for a transport failure, 255 for the client's own setup and usage errors
(a refused flag, the three failures above, a context that could not be sent), else the executor's own
code or 128+N when a signal killed it.

## Packing the context

`internal/buildctx` walks the context directory and writes the gzipped tar to a writer, counting
bytes on both sides of the gzip writer as it goes. Two of its rules are correctness rather than
policy:

- **Gzip is mandatory.** kaniko constructs `gzip.NewReader(os.Stdin)` directly for a stdin context, so
  a plain tar fails `gzip: invalid header` before a single entry is read. The level is `BestSpeed`:
  the "wire" is a pipe between two containers of one pod, so compressing harder is cost with nothing
  behind it.
- **The Dockerfile and the ignore file are always in the tar**, whatever the patterns say —
  implemented as appended negation patterns, the docker CLI's own trick, which also covers a
  Dockerfile living under an ignored directory. Everything the patterns drop is dropped only to move
  fewer bytes, so a disagreement between this matcher and kaniko's own can cost transfer size and
  never image contents.

Ignore discovery is kaniko's: `<dockerfile>.dockerignore` beside the dockerfile first and **whole**,
else the context-root `.dockerignore`, with no merge. Matching is `moby/patternmatcher`, the reference
implementation, so `!` negation, `**` and anchoring behave as authored.

The walk follows **no** symlink, its own root included — a context that is a symlink to a directory
is an error naming it rather than a silently empty tar — and modes, the executable bit, symlinks as
links and empty directories all survive the round trip. It runs as the dev-container user, so an
unreadable path fails naming that path rather than as a mid-stream mystery.

The reported size is the **uncompressed** byte count of the tar stream itself, headers and padding
included, with the compressed figure alongside. It is counted as the bytes go by rather than summed
from `st_size` up front: a streamed context has no size to announce, and a size sum is not the number
of bytes that cross. Uncompressed is the headline because it is the quantity a better `.dockerignore`
shrinks.
