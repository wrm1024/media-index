@echo off
rem 人脸聚类，由计划任务 MediaIndex-Cluster 调用（不是给人双击的）。
rem 先补算人脸小图锐度（已算过会立刻退出），再聚类。
rem 聚类要排除模糊脸，不先算锐度就会又聚出一堆垃圾簇。
chcp 936 >nul
cd /d "%~dp0"
set PYTHONPATH=
set PYTHONIOENCODING=utf-8
venv\Scripts\python.exe -u tools\face_sharp.py >> logs\face_sharp.log 2>&1
venv\Scripts\python.exe -u tools\cluster_faces.py %* > logs\cluster.log 2>&1
