# -*- coding: utf-8 -*-
"""
把「极相似」「仅构图相似」两档的重复对，导出成 A/B 双路径对照表，供人工确认。

为什么需要这个：原来的清单是「一行一个文件」，看到第 3 行想核对，还得回去翻同组
哪一行是保留项，眼睛来回跳。这里直接把同组的两个路径并排放在一行，并且标出两边
的目录关系——「跨目录同名」基本就是备份副本，「同目录不同名」多半是连拍或不同截图，
判断成本低一个数量级。

只读，不动任何文件。

用法：
    python tools/pair_paths.py                     # 两档都导出
    python tools/pair_paths.py --tier 极相似        # 只要一档
    python tools/pair_paths.py --limit 200         # 只看前 200 对
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
SRC = HERE / "重复照片清单.csv"
OUT = HERE / "重复对_双路径对照.csv"


def _load_roots() -> list[str]:
    """从 config.json 读根目录列表，只用来把绝对路径缩成好读的相对路径。

    早先这里把 NAS 地址写死在代码里，仓库就没法给别人用了。读不到配置
    （比如只想看清单）就返回空列表，路径原样输出。
    """
    try:
        cfg = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
        return [str(p).rstrip("\\/") for p in cfg["roots"].values()]
    except Exception:            # noqa: BLE001  配置缺失不该让统计跑不了
        return []


ROOTS = _load_roots()


def shorten(path: str) -> str:
    """把 `\\\\nas\\photos\\2019\\a.jpg` 缩成 `2019\\a.jpg`。

    根目录有多个（Photos / Macbook / 照片库…）时，公共前缀只能砍到机器名，
    砍不出可读结果；所以按「命中哪个根就切哪个」来。
    """
    for r in ROOTS:
        if path.lower().startswith(r.lower()):
            return path[len(r):].lstrip("\\/")
    return path

TIERS = {
    "极相似": "极相似（建议看路径再定）",
    "构图": "仅构图/场景相似（需人眼确认）",
}


def relation(a: str, b: str) -> str:
    """
    判断两边路径的关系。这是整张表最有信息量的一列：

    · 跨目录 + 同名  -> 同一张图的两份拷贝（一份手机备份、一份 Mac 照片库），删任一份都安全
    · 同一目录 + 不同名 -> 连拍、或同一版式的不同截图，内容可能完全不同，不能删
    · 跨目录 + 不同名 -> 最需要人眼看的，可能是二次导出、也可能是巧合
    """
    da, fa = os.path.split(a)
    db, fb = os.path.split(b)
    same_dir = da.lower() == db.lower()
    same_name = fa.lower() == fb.lower()
    if same_dir and same_name:
        return "同一路径（异常）"
    if same_dir:
        return "同目录·不同文件"
    if same_name:
        return "跨目录·同名（备份副本）"
    return "跨目录·不同名"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tier", choices=["极相似", "构图", "两档", "全部"], default="两档",
                    help="默认只导「极相似」+「仅构图相似」两档；「几乎完全相同」那档另行处理")
    ap.add_argument("--only-copies", action="store_true",
                    help="只保留「跨目录 + 同名 + 大小相同」的组合，也就是真正的重复副本"
                         "（同一张图存了两份）。这批可以放心删多余的，不影响内容。")
    ap.add_argument("--limit", type=int, default=0, help="只输出前 N 对（0 = 不限）")
    ap.add_argument("--dry-run", action="store_true", help="只打印统计，不写 CSV")
    args = ap.parse_args()

    if not SRC.exists():
        sys.exit(f"找不到清单：{SRC}（先跑 tools/dedup_report.py --csv 重复照片清单.csv）")

    # 真副本几乎全部落在「哈希距离 0」那档，所以找副本时必须放开全部档位，
    # 否则会被默认的「两档」过滤掉，结果永远是 0 对。
    if args.only_copies:
        args.tier = "全部"

    with open(SRC, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))

    groups: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        groups[r["组号"]].append(r)

    pairs = []
    for gid, g in groups.items():
        keep = next((r for r in g if r["判断"].startswith("保留")), None)
        if keep is None:
            continue
        for r in g:
            if r is keep:
                continue
            if args.tier != "全部":
                want = [TIERS["极相似"], TIERS["构图"]] if args.tier == "两档" else [TIERS[args.tier]]
                if not any(r["判断"].startswith(w[:4]) for w in want):
                    continue
            # 大小完全相同（误差 1% 以内）才可能是同一份文件的拷贝；
            # 连拍的两张图 pHash 也会是 0（画面几乎没变），但文件大小总有差别。
            same_size = abs(float(r["大小MB"]) - float(keep["大小MB"])) < float(keep["大小MB"]) * 0.01
            pairs.append({
                "组号": gid,
                "判断": r["判断"],
                "哈希距离": int(r["与保留项哈希距离"]),
                "关系": relation(keep["完整路径"], r["完整路径"]),
                "两边大小相同": "是" if same_size else "否",
                "组内数量": r["组内数量"],
                "A_id": keep["id"],
                "A_路径": keep["完整路径"],
                "A_大小MB": keep["大小MB"],
                "A_拍摄时间": keep["拍摄时间"],
                "B_id": r["id"],
                "B_路径": r["完整路径"],
                "B_大小MB": r["大小MB"],
                "B_拍摄时间": r["拍摄时间"],
            })

    # 排序：距离越小越可疑，先看这些
    pairs.sort(key=lambda x: (x["哈希距离"], int(x["组号"])))

    if args.only_copies:
        # 真副本的唯一可靠判据：路径不同、文件名相同、字节数相同。
        # 只靠 pHash 距离 0 不够——同一秒的连拍画面几乎没变，哈希也完全一致，
        # 但那是两张不同的照片，删了就没了。
        pairs = [p for p in pairs
                 if p["关系"].startswith("跨目录·同名") and p["两边大小相同"] == "是"]
        args.limit = 0

    print(f"总对数：{len(pairs):,}  （涉及 {len({p['组号'] for p in pairs}):,} 组）\n")

    print("【按关系分类】")
    for k, v in Counter(p["关系"] for p in pairs).most_common():
        mb = sum(float(p["A_大小MB"]) for p in pairs if p["关系"] == k)
        print(f"  {k:<24} {v:>5,} 对   涉及候选侧 {mb:,.1f} MB")
    print()

    print("【关系 × 两边大小是否一致】——只有「跨目录·同名 + 大小相同」才是真副本")
    for (k, s), v in Counter((p["关系"], p["两边大小相同"]) for p in pairs).most_common():
        print(f"  {k:<24} 大小相同={s}  {v:>5,} 对")
    print()

    print("【重复最集中的目录对 Top 15】——整体两处备份的迹象")
    dp = Counter()
    for p in pairs:
        da = os.path.dirname(p["A_路径"])
        db = os.path.dirname(p["B_路径"])
        dp[tuple(sorted([da, db]))] += 1
    for (d1, d2), n in dp.most_common(15):
        s1 = shorten(d1)
        s2 = shorten(d2)
        print(f"  {n:>4} 对   {s1}")
        print(f"             {s2}")
    print()

    print("【距离最小的 5 对】——这些最像同一张图")
    for p in pairs[:5]:
        print(f"  组{p['组号']} 距离{p['哈希距离']}  {p['关系']}")
        print(f"    A {p['A_大小MB']}MB {p['A_拍摄时间']}  {p['A_路径']}")
        print(f"    B {p['B_大小MB']}MB {p['B_拍摄时间']}  {p['B_路径']}")

    if args.limit:
        pairs = pairs[:args.limit]

    if args.dry_run:
        return

    out_path = HERE / ("真实副本清单.csv" if args.only_copies else "重复对_双路径对照.csv")
    if not pairs:
        print("没有符合条件的组合。")
        return

    with open(out_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(pairs[0].keys()) if pairs else ["组号"])
        w.writeheader()
        w.writerows(pairs)

    print(f"\n已导出：{out_path}（{len(pairs):,} 行）")
    if args.only_copies:
        mb = sum(float(p["B_大小MB"]) for p in pairs)
        print(f"这 {len(pairs):,} 个是真正的重复副本，删掉 B 列那一份可省约 {mb / 1024:.1f} GB。")
        print("删前建议按「B_路径」排序，优先删备份盘/旧库那份，留主目录那份。")
    else:
        print("提示：先按「关系」列筛『跨目录·同名（备份副本）』，这批最安全；")
        print("      『同目录·不同文件』那批基本是连拍或不同截图，别看路径就删。")
        print("      只想要可放心删的那批，加 --only-copies。")


if __name__ == "__main__":
    main()
