@echo off
cd /d "%~dp0"
start "" http://localhost:8081/
python server.py 8081 web
