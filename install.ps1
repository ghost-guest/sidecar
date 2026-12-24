# skr installer (Windows PowerShell, no admin required)
#   powershell -ExecutionPolicy Bypass -File install.ps1
#   powershell -ExecutionPolicy Bypass -File install.ps1 -Vector
#   powershell -ExecutionPolicy Bypass -File install.ps1 -NoHook
param(
  [switch]$Vector,
  [switch]$NoHook
)

$ErrorActionPreference = "Stop"
$Dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Src = Join-Path $Dir "src"

# locate a python
$py = $null
foreach ($cand in @($env:SKR_PYTHON, "python", "python3", "py")) {
  if (-not $cand) { continue }
  try {
    $ver = & $cand -c "import sys;print(sys.version_info[0]*100+sys.version_info[1])" 2>$null
    if ($LASTEXITCODE -eq 0 -and [int]$ver -ge 311) { $py = $cand; break }
  } catch { }
}
if (-not $py) {
  Write-Host "python 3.11+ not found. set SKR_PYTHON or install python first." -ForegroundColor Red
  exit 1
}

$env:PYTHONPATH = "$Src;$env:PYTHONPATH"

Write-Host "== skr install =="
Write-Host "source: $Src"
& $py -m skr init
& $py -m skr index --no-mcp 2>$null

if ($Vector) {
  Write-Host "== vector tier =="
  & $py -m skr setup-vector
  $venvPy = Join-Path $env:USERPROFILE ".skr\venv\Scripts\python.exe"
  & $venvPy -m skr models install
  & $venvPy -m skr index --force --embed
}

if (-not $NoHook) {
  & $py -m skr install claude
}

& $py -m skr ensure
& $py -m skr doctor | Out-Host

Write-Host ""
Write-Host "done. check:  $Dir\bin\skr.cmd status"
