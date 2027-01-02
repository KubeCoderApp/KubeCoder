package main

import (
	"go/ast"
	"go/parser"
	"go/token"
	"io/fs"
	"net"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/localclient"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/mcp"
)

// Every container of an environment's pod shares one network namespace, so a repository's program
// on a number the worker listens on collides with it. The manifest model refuses a repository that
// declares a number from contracts.ReservedPortFirst to contracts.ReservedPortLast (D134), and the
// test here holds the worker's own numbers to that range. It reads them out of the module's source,
// so that a listener added later is held to it as well. The end of the range is for the HTTPS of a
// repository's ports: the controller hands those numbers out, and no listener of the worker's own
// takes one.

// localAddress is an address of the pod's own with its port written out, a URL or a bare one.
var localAddress = regexp.MustCompile(`^(?:https?://)?(?:127\.0\.0\.1|0\.0\.0\.0|localhost|\[::1?\])?:(\d+)`)

// ownPorts is every port number the module's production code under root writes out, with the places
// that do: a constant or variable named …Port, and a string that begins with a local address.
// internaltest holds test fixtures alone.
func ownPorts(t *testing.T, root string) map[int][]string {
	t.Helper()
	found := map[int][]string{}
	files := token.NewFileSet()
	add := func(pos token.Pos, number string) {
		port, err := strconv.Atoi(number)
		if err != nil {
			t.Fatalf("%s: port %q: %v", files.Position(pos), number, err)
		}
		found[port] = append(found[port], files.Position(pos).String())
	}
	err := filepath.WalkDir(root, func(path string, entry fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if entry.IsDir() && entry.Name() == "internaltest" {
			return filepath.SkipDir
		}
		if entry.IsDir() || filepath.Ext(path) != ".go" || strings.HasSuffix(path, "_test.go") {
			return nil
		}
		file, err := parser.ParseFile(files, path, nil, parser.SkipObjectResolution)
		if err != nil {
			return err
		}
		ast.Inspect(file, func(node ast.Node) bool {
			switch node := node.(type) {
			case *ast.ValueSpec:
				for i, value := range node.Values {
					number, ok := value.(*ast.BasicLit)
					if ok && number.Kind == token.INT && strings.HasSuffix(node.Names[i].Name, "Port") {
						add(number.Pos(), number.Value)
					}
				}
			case *ast.BasicLit:
				if node.Kind != token.STRING {
					return true
				}
				text, err := strconv.Unquote(node.Value)
				if err != nil {
					t.Fatalf("%s: %v", files.Position(node.Pos()), err)
				}
				if match := localAddress.FindStringSubmatch(text); match != nil {
					add(node.Pos(), match[1])
				}
			}
			return true
		})
		return nil
	})
	if err != nil {
		t.Fatalf("read the module's source: %v", err)
	}
	return found
}

func TestWorkersOwnPortsAreOnesARepositoryCannotDeclare(t *testing.T) {
	found := ownPorts(t, filepath.Join("..", ".."))

	portOf := func(addr string) int {
		_, port, err := net.SplitHostPort(addr)
		if err != nil {
			t.Fatalf("address %q: %v", addr, err)
		}
		number, err := strconv.Atoi(port)
		if err != nil {
			t.Fatalf("address %q: %v", addr, err)
		}
		return number
	}
	for listener, port := range map[string]int{
		"control API":      config.DefaultControlPort,
		"session listener": portOf(localclient.LocalAddr),
		"MCP server":       portOf(mcp.MCPAddr),
		"web editor gate":  config.DefaultEditorGatePort,
	} {
		if len(found[port]) == 0 {
			t.Errorf("the source scan missed the port of the %s, %d, so it can miss the next listener too", listener, port)
		}
	}

	for port, places := range found {
		if port < contracts.ReservedPortFirst || port > contracts.ReservedPortLast {
			t.Errorf("port %d (%s) is outside %d-%d, so a repository can declare it: take a number in that range",
				port, strings.Join(places, ", "), contracts.ReservedPortFirst, contracts.ReservedPortLast)
		}
		if port >= contracts.HttpsPortFirst && port <= contracts.HttpsPortLast {
			t.Errorf("port %d (%s) is one that the controller hands out for the HTTPS of a repository's port: take a number below %d",
				port, strings.Join(places, ", "), contracts.HttpsPortFirst)
		}
	}
}
