@echo off
rem Starts the Musify helper. Leave this window open while you want full songs made.
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo First run: setting up Python packages...
  python -m venv .venv || goto :fail
  ".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt || goto :fail
)
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -U yt-dlp
rem DJ mixes layer vocals split out by Demucs (GPU build of PyTorch). Without it the helper still runs, just no DJ mixes.
".venv\Scripts\python.exe" -c "import demucs" 2>nul || (
  echo One-time setup: installing the vocal splitter for DJ mixes, about 2.5 GB...
  ".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check torch --index-url https://download.pytorch.org/whl/cu128
  ".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check demucs
)
set PYTHONIOENCODING=utf-8
".venv\Scripts\python.exe" -I musify_helper.py
:fail
pause
