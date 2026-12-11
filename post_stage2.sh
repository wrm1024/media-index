#!/usr/bin/env bash
# 阶段 2 收尾流水线：等主任务退出 → 清派生物 → 修构图标定 → 重跑失败项 → 语义向量
#
# 顺序不能调换，原因是：
#   · purge 必须早于 fix，少算 5,120 条无用记录
#   · fix 必须早于 retry-errors：fix 用的是「从旧公式反推」的换算，
#     而重跑失败项由新代码直接按新标定算，顺序反了会把新数据二次套公式
#   · embed 必须最后：它要读重跑之后才生成的视频缩略图
set -u
cd /d/media-index || exit 1
PY=./venv/Scripts/python.exe
LOG=logs
mkdir -p "$LOG"

echo "[$(date +%H:%M:%S)] 等待阶段 2 主任务结束……" >> "$LOG/post.log"
while [ ! -f "$LOG/done2.txt" ]; do sleep 5; done
echo "[$(date +%H:%M:%S)] 阶段 2 已结束" >> "$LOG/post.log"

echo "[$(date +%H:%M:%S)] 步骤 1/4 清理派生物" >> "$LOG/post.log"
env -u PYTHONPATH "$PY" -u tools/purge_junk.py > "$LOG/post_purge.log" 2>&1
tail -n 3 "$LOG/post_purge.log" >> "$LOG/post.log"

echo "[$(date +%H:%M:%S)] 步骤 2/4 修复构图评分标定" >> "$LOG/post.log"
env -u PYTHONPATH "$PY" -u fix_composition.py > "$LOG/post_fix.log" 2>&1
tail -n 4 "$LOG/post_fix.log" >> "$LOG/post.log"

echo "[$(date +%H:%M:%S)] 步骤 3/4 重跑失败项（10bit HEVC 走 NVDEC）" >> "$LOG/post.log"
env -u PYTHONPATH "$PY" -u stage2_thumb_score.py --retry-errors --workers 8 > "$LOG/post_retry.log" 2>&1
tail -n 4 "$LOG/post_retry.log" >> "$LOG/post.log"

echo "[$(date +%H:%M:%S)] 步骤 4/4 语义向量全量" >> "$LOG/post.log"
env -u PYTHONPATH "$PY" -u stage4_embed.py > "$LOG/post_embed.log" 2>&1
tail -n 4 "$LOG/post_embed.log" >> "$LOG/post.log"

echo "[$(date +%H:%M:%S)] 全部完成" >> "$LOG/post.log"
echo ALLDONE > "$LOG/done3.txt"
