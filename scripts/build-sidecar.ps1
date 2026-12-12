$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")
if (-not (Test-Path ".venv\Scripts\python.exe")) {
  py -3 -m venv .venv
  if ($LASTEXITCODE -ne 0) { throw "创建 Python 虚拟环境失败" }
}
& .venv\Scripts\python.exe -m pip install -r requirements.txt pyinstaller
if ($LASTEXITCODE -ne 0) { throw "安装打包依赖失败" }
# OCR 模型作为包数据分发，打包时必须一起收集。
& .venv\Scripts\pyinstaller.exe --noconfirm --clean --onefile --name offerpilot-server `
  --paths . --add-data "web;web" --hidden-import pypdf --hidden-import docx --hidden-import openpyxl --hidden-import pptx `
  --collect-all rapidocr_onnxruntime --collect-submodules onnxruntime server.py
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath "dist/offerpilot-server.exe" -PathType Leaf)) {
  throw "后台服务打包失败"
}
Write-Host "后台服务已生成到 dist/offerpilot-server.exe"
