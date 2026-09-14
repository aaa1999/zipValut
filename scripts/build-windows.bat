@echo off
rem ============================================================
rem  ZipVault Windows 一键打包脚本
rem  前置条件：已安装 Python 3.9+（安装时勾选 "Add python.exe to PATH"）
rem  用法：双击本文件，或在项目根目录执行 scripts\build-windows.bat
rem  产物：dist\ZipVault.exe（单文件，双击即可运行）
rem ============================================================
setlocal
cd /d "%~dp0.."

where python >nul 2>nul
if errorlevel 1 (
    echo [错误] 未找到 python 命令。
    echo        请到 https://www.python.org/downloads/ 安装 Python 3.9+，
    echo        安装时务必勾选 "Add python.exe to PATH"，然后重新运行本脚本。
    pause
    exit /b 1
)

echo [1/4] 创建虚拟环境 .venv-win ...
if not exist .venv-win (
    python -m venv .venv-win || (echo [错误] 创建虚拟环境失败 & pause & exit /b 1)
)
call .venv-win\Scripts\activate.bat

echo [2/4] 安装依赖（首次约 2-3 分钟）...
python -m pip install --quiet --upgrade pip
pip install --quiet pyinstaller -r requirements.txt
if errorlevel 1 (echo [错误] 依赖安装失败，请检查网络 & pause & exit /b 1)

echo [3/4] PyInstaller 打包中 ...
pyinstaller --noconfirm --clean --onefile --windowed --name ZipVault --icon docs\zipvault.ico main.py
if errorlevel 1 (echo [错误] 打包失败 & pause & exit /b 1)

echo [4/4] 完成！
echo.
echo   产物： %CD%\dist\ZipVault.exe
echo   单击该 exe 即可运行；可复制到任意目录使用。
echo.
explorer /select,"dist\ZipVault.exe"
pause
