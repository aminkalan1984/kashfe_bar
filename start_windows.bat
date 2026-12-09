@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Smart Freight Discovery
if not exist .venv (
  py -3 -m venv .venv 2>nul || python -m venv .venv
)
call .venv\Scripts\activate.bat
python -m pip install -q --upgrade pip
python -m pip install -q -r requirements.txt
python -m pip install -q telethon PySocks python-socks
python -m freightmvp app --open
pause
