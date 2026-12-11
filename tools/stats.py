# -*- coding: utf-8 -*-
"""一行命令看当前索引状态。"""
import os
import sqlite3
from pathlib import Path

DB = Path(__file__).resolve().parent.parent / "index.db"
con = sqlite3.connect(str(DB))
one = lambda s: con.execute(s).fetchone()[0]

kinds = dict(con.execute("select kind, count(*) from assets group by kind"))
print(f"素材总数   {one('select count(*) from assets'):,}")
print(f"  照片     {kinds.get('photo', 0):,}")
print(f"  视频     {kinds.get('video', 0):,}")
print(f"  Live 组  {kinds.get('live', 0):,}（配对后的 MOV，不单独评分）")
print(f"总体积     {one('select sum(bytes) from assets') / 1024 ** 3:.1f} GB")
print(f"已评分     {one('select count(*) from scores'):,}")
print(f"已建向量   {one('select count(*) from vec'):,}")
print(f"有中文描述 {one('select count(*) from captions'):,}")
print(f"GPS 覆盖   {one('select count(*) from assets where gps_lat is not null'):,}")
print(f"拍摄时间   {one('select count(*) from assets where taken_at is not null'):,}")
print(f"失败文件   {one(chr(34).join(['select count(*) from assets where status=', 'error', ''])):,}")
print()
acs = ["exposure_score", "sharpness_score", "composition_score", "vertical_score"]
vals = [con.execute(f"select avg({c}) from scores").fetchone()[0] or 0 for c in acs]
names = ["曝光", "清晰度", "构图", "竖屏友好"]
print("四项均值   " + " ｜ ".join(f"{n} {v:.1f}" for n, v in zip(names, vals)))
print()
print(f"索引库     {os.path.getsize(DB) / 1024 ** 2:.0f} MB")
for d in ("thumbs", "frames"):
    p = DB.parent / d
    if p.exists():
        sz = sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
        print(f"{d:10s} {sz / 1024 ** 2:.0f} MB")
