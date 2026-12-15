/**
 * host.registryCredentials on top of a host's runHostBinary: Pierside's host binary reads the user's
 * docker logins (`pierside-mcp-setup credentials get [--wsl <distro>] <server>…`, host/mcpsetup/creds.go).
 * Shared by the ddClient host (Rancher Desktop, Docker Desktop) and Pierside's app.
 */
import type { Host, RegistryLogins } from "./types";

interface Answer extends Partial<RegistryLogins> {
  ok?: boolean;
  message?: string;
}

export function registryLogins(run: NonNullable<Host["runHostBinary"]>, platform: string | null, wslDistro?: () => Promise<string | null>) {
  const binary = platform === "win32" ? "pierside-mcp-setup.exe" : "pierside-mcp-setup";
  return async (servers: string[]): Promise<RegistryLogins> => {
    const distro = wslDistro ? await wslDistro() : null;
    const args = ["credentials", "get", ...(distro ? ["--wsl", distro] : []), ...servers];
    let answer: Answer;
    try {
      answer = JSON.parse((await run(binary, args)).stdout) as Answer;
    } catch (e) {
      const err = e as { stderr?: string; message?: string };
      throw new Error(err.stderr || err.message || "Pierside's host helper couldn't be started");
    }
    if (!answer.ok) throw new Error(answer.message || "Your docker logins couldn't be read");
    return { items: answer.items ?? [], missing: answer.missing ?? [] };
  };
}
