package mcp

import (
	"encoding/json"
	"fmt"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// toolDef is one parsed tool definition. argumentSchema stays raw json.RawMessage so it is
// served byte-for-byte as the tool's InputSchema (the "serve verbatim" mechanism).
type toolDef struct {
	Name           string          `json:"name"`
	Description    string          `json:"description"`
	ArgumentSchema json.RawMessage `json:"argumentSchema"`
}

// parseToolDefs decodes the canonical tool-definition bytes imported from the contracts package
// (contracts.ToolDefsJSON) into the per-tool defs used to register the MCP tools. It fails loudly
// on malformed JSON (a build/drift bug, not a runtime input).
func parseToolDefs() ([]toolDef, error) {
	var defs []toolDef
	if err := json.Unmarshal(contracts.ToolDefsJSON, &defs); err != nil {
		return nil, fmt.Errorf("parse contracts tool defs: %w", err)
	}
	return defs, nil
}
