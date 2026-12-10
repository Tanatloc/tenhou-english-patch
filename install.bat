@echo off
cd /d "%~dp0"
python -m pip install --quiet --user numpy pillow
python install.py
pause
