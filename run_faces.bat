@echo off
chcp 936 >nul
title 人脸检测（可中断，重开继续）
cd /d "%~dp0"
set PYTHONPATH=
set PYTHONIOENCODING=gbk

echo ============================================
echo  人脸检测：从新到旧扫一遍照片，已扫过的自动跳过
echo  关掉这个窗口就停，下次双击从断点继续
echo  想只跑近几年：在下面这行的末尾加  --since 2024-01-01
echo ============================================
echo.

venv\Scripts\python.exe -u stage6_faces.py %*

echo.
echo ==== 结束。接下来双击 run_cluster_faces.bat 把相同的人归堆 ====
pause
