# -*- coding: utf-8 -*-
"""分析 macOS .photoslibrary 包内部构成，判断哪些是原始素材、哪些是派生的垃圾预览。"""
import sqlite3
from pathlib import Path
from collections import Counter

DB = Path(__file__).resolve().parent.parent / "index.db"
con = sqlite3.connect(str(DB))

# 从后往前匹配，越具体的越先命中
KEYS = [
    ("resources\\derivatives", "派生预览 derivatives（缩略图/大预览，垃圾）"),
    ("resources\\media\\face", "人脸裁切 face（垃圾）"),
    ("resources\\media\\master", "原件 master（要保留）"),
    ("Masters\\", "原件 Masters（要保留）"),
    ("resources\\renders", "渲染件 renders（垃圾）"),
    ("resources\\media\\other", "other"),
]

cnt, size = Counter(), Counter()
for dp, b in con.execute(
        "SELECT dir_path, bytes FROM assets WHERE full_path LIKE '%.photoslibrary%'"):
    low = (dp or "").lower()
    hit = "其他（未分类）"
    for k, label in KEYS:
        if k.lower() in low:
            hit = label
            break
    cnt[hit] += 1
    size[hit] += b or 0

print(f"{'数量':>7} {'体积':>9}  类别")
print("-" * 70)
for k, v in cnt.most_common():
    print(f"{v:>7} {size[k]/1024/1024/1024:>7.2f}GB  {k}")

junk = sum(v for k, v in cnt.items() if "垃圾" in k)
keep = sum(v for k, v in cnt.items() if "保留" in k)
print(f"\n垃圾：{junk} 个 ／ 原件：{keep} 个 ／ 合计 {sum(cnt.values())} 个")

# jpegvideocomplement 到底在哪个子树
print("\njpegvideocomplement_*.mov 所在子树：")
sub = Counter()
for (dp,) in con.execute(
        "SELECT dir_path FROM assets WHERE name LIKE 'jpegvideocomplement%'"):
    low = (dp or "").lower()
    hit = next((label for k, label in KEYS if k.lower() in low), "其他")
    sub[hit] += 1
for k, v in sub.most_common():
    print(f"  {v:>5}  {k}")

# 同一 master 目录里，MOV 能不能和 HEIC/JPG 同名配对
print("\n同目录内 img_*.heic 与 img_*.mov 的同名配对抽查：")
rows = con.execute("""
    SELECT dir_path, COUNT(*) FILTER (WHERE name LIKE 'img_%.mov')
    FROM assets WHERE full_path LIKE '%.photoslibrary%' AND dir_path LIKE '%media\master%'
    GROUP BY dir_path HAVING COUNT(*) FILTER (WHERE name LIKE 'img_%.mov') > 0 LIMIT 3
""").fetchall()
print("  ", rows if rows else "无同名 img_*.mov（说明视频都是 complement 命名，配不上静态图）")
