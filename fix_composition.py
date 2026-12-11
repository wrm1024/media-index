# -*- coding: utf-8 -*-
"""
修复构图评分标定（纯公式反推，不重新解码任何图片）。

背景
----
stage2 原来两处标定基准搞错了：

1) 三分法 rule_of_thirds
   原式 thirds = 100 * (1 - d/0.35)，d 是显著性重心到最近三分点的距离。
   问题是「重心正好在画面正中」(0.5,0.5) 时 d = hypot(1/6,1/6) = 0.2357，
   代入只拿 32.7 分。而画面正中是均匀分布的自然结果，不是差构图。
   新式：重心居中 = 中性 50 分，压在三分点 = 100 分，偏离到 2 倍中性距离 = 0 分。

2) 主体居中 subject_center
   原式 center = center_mass / 0.55 * 100，把「中心 1/9 区域占 55% 显著性」当满分。
   但中心区面积只占画面 1/9 = 0.111，显著性均匀分布时占比就是 0.111，
   原式只能给 20 分 —— 等于给所有正常照片白扣 30 分。
   新式：以均匀分布 U=1/9 为基准，U -> 50 分，2U -> 100 分。

因为两个新式都能从库里的旧分项值反解出来，所以不必重跑阶段 2
（那要重新从 NAS 读 3.6 万张图，40 分钟），几秒即可修正全库。

用法
----
    python fix_composition.py --dry-run   # 只看分布变化，不写库
    python fix_composition.py             # 写库

⚠️ 只跑一次。新式已经写进 stage2_thumb_score.py，此后的增量都按新标定算。
   如果对「已经用新标定算过的记录」再跑一次，会把分数又抬高一截（反推公式会二次应用）。
   所以正确顺序是：**先跑本脚本修历史数据，再跑 `stage2 --retry-errors` 补失败项**。
"""
import argparse
import json
import math
import sqlite3
from pathlib import Path

HERE = Path(__file__).resolve().parent
DB = HERE / "index.db"

D_NEUTRAL = math.hypot(1 / 6, 1 / 6)   # 0.2357，重心居中时到三分点的距离
U = 1.0 / 9.0                          # 0.1111，中心 1/3 区域面积占比


def clamp(v, lo=0.0, hi=100.0):
    return max(lo, min(hi, v))


def new_thirds(old):
    """由旧三分法分数反解距离 d，再按新标定算分。"""
    if old is None:
        return None
    d = 0.35 * (1.0 - clamp(float(old)) / 100.0)
    return clamp(50.0 + (D_NEUTRAL - d) / D_NEUTRAL * 50.0)


def new_center(old):
    """旧式 center = mass/0.55*100  =>  mass = old*0.0055；新式 = mass/U*50 = old*2.475。"""
    if old is None:
        return None
    return clamp(float(old) * 2.475)


def horizon_score(tilt):
    if tilt is None:
        return 0.0
    return clamp(100.0 - abs(float(tilt)) * 12.0)


def dist(rows, key):
    v = sorted(x[key] for x in rows if x[key] is not None)
    if not v:
        return f"{key:18s} 无数据"
    n = len(v)
    mean = sum(v) / n
    ok = sum(1 for x in v if x >= 60) / n * 100
    return (f"{key:18s} 最低 {v[0]:6.1f}  均值 {mean:6.1f}  最高 {v[-1]:6.1f}"
            f"  合格率(>=60) {ok:5.1f}%")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(str(DB))
    con.execute("PRAGMA journal_mode=WAL")
    cur = con.execute("""
        SELECT s.asset_id, s.rule_of_thirds, s.subject_center, s.horizon_tilt,
               s.composition_score, s.exposure_score, s.sharpness_score,
               s.vertical_score
          FROM scores s
    """)
    rows = []
    for (aid, thirds, center, tilt, comp, expo, sharp, vert) in cur:
        nt = new_thirds(thirds)
        nc = new_center(center)
        hs = horizon_score(tilt)
        ncomp = round(0.45 * (nt or 0) + 0.30 * (nc or 0) + 0.25 * hs, 1)
        ntotal = round(0.3 * (expo or 0) + 0.25 * (sharp or 0)
                       + 0.25 * ncomp + 0.2 * (vert or 0), 1)
        rows.append({
            "id": aid,
            "old_thirds": thirds, "new_thirds": nt,
            "old_center": center, "new_center": nc,
            "old_comp": comp, "new_comp": ncomp,
            "new_total": ntotal,
        })

    print(f"共 {len(rows)} 条评分记录\n")
    print("=== 修复前 ===")
    for k in ("old_thirds", "old_center", "old_comp"):
        print("  " + dist(rows, k))
    print("\n=== 修复后 ===")
    for k in ("new_thirds", "new_center", "new_comp"):
        print("  " + dist(rows, k))

    changed = sum(1 for r in rows if r["old_comp"] != r["new_comp"])
    print(f"\n构图分发生变化的记录：{changed} 条")

    if args.dry_run:
        print("\n[dry-run] 未写库。")
        return

    con.executemany("""
        UPDATE scores
           SET rule_of_thirds = ?, subject_center = ?,
               composition_score = ?, total_score = ?,
               scored_at = datetime('now','localtime')
         WHERE asset_id = ?
    """, [(r["new_thirds"], r["new_center"], r["new_comp"], r["new_total"], r["id"])
          for r in rows])
    con.commit()
    print(f"\n已写库：{len(rows)} 条")

    # 写一份备份快照，万一后面想回滚能看出改了哪些
    snap = HERE / "logs" / "composition_fix.json"
    snap.write_text(json.dumps(rows[:500], ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"前 500 条对照已存 {snap}")


if __name__ == "__main__":
    main()
