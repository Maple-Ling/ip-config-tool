# 构建脚本：使用 ip.spec 打包单文件 exe（含图标与 UAC 管理员清单）
# 用法：在仓库根目录执行  .\build.ps1
$ErrorActionPreference = "Stop"

Write-Host "==> 清理旧构建目录"
if (Test-Path "build") { Remove-Item -Recurse -Force "build" }
if (Test-Path "dist")  { Remove-Item -Recurse -Force "dist" }

Write-Host "==> 开始打包（PyInstaller）"
pyinstaller ip.spec --noconfirm --clean

$exe = Join-Path "dist" "ip.exe"
if (-not (Test-Path $exe)) {
    throw "构建失败：未找到 $exe"
}
$size = [math]::Round((Get-Item $exe).Length / 1MB, 2)
Write-Host "==> 构建成功：$exe（$size MB）"
