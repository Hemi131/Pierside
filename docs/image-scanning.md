# Vulnerability scanning

Pierside can check images for known vulnerabilities (CVEs) in their OS packages (Alpine, Debian, Ubuntu, Red Hat and others) and in language libraries (Go binaries, Python, Node.js, Ruby, Rust, PHP and .NET packages). It uses [Trivy](https://trivy.dev), an open-source scanner, on the engine the image is on. No account is needed, and the image never leaves the engine.

## Scan an image

- **One image:** the image's ⋮ menu → **Scan for vulnerabilities**, or the **Vulnerabilities** tab in the image's details.
- **Several:** select them in the Images list and click **Scan**.
- **Everything:** **Scan all** above the Images list scans every image that has no scan yet, or only an outdated one.

Scans run one at a time per engine, in the background; you can keep working or switch engines meanwhile. **Cancel scans** stops them.

## Reading the results

- The **Vulnerabilities** column in the Images list shows the counts of the last scan: critical, high, medium and low. Hover over them for the details. Greyed-out counts are outdated (see below).
- In the Containers list, a container whose image has critical or high findings shows their counts next to the image name. To hide these counts, untick **Show vulnerability counts of images** under Filters (the funnel button); scans and the Images list stay as they are.
- The **Vulnerabilities** tab lists every finding, most severe first: the CVE (click it for its description), the package and where it was found, the installed version and the version that fixes it. You can filter by severity, show only findings with a fix, and search.

Results belong to the image's content (its ID), so a scan on one engine also counts for the same image on another engine with the same processor architecture. On a server with another one (an ARM server next to a PC, for example), scan the image there: it can hold other packages. Pierside keeps the results of the last 30 days.

## Downloads and disk space

The first scan on an engine downloads two things there. Pierside asks before it does:

- the scanner image `ghcr.io/aquasecurity/trivy` (about 70 MB), pinned to a version Pierside was tested with;
- Trivy's vulnerability database, into a volume named `pierside-scan-cache` (about 2 GB on disk). It is refreshed by itself before a scan once it is a day old.

**Update database**, above the Images list and in an image's Vulnerabilities tab, downloads the newest published database to the engine you're on now, whatever the age of the one there. Hover over it to see when that one was built and whether a newer one is out; when one is, the button says **New database out**. To know that, Pierside reads the database's description from where Trivy downloads it (Google's mirror, mirror.gcr.io, which picks up a new database a little after ghcr.io; about 1 KB, nothing is downloaded), at most every 30 minutes and only while the Images list or a Vulnerabilities tab is open. On an engine with no database yet, the button asks before the first download, as a first scan does. Until the new one is complete, the old one stays. Then use **Scan again** (or **Scan all**, which rescans outdated results) for results that use it. Trivy publishes a new database every few hours, so an update right after the last one may bring nothing new.

With [Java archives checked](#java-archives) on an engine, the same volume also holds Trivy's Java database.

The volume is hidden with the extension volumes, kept by **Prune**, and never shared with AI assistants. To free the space, show the extension volumes (Volumes → Filters) and delete it; the next scan downloads the database again.

## Your own registry (a company mirror)

If your engines can't reach ghcr.io and mirror.gcr.io, or shouldn't, point Pierside at a registry that mirrors them, such as Nexus, Artifactory or Harbor. Click the gear button next to **Update database** (**Scanner settings**). Leave a field empty to keep the default. Each engine has its own setting: it applies to the engine you're on, so an engine at work can use the company mirror while another keeps the defaults.

- **Database repository:** where the vulnerability database comes from, e.g. `nexus.example.com:8443/aquasec/trivy-db`. Without a tag, `:2` is used (the database's current format). The engine downloads from there, and Pierside checks there whether a newer database is out.
- **Scanner image repository:** where the scanner image comes from, e.g. `nexus.example.com:8443/aquasecurity/trivy`, without a tag. The engine pulls the exact version Pierside was tested with, by its digest, so the mirror has to serve that image (a proxy of `ghcr.io/aquasecurity/trivy` does). The engine itself pulls it, so it must trust the registry's certificate (or list the registry under `insecure-registries` in its daemon settings).
- **Java database repository** (shown when Java archives are checked): where the Java database comes from, e.g. `nexus.example.com:8443/aquasec/trivy-java-db`. Without a tag, `:1` is used.
- **Skip TLS verification for the database:** for a registry with a company certificate. Trivy's container doesn't know your company's certificate authority; with this on, the database download (Trivy's `--insecure`) and Pierside's check for a newer database don't verify the certificate, and plain HTTP is allowed too. A registry at `localhost` or a private IP address may use plain HTTP even without it.

If the registry wants a login, Pierside uses your `docker login` for it, as for [private images](image-updates.md#private-images): from your computer for the local engine, from the server for an SSH engine. Trivy gets it for that one download, in a file that is removed with its container.

## How the scan works

Each scan runs in a short-lived container that has no network access and sees the image read-only: nothing from the image can be sent anywhere. Only the database update has network access, and it never sees an image. The Docker socket is never given to the scanner.

- **Docker Engine 28 or newer** (current Rancher Desktop and Docker Desktop): the image is mounted into the scanner directly.
- **Older engines:** the image is first copied into the scanner (like `docker save`). This is slower, especially on an SSH engine.

## Limits

- **Offline engines:** the first scan on an engine needs it to reach ghcr.io (and Google's mirror of Trivy's database), or [your own registry](#your-own-registry-a-company-mirror). Later, if the engine can't download a newer database, the scan uses the one it has and says so.
- **Outdated results:** new vulnerabilities are published every day. Counts grey out once the database a scan used is more than a week old (counted from when that database was built, not from the scan); scan again to see what's known now.
- **Java:** libraries inside Java archives are checked only where you switch it on; see [Java archives](#java-archives).
- **What is found:** packages installed by a package manager (the OS's, pip, npm, gem, Composer, NuGet), and Go and Rust binaries that record their libraries. Software copied into an image by hand isn't recognised.

## Java archives

Libraries inside Java archives (`.jar`, `.war`, `.ear`, `.par`, and Jenkins' `.jpi` / `.hpi`) can only be recognised through a second database, Trivy's Java database, an index of Maven Central. It is large, so Pierside leaves Java archives out unless you switch it on for an engine.

Every scan counts the image's Java archives anyway. When an image has some that weren't checked, its Vulnerabilities tab says how many (and the counts' tooltip in the Images list), with a link to switch Java scanning on for the engine you're on.

To switch it on, use that link, or **Also check Java archives** in the scanner settings (the gear next to **Update database**). Pierside asks first, then the engine downloads the Java database into the volume `pierside-scan-cache`:

- about 1 GB to download and 1.6 GB on disk; while it is updated, the old copy stays until the new one is complete, so it briefly takes up to about 5 GB;
- it is refreshed once a week, before a scan; **Update database** also refreshes it when it is more than a day old.

On a small server, mind its disk and traffic. Scan again after switching it on: results from before still say the Java archives weren't checked. If the engine can't download the Java database, or can't read it, scans go on without Java archives and say so. Switching it off asks whether to remove the Java database from the engine too.

On engines older than Docker Engine 28 the count of Java archives is approximate.

## SBOM

The **SBOM** button in the Vulnerabilities tab downloads a list of every package found in the image (a software bill of materials), as CycloneDX or SPDX JSON. It is made from the last scan, without network access.

## AI access

With **See images**, an AI assistant can read the results of earlier scans (`image_vulnerabilities`). With **Scan images** it can also start a scan (`scan_image`). See [AI access](ai-access.md#the-whole-engine).
