# -*- coding: utf-8 -*-
"""批量预生成视频 12 帧预览（把「点击时现做」变成「提前做完」）。

遍历库里 status=ok 的 video，缺少完整 12 帧就用 video_preview.ensure_preview 生成。
已有帧直接跳过 ⇒ 可反复跑、可中断续跑。

用法（前台小批）：
    python tools/batch_previews.py --limit 20 --workers 3
后台全量（推荐，靠计划任务脱离会话，见 README.local.md）：
    schtasks /create /tn MediaIndex-Preview /tr "pythonw.exe -u tools\\batch_previews.py" ...
注意 pythonw 下 sys.stdout 可能为 None，本脚本所有输出都同时写 logs/batch_previews.log。
"""
from __future__ import annotations

import argparse
import csv
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
from video_preview import ensure_preview, preview_dir, preview_frames  # noqa: E402

DB = HERE / "index.db"
LOG = HERE / "logs" / "batch_previews.log"
FAILED_CSV = HERE / "outputs" / "preview_failed.csv"
_lock = threading.Lock()


def log(msg: str) -> None:
    """同时写 stdout 与日志文件；pythonw 下 stdout 为 None 不能直接 print。"""
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    with _lock:
        try:
            LOG.parent.mkdir(parents=True, exist_ok=True)
            with LOG.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass
        try:
            if sys.stdout is not None:
                print(line, flush=True)
        except (AttributeError, ValueError):
            pass


def pending(limit: int | None) -> list[tuple]:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    rows = con.execute(
        "SELECT id, full_path, duration, vcodec FROM assets "
        "WHERE kind='video' AND status='ok' ORDER BY id"
    ).fetchall()
    con.close()
    todo = [r for r in rows if preview_frames(r[0]) is None]
    log(f"视频 {len(rows)} 个，已有完整预览 {len(rows) - len(todo)}，待生成 {len(todo)}")
    return todo[:limit] if limit else todo


def one(item: tuple) -> tuple[int, bool, str]:
    aid, path, dur, vcodec = item
    t0 = time.time()
    try:
        fs = ensure_preview(aid, path, dur or 0, vcodec)
    except Exception as e:  # 单个失败不能拖垮整批
        return aid, False, f"{type(e).__name__}: {e}"
    dt = time.time() - t0
    if fs:
        return aid, True, f"{len(fs)}帧 {dt:.1f}s"
    # 区分「原片读不到」和「ffmpeg 失败」，便于人工排查
    reason = "missing_src" if not Path(str(path).replace("\\", "/")).exists() else "ffmpeg_failed"
    return aid, False, f"{reason} {dt:.1f}s"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--workers", type=int, default=3, help="并发 ffmpeg 数，NAS 带宽有限别开太大")
    ap.add_argument("--retry-failed", action="store_true", help="重试上次失败清单里的 id")
    args = ap.parse_args()

    if args.retry_failed and FAILED_CSV.exists():
        with FAILED_CSV.open(encoding="utf-8-sig") as f:
            ids = {int(r["id"]) for r in csv.DictReader(f) if r.get("id")}
        con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        qs = ",".join("?" * len(ids))
        todo = con.execute(
            f"SELECT id, full_path, duration, vcodec FROM assets WHERE id IN ({qs})",
            tuple(ids),
        ).fetchall()
        con.close()
        log(f"重试模式：{len(todo)} 个")
    else:
        todo = pending(args.limit)

    if not todo:
        log("没有待生成的视频，收工")
        return 0

    t_start = time.time()
    ok = fail = 0
    failures: list[dict] = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        futs = {ex.submit(one, it): it for it in todo}
        for n, fut in enumerate(as_completed(futs), 1):
            aid, good, info = fut.result()
            if good:
                ok += 1
            else:
                fail += 1
                item = futs[fut]
                failures.append({"id": aid, "reason": info, "path": item[1]})
                # 即时打一条：5% 的失败率必须能当场看到原因，等跑完才出清单太晚
                log(f"  [FAIL] id={aid} {info} {item[1]}")
            if n % 20 == 0 or n == len(todo):
                el = time.time() - t_start
                eta = el / n * (len(todo) - n)
                log(f"进度 {n}/{len(todo)} 成功 {ok} 失败 {fail} "
                    f"用时 {el/60:.1f}min 预计剩余 {eta/60:.1f}min")

    # 无失败也要动这个文件：否则上一轮的旧清单留着，下次 --retry-failed 会重跑一批
    # 早就修好的 id，还可能让人误以为这次又失败了 69 个。
    if failures:
        FAILED_CSV.parent.mkdir(parents=True, exist_ok=True)
        with FAILED_CSV.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["id", "reason", "path"])
            w.writeheader()
            w.writerows(failures)
        log(f"失败清单已写 {FAILED_CSV}")
    elif FAILED_CSV.exists():
        FAILED_CSV.unlink()
        log("无失败，已清掉上一轮的失败清单")
    log(f"完成：成功 {ok} 失败 {fail}，总用时 {(time.time()-t_start)/60:.1f} 分钟")
    return 0


if __name__ == "__main__":
    sys.exit(main())
