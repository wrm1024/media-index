@echo off
chcp 936 >nul
cd /d "%~dp0"

set PYTHONIOENCODING=gbk

echo.
echo   素材索引界面 启动中，约 5-10 秒……
echo   浏览器会自动打开 http://localhost:8501
echo   这个黑窗口不要关，关掉它界面就停了。
echo.

"%~dp0venv\Scripts\python.exe" -m streamlit run "%~dp0app.py"

echo.
echo ==== 服务已退出 ====
echo 如果上面有报错，把这一屏截图发给我。
pause
