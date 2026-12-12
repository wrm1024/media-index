# -*- coding: utf-8 -*-
"""色调映射方案 A/B 对比（只读原片，产物写 outputs/hdr_ab/）。

用途：iPhone HDR 视频（HLG/杜比视界）转 SDR 时，hable 会把中间调压暗、白变灰；
本脚本在同一帧上生成多套映射，拼成对比图供人选型，不碰数据库与缩略图。

用法：
    python tools/ab_tonemap.py --samples 6 --out outputs/hdr_ab
"""
from __future__ import annotations

import argparse
import random
import sqlite3
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
from stage2_thumb_score import probe_is_hdr  # noqa: E402

DB = HERE / "index.db"
W = 300  # 单张宽

# 方案名 -> 滤镜前缀（都会再拼 scale）
SCHEMES = {
    "原版(不做映射)": "",
    "hable npl250": "zscale=t=linear:npl=250,tonemap=hable,"
                    "zscale=t=bt709:p=bt709:m=bt709:r=tv,format=yuv420p,",
    "mobius npl250": "zscale=t=linear:npl=250,tonemap=mobius,"
                     "zscale=t=bt709:p=bt709:m=bt709:r=tv,format=yuv420p,",
}

FONT = None
for p in (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simhei.ttf"):
    if Path(p).exists():
        FONT = p
        break


def grab(path: str, pos: float, filt: str, out: Path, vcodec: str) -> bool:
    cmd = ["ffmpeg", "-y", "-v", "error"]
    if (vcodec or "").lower() in ("hevc", "h265", "hvc1", "hev1"):
        cmd += ["-c:v", "hevc_cuvid"]
    cmd += ["-ss", f"{pos:.2f}", "-i", path.replace("\\", "/"),
            "-frames:v", "1", "-vf", filt + f"scale={W}:-1", str(out)]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=120)
        return r.returncode == 0 and out.exists() and out.stat().st_size > 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", type=int, default=6)
    ap.add_argument("--out", default=str(HERE / "outputs" / "hdr_ab"))
    ap.add_argument("--scan", type=int, default=60, help="最多探测多少个视频找 HDR")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    rows = con.execute(
        "SELECT id, full_path, duration, vcodec FROM assets "
        "WHERE kind='video' AND status='ok' ORDER BY RANDOM() LIMIT ?",
        (args.scan,),
    ).fetchall()
    con.close()

    picked = []
    for aid, path, dur, vcodec in rows:
        if len(picked) >= args.samples:
            break
        if probe_is_hdr(path.replace("\\", "/")):
            picked.append((aid, path, float(dur or 5), vcodec))
    print(f"探测 {len(rows)} 个视频，命中 HDR {len(picked)} 个")

    tiles = []
    for aid, path, dur, vcodec in picked:
        row = []
        for name, filt in SCHEMES.items():
            f = out / f"{aid}_{name.split()[0]}.jpg"
            ok = grab(path, max(0.0, dur * 0.4), filt, f, vcodec)
            row.append((name, f if ok else None))
        tiles.append((aid, row))
        print(f"  id={aid} 完成")

    # 拼图：每行一个视频，列=方案
    if not tiles:
        print("没有 HDR 样本")
        return 1
    ncol = len(SCHEMES)
    cell_h = W * 4 // 3
    label_h = 28
    sheet = Image.new("RGB", (W * ncol, (cell_h + label_h) * len(tiles)), "white")
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.truetype(FONT, 18) if FONT else ImageFont.load_default()
    for r, (aid, row) in enumerate(tiles):
        y = r * (cell_h + label_h)
        for c, (name, f) in enumerate(row):
            x = c * W
            if f:
                im = Image.open(f).convert("RGB")
                im.thumbnail((W, cell_h))
                sheet.paste(im, (x, y + label_h))
            draw.text((x + 8, y + 4), f"{name} · id{aid}", fill="black", font=font)
    sheet_path = out / "compare_sheet.jpg"
    sheet.save(sheet_path, quality=88)
    print("对比图:", sheet_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
