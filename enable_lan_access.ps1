$ErrorActionPreference = "Stop"

$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$taskName = "Cobranzas Backend"
$firewallRuleName = "Cobranzas Backend HTTPS"
$currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = [System.Security.Principal.WindowsPrincipal]::new(
    [System.Security.Principal.WindowsIdentity]::GetCurrent()
)
if (-not $principal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Run this script from PowerShell opened with 'Run as administrator'."
}

$task = Get-ScheduledTask -TaskName $taskName -ErrorAction Stop
$taskAction = $task.Actions | Select-Object -First 1
$pythonExe = $taskAction.Execute
if (-not (Test-Path $pythonExe)) {
    throw "The Python executable configured in the scheduled task was not found."
}

$network = Get-NetConnectionProfile |
    Where-Object { $_.IPv4Connectivity -ne "NoTraffic" } |
    Select-Object -First 1
if (-not $network) {
    throw "No active IPv4 network profile was found."
}
Write-Host "Active network: $($network.Name) ($($network.InterfaceAlias)), profile $($network.NetworkCategory)"
$confirmOfficeNetwork = Read-Host "Confirm this is the trusted office network and set its profile to Private? (Y/N)"
if ($confirmOfficeNetwork -notmatch "^(?i:y|yes)$") {
    throw "Network profile was not changed."
}
if ($network.NetworkCategory -ne "Private") {
    Set-NetConnectionProfile -InterfaceIndex $network.InterfaceIndex -NetworkCategory Private
    $network = Get-NetConnectionProfile |
        Where-Object { $_.InterfaceIndex -eq $network.InterfaceIndex } |
        Select-Object -First 1
}

$address = Get-NetIPAddress -InterfaceIndex $network.InterfaceIndex -AddressFamily IPv4 |
    Where-Object {
        $_.IPAddress -notmatch "^(127\.|169\.254\.)" -and
        $_.AddressState -eq "Preferred"
    } |
    Select-Object -First 1
if (-not $address) {
    throw "No usable IPv4 address was found on the active network."
}
$serverAddress = $address.IPAddress
$computerName = $env:COMPUTERNAME
$networkCidr = (& $pythonExe -c "import ipaddress; print(ipaddress.ip_interface('$serverAddress/$($address.PrefixLength)').network)").Trim()
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($networkCidr)) {
    throw "Could not determine the office subnet for the firewall rule."
}

$openssl = Get-Command openssl -ErrorAction SilentlyContinue
if ($openssl) {
    $opensslExe = $openssl.Source
}
else {
    $opensslExe = "C:\Program Files\Git\usr\bin\openssl.exe"
}
if (-not (Test-Path $opensslExe)) {
    throw "OpenSSL was not found. Install Git for Windows or add OpenSSL to PATH."
}

$credentialDirectory = Join-Path $env:APPDATA "CobranzasBackend"
$tlsDirectory = Join-Path $credentialDirectory "tls"
$serverCertificate = Join-Path $tlsDirectory "server.crt"
$serverKey = Join-Path $tlsDirectory "server.key"
$rootCertificate = Join-Path $projectRoot "Cobranzas-Office-RootCA.cer"
$caCertificate = Join-Path $tlsDirectory "root-ca.pem"
$configFile = Join-Path $tlsDirectory "openssl.cnf"
$caKey = Join-Path $tlsDirectory "root-ca.key"
$csrFile = Join-Path $tlsDirectory "server.csr"
$serialFile = Join-Path $tlsDirectory "root-ca.srl"

if ((Test-Path $serverCertificate) -or (Test-Path $serverKey) -or (Test-Path $caCertificate)) {
    throw "TLS files already exist. Do not regenerate them automatically; contact the project maintainer to rotate the certificate."
}

New-Item -ItemType Directory -Path $tlsDirectory -Force | Out-Null
& icacls.exe $tlsDirectory /inheritance:r /grant:r "${currentUser}:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "Could not restrict permissions on the TLS directory."
}

$opensslConfig = @"
[ req ]
default_md = sha256
prompt = no
distinguished_name = req_dn
req_extensions = server_req

[ req_dn ]
CN = $computerName

[ server_req ]
subjectAltName = @alt_names

[ root_ca ]
basicConstraints = critical,CA:TRUE,pathlen:0
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash

[ server_certificate ]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature,keyEncipherment
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid,issuer
subjectAltName = @alt_names

[ alt_names ]
DNS.1 = $computerName
IP.1 = $serverAddress
IP.2 = 127.0.0.1
"@
[System.IO.File]::WriteAllText(
    $configFile,
    $opensslConfig,
    [System.Text.UTF8Encoding]::new($false)
)

Push-Location $tlsDirectory
try {
    & $opensslExe req -x509 -newkey rsa:3072 -nodes -keyout $caKey -out $caCertificate -days 3650 -sha256 -subj "/CN=Cobranzas Office Root CA" -config $configFile -extensions root_ca
    if ($LASTEXITCODE -ne 0) { throw "Could not create the office certificate authority." }

    & $opensslExe req -new -newkey rsa:2048 -nodes -keyout $serverKey -out $csrFile -sha256 -subj "/CN=$computerName" -config $configFile -reqexts server_req
    if ($LASTEXITCODE -ne 0) { throw "Could not create the HTTPS server certificate request." }

    & $opensslExe x509 -req -in $csrFile -CA $caCertificate -CAkey $caKey -CAserial $serialFile -CAcreateserial -out $serverCertificate -days 825 -sha256 -extfile $configFile -extensions server_certificate
    if ($LASTEXITCODE -ne 0) { throw "Could not sign the HTTPS server certificate." }

    & $opensslExe x509 -in $caCertificate -outform DER -out $rootCertificate
    if ($LASTEXITCODE -ne 0) { throw "Could not export the public office certificate." }
}
finally {
    Pop-Location
}

Remove-Item $caKey, $csrFile, $serialFile, $configFile -Force -ErrorAction SilentlyContinue
& icacls.exe $serverKey /inheritance:r /grant:r "${currentUser}:F" "*S-1-5-18:F" | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "Could not restrict permissions on the HTTPS private key."
}
Import-Certificate -FilePath $rootCertificate -CertStoreLocation Cert:\CurrentUser\Root | Out-Null

$existingRule = Get-NetFirewallRule -DisplayName $firewallRuleName -ErrorAction SilentlyContinue
if ($existingRule) {
    $existingRule | Remove-NetFirewallRule
}
New-NetFirewallRule `
    -DisplayName $firewallRuleName `
    -Description "HTTPS access to Cobranzas, limited to the detected office subnet." `
    -Direction Inbound `
    -Action Allow `
    -Protocol TCP `
    -LocalPort 8765 `
    -RemoteAddress LocalSubnet `
    -Profile Private | Out-Null

$arguments = "-m uvicorn app.main:app --host 0.0.0.0 --port 8765 --ssl-certfile `"$serverCertificate`" --ssl-keyfile `"$serverKey`""
$action = New-ScheduledTaskAction `
    -Execute $pythonExe `
    -Argument $arguments `
    -WorkingDirectory $projectRoot
Set-ScheduledTask -TaskName $taskName -Action $action | Out-Null

$listenerPids = @(
    Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess -Unique
)
foreach ($listenerPid in $listenerPids) {
    $listenerProcess = Get-Process -Id $listenerPid -ErrorAction Stop
    if ($listenerProcess.ProcessName -ne "python") {
        throw "Port 8765 is occupied by a non-Python process (PID $listenerPid); it was not stopped."
    }

    $stopCurrentServer = Read-Host "Stop the current local server (PID $listenerPid) to switch it to HTTPS? (Y/N)"
    if ($stopCurrentServer -notmatch "^(?i:y|yes)$") {
        Write-Host "The task and firewall are configured. Stop the old server before starting the task."
        return
    }
    Stop-Process -Id $listenerPid -Force
}

Start-ScheduledTask -TaskName $taskName
$healthCheck = "import ssl,urllib.request; print(urllib.request.urlopen('https://127.0.0.1:8765/health', context=ssl._create_unverified_context(), timeout=3).read().decode())"
$healthy = $false
for ($attempt = 0; $attempt -lt 20; $attempt++) {
    & $pythonExe -c $healthCheck 2>$null
    if ($LASTEXITCODE -eq 0) {
        $healthy = $true
        break
    }
    Start-Sleep -Seconds 1
}
if (-not $healthy) {
    throw "The task was started, but the HTTPS health check did not succeed. Check the task history and server logs."
}

Write-Host "HTTPS is ready at https://${serverAddress}:8765"
Write-Host "Office subnet allowed by the firewall: $networkCidr"
Write-Host "Copy this public certificate to the office computers and trust it: $rootCertificate"
