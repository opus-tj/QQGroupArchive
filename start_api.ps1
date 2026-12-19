param(
    [string]$Config = (Join-Path $PSScriptRoot "api_config.json")
)

# Local-only service. Binding is fixed in qq_api.py to 127.0.0.1:8000.
$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
if (-not (Test-Path -LiteralPath $Config)) {
    Copy-Item -LiteralPath (Join-Path $root "api_config.example.json") -Destination (Join-Path $root "api_config.json")
    throw "Created api_config.json from the example. Set a long random token and authorized_groups, then run again."
}
$env:QQ_API_CONFIG = (Resolve-Path -LiteralPath $Config).Path
$env:PYTHONUTF8 = "1"

# Use normal-installation Python 3.12 (medium integrity) with the project's
# virtual-environment site-packages on PYTHONPATH.
$python = $env:QQ_API_PYTHON
if (-not $python) { $python = Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe" }
if (-not (Test-Path -LiteralPath $python)) { throw "Python 3.12 not found; set QQ_API_PYTHON to its absolute path." }
$deps = Join-Path $root ".venv\Lib\site-packages"
if (Test-Path -LiteralPath $deps) {
    if ($env:PYTHONPATH) { $env:PYTHONPATH = "$deps;$env:PYTHONPATH" } else { $env:PYTHONPATH = $deps }
}
& $python (Join-Path $root "qq_api.py") --config $env:QQ_API_CONFIG
exit $LASTEXITCODE
