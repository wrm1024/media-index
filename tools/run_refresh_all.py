# -*- coding: utf-8 -*-
"""一次性刷新：HDR 缩略图换成 mobius + 全量预生成 12 帧预览。

串联两件事，供计划任务调用（pythonw 无控制台，所以自己把 stdout 落盘）：
  1. tools/redo_hdr_frames.py   只重抽 HDR 视频缩略图，保留旧评分
  2. tools/batch_previews.py    把所有缺预览的视频补齐

为什么要 runner 而不是直接排两个任务：
  - 预览帧用的也是同一套色调映射，必须等缩略图定稿后再生成，否则又是两套颜色；
  - pythonw 下 sys.stdout 为 None，子进程的 print 会抛 AttributeError，
    这里统一重定向到日志文件。

用法（前台调试）：
    python tools/run_refresh_all.py --skip-redo --workers 2
后台（推荐，脱离会话）：
    schtasks /create /tn MediaIndex-Refresh /tr "\"...pythonw.exe\" -u tools\\run_refresh_all.py" ...
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
PY = HERE / "venv" / "Scripts" / "python.exe"      # 子进程用有控制台的解释器，输出被重定向
LOG = HERE / "logs" / "refresh_all.log"
PREVIEWS = HERE / "previews"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-redo", action="store_true", help="跳过缩略图重抽")
    ap.add_argument("--skip-previews", action="store_true", help="跳过预览批处理")
    ap.add_argument("--rescore", action="store_true", help="重抽时也重算评分")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--reset-previews", action="store_true",
                    help="先清空 previews/（换了色调映射时必须清，否则旧帧不重建）")
    args = ap.parse_args()

    LOG.parent.mkdir(parents=True, exist_ok=True)
    t_all = time.time()
    with LOG.open("a", encoding="utf-8") as log:
        def say(msg: str) -> None:
            log.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
            log.flush()

        say(f"=== 开始刷新 workers={args.workers} rescore={args.rescore} ===")

        if args.reset_previews and PREVIEWS.exists():
            n = sum(1 for _ in PREVIEWS.rglob("*.jpg"))
            shutil.rmtree(PREVIEWS, ignore_errors=True)
            say(f"已清空 previews/（{n} 张旧帧，将按新色调映射重建）")

        def run(script: str, extra: list[str], title: str) -> int:
            say(f"--- {title} 开始 ---")
            t0 = time.time()
            r = subprocess.run(
                [str(PY), "-u", str(HERE / "tools" / script), *extra],
                cwd=str(HERE), stdout=log, stderr=log,
            )
            say(f"--- {title} 结束 rc={r.returncode} 用时 {(time.time()-t0)/60:.1f} 分钟 ---")
            return r.returncode

        if not args.skip_redo:
            extra = ["--workers", str(args.workers)]
            if args.rescore:
                extra.append("--rescore")
            run("redo_hdr_frames.py", extra, "HDR 缩略图重抽（mobius）")

        if not args.skip_previews:
            run("batch_previews.py", ["--workers", str(args.workers)],
                "12 帧预览全量生成")

        say(f"=== 全部结束，总用时 {(time.time()-t_all)/60:.1f} 分钟 ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
