@echo off
rem Starts the dual FLIR recorder with a console window (shows errors/log output).
rem Tries, in order: bundled python\ folder, .venv (pip setup), uv.
cd /d "%~dp0"
if exist "%~dp0python\python.exe" (
    "%~dp0python\python.exe" "%~dp0dual_flir_recorder_v5.py" %*
) else if exist "%~dp0.venv\Scripts\python.exe" (
    "%~dp0.venv\Scripts\python.exe" "%~dp0dual_flir_recorder_v5.py" %*
) else (
    where uv >nul 2>nul && (
        uv run "%~dp0dual_flir_recorder_v5.py" %*
    ) || (
        echo No Python environment found. Either install uv:
        echo     powershell -c "irm https://astral.sh/uv/install.ps1 ^| iex"
        echo and run this again, or set up a venv with pip - see requirements.txt.
    )
)
pause
