@echo off
chcp 936 >nul
title 注册「素材库每日更新」计划任务
cd /d "%~dp0"

echo ============================================================
echo   注册 Windows 计划任务「MediaIndex-Daily」
echo.
echo   每天到点自动跑：采集 - 地名 - Live配对 - 缩略图评分
echo                   - 向量 - 人脸 - 聚类 - 描述 - 视频预览
echo   全程不弹窗口，跑完写 logs\daily_run.log
echo ============================================================
echo.

set T=21:30
set /p T=  每天几点跑（HH:MM，直接回车用 21:30）：
if "%T%"=="" set T=21:30
echo.
echo   使用时间：%T%
echo.

venv\Scripts\python.exe tools\install_daily_task.py --install --time %T%
echo.
echo ------------------------------------------------------------
echo   查状态：venv\Scripts\python.exe tools\install_daily_task.py --status
echo   立刻跑：venv\Scripts\python.exe tools\install_daily_task.py --run
echo   拆掉  ：venv\Scripts\python.exe tools\install_daily_task.py --uninstall
echo ------------------------------------------------------------
echo.
pause
