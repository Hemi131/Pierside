# PowerShell equivalent of the Makefile (make is not installed on this machine).
# Usage: ./make.ps1 <target> [-Suite <part of a test file name>] [-Full] [-Serial] [-DdContext <context>] [-Version X.Y.Z]
#   Rancher Desktop:  build | install | uninstall | reinstall | dev | logs | test
#   Docker Desktop:   dd-build | dd-install | dd-uninstall | dd-reinstall | dd-dev | dd-logs
#   Desktop app:      app-dev | app-build | app-build-docker | engine-rootfs | engine-test | engine-cli | engine-notices
param(
    [Parameter(Position = 0)][ValidateSet("build", "install", "uninstall", "reinstall", "dev", "logs", "test", "app-dev", "app-build", "app-build-docker", "engine-rootfs", "engine-test", "engine-cli", "engine-notices", "dd-build", "dd-install", "dd-reinstall", "dd-uninstall", "dd-dev", "dd-logs")]
    [string]$Target = "build",
    [string]$Image = "pierside/extension",
    [string]$Tag = "dev",
    [string]$Suite = "",
    # test: the symlink races run all their rounds (before a release); else they stop once they have shown enough.
    [switch]$Full,
    # test: one suite after another, with live output; else up to 3 at a time.
    [switch]$Serial,
    # Docker Desktop's engine, for the dd-* targets (Docker Desktop's own context on Windows / macOS).
    [string]$DdContext = "desktop-linux",
    # Build as this release (e.g. 2.0.0): the image reports it, and the app runs that release's backend
    # image and updates like the published app. Empty: a development build (image "dev", app 0.0.0 on :edge).
    [ValidatePattern('^(\d+\.\d+\.\d+(-[0-9A-Za-z.]+)?)?$')][string]$Version = ""
)
# Not "Stop": PowerShell 5.1 turns native stderr (docker build progress) into errors. Exit codes are checked instead.
$ErrorActionPreference = "Continue"
$Ref = "${Image}:${Tag}"
$DdRef = "pierside/pierside-extension:${Tag}"
Set-Location $PSScriptRoot

function Invoke-Checked([string]$Exe, [string[]]$Arguments) {
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Exe $($Arguments -join ' ') failed with exit code $LASTEXITCODE" }
}

# Rust from rustup, also in a shell started before it was installed.
function Use-Cargo {
    $cargo = Join-Path $env:USERPROFILE ".cargo\bin"
    if ((Test-Path $cargo) -and -not (($env:Path -split ";") -contains $cargo)) { $env:Path = "$cargo;$env:Path" }
    if (-not (Get-Command cargo -ErrorAction SilentlyContinue)) { throw "Rust isn't installed (winget install Rustlang.Rustup)" }
}

# The app's sidecar (host/mcpsetup, Go), taken from the built image: Go isn't needed here. Tauri wants
# it named by target triple (bundle.externalBin in app/src-tauri/tauri.conf.json); CI builds it with Go.
function Get-Sidecar {
    $dir = "app/src-tauri/binaries"
    New-Item -ItemType Directory -Force $dir | Out-Null
    $id = (docker create $Ref)
    if ($LASTEXITCODE -ne 0) { throw "image $Ref not found (./make.ps1 build first)" }
    try {
        Invoke-Checked docker @("cp", "${id}:/host/windows/pierside-mcp-setup.exe", "$dir/pierside-mcp-setup-x86_64-pc-windows-msvc.exe")
        Invoke-Checked docker @("cp", "${id}:/host/linux/pierside-mcp-setup-amd64", "$dir/pierside-mcp-setup-x86_64-unknown-linux-gnu")
    } finally { docker rm $id | Out-Null }
}

# The `pierside` command for terminals (app/src-tauri/cli), which the Windows installer carries as
# bin\pierside.exe (tauri.windows.conf.json). Before the app: Tauri wants the file there.
function Build-Command {
    New-Item -ItemType Directory -Force app/src-tauri/binaries | Out-Null
    $env:PIERSIDE_COMMAND_VERSION = $Version
    try { Invoke-Checked cargo @("build", "--release", "--manifest-path", "app/src-tauri/cli/Cargo.toml", "--bin", "pierside") }
    finally { Remove-Item Env:PIERSIDE_COMMAND_VERSION -ErrorAction SilentlyContinue }
    Copy-Item app/src-tauri/target/release/pierside.exe app/src-tauri/binaries/pierside.exe
}

function Build {
    $buildArgs = @("build", "-t", $Ref)
    if ($Version) { $buildArgs += @("--build-arg", "VERSION=$Version") }
    Invoke-Checked docker ($buildArgs + ".")
}

# tauri --config for -Version, as a file: PowerShell 5.1 drops the quotes of inline JSON passed to npm.
function Get-AppConfigArgs {
    if (-not $Version) { return @() }
    $file = Join-Path $env:TEMP "pierside-app-version.json"
    Set-Content -Path $file -Value "{`"version`": `"$Version`"}" -Encoding ascii
    return @("--config", $file)
}

# The Docker Desktop extension: the main image built in Docker Desktop's engine, then the small variant
# on top of it (docker-desktop/Dockerfile). `docker extension` talks to Docker Desktop itself.
# The Docker Desktop extension's backend. Docker Desktop hides extension containers from the Docker API
# unless the user shows them, so say how when it can't be seen.
function Find-DdBackend {
    $id = docker --context $DdContext ps -q --filter "label=com.pierside.backend=true" --filter "ancestor=$DdRef" | Select-Object -First 1
    if (-not $id) {
        throw "Pierside's backend isn't visible in Docker Desktop: install it (./make.ps1 dd-install) and turn on Settings -> Extensions -> Show Docker Extensions system containers"
    }
    return $id
}

# The UI dev server against an installed backend: its port (picked by Docker) and session token.
function Start-DevUi([string[]]$Docker, [string]$Id) {
    if ($Id) {
        $hostPort = (& docker @Docker port $Id 8080/tcp | Select-Object -First 1) -replace '.*:', ''
        $env:VITE_PIERSIDE_BACKEND = "http://127.0.0.1:$hostPort"
        # Every request needs the session token, the dev UI's too.
        $env:VITE_PIERSIDE_TOKEN = (& docker @Docker exec $Id cat /run/pierside-token)
        Write-Host "Backend: $env:VITE_PIERSIDE_BACKEND"
    } else { Write-Warning "Pierside backend isn't running; install the extension first" }
    Set-Location ui
    try { npm run dev }
    finally {
        # Don't leave the token in this session: a later build here would otherwise see it.
        Remove-Item Env:VITE_PIERSIDE_TOKEN -ErrorAction SilentlyContinue
        Set-Location ..
    }
}

function Build-DockerDesktop {
    $buildArgs = @("--context", $DdContext, "build", "-t", $Ref)
    if ($Version) { $buildArgs += @("--build-arg", "VERSION=$Version") }
    Invoke-Checked docker ($buildArgs + ".")
    Invoke-Checked docker @("--context", $DdContext, "build", "-f", "docker-desktop/Dockerfile", "--build-arg", "BASE=$Ref", "-t", $DdRef, ".")
}
function Uninstall { & rdctl extension uninstall $Ref; $global:LASTEXITCODE = 0 }
function Install { Invoke-Checked rdctl @("extension", "install", $Ref) }

# Every suite in dev/tests. The Python ones import the backend and use the engine through the socket,
# so they run in the built image (build it first) with the working copy's backend mounted over the
# image's; the .mjs ones run here with Node. live_*.py need the SSH test host and aren't run.
# Up to 3 Python suites at a time (-Serial: one after another, output live), the slowest first; each has
# its own /data and so its own install id, so one's clean-up never takes another's helpers.
function Test-All {
    $testRef = "${Image}:test"
    # The image plus what the suites need and Pierside doesn't ship (starlette's TestClient needs httpx).
    "FROM $Ref`nRUN pip install -q httpx==0.28.1" | docker build -q -t $testRef - | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "building $testRef failed (build $Ref first: ./make.ps1 build)" }
    $root = (Get-Location).Path
    $suites = @(Get-ChildItem dev/tests -Filter "test_*" | Where-Object { $_.Extension -in ".py", ".mjs" } | Sort-Object Name | ForEach-Object Name)
    if ($Suite) { $suites = @($suites | Where-Object { $_ -like "*$Suite*" }) }
    if (-not $suites) { throw "no test suite matches '$Suite'" }
    # /src/app = the backend (imported as `app`); /src/backend/app the same, for suites that load a module
    # by its repo path (test_alerts); /data a fresh tmpfs, so nothing of the installed extension is read
    # or changed.
    function Get-SuiteArgs([string]$s) {
        $a = @("run", "--rm", "--entrypoint", "python", "-v", "${root}\backend\app:/src/app:ro", "-v", "${root}\backend\app:/src/backend/app:ro",
            "-v", "${root}\dev\tests:/t:ro", "-v", "${root}\backend\pyproject.toml:/pyproject.toml:ro", "-v", "/var/run/docker.sock:/var/run/docker.sock", "--tmpfs", "/data", "-w", "/src")
        if ($Full) { $a += @("-e", "PIERSIDE_TEST_FULL=1") }
        $a + @($testRef, "/t/$s")
    }
    function Invoke-Suite([string]$s) {
        # Write-Host, line by line: live, kept out of the return value, and still in a `*>` redirect.
        if ($s.EndsWith(".mjs")) { & node "dev/tests/$s" | ForEach-Object { Write-Host $_ } } else { & docker @(Get-SuiteArgs $s) | ForEach-Object { Write-Host $_ } }
        $LASTEXITCODE
    }
    $failed = @()
    $seconds = @{}
    $wall = [Diagnostics.Stopwatch]::StartNew()
    if ($Serial) {
        $alone = $suites
    } else {
        # Started first: the three longest (about 2 minutes, 1½ and 1 on Rancher's engine).
        $slowFirst = @("test_mcp_results.py", "test_mcp_scripts.py", "test_mcp_writes.py")
        # Afterwards, alone: test_helpers checks that an unlabelled helper of its own survives a clean-up,
        # and another suite's remove_all_helpers (test_fswrite, test_mcp_scripts) removes unlabelled ones.
        $alone = @($suites | Where-Object { $_.EndsWith(".mjs") -or $_ -eq "test_helpers.py" })
        $pooled = @($slowFirst | Where-Object { $suites -contains $_ }) + @($suites | Where-Object { $alone -notcontains $_ -and $slowFirst -notcontains $_ })
        $queue = New-Object System.Collections.Queue
        foreach ($s in $pooled) { $queue.Enqueue($s) }
        $running = @{}
        $run = {
            param([string[]]$argv)
            $out = & docker @argv 2>&1 | ForEach-Object { "$_" }
            [pscustomobject]@{ Out = $out; Code = $LASTEXITCODE }
        }
        try {
            while ($queue.Count -or $running.Count) {
                while ($queue.Count -and $running.Count -lt 3) {
                    $s = $queue.Dequeue()
                    $job = Start-Job -ScriptBlock $run -ArgumentList (, [string[]](Get-SuiteArgs $s))
                    $running[$job] = @{ Suite = $s; Clock = [Diagnostics.Stopwatch]::StartNew() }
                }
                $job = Wait-Job -Job @($running.Keys) -Any
                $info = $running[$job]
                $running.Remove($job)
                $result = Receive-Job $job | Select-Object -Last 1
                Remove-Job $job
                $s = $info.Suite
                $seconds[$s] = [int]$info.Clock.Elapsed.TotalSeconds
                Write-Host "==== $s ($($seconds[$s]) s)" -ForegroundColor Cyan
                foreach ($line in @($result.Out)) { Write-Host $line }
                if ($null -eq $result -or $result.Code -ne 0) { $failed += $s }
            }
        } finally {
            # Ctrl+C: the jobs' docker clients end; their containers finish the suite and remove themselves.
            foreach ($job in @($running.Keys)) { Stop-Job $job; Remove-Job $job -Force }
        }
    }
    foreach ($s in $alone) {
        Write-Host "==== $s" -ForegroundColor Cyan
        $clock = [Diagnostics.Stopwatch]::StartNew()
        $code = Invoke-Suite $s
        $seconds[$s] = [int]$clock.Elapsed.TotalSeconds
        if ($code -ne 0) { $failed += $s }
    }
    Write-Host ""
    foreach ($s in $suites) {
        if ($failed -contains $s) { Write-Host "FAIL $s ($($seconds[$s]) s)" -ForegroundColor Red } else { Write-Host "PASS $s ($($seconds[$s]) s)" -ForegroundColor Green }
    }
    $how = if ($Full) { "full races" } else { "short races, -Full for the whole ones" }
    Write-Host "$($suites.Count) suites in $([int]$wall.Elapsed.TotalSeconds) s ($how)"
    if ($failed) { throw "$($failed.Count) of $($suites.Count) suites failed: $($failed -join ', ')" }
}

switch ($Target) {
    "build" { Build }
    "install" { Build; Install }
    "uninstall" { Uninstall }
    # --force: a local image isn't from the Marketplace. `update` keeps the extension's data; `rm` would
    # also delete the image from Docker Desktop's engine.
    "dd-install" { Build-DockerDesktop; Invoke-Checked docker @("extension", "install", "--force", $DdRef) }
    # Not installed yet (e.g. only under an older name): install instead.
    "dd-reinstall" {
        Build-DockerDesktop
        $name = $DdRef -replace ":[^:/]+$", ""
        $installed = (docker extension ls) -replace "\s.*$", ""
        $verb = if ($installed -contains $name) { "update" } else { "install" }
        Invoke-Checked docker @("extension", $verb, "--force", $DdRef)
    }
    "dd-uninstall" { & docker extension rm $DdRef; $global:LASTEXITCODE = 0 }
    "reinstall" { Build; Uninstall; Install }
    "dev" {
        $id = docker ps -q --filter "label=com.pierside.backend=true" | Select-Object -First 1
        Start-DevUi @() $id
    }
    "dd-build" { Build-DockerDesktop }
    "dd-dev" { Start-DevUi @("--context", $DdContext) (Find-DdBackend) }
    "dd-logs" { docker --context $DdContext logs -f --tail 200 (Find-DdBackend) }
    "test" { Test-All }
    # Pierside's desktop app (app/). app-dev runs it against the image built here (the container
    # pierside-app is recreated when that image changes); app-build makes the installer.
    "app-dev" {
        Build
        Get-Sidecar
        Invoke-Checked python @("app/licenses.py", "prepare")
        Use-Cargo
        Build-Command
        if (-not (Test-Path app/node_modules)) { Invoke-Checked npm @("--prefix", "app", "install", "--no-audit", "--no-fund") }
        $env:PIERSIDE_IMAGE = $Ref
        # Pierside's own engine from engine-rootfs, when built (a development build has no download of its own).
        $rootfs = Get-ChildItem app/engine/out -Filter "pierside-engine-*-x86_64.tar.gz" -ErrorAction SilentlyContinue | Sort-Object LastWriteTime | Select-Object -Last 1
        if ($rootfs) { $env:PIERSIDE_ENGINE_ROOTFS = $rootfs.FullName }
        # The docker CLI for terminals from engine-cli, when built (cli_download.rs takes the file instead of a download).
        $cli = Get-ChildItem app/engine/out -Filter "pierside-docker-cli-*-windows-x86_64.tar.gz" -ErrorAction SilentlyContinue | Sort-Object LastWriteTime | Select-Object -Last 1
        if ($cli) { $env:PIERSIDE_CLI_ARCHIVE = $cli.FullName }
        try { Invoke-Checked npm (@("--prefix", "app", "run", "tauri", "dev", "--") + (Get-AppConfigArgs)) }
        finally { Remove-Item Env:PIERSIDE_IMAGE, Env:PIERSIDE_ENGINE_ROOTFS, Env:PIERSIDE_CLI_ARCHIVE -ErrorAction SilentlyContinue }
    }
    "app-build" {
        Get-Sidecar
        # The licence texts bundled with the app (bundle.resources); CI runs it with --strict.
        Invoke-Checked python @("app/licenses.py", "prepare")
        Use-Cargo
        Build-Command
        if (-not (Test-Path app/node_modules)) { Invoke-Checked npm @("--prefix", "app", "install", "--no-audit", "--no-fund") }
        Invoke-Checked npm (@("--prefix", "app", "run", "tauri", "build", "--", "--bundles", "nsis") + (Get-AppConfigArgs))
        Write-Host "Installer: app/src-tauri/target/release/bundle/nsis"
    }
    # The Windows installer built in a Linux container (app/docker/Dockerfile): needs only Docker. The setup
    # helper comes from that release's published image (:edge without -Version).
    "app-build-docker" {
        $out = "app/src-tauri/target/docker"
        $sidecar = "ghcr.io/hemi131/pierside:$(if ($Version) { $Version } else { 'edge' })"
        $env:DOCKER_BUILDKIT = "1"
        Invoke-Checked docker @("buildx", "build", "-f", "app/docker/Dockerfile", "--build-arg", "SIDECAR_IMAGE=$sidecar", "--build-arg", "VERSION=$Version", "--output", "type=local,dest=$out", ".")
        Get-ChildItem $out -Filter *.exe | ForEach-Object { Write-Host "Installer: $($_.FullName)" }
    }
    # Pierside's own engine (Windows, WSL2): the distro's rootfs, its sha256 and licence list in app/engine/out/.
    # Its version is app/engine/'s git tree (an installed engine is updated only when that changes; CI does
    # the same), with "-dev" for uncommitted changes there.
    "engine-rootfs" {
        $env:DOCKER_BUILDKIT = "1"
        $v = git rev-parse --short=12 HEAD:app/engine 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $v) { $v = "dev" }
        elseif (git status --porcelain -- app/engine) { $v = "$v-dev" }
        Invoke-Checked docker @("buildx", "build", "--target", "out", "--build-arg", "VERSION=$v", "--output", "type=local,dest=app/engine/out", "app/engine")
        Get-ChildItem app/engine/out -Filter "pierside-engine-$v-*" | ForEach-Object { Write-Host "Engine: $($_.FullName)" }
    }
    # Its firewall rules and updates, in privileged throwaway containers (dev/tests/engine/run.sh).
    "engine-test" { Invoke-Checked (Join-Path $env:ProgramFiles "Git\bin\bash.exe") @("dev/tests/engine/run.sh") }
    # The docker CLI for Windows terminals that the app downloads on demand (cli_download.rs), cross-built from
    # the engine's own docker sources (sources/, from engine-notices) with the engine's version, into
    # app/engine/out/pierside-docker-cli-<v>-windows-x86_64.tar.gz (+ .sha256, cli-licenses.txt).
    "engine-cli" {
        $env:DOCKER_BUILDKIT = "1"
        $v = git rev-parse --short=12 HEAD:app/engine 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $v) { $v = "dev" }
        elseif (git status --porcelain -- app/engine) { $v = "$v-dev" }
        # Only the docker origins' sources: BuildKit refuses some files elsewhere in sources/.
        $src = Join-Path ([System.IO.Path]::GetTempPath()) "pierside-cli-sources"
        Remove-Item -Recurse -Force $src -ErrorAction SilentlyContinue
        New-Item -ItemType Directory -Force $src | Out-Null
        $dirs = Get-ChildItem app/engine/sources -Directory | Where-Object { $_.Name -match '^docker(-cli-compose|-cli-buildx)?-\d' }
        if (-not $dirs) { throw "app/engine/sources has no docker sources: run ./make.ps1 engine-notices first" }
        $dirs | ForEach-Object { Copy-Item -Recurse $_.FullName (Join-Path $src $_.Name) }
        try {
            Invoke-Checked docker @("buildx", "build", "--target", "cli-out", "--build-context", "sources=$src", "--build-context", "extra=app/licenses-extra",
                "--build-arg", "VERSION=$v", "--output", "type=local,dest=app/engine/out", "app/engine")
        }
        finally { Remove-Item -Recurse -Force $src -ErrorAction SilentlyContinue }
        Get-ChildItem app/engine/out -Filter "pierside-docker-cli-$v-*" | ForEach-Object { Write-Host "Docker CLI: $($_.FullName)" }
    }
    "engine-notices" {
        # After a package change in app/engine/Dockerfile: the packages' licence files (notices/) and the
        # licence texts (license-texts/), committed; sources/ is gitignored (CI attaches its own to the release).
        $env:DOCKER_BUILDKIT = "1"
        # --no-cache: apk add takes Alpine's newest revisions now, as CI does (a cached layer keeps old ones).
        Invoke-Checked docker @("buildx", "build", "--no-cache", "--target", "base", "--load", "-t", "pierside-engine-base:notices", "app/engine")
        Invoke-Checked docker @("run", "--rm", "-v", "$((Resolve-Path app/engine).Path):/e", "pierside-engine-base:notices", "sh", "-c",
            "cp /lib/apk/db/installed /tmp/installed && apk add -q --no-cache curl git tar xz bzip2 zstd go && sh /e/notices.sh /tmp/installed /e/licenses-allowed.txt /e")
    }
    "logs" {
        $id = docker ps -q --filter "label=com.docker.compose.service=pierside" | Select-Object -First 1
        if (-not $id) { throw "backend container not running" }
        docker logs -f --tail 200 $id
    }
}
