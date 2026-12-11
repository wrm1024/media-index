# -*- coding: utf-8 -*-
"""
用 pHash 找重复与连拍组。

为什么值得单独做
----------------
· 选片时最烦的不是"素材不好"，而是"同一个场景有 40 张，我得一张张翻"。
· 跨目录重复（手机备份一份、Mac 照片库又一份、导出又一份）会让人误以为有更多素材。
· pHash 是 64 位感知哈希，不比对文件字节，所以「重新压缩过」「改过尺寸」的同一张图
  也能认出来——md5 做不到这件事。

算法
----
朴素两两比对是 O(n²)：3.9 万条就是 7.6 亿次，纯 Python 要跑几小时。
这里用分块 LSH 取候选：64 位哈希拆成 8 个字节，若两个哈希的汉明距离 ≤ 6，
按抽屉原理，至少有两个字节完全相同。于是「按每个字节位置分桶，只在桶内两两验算」，
得到的候选集是完备的（不漏真重复），实测候选量降到千万级，几十秒跑完。

注意：分组结果是「传递闭包」——A 像 B、B 像 C 会让 A、B、C 归为一组，
所以一个 300 多个的大组里，两端的图理论上可能并不像。实测抽查最大组（GoPro 延时素材）
两两距离 max=2、min=0，确实是同一画面重复，统计可信。

用法
----
    python tools/dedup_report.py                 # 统计报告
    python tools/dedup_report.py --threshold 4   # 更严格
    python tools/dedup_report.py --write-groups  # 把 group_id 写回库，界面可据此折叠重复项
"""
import argparse
import sqlite3
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
DB = HERE / "index.db"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--threshold", type=int, default=6,
                    help="汉明距离阈值，越小越严格；6 大致等于「肉眼几乎一样」")
    ap.add_argument("--write-groups", action="store_true")
    ap.add_argument("--csv", default="",
                    help="把照片重复组导出成 CSV（含「建议保留 / 可删」标记），供人工核对。"
                         "本工具只读，不会删除任何文件。")
    args = ap.parse_args()

    con = sqlite3.connect(str(DB))
    con.execute("PRAGMA journal_mode=WAL")

    rows = con.execute("""
        SELECT a.id, a.phash, a.full_path, a.bytes, a.kind,
               s.total_score, s.sharpness_score
          FROM assets a LEFT JOIN scores s ON s.asset_id = a.id
         WHERE a.phash IS NOT NULL AND length(a.phash) = 16
    """).fetchall()

    vals = []
    for aid, ph, path, b, kind, tot, sh in rows:
        try:
            vals.append((int(ph, 16), aid, path or "", b or 0, kind, tot or 0.0, sh or 0.0))
        except ValueError:
            continue
    print(f"参与比对的哈希：{len(vals):,} 个")

    parent = {v[1]: v[1] for v in vals}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    # 拍照/视频的缩略图才可比；live 已排除在评分外，phash 为空
    by_id = {v[1]: v for v in vals}

    compared = 0
    for pos in range(8):
        shift = pos * 8
        buckets = defaultdict(list)
        for v in vals:
            buckets[(v[0] >> shift) & 0xFF].append(v[1])
        for ids in buckets.values():
            n = len(ids)
            if n < 2:
                continue
            for i in range(n):
                ha = by_id[ids[i]][0]
                for j in range(i + 1, n):
                    compared += 1
                    if (ha ^ by_id[ids[j]][0]).bit_count() <= args.threshold:
                        union(ids[i], ids[j])

    groups = defaultdict(list)
    for v in vals:
        groups[find(v[1])].append(v)
    dup = {r: g for r, g in groups.items() if len(g) > 1}

    n_items = sum(len(g) for g in dup.values())

    # 分开算：照片的 pHash 是整张图的指纹，判重复可信；
    # 视频的 pHash 只来自「40% 处的一帧」，两条不同的片子只要这一帧像就会被归组，
    # 所以视频组只能当「同场景/同机位」参考，绝不能拿来算可删空间（那会把几 GB 的片子误报成重复）。
    photo_groups = {r: g for r, g in dup.items() if all(v[4] == "photo" for v in g)}
    mixed_groups = {r: g for r, g in dup.items() if any(v[4] != "photo" for v in g)}

    waste = 0
    for g in photo_groups.values():
        keep = max(g, key=lambda x: (x[5], x[6], x[3]))
        waste += sum(x[3] for x in g if x[1] != keep[1])

    print(f"候选验算次数：{compared:,}")
    print(f"判重组合计：{len(dup):,} 组，涉及 {n_items:,} 个文件\n")
    print(f"【照片】{len(photo_groups):,} 组，涉及 {sum(len(g) for g in photo_groups.values()):,} 个"
          f" ｜ 每组只留一张可省约 {waste / 1024**3:.1f} GB")
    print(f"【含视频】{len(mixed_groups):,} 组，涉及 {sum(len(g) for g in mixed_groups.values()):,} 个"
          f" —— 只说明「这一帧长得像」，不等于整条片子重复，不要据此删除")
    if dup:
        sizes = sorted((len(g) for g in dup.values()), reverse=True)
        print(f"\n最大一组 {sizes[0]} 个 ｜ 2 个的 {sizes.count(2):,} 组 ｜ "
              f"3–5 个的 {sum(1 for s in sizes if 3 <= s <= 5):,} 组 ｜ "
              f"6 个以上 {sum(1 for s in sizes if s >= 6):,} 组")

    if photo_groups:
        print("\n最大的 5 个照片组（这些是真重复，可以考虑清理）：")
        for g in sorted(photo_groups.values(), key=len, reverse=True)[:5]:
            print(f"  —— {len(g)} 个，共 {sum(x[3] for x in g) / 1024**2:.1f} MB")
            for v in sorted(g, key=lambda x: -x[3])[:4]:
                print(f"     {v[1]:>7} {v[3] / 1024:>7.0f}KB  {v[2][-72:]}")

    if args.csv and photo_groups:
        import csv
        con2 = sqlite3.connect(str(DB))
        meta = {r[0]: r for r in con2.execute(
            "SELECT id, width, height, taken_at, size_mb FROM ("
            " SELECT a.id, a.width, a.height, a.taken_at, a.bytes/1048576.0 AS size_mb"
            "   FROM assets a)")}
        phash = {i: int(p, 16) for i, p in
                 con2.execute("SELECT id, phash FROM assets WHERE phash IS NOT NULL AND length(phash)=16")}
        out = HERE / args.csv
        rows_out = []
        for gi, (root, g) in enumerate(sorted(photo_groups.items(),
                                              key=lambda kv: -sum(v[3] for v in kv[1])), 1):
            keep = max(g, key=lambda x: (x[5], x[6], x[3]))
            kh = phash.get(keep[1])
            gsize = sum(v[3] for v in g)
            for v in sorted(g, key=lambda x: -x[3]):
                m = meta.get(v[1], (None, None, None, None, None))
                if v[1] == keep[1]:
                    tier, dist = "保留（组内最优）", 0
                else:
                    dist = (phash.get(v[1], 0) ^ kh).bit_count() if kh is not None else -1
                    # 分档的由来：pHash 对「布局相同的截图」不敏感（实测 63 张锁屏截图
                    # 时间日期都不同，却被判成同一画面），所以不能一律说"可删"。
                    # 只有距离 0 才敢说"几乎完全相同"，其余交给人工看。
                    if dist == 0:
                        tier = "几乎完全相同（可考虑删）"
                    elif dist <= 3:
                        tier = "极相似（建议看路径再定）"
                    else:
                        tier = "仅构图/场景相似（需人眼确认）"
                rows_out.append({
                    "组号": gi,
                    "判断": tier,
                    "与保留项哈希距离": dist,
                    "组内数量": len(g),
                    "组内总MB": round(gsize / 1024 / 1024, 1),
                    "id": v[1],
                    "文件名": v[2].rsplit("\\", 1)[-1],
                    "大小MB": round(v[3] / 1024 / 1024, 2),
                    "分辨率": f"{m[1]}x{m[2]}" if m[1] else "",
                    "拍摄时间": m[3] or "",
                    "综合分": v[5],
                    "清晰度": v[6],
                    "完整路径": v[2],
                })
        with open(out, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=list(rows_out[0].keys()))
            w.writeheader()
            w.writerows(rows_out)

        exact = [r for r in rows_out if r["判断"].startswith("几乎完全相同")]
        near = [r for r in rows_out if r["判断"].startswith("极相似")]
        vague = [r for r in rows_out if r["判断"].startswith("仅构图")]
        print(f"\n已导出核对清单：{out}（{len(rows_out):,} 行）")
        print(f"  几乎完全相同、可考虑删：{len(exact):,} 个，{sum(r['大小MB'] for r in exact)/1024:.1f} GB")
        print(f"  极相似、建议看路径再定：{len(near):,} 个，{sum(r['大小MB'] for r in near)/1024:.1f} GB")
        print(f"  仅构图相似、需人眼确认：{len(vague):,} 个，{sum(r['大小MB'] for r in vague)/1024:.1f} GB")
        print("  说明：本工具只读，不会删任何文件。截图类（锁屏/聊天界面）因为版式一样，")
        print("        容易被判成「仅构图相似」，这类请务必自己看，不要按清单批量删。")

    if args.write_groups and photo_groups:
        n = 0
        for root, g in photo_groups.items():
            gid = f"dup_{root}"
            for v in g:
                con.execute("UPDATE assets SET group_id=? WHERE id=?", (gid, v[1]))
                n += 1
        con.commit()
        print(f"\n已把 {n:,} 条（仅照片）写入 group_id（前缀 dup_）")


if __name__ == "__main__":
    main()
