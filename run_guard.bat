@echo off
rem 流水线守护，由计划任务 MediaIndex-Guard 每 5 分钟调用一次。
chcp 936 >nul
cd /d "%~dp0"
set PYTHONPATH=
set PYTHONIOENCODING=utf-8
venv\Scripts\python.exe -u tools\pipeline_guard.py --once %* > logs\guard_run.log 2>&1
