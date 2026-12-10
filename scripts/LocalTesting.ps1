# TESTING - Build release DLL and copy to OpenCAD Studio local plugins folder
Set-Location (Split-Path $PSScriptRoot -Parent)

cargo build --release
if ($LASTEXITCODE -ne 0) {
    Write-Error "Cargo build failed."
    Pause
    exit $LASTEXITCODE
}

$d = "$env:APPDATA\OpenCADStudio\plugins\opencad.alignedit"
New-Item -ItemType Directory -Path $d -Force | Out-Null

Copy-Item "target\release\ocs_align_edit.dll" -Destination $d -Force
Copy-Item "plugin.toml" -Destination $d -Force

# Copy the Python GUI script (checks either python\align_editor.py or root align_editor.py)
if (Test-Path "python\align_editor.py") {
    Copy-Item "python\align_editor.py" -Destination $d -Force
} elseif (Test-Path "align_editor.py") {
    Copy-Item "align_editor.py" -Destination $d -Force
} else {
    Write-Warning "align_editor.py not found in project root or python\ subfolder!"
}

Write-Host "Copied ocs_align_edit.dll, plugin.toml, and align_editor.py to $d" -ForegroundColor Green
Pause
