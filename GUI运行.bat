@echo off
setlocal EnableExtensions
rem GUI launcher for qqread-dl (ASCII only, no BOM, CRLF)
rem Prefer the venv interpreter that bundles tkinter + Pillow + numpy + playwright.
cd /d "%~dp0"

set "PYW="
if exist "C:\dev\venvs\playwright\Scripts\pythonw.exe" set "PYW=C:\dev\venvs\playwright\Scripts\pythonw.exe"
if not defined PYW if exist "C:\dev\python\pythonw.exe" set "PYW=C:\dev\python\pythonw.exe"
if not defined PYW for /f "delims=" %%i in ('where pythonw 2^>nul') do if not defined PYW set "PYW=%%i"
if not defined PYW for /f "delims=" %%i in ('where python 2^>nul') do if not defined PYW set "PYW=%%i"

if not defined PYW (
  echo [ERROR] Python not found. Install Python 3.8+ or add it to PATH.
  pause
  exit /b 1
)

start "" "%PYW%" "%~dp0qq_gui.py" %*
exit /b 0
