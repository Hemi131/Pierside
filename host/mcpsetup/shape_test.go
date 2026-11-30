package main

import "testing"

func TestPiersideShape(t *testing.T) {
	ok := [][]string{
		{"docker", "exec", "-i", "pierside-backend", "python", "-m", "app.mcp_stdio"},
		{"docker", "exec", "-i", "pierside-backend", "python", "-m", "app.mcp_stdio", "--profile", "ab12"},
		{"docker", "exec", "-i", "-e", "PIERSIDE_MCP_TOKEN=pmcp_x", "rd-extension-x", "python", "-m", "app.mcp_stdio"},
		{"docker", "--context", "desktop-linux", "exec", "-i", "pierside-app", "python", "-m", "app.mcp_stdio", "--profile", "ab12"},
		{"docker", "--context", "default", "exec", "-i", "-e", "PIERSIDE_MCP_TOKEN=pmcp_x", "pierside-app", "python", "-m", "app.mcp_stdio"},
		{"wsl.exe", "-d", "Ubuntu-24.04", "--exec", "docker", "exec", "-i", "pierside-app", "python", "-m", "app.mcp_stdio", "--profile", "ab12"},
		{"wsl.exe", "-d", "Ubuntu", "--exec", "docker", "exec", "-i", "-e", "PIERSIDE_MCP_TOKEN=pmcp_x", "pierside-app", "python", "-m", "app.mcp_stdio"},
	}
	bad := [][]string{
		{"docker", "run", "-i", "alpine"},
		{"docker", "exec", "-i", "evil", "sh"},
		{"docker", "exec", "-i", "-e", "OTHER=1", "c", "python", "-m", "app.mcp_stdio"},
		{"docker", "exec", "-i", "--privileged", "c", "python", "-m", "app.mcp_stdio"},
		{"docker", "exec", "-i", "c", "python", "-m", "app.mcp_stdio", "--extra"},
		{"docker", "exec", "-i", "c", "python", "-m", "app.mcp_stdio", "--profile", "-x"},
		// --context: a name, only right after docker, only once.
		{"docker", "--context", "exec", "-i", "c", "python", "-m", "app.mcp_stdio"},
		{"docker", "--context", "-H", "exec", "-i", "c", "python", "-m", "app.mcp_stdio"},
		{"docker", "--context", "a+b", "exec", "-i", "c", "python", "-m", "app.mcp_stdio"},
		{"docker", "--context", "x"},
		{"docker", "--context", "x", "--context", "y", "exec", "-i", "c", "python", "-m", "app.mcp_stdio"},
		{"docker", "exec", "--context", "x", "-i", "c", "python", "-m", "app.mcp_stdio"},
		{"docker", "--host", "tcp://evil:2375", "exec", "-i", "c", "python", "-m", "app.mcp_stdio"},
		// wsl.exe: only `-d <distro> --exec docker`, then the usual shape.
		{"wsl.exe", "-d", "Ubuntu", "--exec", "sh", "-c", "x"},
		{"wsl.exe", "-d", "Ubuntu", "--exec", "docker", "run", "-i", "alpine"},
		{"wsl.exe", "-d", "-u", "--exec", "docker", "exec", "-i", "c", "python", "-m", "app.mcp_stdio"},
		{"wsl.exe", "-u", "root", "--exec", "docker", "exec", "-i", "c", "python", "-m", "app.mcp_stdio"},
		{"wsl.exe", "-d", "U", "-u", "root", "--exec", "docker", "exec", "-i", "c", "python", "-m", "app.mcp_stdio"},
		{"wsl.exe", "-d", "U", "--exec", "docker", "--context", "x", "exec", "-i", "c", "python", "-m", "app.mcp_stdio"},
		{"wsl.exe", "-d", "U", "--exec", "wsl.exe", "-d", "U", "--exec", "docker", "exec", "-i", "c", "python", "-m", "app.mcp_stdio"},
		{"wsl.exe", "-d", "U", "--exec"},
		{"wsl", "-d", "U", "--exec", "docker", "exec", "-i", "c", "python", "-m", "app.mcp_stdio"},
	}
	for _, c := range ok {
		if !pierside(c) {
			t.Errorf("refused %v", c)
		}
	}
	for _, c := range bad {
		if pierside(c) {
			t.Errorf("accepted %v", c)
		}
	}
}
