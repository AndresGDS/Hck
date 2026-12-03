# Prueba de pago real de extremo a extremo: crea un cobro libre de $1, abre el QR
# y espera a que pey avise por webhook (o la reconciliacion lo detecte).
#
# Antes: tener Aparta corriendo (uvicorn app.main:app_produccion --factory --port 8000) con PEY_* y ADMIN_TOKEN en .env,
# y el webhook de pey apuntando a  <URL publica>/webhooks/pey
#
# Uso:
#   .\probar_pago_real.ps1
#   .\probar_pago_real.ps1 -Monto 1 -Base http://127.0.0.1:8000 -EsperaMax 600
param(
    [double]$Monto = 1,
    [string]$Base = "http://127.0.0.1:8000",
    [int]$EsperaMax = 600
)

$ErrorActionPreference = "Stop"
$Base = $Base.TrimEnd("/")

# --- ADMIN_TOKEN: de la variable de entorno o del .env (nunca se imprime) ---
$token = $env:ADMIN_TOKEN
if (-not $token -and (Test-Path ".env")) {
    $linea = Get-Content ".env" | Where-Object { $_ -match "^\s*ADMIN_TOKEN\s*=" } | Select-Object -First 1
    if ($linea) { $token = ($linea -split "=", 2)[1].Trim().Trim('"').Trim("'") }
}
if (-not $token -or $token -like "REEMPLAZAR*") {
    Write-Host "No encontre ADMIN_TOKEN. Ponlo en .env o en la variable de entorno ADMIN_TOKEN." -ForegroundColor Red
    exit 1
}
$h = @{ "X-Admin-Token" = $token }

# --- 1. La app responde? ---
try {
    Invoke-RestMethod -Uri "$Base/api/admin/resumen" -Headers $h -TimeoutSec 10 | Out-Null
} catch {
    Write-Host "No pude hablar con Aparta en $Base (revisa que uvicorn este corriendo y el ADMIN_TOKEN)." -ForegroundColor Red
    Write-Host $_.Exception.Message
    exit 1
}

# --- 2. Crear el cobro libre ---
$cuerpo = @{ monto = $Monto; concepto = "Prueba pago real"; canal = "qr" } | ConvertTo-Json
try {
    $cobro = Invoke-RestMethod -Method Post -Uri "$Base/api/admin/cobros-libres" -Headers $h `
        -ContentType "application/json" -Body $cuerpo -TimeoutSec 30
} catch {
    Write-Host "No se pudo crear el cobro (pey rechazo o hay cobros pausados):" -ForegroundColor Red
    if ($_.ErrorDetails.Message) { Write-Host $_.ErrorDetails.Message } else { Write-Host $_.Exception.Message }
    exit 1
}
Write-Host ("Cobro #{0} creado por ${1} MXN. Vence: {2}" -f $cobro.id, $cobro.monto, $cobro.expira_en) -ForegroundColor Green

# --- 3. Bajar el QR y abrirlo ---
$svg = Join-Path $PWD ("qr_cobro_{0}.svg" -f $cobro.id)
Invoke-WebRequest -Uri ("$Base" + $cobro.qr_url) -Headers $h -OutFile $svg -TimeoutSec 30
Start-Process $svg
Write-Host "Escanea el QR con la app de tu banco (CoDi) y paga. Esperando confirmacion..." -ForegroundColor Cyan

# --- 4. Esperar el pago ---
$inicio = Get-Date
$ultimo = ""
while (((Get-Date) - $inicio).TotalSeconds -lt $EsperaMax) {
    Start-Sleep -Seconds 3
    $c = Invoke-RestMethod -Uri "$Base/api/admin/cobros/$($cobro.id)" -Headers $h -TimeoutSec 15
    if ($c.estado -ne $ultimo) {
        Write-Host ("[{0}] estado: {1}" -f (Get-Date -Format "HH:mm:ss"), $c.estado)
        $ultimo = $c.estado
    }
    if ($c.estado -eq "pagado") {
        $seg = [int]((Get-Date) - $inicio).TotalSeconds
        Write-Host ("PAGO DETECTADO a los {0} s. pagado_en: {1}" -f $seg, $c.pagado_en) -ForegroundColor Green
        Remove-Item $svg -ErrorAction SilentlyContinue
        exit 0
    }
    if ($c.estado -in @("expirado", "cancelado", "fallido")) {
        Write-Host ("El cobro termino como '{0}' sin pago." -f $c.estado) -ForegroundColor Yellow
        exit 2
    }
}
Write-Host "Se acabo el tiempo de espera sin ver el pago. Si ya pagaste, revisa el webhook de pey y los logs de uvicorn." -ForegroundColor Yellow
exit 3
