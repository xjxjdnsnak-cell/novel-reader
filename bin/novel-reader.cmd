@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
set "PLUGIN_ROOT=%SCRIPT_DIR%.."

rem E2E defect 6: prefer a repo-local venv so the interpreter matches the
rem one the plugin was developed/tested against; fall back to PATH python
rem and always say which interpreter is used.
if exist "%PLUGIN_ROOT%\.venv\Scripts\python.exe" (
    set "PYTHON=%PLUGIN_ROOT%\.venv\Scripts\python.exe"
) else (
    set "PYTHON=python"
)

set "PYTHONPATH=%PLUGIN_ROOT%\src;%PYTHONPATH%"
echo [novel-reader] using interpreter: %PYTHON% 1>&2
"%PYTHON%" -m novel_reader.cli %*
