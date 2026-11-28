@echo off
setlocal
set "PYTHONUTF8=1"
pushd "%~dp0" || exit /b 1

set "APP_PYTHON="
if defined CAPITAL_OBSERVATORY_PYTHON (
    call :try_python "%CAPITAL_OBSERVATORY_PYTHON%"
    if not defined APP_PYTHON goto python_missing
    goto python_found
)
call :try_python "%~dp0.venv\Scripts\python.exe"
call :try_python "%~dp0venv\Scripts\python.exe"
for /f "delims=" %%P in ('where python.exe 2^>nul ^| findstr /v /i "WindowsApps"') do call :try_python "%%P"
for /f "delims=" %%P in ('py -3 -c "import sys; print(sys.executable)" 2^>nul') do call :try_python "%%P"
call :try_python "%ProgramData%\miniconda3\python.exe"
call :try_python "%USERPROFILE%\miniconda3\python.exe"
call :try_python "%ProgramData%\anaconda3\python.exe"
call :try_python "%USERPROFILE%\anaconda3\python.exe"
if not defined APP_PYTHON goto python_missing

:python_found
if not "%~1"=="" (
    "%APP_PYTHON%" -m capital_observatory %*
) else if exist "%~dp0data\catalog.sqlite3" (
    "%APP_PYTHON%" -m capital_observatory --db "%~dp0data\catalog.sqlite3"
) else if exist "%~dp0data\md02-review\catalog.sqlite3" (
    "%APP_PYTHON%" -m capital_observatory --db "%~dp0data\md02-review\catalog.sqlite3"
) else (
    "%APP_PYTHON%" -m capital_observatory
)
set "APP_EXIT=%ERRORLEVEL%"
popd
if not "%APP_EXIT%"=="0" pause
exit /b %APP_EXIT%

:try_python
if defined APP_PYTHON exit /b 0
if not exist "%~1" exit /b 0
"%~1" -c "import sys; import PySide6.QtWidgets; sys.exit(0 if sys.version_info >= (3, 13) else 1)" >nul 2>&1
if not errorlevel 1 set "APP_PYTHON=%~1"
exit /b 0

:python_missing
echo Python 3.13+ with PySide6 was not found.
echo Install requirements.txt into your Python environment, or set
echo CAPITAL_OBSERVATORY_PYTHON to the full path of its python.exe.
popd
pause
exit /b 1
