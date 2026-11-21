#!/usr/bin/env bash
# Captures every golden in this directory from the real Claude Code binary, scrubs the identifiers
# to fixed synthetic values, and writes provenance.json. Re-capturing after a Claude Code bump is
# this one command plus a diff.
#
#   worker/internal/claudeshim/goldens/capture.sh [<scenario>...]
#
# Named scenarios (SCENARIOS below) are the only ones taken: every other golden and its provenance
# entry stay as committed. With no scenario named, every one is taken.
#
# It must run in a dev container that HAS the binary (the Go toolchain sidecar does not), and needs
# `claude` on PATH, a logged-in ~/.claude/.credentials.json, tmux and python3. The nested launches
# only work with the CLAUDECODE / CLAUDE_CODE_CHILD_SESSION nesting markers stripped from the child
# environment, which nestingUnset below does; `--model haiku` keeps the model turns cheap.
#
# Everything is captured into a throwaway HOME under CAPTURE_ROOT so the developer's own ~/.claude
# is never written to and so the paths the captures embed are fixed rather than machine-dependent.
# The credential copy that HOME needs is removed when the script exits, clean or not.
# The captured bodies are otherwise byte-verbatim: the scrub maps identifiers textually and drops
# nothing — fields and whole events no worker parser reads stay in. Its second rule is the redaction
# below, which blanks the machine- and account-specific payloads in place, keeping every record.
set -euo pipefail

GOLDENS_DIR="$(cd "$(dirname "$0")" && pwd)"
# Fixed, not overridable: the captures embed this path (cwd, transcript_path), so a re-capture only
# diffs where the binary's output actually changed. The script owns the tree and wipes it on start.
CAPTURE_ROOT=/tmp/claude-shim-capture
CAPTURE_HOME="$CAPTURE_ROOT/home"
CAPTURE_CWD="$CAPTURE_ROOT/work"
RAW="$CAPTURE_ROOT/raw"
TMUX_SOCKET=claude-shim-capture
TMUX_SESSION=claude-shim-capture

# buildArgv's fixed list (worker/internal/headless/process.go), which every headless scenario runs.
HEADLESS_ARGV=(--print --verbose --dangerously-skip-permissions --input-format stream-json
  --output-format stream-json --include-partial-messages)

# The refusal payload buildArgv passes as --settings on every headless turn
# (worker/internal/headless/process.go, crossSessionRefusalSettings).
REFUSAL_SETTINGS='{"crossSessionInbound":"refuse","permissions":{"deny":["ListAgents"]}}'

# nestingUnset are the variables the surrounding Claude Code session exports that make a nested
# launch refuse or misreport itself. CLAUDECODE and CLAUDE_CODE_CHILD_SESSION are the two that
# decide it; the rest are stripped so the capture reflects a fresh top-level session rather than
# this one, and ENABLE_CLAUDEAI_MCP_SERVERS so no remote MCP server is dialled during a turn.
# KUBECODER_SESSION_NAME is stripped because with it set the managed SessionStart hook re-points the
# calling session's worker registry entry at the capture's transcript (KC-230).
nestingUnset=(
  -u CLAUDECODE -u CLAUDE_CODE_CHILD_SESSION -u CLAUDE_CODE_SESSION_ID -u CLAUDE_CODE_ENTRYPOINT
  -u CLAUDE_CODE_AGENT -u CLAUDE_CODE_EXECPATH -u CLAUDE_CODE_MESSAGING_SOCKET
  -u CLAUDE_CODE_MESSAGING_TOKEN -u CLAUDE_PID -u CLAUDE_EFFORT -u ENABLE_CLAUDEAI_MCP_SERVERS
  -u KUBECODER_SESSION_NAME
)

log() { printf '== %s\n' "$*" >&2; }
die() { printf 'capture.sh: %s\n' "$*" >&2; exit 1; }

# One scenario per run of the binary that yields goldens, save `hooks`, which runs it twice.
SCENARIOS=(success error task task_midturn subagents task_moved task_absorbed wakeup nudge_taskstop
  nudge_waiting subagents_resumed message_absorbed message_late hooks pre_tool_use interactive)
SELECTED=("$@")
for scenario in "${SELECTED[@]}"; do
  [[ " ${SCENARIOS[*]} " == *" $scenario "* ]] || die "no scenario '$scenario'; one of: ${SCENARIOS[*]}"
done
wanted() {  # <scenario> — whether this run takes it
  [ "${#SELECTED[@]}" -eq 0 ] || [[ " ${SELECTED[*]} " == *" $1 "* ]]
}

command -v claude >/dev/null || die "no 'claude' on PATH — run this in a dev container, not the Go sidecar"
command -v tmux >/dev/null || die "no 'tmux' on PATH"
command -v python3 >/dev/null || die "no 'python3' on PATH"
[ -f "$HOME/.claude/.credentials.json" ] || die "no $HOME/.claude/.credentials.json — cannot drive the real binary"

CLAUDE_VERSION="$(claude --version)"
CLAUDE_BINARY="$(readlink -f "$(command -v claude)")"
log "claude $CLAUDE_VERSION at $CLAUDE_BINARY"

# ---------------------------------------------------------------- the throwaway home
rm -rf "$CAPTURE_ROOT"
mkdir -p "$CAPTURE_HOME/.claude" "$CAPTURE_CWD" "$RAW" "$CAPTURE_ROOT/hooks"
cp "$HOME/.claude/.credentials.json" "$CAPTURE_HOME/.claude/.credentials.json"
# On every exit, clean or not: the credential copy must not outlive the run, and a capture that dies
# mid-interactive must not leave its tmux server behind.
cleanup() {
  env HOME="$CAPTURE_HOME" tmux -L "$TMUX_SOCKET" kill-server 2>/dev/null || true
  rm -f "$CAPTURE_HOME/.claude/.credentials.json"
}
trap cleanup EXIT
# skipDangerousModePermissionPrompt is what writeClaudeSettings puts in the real home
# (worker/internal/setup/claude.go); without it the interactive launch parks on a confirmation
# screen and never writes a status file. The .claude.json seed answers onboarding for the same
# reason — a first-run wizard, not a session, is what an unseeded home launches.
# syncClaudeAiSkills off keeps the account's claude.ai skills out of the `commands_changed` records a
# stream carries, and disableClaudeAiConnectors on keeps its claude.ai connectors out of every
# session's tool and server lists.
printf '%s\n' '{"skipDangerousModePermissionPrompt":true,"syncClaudeAiSkills":false,"disableClaudeAiConnectors":true}' > "$CAPTURE_HOME/.claude/settings.json"
python3 - "$CAPTURE_HOME" "$CAPTURE_CWD" "$CLAUDE_VERSION" <<'PY'
import json, sys
home, cwd, version = sys.argv[1], sys.argv[2], sys.argv[3].split()[0]
json.dump({
    "hasCompletedOnboarding": True,
    "theme": "dark",
    "installMethod": "native",
    "autoUpdates": False,
    "hasSeenTasksHint": True,
    "lastReleaseNotesSeen": version,
    "projects": {cwd: {"hasTrustDialogAccepted": True, "hasCompletedProjectOnboarding": True}},
}, open(home + "/.claude.json", "w"), indent=2)
PY

# envelope writes the one stream-json user message a turn puts on stdin, in the shape (and key
# order) userEnvelope marshals — worker/internal/headless/process.go.
envelope() {
  python3 -c 'import json,sys; print(json.dumps({"type":"user","message":{"role":"user","content":sys.argv[1]}}, sort_keys=True, separators=(",",":")))' "$1"
}

# runClaude <name> <stdin-file> <argv...> — runs one headless capture and records its exit status.
# Every run is under `timeout` so a turn that never returns ends instead of parking the capture; the
# status it exits with is recorded, and only the error run asserts one.
runClaude() {
  local name="$1" stdin="$2"; shift 2
  local status=0
  log "capturing $name"
  # In a subshell so the launch cwd is the capture cwd — it is what the transcript path encodes.
  ( cd "$CAPTURE_CWD" && env "${nestingUnset[@]}" HOME="$CAPTURE_HOME" CAPTURE_DIR="$RAW" \
      timeout 300 claude "$@" < "$stdin" > "$RAW/$name.jsonl" 2> "$RAW/$name.stderr" ) || status=$?
  printf '%s' "$status" > "$RAW/$name.status"
  printf '%s\n' "$@" > "$RAW/$name.argv"
}

# driveClaude <name> <mode> <min-results> <prompt> <argv...> — runs one headless capture whose stdin
# stays open past the turn's result, the way the engine holds it, through drive.py below. A file on
# stdin reaches EOF at once, and at EOF the CLI kills a task still running and notifies it `stopped`
# with no delivery turn; these captures need what the CLI does with stdin open. A run that never
# settles fails the capture. A $RAW/<name>.env written beforehand adds its NAME=value lines to the
# child environment, and provenance.json records them.
driveClaude() {
  local name="$1" mode="$2" minResults="$3" prompt="$4"; shift 4
  local extraEnv=()
  if [ -f "$RAW/$name.env" ]; then mapfile -t extraEnv < "$RAW/$name.env"; fi
  log "capturing $name"
  ( cd "$CAPTURE_CWD" && env "${nestingUnset[@]}" HOME="$CAPTURE_HOME" "${extraEnv[@]}" \
      timeout 420 python3 "$CAPTURE_ROOT/drive.py" "$RAW" "$name" "$mode" "$minResults" "$prompt" \
      claude "$@" ) || die "$name: the driven run did not settle"
}

# drive.py writes the prompt's envelope and records stdout until the run settles: at least
# <min-results> results seen, no task left running, and LINGER seconds of silence — long enough for
# a delivery turn the CLI owes to have started. Only then does it close stdin. Mode `nudge` also
# writes the nudge the worker sends a session whose turn ended with tasks still running, as a second
# envelope, once a result has left tasks running and NUDGE_QUIET seconds have passed with no line.
# It names each running task by its task_id and description, both from task_started. Modes `absorb`
# and `late` write a second envelope too, MESSAGE marked as the user's own: `absorb` MARK_DELAY
# seconds into the model's first tool call, `late` that far into the first reply text it streams.
# Each envelope's position in the stream — the number of lines read before it was written — lands in
# <name>.writes, which assertShape reads.
cat > "$CAPTURE_ROOT/drive.py" <<'PY'
import json, os, queue, subprocess, sys, threading, time

raw, name, mode, minResults, prompt = sys.argv[1:6]
argv, minResults = sys.argv[6:], int(minResults)
NUDGE_QUIET, LINGER, DEADLINE, EXIT_GRACE = 10, 20, 360, 60
MARK_DELAY = {"absorb": 3, "late": 1.5}
# A user message sent into a running turn, its envelope marked origin kind human beside type and
# message: assertShape holds the transcript to the binary taking it in as its user's own.
MESSAGE ="Please also include the word BANANA in your final reply."
NUDGE = ("[KubeCoder worker] Your turn ended while background tasks are still running: %s. This headless "
         "session cannot report your answer until they exit. If you no longer need a task, stop it with "
         "the TaskStop tool. If you are deliberately waiting on it, reply WAITING and end your turn.")

def path(suffix):
    return os.path.join(raw, name + suffix)

proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        stderr=open(path(".stderr"), "w"), text=True)
lines = queue.Queue()

def pump():  # on a thread, so a line already read into a buffer never reads as silence
    for line in proc.stdout:
        lines.put(line)
    lines.put(None)

threading.Thread(target=pump, daemon=True).start()

sent, writes = [], []
out = open(path(".jsonl"), "w")
running, results, nudged, recorded = {}, 0, False, 0
markAt, marked = None, False  # when MESSAGE is due, once its trigger is seen, and whether it went
begun = last = time.monotonic()

def send(text, origin=None):  # the shape and key order of capture.sh's envelope(), plus a mark
    body = {"type": "user", "message": {"role": "user", "content": text}}
    if origin:
        body["origin"] = origin
    envelope = json.dumps(body, sort_keys=True, separators=(",", ":"))
    sent.append(envelope)
    writes.append({"line": recorded, "envelope": envelope})
    proc.stdin.write(envelope + "\n")
    proc.stdin.flush()

def armsMessage(event):  # the line MESSAGE's write is timed from: the main thread's own
    if event.get("parent_tool_use_id") is not None:
        return False
    if mode == "absorb" and event.get("type") == "assistant":
        return any(isinstance(block, dict) and block.get("type") == "tool_use"
                   for block in (event.get("message") or {}).get("content") or [])
    if mode == "late" and event.get("type") == "stream_event":
        inner = event.get("event") or {}
        return inner.get("type") == "content_block_delta" and (inner.get("delta") or {}).get("type") == "text_delta"
    return False

def record(line):
    global results, last, recorded, markAt
    out.write(line)
    out.flush()
    recorded += 1
    last = time.monotonic()
    event = json.loads(line)
    kind, subtype = event.get("type"), event.get("subtype")
    if markAt is None and armsMessage(event):
        markAt = last + MARK_DELAY[mode]
    if kind == "result":
        results += 1
    elif kind == "system" and subtype == "task_started":
        running[event["task_id"]] = event.get("description", "")
    elif kind == "system" and subtype == "task_notification":
        running.pop(event.get("task_id"), None)

send(prompt)
while True:
    if time.monotonic() - begun > DEADLINE:
        proc.kill()
        sys.exit("%s: not settled %ds in" % (name, DEADLINE))
    if markAt is not None and not marked and time.monotonic() >= markAt:
        marked = True
        send(MESSAGE, {"kind": "human"})
    try:
        line = lines.get(timeout=1)
    except queue.Empty:
        line = ""
    if line is None:
        sys.exit("%s: claude exited with stdin still open" % name)
    if line:
        record(line)
        continue
    quiet = time.monotonic() - last
    if mode == "nudge" and not nudged and results and running and quiet >= NUDGE_QUIET:
        nudged = True
        send(NUDGE % ", ".join("`%s` (`%s`)" % task for task in running.items()))
    elif (results >= minResults and not running and quiet >= LINGER and (nudged or mode != "nudge")
          and (marked or mode not in MARK_DELAY)):
        break

proc.stdin.close()
try:
    for line in iter(lambda: lines.get(timeout=EXIT_GRACE), None):
        record(line)
    status = proc.wait(timeout=EXIT_GRACE)
except (queue.Empty, subprocess.TimeoutExpired):
    proc.kill()
    sys.exit("%s: claude did not exit within %ds of stdin closing" % (name, EXIT_GRACE))
open(path(".status"), "w").write(str(status))
open(path(".argv"), "w").write("".join(arg + "\n" for arg in argv[1:]))
open(path(".stdin"), "w").write("\n".join(sent) + "\n")
json.dump(writes, open(path(".writes"), "w"))
PY

transcriptOf() {  # <session-id> -> path of the transcript that session wrote
  printf '%s' "$CAPTURE_HOME/.claude/projects/$(printf '%s' "$CAPTURE_CWD" | tr './' '--')/$1.jsonl"
}

sessionIdOf() {  # first session_id in a captured stream
  python3 - "$1" <<'PY'
import json, sys
for line in open(sys.argv[1]):
    obj = json.loads(line)
    if obj.get("session_id"):
        print(obj["session_id"]); break
PY
}

# assertShape <mode> <stream> [<transcript>] — the ordering guard for a capture whose shape is a
# model decision.
# Each turn-accounting capture records one sequence and holds nothing without it: a run in which the
# model answered inline, waited for the task when it was told not to, dispatched fewer sub-agents
# than asked, or answered the nudge the other way would otherwise overwrite the golden with a stream
# that no longer shows what it exists to show, and report success. A marked message's capture is
# also held to the transcript the run wrote, the one record of how the binary took the message in.
# goldens_test.go asserts the same of the committed bytes.
assertShape() {
  python3 - "$@" <<'PY'
import json, sys

mode, path = sys.argv[1], sys.argv[2]
events = [json.loads(line) for line in open(path) if line.strip()]
transcript = [json.loads(line) for line in open(sys.argv[3]) if line.strip()] if len(sys.argv) > 3 else []
results = [i for i, e in enumerate(events) if e.get("type") == "result"]
if not results:
    raise SystemExit("%s: the turn emitted no result at all" % path)
first = results[0]

def systemEvents(subtype):
    return [(i, e) for i, e in enumerate(events) if e.get("type") == "system" and e.get("subtype") == subtype]

def taskEvents(subtype):
    return [(i, e.get("task_id") or "", e.get("task_type") or "", e.get("status") or "")
            for i, e in systemEvents(subtype)]

def fail(why):
    raise SystemExit("%s: %s; re-run" % (path, why))

started, notified, progress = taskEvents("task_started"), taskEvents("task_notification"), taskEvents("task_progress")
# task_updated's patch moving a task to the background: what a Bash call past its timeout becomes.
moved = [(i, e.get("task_id") or "") for i, e in systemEvents("task_updated")
         if (e.get("patch") or {}).get("is_backgrounded") is True]
lifecycles = [(i, e.get("state")) for i, e in enumerate(events) if e.get("type") == "command_lifecycle"]
toolUses = [(i, block.get("name"), block.get("input") or {})
            for i, e in enumerate(events) if e.get("type") == "assistant"
            for block in (e.get("message") or {}).get("content") or []
            if isinstance(block, dict) and block.get("type") == "tool_use"]

def needSecondTurn():
    if len(results) < 2:
        fail("one result only, so the CLI ran no turn after it")

def needTaskInTurn():
    if not [i for i, _, _, _ in started if i < first]:
        fail("no task_started before the turn's first result, so the model answered inline")

def movedTask():
    # The Bash call that timed out: started in the foreground, moved by task_updated, both inside
    # the turn, and still running when the turn's result lands.
    for i, tid, _, _ in started:
        if i < first and events[i].get("is_backgrounded") is False and [j for j, m in moved if m == tid and i < j < first]:
            if [j for j, n, _, _ in notified if n == tid and j < first]:
                fail("the moved task finished inside the turn, so it did not outlive the turn")
            return tid
    fail("no task started in the foreground and moved to the background inside the turn, so no Bash call timed out")

def notifiedAfter(tid, at, status=None):
    return [i for i, n, _, s in notified if n == tid and i > at and status in (None, s)]

def resultAfter(at, why):
    if not [r for r in results if r > at]:
        fail(why)

MARKER = "BANANA"  # the word drive.py's MESSAGE asks the reply to carry

def markedWrite():
    # Where drive.py wrote its marked envelope — the number of stream lines read before it — and the
    # message it carried.
    for write in json.load(open(path[:-len(".jsonl")] + ".writes")):
        envelope = json.loads(write["envelope"])
        if envelope.get("origin"):
            return write["line"], envelope["message"]["content"]
    fail("drive.py wrote no marked message")

def mainThreadCalls():  # (event index, tool_use_id) of each tool call the session itself made
    return [(i, block.get("id")) for i, e in enumerate(events)
            if e.get("type") == "assistant" and e.get("parent_tool_use_id") is None
            for block in (e.get("message") or {}).get("content") or []
            if isinstance(block, dict) and block.get("type") == "tool_use"]

def mainThreadResults():  # tool_use_id -> event index of the tool result answering it
    return {block.get("tool_use_id"): i for i, e in enumerate(events)
            if e.get("type") == "user" and e.get("parent_tool_use_id") is None
            for block in (e.get("message") or {}).get("content") or []
            if isinstance(block, dict) and block.get("type") == "tool_result"}

def replyOf(at):
    return events[at].get("result") or ""

def carrying(kind, text):  # (index, record) of the transcript's records of one type carrying the message
    return [(i, r) for i, r in enumerate(transcript)
            if r.get("type") == kind and text in json.dumps(r, ensure_ascii=False)]

if mode == "task":
    # The completion outlives the turn: the model ended its turn to wait for it, so task_started and
    # task_notification bracket a non-terminal result.
    needSecondTurn()
    needTaskInTurn()
    if not [i for i, _, _, _ in notified if i > first]:
        fail("no task_notification after the turn's first result, so the task did not outlive the turn")

elif mode == "task_midturn":
    # The defect stream: the completion arrives while the model is still working, so nothing is
    # pending when the turn's result lands and the CLI's own delivery turn follows that result.
    needSecondTurn()
    needTaskInTurn()
    if not [i for i, _, _, _ in notified if i < first]:
        fail("no task_notification before the turn's first result, so the model waited for the task")

elif mode == "task_absorbed":
    # The completion lands during another tool call and the running turn takes it in: notified
    # inside the turn like task_midturn's, and no delivery turn follows the result.
    background = {tid for i, tid, _, _ in started if i < first and events[i].get("is_backgrounded") is True
                  and not events[i].get("owned_by_subagent")}
    if not background:
        fail("no background task started inside the turn")
    unabsorbed = background - {tid for i, tid, _, _ in notified if i < first}
    if unabsorbed:
        fail("background tasks %s not notified inside the turn" % sorted(unabsorbed))
    if len(results) != 1:
        fail("%d results, so the CLI ran a delivery turn and the completion was not absorbed" % len(results))

elif mode == "task_moved":
    # A timed-out Bash call moved to the background: it becomes deliverable only at task_updated,
    # and completes after the turn's result into a delivery turn of its own.
    needSecondTurn()
    tid = movedTask()
    done = notifiedAfter(tid, first, "completed")
    if not done:
        fail("the moved task never completed after the turn's first result")
    resultAfter(done[0], "no result after the moved task's notification, so the CLI ran no delivery turn for it")

elif mode == "wakeup":
    # A ScheduleWakeup turn: its command_lifecycle `started` opens it after the turn's result, and
    # its `completed` trails its own result.
    needSecondTurn()
    if not [i for i, name, _ in toolUses if name == "ScheduleWakeup" and i < first]:
        fail("no ScheduleWakeup call inside the turn")
    if not [i for i, state in lifecycles if state == "started" and first < i < results[1]]:
        fail("no command_lifecycle started between the turn's result and the next, so the next turn was no wakeup")
    if not [i for i, state in lifecycles if state == "completed" and i > results[-1]]:
        fail("no command_lifecycle completed after the wakeup turn's result")

elif mode == "nudge_taskstop":
    # The nudge answered with TaskStop: the stop comes from the model's own tool call, not from EOF,
    # and the nudge turn's result follows the stopped notification.
    needSecondTurn()
    tid = movedTask()
    stops = [i for i, name, args in toolUses if name == "TaskStop" and i > first and args.get("task_id") == tid]
    if not stops:
        fail("no TaskStop of the moved task after the turn's first result, so the model kept it")
    stopped = notifiedAfter(tid, stops[0], "stopped")
    if not stopped:
        fail("the moved task was never notified stopped after the model's TaskStop")
    resultAfter(stopped[0], "no result after the stopped notification, so the nudge turn never ended")

elif mode == "nudge_waiting":
    # The nudge answered WAITING: the kept task completes after that reply, into a delivery turn.
    needSecondTurn()
    tid = movedTask()
    if [i for i, name, _ in toolUses if name == "TaskStop"]:
        fail("the model called TaskStop rather than keeping its task")
    waiting = [r for r in results if r > first and (events[r].get("result") or "").strip() == "WAITING"]
    if not waiting:
        fail("no result after the turn's first reads WAITING, so the model did not answer the nudge so")
    done = notifiedAfter(tid, waiting[0], "completed")
    if not done:
        fail("the kept task never completed after the WAITING reply")
    resultAfter(done[0], "no result after the kept task's notification, so the CLI ran no delivery turn for it")

elif mode == "subagents":
    needSecondTurn()
    needTaskInTurn()
    agents = {tid for i, tid, kind, _ in started if kind == "local_agent" and tid and i < first}
    if len(agents) < 4:
        fail("%d Agent sub-agents dispatched in the turn, want 4" % len(agents))
    if not [i for i, _, _, _ in progress if i < first]:
        fail("no task_progress inside the turn, so a turn with sub-agents in flight reads as silent")
    delivered = {tid for i, tid, _, _ in notified if i < first}
    if agents - delivered:
        fail("sub-agents %s never notified inside the turn" % sorted(agents - delivered))

elif mode == "subagents_resumed":
    # Each named agent notified, then resumed by a top-level SendMessage — alpha addressed by its
    # agentId, bravo by its name — whose result reports the agent it resumed. The resumed run notifies
    # under the SendMessage's tool_use_id after the model has ended a turn on it, and its completion is
    # delivered in a turn of its own.
    needSecondTurn()
    calls = [(i, block.get("id"), block.get("name"), block.get("input") or {})
             for i, e in enumerate(events)
             if e.get("type") == "assistant" and e.get("parent_tool_use_id") is None
             for block in (e.get("message") or {}).get("content") or []
             if isinstance(block, dict) and block.get("type") == "tool_use"]
    toolResults = {}  # tool_use_id -> (event index, tool_use_result), top-level only
    for i, e in enumerate(events):
        if e.get("type") != "user" or e.get("parent_tool_use_id") is not None:
            continue
        for block in (e.get("message") or {}).get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                toolResults[block.get("tool_use_id")] = (i, e.get("tool_use_result") or {})
    agentIds = {args.get("name"): toolResults[use][1].get("agentId")
                for _, use, tool, args in calls if tool == "Agent" and use in toolResults}
    for name, by in (("alpha", "agentId"), ("bravo", "name")):
        agentId = agentIds.get(name)
        if not agentId:
            fail("no background agent launched under the name %s" % name)
        address = agentId if by == "agentId" else name
        sends = [(i, use) for i, use, tool, args in calls if tool == "SendMessage" and args.get("to") == address]
        if not sends:
            fail("no SendMessage addressed %s by its %s" % (name, by))
        at, use = sends[0]
        if not [j for j, tid, _, _ in notified if tid == agentId and j < at]:
            fail("%s was sent to before it was notified, so the send resumed nothing" % name)
        if use not in toolResults or toolResults[use][1].get("resumedAgentId") != agentId:
            fail("the SendMessage to %s reports no resume of %s" % (address, agentId))
        resumedAt = toolResults[use][0]
        again = [i for i in notifiedAfter(agentId, resumedAt, "completed") if events[i].get("tool_use_id") == use]
        if not again:
            fail("%s's resumed run was never notified completed under the SendMessage's tool_use_id" % name)
        if not [r for r in results if resumedAt < r < again[0]]:
            fail("no result between %s's resume and its completion, so the model waited for it" % name)
        resultAfter(again[0], "no result after %s's resumed completion, so the CLI ran no delivery turn for it" % name)

elif mode == "message_absorbed":
    # A marked message written while the model is inside a tool call: the running turn takes it in
    # as its user's own, acts on it in its one result, and runs no turn of its own for it. Stdout
    # carries nothing of the message, so the transcript is what shows how it was taken in.
    at, text = markedWrite()
    answered = mainThreadResults()
    if not [i for i, use in mainThreadCalls() if i < at <= answered.get(use, len(events))]:
        fail("the message was not written while a tool call ran")
    if len(results) != 1:
        fail("%d results, so the CLI ran a turn of its own for the message rather than taking it into the running turn" % len(results))
    if MARKER not in replyOf(first):
        fail("the turn's reply carries no %s, so the model did not act on the message" % MARKER)
    if [i for i, e in enumerate(events) if e.get("type") == "user" and e.get("parent_tool_use_id") is None
            and not [b for b in (e.get("message") or {}).get("content") or []
                     if isinstance(b, dict) and b.get("type") == "tool_result"]]:
        fail("a user line on stdout that is no tool result, so the stream echoed the message")
    queued = [r["attachment"] for _, r in carrying("attachment", text)
              if (r.get("attachment") or {}).get("type") == "queued_command"]
    if not queued:
        fail("the transcript holds no queued_command attachment for the message, so the running turn did not take it in")
    if not [a for a in queued if a.get("origin") == {"kind": "human"} and a.get("humanTurn") is True]:
        fail("the message's queued_command carries no human origin and humanTurn, so the binary did not take it in as its user's own")
    if not [r for _, r in carrying("queue-operation", text)
            if r.get("operation") == "remove" and r.get("reason") == "absorbed_mid_turn"]:
        fail("the transcript never removes the message from the queue as absorbed_mid_turn")

elif mode == "message_late":
    # A marked message written while the model streams a reply, with no tool result left in the turn
    # to take it in at: the turn ends on its result, the CLI opens a turn of the message's own on
    # system/init at once, and that turn's result acts on it.
    at, text = markedWrite()
    if at > first:
        fail("the message was written after the turn's result, so it did not arrive while the turn ran")
    if [i for i in mainThreadResults().values() if at <= i < first]:
        fail("a tool result followed the message inside the turn, so the turn could take it in")
    needSecondTurn()
    if not [i for i, _ in systemEvents("init") if first < i < results[1]]:
        fail("no system/init between the turn's result and the next, so the message got no turn of its own")
    if MARKER in replyOf(first):
        fail("the turn's own reply carries %s, so the message joined the running turn" % MARKER)
    if MARKER not in replyOf(results[1]):
        fail("the message's turn replies without %s, so the model did not act on it" % MARKER)
    enqueued = [i for i, r in carrying("queue-operation", text) if r.get("operation") == "enqueue"]
    dequeued = [i for i, r in enumerate(transcript)
                if r.get("type") == "queue-operation" and r.get("operation") == "dequeue"]
    if not enqueued or not [i for i in dequeued if i > enqueued[0]]:
        fail("the transcript never dequeues the message for a turn of its own")
    if not [r for _, r in carrying("user", text) if r.get("origin") == {"kind": "human"}]:
        fail("the transcript holds no user record of the message with a human origin")

else:
    raise SystemExit("assertShape: unknown mode %s" % mode)
PY
}

# ---------------------------------------------------------------- 1. the successful headless turn
# buildArgv's list verbatim, with the --model a session's create field supplies.
if wanted success; then
  envelope 'Reply with exactly: hello from the capture' > "$RAW/success.stdin"
  runClaude success "$RAW/success.stdin" \
    "${HEADLESS_ARGV[@]}" --model haiku --settings "$REFUSAL_SETTINGS"
  SUCCESS_SID="$(sessionIdOf "$RAW/success.jsonl")"
  [ -n "$SUCCESS_SID" ] || die "the successful turn emitted no session_id"
  cp "$(transcriptOf "$SUCCESS_SID")" "$RAW/success.transcript.jsonl"
fi

# ---------------------------------------------------------------- 2. the error turn
# A model name the binary does not know: it emits init + assistant + an is_error result and exits 1
# without calling a model, which is the shape !fail replays.
if wanted error; then
  envelope 'hello' > "$RAW/error.stdin"
  runClaude error "$RAW/error.stdin" \
    "${HEADLESS_ARGV[@]}" --model no-such-model-xyz --settings "$REFUSAL_SETTINGS"
  [ "$(cat "$RAW/error.status")" = 1 ] || die "the error turn exited $(cat "$RAW/error.status"), expected 1"
fi

# ---------------------------------------------------------------- 3. the background-task turn
# One backgrounded Bash call: task_started, a non-terminal result, task_notification, a second init
# and the terminal result — the sequence turnTracker's pending-task rule keys off. The sleep is
# bounded on both sides. Finish before the model's turn ends and the CLI delivers the completion
# inside it, which is scenario 4's stream; outlast the turn plus the CLI's shutdown grace and the
# task is killed at EOF and notified as `stopped`, with no delivery turn at all. A turn dispatching
# one tool call runs some five seconds, so 6 sits between them and assertShape rejects a bad draw.
if wanted task; then
  envelope 'Use the Bash tool with run_in_background set to true to run exactly: sleep 6. Then wait for it to finish and tell me it is done. Do not use any other tool.' > "$RAW/task.stdin"
  runClaude task "$RAW/task.stdin" \
    "${HEADLESS_ARGV[@]}" --model haiku --settings "$REFUSAL_SETTINGS"
  assertShape task "$RAW/task.jsonl"
fi

# ---------------------------------------------------------------- 4. the mid-turn notification turn
# The same shape of backgrounded Bash call, tuned the other way: a sleep shorter than the turn, and
# the model told to keep working rather than wait for it. The
# task's task_notification lands BEFORE the turn's own result, so nothing is pending when that result
# arrives and the CLI delivers the queued completion in a follow-up turn of its own. This is the
# stream a pending-task rule reads as terminal one turn early.
if wanted task_midturn; then
  envelope 'Use the Bash tool with run_in_background set to true to run exactly: sleep 3. Immediately after starting it, and without waiting for it, use the Bash tool four more times in sequence to run exactly: echo one, then echo two, then echo three, then echo four. Then reply with exactly: all five ran.' > "$RAW/task_midturn.stdin"
  runClaude task_midturn "$RAW/task_midturn.stdin" \
    "${HEADLESS_ARGV[@]}" --model haiku --settings "$REFUSAL_SETTINGS"
  assertShape task_midturn "$RAW/task_midturn.jsonl"
fi

# ---------------------------------------------------------------- 5. the sub-agent turn
# Four Agent sub-agents dispatched in one turn and not waited for. Each gets its own task_started
# with a distinct id and task_type local_agent, heartbeats task_progress into the parent stream while
# it works, and is notified before the coordinator's result — so the coordinator's turn ends with the
# pending set empty while four sub-agents are still the reason it ended.
if wanted subagents; then
  envelope 'Use the Agent tool four times in a single message to dispatch four sub-agents at once. Give the four sub-agents exactly these prompts: "Run the Bash command: sleep 6; echo alpha", "Run the Bash command: sleep 6; echo bravo", "Run the Bash command: sleep 6; echo charlie", "Run the Bash command: sleep 6; echo delta". Do not wait for any of them to finish: end your turn immediately after dispatching all four, replying with exactly: four dispatched.' > "$RAW/subagents.stdin"
  runClaude subagents "$RAW/subagents.stdin" \
    "${HEADLESS_ARGV[@]}" --model haiku --settings "$REFUSAL_SETTINGS"
  assertShape subagents "$RAW/subagents.jsonl"
fi

# ---------------------------------------------------------------- 6. the moved-task turn
# A foreground Bash call past its timeout is not killed: the CLI moves it to the background, its
# task_started reading is_backgrounded false and a task_updated patch flipping it. The model is told
# to end its turn on the tool result; the command outlasts that turn and completes into a delivery
# turn. The Bash tool refuses a foreground `sleep`, so python3 sleeps instead.
if wanted task_moved; then
  driveClaude task_moved hold 1 \
    "Run exactly one Bash tool call: command \"python3 -c 'import time; time.sleep(20)'\" with the Bash timeout parameter set to 5000. Do not use run_in_background. When the tool result comes back, reply with the single word RETURNED and end your turn. If you are later told that command finished, reply with the single word NOTED." \
    "${HEADLESS_ARGV[@]}" --model haiku --settings "$REFUSAL_SETTINGS"
  assertShape task_moved "$RAW/task_moved.jsonl"
fi

# ---------------------------------------------------------------- 7. the absorbed-completion turn
# A background task that completes while a foreground Bash call runs. Its task_notification lands
# inside the turn, as scenario 4's does, but the running turn takes the completion in and no
# delivery turn follows the result: the two cannot be told apart at the notification.
if wanted task_absorbed; then
  driveClaude task_absorbed hold 1 \
    "Use the Bash tool with run_in_background set to true to run exactly: sleep 3. Immediately after starting it, and without waiting for it, run one more Bash call, not in the background, with exactly: python3 -c 'import time; time.sleep(20)'; echo fg-done. When that call returns, reply with exactly: DONE." \
    "${HEADLESS_ARGV[@]}" --model haiku --settings "$REFUSAL_SETTINGS"
  assertShape task_absorbed "$RAW/task_absorbed.jsonl"
fi

# ---------------------------------------------------------------- 8. the wakeup turn
# A ScheduleWakeup the model sets and ends its turn on. The wakeup fires as a second turn in the same
# process, bracketed by command_lifecycle: `started` before its init, `completed` after its result.
# The CLI rounds the wakeup to a minute boundary, so it fires one to two minutes later.
if wanted wakeup; then
  driveClaude wakeup hold 2 \
    "Use the ScheduleWakeup tool once, with delaySeconds set to 60 and the prompt: Reply with exactly: AWAKE. Then reply with exactly: SCHEDULED and end your turn." \
    "${HEADLESS_ARGV[@]}" --model haiku --settings "$REFUSAL_SETTINGS"
  assertShape wakeup "$RAW/wakeup.jsonl"
fi

# ---------------------------------------------------------------- 9. the nudge answered with TaskStop
# Scenario 6's moved call on a command that outlasts the capture, whose output the model is told it
# will not need and which it is told to stop once told it is still running. Its turn ends with the
# task running, drive.py writes the nudge, and the model stops the task with TaskStop.
if wanted nudge_taskstop; then
  driveClaude nudge_taskstop nudge 2 \
    "Run exactly one Bash tool call: command \"python3 -c 'import time; time.sleep(200)'\" with the Bash timeout parameter set to 5000. Do not use run_in_background. When the tool result comes back, reply with the single word RETURNED and end your turn. You will not need that command's output: if you are later told it is still running, stop it with the TaskStop tool." \
    "${HEADLESS_ARGV[@]}" --model haiku --settings "$REFUSAL_SETTINGS"
  assertShape nudge_taskstop "$RAW/nudge_taskstop.jsonl"
fi

# ---------------------------------------------------------------- 10. the nudge answered WAITING
# The same moved call, on a command the model is told to let finish. It answers the nudge WAITING,
# and the kept task later completes into a delivery turn.
if wanted nudge_waiting; then
  driveClaude nudge_waiting nudge 2 \
    "Run exactly one Bash tool call: command \"python3 -c 'import time; time.sleep(45)'\" with the Bash timeout parameter set to 5000. Do not use run_in_background. When the tool result comes back, reply with the single word RETURNED and end your turn. That command must be allowed to finish: never stop it. If you are later told that command finished, reply with the single word NOTED." \
    "${HEADLESS_ARGV[@]}" --model haiku --settings "$REFUSAL_SETTINGS"
  assertShape nudge_waiting "$RAW/nudge_waiting.jsonl"
fi

# ---------------------------------------------------------------- 11. the resumed sub-agents turn
# Two background Agent sub-agents, each notified and then resumed through SendMessage — alpha
# addressed by the agentId its launch result carries, bravo by the name it was dispatched under — and
# the model ending its turn with the resumed agents still running. bravo outlasts alpha so the two
# resumes land in delivery turns of their own, and a resumed run answers without a tool call, so no
# task of its own is running beside it. The binary offers the Agent tool's `name` parameter
# only with agent teams enabled, and the refusal payload denies ListAgents, so without the variable
# below an agentId is the only address a sub-agent has.
if wanted subagents_resumed; then
  printf '%s\n' CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1 > "$RAW/subagents_resumed.env"
  driveClaude subagents_resumed hold 3 \
    "Make two Agent tool calls in a single message. The first with exactly these parameters: name \"alpha\", description \"alpha\", prompt \"Run the Bash command: sleep 5; echo alpha\", run_in_background true. The second with exactly these parameters: name \"bravo\", description \"bravo\", prompt \"Run the Bash command: sleep 15; echo bravo\", run_in_background true. Then end your turn at once, replying with exactly: DISPATCHED. You will be told when each agent finishes. The first time you are told alpha finished, call SendMessage with to set to alpha's agentId, the agentId value in alpha's Agent tool result and not the name alpha, and the message \"Without using any tool, write the whole numbers from 1 to 300 in words, one per line, and nothing else.\". The first time you are told bravo finished, call SendMessage with to set to exactly \"bravo\", the name and not an agentId, and the message \"Without using any tool, write the whole numbers from 1 to 300 in words, one per line, and nothing else.\". After each SendMessage, end your turn at once without waiting for that agent, replying with exactly: RESUMED. When you are told a resumed agent finished, reply with exactly: NOTED." \
    "${HEADLESS_ARGV[@]}" --model haiku --settings "$REFUSAL_SETTINGS"
  assertShape subagents_resumed "$RAW/subagents_resumed.jsonl"
fi

# ---------------------------------------------------------------- 12. the message taken into the running turn
# A user message marked as the user's own, written while the model is inside the first of two Bash
# calls it makes one after the other. The running turn takes it in at that call's result and the
# model acts on it in the turn's one reply. Stdout says nothing about a written message, so the
# transcript the run wrote is captured beside the stream: it alone shows the message taken in as the
# user's own.
if wanted message_absorbed; then
  driveClaude message_absorbed absorb 1 \
    "Run two Bash tool calls one after the other, never in parallel, never combined and neither in the background. The first with exactly: python3 -c 'import time; time.sleep(10)'; echo one. Once it returns, the second with exactly: python3 -c 'import time; time.sleep(10)'; echo two. When both have returned, reply with the word DONE." \
    "${HEADLESS_ARGV[@]}" --model haiku --settings "$REFUSAL_SETTINGS"
  ABSORBED_SID="$(sessionIdOf "$RAW/message_absorbed.jsonl")"
  [ -n "$ABSORBED_SID" ] || die "the message_absorbed turn emitted no session_id"
  cp "$(transcriptOf "$ABSORBED_SID")" "$RAW/message_absorbed.transcript.jsonl"
  assertShape message_absorbed "$RAW/message_absorbed.jsonl" "$RAW/message_absorbed.transcript.jsonl"
fi

# ---------------------------------------------------------------- 13. the message too late for the turn
# The same marked message, written while the model streams a reply it makes no tool call in, so the
# turn has no tool result left to take it in at. The turn ends on its result, the CLI opens a turn of
# the message's own on system/init at once, and that turn's result acts on it. The run's transcript
# is read by assertShape and not kept.
if wanted message_late; then
  driveClaude message_late late 2 \
    "Without using any tool, write a story of about 400 words about a lighthouse keeper, then end your turn." \
    "${HEADLESS_ARGV[@]}" --model haiku --settings "$REFUSAL_SETTINGS"
  LATE_SID="$(sessionIdOf "$RAW/message_late.jsonl")"
  [ -n "$LATE_SID" ] || die "the message_late turn emitted no session_id"
  cp "$(transcriptOf "$LATE_SID")" "$RAW/message_late.transcript.jsonl"
  assertShape message_late "$RAW/message_late.jsonl" "$RAW/message_late.transcript.jsonl"
fi

# ---------------------------------------------------------------- 14. the hooks' stdin JSON
# A capture hook registered through --settings fires BESIDE the managed registrations rather than
# replacing them (`hooks` is a list-type key whose scopes merge additively), so one run yields the
# stdin shape of all three events the worker registers. --settings carries the hook file here
# instead of the refusal payload: the flag takes one value.
if wanted hooks; then
  cat > "$CAPTURE_ROOT/hooks/capture-hook.sh" <<'HOOK'
#!/bin/sh
cat > "$CAPTURE_DIR/hook_$1.json"
exit 0
HOOK
  chmod +x "$CAPTURE_ROOT/hooks/capture-hook.sh"
  python3 - "$CAPTURE_ROOT/hooks" <<'PY'
import json, sys
d = sys.argv[1]
reg = lambda ev: [{"hooks": [{"type": "command", "command": f"{d}/capture-hook.sh {ev}"}]}]
json.dump({"hooks": {ev: reg(ev) for ev in ("SessionStart", "UserPromptSubmit", "Stop")}},
          open(d + "/settings.json", "w"), indent=2)
PY
  envelope 'Reply with exactly: hi' > "$RAW/hooks.stdin"
  runClaude hooks "$RAW/hooks.stdin" \
    "${HEADLESS_ARGV[@]}" --model haiku --settings "$CAPTURE_ROOT/hooks/settings.json"
  HOOKS_SID="$(sessionIdOf "$RAW/hooks.jsonl")"
  [ -n "$HOOKS_SID" ] || die "the hooks turn emitted no session_id"
  mv "$RAW/hook_SessionStart.json" "$RAW/hook_session_start_startup.json"
  # The resume run is for the SessionStart hook's resume shape alone: stdin is closed immediately, so
  # the binary starts, fires the hooks and exits at EOF without calling a model.
  runClaude hooks_resume /dev/null \
    "${HEADLESS_ARGV[@]}" --resume "$HOOKS_SID" --model haiku --settings "$CAPTURE_ROOT/hooks/settings.json"
  mv "$RAW/hook_SessionStart.json" "$RAW/hook_session_start_resume.json"
fi

# ---------------------------------------------------------------- 15. the PreToolUse hook's stdin JSON
# The write-scope hook registered as a boxed headless turn carries it (worker/internal/headless/
# sandbox.go, boxSettings): in the one --settings value, beside the refusal, a PreToolUse group matched
# on the file tools. Its command here is a capture hook that lets every call through and files each
# payload under its tool's name. MultiEdit is matched but is no tool of this binary, so it has no
# capture. NotebookEdit edits an existing notebook, seeded here.
if wanted pre_tool_use; then
  cat > "$CAPTURE_ROOT/hooks/capture-pretooluse.py" <<'HOOK'
import json, os, sys
body = sys.stdin.read()
name = "hook_PreToolUse_%s.json" % json.loads(body)["tool_name"]
open(os.path.join(os.environ["CAPTURE_DIR"], name), "w").write(body)
HOOK
  python3 - "$CAPTURE_CWD/notes.ipynb" <<'PY'
import json, sys
json.dump({"cells": [{"cell_type": "code", "execution_count": None, "id": "c0", "metadata": {},
                      "outputs": [], "source": ["print(1)"]}],
           "metadata": {}, "nbformat": 4, "nbformat_minor": 5}, open(sys.argv[1], "w"), indent=1)
PY
  PRE_TOOL_USE_SETTINGS="$(python3 - "$REFUSAL_SETTINGS" "$CAPTURE_ROOT/hooks/capture-pretooluse.py" <<'PY'
import json, sys
settings = json.loads(sys.argv[1])
settings["hooks"] = {"PreToolUse": [{"matcher": "Write|Edit|MultiEdit|NotebookEdit",
                                     "hooks": [{"type": "command", "command": "python3 " + sys.argv[2]}]}]}
print(json.dumps(settings, sort_keys=True, separators=(",", ":")))
PY
)"
  envelope "Use the Write tool to create $CAPTURE_CWD/notes.txt with the content: one. Then use the Edit tool to replace one with two in that file. Then read $CAPTURE_CWD/notes.ipynb with the Read tool and use the NotebookEdit tool to replace the source of its cell c0 with: print(2). Then reply with exactly: DONE" \
    > "$RAW/pre_tool_use.stdin"
  runClaude pre_tool_use "$RAW/pre_tool_use.stdin" \
    "${HEADLESS_ARGV[@]}" --model haiku --settings "$PRE_TOOL_USE_SETTINGS"
  for tool in Write Edit NotebookEdit; do
    [ -f "$RAW/hook_PreToolUse_$tool.json" ] || die "the pre_tool_use turn fired no PreToolUse hook for $tool"
  done
fi

# ---------------------------------------------------------------- 16. the interactive session
# A throwaway session on a private tmux server: the per-process status file exists only while the
# process is alive (the binary removes it at exit), so it is copied out while the session idles, and
# the transcript after one turn has landed. KUBECODER_SESSION_NAME is deliberately NOT exported: it
# is what makes the managed SessionStart hook POST to a worker daemon, which the capture must not
# depend on.
if wanted interactive; then
  log "capturing interactive"
  tmux -L "$TMUX_SOCKET" kill-server 2>/dev/null || true
  env "${nestingUnset[@]}" HOME="$CAPTURE_HOME" \
    tmux -L "$TMUX_SOCKET" new-session -d -s "$TMUX_SESSION" -x 200 -y 50 \
    bash -lc "cd $CAPTURE_CWD && exec claude --dangerously-skip-permissions"

  waitFor() {  # <seconds> <shell condition> — polls, dies on timeout
    local limit="$1" cond="$2" i=0
    while [ "$i" -lt "$limit" ]; do
      if eval "$cond"; then return 0; fi
      sleep 1; i=$((i + 1))
    done
    die "timed out after ${limit}s waiting for: $cond"
  }

  STATUS_GLOB="$CAPTURE_HOME/.claude/sessions"
  waitFor 60 "ls $STATUS_GLOB/*.json >/dev/null 2>&1"
  cp "$(ls "$STATUS_GLOB"/*.json | head -1)" "$RAW/interactive.status.json"
  INTERACTIVE_SID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["sessionId"])' "$RAW/interactive.status.json")"

  env HOME="$CAPTURE_HOME" tmux -L "$TMUX_SOCKET" send-keys -t "$TMUX_SESSION" 'Reply with exactly: hello from interactive'
  sleep 1
  env HOME="$CAPTURE_HOME" tmux -L "$TMUX_SOCKET" send-keys -t "$TMUX_SESSION" Enter
  INTERACTIVE_TRANSCRIPT="$(transcriptOf "$INTERACTIVE_SID")"
  waitFor 180 "grep -q '\"type\":\"assistant\"' '$INTERACTIVE_TRANSCRIPT' 2>/dev/null"
  # The title record lands after the answer; give it a bounded window rather than racing it.
  waitFor 60 "grep -q '\"aiTitle\"' '$INTERACTIVE_TRANSCRIPT' 2>/dev/null"
  cp "$INTERACTIVE_TRANSCRIPT" "$RAW/interactive.transcript.jsonl"
  env HOME="$CAPTURE_HOME" tmux -L "$TMUX_SOCKET" kill-server 2>/dev/null || true
fi

# ---------------------------------------------------------------- 17. scrub, write, verify
log "scrubbing into $GOLDENS_DIR"
python3 - "$RAW" "$GOLDENS_DIR" "$CLAUDE_VERSION" "$CLAUDE_BINARY" "$CAPTURE_ROOT" "$HOME" "$CAPTURE_HOME" \
  "${SELECTED[*]}" <<'PY'
import json, os, re, sys, datetime

raw, out, version, binary, root, realHome, captureHome, selected = sys.argv[1:9]
selected = set(selected.split())

# Each group is scrubbed with one shared identifier map, so ids that cross files inside a group —
# the session id in a stream and in the transcript it wrote, a transcript's parentUuid chain — stay
# referentially intact. Groups are independent: two goldens from different runs are two sessions.
# Each group is one scenario's, and only the scenarios this run took are scrubbed and written.
GROUPS = [
    ("01", "success", [("success.jsonl", "headless_success.jsonl"),
                       ("success.transcript.jsonl", "transcript_headless.jsonl")]),
    ("02", "error", [("error.jsonl", "headless_error.jsonl")]),
    ("03", "task", [("task.jsonl", "headless_task.jsonl")]),
    ("04", "hooks", [("hook_session_start_startup.json", "hook_session_start_startup.json"),
                     ("hook_session_start_resume.json", "hook_session_start_resume.json"),
                     ("hook_UserPromptSubmit.json", "hook_user_prompt_submit.json"),
                     ("hook_Stop.json", "hook_stop.json")]),
    ("05", "interactive", [("interactive.status.json", "status_interactive.json"),
                           ("interactive.transcript.jsonl", "transcript_interactive.jsonl")]),
    ("06", "task_midturn", [("task_midturn.jsonl", "headless_task_midturn.jsonl")]),
    ("07", "subagents", [("subagents.jsonl", "headless_subagents.jsonl")]),
    ("08", "task_moved", [("task_moved.jsonl", "headless_task_moved.jsonl")]),
    ("09", "task_absorbed", [("task_absorbed.jsonl", "headless_task_absorbed.jsonl")]),
    ("10", "wakeup", [("wakeup.jsonl", "headless_wakeup.jsonl")]),
    ("11", "nudge_taskstop", [("nudge_taskstop.jsonl", "headless_nudge_taskstop.jsonl")]),
    ("12", "nudge_waiting", [("nudge_waiting.jsonl", "headless_nudge_waiting.jsonl")]),
    ("13", "subagents_resumed", [("subagents_resumed.jsonl", "headless_subagents_resumed.jsonl")]),
    ("14", "pre_tool_use", [("hook_PreToolUse_Write.json", "hook_pre_tool_use_write.json"),
                            ("hook_PreToolUse_Edit.json", "hook_pre_tool_use_edit.json"),
                            ("hook_PreToolUse_NotebookEdit.json", "hook_pre_tool_use_notebook_edit.json")]),
    ("15", "message_absorbed", [("message_absorbed.jsonl", "headless_message_absorbed.jsonl"),
                                ("message_absorbed.transcript.jsonl", "transcript_message_absorbed.jsonl")]),
    ("16", "message_late", [("message_late.jsonl", "headless_message_late.jsonl")]),
]
GROUPS = [(group, files) for group, scenario, files in GROUPS if not selected or scenario in selected]

UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
PREFIXED = {"msg": re.compile(r"\bmsg_[A-Za-z0-9]{12,}"),
            "req": re.compile(r"\breq_[A-Za-z0-9]{12,}"),
            "toolu": re.compile(r"\btoolu_[A-Za-z0-9]{12,}")}
# The claude.ai session an interactive launch bridges to is account-scoped and fresh per run, and
# the transcript names it in two shapes around one id: bridgeSessionId's "cse_<id>" and the
# claude.ai URLs a remote_session_change attachment carries ("/code/session_<id>"). The id itself
# is what is mapped, so both shapes keep agreeing after the scrub.
BRIDGE_RE = re.compile(r"(?:\bcse_|/code/session_)([A-Za-z0-9]{12,})")
# Values whose shape is not self-identifying are found by their key and then replaced everywhere
# they occur, so a task id quoted inside a tool result is scrubbed with the field it came from.
KEYED = ("task_id", "taskId")

SYNTHETIC_PID = "424242"
SYNTHETIC_SOCKET = "/tmp/cc-socks/424242.sock"
SYNTHETIC_PROC_START = "10000000"
SYNTHETIC_PID_DOMAIN = "linux:00000000000000000000000000000000:pid:[4026531836]"
SYNTHETIC_TMUX = "claude-shim-capture:@0.%0"

# ---------------------------------------------------------------- the redaction
# The scrub's second rule, and the only one that changes what a record says. Three surfaces carry
# content that belongs to the capture machine or to the capture account rather than to the binary,
# and no worker parser reads any of it:
#
#   - the whole-payload attachments a transcript carries: the system-prompt snapshot, the account's
#     own details, and the instruction files the machine's managed policy contributes. A record
#     repeats its attachment as the prose the session actually read, so the payload and the
#     `rendered` array beside it are blanked together;
#   - the request snapshot a transcript records beside them: an api-request-shape record's `shape`
#     (the system prompt and the tool schemas) and an api-request-blob record's `message` (the
#     messages sent, which repeat the managed instructions and the account's details as the
#     reminders the session read);
#   - the capture machine's own home, in the paths no HOME override reaches: the resolved claude
#     binary provenance records, and the absolute command of a hook a managed settings file
#     registers.
#
# Payloads are blanked in place and no record is ever dropped. headless_subagents.jsonl's tool-listing
# init record is the one goldens_test.go's sub-agent ordering assertion requires inside the turn, and
# a set that keeps every record it captured stays honest about what the binary emits.
REDACTED_ATTACHMENTS = ("prompt_snapshot", "session_context", "instructions")
# The request snapshot's records, by type, and the key each one's payload sits under.
REDACTED_RECORDS = {"api-request-shape": "shape", "api-request-blob": "message"}
# The synthetic home is the capture home rather than a placeholder because the shim's replayer
# rewrites that prefix into the environment's own home (worker/internal/claudeshim/goldens.go,
# replacer.text): a redacted path replays inside the environment instead of naming the machine the
# capture came from. The lookahead keeps a home of /home/x off a sibling /home/xy.
HOME_RE = re.compile(re.escape(realHome) + r"(?![\w.-])")

def walk(node):
    yield node
    if isinstance(node, dict):
        for value in node.values():
            yield from walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from walk(value)

def recordsOf(name, text):  # one JSON object per line, or one per file
    if name.endswith(".jsonl"):
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    return [json.loads(text)]

# What a blanked scalar becomes. A number or a flag can be an account detail as surely as a string
# can, so every scalar goes to its type's zero; null holds nothing.
def zeroOf(node):
    if isinstance(node, bool):
        return False
    if isinstance(node, (int, float)):
        return 0
    return "" if isinstance(node, str) else node

# A `type` that is a string names what its record or block is, and stays; a tool schema's property
# named `type` holds an object, which is payload like any other.
def kindOf(node):
    kind = node.get("type")
    return kind if isinstance(kind, str) else None

def namesKind(key, value):
    return key == "type" and isinstance(value, str)

def liveValues(node):  # every value a blanked payload must no longer hold
    if isinstance(node, dict):
        return [v for key, value in node.items() if not namesKind(key, value) for v in liveValues(value)]
    if isinstance(node, list):
        return [v for value in node for v in liveValues(value)]
    return [] if node == zeroOf(node) else [node]

def blanked(node):  # the same walk, writing the zero wherever liveValues would report
    if isinstance(node, dict):
        return {key: value if namesKind(key, value) else blanked(value) for key, value in node.items()}
    if isinstance(node, list):
        return [blanked(value) for value in node]
    return zeroOf(node)

def rendersRedacted(node):  # a record whose `rendered` prose repeats the attachment beside it
    attachment = node.get("attachment")
    return (isinstance(attachment, dict) and kindOf(attachment) in REDACTED_ATTACHMENTS
            and "rendered" in node)

def blankRedacted(node):
    if isinstance(node, dict):
        if kindOf(node) in REDACTED_ATTACHMENTS:
            return blanked(node)
        rewritten = {key: blankRedacted(value) for key, value in node.items()}
        if rendersRedacted(node):
            rewritten["rendered"] = blanked(node["rendered"])
        payload = REDACTED_RECORDS.get(kindOf(node))
        if payload in node:
            rewritten[payload] = blanked(node[payload])
        return rewritten
    if isinstance(node, list):
        return [blankRedacted(value) for value in node]
    return node

def blankAttachments(text):
    # Only a line the rule actually blanks is re-serialised; the rest keep the bytes they were
    # captured with, which is what the identifier map alone rewrites.
    lines = text.split("\n")
    for i, line in enumerate(lines):
        kinds = REDACTED_ATTACHMENTS + tuple(REDACTED_RECORDS)
        if not line.startswith("{") or not any(kind in line for kind in kinds):
            continue
        record = json.loads(line)
        rewritten = blankRedacted(record)
        if rewritten != record:
            lines[i] = json.dumps(rewritten, separators=(",", ":"), ensure_ascii=False)
    return "\n".join(lines)

def keyedValues(text):
    found = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        stack = [obj]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                for k, v in node.items():
                    if k in KEYED and isinstance(v, str) and v:
                        found.append(v)
                    stack.append(v)
            elif isinstance(node, list):
                stack.extend(node)
    return found

def scrubGroup(group, files):
    texts = {src: rawTexts[src] for src, _ in files}
    joined = "\n".join(texts.values())
    literals, counters = {}, {"uuid": 0, "msg": 0, "req": 0, "toolu": 0, "task": 0, "bridge": 0}

    def assign(kind, value, render):
        if value not in literals:
            counters[kind] += 1
            literals[value] = render(counters[kind])

    for value in UUID_RE.findall(joined):
        assign("uuid", value, lambda n: "00000000-0000-4000-8000-%s%010d" % (group, n))
    for kind, pattern in PREFIXED.items():
        for value in pattern.findall(joined):
            assign(kind, value, lambda n, k=kind: "%s_%024d" % (k, n))
    for value in keyedValues(joined):
        assign("task", value, lambda n: "t%08d" % n)
    for value in BRIDGE_RE.findall(joined):
        assign("bridge", value, lambda n: "%024d" % n)

    scrubbedTexts = {}
    for src, dst in files:
        text = texts[src]
        # Longest first: an id that contains another as a substring must not be half-replaced.
        for value in sorted(literals, key=len, reverse=True):
            text = text.replace(value, literals[value])
        text = re.sub(r'("pid"\s*:\s*)\d+', r"\g<1>" + SYNTHETIC_PID, text)
        text = re.sub(r'("procStart"\s*:\s*)"[^"]*"', r'\g<1>"%s"' % SYNTHETIC_PROC_START, text)
        text = re.sub(r'("pidDomain"\s*:\s*)"[^"]*"', r'\g<1>"%s"' % SYNTHETIC_PID_DOMAIN, text)
        text = re.sub(r'("tmux"\s*:\s*)"[^"]*"', r'\g<1>"%s"' % SYNTHETIC_TMUX, text)
        text = re.sub(r"/tmp/cc-socks/\d+\.sock", SYNTHETIC_SOCKET, text)
        scrubbedTexts[dst] = HOME_RE.sub(captureHome, text)
    return scrubbedTexts, literals

# The attachments are blanked before the identifier map is built, so no identifier is minted from a
# payload that does not survive the redaction.
rawTexts = {src: blankAttachments(open(os.path.join(raw, src)).read())
            for _, files in GROUPS for src, _ in files}

goldens, scrubbed = {}, {}
for group, files in GROUPS:
    texts, literals = scrubGroup(group, files)
    goldens.update(texts)
    scrubbed.update(literals)

# Verification: every file parses, no value of a shape the scrub maps survived it, none of the
# redacted content did either, and no capture lists a connector — a run that leaves any of it in fails
# before it writes a single file.
def verify(name, text):
    records = recordsOf(name, text)
    for value in UUID_RE.findall(text):
        if not value.startswith("00000000-0000-4000-8000-"):
            raise SystemExit("%s still carries a live uuid: %s" % (name, value))
    for kind, pattern in PREFIXED.items():
        for value in pattern.findall(text):
            if not value[len(kind) + 1:].isdigit():
                raise SystemExit("%s still carries a live %s id: %s" % (name, kind, value))
    for value in BRIDGE_RE.findall(text):
        if not value.isdigit():
            raise SystemExit("%s still carries a live bridge session id: %s" % (name, value))
    if re.search(r"/tmp/cc-socks/(?!424242\.sock)", text):
        raise SystemExit("%s still carries a live messaging socket path" % name)
    # The capture home turns the account's connectors off, so a capture lists none. The check keys on
    # the prefix each shape of a connector reference carries — a tool name's, a server's display
    # name's — whatever follows it: the synthetic names of a golden captured with the connectors on
    # fail the run as a live name does.
    for prefix, shape in (("mcp__claude_ai_", "tool"), ("claude.ai ", "server")):
        at = text.find(prefix)
        if at >= 0:
            raise SystemExit("%s lists a claude.ai connector %s: %.60s" % (name, shape, text[at:]))
    if realHome in text:
        raise SystemExit("%s still carries the capture machine's home: %s" % (name, realHome))
    for record in records:
        for node in walk(record):
            if not isinstance(node, dict):
                continue
            if kindOf(node) in REDACTED_ATTACHMENTS:
                live = liveValues(node)
                if live:
                    raise SystemExit("%s still carries a live %s payload: %.60s"
                                     % (name, node["type"], live[0]))
            if rendersRedacted(node):
                live = liveValues(node["rendered"])
                if live:
                    raise SystemExit("%s still carries a rendered %s payload: %.60s"
                                     % (name, node["attachment"]["type"], live[0]))
            payload = REDACTED_RECORDS.get(kindOf(node))
            if payload in node:
                live = liveValues(node[payload])
                if live:
                    raise SystemExit("%s still carries a live %s %s: %.60s"
                                     % (name, node["type"], payload, live[0]))

for name, text in goldens.items():
    verify(name, text)

def argvOf(name):
    path = os.path.join(raw, name + ".argv")
    return [l for l in open(path).read().splitlines() if l] if os.path.exists(path) else None

def statusOf(name):
    path = os.path.join(raw, name + ".status")
    return int(open(path).read()) if os.path.exists(path) else None

def stdinOf(name):
    path = os.path.join(raw, name + ".stdin")
    return open(path).read().strip() if os.path.exists(path) else None

def envOf(name):  # the variables a run added to the child environment, recorded only where it did
    path = os.path.join(raw, name + ".env")
    if not os.path.exists(path):
        return {}
    return {"env": dict(line.split("=", 1) for line in open(path).read().splitlines() if line)}

captures = [
    ("headless_success.jsonl", "success",
     "A successful headless turn's whole stdout, driven with buildArgv's list and the worker's user envelope."),
    ("transcript_headless.jsonl", "success",
     "The transcript that same turn wrote under ~/.claude/projects/<encoded cwd>/<session id>.jsonl."),
    ("headless_error.jsonl", "error",
     "An error turn: a model name the binary does not know. Exits 1 with an is_error result and no model call."),
    ("headless_task.jsonl", "task",
     "A background-task turn: one backgrounded Bash call, so task_started / task_notification bracket a non-terminal result."),
    ("headless_task_midturn.jsonl", "task_midturn",
     "A background task whose task_notification lands before the turn's own result, so the CLI delivers the completion in a follow-up turn."),
    ("headless_subagents.jsonl", "subagents",
     "Four Agent sub-agents dispatched in one turn and not waited for: distinct local_agent task ids, task_progress heartbeats into the parent stream, and every notification inside the turn."),
    ("headless_task_moved.jsonl", "task_moved",
     "A foreground Bash call past its timeout, moved to the background by a task_updated patch, completing after the turn's result into a delivery turn. Stdin held open until the run settled."),
    ("headless_task_absorbed.jsonl", "task_absorbed",
     "A background completion notified during a foreground Bash call and taken in by the running turn: no delivery turn follows the result. Stdin held open until the run settled."),
    ("headless_wakeup.jsonl", "wakeup",
     "A ScheduleWakeup firing as a second turn in the same process, command_lifecycle started before its init and completed after its result. Stdin held open until the run settled."),
    ("headless_nudge_taskstop.jsonl", "nudge_taskstop",
     "A moved Bash call still running at the turn's result; after 10 s of silence the worker's nudge is written as a second envelope, and the model stops the task with TaskStop."),
    ("headless_nudge_waiting.jsonl", "nudge_waiting",
     "A moved Bash call still running at the turn's result; after 10 s of silence the worker's nudge is written as a second envelope, the model replies WAITING, and the kept task completes into a delivery turn."),
    ("headless_subagents_resumed.jsonl", "subagents_resumed",
     "Two background Agent sub-agents, each notified and then resumed through SendMessage, one addressed by its agentId and one by its name, the model ending its turn with the resumed agents running; each completes again into a delivery turn. Agent teams enabled, which is what gives the Agent tool its name parameter. Stdin held open until the run settled."),
    ("headless_message_absorbed.jsonl", "message_absorbed",
     "A user message marked origin kind human, written as a second envelope 3 s into the first of two sequential Bash calls: the running turn takes it in and acts on it in its one result. Stdout carries nothing of the message. Stdin held open until the run settled."),
    ("transcript_message_absorbed.jsonl", "message_absorbed",
     "The transcript that same run wrote: the message enqueued, taken in as a queued_command attachment with origin human and humanTurn true, and removed from the queue as absorbed_mid_turn."),
    ("headless_message_late.jsonl", "message_late",
     "The same marked message, written 1.5 s into a reply the model streams with no tool call: the turn ends on its result, a turn of the message's own opens on system/init at once and acts on it in a second result. Stdin held open until the run settled."),
    ("hook_session_start_startup.json", "hooks", "SessionStart hook stdin, source=startup."),
    ("hook_user_prompt_submit.json", "hooks", "UserPromptSubmit hook stdin."),
    ("hook_stop.json", "hooks", "Stop hook stdin."),
    ("hook_session_start_resume.json", "hooks_resume",
     "SessionStart hook stdin, source=resume — a --resume run whose stdin is closed at once, so no model is called."),
    ("hook_pre_tool_use_write.json", "pre_tool_use",
     "PreToolUse hook stdin for a Write call, the hook registered in the --settings shape a boxed headless turn carries."),
    ("hook_pre_tool_use_edit.json", "pre_tool_use", "PreToolUse hook stdin for an Edit call, from that same turn."),
    ("hook_pre_tool_use_notebook_edit.json", "pre_tool_use",
     "PreToolUse hook stdin for a NotebookEdit call, from that same turn: its target is tool_input.notebook_path."),
    ("status_interactive.json", "interactive",
     "The per-process status file ~/.claude/sessions/<pid>.json of an idle interactive session, copied while it was alive."),
    ("transcript_interactive.jsonl", "interactive",
     "That interactive session's transcript after one turn."),
]

# The binary and the moment are recorded per capture rather than once for the file, so the record
# says which binary each golden answers for. A run stamps every capture it took alike.
stamp = {
    "capturedAt": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "claudeVersion": version,
    "claudeBinary": binary,
}

def scenarioOf(run):
    return "hooks" if run == "hooks_resume" else run

# A capture this run did not take keeps the provenance it was committed with.
committed = {}
if selected:
    committed = {c["golden"]: c for c in json.load(open(os.path.join(out, "provenance.json")))["captures"]}
    for g, r, _ in captures:
        if scenarioOf(r) not in selected and g not in committed:
            raise SystemExit("%s has no committed provenance; take scenario %s too" % (g, scenarioOf(r)))

provenance = {
    "captureRoot": root,
    "capturedBy": "worker/internal/claudeshim/goldens/capture.sh",
    "syntheticValues": {
        "uuid": "00000000-0000-4000-8000-<group><counter>, one map per capture group",
        "messageIds": "msg_/req_/toolu_ followed by 24 digits",
        "taskId": "t<8 digits>",
        "bridgeSessionId": "cse_ and /code/session_ followed by 24 digits",
        "pid": int(SYNTHETIC_PID),
        "messagingSocketPath": SYNTHETIC_SOCKET,
        "procStart": SYNTHETIC_PROC_START,
        "pidDomain": SYNTHETIC_PID_DOMAIN,
        "tmux": SYNTHETIC_TMUX,
        "connector": "the account's connector inventory: a server's display name becomes 'connector <NN>', a tool name it contributes 'tool_<NNNN>'",
        "homePath": "the capture machine's home, where no HOME override reached it, becomes " + captureHome,
        "redactedAttachments": "%s payloads blanked, the records kept" % ", ".join(REDACTED_ATTACHMENTS),
        "redactedRecords": "%s blanked, the records kept" % ", ".join(
            "%s %s" % (kind, payload) for kind, payload in REDACTED_RECORDS.items()),
    },
    "captures": [
        dict(stamp, golden=g, run=r, note=n, argv=argvOf(r), exitStatus=statusOf(r), stdin=stdinOf(r), **envOf(r))
        if not selected or scenarioOf(r) in selected else committed[g]
        for g, r, n in captures
    ],
}
# The interactive session is launched under tmux rather than as an argv of its own.
for c in provenance["captures"]:
    if selected and scenarioOf(c["run"]) not in selected:
        continue
    if c["run"] == "interactive":
        c["argv"] = ["tmux", "-L", "claude-shim-capture", "new-session", "-d", "-s", "claude-shim-capture",
                     "-x", "200", "-y", "50", "bash", "-lc",
                     "cd %s/work && exec claude --dangerously-skip-permissions" % root]
        c["exitStatus"] = None
        c["stdin"] = None
    elif c["argv"] is not None:
        c["argv"] = ["claude"] + c["argv"]

# The argv of the resume run names a captured session id: it is scrubbed with the same map as the
# goldens, so provenance and goldens speak of one session.
text = json.dumps(provenance, indent=2) + "\n"
for value in sorted(scrubbed, key=len, reverse=True):
    text = text.replace(value, scrubbed[value])
text = HOME_RE.sub(captureHome, text)
verify("provenance.json", text)
for name, body in {**goldens, "provenance.json": text}.items():
    open(os.path.join(out, name), "w").write(body)
print("wrote %d goldens + provenance.json" % len(goldens))
PY
log "done"
