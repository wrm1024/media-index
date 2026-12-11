"""
把人脸特征聚成"一个人"。

算法：中心化 + KNN 图 + Chinese Whispers
-----------------------------------------
每个人脸是一个 512 维单位向量，先减去全体平均脸再重新归一化，然后：
  1. 每个脸找 k 个最像的邻居（余弦相似度 ≥ 阈值才算数）
  2. 用 Chinese Whispers 迭代：每个脸看邻居们各投给哪个簇，按相似度加权和
     改投给票数最高的那个簇，反复到不再变化

为什么不用「连通分量」
--------------------
第一版就是连通分量，结果一个人 33,376 张脸——几乎所有脸被串成了一坨。
原因是链式传播：A 像 B、B 像 C、……串上几十个人后，一张模糊的脸就能
把两个完全不像的人接上。而且人脸库里"路人甲乙丙"特别多，密度足够大，
连通分量必然退化成一个巨簇。阈值提到 0.80 最大簇仍有 8,103 张。

Chinese Whispers 是「投票」而不是「连通」：一个脸要并进某个簇，得它的
多数邻居都在那个簇里，且相似度加权和最高。链上的中间人会被两边拉扯，
不会把两个簇焊在一起。

为什么必须先中心化
------------------
实测随机两张脸的余弦相似度 > 0.55 的占 4.97%，中心化后降到 1.48%。
原因是 vggface2 的特征有个范数 0.47 的"公共分量"（所有脸共有的部分），
它让任意两张脸的相似度都虚高 0.2-0.3。减掉均值向量再归一化，相似度
分布才回到「不同人 ≈ 0、同一人 > 0.6」。

参数怎么选（实测 35,421 张脸）
------------------------------
| 方案 | 簇数 | 覆盖 | 最大簇 | 质量 |
|---|---|---|---|---|
| 连通分量 0.55（旧） | 7 | 99.7% | 33,376 | 坏，一坨 |
| 中心化 + CW 0.65 | 2,027 | 94.9% | 1,255 | 大簇里混了成人脸/石雕 |
| 中心化 + CW 0.72 | 2,804 | 82.9% | 1,205 | 抽查 4 个大簇都干净 |

默认取 0.72：宁可漏（6,048 张脸留作孤立）也不要错（错簇会让「人物」
页签变成垃圾）。想找回更多可以调低 --thr。

产物：
    faces.cluster_id  簇编号（-1 = 孤立脸，没找到相似的人）
    终端打印人数分布，前 20 个人各有多少张脸

下一步在界面「人物」页签里给每个人填名字。
"""
from __future__ import annotations

import argparse
import sqlite3
import time
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent.parent
DB = HERE / "index.db"


def knn(E: np.ndarray, k: int, chunk: int = 4096):
    """每个点找 k 个最相似的邻居。返回 (邻居下标, 相似度)。

    分块算相似度：一次算全矩阵要 n²×4 字节，3.5 万张脸就是 5GB，会爆内存。
    """
    n = len(E)
    nb = np.empty((n, k), np.int32)
    sv = np.empty((n, k), np.float32)
    for s in range(0, n, chunk):
        e = E[s:s + chunk]
        sims = e @ E.T                      # 归一化后内积就是余弦
        kk = k + 1
        idx = np.argpartition(-sims, kk - 1, axis=1)[:, :kk]
        vals = np.take_along_axis(sims, idx, axis=1)
        # 按相似度降序排，并去掉第一名（一定是自己，相似度 1.0）
        order = np.argsort(-vals, axis=1)[:, 1:kk]
        nb[s:s + len(e)] = np.take_along_axis(idx, order, axis=1)
        sv[s:s + len(e)] = np.take_along_axis(vals, order, axis=1)
    return nb, sv


def chinese_whispers(nb: np.ndarray, sv: np.ndarray, thr: float,
                     iters: int = 25, seed: int = 0) -> np.ndarray:
    """返回每个点的簇编号。

    每轮随机顺序遍历所有点：看它超过阈值的邻居们各属于哪个簇，
    按相似度加权和投给票数最高的簇。收敛或跑满 iters 轮就停。
    """
    n = len(nb)
    lab = np.arange(n)
    rng = np.random.default_rng(seed)
    for _ in range(iters):
        changed = 0
        for i in rng.permutation(n):
            m = sv[i] >= thr
            if not m.any():
                continue                     # 没有够像的邻居：保持孤立
            w = sv[i][m]
            l = lab[nb[i][m]]
            best, best_w = -1, -1.0
            for lb in np.unique(l):
                s = float(w[l == lb].sum())
                if s > best_w:
                    best_w, best = s, int(lb)
            if best != lab[i]:
                lab[i] = best
                changed += 1
        if changed == 0:
            break
    return lab


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--thr", type=float, default=0.72,
                    help="余弦相似度阈值（中心化之后），越高越严格。默认 0.72")
    ap.add_argument("--k", type=int, default=10, help="每个脸找多少个近邻")
    ap.add_argument("--min-size", type=int, default=2, help="少于这么多张脸不算一个人")
    ap.add_argument("--iters", type=int, default=25, help="Chinese Whispers 最多迭代几轮")
    ap.add_argument("--min-sharp", type=float, default=25.0,
                    help="人脸小图锐度低于这个值不参与聚类（模糊脸的特征不可靠，"
                         "会自己抱成垃圾簇）。0 = 不排除")
    ap.add_argument("--dry-run", action="store_true", help="只统计不写库")
    args = ap.parse_args()

    # 人脸检测 / 素材描述可能正在同时写库，必须给足忙等时间，
    # 否则直接 "database is locked"
    con = sqlite3.connect(DB, timeout=60)
    con.execute("PRAGMA busy_timeout=60000")
    rows = list(con.execute(
        "SELECT id, emb, sharp FROM faces WHERE emb IS NOT NULL"))
    if not rows:
        raise SystemExit("faces 表是空的，先跑 stage6_faces.py")
    # 记下"现在谁叫什么"，聚完要用它把名字接回去
    old_names = {fid: nm for fid, nm in
                 con.execute("SELECT id, name FROM faces WHERE name IS NOT NULL")
                 if nm}
    ids = np.array([r[0] for r in rows], dtype=np.int64)
    E = np.vstack([np.frombuffer(r[1], dtype=np.float16).astype(np.float32)
                   for r in rows])
    n = len(E)
    print(f"人脸 {n:,} 张，维度 {E.shape[1]}，k={args.k} 阈值={args.thr}")

    # 模糊脸不参与聚类。
    # 它们不是"没找到相似的人"，是特征本身不可靠——模糊脸彼此都像，
    # 会自己抱成几百张的垃圾簇（实测簇 3 有 814 张脸、99% 是模糊的），
    # 在界面上就是一堆永远没法起名字的"人"。
    # sharp 列由 tools/face_sharp.py 预先算好；整列为 NULL（还没算）时不排除。
    sharp = np.array([np.nan if r[2] is None else float(r[2]) for r in rows])
    if args.min_sharp > 0 and not np.isnan(sharp).all():
        keep = ~(sharp < args.min_sharp)          # NaN 比较结果是 False → 保留
        n_blur = int((~keep).sum())
        print(f"排除模糊脸 {n_blur:,} 张（锐度 < {args.min_sharp:g}），"
              f"剩 {int(keep.sum()):,} 张参与聚类")
        if not keep.any():
            raise SystemExit("全部都是模糊脸，检查 --min-sharp 或重跑 face_sharp.py")
        ids_c, E = ids[keep], E[keep]
    else:
        if args.min_sharp > 0:
            print("faces.sharp 还没算过（跑 tools/face_sharp.py），本次不排除模糊脸")
        ids_c = ids

    # 中心化：减掉"公共分量"，否则任意两张脸的相似度都虚高 0.2-0.3
    mu = E.mean(axis=0)
    Ec = E - mu
    Ec /= np.linalg.norm(Ec, axis=1)[:, None]
    print(f"平均脸向量范数 {np.linalg.norm(mu):.4f}（越大说明公共分量越重）")

    t = time.time()
    nb, sv = knn(Ec, args.k)
    print(f"KNN 完成 {time.time()-t:.0f} 秒")

    t = time.time()
    labels = chinese_whispers(nb, sv, args.thr, iters=args.iters)
    print(f"Chinese Whispers 完成 {time.time()-t:.0f} 秒")

    sizes = Counter(labels)
    real = {c: s for c, s in sizes.items() if s >= args.min_size}
    order = sorted(real, key=lambda c: -real[c])
    renum = {old: i + 1 for i, old in enumerate(order)}
    part = np.array([renum.get(int(l), -1) for l in labels], dtype=np.int32)

    # 模糊脸没参与聚类，直接标 -1（孤立），不写回任何簇
    final_ids = np.full(n, -1, dtype=np.int32)
    final_ids[np.isin(ids, ids_c)] = part

    covered = int((final_ids > 0).sum())
    print(f"\n识别出 {len(real):,} 个人，覆盖 {covered:,} 张脸 "
          f"（{covered*100/n:.1f}%），其余 {n-covered:,} 张留作孤立脸")
    print("\n人数分布（每个人有多少张脸）：")
    dist = Counter(Counter(final_ids[final_ids > 0]).values())
    for size_bucket in sorted(dist)[:20]:
        print(f"  每人 {size_bucket:>4} 张脸：{dist[size_bucket]:>5} 人")
    print("\n脸最多的 20 个人（编号 = 界面里显示的顺序）：")
    cc = Counter(final_ids[final_ids > 0])
    for pid, cnt in cc.most_common(20):
        print(f"  人 {pid:>4}：{cnt:>5} 张脸")

    if args.dry_run:
        print("\n[dry-run] 未写库")
        con.close()
        return

    # 写库可能撞上 WAL checkpoint 抢排他锁，busy_timeout 那时不管用，自己重试
    for attempt in range(6):
        try:
            con.executemany("UPDATE faces SET cluster_id=? WHERE id=?",
                            [(int(c), int(i)) for c, i in zip(final_ids, ids)])
            con.commit()
            break
        except sqlite3.OperationalError as e:
            if "locked" not in str(e).lower() or attempt == 5:
                raise
            print(f"  写库被锁，{0.5*(attempt+1):.1f} 秒后重试", flush=True)
            time.sleep(0.5 * (attempt + 1))

    # 名字要跨重算接回来。
    # 每次聚类都会按"脸多的排前面"重新编号（1,2,3…），所以同一个人的编号
    # 下次可能从 3 变成 5。名字是写在人脸行上的文本，跟着行不跟着编号——
    # 但如果只重编号不处理名字，界面上就会出现"妈妈"和一堆没名字的同一张脸。
    # 做法：看新簇里的人脸原来叫什么，多数派直接继承名字。
    inherited = 0
    if old_names:
        votes = defaultdict(Counter)
        for fid, face_id in zip(final_ids, ids):
            fid = int(fid)
            if fid <= 0:
                continue
            nm = old_names.get(int(face_id))
            if nm:
                votes[fid][nm] += 1
        new_sizes = Counter(int(x) for x in final_ids if x > 0)
        for fid, cnt in votes.items():
            if not cnt:
                continue
            nm, v = cnt.most_common(1)[0]
            # 至少 2 张脸、且占到新簇的 40%，才算"还是同一个人"
            if v >= 2 and v >= 0.4 * new_sizes.get(fid, 1):
                con.execute("UPDATE faces SET name=? WHERE cluster_id=?", (nm, fid))
                inherited += 1
        con.commit()
        if inherited:
            print(f"名字继承：{inherited} 个人保持了原来的名字"
                  f"（{len(old_names)} 张命名脸）")

    print("\n已写入 faces.cluster_id。下一步：打开界面 →「人物」页签给人起名字。")
    con.close()


if __name__ == "__main__":
    main()
