"""
给人脸小图算锐度，写进 faces.sharp 列。

为什么需要
----------
聚类时发现有一批"垃圾簇"：簇里 82–99% 都是模糊脸（看不出是谁的那种）。
模糊脸的特征向量不可靠，会自己抱成一团，在界面上就是一堆没法起名字的
"人"。实测：

    簇  1：1,205 张  锐度中位 100  模糊占 10%   ← 真的人
    簇  3：  814 张  锐度中位   3  模糊占 99%   ← 垃圾簇
    簇  5：  268 张  锐度中位   6  模糊占 82%   ← 垃圾簇

锐度 = 灰度图的拉普拉斯方差（和 stage2 给照片打分用的是同一个指标）。
人脸小图统一 160×160，所以绝对值可以横向比较，不像整张照片受分辨率影响。

全库 35,421 张脸要 10 分钟左右（读 NAS 不读，全是本地 faces_out 里的
小图），所以算一次存起来，cluster_faces.py 直接读列，不要每次重算。

只补算 sharp IS NULL 的行，可以反复跑（新增人脸后补算）。
"""
from __future__ import annotations

import argparse
import sqlite3
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent.parent
DB = HERE / "index.db"
FACES_OUT = HERE / "faces_out"


def ensure_col(con):
    cols = {r[1] for r in con.execute("PRAGMA table_info(faces)")}
    if "sharp" not in cols:
        con.execute("ALTER TABLE faces ADD COLUMN sharp REAL")
        con.commit()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="全部重算（默认只补 NULL）")
    args = ap.parse_args()

    import cv2

    con = sqlite3.connect(DB, timeout=60)
    con.execute("PRAGMA busy_timeout=60000")
    ensure_col(con)

    if args.force:
        con.execute("UPDATE faces SET sharp=NULL")
        con.commit()
    rows = list(con.execute(
        "SELECT id, asset_id, face_idx FROM faces WHERE sharp IS NULL"))
    if not rows:
        print("没有要补算的（sharp 都算过了）")
        con.close()
        return
    print(f"要算 {len(rows):,} 张人脸小图")

    t0 = time.time()
    batch, n_ok, n_miss = [], 0, 0
    for i, (fid, aid, fi) in enumerate(rows, 1):
        p = FACES_OUT / f"{aid:08d}"[-2:] / f"{aid:08d}_{fi}.jpg"
        im = cv2.imread(str(p), cv2.IMREAD_GRAYSCALE) if p.exists() else None
        if im is None:
            n_miss += 1
            v = None
        else:
            n_ok += 1
            v = float(cv2.Laplacian(im, cv2.CV_64F).var())
        batch.append((v, fid))
        if len(batch) >= 500:
            for attempt in range(6):
                try:
                    con.executemany("UPDATE faces SET sharp=? WHERE id=?", batch)
                    con.commit()
                    break
                except sqlite3.OperationalError as e:
                    if "locked" not in str(e).lower() or attempt == 5:
                        raise
                    time.sleep(0.5 * (attempt + 1))
            batch = []
        if i % 5000 == 0:
            sp = i / (time.time() - t0)
            print(f"  {i:,}/{len(rows):,}  {sp:.0f} 张/秒", flush=True)
    if batch:
        con.executemany("UPDATE faces SET sharp=? WHERE id=?", batch)
        con.commit()

    v = np.array([x for x in con.execute(
        "SELECT sharp FROM faces WHERE sharp IS NOT NULL")], dtype=float).ravel()
    print(f"完成 {n_ok:,} 张，读不到小图 {n_miss:,} 张，用时 {(time.time()-t0)/60:.1f} 分钟")
    if len(v):
        print("锐度分位：" + "　".join(
            f"p{q} {np.percentile(v, q):.0f}" for q in (5, 25, 50, 75, 95)))
        for thr in (10, 15, 25, 40):
            print(f"  锐度 < {thr}: {(v < thr).sum():,} 张（{(v < thr).mean()*100:.1f}%）")
    con.close()


if __name__ == "__main__":
    main()
