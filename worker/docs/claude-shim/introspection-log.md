# The shim's introspection log

The shim writes a JSONL record for every decision it makes, so a check outside the process can see
what a launched or spawned `claude` was given and what it did with it. It is an **observation
channel**: losing a line must not change what the shim does.

`CLAUDE_SHIM_LOG` names the file. Unset means no log at all — the shim holds no file and every write
is a no-op, which is what an ordinary run outside a gate does. The file is opened once,
`O_APPEND|O_CREATE|O_WRONLY` at `0644`, and **each line goes out in a single write**, so two shim
processes sharing one log interleave whole lines rather than tearing them, and a reader on the other
end of a FIFO gets each record whole the instant it is written. A write that fails is reported on
stderr and the run carries on; only a log that cannot be *opened* ends the run, at 1.

## Every line

Seven fields are on every record:

| Field | Value |
| --- | --- |
| `ts` | RFC3339 with milliseconds, always `Z` — the stamp Claude Code writes in its own transcripts, so a log and a transcript sort together |
| `pid` | the shim process's own |
| `mode` | `interactive` or `headless` |
| `env_id` | `KUBECODER_ENVIRONMENT_ID`, so one log collecting several environments' runs splits per environment |
| `session_id` | the id `--resume` named, or the one this run minted |
| `cwd` | the run's launch directory |
| `event` | one of the five below |

## The events

| Event | Payload |
| --- | --- |
| `start` | `argv` in full, plus `env` — the recorded subset, each name only when it is set |
| `hook` | `hook_event`, `hook_source`, `hook_command`, `hook_status`, `hook_response` |
| `stdin` | `text`: the prompt, off the stream-json envelope in headless mode and off the typed line in interactive mode |
| `stdout` | `stream_type` and `stream_subtype` of the event just emitted (headless mode alone emits any) |
| `exit` | `status`: what the process returns |

The environment subset `start` records is `HOME`, `KUBECODER_SESSION_NAME`,
`KUBECODER_ENVIRONMENT_ID`, `CLAUDE_SHIM_LOG`, `CLAUDECODE` and `CLAUDE_CODE_CHILD_SESSION`. The
first is where the shim writes; the second is what the worker exports into the tmux session
environment around a launch, so its presence proves the launcher's in-band export arrived; the last
two are the nesting markers whose presence makes the real binary refuse a nested launch.

`start` is written **after** argv parsing but before the rejection is reported, so an argv the shim
refuses still leaves a `start` and an `exit` pair — with `mode` and `session_id` empty, because
neither was resolved. A run is therefore always bracketed in the log, whatever it exits with.
