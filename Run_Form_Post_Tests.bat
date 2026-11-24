@echo off
title Running Form POST and Workflow Verification
echo ======================================================================
echo RUNNING COMPREHENSIVE FORM POST WORKFLOW VERIFICATION
echo ======================================================================
call "venv_new\Scripts\activate.bat"
python test_all_form_post_workflows.py
pause
