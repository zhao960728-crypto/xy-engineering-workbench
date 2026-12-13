$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
if (!$env:XY_PYTHON -and (Test-Path -LiteralPath ".venv\Scripts\python.exe")) {
    $env:XY_PYTHON = (Resolve-Path -LiteralPath ".venv\Scripts\python.exe").Path
}
if (!$env:FREECAD_PYTHON) {
    foreach ($drive in [System.IO.DriveInfo]::GetDrives()) {
        if ($drive.DriveType -ne [System.IO.DriveType]::Fixed) { continue }
        $candidate = Join-Path $drive.RootDirectory.FullName "Program Files\FreeCAD 1.1\bin\python.exe"
        if ($drive.RootDirectory.FullName -match '^[A-Z]:\\$' -and (Test-Path -LiteralPath $candidate -PathType Leaf)) {
            $env:FREECAD_PYTHON = $candidate
            break
        }
    }
}
node server.mjs
