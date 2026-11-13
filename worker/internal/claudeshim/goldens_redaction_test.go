package claudeshim

import (
	"encoding/json"
	"fmt"
	"io/fs"
	"regexp"
	"strings"
	"testing"
)

// The captures come off a real machine and a real account, and goldens/capture.sh redacts the
// account's content before it writes a golden. This checks the committed bytes again, apart from the
// script, so a gap in it is not a gap here: it keys on the prefix every connector reference carries
// rather than on the name after it, and on every value a redacted attachment holds rather than on
// its strings.

// redactedAttachments are the attachment types capture.sh blanks whole (its REDACTED_ATTACHMENTS).
var redactedAttachments = map[string]bool{"prompt_snapshot": true, "session_context": true, "instructions": true}

// redactedRecords are the request-snapshot record types capture.sh blanks the payload of, by the key
// it sits under (its REDACTED_RECORDS).
var redactedRecords = map[string]string{"api-request-shape": "shape", "api-request-blob": "message"}

// connectorSynthetics pairs each prefix a connector reference carries with the only continuation the
// redaction leaves after it: the synthetic, then a character no name continues with.
var connectorSynthetics = []struct {
	prefix    string
	synthetic *regexp.Regexp
}{
	{"mcp__claude_ai_", regexp.MustCompile(`^connector_[0-9]{2}__tool_[0-9]{4}([^A-Za-z0-9_-]|$)`)},
	{"claude.ai ", regexp.MustCompile(`^connector [0-9]{2}([^A-Za-z0-9]|$)`)},
}

// liveValues returns every value under node other than its type's zero, each `type` holding a string
// aside: what a blanked payload must no longer hold. A tool schema's property named `type` holds an
// object, which is payload like any other.
func liveValues(node any) []any {
	var live []any
	switch node := node.(type) {
	case map[string]any:
		for key, value := range node {
			if _, names := value.(string); key != "type" || !names {
				live = append(live, liveValues(value)...)
			}
		}
	case []any:
		for _, value := range node {
			live = append(live, liveValues(value)...)
		}
	case string:
		if node != "" {
			live = append(live, node)
		}
	case bool:
		if node {
			live = append(live, node)
		}
	case json.Number:
		if value, err := node.Float64(); err != nil || value != 0 {
			live = append(live, node)
		}
	}
	return live
}

// eachObject calls visit on every JSON object under node, node included.
func eachObject(node any, visit func(map[string]any)) {
	switch node := node.(type) {
	case map[string]any:
		visit(node)
		for _, value := range node {
			eachObject(value, visit)
		}
	case []any:
		for _, value := range node {
			eachObject(value, visit)
		}
	}
}

// accountContent reports what of the capture account a golden still carries: a connector reference
// that does not continue as the synthetic, a live value in a redacted attachment or in the
// `rendered` prose its record repeats it as, and a live value in a request-snapshot payload.
func accountContent(text string, records []map[string]any) []string {
	var found []string
	for _, connector := range connectorSynthetics {
		for rest := text; ; {
			at := strings.Index(rest, connector.prefix)
			if at < 0 {
				break
			}
			rest = rest[at+len(connector.prefix):]
			if !connector.synthetic.MatchString(rest) {
				found = append(found, fmt.Sprintf("a live connector name: %.60s", connector.prefix+rest))
			}
		}
	}
	for _, record := range records {
		eachObject(record, func(object map[string]any) {
			if kind := recordString(object, "type"); redactedAttachments[kind] {
				for _, value := range liveValues(object) {
					found = append(found, fmt.Sprintf("a live %s value: %.60v", kind, value))
				}
			}
			attachment, _ := object["attachment"].(map[string]any)
			if kind := recordString(attachment, "type"); redactedAttachments[kind] {
				for _, value := range liveValues(object["rendered"]) {
					found = append(found, fmt.Sprintf("a live value in a %s record's rendered prose: %.60v", kind, value))
				}
			}
			kind := recordString(object, "type")
			if payload, redacted := redactedRecords[kind]; redacted {
				for _, value := range liveValues(object[payload]) {
					found = append(found, fmt.Sprintf("a live value in a %s record's %s: %.60v", kind, payload, value))
				}
			}
		})
	}
	return found
}

// TestCapturedGoldensCarryNoAccountContent asserts no committed golden still names one of the
// capture account's connectors or holds a redacted attachment's payload.
func TestCapturedGoldensCarryNoAccountContent(t *testing.T) {
	entries, err := fs.ReadDir(goldenFS, "goldens")
	if err != nil {
		t.Fatalf("listing the goldens: %v", err)
	}
	for _, entry := range entries {
		name := entry.Name()
		body, err := Golden(name)
		if err != nil {
			t.Fatalf("reading golden %s: %v", name, err)
		}
		records, err := goldenRecords(name)
		if err != nil {
			t.Fatalf("decoding golden %s: %v", name, err)
		}
		for _, finding := range accountContent(string(body), records) {
			t.Errorf("%s still carries %s", name, finding)
		}
	}
}

// TestAccountContentCatchesWhatARedactionMisses holds the check to the shapes capture.sh's own
// patterns once let through, so the committed goldens passing it is not the check being blind — and
// to the redacted shapes a golden legitimately carries, so it does not refuse those.
func TestAccountContentCatchesWhatARedactionMisses(t *testing.T) {
	cases := []struct {
		name  string
		line  string
		leaks bool
	}{
		{"a connector named inside a sentence",
			`{"type":"system","message":"MCP server claude.ai Trello Board failed to connect"}`, true},
		{"a connector token carrying a character outside \\w",
			`{"type":"system","tools":["mcp__claude_ai_Google-Drive__search"]}`, true},
		{"a number in a session_context",
			`{"type":"attachment","attachment":{"type":"session_context","context":{"orgId":12345}}}`, true},
		{"a flag in a prompt_snapshot",
			`{"type":"attachment","attachment":{"type":"prompt_snapshot","tools":[{"strict":true}]}}`, true},
		{"a tool schema's property named type in a prompt_snapshot",
			`{"type":"attachment","attachment":{"type":"prompt_snapshot","tools":[{"input_schema":{"type":"","properties":{"type":{"description":"What kind of feedback this is.","type":"string"}}}}]}}`, true},
		{"prose rendered from an instructions attachment",
			`{"type":"attachment","attachment":{"type":"instructions","files":[]},"rendered":[{"content":"policy"}]}`, true},
		{"the messages a request snapshot records",
			`{"type":"api-request-blob","hash":"3d94","message":{"role":"user","content":[{"type":"text","text":"The user's email address is someone@example.com."}]}}`, true},
		{"the system prompt a request snapshot records",
			`{"type":"api-request-shape","shapeHash":"c063","shape":{"system":[{"type":"text","text":"You are Claude Code"}],"tools":[]}}`, true},
		{"a blanked request snapshot",
			`{"type":"api-request-blob","hash":"3d94","message":{"role":"","content":[{"type":"text","text":""}]}}`, false},
		{"the synthetics, inside a sentence and out",
			`{"type":"system","tools":["mcp__claude_ai_connector_01__tool_0001"],"message":"claude.ai connector 02 needs auth"}`, false},
		{"a blanked attachment",
			`{"type":"attachment","attachment":{"type":"session_context","context":{"userEmail":"","orgId":0,"paid":false,"note":null}},"rendered":[{"content":""}]}`, false},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			decoder := json.NewDecoder(strings.NewReader(c.line))
			decoder.UseNumber()
			var record map[string]any
			if err := decoder.Decode(&record); err != nil {
				t.Fatalf("decoding the case: %v", err)
			}
			found := accountContent(c.line, []map[string]any{record})
			if c.leaks && len(found) == 0 {
				t.Error("the check found nothing")
			}
			if !c.leaks && len(found) != 0 {
				t.Errorf("the check refused a redacted shape: %v", found)
			}
		})
	}
}
