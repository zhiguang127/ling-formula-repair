# Use the project's portable Windows runtime and put all project scratch files on the same drive.
$ErrorActionPreference = 'Stop'
$project = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$runtime = Join-Path $project '.runtime'
$python = Join-Path $project '.venv/Scripts/python.exe'
$nodeDir = Join-Path $runtime 'node'
$office = Join-Path $runtime 'lo/SourceDir/LibreOffice/program/soffice.com'
if (-not (Test-Path -LiteralPath $python) -or -not (Test-Path -LiteralPath (Join-Path $nodeDir 'node.exe'))) {
    throw "Project-local Python and Node required. See README.md."
}
$env:TEMP = Join-Path $runtime 'tmp'
$env:TMP = $env:TEMP
$env:TMPDIR = $env:TEMP
$env:UV_CACHE_DIR = Join-Path $runtime 'cache/uv'
$env:npm_config_cache = Join-Path $runtime 'cache/npm'
$env:XDG_CACHE_HOME = Join-Path $runtime 'cache'
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:NODE_PATH = Join-Path $project 'node_modules'
$env:PATH = $nodeDir + [IO.Path]::PathSeparator + $env:PATH
if (Test-Path -LiteralPath $office) { $env:SOFFICE = $office }
New-Item -ItemType Directory -Force -Path $env:TEMP | Out-Null
Push-Location -LiteralPath $project
try {
    & $python @args
    $code = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $code
