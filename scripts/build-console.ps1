<#
.SYNOPSIS
    Build, verify, and package Console V2 frontend artifacts (W10, ACC-30).

.DESCRIPTION
    Installs frontend dependencies strictly from frontend/console/package-lock.json
    (no global npm dependencies), runs vue-tsc typechecking and Vite production build
    into src/orchestra/console/static/v2/, and verifies that v2/app.html and all
    referenced local assets exist without external URLs.

    Commands:
      Dev server:      Set-Location frontend/console; npm ci; npm run dev
      Build & verify:  ./scripts/build-console.ps1
      Verify only:     ./scripts/build-console.ps1 -VerifyOnly
      Build + wheel:   ./scripts/build-console.ps1 -Wheel
      Offline test:    uv run --offline pytest -q --basetemp=.pytest_tmp1 tests/unit/test_console_packaging.py
#>
param(
    [switch]$SkipInstall,
    [switch]$VerifyOnly,
    [switch]$Wheel
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$FrontendDir = Join-Path $RepoRoot "frontend\console"
$LockFile = Join-Path $FrontendDir "package-lock.json"
$StaticDir = Join-Path $RepoRoot "src\orchestra\console\static"
$OutDir = Join-Path $StaticDir "v2"
$EntryFile = Join-Path $OutDir "app.html"

function Invoke-NpmStep([string]$Name, [string[]]$NpmArgs) {
    Write-Host "==> $Name" -ForegroundColor Cyan
    & npm @NpmArgs
    if ($LASTEXITCODE -ne 0) {
        throw "Step '$Name' failed with exit code $LASTEXITCODE."
    }
}

function Test-ConsoleArtifacts {
    if (-not (Test-Path -LiteralPath $EntryFile -PathType Leaf)) {
        throw (
            "Missing Console V2 entry '$EntryFile'. " +
            "Run './scripts/build-console.ps1' (with Node.js installed) to build frontend/console into src/orchestra/console/static/v2/."
        )
    }

    $html = Get-Content -LiteralPath $EntryFile -Raw -Encoding UTF8
    $pattern = '(?:src|href)\s*=\s*"([^"]+)"'
    $matches = [regex]::Matches($html, $pattern)
    if ($matches.Count -eq 0) {
        throw "Console V2 entry '$EntryFile' contains no local asset references."
    }

    $localAssetCount = 0
    $missing = [System.Collections.Generic.List[string]]::new()
    foreach ($m in $matches) {
        $rawRef = $m.Groups[1].Value.Trim()
        if ([string]::IsNullOrWhiteSpace($rawRef) -or $rawRef.StartsWith("#")) {
            continue
        }
        if ($rawRef -match '^(?i)(https?:|//|data:)') {
            if ($rawRef -notmatch '^(?i)data:') {
                throw "Console V2 entry '$EntryFile' references external URL '$rawRef'; only local assets are allowed."
            }
            continue
        }
        if ($rawRef.StartsWith("/")) {
            throw "Console V2 entry '$EntryFile' uses root-absolute path '$rawRef'; Vite base './' is required."
        }

        $cleanRef = ($rawRef -split '[?#]')[0]
        $resolved = [System.IO.Path]::GetFullPath((Join-Path $OutDir $cleanRef))
        if (-not (Test-Path -LiteralPath $resolved -PathType Leaf)) {
            $missing.Add("$rawRef -> $resolved")
        }
        if ($cleanRef.StartsWith("./") -or $cleanRef.StartsWith("assets/")) {
            $localAssetCount++
        }
    }

    if ($missing.Count -gt 0) {
        throw ("Missing local assets referenced by '$EntryFile': " + ($missing -join "; "))
    }
    if ($localAssetCount -eq 0) {
        throw "Console V2 entry '$EntryFile' does not reference any built local './' assets."
    }

    Write-Host "Verified Console V2 artifacts at $OutDir (entry: app.html, refs: $($matches.Count))." -ForegroundColor Green
}

if (-not $VerifyOnly) {
    if (-not (Get-Command npm -ErrorAction SilentlyContinue)) {
        throw "npm was not found in PATH. Install Node.js (with npm) to build frontend/console, or pass -VerifyOnly to check existing artifacts."
    }
    if (-not (Test-Path -LiteralPath $LockFile -PathType Leaf)) {
        throw "Missing lockfile '$LockFile'. Restore frontend/console/package-lock.json before building."
    }

    Push-Location $FrontendDir
    try {
        if (-not $SkipInstall) {
            Invoke-NpmStep "frontend install (npm ci from package-lock.json)" @("ci", "--no-audit", "--no-fund")
        }
        Invoke-NpmStep "frontend typecheck (vue-tsc --noEmit)" @("run", "typecheck")
        Invoke-NpmStep "frontend build (vite build -> src/orchestra/console/static/v2)" @("run", "build")
    } finally {
        Pop-Location
    }
}

Test-ConsoleArtifacts

if ($Wheel) {
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        throw "uv was not found in PATH. Install uv to build the Python wheel."
    }
    Write-Host "==> build wheel (uv build --wheel)" -ForegroundColor Cyan
    & uv build --wheel
    if ($LASTEXITCODE -ne 0) {
        throw "uv build --wheel failed with exit code $LASTEXITCODE."
    }

    $distDir = Join-Path $RepoRoot "dist"
    $wheelFile = Get-ChildItem -LiteralPath $distDir -Filter "*.whl" | Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if (-not $wheelFile) {
        throw "No .whl file found in '$distDir' after uv build --wheel."
    }

    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [System.IO.Compression.ZipFile]::OpenRead($wheelFile.FullName)
    try {
        $entries = $zip.Entries | ForEach-Object { $_.FullName }
        $expectedEntry = "orchestra/console/static/v2/app.html"
        if ($entries -notcontains $expectedEntry) {
            throw "Wheel '$($wheelFile.Name)' is missing '$expectedEntry'."
        }
        $leakedSource = $entries | Where-Object { $_ -like "frontend/console/*" }
        if ($leakedSource) {
            throw "Wheel '$($wheelFile.Name)' unexpectedly includes frontend source files."
        }
    } finally {
        $zip.Dispose()
    }
    Write-Host "Verified wheel '$($wheelFile.Name)' contains orchestra/console/static/v2/app.html." -ForegroundColor Green
}
