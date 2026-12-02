param([switch]$BackendOnly)
$ErrorActionPreference = 'Stop'
Set-Location (Split-Path $PSScriptRoot)
$package = Get-Content -LiteralPath package.json -Raw -Encoding UTF8 | ConvertFrom-Json
$tauri = Get-Content -LiteralPath src-tauri/tauri.conf.json -Raw -Encoding UTF8 | ConvertFrom-Json
$version = $package.version
if ($version -ne $tauri.version) { throw 'package.json and tauri.conf.json versions must match.' }
$python = Join-Path (Get-Location) '.venv/Scripts/python.exe'
if (!(Test-Path $python)) { throw 'Create .venv and install backend/requirements.txt first.' }
$icon = (Resolve-Path src-tauri/icons/icon.ico).Path
& $python -m PyInstaller --noconfirm --onedir --noconsole --name RainDeskAgent --distpath src-tauri/resources --workpath .work/pyinstaller --specpath .work --paths backend --hidden-import win32timezone --hidden-import uvicorn.logging --hidden-import uvicorn.loops.asyncio --hidden-import uvicorn.protocols.http.h11_impl --hidden-import uvicorn.protocols.websockets.websockets_impl --hidden-import uvicorn.lifespan.on --collect-data pptx --icon $icon backend/agent.py
if ($LASTEXITCODE) { exit $LASTEXITCODE }
Copy-Item -LiteralPath THIRD-PARTY.txt -Destination src-tauri/resources/RainDeskAgent/THIRD-PARTY.txt -Force
if ($BackendOnly) { exit 0 }
& npm.cmd run tauri -- build
if ($LASTEXITCODE) { exit $LASTEXITCODE }
New-Item -Force -ItemType Directory release | Out-Null
$installer = "RainDesk_${version}_x64-setup.exe"
$destination = Join-Path 'release' $installer
Copy-Item -LiteralPath (Join-Path 'src-tauri/target/release/bundle/nsis' $installer) -Destination $destination -Force
$hasher = [System.Security.Cryptography.SHA256]::Create()
$stream = [System.IO.File]::OpenRead((Join-Path (Get-Location) $destination))
try {
    $hash = [System.BitConverter]::ToString($hasher.ComputeHash($stream)).Replace('-', '').ToLowerInvariant()
} finally {
    $stream.Dispose()
    $hasher.Dispose()
}
Set-Content -LiteralPath "$destination.sha256" -Value "$hash  $installer" -Encoding ASCII
Write-Output "Release ready: $destination"
