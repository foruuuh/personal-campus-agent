@echo off
setlocal
pushd "%~dp0" || exit /b 1
set "PATH=%USERPROFILE%\.local\bin;%PATH%"
set "PYTHONUTF8=1"
where uv >nul 2>&1
if errorlevel 1 (
  echo uv is required. Install uv, then restart this launcher.
  echo winget install --id astral-sh.uv -e
  popd
  pause
  exit /b 1
)
uv run --locked --python 3.13 --extra desktop -m app.desktop %*
set "code=%errorlevel%"
popd
if not "%code%"=="0" pause
exit /b %code%
