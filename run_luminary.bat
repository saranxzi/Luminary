@echo off
setlocal
if exist "%~dp0main.py" (
    set "APPDIR=%~dp0"
) else (
    set "APPDIR=%~dp0app"
)
set "VENV=%APPDIR%\.venv"
set "PYEXE="

if not exist "%VENV%\Scripts\pythonw.exe" (
    echo Setting up Luminary for the first time...
    for %%C in ("py -3" "py -3.13" "py -3.12" "py -3.11" "py -3.10" "python") do (
        if not defined PYEXE (
            %%~C -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) and sys.maxsize > 2**32 else 1)" >nul 2>&1 && (
                for /f "delims=" %%I in ('%%~C -c "import sys; print(sys.executable)"') do set "PYEXE=%%I"
            )
        )
    )
    if not defined PYEXE (
        for %%P in (
            "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
            "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
            "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
            "%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
            "C:\Program Files\Python313\python.exe"
            "C:\Program Files\Python312\python.exe"
            "C:\Program Files\Python311\python.exe"
            "C:\Program Files\Python310\python.exe"
        ) do (
            if not defined PYEXE if exist %%P set "PYEXE=%%~P"
        )
    )
    if not defined PYEXE (
        echo Python 3.10+ 64-bit was not found.
        echo Install it from python.org and run this again.
        pause
        exit /b 1
    )
    "%PYEXE%" -m venv "%VENV%" || (pause & exit /b 1)
    "%VENV%\Scripts\python.exe" -m pip install --disable-pip-version-check -q -r "%APPDIR%\requirements.txt" || (pause & exit /b 1)
    powershell -NoProfile -ExecutionPolicy Bypass -File "%APPDIR%\tools\install_shortcut.ps1" >nul 2>&1
)

start "" "%VENV%\Scripts\pythonw.exe" "%APPDIR%\main.py"
