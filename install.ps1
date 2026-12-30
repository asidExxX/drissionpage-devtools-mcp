param([string]$Python = "python")
$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot
& $Python -m venv (Join-Path $Root '.venv')
if ($LASTEXITCODE -ne 0) { throw 'Failed to create Python virtual environment.' }
$VenvPython = Join-Path $Root '.venv\Scripts\python.exe'
& $VenvPython -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { throw 'Failed to upgrade pip.' }
& $VenvPython -m pip install -e $Root
if ($LASTEXITCODE -ne 0) { throw 'Failed to install the MCP server.' }
Write-Host 'Install complete (Python only; no Node.js/npm required).'
Write-Host ("Command: " + (Join-Path $Root '.venv\Scripts\drissionpage-devtools-mcp.exe'))
