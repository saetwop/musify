@echo off
rem Starts the Musify helper. Leave this window open while you want full songs made.
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo First run: setting up Python packages...
  python -m venv .venv || goto :fail
  ".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt || goto :fail
)
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -U yt-dlp
set PYTHONIOENCODING=utf-8
".venv\Scripts\python.exe" -I musify_helper.py
:fail
pause
