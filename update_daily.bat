@echo off
chcp 936 >nul
setlocal
cd /d "%~dp0"

set PY=%~dp0venv\Scripts\python.exe
set LOG=%~dp0logs

rem 日志统一 UTF-8：Python 输出里出现任何字符都不会因代码页报 UnicodeEncodeError。
rem 所以写进日志的文字全用英文——GBK 的 echo 和 UTF-8 的 Python 输出混在同一份文件里会变成乱码。
set PYTHONIOENCODING=utf-8

rem 汇总退出码：任何阶段失败都记下来，最后的 exit /b 交给 daily_runner 判断成败。
rem 定时任务静默运行、没人盯着日志，没有可靠退出码就等于没有失败通知。
set RC=0

if not exist "%LOG%" mkdir "%LOG%"

rem ---- 根目录预检 ----
rem 半夜 NAS 休眠或断连时，后面几个阶段会白跑（stage1 甚至可能一句错都不报）。
rem 先按 config.json 的 roots 逐个探一遍：任何一个打不开就立刻退出并留痕。
rem 用 Python 检查而不是写死某个共享路径——换机器、换挂载点都不用改脚本。
"%PY%" -c "import json,os,sys;r=json.load(open('config.json',encoding='utf-8'))['roots'];bad=[k for k,v in r.items() if not os.path.exists(v)];print('UNREACHABLE:',','.join(bad)) if bad else None;sys.exit(1 if bad else 0)"
if errorlevel 1 (
  echo [%date% %time%] ROOT UNREACHABLE, aborted >> "%LOG%\daily.log"
  endlocal
  exit /b 1
)

echo [%date% %time%] daily update START >> "%LOG%\daily.log"

rem 只处理新增/修改过的文件：脚本内部按 size+mtime 判断，已索引的直接跳过
"%PY%" -u stage1_collect.py > "%LOG%\daily_s1.log" 2>&1
if errorlevel 1 (
  echo [%date% %time%] stage1 FAILED or ABNORMAL >> "%LOG%\daily.log"
  echo [%date% %time%] aborted, skip remaining stages >> "%LOG%\daily.log"
  endlocal
  exit /b 2
)

rem GPS 地名只查"没查过的坐标格子"，几秒钟；不跑的话新照片在地点筛选里是空的
"%PY%" -u tools\build_geo.py > "%LOG%\daily_geo.log" 2>&1
if errorlevel 1 (echo [%date% %time%] build_geo FAILED >> "%LOG%\daily.log" & set RC=1)

"%PY%" -u stage1b_pair.py --write > "%LOG%\daily_s1b.log" 2>&1
if errorlevel 1 (echo [%date% %time%] stage1b FAILED >> "%LOG%\daily.log" & set RC=1)

rem --retry-errors: 顺手把上次因为杀毒软件锁文件之类偶发原因失败的记录重算一遍
rem （永久损坏的文件也会重试，但只有个位数，代价可忽略）
"%PY%" -u stage2_thumb_score.py --retry-errors > "%LOG%\daily_s2.log" 2>&1
if errorlevel 1 (echo [%date% %time%] stage2 FAILED >> "%LOG%\daily.log" & set RC=1)

"%PY%" -u stage4_embed.py > "%LOG%\daily_s4.log" 2>&1
if errorlevel 1 (echo [%date% %time%] stage4 FAILED >> "%LOG%\daily.log" & set RC=1)

rem 人脸：新照片一般只有几十张，靠着 face_scan 台账只处理没扫过的，一两分钟就完。
rem 聚类必须跟着跑一次，不然新人脸没有 cluster_id，人物页签里看不着。
rem 跑之前先看看有没有 STOP_FACES 挡着（那是手动暂停的标记，别强行跑）。
if not exist "STOP_FACES" (
  "%PY%" -u stage6_faces.py > "%LOG%\daily_faces.log" 2>&1
  if errorlevel 1 (
    echo [%date% %time%] stage6_faces FAILED >> "%LOG%\daily.log" & set RC=1
  ) else (
    "%PY%" -u tools\cluster_faces.py > "%LOG%\daily_cluster.log" 2>&1
    if errorlevel 1 (echo [%date% %time%] cluster_faces FAILED >> "%LOG%\daily.log" & set RC=1)
  )
)

if "%RC%"=="0" (
  echo [%date% %time%] daily update DONE >> "%LOG%\daily.log"
) else (
  echo [%date% %time%] daily update DONE with failures RC=%RC% >> "%LOG%\daily.log"
)
exit /b %RC%
