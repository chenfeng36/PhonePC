@echo off
chcp 65001 >nul
cd /d "%~dp0"
title PhonePC

if not exist "tools\ffmpeg\ffmpeg.exe" (
  echo [错误] 缺少 tools\ffmpeg\ffmpeg.exe
  pause
  exit /b 1
)

where python >nul 2>nul
if errorlevel 1 (
  echo [错误] 没有找到 python，请先安装 Python 3.10 或更高版本
  pause
  exit /b 1
)

python -c "import aiohttp, cryptography, qrcode" >nul 2>nul
if errorlevel 1 (
  echo 正在安装依赖...
  python -m pip install -r requirements.txt
)

python main.py %*
if errorlevel 1 pause
