# Build LeadHunter-Setup-<version>.exe on THIS PC (same steps as the GitHub workflow).
#   powershell -ExecutionPolicy Bypass -File installer\build-local.ps1 -Version 1.1.0
# Needs: Python, Inno Setup 6 (winget install JRSoftware.InnoSetup). Output: installer\installer-output\
param([string]$Version = "1.1.0", [string]$PyVersion = "3.14.8", [switch]$WithSeed)
# Default = CLEAN build: no database, no browser data, no API key, no real people.
# -WithSeed bundles the owner's current DB + seed.json (private; never for others).
$ErrorActionPreference = "Stop"
$ws = Split-Path $PSScriptRoot -Parent
$dl = Join-Path $ws "build-downloads"      # cached between builds (git-ignored)
$payload = Join-Path $ws "build\payload"
$inst = Join-Path $ws "build\installer"
New-Item -ItemType Directory -Force -Path $dl | Out-Null
function Sha256($p) { (Get-FileHash -Algorithm SHA256 -Path $p).Hash.ToLower() }
function Get-File($url, $name) {
    $out = Join-Path $dl $name
    if (-not (Test-Path $out)) { Write-Host "Downloading $name ..."; & curl.exe -L --fail --retry 5 -C - -o $out $url; if ($LASTEXITCODE -ne 0) { throw "download failed: $url" } }
    return $out
}
function Latest-Tag($repo, $fallback) {
    try {
        $loc = (& curl.exe -sI "https://github.com/$repo/releases/latest" | Select-String -Pattern "^location:" -CaseSensitive:$false | Select-Object -First 1)
        if ($loc) { return ($loc.ToString() -replace '.*/tag/', '').Trim() }
    } catch { }
    Write-Host "Latest lookup failed for $repo - using cached $fallback"
    return $fallback
}

$bunTag = Latest-Tag "oven-sh/bun" "bun-v1.4.5"; $ollamaTag = Latest-Tag "ollama/ollama" "v0.40.19"
$bunUrl = "https://github.com/oven-sh/bun/releases/download/$bunTag/bun-windows-x64.zip"
$ollamaUrl = "https://github.com/ollama/ollama/releases/download/$ollamaTag/OllamaSetup.exe"
$pyUrl = "https://www.python.org/ftp/python/$PyVersion/python-$PyVersion-amd64.exe"
$ariaUrl = "https://github.com/aria2/aria2/releases/download/release-1.37.0/aria2-1.37.0-win-64bit-build1.zip"
$bunZip = Get-File $bunUrl "bun-windows-x64.zip"
$pyExe = Get-File $pyUrl "python-installer.exe"
$ollamaExe = Get-File $ollamaUrl "OllamaSetup.exe"
$ariaZip = Get-File $ariaUrl "aria2c.zip"

# Pinned requirements + Chromium revision from a clean venv.
$venv = Join-Path $dl "venv"
if (-not (Test-Path $venv)) { python -m venv $venv }
& "$venv\Scripts\python.exe" -m pip install -q -r (Join-Path $ws "agent\requirements.txt")
& "$venv\Scripts\python.exe" -m pip freeze | Out-File -Encoding ascii (Join-Path $dl "requirements-pinned.txt")
$pwDir = & "$venv\Scripts\python.exe" -c "import os, playwright; print(os.path.dirname(playwright.__file__))"
$rev = ""
$bj = Join-Path $pwDir "driver\package\browsers.json"
if (Test-Path $bj) { $rev = ((Get-Content $bj -Raw | ConvertFrom-Json).browsers | Where-Object { $_.name -eq "chromium" } | Select-Object -First 1).revision }

$downloads = @{
    bun = @{ url = $bunUrl; sha256 = (Sha256 $bunZip); version = ($bunTag -replace '^bun-v', '') }
    python = @{ url = $pyUrl; sha256 = (Sha256 $pyExe); version = $PyVersion }
    ollama = @{ url = $ollamaUrl; sha256 = (Sha256 $ollamaExe); version = ($ollamaTag -replace '^v', '') }
    chromiumRevision = "$rev"
}
if (Test-Path (Join-Path $ws "build")) { Remove-Item (Join-Path $ws "build") -Recurse -Force }
New-Item -ItemType Directory -Force -Path $payload, $inst | Out-Null
$downloads | ConvertTo-Json -Depth 4 | Out-File -Encoding utf8 (Join-Path $inst "downloads.json")
$ariaTmp = Join-Path $dl "aria-tmp"
if (-not (Test-Path $ariaTmp)) { Expand-Archive $ariaZip $ariaTmp -Force }
Copy-Item (Get-ChildItem $ariaTmp -Recurse -Filter aria2c.exe | Select-Object -First 1).FullName $inst

# App payload (no .git, node_modules, venv, sessions, junk).
foreach ($d in "src", "public", "extension") { Copy-Item (Join-Path $ws $d) $payload -Recurse -Force }
# agent: skip live browser profiles / data / debug up front (they can be locked by a running agent
# and must never ship anyway). robocopy exit codes 0-7 are success.
& robocopy (Join-Path $ws "agent") (Join-Path $payload "agent") /E /XD profiles data debug smoke __pycache__ .pytest_cache .venv /XF "leadhunter.db*" /NFL /NDL /NJH /NJS /NP | Out-Null
if ($LASTEXITCODE -ge 8) { throw "robocopy of agent failed ($LASTEXITCODE)" }
foreach ($f in "package.json", "bun.lock", "bunfig.toml", "start.bat", "vite.config.ts", "tsconfig.json", "components.json") { Copy-Item (Join-Path $ws $f) $payload -Force }
foreach ($j in "agent\__pycache__", "agent\.pytest_cache", "agent\.venv", "agent\profiles", "agent\leadhunter.db", "agent\tests\__pycache__", "agent\smoke", "agent\data", "agent\debug") {
    $p = Join-Path $payload $j; if (Test-Path $p) { Remove-Item $p -Recurse -Force }
}
Get-ChildItem (Join-Path $payload "agent") -File | Where-Object { $_.Extension -eq ".png" -or $_.Name -like "*.bak*" -or $_.Name -eq "bench_result.txt" } | Remove-Item -Force
Get-ChildItem (Join-Path $payload "agent") -Filter "leadhunter.db*" -File | Remove-Item -Force
Get-ChildItem $payload -Recurse -Filter "*.pyc" | Remove-Item -Force

# Safety net: no browser profile / cookies / session may ever ship.
Get-ChildItem $payload -Recurse -Force -Directory | Where-Object { $_.Name -match '^(\.chrome-profile|profiles|User Data)$' } | ForEach-Object { Remove-Item $_.FullName -Recurse -Force }
if (Get-ChildItem $payload -Recurse -Force -File | Where-Object { $_.Name -in 'Cookies', 'Login Data', 'Local State' }) { throw "Payload contains browser session files." }

if ($WithSeed) {
    $seedDb = Join-Path $payload "agent\leadhunter.db"
    python -I -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" (Join-Path $ws "agent\leadhunter.db") $seedDb
    $seedJson = Join-Path $ws "installer\seed\leadhunter-v2.json"
    if (Test-Path $seedJson) { Copy-Item $seedJson (Join-Path $payload "public\seed.json") -Force }
} else {
    # Clean build: also drop files that hold real people's data (dev gold-set exports).
    foreach ($g in "gold_label.html", "gold_labels.json", "gold_eval_cache.json", "gold_eval_result.txt") {
        $gp = Join-Path $payload "agent\$g"; if (Test-Path $gp) { Remove-Item $gp -Force }
    }
}

Copy-Item (Join-Path $ws "installer\setup-helper.ps1") $inst -Force
Copy-Item (Join-Path $ws "installer\Run-LeadHunter.bat") $inst -Force
Copy-Item (Join-Path $dl "requirements-pinned.txt") (Join-Path $payload "agent\requirements-pinned.txt") -Force
@{ version = $Version } | ConvertTo-Json | Out-File -Encoding ascii (Join-Path $payload "version.json")
python (Join-Path $ws "installer\manifest-gen.py") $payload $Version (Join-Path $payload "manifest.json")

$iscc = Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe"
if (-not (Test-Path $iscc)) { $iscc = "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" }
& $iscc "/DMyAppVersion=$Version" "/DAppSrc=$ws" (Join-Path $ws "installer\leadhunter.iss")
if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed" }
Get-Item (Join-Path $ws "installer\installer-output\LeadHunter-Setup-$Version.exe") | Select-Object FullName, Length
