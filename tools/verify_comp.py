# -*- coding: utf-8 -*-
"""抽检：随机 20 张已评分照片，对比新旧构图分项，确认新标定回到合理区间。"""
import sqlite3, sys, math
from pathlib import Path
import numpy as np, cv2
from PIL import Image
HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import stage2_thumb_score as S2

con = sqlite3.connect(str(HERE / "index.db"))
rows = con.execute("""
    SELECT s.asset_id, s.rule_of_thirds, s.subject_center, s.horizon_tilt, s.composition_score
      FROM scores s JOIN assets a ON a.id = s.asset_id
     WHERE a.kind IN ('photo','raw')
     ORDER BY (s.asset_id * 2654435761) % 1000003
     LIMIT 30
""").fetchall()

D_NEUTRAL = math.hypot(1/6, 1/6)
def clamp(v): return max(0.0, min(100.0, v))
def inv_thirds(o):
    d = 0.35 * (1 - clamp(o)/100.0)
    return clamp(50.0 + (D_NEUTRAL - d) / D_NEUTRAL * 50.0)
def inv_center(o): return clamp(o * 2.475)

print(f"{'id':>7} | {'旧三分':>6} {'新三分':>6} | {'旧居中':>6} {'新居中':>6} | "
      f"{'旧构图':>6} {'新构图':>6} | {'倾角':>5}")
print("-" * 74)
done = 0
for aid, ot, oc, tilt, ocomp in rows:
    if not (HERE / "thumbs" / f"{aid:08d}"[-2:] / f"{aid:08d}.webp").exists():
        continue
    nt, nc = inv_thirds(ot), inv_center(oc)
    hs = clamp(100.0 - abs(tilt) * 12.0)
    ncomp = round(0.45*nt + 0.30*nc + 0.25*hs, 1)
    print(f"{aid:>7} | {ot:>6.1f} {nt:>6.1f} | {oc:>6.1f} {nc:>6.1f} | "
          f"{ocomp:>6.1f} {ncomp:>6.1f} | {tilt:>5.2f}")
    done += 1
print(f"\n样本 {done} 条")
