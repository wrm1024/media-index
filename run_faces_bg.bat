@echo off
rem 由 Windows 计划任务调用（不是给人双击的）。
rem 为什么要走计划任务：宿主的会话一结束会把整棵子进程树收掉，
rem 连 CREATE_BREAKAWAY_FROM_JOB 都逃不掉。让系统服务来启动才真的不受影响。
chcp 936 >nul
cd /d "%~dp0"
set PYTHONPATH=
set PYTHONIOENCODING=utf-8
venv\Scripts\python.exe -u stage6_faces.py %* > logs\faces.log 2>&1
