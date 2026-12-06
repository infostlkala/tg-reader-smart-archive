@echo off
chcp 65001 >nul
cd /d "%~dp0"
python switch_railway.py
pause
