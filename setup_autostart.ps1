$ErrorActionPreference = "Stop"

$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$taskName = "Cobranzas Backend"
$appDataDirectory = Join-Path $env:APPDATA "CobranzasBackend"
$currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name

function Get-SettingDefault {
    param(
        [string]$Name,
        [string]$Fallback
    )

    $value = [Environment]::GetEnvironmentVariable($Name, "Process")
    if ([string]::IsNullOrWhiteSpace($value)) {
        $value = [Environment]::GetEnvironmentVariable($Name, "User")
    }
    if ([string]::IsNullOrWhiteSpace($value)) {
        $value = $Fallback
    }
    return $value
}

function Read-Setting {
    param(
        [string]$Prompt,
        [string]$Default
    )

    $value = Read-Host "$Prompt [$Default]"
    if ([string]::IsNullOrWhiteSpace($value)) {
        return $Default
    }
    return $value.Trim()
}

$databaseHost = Read-Setting "Servidor PostgreSQL" (Get-SettingDefault "PGHOST" "127.0.0.1")
$databasePort = Read-Setting "Puerto PostgreSQL" (Get-SettingDefault "PGPORT" "5432")
$databaseName = Read-Setting "Base de datos" (Get-SettingDefault "PGDATABASE" "cobranzas")

$parsedPort = 0
if ([string]::IsNullOrWhiteSpace($databaseHost) -or
    [string]::IsNullOrWhiteSpace($databaseName) -or
    -not [int]::TryParse($databasePort, [ref]$parsedPort) -or
    $parsedPort -lt 1 -or $parsedPort -gt 65535) {
    throw "Indica un host, una base de datos y un puerto entre 1 y 65535."
}

$pythonExe = (& python -c "import sys; print(sys.executable)").Trim()
if ($LASTEXITCODE -ne 0 -or -not (Test-Path $pythonExe)) {
    throw "Python was not found. Install the project dependencies before configuring automatic startup."
}
& $pythonExe -c "import fastapi, psycopg2, uvicorn"
if ($LASTEXITCODE -ne 0) {
    throw "Dependencies are missing. Run: python -m pip install -r requirements.txt"
}

foreach ($setting in @(
    @{ Name = "PGHOST"; Value = $databaseHost },
    @{ Name = "PGPORT"; Value = $databasePort },
    @{ Name = "PGDATABASE"; Value = $databaseName }
)) {
    [Environment]::SetEnvironmentVariable($setting.Name, $setting.Value, "User")
    [Environment]::SetEnvironmentVariable($setting.Name, $setting.Value, "Process")
}

Import-Module ScheduledTasks
$serverCertificate = Join-Path $appDataDirectory "tls\server.crt"
$serverKey = Join-Path $appDataDirectory "tls\server.key"
if ((Test-Path $serverCertificate) -xor (Test-Path $serverKey)) {
    throw "Incomplete TLS configuration. Run enable_lan_access.ps1 to repair it."
}
$bindHost = "127.0.0.1"
$tlsArguments = ""
if ((Test-Path $serverCertificate) -and (Test-Path $serverKey)) {
    $bindHost = "0.0.0.0"
    $tlsArguments = " --ssl-certfile `"$serverCertificate`" --ssl-keyfile `"$serverKey`""
}
$uvicornArguments = "-m uvicorn app.main:app --host $bindHost --port 8765$tlsArguments"
$action = New-ScheduledTaskAction `
    -Execute $pythonExe `
    -Argument $uvicornArguments `
    -WorkingDirectory $projectRoot
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $currentUser
$principal = New-ScheduledTaskPrincipal `
    -UserId $currentUser `
    -LogonType Interactive `
    -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Principal $principal `
    -Settings $settings `
    -Description "Starts the local Cobranzas backend at Windows logon." `
    -Force | Out-Null

Write-Host "Configuración lista. No se guardaron credenciales PostgreSQL."
Write-Host "El backend iniciará al entrar a Windows: http://127.0.0.1:8765"
