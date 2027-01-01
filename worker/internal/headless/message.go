package headless

import (
	"encoding/json"
	"fmt"
	"strings"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// messageLinePrefix opens a message line in the condensed log. Every condensed line opens on its
// elapsed stamp (`[12s]`, `[1m05s]`), so none opens on this prefix.
const messageLinePrefix = "[message] "

// messageRecord is a message line's payload, JSON-encoded after the prefix so the message's text
// stays on one line: the log is split on `\n`.
type messageRecord struct {
	Text  string `json:"text"`
	Final bool   `json:"final"`
	Turn  int    `json:"turn"`
}

// messageLine is the condensed-log line that carries one settled message.
func messageLine(rec messageRecord) string {
	data, err := json.Marshal(rec)
	if err != nil {
		panic(err) // three plain fields always marshal
	}
	return messageLinePrefix + string(data)
}

// isMessageLine reports whether a log line is a message line rather than a condensed one.
func isMessageLine(line string) bool { return strings.HasPrefix(line, messageLinePrefix) }

// lineEvent is the response-stream frame one log line replays as: a message line becomes its
// `message` frame, any other line a `log` frame, each carrying the offset after the line.
func lineEvent(la lineAt) (Event, error) {
	if !isMessageLine(la.text) {
		return Event{Kind: EventLog, Log: contracts.LogEvent{Line: la.text, Offset: int(la.offset)}}, nil
	}
	var rec messageRecord
	if err := json.Unmarshal([]byte(la.text[len(messageLinePrefix):]), &rec); err != nil {
		return Event{}, fmt.Errorf("message line at offset %d: %w", la.offset, err)
	}
	return Event{Kind: EventMessage, Message: contracts.MessageEvent{
		Text: rec.Text, Final: rec.Final, Turn: rec.Turn, Offset: int(la.offset),
	}}, nil
}

// messageSettler turns a turn's main-thread assistant messages into message lines. Claude emits one
// `assistant` event per content block, and the blocks of one message share its `message.id`, so the
// settler gathers a message's text blocks under that id and frames the message once, whole — save a
// text block after the message's own tool call, which has settled it and is framed apart. Whether
// a message is final is known only from a later event, so its text is held until the event that
// settles it: the message's own tool call (not final), or a `result` carrying its text (final). A
// result can trail its message past later messages, so a result settles the oldest held message
// whose text is the result's, wherever it stands in the queue. Held messages the turn's end finds
// settle not final.
//
// Message lines follow the reply's rule for the worker's exchange with the session
// (turnTracker.omitsFromReply): a message settled by a result the reply leaves out is left out, as
// is any message of the turn known to be the nudge's, and any whose whole text is WAITING once a
// nudge has been written.
type messageSettler struct {
	turn int
	held []*heldMessage

	// events counts the assistant events seen, keying a message that carries no id to its own event.
	events int
}

// heldMessage is one main-thread message whose text is waiting for the event that settles it.
type heldMessage struct {
	key  string
	text strings.Builder

	// nudgeTurn is whether the message was written in the turn known to be the nudge's.
	nudgeTurn bool
}

func newMessageSettler(turn int) *messageSettler { return &messageSettler{turn: turn} }

// observe feeds one parsed stream-json event and returns the message lines it settles. omit is the
// reply's verdict on a `result` event (turnTracker.omitsFromReply). Judged before tracker observes
// the same event, as omitsFromReply is.
func (m *messageSettler) observe(obj map[string]any, omit bool, tracker *turnTracker) []string {
	switch getStr(obj, "type") {
	case "assistant":
		if getStr(obj, "parent_tool_use_id") != "" {
			return nil // a sub-agent's message
		}
		m.events++
		msg := getMap(obj, "message")
		key := getStr(msg, "id")
		if key == "" {
			key = fmt.Sprintf("event %d", m.events)
		}
		var lines []string
		for _, b := range getSlice(msg, "content") {
			block, _ := b.(map[string]any)
			switch getStr(block, "type") {
			case "text":
				if text := getStr(block, "text"); text != "" {
					m.hold(key, tracker.nudgeTurn).text.WriteString(text)
				}
			case "tool_use":
				if i := m.find(func(h *heldMessage) bool { return h.key == key }); i >= 0 {
					lines = append(lines, m.settle(i, false, false, tracker)...)
				}
			}
		}
		return lines

	case "result":
		text := getStr(obj, "result")
		if i := m.find(func(h *heldMessage) bool { return h.text.String() == text }); i >= 0 {
			return m.settle(i, true, omit, tracker)
		}
	}
	return nil
}

// end settles every message still held, not final, in the order they were written.
func (m *messageSettler) end(tracker *turnTracker) []string {
	var lines []string
	for len(m.held) > 0 {
		lines = append(lines, m.settle(0, false, false, tracker)...)
	}
	return lines
}

// hold returns the held message under key, holding a new one when none is.
func (m *messageSettler) hold(key string, nudgeTurn bool) *heldMessage {
	if i := m.find(func(h *heldMessage) bool { return h.key == key }); i >= 0 {
		return m.held[i]
	}
	h := &heldMessage{key: key, nudgeTurn: nudgeTurn}
	m.held = append(m.held, h)
	return h
}

// find is the index of the oldest held message match accepts, or -1.
func (m *messageSettler) find(match func(*heldMessage) bool) int {
	for i, h := range m.held {
		if match(h) {
			return i
		}
	}
	return -1
}

// settle releases the held message at i and returns its line, or none when the message stays out
// as part of the worker's exchange with the session.
func (m *messageSettler) settle(i int, final, omit bool, tracker *turnTracker) []string {
	h := m.held[i]
	m.held = append(m.held[:i], m.held[i+1:]...)
	text := h.text.String()
	if omit || h.nudgeTurn || (tracker.nudged && strings.TrimSpace(text) == nudgeWaiting) {
		return nil
	}
	return []string{messageLine(messageRecord{Text: text, Final: final, Turn: m.turn})}
}
