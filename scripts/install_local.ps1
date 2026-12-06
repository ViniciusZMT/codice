$ErrorActionPreference = "Stop"

$RootDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$VenvDir = if ($env:PFO_VENV_DIR) { $env:PFO_VENV_DIR } else { Join-Path $RootDir ".venv-pfo" }

Write-Host "[codice] Raiz do monorepo: $RootDir"
Write-Host "[codice] Criando/atualizando venv em: $VenvDir"

if (-not (Test-Path (Join-Path $VenvDir "Scripts\python.exe"))) {
    python -m venv $VenvDir
}

$VenvPy = Join-Path $VenvDir "Scripts\python.exe"
$VenvPip = Join-Path $VenvDir "Scripts\pip.exe"
$VenvPfo = Join-Path $VenvDir "Scripts\pfo.exe"

& $VenvPip install --upgrade pip | Out-Null
& $VenvPip install -e (Join-Path $RootDir "motor")

Write-Host "[codice] Verificando motor pfo..."
& $VenvPfo core version

Write-Host "[codice] Executando verificação unificada..."
& $VenvPy (Join-Path $RootDir "scripts\verify_all.py")
