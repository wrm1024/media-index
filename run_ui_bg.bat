@echo off
rem 由 Windows 计划任务调用，把检索界面常驻在 8501。
chcp 936 >nul
cd /d "%~dp0"
set PYTHONPATH=
set PYTHONIOENCODING=utf-8
venv\Scripts\python.exe -m streamlit run app.py --server.port 8501 --server.headless true > logs\ui.log 2>&1
