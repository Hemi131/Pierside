package main

// pierside-mcp-setup credentials get [--wsl <distro>] <server>…
//
// The user's docker logins for those registries, as the docker CLI would use them: from
// $DOCKER_CONFIG/config.json (else ~/.docker/config.json), per server credHelpers, then credsStore
// (`docker-credential-<name> get`, the server on stdin), then the file's own auths. Pierside's backend
// asks for one only when a registry wants a login (update checks, pulls, the scanner, tag lists) and
// keeps it in memory; it is never written anywhere. With --wsl the config and the helper are the ones
// inside that WSL distro (Pierside's app on Docker Engine in WSL). Prints one JSON object:
// {"ok": true, "items": [{server, username, secret, kind}], "missing": [{server, reason}]}.

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"time"
)

type credItem struct {
	Server   string `json:"server"`
	Username string `json:"username"`
	Secret   string `json:"secret"`
	Kind     string `json:"kind"`
}

type credMissing struct {
	Server string `json:"server"`
	Reason string `json:"reason"`
}

type credResult struct {
	OK      bool          `json:"ok"`
	Message string        `json:"message,omitempty"`
	Items   []credItem    `json:"items"`
	Missing []credMissing `json:"missing"`
}

const (
	hubKey         = "https://index.docker.io/v1/"
	configMaxBytes = 1 << 20
	helperTimeout  = 10 * time.Second
	maxServers     = 20
)

var (
	validServer = regexp.MustCompile(`^(?:[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|\[[0-9A-Fa-f:.]{2,45}\])(?::[0-9]{1,5})?$`)
	validHelper = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$`)
)

type dockerConfig struct {
	Auths       map[string]authEntry `json:"auths"`
	CredsStore  string               `json:"credsStore"`
	CredHelpers map[string]string    `json:"credHelpers"`
}

type authEntry struct {
	Auth          string `json:"auth"`
	Username      string `json:"username"`
	Password      string `json:"password"`
	IdentityToken string `json:"identitytoken"`
}

// source reads the config file and runs credential helpers: on this computer, or in a WSL distro.
type source interface {
	config() ([]byte, error) // nil, nil: there is no config file
	helper(name, server string) ([]byte, error)
}

func credentialsMain(args []string) credResult {
	usage := credResult{Message: "usage: credentials get [--wsl <distro>] <server>…"}
	if len(args) < 2 || args[0] != "get" {
		return usage
	}
	rest := args[1:]
	var src source = localSource{}
	if rest[0] == "--wsl" {
		if len(rest) < 3 || !validContext.MatchString(rest[1]) {
			return usage
		}
		src, rest = wslSource{distro: rest[1]}, rest[2:]
	}
	if len(rest) == 0 || len(rest) > maxServers {
		return usage
	}
	for _, s := range rest {
		if !validServer.MatchString(s) {
			return credResult{Message: "not a registry name: " + s}
		}
	}
	return lookup(src, rest)
}

func lookup(src source, servers []string) credResult {
	out := credResult{OK: true, Items: []credItem{}, Missing: []credMissing{}}
	raw, err := src.config()
	if err != nil {
		return credResult{Message: "can't read the docker configuration: " + err.Error()}
	}
	var cfg dockerConfig
	if raw != nil {
		if err := json.Unmarshal(raw, &cfg); err != nil {
			return credResult{Message: "the docker configuration isn't valid JSON"}
		}
	}
	for _, server := range servers {
		if item, ok := find(src, cfg, server); ok {
			out.Items = append(out.Items, item)
		} else {
			out.Missing = append(out.Missing, credMissing{Server: server, Reason: "noLogin"})
		}
	}
	return out
}

// configKeys are the keys a login for server can have in auths / credHelpers; the first is the one
// helpers are asked for.
func configKeys(server string) []string {
	switch server {
	case "docker.io", "index.docker.io", "registry-1.docker.io":
		return []string{hubKey, "index.docker.io", "docker.io", "registry-1.docker.io", "https://index.docker.io/v1"}
	}
	return []string{server, "https://" + server, "http://" + server, "https://" + server + "/v1/", "https://" + server + "/v2/"}
}

// hostOf is the docker CLI's ConvertToHostname: the key without scheme and path.
func hostOf(key string) string {
	k := strings.TrimSpace(key)
	k = strings.TrimPrefix(strings.TrimPrefix(k, "https://"), "http://")
	return strings.SplitN(k, "/", 2)[0]
}

func find(src source, cfg dockerConfig, server string) (credItem, bool) {
	keys := configKeys(server)
	helper := ""
	for k, name := range cfg.CredHelpers {
		if hostOf(k) == hostOf(keys[0]) && validHelper.MatchString(name) {
			helper = name
			break
		}
	}
	if helper == "" && validHelper.MatchString(cfg.CredsStore) {
		helper = cfg.CredsStore
	}
	if helper != "" {
		if body, err := src.helper(helper, keys[0]); err == nil {
			var got struct{ Username, Secret string }
			if json.Unmarshal(body, &got) == nil && got.Secret != "" {
				if item, ok := makeItem(server, got.Username, got.Secret); ok {
					return item, true
				}
			}
		}
		// Not in the helper: the file's own entry, like the docker CLI's native store.
	}
	return inline(cfg, server)
}

func inline(cfg dockerConfig, server string) (credItem, bool) {
	keys := configKeys(server)
	var entry *authEntry
	for _, k := range keys {
		if e, ok := cfg.Auths[k]; ok {
			entry = &e
			break
		}
	}
	if entry == nil {
		for k, e := range cfg.Auths {
			if hostOf(k) == hostOf(keys[0]) {
				e := e
				entry = &e
				break
			}
		}
	}
	if entry == nil {
		return credItem{}, false
	}
	if entry.IdentityToken != "" {
		return credItem{Server: server, Username: "<token>", Secret: entry.IdentityToken, Kind: "identitytoken"}, true
	}
	if entry.Auth != "" {
		raw, err := base64.StdEncoding.DecodeString(entry.Auth)
		if err != nil {
			return credItem{}, false
		}
		user, pass, _ := strings.Cut(string(raw), ":")
		return makeItem(server, user, pass)
	}
	return makeItem(server, entry.Username, entry.Password)
}

func makeItem(server, user, secret string) (credItem, bool) {
	if secret == "" {
		return credItem{}, false
	}
	if user == "<token>" {
		return credItem{Server: server, Username: "<token>", Secret: secret, Kind: "identitytoken"}, true
	}
	if user == "" {
		return credItem{}, false
	}
	return credItem{Server: server, Username: user, Secret: secret, Kind: "password"}, true
}

// ---- this computer ---------------------------------------------------------------------------------

type localSource struct{}

func configDir() string {
	if d := os.Getenv("DOCKER_CONFIG"); d != "" {
		return d
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return ""
	}
	return filepath.Join(home, ".docker")
}

func (localSource) config() ([]byte, error) {
	dir := configDir()
	if dir == "" {
		return nil, nil
	}
	f, err := os.Open(filepath.Join(dir, "config.json"))
	if errors.Is(err, os.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	defer f.Close()
	return io.ReadAll(io.LimitReader(f, configMaxBytes))
}

// helperPath finds docker-credential-<name> like the docker CLI (PATH), plus where Rancher Desktop and
// Docker Desktop keep theirs when their folder isn't on the PATH of the program that started us.
func helperPath(name string) string {
	bin := "docker-credential-" + name
	if p, err := exec.LookPath(bin); err == nil {
		return p
	}
	home, _ := os.UserHomeDir()
	var dirs []string
	if home != "" {
		dirs = append(dirs, filepath.Join(home, ".rd", "bin"), filepath.Join(home, ".docker", "bin"))
	}
	switch runtime.GOOS {
	case "windows":
		pf := os.Getenv("ProgramFiles")
		dirs = append(dirs, filepath.Join(pf, "Docker", "Docker", "resources", "bin"),
			filepath.Join(pf, "Rancher Desktop", "resources", "resources", "win32", "bin"))
		bin += ".exe"
	case "darwin":
		dirs = append(dirs, "/usr/local/bin", "/opt/homebrew/bin", "/Applications/Docker.app/Contents/Resources/bin")
	default:
		dirs = append(dirs, "/usr/local/bin", "/usr/bin")
	}
	for _, d := range dirs {
		p := filepath.Join(d, bin)
		if st, err := os.Stat(p); err == nil && !st.IsDir() {
			return p
		}
	}
	return ""
}

func (localSource) helper(name, server string) ([]byte, error) {
	path := helperPath(name)
	if path == "" {
		return nil, errors.New("docker-credential-" + name + " wasn't found")
	}
	ctx, cancel := context.WithTimeout(context.Background(), helperTimeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, path, "get")
	cmd.Stdin = strings.NewReader(server)
	hide(cmd)
	var out bytes.Buffer
	cmd.Stdout = &out
	if err := cmd.Run(); err != nil {
		return nil, err
	}
	return out.Bytes(), nil
}

// ---- inside a WSL distro -----------------------------------------------------------------------------

type wslSource struct{ distro string }

const wslReadConfig = `f="${DOCKER_CONFIG:-$HOME/.docker}/config.json"; [ -f "$f" ] || exit 3; head -c 1048576 "$f"`

func (w wslSource) run(stdin string, args ...string) ([]byte, int, error) {
	ctx, cancel := context.WithTimeout(context.Background(), helperTimeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, "wsl.exe", append([]string{"-d", w.distro, "--exec"}, args...)...)
	cmd.Stdin = strings.NewReader(stdin)
	hide(cmd)
	var out bytes.Buffer
	cmd.Stdout = &out
	err := cmd.Run()
	code := 0
	var exit *exec.ExitError
	if errors.As(err, &exit) {
		code = exit.ExitCode()
	}
	return out.Bytes(), code, err
}

func (w wslSource) config() ([]byte, error) {
	out, code, err := w.run("", "sh", "-c", wslReadConfig)
	if code == 3 {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return out, nil
}

func (w wslSource) helper(name, server string) ([]byte, error) {
	// The helper's name is checked (validHelper) and passed as an argument, never into the script.
	out, _, err := w.run(server, "sh", "-c", `exec "docker-credential-$1" get`, "sh", name)
	return out, err
}
