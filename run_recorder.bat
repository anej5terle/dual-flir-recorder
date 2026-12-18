@echo off
rem Starts the dual FLIR recorder without a console window.
rem Tries, in order: bundled python\ folder, .venv (pip setup), uv.
rem If none is found, falls back to run_recorder_console.bat, which explains what to install.
cd /d "%~dp0"
if exist "%~dp0python\pythonw.exe" (
    start "" "%~dp0python\pythonw.exe" "%~dp0dual_flir_recorder_v6.py" %*
) else if exist "%~dp0.venv\Scripts\pythonw.exe" (
    start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0dual_flir_recorder_v6.py" %*
) else (
    where uv >nul 2>nul && (
        uv run --gui-script "%~dp0dual_flir_recorder_v6.py" %*
    ) || (
        call "%~dp0run_recorder_console.bat" %*
    )
)
