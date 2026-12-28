@echo off
cd /d "%~dp0"
python build_app.py --watch
pause
