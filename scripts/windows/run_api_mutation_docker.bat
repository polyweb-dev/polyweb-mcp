@echo off
setlocal

set "SCRIPT_DIR=%~dp0"
set "REPO_ROOT=%SCRIPT_DIR%..\.."
pushd "%REPO_ROOT%"

REM Build the mutation test image
echo [1/2] Building Docker image for mutation testing...
docker build -f docker\test\Dockerfile -t polyweb-mutation .
if errorlevel 1 (
    echo [ERROR] Docker build failed. Make sure Docker Desktop is running.
    popd
    exit /b 1
)

REM Ensure local output directories exist
if not exist "test_reports\mutation" mkdir "test_reports\mutation"
if not exist "mutants" mkdir "mutants"

REM Run mutmut in a Linux container. mutants\ keeps its results, so a rerun only
REM tests what changed; the report lands in test_reports\mutation\.
echo [2/2] Running containerized mutation testing...
docker run --rm ^
  -v "%cd%/test_reports:/app/test_reports" ^
  -v "%cd%/mutants:/app/mutants" ^
  polyweb-mutation %*

echo.
echo Reports written to test_reports\mutation\summary.md and survivors.md
popd
exit /b %ERRORLEVEL%
