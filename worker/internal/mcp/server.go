package mcp

import (
	"net/http"

	mcpsdk "github.com/modelcontextprotocol/go-sdk/mcp"
	"github.com/pvginkel/KubeCoder/worker/internal/runtime"
)

// serverName / serverVersion identify the worker's MCP server in the protocol handshake.
const (
	serverName    = "kubecoder-worker"
	serverVersion = "1"
)

// handlerFor maps a tool name to its handler factory. Registration is driven from the parsed
// tooldefs (the names/descriptions/schemas come verbatim from the tool-definition bytes imported
// from the contracts package); this map binds the behaviour for each advertised name. A tool def
// with no matching handler is a build error caught by NewServer.
func handlerFor(name string, rt *runtime.Runtime) mcpsdk.ToolHandler {
	switch name {
	case "notification":
		return notificationHandler(rt)
	case "clear":
		return clearHandler(rt)
	default:
		return nil
	}
}

// NewServer builds the worker's MCP server, registering exactly the tools parsed from the
// tool-definition bytes imported from the contracts package via the low-level Server.AddTool —
// each tool's name, description, and InputSchema (raw JSON) come straight from the parsed defs
// (served verbatim). Returns an error if the imported defs are malformed or carry a tool with no
// handler.
func NewServer(rt *runtime.Runtime) (*mcpsdk.Server, error) {
	defs, err := parseToolDefs()
	if err != nil {
		return nil, err
	}

	srv := mcpsdk.NewServer(&mcpsdk.Implementation{Name: serverName, Version: serverVersion}, nil)
	for _, d := range defs {
		h := handlerFor(d.Name, rt)
		if h == nil {
			return nil, &unhandledToolError{name: d.Name}
		}
		srv.AddTool(&mcpsdk.Tool{
			Name:        d.Name,
			Description: d.Description,
			InputSchema: d.ArgumentSchema,
		}, h)
	}
	return srv, nil
}

// NewHandler builds the MCP Streamable HTTP handler the worker binds on the loopback MCP
// listener. The same server instance is served for every request (the per-request HTTP header —
// the calling-session header — reaches the tool handler via the request's Extra.Header).
func NewHandler(rt *runtime.Runtime) (http.Handler, error) {
	srv, err := NewServer(rt)
	if err != nil {
		return nil, err
	}
	return mcpsdk.NewStreamableHTTPHandler(func(*http.Request) *mcpsdk.Server { return srv }, nil), nil
}

// unhandledToolError reports a tool def in the imported contracts artifact that has no registered
// handler.
type unhandledToolError struct{ name string }

func (e *unhandledToolError) Error() string {
	return "mcp: tool def " + e.name + " has no registered handler"
}
