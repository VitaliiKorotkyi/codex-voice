@echo off
setlocal
"%~dp0.venv\Scripts\python.exe" "%~dp0voice_agent.py" --status
pause
