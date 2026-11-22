// Package headless is the worker's headless Claude-session engine (slice 075): a second session
// kind, beside the tmux session.Manager, that drives a `claude` subprocess over stream-json stdin
// with a queue-less status machine, a replayable on-disk condensed log, an interrupt-as-kill, and a
// 1h idle reaper. It holds session state across calls (continuity via
// `--resume`); the driven process is not required to stay warm and does NOT survive a pod restart
// (headless state is process-lifetime, never persisted to the durable registry).
//
// This file is the condenser: a Go port of claude_session.py's StreamProcessor (stream-json events
// → condensed, human-readable log lines with elapsed stamps). It is ported, not reused — the Python
// script is retired by this slice's tail. Behaviour matches the reference so `kc session` mirrors
// claude_session.py's output.
package headless

import (
	"encoding/json"
	"fmt"
	"path"
	"strconv"
	"strings"
	"time"
)

// streamProcessor condenses stream-json events into human-readable log lines with elapsed stamps.
// It is stateful across a turn (agent names, pending tool ids, the start instant) so a fresh one is
// built per turn. now is injected so tests drive the elapsed stamps deterministically.
type streamProcessor struct {
	agents       map[string]string
	pendingTools map[string]string
	now          func() time.Time
	start        time.Time
	started      bool
}

func newStreamProcessor(now func() time.Time) *streamProcessor {
	return &streamProcessor{
		agents:       map[string]string{},
		pendingTools: map[string]string{},
		now:          now,
	}
}

// elapsed returns the "[Ns]" / "[NmSSs]" stamp since the first call (port of _elapsed).
func (p *streamProcessor) elapsed() string {
	if !p.started {
		p.start = p.now()
		p.started = true
	}
	secs := int(p.now().Sub(p.start).Seconds())
	m, s := secs/60, secs%60
	if m > 0 {
		return fmt.Sprintf("[%dm%02ds]", m, s)
	}
	return fmt.Sprintf("[%ds]", s)
}

func (p *streamProcessor) agentPrefix(taskID string) string {
	name := p.agents[taskID]
	if name == "" {
		name = "agent"
	}
	return fmt.Sprintf("[subagent: %s] ", name)
}

// processLine parses one raw stream-json line and returns 0+ condensed log lines (port of
// StreamProcessor.process_line). A blank or non-JSON line yields nothing.
func (p *streamProcessor) processLine(raw string) []string {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return nil
	}
	var obj map[string]any
	if err := json.Unmarshal([]byte(raw), &obj); err != nil {
		return nil
	}

	typ := getStr(obj, "type")
	subtype := getStr(obj, "subtype")
	ts := p.elapsed()

	switch {
	case typ == "system" && subtype == "init":
		model := getStr(obj, "model")
		if model == "" {
			model = "unknown"
		}
		return []string{fmt.Sprintf("%s [init] Session started (%s)", ts, model)}

	case typ == "system" && subtype == "task_started":
		taskID := getStr(obj, "task_id")
		desc := getStr(obj, "description")
		if desc == "" {
			desc = "agent"
		}
		p.agents[taskID] = desc
		return nil

	case typ == "system" && subtype == "task_progress":
		prefix := p.agentPrefix(getStr(obj, "task_id"))
		desc := getStr(obj, "description")
		usage := getMap(obj, "usage")
		tools := int(getFloat(usage, "tool_uses"))
		return []string{fmt.Sprintf("%s %s[progress] %s (%d tools)", ts, prefix, truncate(desc, 80), tools)}

	case typ == "system" && subtype == "task_notification":
		prefix := p.agentPrefix(getStr(obj, "task_id"))
		status := getStr(obj, "status")
		if status == "" {
			status = "unknown"
		}
		usage := getMap(obj, "usage")
		duration := getFloat(usage, "duration_ms")
		tools := int(getFloat(usage, "tool_uses"))
		return []string{fmt.Sprintf("%s %s[agent] %s (%s, %d tools)", ts, prefix, status, formatDuration(duration), tools)}

	case typ == "assistant":
		if getStr(obj, "parent_tool_use_id") != "" {
			return nil // sub-agent output is suppressed
		}
		var lines []string
		for _, b := range getSlice(getMap(obj, "message"), "content") {
			block, _ := b.(map[string]any)
			if block == nil {
				continue
			}
			switch getStr(block, "type") {
			case "text":
				lines = append(lines, fmt.Sprintf("%s [text] %s", ts, truncate(getStr(block, "text"), 80)))
			case "tool_use":
				name := getStr(block, "name")
				p.pendingTools[getStr(block, "id")] = name
				desc := toolDescription(name, getMap(block, "input"))
				lines = append(lines, fmt.Sprintf("%s [tool_use: %s] %s", ts, name, desc))
			}
		}
		return lines

	case typ == "user" && getStr(obj, "parent_tool_use_id") == "":
		var lines []string
		for _, b := range getSlice(getMap(obj, "message"), "content") {
			block, _ := b.(map[string]any)
			if block == nil {
				continue
			}
			if getStr(block, "type") == "tool_result" && getBool(block, "is_error") {
				toolName := p.pendingTools[getStr(block, "tool_use_id")]
				if toolName == "" {
					toolName = "unknown"
				}
				lines = append(lines, fmt.Sprintf("%s [tool_error: %s] %s", ts, toolName, truncate(errText(block["content"]), 80)))
			}
		}
		return lines

	case typ == "rate_limit_event":
		info := getMap(obj, "rate_limit_info")
		status := getStr(info, "status")
		if status != "allowed" {
			if status == "" {
				status = "unknown"
			}
			return []string{fmt.Sprintf("%s [rate_limit] %s", ts, status)}
		}
		return nil

	case typ == "result":
		// Both outcomes carry the result's text under the same truncation, so the log does not
		// disagree with the reply the turn carries.
		outcome := "Done"
		if getBool(obj, "is_error") {
			outcome = "Failed"
		}
		entry := fmt.Sprintf("%s [result] %s (%s)", ts, outcome, formatDuration(getFloat(obj, "duration_ms")))
		if text := truncate(getStr(obj, "result"), 80); text != "" {
			entry += ": " + text
		}
		return []string{entry}
	}
	return nil
}

// nudgeLine is the log line for the worker's nudge, naming the running tasks it asked the model
// about.
func (p *streamProcessor) nudgeLine(tasks []namedTask) string {
	named := make([]string, len(tasks))
	for i, k := range tasks {
		named[i] = fmt.Sprintf("%s (%s)", k.id, truncate(k.description, 80))
	}
	return fmt.Sprintf("%s [nudge] Asked the model to stop or keep tasks still running: %s", p.elapsed(), strings.Join(named, ", "))
}

// receivedLine is the log line for an opted-in message the worker writes into the running turn.
func (p *streamProcessor) receivedLine(message string) string {
	return fmt.Sprintf("%s [received] Took a message into the running turn: %s", p.elapsed(), truncate(message, 80))
}

// toolDescription humanises a tool_use into a short description (port of _tool_description).
func toolDescription(name string, inp map[string]any) string {
	switch name {
	case "Bash":
		if desc := getStr(inp, "description"); desc != "" {
			return desc
		}
		return truncate(getStr(inp, "command"), 80)
	case "Read":
		parts := []string{posixBase(getStr(inp, "file_path"))}
		if truthy(inp["offset"]) || truthy(inp["limit"]) {
			start := 1
			if o, ok := intVal(inp["offset"]); ok {
				start = o
			}
			if l, ok := intVal(inp["limit"]); ok && l != 0 {
				parts = append(parts, fmt.Sprintf("lines %d-%d", start, start+l-1))
			} else {
				parts = append(parts, fmt.Sprintf("from line %d", start))
			}
		}
		if len(parts) == 1 {
			return parts[0]
		}
		return fmt.Sprintf("%s (%s)", parts[0], parts[1])
	case "Grep":
		pattern := truncate(getStr(inp, "pattern"), 50)
		if base := posixBase(getStr(inp, "path")); base != "" {
			return fmt.Sprintf("%q in %s", pattern, base)
		}
		return fmt.Sprintf("%q", pattern)
	case "Glob", "Write", "Edit":
		p := getStr(inp, "file_path")
		if p == "" {
			p = getStr(inp, "pattern")
		}
		if p != "" {
			return posixBase(p)
		}
		return name
	case "Agent":
		if v, ok := inp["description"]; ok {
			return asString(v)
		}
		return "subagent"
	}
	return name
}

// formatDuration ports _format_duration: sub-second in ms, else one-decimal seconds.
func formatDuration(ms float64) string {
	if ms < 1000 {
		return fmt.Sprintf("%.0fms", ms)
	}
	return fmt.Sprintf("%.1fs", ms/1000)
}

// truncate ports _truncate: newlines→spaces, trim, ellipsis past maxLen (rune-counted).
func truncate(text string, maxLen int) string {
	text = strings.TrimSpace(strings.ReplaceAll(text, "\n", " "))
	r := []rune(text)
	if len(r) <= maxLen {
		return text
	}
	return string(r[:maxLen-1]) + "…"
}

// posixBase is PurePosixPath(p).name: the basename, or "" for an empty path.
func posixBase(p string) string {
	if p == "" {
		return ""
	}
	return path.Base(p)
}

// errText ports the tool_result error-content flattening: a string verbatim, a list joins its text
// blocks, anything else is stringified.
func errText(content any) string {
	switch c := content.(type) {
	case string:
		return c
	case []any:
		var parts []string
		for _, b := range c {
			bm, _ := b.(map[string]any)
			if bm != nil && getStr(bm, "type") == "text" {
				parts = append(parts, getStr(bm, "text"))
			}
		}
		return strings.Join(parts, " ")
	default:
		return fmt.Sprintf("%v", content)
	}
}

// --- untyped-JSON accessors (stream-json is decoded into map[string]any) ---

func asString(v any) string { s, _ := v.(string); return s }

func getStr(m map[string]any, k string) string { return asString(m[k]) }

func getMap(m map[string]any, k string) map[string]any {
	mm, _ := m[k].(map[string]any)
	return mm
}

func getSlice(m map[string]any, k string) []any {
	s, _ := m[k].([]any)
	return s
}

func getFloat(m map[string]any, k string) float64 {
	f, _ := m[k].(float64)
	return f
}

func getBool(m map[string]any, k string) bool {
	b, _ := m[k].(bool)
	return b
}

func truthy(v any) bool {
	switch n := v.(type) {
	case nil:
		return false
	case float64:
		return n != 0
	case string:
		return n != ""
	case bool:
		return n
	default:
		return true
	}
}

func intVal(v any) (int, bool) {
	switch n := v.(type) {
	case float64:
		return int(n), true
	case string:
		if i, err := strconv.Atoi(n); err == nil {
			return i, true
		}
	}
	return 0, false
}
