@echo off
rem 素材描述，由计划任务 MediaIndex-Caption 调用（不是给人双击的）。
chcp 936 >nul
cd /d "%~dp0"
set PYTHONPATH=
set PYTHONIOENCODING=utf-8
venv\Scripts\python.exe -u stage5_caption.py %* > logs\caption.log 2>&1
