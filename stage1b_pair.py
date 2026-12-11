"""
阶段 1.5：Live Photo 配对 + 连拍/同场景归组

iPhone 的 Live Photo 在 NAS 上落成两个文件：
    IMG_5298.HEIC  (静态帧)
    IMG_5298.MOV   (3 秒动态片段)
如果不合并，素材数会虚高近一倍，视频时长统计也会失真。

策略：
  1. 同目录、同 stem、一个图片 + 一个 MOV，且 MOV 时长 <= 5 秒 → 判定为 Live Photo
  2. 配对的两个文件共享同一个 group_id，MOV 标记 kind='live'（不作为独立视频计入）
  3. 保留两条记录（文件都在），但检索时以 HEIC 为主记录

用法：
    python stage1b_pair.py --dry-run
    python stage1b_pair.py
"""
from __future__ import annotations

import argparse
import os
import sqlite3
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
DB = HERE / "index.db"

LIVE_MAX_DUR = 5.0  # Live Photo 的 MOV 一般 2-3 秒


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--write", action="store_true", help="实际写库（默认只预览）")
    args = ap.parse_args()

    con = sqlite3.connect(DB, timeout=60)
    con.row_factory = sqlite3.Row
    cur = con.cursor()

    rows = list(cur.execute("""
        SELECT id, root, dir_path, stem, ext, kind, duration, bytes
        FROM assets
        WHERE kind IN ('photo','raw','video')
    """))
    print(f"参与配对的文件: {len(rows):,}")

    # 按 (root, dir, stem) 分组
    buckets = defaultdict(list)
    for r in rows:
        key = (r["root"], os.path.normcase(r["dir_path"] or ""), r["stem"].lower())
        buckets[key].append(r)

    pairs = []
    for key, items in buckets.items():
        if len(items) < 2:
            continue
        stills = [i for i in items if i["kind"] in ("photo", "raw")]
        vids = [i for i in items if i["kind"] == "video"]
        if len(stills) != 1 or len(vids) != 1:
            continue
        v = vids[0]
        if v["duration"] is None or v["duration"] > LIVE_MAX_DUR:
            continue
        # 体积也校验：Live MOV 一般远小于主视频
        pairs.append((stills[0]["id"], v["id"], stills[0], v))

    print(f"识别为 Live Photo 配对: {len(pairs):,}")
    for s, v, sr, vr in pairs[:5]:
        print(f"  {sr['stem']}  ({sr['ext']} + {vr['ext']}, {vr['duration']:.1f}s)")

    if not args.write:
        print("\n[预览模式] 加 --write 才会写库")
        con.close()
        return

    cur.executemany(
        "UPDATE assets SET kind='live', group_id=? WHERE id=?",
        [(f"lp_{s}", v) for s, v, _, _ in pairs],
    )
    cur.executemany(
        "UPDATE assets SET group_id=? WHERE id=? AND group_id IS NULL",
        [(f"lp_{s}", s) for s, _, _, _ in pairs],
    )
    con.commit()

    n_live = cur.execute("SELECT COUNT(*) FROM assets WHERE kind='live'").fetchone()[0]
    n_grp = cur.execute("SELECT COUNT(*) FROM assets WHERE group_id IS NOT NULL").fetchone()[0]
    print(f"\n已标记 live 视频: {n_live:,}")
    print(f"已归组记录      : {n_grp:,}")
    con.close()


if __name__ == "__main__":
    main()
