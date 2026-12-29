package main

import (
	"errors"
	"fmt"
	"slices"
	"strings"
	"testing"
)

// An assistant's CLI that keeps its servers here and fails at the calls in `broken` (counted from 1).
type fake struct {
	servers map[string]string
	broken  []int
	calls   int
}

func (f *fake) exe(_, _ string, args ...string) (string, error) {
	f.calls++
	if slices.Contains(f.broken, f.calls) {
		return "", errors.New("config is locked")
	}
	name := args[4] // mcp add|remove --scope user <name>, or mcp remove <name> --scope user
	if args[1] == "remove" {
		name = args[2]
		if _, ok := f.servers[name]; !ok {
			return "", errors.New("No user-scoped MCP server found with name: " + name)
		}
		delete(f.servers, name)
		return "Removed", nil
	}
	if _, ok := f.servers[name]; ok {
		text := "MCP server " + name + " already exists in user config"
		return text, errors.New(text)
	}
	f.servers[name] = args[len(args)-1]
	return "Added", nil
}

func TestAddLeavesAWorkingEntry(t *testing.T) {
	wasLocate, wasExe := locate, exe
	defer func() { locate, exe = wasLocate, wasExe }()
	locate = func(string) string { return "claude" }
	command := []string{"docker", "exec", "-i", "c", "python", "-m", "app.mcp_stdio", "--profile", "new"}
	long := strings.Repeat("x", 64)
	for _, name := range []string{"web", long} {
		beside := name + "-new"
		if name == long {
			beside = name[:60] + "-new"
		}
		cases := []struct {
			what   string
			before map[string]string
			broken []int
			ok     bool
			left   map[string]string
			says   string
		}{
			{"new", map[string]string{}, nil, true, map[string]string{name: "new"}, ""},
			{"new, fails", map[string]string{}, []int{1}, false, map[string]string{}, "locked"},
			{"exists", map[string]string{name: "old"}, nil, true, map[string]string{name: "new"}, ""},
			{"exists, and one a cut-off run left", map[string]string{name: "old", beside: "older"}, nil, true, map[string]string{name: "new"}, ""},
			{"the one beside fails", map[string]string{name: "old"}, []int{2}, false, map[string]string{name: "old"}, name + " is unchanged"},
			{"the old one stays", map[string]string{name: "old"}, []int{3}, false, map[string]string{name: "old"}, "couldn't be replaced"},
			{"the second add fails", map[string]string{name: "old"}, []int{4}, false, map[string]string{beside: "new"}, "registered as " + beside},
			{"the extra one stays", map[string]string{name: "old"}, []int{5}, true, map[string]string{name: "new", beside: "new"}, ""},
		}
		for _, c := range cases {
			f := &fake{servers: c.before, broken: c.broken}
			exe = f.exe
			r := add("claude", name, "", nil, command)
			if r.OK != c.ok || fmt.Sprint(f.servers) != fmt.Sprint(c.left) || !strings.Contains(r.Message, c.says) {
				t.Errorf("%s: ok %v, left %v, %q", c.what, r.OK, f.servers, r.Message)
			}
		}
	}
}
