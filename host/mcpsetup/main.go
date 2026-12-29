// pierside-mcp-setup registers Pierside's MCP server with AI coding assistants (Claude Code, Devin
// CLI) on the user's computer, so the AI access page can do it with one click. Rancher Desktop
// ships it with the extension (metadata.json "host" binaries) and runs it for the UI
// (ddClient.extension.host.cli.exec). It runs the assistant's own CLI, which writes its own
// configuration; Pierside never edits those files itself.
//
//	pierside-mcp-setup find                                  which assistants are installed
//	pierside-mcp-setup add <claude|devin> <name> [--dir <folder>] [--env PIERSIDE_MCP_TOKEN=…] [--env WSLENV=PIERSIDE_MCP_TOKEN/u] -- docker … | wsl.exe -d <distro> --exec docker …
//	                                                         register (replacing an entry of that name)
//	pierside-mcp-setup remove <claude|devin> <name> [--dir <folder>]
//	                                                         unregister (for the user, or for that folder)
//	pierside-mcp-setup credentials get [--wsl <distro>] <server>…
//	                                                         the user's docker logins for those registries (creds.go)
//
// For the user ("all projects" scope), or with --dir only for that project folder: the assistant's
// command then runs in the folder with its default scope, which keeps the entry in the user's own
// configuration for that folder rather than in a file inside it. It prints one JSON object and exits
// 0, so the caller reads the outcome from "ok" rather than from an exception.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"time"
)

type result struct {
	OK      bool              `json:"ok"`
	Message string            `json:"message,omitempty"`
	Output  string            `json:"output,omitempty"`
	Path    string            `json:"path,omitempty"`
	Found   map[string]string `json:"found,omitempty"`
}

var clients = map[string]struct {
	label string
	scope []string // the "for the user" flag of `mcp add` / `mcp remove`
}{
	"claude": {"Claude Code", []string{"--scope", "user"}},
	"devin":  {"Devin CLI", []string{"-s", "user"}},
}

var (
	validName = regexp.MustCompile(`^[A-Za-z0-9_.-]{1,64}$`)
	// What the registered command may contain: `docker exec -i [-e PIERSIDE_MCP_TOKEN] <container>
	// python -m app.mcp_stdio [--profile <id>]`. Plain words only: no quotes, spaces or shell
	// characters, so nothing can be smuggled through a .cmd wrapper's command line.
	validArg = regexp.MustCompile(`^[A-Za-z0-9_.=:/-]{1,200}$`)
	// The environment the assistant starts it with: a token connection's token (never in the command,
	// whose arguments other users of the computer can read), and WSLENV to hand it on into a WSL distro.
	validEnv = regexp.MustCompile(`^(PIERSIDE_MCP_TOKEN=[A-Za-z0-9_-]{1,200}|WSLENV=PIERSIDE_MCP_TOKEN/u)$`)
	// The app's docker context, when the user chose one there (docker's own rule, without the `+`
	// that validArg doesn't take).
	validContext = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$`)
)

func main() {
	var out any
	if len(os.Args) > 1 && os.Args[1] == "credentials" {
		out = credentialsMain(os.Args[2:]) // creds.go
	} else {
		out = run(os.Args[1:])
	}
	data, _ := json.Marshal(out)
	fmt.Println(string(data))
}

func run(args []string) result {
	if len(args) == 0 {
		return result{Message: "usage: find | add <client> <name> -- <command…> | remove <client> <name>"}
	}
	switch args[0] {
	case "find":
		found := map[string]string{}
		for name := range clients {
			if p := locate(name); p != "" {
				found[name] = p
			}
		}
		return result{OK: true, Found: found}
	case "add":
		usage := result{Message: "usage: add <client> <name> [--dir <folder>] -- docker <args…>"}
		if len(args) < 4 {
			return usage
		}
		rest, dir := args[3:], ""
		if rest[0] == "--dir" {
			if len(rest) < 3 {
				return usage
			}
			dir, rest = rest[1], rest[2:]
			if st, err := os.Stat(dir); err != nil || !st.IsDir() || !filepath.IsAbs(dir) {
				return result{Message: "the folder doesn't exist: " + dir}
			}
		}
		var env []string
		for len(rest) >= 2 && rest[0] == "--env" {
			if !validEnv.MatchString(rest[1]) {
				return result{Message: "refusing an unexpected environment variable"}
			}
			env, rest = append(env, rest[1]), rest[2:]
		}
		if len(rest) < 3 || rest[0] != "--" || (rest[1] != "docker" && rest[1] != "wsl.exe") {
			return usage
		}
		for _, a := range rest[1:] {
			if !validArg.MatchString(a) {
				return result{Message: fmt.Sprintf("refusing an unexpected argument: %q", a)}
			}
		}
		if !pierside(rest[1:]) {
			return result{Message: "refusing a command that isn't Pierside's MCP bridge (docker exec -i … python -m app.mcp_stdio)"}
		}
		return add(args[1], args[2], dir, env, rest[1:])
	case "remove":
		dir := ""
		switch {
		case len(args) == 5 && args[3] == "--dir":
			dir = args[4]
			if st, err := os.Stat(dir); err != nil || !st.IsDir() || !filepath.IsAbs(dir) {
				return result{OK: true, Message: "the folder no longer exists: " + dir}
			}
		case len(args) != 3:
			return result{Message: "usage: remove <client> <name> [--dir <folder>]"}
		}
		return remove(args[1], args[2], dir)
	}
	return result{Message: "unknown command " + args[0]}
}

// pierside checks the exact shape of the command to register: `[wsl.exe -d <distro> --exec] docker [--context <name>] exec -i
// [-e PIERSIDE_MCP_TOKEN] <container> python -m app.mcp_stdio [--profile <id>]`. Anything else,
// even made of plain words, could make an assistant start some other docker command on every launch.
// The context is there when the app uses one other than the CLI's current (its own choice).
func pierside(cmd []string) bool {
	// Docker Engine in a WSL distro (Pierside's app on Windows): `wsl.exe -d <distro> --exec docker …`.
	if len(cmd) >= 5 && cmd[0] == "wsl.exe" && cmd[1] == "-d" && cmd[3] == "--exec" {
		if !validContext.MatchString(cmd[2]) || cmd[4] != "docker" {
			return false
		}
		cmd = cmd[4:]
		if len(cmd) >= 2 && cmd[1] == "--context" {
			return false // the distro's own docker uses its own engine
		}
	}
	if len(cmd) >= 3 && cmd[0] == "docker" && cmd[1] == "--context" {
		if !validContext.MatchString(cmd[2]) {
			return false
		}
		cmd = append([]string{"docker"}, cmd[3:]...)
	}
	if len(cmd) < 3 || cmd[0] != "docker" || cmd[1] != "exec" || cmd[2] != "-i" {
		return false
	}
	rest := cmd[3:]
	if len(rest) >= 2 && rest[0] == "-e" {
		if rest[1] != "PIERSIDE_MCP_TOKEN" { // the name only: docker takes the value from its environment
			return false
		}
		rest = rest[2:]
	}
	if len(rest) < 4 || strings.HasPrefix(rest[0], "-") || rest[1] != "python" || rest[2] != "-m" || rest[3] != "app.mcp_stdio" {
		return false
	}
	rest = rest[4:]
	return len(rest) == 0 || (len(rest) == 2 && rest[0] == "--profile" && !strings.HasPrefix(rest[1], "-"))
}

func add(client, name, dir string, env, command []string) result {
	c, ok := clients[client]
	if !ok || !validName.MatchString(name) {
		return result{Message: "unknown assistant or bad name"}
	}
	path := locate(client)
	if path == "" {
		return result{Message: c.label + " isn't installed for this user (" + client + " wasn't found)"}
	}
	scope := c.scope
	if dir != "" {
		scope = nil // the assistant's default: this folder only
	}
	put := func(as string) (string, error) { return exe(dir, path, addArgs(client, as, scope, env, command)...) }
	drop := func(as string) error {
		_, err := exe(dir, path, append([]string{"mcp", "remove", as}, scope...)...)
		return err
	}
	fail := func(output, more string, err error) result {
		return result{Path: path, Output: output, Message: c.label + " couldn't add the server: " + err.Error() + more}
	}
	output, err := put(name)
	if err == nil {
		return result{OK: true, Path: path, Output: output}
	}
	if !exists(output, err) {
		return fail(output, "", err)
	}
	// There is an older entry of the same name (an earlier connection, or one with another token). It goes only
	// once the new one is registered beside it, so that whatever fails or is cut off, a working entry is left.
	beside := name + "-new"
	if len(beside) > 64 {
		beside = name[:60] + "-new"
	}
	out, err := put(beside)
	if err != nil && exists(out, err) { // left by a run that was cut off
		if err = drop(beside); err == nil {
			out, err = put(beside)
		}
	}
	if err != nil {
		return fail(out, ". The earlier entry "+name+" is unchanged", err)
	}
	if err = drop(name); err != nil {
		_ = drop(beside)
		return fail("", ". The earlier entry "+name+" couldn't be replaced", err)
	}
	if output, err = put(name); err != nil {
		return fail(output, ". The connection is registered as "+beside+" instead and works under that name", err)
	}
	if err = drop(beside); err != nil {
		output += "\nThe extra entry " + beside + " couldn't be removed: " + err.Error()
	}
	return result{OK: true, Path: path, Output: output}
}

// exists: the assistant refused `mcp add` because it has a server of that name ("MCP server x already exists in user config").
func exists(output string, err error) bool {
	return strings.Contains(strings.ToLower(output+" "+err.Error()), "already exist")
}

// addArgs is the assistant's `mcp add` command line. Claude Code's -e takes every word up to the next
// option, so there it goes after the name; Devin's documentation puts its options first.
func addArgs(client, name string, scope, env, command []string) []string {
	var vars []string
	for _, e := range env {
		vars = append(vars, "-e", e)
	}
	args := append([]string{"mcp", "add"}, scope...)
	if client == "claude" {
		args = append(append(args, name), vars...)
	} else {
		args = append(append(args, vars...), name)
	}
	return append(append(args, "--"), command...)
}

func remove(client, name, dir string) result {
	c, ok := clients[client]
	if !ok || !validName.MatchString(name) {
		return result{Message: "unknown assistant or bad name"}
	}
	path := locate(client)
	if path == "" {
		return result{OK: true, Message: c.label + " isn't installed"}
	}
	if dir != "" {
		// Registered for that folder only: removed there, with the assistant's default scope (as added).
		output, err := exe(dir, path, "mcp", "remove", name)
		if err != nil {
			return result{Path: path, Output: output, Message: err.Error()}
		}
		return result{OK: true, Path: path, Output: output}
	}
	output, err := exe("", path, append([]string{"mcp", "remove", name}, c.scope...)...)
	if err != nil {
		// Older versions may not take a scope on remove.
		if output2, err2 := exe("", path, "mcp", "remove", name); err2 == nil {
			return result{OK: true, Path: path, Output: output2}
		}
		return result{Path: path, Output: output, Message: err.Error()}
	}
	return result{OK: true, Path: path, Output: output}
}

// locate finds an assistant's CLI: on PATH, or where its installers usually put it (Rancher Desktop
// may have been started with a shorter PATH than the user's terminal).
var locate = func(name string) string {
	if p, err := exec.LookPath(name); err == nil {
		return p
	}
	home, _ := os.UserHomeDir()
	var candidates []string
	if runtime.GOOS == "windows" {
		appdata := os.Getenv("APPDATA")
		local := os.Getenv("LOCALAPPDATA")
		candidates = []string{
			filepath.Join(home, ".local", "bin", name+".exe"),
			filepath.Join(appdata, "npm", name+".cmd"),
			filepath.Join(local, "Programs", name, name+".exe"),
			filepath.Join(home, "."+name, "bin", name+".exe"),
		}
	} else {
		candidates = []string{
			filepath.Join(home, ".local", "bin", name),
			filepath.Join(home, "."+name, "bin", name),
			"/opt/homebrew/bin/" + name,
			"/usr/local/bin/" + name,
		}
	}
	for _, c := range candidates {
		if st, err := os.Stat(c); err == nil && !st.IsDir() {
			return c
		}
	}
	return ""
}

// exe runs the assistant's CLI, in `dir` when given.
var exe = func(dir, path string, args ...string) (string, error) {
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, path, args...)
	cmd.Dir = dir
	// npm's claude.cmd starts `node` by name, and cmd.exe looks in the current folder first: the project's.
	cmd.Env = append(os.Environ(), "NoDefaultCurrentDirectoryInExePath=1")
	// On Windows a .cmd wrapper's child (node) can keep the output pipes open after the wrapper is
	// killed: stop waiting for them shortly after.
	cmd.WaitDelay = 5 * time.Second
	hide(cmd)
	out, err := cmd.CombinedOutput()
	text := strings.TrimSpace(string(out))
	if errors.Is(ctx.Err(), context.DeadlineExceeded) {
		return text, errors.New("it didn't finish within 60 seconds")
	}
	if err != nil && text != "" {
		return text, errors.New(lastLine(text))
	}
	return text, err
}

func lastLine(s string) string {
	lines := strings.Split(strings.TrimSpace(s), "\n")
	return strings.TrimSpace(lines[len(lines)-1])
}
