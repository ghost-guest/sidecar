@echo off
setlocal
set "SRC=%~dp0..\src"
if exist "%USERPROFILE%\.skr\venv\Scripts\python.exe" (
  set "PY=%USERPROFILE%\.skr\venv\Scripts\python.exe"
) else (
  set "PY=python"
)
set "PYTHONPATH=%SRC%;%PYTHONPATH%"
"%PY%" -m skr %*
