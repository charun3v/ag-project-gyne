@echo off
title Running Backup and Restore Test Suite
echo ======================================================================
echo RUNNING BACKUP AND RESTORE TEST SUITE
echo ======================================================================
call "venv_new\Scripts\activate.bat"
python test_backup_system.py
pause
