# One-time setup: virtual environment, dependencies, firewall rule.
# Run from anywhere:  powershell -ExecutionPolicy Bypass -File scripts\setup.ps1
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$python = Join-Path $root '.venv\Scripts\python.exe'

if (-not (Test-Path $python)) { python -m venv (Join-Path $root '.venv') }
& $python -m pip install --quiet --disable-pip-version-check -e "$root[dev]"
if ($LASTEXITCODE -ne 0) { throw 'Installing dependencies failed.' }

# The Tello sends telemetry and video to us unprompted, which Windows Firewall blocks.
# This allows only those two ports, and only from the drone's address.
$name = 'AutoTello telemetry and video'
if (Get-NetFirewallRule -DisplayName $name -ErrorAction Ignore) {
    Write-Host 'Firewall rule already present.'
} else {
    Write-Host 'Windows will ask for permission to add one firewall rule.'
    $command = "New-NetFirewallRule -DisplayName '$name' -Direction Inbound -Action Allow " +
               "-Protocol UDP -LocalPort 8890,11111 -RemoteAddress 192.168.10.1 -Profile Any"
    $shell = (Get-Process -Id $PID).Path
    Start-Process $shell -Verb RunAs -Wait -WindowStyle Hidden -ArgumentList '-NoProfile', '-Command', $command
    if (-not (Get-NetFirewallRule -DisplayName $name -ErrorAction Ignore)) {
        throw 'The firewall rule was not added. Telemetry and video will not arrive without it.'
    }
}
# The depth model behind the obstacle guard (Depth Anything V2 Small, Apache-2.0, 94 MB).
$model = Join-Path $root 'models\depth-anything-v2-small.onnx'
$expected = 'afb6a5c28f3b6bf1618c6e43f02073ef9dfdc70e937502d51603e57b0a1df10c'
if (-not (Test-Path $model)) {
    Write-Host 'Downloading the depth model.'
    New-Item -ItemType Directory -Force (Split-Path $model) | Out-Null
    $source = 'https://huggingface.co/onnx-community/depth-anything-v2-small/resolve/' +
              '4472b7362082ad9968fee890ca0f1e5aca36b93d/onnx/model.onnx'
    Invoke-WebRequest $source -OutFile "$model.part" -UseBasicParsing
    if ((Get-FileHash "$model.part" -Algorithm SHA256).Hash -ne $expected) {
        throw 'The downloaded depth model is not the expected file. Try again.'
    }
    Move-Item "$model.part" $model
}
Write-Host 'Setup complete.'
