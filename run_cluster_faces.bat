@echo off
chcp 936 >nul
title 人脸聚类（相同的人归成一堆）
cd /d "%~dp0"
set PYTHONPATH=
set PYTHONIOENCODING=gbk

echo [1/2] 补算人脸小图锐度（已算过的会立刻跳过）
venv\Scripts\python.exe -u tools\face_sharp.py
echo.
echo [2/2] 聚类（排除模糊脸）
venv\Scripts\python.exe -u tools\cluster_faces.py %*

echo.
echo ==== 结束。打开界面 →「人物」页签给人填名字 ====
pause
