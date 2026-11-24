@echo off
title Running All Application Routes and Links Audit
echo ======================================================================
echo RUNNING FULL APPLICATION ROUTE AND LINK AUDIT
echo ======================================================================
call "venv_new\Scripts\activate.bat"
python verify_all_routes_and_links.py
pause
