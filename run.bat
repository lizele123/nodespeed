@echo off
chcp 65001 >nul
cd /d "%~dp0"

where python >nul 2>nul
if %errorlevel% neq 0 (
    echo 找不到 python，请先安装 Python 3.9+ 并勾选 Add to PATH
    pause
    exit /b 1
)

if "%1"=="" (
    python -m nodespeed --gui
) else (
    python -m nodespeed %*
)
