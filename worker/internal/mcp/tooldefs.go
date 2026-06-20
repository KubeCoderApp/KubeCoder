package mcp

import (
	_ "embed"
	"encoding/json"
	"fmt"
)

// toolDefsJSON is the generated tool-definition artifact, embedded so the MCP server advertises
// the two tools verbatim — name/description/argument-schema from the embedded JSON, never
// re-typed as Go literals. The canonical source of truth is internal/contracts/tooldefs.json
// (emitted by the slice-001 codegen and drift-gated in CI); go:embed cannot reach across a
// package directory, so this is a byte-identical copy kept here for embedding. A guard test
// (TestEmbeddedToolDefsMatchContracts) asserts this copy stays byte-equal to the canonical
// artifact, so it can never silently drift.
//
//go:embed tooldefs.json
var toolDefsJSON []byte

// toolDef is one parsed tool definition. argumentSchema stays raw json.RawMessage so it is
// served byte-for-byte as the tool's InputSchema (the "serve verbatim" mechanism).
type toolDef struct {
	Name           string          `json:"name"`
	Description    string          `json:"description"`
	ArgumentSchema json.RawMessage `json:"argumentSchema"`
}

// parseToolDefs decodes the embedded tooldefs.json into the per-tool defs used to register the
// MCP tools. It fails loudly on malformed embedded JSON (a build/drift bug, not a runtime input).
func parseToolDefs() ([]toolDef, error) {
	var defs []toolDef
	if err := json.Unmarshal(toolDefsJSON, &defs); err != nil {
		return nil, fmt.Errorf("parse embedded tooldefs.json: %w", err)
	}
	return defs, nil
}
