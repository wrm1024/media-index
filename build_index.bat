@echo off
chcp 936 >nul
setlocal
cd /d "%~dp0"

set PY=%~dp0venv\Scripts\python.exe
set LOG=%~dp0logs

rem 日志统一 UTF-8，写进日志的文字全用英文（理由见 update_daily.bat 里的说明）
set PYTHONIOENCODING=utf-8

if not exist "%LOG%" mkdir "%LOG%"

echo [%date% %time%] build index START > "%LOG%\pipeline.log"

echo [%date% %time%] stage1 collect metadata >> "%LOG%\pipeline.log"
"%PY%" -u stage1_collect.py > "%LOG%\stage1.log" 2>&1
if errorlevel 1 (
  echo [%date% %time%] stage1 FAILED, aborted >> "%LOG%\pipeline.log"
  goto :end
)

echo [%date% %time%] stage1b pair live photos >> "%LOG%\pipeline.log"
"%PY%" -u stage1b_pair.py --write > "%LOG%\stage1b.log" 2>&1

echo [%date% %time%] stage2 thumbs and scores >> "%LOG%\pipeline.log"
"%PY%" -u stage2_thumb_score.py > "%LOG%\stage2.log" 2>&1

echo [%date% %time%] stage4 embeddings >> "%LOG%\pipeline.log"
"%PY%" -u stage4_embed.py > "%LOG%\stage4.log" 2>&1

echo [%date% %time%] all done >> "%LOG%\pipeline.log"
echo DONE > "%LOG%\pipeline.done"

:end
endlocal
