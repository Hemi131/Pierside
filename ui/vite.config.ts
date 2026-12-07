import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import license from "rollup-plugin-license";

// Licences a bundled package may have. Anything else (a new GPL dependency, an unknown licence) fails
// the build: look at it, and add it here only when it may be shipped in the UI.
const ALLOWED = new Set(["MIT", "Apache-2.0", "ISC", "BSD-2-Clause", "BSD-3-Clause", "0BSD"]);

function allowed(spdx: string | null): boolean {
  if (!spdx) return false;
  const expr = spdx.replace(/[()]/g, " ");
  // "A OR B": one allowed choice is enough; "A AND B": every part must be allowed.
  return expr.split(/\s+OR\s+/).some((alt) => alt.split(/\s+AND\s+/).every((id) => ALLOWED.has(id.trim())));
}

// Not an npm package, so the plugin can't see it: the Compose schema bundled for the editor.
const COMPOSE_SCHEMA = `compose-spec.json (Compose file JSON schema, unmodified)
Source: https://github.com/compose-spec/compose-spec
License: Apache-2.0 (the full text is in Pierside's LICENSE file)
`;
// The icon shapes inside @mui/icons-material (MIT, listed above) are Google's Material Icons.
const MATERIAL_ICONS = `Material Icons (the icon shapes in @mui/icons-material, unmodified)
Source: https://github.com/google/material-design-icons
License: Apache-2.0 (the full text is in Pierside's LICENSE file)
`;

// The licence text of a package whose tarball has none (licenses/README.md), or the build stops.
function licenseText(name: string, spdx: string | null, own: string | null): string {
  if (own?.trim()) return own.trim();
  const file = fileURLToPath(new URL(`licenses/${name.replace("/", "__")}.txt`, import.meta.url));
  if (existsSync(file)) return readFileSync(file, "utf-8").trim();
  if (spdx === "Apache-2.0") return "Apache License 2.0: the package ships no copy of its own; the text is in Pierside's LICENSE file.";
  throw new Error(`${name}: no licence text in the package; add one to ui/licenses/ (see the README there)`);
}

const SEPARATOR = `\n${"-".repeat(78)}\n\n`;

export default defineConfig({
  plugins: [react()],
  // Rancher serves the UI from x-rd-extension://<id>/ui/dashboard-tab/, so assets must be relative.
  base: "./",
  build: {
    outDir: "build",
    chunkSizeWarningLimit: 2000,
    rollupOptions: {
      plugins: [
        license({
          thirdParty: {
            includePrivate: false,
            multipleVersions: true,
            allow: { test: (dep) => allowed(dep.license), failOnUnlicensed: true, failOnViolation: true },
            output: {
              file: fileURLToPath(new URL("build/third-party-licenses.txt", import.meta.url)),
              template: (deps) =>
                "Third-party software bundled into Pierside's web UI\n\n" +
                [...deps]
                  .sort((a, b) => (a.name ?? "").localeCompare(b.name ?? ""))
                  .map((d) =>
                    [
                      `${d.name} ${d.version}`,
                      `License: ${d.license}`,
                      d.repository ? `Source: ${typeof d.repository === "string" ? d.repository : d.repository.url}` : "",
                      "",
                      licenseText(d.name ?? "", d.license, d.licenseText),
                      d.noticeText ? `\nNOTICE:\n${d.noticeText.trim()}` : "",
                    ]
                      .filter((line, i) => line !== "" || i === 3)
                      .join("\n"),
                  )
                  .concat(COMPOSE_SCHEMA, MATERIAL_ICONS)
                  .join(SEPARATOR) +
                "\n",
            },
          },
        }),
      ],
    },
  },
  // No CORS: the dev UI carries the session token (VITE_PIERSIDE_TOKEN, inlined into the served modules),
  // and Vite's default would let any page on localhost read those modules.
  server: { port: 3000, strictPort: true, cors: false },
});
