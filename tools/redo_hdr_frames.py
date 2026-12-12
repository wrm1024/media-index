# -*- coding: utf-8 -*-
"""
重抽 HDR 视频的帧并更新缩略图/评分。

背景：iPhone 12+ 拍的 10bit HLG/杜比视界视频，旧版抽帧没有 tone mapping，
HDR 高光被当 SDR 存 jpg → 缩略图发灰。stage2 已修好（探测 HDR + tonemap），
本脚本把库里已存在的 HDR 视频按新逻辑重跑一遍。

只动 HDR 视频，不碰 SDR 视频和照片。逐个 ffprobe 探测 pix_fmt/色域，
命中 10bit/BT.2020/HLG/PQ 才重抽。复用 stage2.process_one 保证逻辑一致。

用法：
    PYTHONPATH= ./venv/Scripts/python.exe tools/redo_hdr_frames.py --limit 5   # 试跑
    PYTHONPATH= ./venv/Scripts/python.exe tools/redo_hdr_frames.py             # 全量
    PYTHONPATH= ./venv/Scripts/python.exe tools/redo_hdr_frames.py --dry-run   # 只统计
"""
import argparse
import re
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import stage2_thumb_score as S2

DB = HERE / "index.db"


def is_hdr_via_db_row(path: str) -> bool:
    """直接复用 stage2 的探测器（ffprobe），保持一致。"""
    return S2.probe_is_hdr(path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 个（试跑）")
    ap.add_argument("--only-id", type=int, default=0, help="只处理指定 id")
    ap.add_argument("--workers", type=int, default=8, help="并行探测线程数")
    ap.add_argument("--dry-run", action="store_true", help="只统计 HDR 数量，不重抽")
    ap.add_argument("--rescore", action="store_true",
                    help="同时重算评分（默认保留旧分，见下方说明）")
    ap.add_argument("--force", action="store_true",
                    help="连非 HDR 也重抽（一般不用）")
    args = ap.parse_args()

    # 默认不重算评分：曝光分的理想均值是 118（按 SDR 调的），而 HDR 视频经 mobius
    # 映射后整体亮度约 170，重算会让 2596 个视频系统性掉 10 分、排序整体下移。
    # 色调映射只改「显示」，不改画面内容的真实曝光，评分不该跟着来回跳。
    # 需要重算时显式传 --rescore。

    if not DB.exists():
        sys.exit("数据库不存在")

    con = sqlite3.connect(DB, timeout=120)
    con.row_factory = sqlite3.Row
    # 只需探测 hevc/h265（10bit HDR 只可能是 HEVC）；h264/mpeg4 都是 8bit SDR
    rows = con.execute("""
        SELECT id, full_path, duration, vcodec FROM assets
        WHERE kind='video' AND status='ok' AND vcodec IN ('hevc','h265','hvc1','hev1')
        ORDER BY id
    """).fetchall()
    # 先截断再探测：探测要走 NAS ffprobe，2596 个要几分钟，
    # 放在截断前会让 --limit 3 也跑满全量（踩过：前台 120 秒超时被杀）
    if args.only_id:
        rows = [r for r in rows if r["id"] == args.only_id]
    if args.limit:
        rows = rows[:args.limit]
        print(f"--limit 生效，只探测 {len(rows)} 个候选", flush=True)
    print(f"待探测 HEVC 视频: {len(rows):,}", flush=True)

    # 并行探测哪些是 HDR
    def probe(r):
        return r["id"] if (args.force or is_hdr_via_db_row(r["full_path"])) else None

    hdr_ids = []
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        for fut in as_completed([ex.submit(probe, r) for r in rows]):
            aid = fut.result()
            if aid is not None:
                hdr_ids.append(aid)
    print(f"探测完成 {time.time()-t0:.0f}s，命中 HDR: {len(hdr_ids):,}", flush=True)
    if args.dry_run:
        con.close()
        return

    id2row = {r["id"]: r for r in rows}
    upsert = f"""
        INSERT INTO scores (asset_id, {','.join(S2.SCORE_COLS)})
        VALUES (?, {','.join('?' * len(S2.SCORE_COLS))})
        ON CONFLICT(asset_id) DO UPDATE SET
        {','.join(f'{c}=excluded.{c}' for c in S2.SCORE_COLS)}
    """

    done = fail = 0
    t1 = time.time()
    pending = 0
    tasks = [(id2row[a]["id"], id2row[a]["full_path"], "video",
              id2row[a]["duration"], id2row[a]["vcodec"]) for a in hdr_ids]
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        for i, fut in enumerate(as_completed([ex.submit(S2.process_one, t) for t in tasks]), 1):
            aid, kind, s, ph, err = fut.result()
            if s is None:
                fail += 1
                print(f"  [FAIL] id={aid} err={err}", flush=True)
            else:
                if args.rescore:
                    cur = con.cursor()
                    cur.execute(upsert, (aid, *[s[c] for c in S2.SCORE_COLS]))
                    # 每 10 条提交：逐条提交会反复拿 WAL 写锁，跟正在用的界面抢锁
                    pending += 1
                    if pending >= 10:
                        con.commit()
                        pending = 0
                done += 1
            if i % 100 == 0:
                print(f"  进度 {i}/{len(tasks)}  成功{done} 失败{fail} "
                      f"耗时{time.time()-t1:.0f}s", flush=True)
    con.commit()

    con.close()
    print(f"完成: 成功 {done}，失败 {fail}，耗时 {time.time()-t1:.0f}s", flush=True)
    print("提示：缩略图已就地更新（thumbs/ 与 frames/），无需重启界面，刷新页面即可看到新颜色。", flush=True)


if __name__ == "__main__":
    main()
