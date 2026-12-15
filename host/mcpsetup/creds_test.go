package main

import (
	"encoding/base64"
	"errors"
	"testing"
)

type fakeSource struct {
	cfg     string
	helpers map[string]map[string]string // helper -> server key -> JSON answer
	asked   []string
}

func (f *fakeSource) config() ([]byte, error) {
	if f.cfg == "" {
		return nil, nil
	}
	return []byte(f.cfg), nil
}

func (f *fakeSource) helper(name, server string) ([]byte, error) {
	f.asked = append(f.asked, name+" "+server)
	if a, ok := f.helpers[name][server]; ok {
		return []byte(a), nil
	}
	return nil, errors.New("credentials not found in native keychain")
}

func b64(s string) string { return base64.StdEncoding.EncodeToString([]byte(s)) }

func one(t *testing.T, src source, server string) (credItem, bool) {
	t.Helper()
	r := lookup(src, []string{server})
	if !r.OK {
		t.Fatalf("lookup failed: %s", r.Message)
	}
	if len(r.Items) == 1 {
		return r.Items[0], true
	}
	if len(r.Missing) != 1 || r.Missing[0].Reason != "noLogin" {
		t.Fatalf("expected one missing noLogin, got %+v", r)
	}
	return credItem{}, false
}

func TestInlineAuth(t *testing.T) {
	src := &fakeSource{cfg: `{"auths":{"ghcr.io":{"auth":"` + b64("me:pat:with:colons") + `"},"https://index.docker.io/v1/":{"auth":"` + b64("hubber:pw") + `"}}}`}
	it, ok := one(t, src, "ghcr.io")
	if !ok || it.Username != "me" || it.Secret != "pat:with:colons" || it.Kind != "password" {
		t.Fatalf("ghcr.io: %+v", it)
	}
	it, ok = one(t, src, "docker.io")
	if !ok || it.Username != "hubber" || it.Secret != "pw" {
		t.Fatalf("Docker Hub under its v1 key: %+v", it)
	}
	if _, ok := one(t, src, "quay.io"); ok {
		t.Fatal("no login for quay.io")
	}
}

func TestKeyWithScheme(t *testing.T) {
	src := &fakeSource{cfg: `{"auths":{"https://reg.example.com:5000/v2/":{"auth":"` + b64("u:p") + `"}}}`}
	if it, ok := one(t, src, "reg.example.com:5000"); !ok || it.Username != "u" {
		t.Fatalf("a key with scheme and path: %+v", it)
	}
	if _, ok := one(t, src, "reg.example.com"); ok {
		t.Fatal("another port is another registry")
	}
}

func TestHelpersFirst(t *testing.T) {
	src := &fakeSource{
		cfg: `{"credsStore":"wincred","credHelpers":{"gcr.io":"gcloud"},"auths":{"gcr.io":{},"old.example.com":{"auth":"` + b64("file:pw") + `"}}}`,
		helpers: map[string]map[string]string{
			"gcloud":  {"gcr.io": `{"ServerURL":"gcr.io","Username":"_token","Secret":"g"}`},
			"wincred": {hubKey: `{"ServerURL":"` + hubKey + `","Username":"<token>","Secret":"refresh"}`},
		},
	}
	if it, ok := one(t, src, "gcr.io"); !ok || it.Secret != "g" {
		t.Fatalf("credHelpers: %+v", it)
	}
	it, ok := one(t, src, "docker.io")
	if !ok || it.Kind != "identitytoken" || it.Secret != "refresh" {
		t.Fatalf("credsStore with <token>: %+v", it)
	}
	if src.asked[len(src.asked)-1] != "wincred "+hubKey {
		t.Fatalf("Docker Hub is asked under its v1 key: %v", src.asked)
	}
	if it, ok := one(t, src, "old.example.com"); !ok || it.Username != "file" {
		t.Fatalf("not in the store: the file's own entry: %+v", it)
	}
}

func TestIdentityTokenInFile(t *testing.T) {
	src := &fakeSource{cfg: `{"auths":{"reg.io":{"identitytoken":"tok"}}}`}
	if it, ok := one(t, src, "reg.io"); !ok || it.Kind != "identitytoken" || it.Username != "<token>" {
		t.Fatalf("%+v", it)
	}
}

func TestNoConfig(t *testing.T) {
	if _, ok := one(t, &fakeSource{}, "ghcr.io"); ok {
		t.Fatal("no file, no login")
	}
}

func TestBadInput(t *testing.T) {
	for _, args := range [][]string{
		{},
		{"get"},
		{"list", "ghcr.io"},
		{"get", "ghcr.io/evil"},
		{"get", "-rf"},
		{"get", "a b"},
		{"get", "--wsl", "bad distro", "ghcr.io"},
		{"get", "--wsl", "Ubuntu"},
	} {
		if r := credentialsMain(args); r.OK {
			t.Fatalf("accepted %v", args)
		}
	}
	src := &fakeSource{cfg: `{"credsStore":"x; rm -rf /","auths":{"ghcr.io":{"auth":"` + b64("u:p") + `"}}}`}
	if it, ok := one(t, src, "ghcr.io"); !ok || it.Username != "u" || len(src.asked) != 0 {
		t.Fatalf("a helper name that isn't one is never run: %+v %v", it, src.asked)
	}
	if r := lookup(&fakeSource{cfg: "{not json"}, []string{"ghcr.io"}); r.OK {
		t.Fatal("broken JSON is an error")
	}
}
