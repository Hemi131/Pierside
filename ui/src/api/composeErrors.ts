/** What Compose's output says went wrong, in plain words. Without imports, so tests can load it alone. */

/**
 * A plain-language explanation for common `docker compose` failures, from the command's output.
 * `where` names the machine ("this computer" / the SSH engine).
 */
export function explainComposeError(output: string[], p: { configFiles: string[]; workingDir: string } | null, where: string): string | null {
  const text = output.join("\n");
  // Without the plugin, the docker CLI parses `compose --ansi never …` as its own flags ("unknown flag:
  // --ansi" + docker's top-level usage), or says 'compose' is not a docker command.
  if (/'compose' is not a docker command|docker: unknown command: docker compose|unknown flag: --ansi|Usage:\s+docker \[OPTIONS\] COMMAND/i.test(text)) {
    return `Docker Compose (v2) isn't installed on ${where}. Install the Compose plugin (e.g. the docker-compose-plugin package), then try again.`;
  }
  if (/(^|\s)docker: (command )?not found|docker: No such file or directory|'docker' is not recognized/i.test(text)) {
    return `The docker CLI isn't available on ${where}${where === "this computer" ? "" : " for non-interactive SSH sessions (check PATH, e.g. /usr/local/bin or /snap/bin)"}.`;
  }
  if (/permission denied.*docker(\.sock)?|Got permission denied while trying to connect/i.test(text)) {
    return `The user can't access the Docker socket on ${where}. Add it to the docker group (or use rootless Docker).`;
  }
  if (/Cannot connect to the Docker daemon|error during connect/i.test(text)) {
    return `The Docker engine on ${where} isn't reachable.`;
  }
  if (/can't cd to|cd: .*(No such file|can't)|chdir .*no such file|The directory name is invalid/i.test(text) && p) {
    return `The project folder ${p.workingDir} doesn't exist on ${where} any more.`;
  }
  const env = /couldn't find env file: (.+)/i.exec(text);
  if (env) {
    return `The project was started with the env file ${env[1].trim()}, which isn't there any more. Nothing was changed. Put it back, or change Env files under the options.`;
  }
  if (p && composeFileMissing(output, p.configFiles)) {
    return `The compose file isn't where it was (${p.configFiles.join(", ")}). If the project moved, use Open compose file to point Pierside at it, or Forget the project.`;
  }
  return null;
}

/** Compose found no file, or a line names one of the project's own and says it isn't there. A missing
 *  Dockerfile, env file or bind source says "no such file" as well, and names something else. */
function composeFileMissing(output: string[], files: string[]): boolean {
  const plain = (s: string) => s.replace(/[\\/]+/g, "/").toLowerCase();
  const own = files.map(plain).filter(Boolean);
  return output.some((line) => {
    if (/no configuration file provided/i.test(line)) return true;
    if (!/no such file or directory|cannot find the (file|path)/i.test(line)) return false;
    const l = plain(line);
    return own.some((f) => l.includes(`${f}:`) || l.includes(`${f}"`) || l.includes(`${f} `));
  });
}

/** Volumes that no longer match the Compose file and were kept as they are: Compose asks whether to delete and
 *  make them again, nobody can answer here, and it takes that as no and goes on. */
export function keptVolumes(output: string[]): string[] {
  const found = output.flatMap((l) => [...l.matchAll(/volume "([^"]+)" exists but doesn't match configuration/gi)].map((m) => m[1]));
  return [...new Set(found)];
}
