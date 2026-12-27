@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

set "APP=%~dp0open.py"
if not exist "%APP%" set "APP=%~dp0douyin_downloader.py"
if not exist "%APP%" (
    echo.
    echo 未找到 open.py，请确认程序文件和启动器在同一个文件夹。
    echo.
    pause
    exit /b 1
)

where pythonw >nul 2>nul
if not errorlevel 1 (
    start "" pythonw "%APP%"
    exit /b 0
)

where pyw >nul 2>nul
if not errorlevel 1 (
    start "" pyw -3 "%APP%"
    exit /b 0
)

where python >nul 2>nul
if not errorlevel 1 (
    python "%APP%"
    if errorlevel 1 pause
    exit /b
)

echo.
echo 未检测到 Python。
echo 请先安装 Python 3.10 或更高版本，安装时勾选 "Add Python to PATH"。
echo 下载地址：https://www.python.org/downloads/
echo.
pause
exit /b 1
