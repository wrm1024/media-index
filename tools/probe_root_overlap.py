# -*- coding: utf-8 -*-
"""
探测「某个没纳入索引的根目录」与现有索引的重叠程度，不解码、不建索引、不写库。

用途：决定一个目录值不值得纳入索引。如果它八成文件库里已经有了，纳入只是白白
多扫一遍、多算一遍评分；如果大部分是新增的，才值得跑。

原理：用「小写文件名 + 字节大小」二连击做键。同名同大小基本就是同一份文件——
误判概率极低（同名的两张不同照片恰好字节数完全一致的几率可以忽略），
而成本只有一次 scandir，不用解码任何图片，比 pHash 快两三个数量级。

用法：
    python tools/probe_root_overlap.py "\\\\nas\\photos\\旧电脑备份"
    python tools/probe_root_overlap.py <目录> --csv 重叠明细.csv
"""
from __future__ import annotations

import argparse
import csv
import os
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
DB = HERE / "index.db"

SKIP_DIRS = {"@eaDir", "#recycle", "@tmp", ".git", "System Volume Information",
             "$RECYCLE.BIN", ".TemporaryItems", ".Trashes", "@Recently-Snapshot"}


def load_index() -> tuple[set[tuple[str, int]], set[str]]:
    """从库里取 (小写文件名, 字节大小) 集合，以及媒体扩展名白名单。"""
    con = sqlite3.connect(str(DB))
    keys = {(os.path.basename(p).lower(), int(b or 0))
            for p, b in con.execute("SELECT full_path, bytes FROM assets")}
    exts = {e.lower() for (e,) in con.execute("SELECT DISTINCT ext FROM assets WHERE ext IS NOT NULL")}
    con.close()
    return keys, exts


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("root", help="要探测的目录（UNC 路径优先）")
    ap.add_argument("--csv", default="", help="把逐文件明细导出成 CSV")
    args = ap.parse_args()

    root = args.root
    if not os.path.isdir(root):
        sys.exit(f"目录不存在或读不到：{root}")

    keys, exts = load_index()
    print(f"索引库键数：{len(keys):,}  媒体扩展名：{len(exts)} 种\n", flush=True)

    t0 = time.time()
    # 按「root 下的一级目录」分组统计，这样能看出哪一堆是旧的、哪一堆是新的
    stat = defaultdict(lambda: {"total": 0, "hit": 0, "bytes": 0, "new_bytes": 0})
    new_files: list[tuple[str, int, str]] = []
    scanned = 0

    for dirpath, dirnames, filenames in os.walk(root, topdown=True,
                                                onerror=lambda e: None):
        dirnames[:] = [d for d in dirnames if d.lower() not in SKIP_DIRS]
        rel = os.path.relpath(dirpath, root)
        bucket = rel.split(os.sep)[0] if rel != "." else "(根目录)"
        for fn in filenames:
            # 注意：库里 assets.ext 存的是不带点的 'jpg'，不是 '.jpg'。
            # 拿 splitext 的结果直接比会永远不等，一个文件都扫不到（踩过）。
            ext = os.path.splitext(fn)[1].lower().lstrip(".")
            if ext not in exts:
                continue
            full = os.path.join(dirpath, fn)
            try:
                size = os.stat(full).st_size
            except OSError:
                continue
            scanned += 1
            s = stat[bucket]
            s["total"] += 1
            s["bytes"] += size
            if (fn.lower(), size) in keys:
                s["hit"] += 1
            else:
                s["new_bytes"] += size
                new_files.append((full, size, bucket))
            if scanned % 2000 == 0:
                print(f"  …已扫 {scanned:,} 个，耗时 {time.time() - t0:.0f}s", flush=True)

    total = sum(s["total"] for s in stat.values())
    hit = sum(s["hit"] for s in stat.values())
    nb = sum(s["new_bytes"] for s in stat.values())
    du = time.time() - t0

    print(f"\n扫描完成：{total:,} 个媒体文件，耗时 {du:.0f}s")
    if not total:
        return
    print(f"库中已存在（同名同大小）：{hit:,} 个 = {hit / total * 100:.1f}%")
    print(f"疑似新增             ：{total - hit:,} 个 = {(total - hit) / total * 100:.1f}%，"
          f"约 {nb / 1024 ** 3:.1f} GB")
    print(f"（若纳入索引，需要额外打分/建向量的就是这 {total - hit:,} 个）\n")

    print("按一级目录看：")
    print(f"  {'目录':<28} {'文件数':>8} {'已存在':>8} {'新增':>7} {'新增体积':>10}")
    for name, s in sorted(stat.items(), key=lambda kv: -kv[1]["new_bytes"])[:20]:
        nh = s["total"] - s["hit"]
        print(f"  {name[:28]:<28} {s['total']:>8,} {s['hit']:>8,} {nh:>7,} "
              f"{s['new_bytes'] / 1024 ** 2:>8.0f}MB")

    print("\n新增文件抽样（体积最大的 5 个）：")
    for p, sz, _ in sorted(new_files, key=lambda x: -x[1])[:5]:
        print(f"  {sz / 1024 ** 2:>7.0f}MB  {p}")

    if args.csv and new_files:
        out = HERE / args.csv
        with open(out, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["一级目录", "大小MB", "完整路径"])
            for p, sz, b in sorted(new_files, key=lambda x: -x[1]):
                w.writerow([b, f"{sz / 1024 / 1024:.2f}", p])
        print(f"\n新增明细已导出：{out}（{len(new_files):,} 行）")


if __name__ == "__main__":
    main()
