$ErrorActionPreference = "Stop"

$RootDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$VenvDir = if ($env:PFO_VENV_DIR) { $env:PFO_VENV_DIR } else { Join-Path $RootDir ".venv-pfo" }

Write-Host "[pfo-assistant] Raiz do monorepo: $RootDir"
Write-Host "[pfo-assistant] Criando/atualizando venv em: $VenvDir"

if (-not (Test-Path (Join-Path $VenvDir "Scripts\python.exe"))) {
    python -m venv $VenvDir
}

$VenvPy = Join-Path $VenvDir "Scripts\python.exe"
$VenvPip = Join-Path $VenvDir "Scripts\pip.exe"
$VenvPfo = Join-Path $VenvDir "Scripts\pfo.exe"

& $VenvPip install --upgrade pip | Out-Null
& $VenvPip install -e (Join-Path $RootDir "motor")

Write-Host "[pfo-assistant] Verificando motor pfo..."
& $VenvPfo core version

Write-Host "[pfo-assistant] Executando verificação unificada..."
& $VenvPy (Join-Path $RootDir "scripts\verify_all.py")
