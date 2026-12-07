$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")
if (-not (Test-Path ".venv\Scripts\python.exe")) {
  py -3 -m venv .venv
}
& .venv\Scripts\python.exe -m pip install -r requirements.txt pyinstaller
# rapidocr_onnxruntime ships ONNX models as package data, so PyInstaller must collect it whole.
& .venv\Scripts\pyinstaller.exe --noconfirm --clean --onefile --name offerpilot-server `
  --paths . --add-data "web;web" --hidden-import pypdf --hidden-import docx --hidden-import openpyxl --hidden-import pptx `
  --collect-all rapidocr_onnxruntime --collect-submodules onnxruntime server.py
Write-Host "Sidecar built at dist/offerpilot-server.exe"
