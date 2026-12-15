@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
    uv sync
)
start "" ".venv\Scripts\pythonw.exe" "%~dp0easytier_gui.py"
