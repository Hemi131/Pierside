"""Trivy's JSON report -> what Pierside keeps of it. Standard library only: a big report is read in a
process of its own (scanner.read_report), `python -m app.services.scanreport <name>` with the report
on stdin; stdout is one line with parse_report's result, then name_report's.
"""

import json
import sys

SEVERITIES = ("critical", "high", "medium", "low", "unknown")
MEMORY_BYTES = 1536 * 1024 * 1024


def name_report(report: bytes | dict, name: str) -> bytes:
    """The report with the image's name instead of the mount's ("localhost"), for the SBOM's subject."""
    d = json.loads(report) if isinstance(report, (bytes, str)) else report
    d["ArtifactName"] = name
    d["ArtifactType"] = "container_image"
    return json.dumps(d).encode()


# ---- report -> stored result --------------------------------------------------------------------------

_RANK = {s: i for i, s in enumerate(SEVERITIES)}


def parse_report(report: bytes | dict) -> dict:
    """Trivy's JSON report -> {counts, fixable, packages, os, eosl, trivyVersion, vulns[]} (vulns sorted
    by severity, then id; one row per finding, as Trivy counts them)."""
    d = json.loads(report) if isinstance(report, (bytes, str)) else report
    meta_os = (d.get("Metadata") or {}).get("OS") or {}
    os_name = " ".join(x for x in (meta_os.get("Family"), meta_os.get("Name")) if x) or None
    counts = dict.fromkeys(SEVERITIES, 0)
    vulns: list[dict] = []
    packages = 0
    for r in d.get("Results") or []:
        packages += len(r.get("Packages") or [])
        # The OS target is "<artifact name> (<os>)", the artifact being the mount: name it by its OS.
        target = f"{os_name or 'OS'} packages" if r.get("Class") == "os-pkgs" else (r.get("Target") or "")
        for v in r.get("Vulnerabilities") or []:
            sev = str(v.get("Severity") or "UNKNOWN").lower()
            if sev not in counts:
                sev = "unknown"
            counts[sev] += 1
            vulns.append(
                {
                    "id": v.get("VulnerabilityID") or "",
                    "severity": sev,
                    "pkg": v.get("PkgName") or "",
                    "installed": v.get("InstalledVersion") or "",
                    "fixed": v.get("FixedVersion") or None,
                    "status": v.get("Status") or None,
                    "title": (v.get("Title") or (v.get("Description") or "")[:200]) or None,
                    "url": v.get("PrimaryURL") or None,
                    "target": target,
                    "type": r.get("Type") or None,
                }
            )
    vulns.sort(key=lambda v: (_RANK[v["severity"]], v["id"], v["pkg"]))
    return {
        "counts": counts,
        "fixable": sum(1 for v in vulns if v["fixed"]),
        "packages": packages,
        "os": os_name,
        "eosl": bool(meta_os.get("EOSL")),
        "trivyVersion": (d.get("Trivy") or {}).get("Version"),
        "vulns": vulns,
    }


def main() -> None:
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES, MEMORY_BYTES))
    report = json.loads(sys.stdin.buffer.read())
    out = sys.stdout.buffer
    out.write(json.dumps(parse_report(report)).encode() + b"\n")
    out.write(name_report(report, sys.argv[1]))


if __name__ == "__main__":
    main()
